"""The public plugin API: the ONLY `waypost` module that actions may import.

Everything an action needs is defined here: the incoming message model, the `Action` contract,
and the `ActionContext` services. Keeping this surface small and typed is what lets an action
live in a separate repository later. Bump `API_VERSION` on any breaking change.

`GogClient` and `AgyRunner` are implemented by `waypost.services`. The other
service protocols (`WhatsAppSender`, `AlertSink`, ...) stay provisional until P5.
"""

from __future__ import annotations

import asyncio
import email.utils
import logging
import re
import weakref
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from enum import StrEnum
from types import TracebackType
from typing import Annotated, ClassVar, Protocol, Self, TypeVar

from pydantic import BaseModel, BeforeValidator, ConfigDict

from waypost.text.gostr import escape_html as escape_html
from waypost.text.gostr import quote_string as quote_string
from waypost.text.html import render_markdown_to_html as render_markdown_to_html
from waypost.text.rtl import is_majority_rtl as is_majority_rtl

API_VERSION = "1.1"

_T = TypeVar("_T")

# JID server of WhatsApp "hidden user" (LID) addresses, which carry no phone number.
HIDDEN_USER_SERVER = "lid"


class WrongThreadError(RuntimeError):
  """Raised when a WhatsApp send is attempted from the wrong thread (see plan §4.4)."""


class GogError(RuntimeError):
  """A `gog` (Google Workspace CLI) invocation failed; the message includes its output."""


class HomeAssistantError(RuntimeError):
  """A Home Assistant API or WebSocket operation failed."""


class AgyError(RuntimeError):
  """An `agy` invocation failed or produced unparseable output.

  `output` is whatever agy printed before failing ("" if nothing), e.g. for a timeout alert.
  """

  def __init__(self, message: str, output: str = "") -> None:
    super().__init__(message)
    self.output = output


class AgyTimeout(AgyError):
  """`agy` ran longer than its timeout and was killed."""


# ---------------------------------------------------------------------------------------
# Incoming messages
# ---------------------------------------------------------------------------------------


class MediaType(StrEnum):
  IMAGE = "image"
  VIDEO = "video"
  AUDIO = "audio"
  VOICE = "voice"
  DOCUMENT = "document"


@dataclass(frozen=True)
class MediaAttachment:
  """A message's attachment. `path` is a temp file owned by THIS action invocation.

  `path` is "" when the file was not downloaded for this action: either `needs_media`
  returned False, or the download failed (then `IncomingMessage.download_error` says why).
  """

  path: str
  media_type: MediaType
  mime_type: str = ""
  file_name: str = ""


@dataclass(frozen=True)
class MessagePreview:
  """What an action sees BEFORE any media is downloaded."""

  text: str
  media_type: MediaType | None


def format_phone_number(user: str) -> str:
  """Format a bare phone number as `+<digits>`; anything else is returned as-is (stripped)."""
  user = user.strip()
  if not user or user.startswith("+"):
    return user
  if user.isascii() and user.isdigit() and len(user) >= 7:
    return "+" + user
  return user


def extract_digits(text: str) -> str:
  return "".join(character for character in text if character.isdigit())


GROUP_SERVER = "g.us"
DEFAULT_USER_SERVER = "s.whatsapp.net"


def split_jid(jid: str) -> tuple[str, str]:
  """Return (user, server) of a JID, dropping any agent/device suffix of the user part.

  `"1555.0:12@s.whatsapp.net"` -> `("1555", "s.whatsapp.net")`. A string without `@` is a
  bare server name and has no user.
  """
  user, separator, server = jid.partition("@")
  if not separator:
    return "", jid
  return user.partition(":")[0].partition(".")[0], server


def to_non_agent_device(jid: str) -> str:
  """Remove agent and device parts from a multi-device WhatsApp JID (Go `ToNonAD`).

  E.g. `"1555.0:12@s.whatsapp.net"` -> `"1555@s.whatsapp.net"`.
  """
  user, server = split_jid(jid)
  return f"{user}@{server}" if server and user else jid


# Alias for compatibility with Go whatsmeow naming
to_non_ad = to_non_agent_device


def is_lid(jid: str) -> bool:
  return split_jid(jid)[1] == HIDDEN_USER_SERVER


def is_group(jid: str) -> bool:
  return split_jid(jid)[1] == GROUP_SERVER


@dataclass(frozen=True)
class IncomingMessage:
  id: str
  chat_jid: str  # "1203...@g.us"
  group_name: str
  sender_jid: str
  sender_name: str  # resolved: contact name > push name > +phone > "Unknown"
  sender_phone: str  # digits only, "" if unresolvable (LID without mapping)
  timestamp: datetime  # tz-aware
  text: str
  media: MediaAttachment | None = None
  download_error: str | None = None
  quoted_message_id: str | None = None
  quoted_sender: str | None = None
  quoted_text: str | None = None
  is_from_me: bool = False

  def sender_display(self) -> str:
    """Name, else formatted phone, else the JID user part, else "Unknown"."""
    if name := self.sender_name.strip():
      return name
    if phone := self.sender_phone.strip():
      return format_phone_number(phone)
    if user := split_jid(self.sender_jid)[0].strip():
      return user
    return "Unknown"

  def sender_with_contact_info(self) -> str:
    """Sender enriched with phone or JID, e.g. "Alice (+972501234567)"."""
    name = self.sender_name.strip()
    phone = self.sender_phone.strip()
    jid_user = split_jid(self.sender_jid)[0].strip()
    if name:
      if phone:
        return f"{name} ({format_phone_number(phone)})"
      if jid_user:
        return f"{name} ({self.sender_jid})"
      return name
    if phone:
      return format_phone_number(phone)
    if jid_user:
      return self.sender_jid
    return "Unknown"

  def phone_digits(self) -> str:
    """Digits of the sender's phone; for non-LID JIDs falls back to the JID user part."""
    if digits := extract_digits(self.sender_phone):
      return digits
    user, server = split_jid(self.sender_jid)
    if server != HIDDEN_USER_SERVER:
      return extract_digits(user)
    return ""

  def display_body_text(self) -> str:
    """The text, or an HTML placeholder when the message is a non-image attachment."""
    if self.text.strip():
      return self.text
    media = self.media
    if media is None:
      return ""
    if media.file_name:
      return f"<i>(Document attached: {escape_html(media.file_name)})</i>"
    if media.media_type != MediaType.IMAGE:
      return f"<i>({media.media_type.value.title()} attached)</i>"
    return ""


# ---------------------------------------------------------------------------------------
# Configuration views
# ---------------------------------------------------------------------------------------

_DURATION_UNITS = {
  "ns": 1e-9,
  "us": 1e-6,
  "µs": 1e-6,
  "ms": 1e-3,
  "s": 1.0,
  "m": 60.0,
  "h": 3600.0,
  "d": 86400.0,
}
_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?|\.\d+)(ns|us|µs|ms|s|m|h|d)")


@dataclass(frozen=True)
class IncomingReaction:
  """One reaction event in a monitored group."""

  chat_jid: str
  group_name: str
  target_message_id: str
  sender_jid: str
  sender_name: str
  sender_phone: str
  timestamp: datetime
  emoji: str


def parse_duration(value: object) -> timedelta:
  """Accept duration strings ("5s", "2m", "1h30m", "720h", "7d") with explicit units."""
  if isinstance(value, timedelta):
    return value
  if not isinstance(value, str):
    raise ValueError(f"invalid duration format {value!r} (e.g. '5s', '15m', '7d')")
  text = value.strip()
  sign = -1 if text.startswith("-") else 1
  body = text[1:] if text[:1] in ("+", "-") else text
  position = 0
  seconds = 0.0
  while position < len(body):
    match = _DURATION_PART.match(body, position)
    if match is None:
      raise ValueError(f"invalid duration format {value!r} (e.g. '5s', '15m', '7d')")
    seconds += float(match.group(1)) * _DURATION_UNITS[match.group(2)]
    position = match.end()
  if position == 0:
    raise ValueError(f"invalid duration format {value!r} (e.g. '5s', '15m', '7d')")
  return timedelta(seconds=sign * seconds)


Duration = Annotated[timedelta, BeforeValidator(parse_duration)]


class ActionConfig(BaseModel):
  """Base class for every action's config model. Unknown keys are rejected."""

  model_config = ConfigDict(extra="forbid")

  mark_as_read: bool | None = None

  def with_defaults(self, defaults: Defaults) -> Self:
    """Return a copy with unset fields filled from the global `defaults`.

    The config loader calls this once, so an action reads `self.config.<field>` and never
    needs its own fallback logic. The default implementation changes nothing.
    """
    return self


# A configured WhatsApp account name, or `None` / empty for the primary account.
type AccountName = str | None


@dataclass(frozen=True)
class RuleInfo:
  """The rule an action instance belongs to."""

  group_jid: str
  index: int  # 1-based position in `rules:`, used in error messages
  account: AccountName = None

  @property
  def description(self) -> str:
    """Prefix for error messages: `rule #3 (group_jid: "123@g.us")`."""
    if self.group_jid:
      return f'rule #{self.index} (group_jid: "{self.group_jid}")'
    return f"rule #{self.index}"


_PLACEHOLDER = re.compile(r"<.+>")
_ADDRESS = re.compile(r"[^@\s<>]+@[^@\s<>]+")


def is_placeholder(value: str) -> bool:
  """True for `<...>` values the owner has not filled in yet (only legal in config.test.yaml)."""
  return _PLACEHOLDER.fullmatch(value.strip()) is not None


def is_valid_email_address(text: str) -> bool:
  """Accept `a@b.c` or `Name <a@b.c>` (like Go's `mail.ParseAddress`)."""
  _, address = email.utils.parseaddr(text, strict=True)
  if not _ADDRESS.fullmatch(address):
    return False
  return "<" in text or text.strip() == address


@dataclass(frozen=True)
class Defaults:
  """Global defaults from the top-level config.

  `idle_window` and `thread_retention` are the email action's threading settings; `ollama_url`
  is available for plugins that talk to a local Ollama server.
  """

  google_account: str = ""
  google_calendar: str = ""
  google_calendar_id: str = ""
  alert_email: str = ""
  ollama_url: str = ""
  subject_comparison_group_jid: str = ""
  subject_comparison_whatsapp_account: str = ""
  subject_comparison_ollama_models: tuple[str, ...] = ()
  idle_window: timedelta = timedelta(minutes=2)
  thread_retention: timedelta = timedelta(days=30)
  mark_as_read: bool = False


class AppConfigView(Protocol):
  """Read-only view of the global config, passed to `Action.validate`."""

  @property
  def defaults(self) -> Defaults: ...

  @property
  def has_home_assistant(self) -> bool:
    """True when `home_assistant:` is configured in the service config."""
    ...

  def has_account(self, name: str) -> bool:
    """True for "primary" and for every account listed under `accounts:`."""
    ...


# ---------------------------------------------------------------------------------------
# Action contract
# ---------------------------------------------------------------------------------------


class Batching(StrEnum):
  NONE = "none"
  BUFFERED = "buffered"


@dataclass(frozen=True)
class DailySchedule:
  """Run `job` every day at `at` local time.

  `once_per_type`: the job does the same work for every rule of this action type (e.g. pruning
  a store the type shares), so when several rules return it under the same `name`, only the
  first one is scheduled.
  """

  name: str
  at: time
  job: Callable[[ActionContext], Awaitable[None]]
  once_per_type: bool = False


# A `type` alias is evaluated lazily, so it can name `ActionContext` (defined below).
type ActionCommand = Callable[[ActionContext, list[str]], Awaitable[int]]


class Action(ABC):
  """One configured action instance (one entry under a rule's `actions:` list)."""

  type_name: ClassVar[str]  # YAML key, e.g. "email"
  aliases: ClassVar[tuple[str, ...]] = ()
  Config: ClassVar[type[ActionConfig]]
  batching: ClassVar[Batching] = Batching.NONE

  def __init__(self, config: ActionConfig, rule: RuleInfo) -> None:
    self.config = config
    self.rule = rule

  @abstractmethod
  def validate(self, app: AppConfigView) -> list[str]:
    """Cross-field checks that need global config (e.g. a referenced account exists).

    Return bare error messages (no rule prefix; the caller prepends the rule description).
    An empty list means valid.
    """

  def wants_message(self, message: MessagePreview) -> bool:
    """Called BEFORE media download; return False to skip the message."""
    return True

  def additional_group_jids(self) -> Collection[str]:
    """Extra group JIDs this action also listens to besides `self.rule.group_jid`."""
    return ()

  def needs_media(self, media_type: MediaType) -> bool:
    """Whether the core should download media of this type for this action."""
    return False

  def batch_key(self) -> str:
    """Messages with the same key (within a rule and chat) are batched together."""
    return ""

  def buffer_window(self) -> timedelta | None:
    """Quiet period before a buffered batch runs; None uses the global `buffer_window`."""
    return None

  def max_buffer(self) -> timedelta | None:
    """Maximum wait from a batch's first message; None uses 4x window (at least 10s)."""
    return None

  def mark_as_read(self) -> bool | None:
    """Whether messages wanted by this action should be marked as read.

    Returns `self.config.mark_as_read` by default; `None` falls back to the global
    `mark_as_read` setting.
    """
    return self.config.mark_as_read

  async def handle(self, ctx: ActionContext, messages: list[IncomingMessage]) -> None:
    """Process messages (length 1 unless `batching` is BUFFERED). Schedule-only actions omit."""
    return None

  async def handle_reaction(self, ctx: ActionContext, reaction: IncomingReaction) -> None:
    """Process a reaction event in this rule's group. Default is a no-op."""
    return None

  def schedules(self) -> list[DailySchedule]:
    return []

  async def trim_cache(self, ctx: ActionContext) -> int:
    """Trim expired or stale entries from this action's caches.

    Called by the service on startup and periodically thereafter (once per action type,
    not once per rule). Return the number of trimmed entries.
    """
    return 0

  @classmethod
  def commands(cls) -> dict[str, ActionCommand]:
    """Developer commands, run as `waypost action-command <type_name> <name> [args...]`.

    A command gets an offline context (gog, agy and storage work; WhatsApp sends raise) and
    its own command-line arguments, and returns an exit code.
    """
    return {}


class RunLocks:
  """One `asyncio.Lock` per running event loop, held weakly so closed loops can be collected.

  Sharing a module-level `asyncio.Lock` fails across callers or tests that create multiple
  event loops sequentially; keeping a `WeakKeyDictionary` keyed by loop isolates each loop.
  """

  def __init__(self) -> None:
    self._locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
      weakref.WeakKeyDictionary()
    )

  def for_current_loop(self) -> asyncio.Lock:
    """Return the `asyncio.Lock` bound to the currently running event loop."""
    loop = asyncio.get_running_loop()
    lock = self._locks.get(loop)
    if lock is None:
      lock = asyncio.Lock()
      self._locks[loop] = lock
    return lock

  async def __aenter__(self) -> None:
    await self.for_current_loop().acquire()

  async def __aexit__(
    self,
    exception_type: type[BaseException] | None,
    exception_value: BaseException | None,
    traceback: TracebackType | None,
  ) -> None:
    self.for_current_loop().release()


# ---------------------------------------------------------------------------------------
# Services exposed to actions (provisional until P6)
# ---------------------------------------------------------------------------------------


class AlertLevel(StrEnum):
  WARNING = "warning"
  ERROR = "error"


class WhatsAppSender(Protocol):
  """Sends WhatsApp text and images. `send_*` are plain `def`s returning awaitables (plan §4.4)."""

  def send_text(self, account: AccountName, jid: str, text: str) -> Awaitable[None]: ...

  def send_image(
    self, account: AccountName, jid: str, image: bytes, caption: str = ""
  ) -> Awaitable[None]: ...

  def send_video(
    self, account: AccountName, jid: str, video: bytes, caption: str = ""
  ) -> Awaitable[None]: ...

  def send_audio(
    self, account: AccountName, jid: str, audio: bytes, ptt: bool = False
  ) -> Awaitable[None]: ...

  def send_document(
    self,
    account: AccountName,
    jid: str,
    document: bytes,
    caption: str = "",
    file_name: str = "",
    mime_type: str = "",
  ) -> Awaitable[None]: ...

  def send_reaction(
    self, account: AccountName, jid: str, message_id: str, sender_jid: str, emoji: str
  ) -> Awaitable[None]: ...

  def mark_read(
    self,
    account: AccountName,
    jid: str,
    message_ids: str | Sequence[str],
    sender_jid: str,
    *,
    timestamp: datetime | None = None,
  ) -> Awaitable[None]:
    """Send read receipts for one or more messages from `sender_jid` in `jid`."""
    ...

  def mark_chat_read(
    self,
    account: AccountName,
    jid: str,
    *,
    last_message_timestamp: datetime | None = None,
    last_message_id: str = "",
    last_message_sender_jid: str = "",
    last_message_from_me: bool = False,
  ) -> Awaitable[None]:
    """Mark an entire chat/thread as read via WhatsApp app-state sync."""
    ...

  def send_text_from_thread(
    self,
    account: AccountName,
    jid: str,
    text: str,
    timeout: timedelta = timedelta(seconds=30),
  ) -> None: ...


async def mark_messages_read(
  whatsapp: WhatsAppSender,
  account: AccountName,
  messages: IncomingMessage | Sequence[IncomingMessage],
  *,
  timestamp: datetime | None = None,
) -> None:
  """Mark one or more `IncomingMessage`s as read via `whatsapp.mark_read`.

  Groups messages by `(chat_jid, sender_jid)` to satisfy WhatsApp's single-sender-per-receipt
  requirement, skipping messages sent by the account itself or missing a message ID.
  """
  items: Sequence[IncomingMessage] = (
    (messages,) if isinstance(messages, IncomingMessage) else messages
  )
  grouped_message_ids: dict[tuple[str, str], list[str]] = {}
  for message in items:
    if message.is_from_me:
      continue
    message_id = message.id.strip()
    if not message_id:
      continue
    key = (message.chat_jid, message.sender_jid)
    grouped_message_ids.setdefault(key, []).append(message_id)
  for (chat_jid, sender_jid), message_ids in grouped_message_ids.items():
    await whatsapp.mark_read(account, chat_jid, message_ids, sender_jid, timestamp=timestamp)


@dataclass(frozen=True)
class AgyUsage:
  input_tokens: int = 0
  output_tokens: int = 0
  thinking_tokens: int = 0
  cache_read_tokens: int = 0
  total_tokens: int = 0


@dataclass(frozen=True)
class AgyResult:
  """Parsed `agy --output-format json` output.

  `output` is the model's final response text. `raw_output` is the complete stdout/stderr, for
  actions that scan the whole transcript (e.g. homework event parsing).
  """

  output: str
  conversation_id: str
  status: str = ""
  duration_seconds: float = 0.0
  num_turns: int = 0
  usage: AgyUsage = AgyUsage()
  raw_output: str = ""
  model: str = ""


class AgyRunner(Protocol):
  async def run(
    self,
    task_name: str,
    group_name: str,
    prompt: str,
    timeout: float,
    effort: str = "",
    model: str = "",
  ) -> AgyResult:
    """Run agy once. Raises `AgyTimeout` or `AgyError`."""
    ...


@dataclass(frozen=True)
class GmailSendResult:
  message_id: str
  thread_id: str  # equals `message_id` when gog reports no thread


@dataclass(frozen=True)
class CalendarEventResult:
  event_id: str
  html_link: str = ""


def _empty_attributes() -> dict[str, object]:
  return {}


@dataclass(frozen=True)
class HomeAssistantState:
  """Snapshot of a single Home Assistant entity from `/api/states/<entity_id>`."""

  entity_id: str
  state: str
  attributes: Mapping[str, object] = field(default_factory=_empty_attributes)


class HomeAssistantClient(Protocol):
  """Home Assistant REST API exposed to actions when `home_assistant:` is configured."""

  async def get_state(self, entity_id: str) -> HomeAssistantState:
    """Fetch an entity's current state. Raises `HomeAssistantError` on failure."""
    ...

  async def call_service(
    self,
    domain: str,
    service: str,
    data: Mapping[str, object] | None = None,
  ) -> None:
    """Invoke `/api/services/<domain>/<service>`. Raises `HomeAssistantError` on failure."""
    ...


class GogClient(Protocol):
  """The `gog` CLI. Every method raises `GogError` on failure. `account` "" means gog's default."""

  async def gmail_send(
    self,
    *,
    account: str,
    to: str,
    subject: str,
    html_body: str,
    attachments: Sequence[str] = (),
    bcc: str = "",
  ) -> GmailSendResult: ...

  async def gmail_reply(
    self,
    *,
    account: str,
    parent_message_id: str,
    to: str,
    html_body: str,
    attachments: Sequence[str] = (),
    bcc: str = "",
  ) -> GmailSendResult: ...

  async def docs_cat(self, *, account: str, doc_id: str, tab: str = "") -> str: ...

  async def docs_clear(self, *, account: str, doc_id: str, tab: str = "") -> None: ...

  async def docs_write(self, *, account: str, doc_id: str, text: str, tab: str = "") -> None: ...

  async def clear_and_set_text(
    self, *, account: str, doc_id: str, text: str, tab: str = ""
  ) -> None: ...

  async def docs_raw(self, *, account: str, doc_id: str, tab: str) -> str:
    """The tab's structure as JSON text (read-only)."""
    ...

  async def docs_insert(
    self, *, account: str, doc_id: str, text: str, tab: str, index: int
  ) -> None: ...

  async def docs_insert_table(
    self,
    *,
    account: str,
    doc_id: str,
    tab: str,
    index: int,
    values: Sequence[Sequence[str]],
  ) -> None: ...

  async def docs_insert_image(
    self, *, account: str, doc_id: str, tab: str, file_path: str, at: str
  ) -> None:
    """Replace the first occurrence of the text `at` with the image."""
    ...

  async def docs_delete_text(self, *, account: str, doc_id: str, tab: str, at: str) -> None: ...

  async def docs_delete_range(
    self, *, account: str, doc_id: str, tab: str, start: int, end: int
  ) -> None: ...

  async def docs_format(
    self,
    *,
    account: str,
    doc_id: str,
    tab: str,
    match: str,
    named_style: str,
    match_all: bool = False,
    font_size: int | None = None,
    text_color: str = "",
  ) -> None: ...

  async def sheets_get(
    self, *, account: str, spreadsheet_id: str, range_name: str
  ) -> list[list[str]]: ...

  async def sheets_clear(self, *, account: str, spreadsheet_id: str, range_name: str) -> None: ...

  async def sheets_update(
    self,
    *,
    account: str,
    spreadsheet_id: str,
    range_name: str,
    values: Sequence[Sequence[str]],
  ) -> None: ...

  async def calendar_create(
    self,
    *,
    account: str,
    calendar_id: str,
    summary: str,
    start: datetime,
    end: datetime,
    description: str = "",
    location: str = "",
    reminders: Sequence[str] = (),
  ) -> CalendarEventResult: ...


class AlertSink(Protocol):
  """Safe to call from any thread: it only enqueues."""

  def report(self, level: AlertLevel, source: str, context: str, message: str) -> None: ...


SqlValue = str | int | float | bytes | None


def encode_timestamp(moment: datetime) -> str:
  """Format a datetime as stored in SQLite: UTC, fixed-width microseconds.

  Fixed width keeps plain string comparison (`last_active_at < ?`) chronologically correct.
  Naive datetimes are rejected: a missing zone is a bug, not something to guess at.
  """
  if moment.tzinfo is None:
    raise ValueError("timestamps must be timezone-aware")
  return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f+00:00")


def decode_timestamp(text: str) -> datetime:
  """Parse a stored timestamp, including the nanosecond/offset form the Go service wrote."""
  return datetime.fromisoformat(text).astimezone(UTC)


class PluginStorage(Protocol):
  """SQLite storage for one action (WAL, busy timeout, foreign keys on).

  Tables are not renamed: an action prefixes its own table names (e.g. `email_threads`).
  """

  async def execute(self, sql: str, parameters: tuple[SqlValue, ...] = ()) -> None: ...

  async def execute_many(self, sql: str, parameter_rows: list[tuple[SqlValue, ...]]) -> None:
    """Run one statement per row inside a single transaction (all or nothing)."""
    ...

  async def fetch_all(
    self, sql: str, parameters: tuple[SqlValue, ...] = ()
  ) -> list[tuple[SqlValue, ...]]: ...


_SQL_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


async def prune_table_before(
  storage: PluginStorage,
  table: str,
  timestamp_column: str,
  cutoff: datetime,
) -> int:
  """Delete rows in `table` whose `timestamp_column` is older than `cutoff`.

  Expects timestamps stored with `encode_timestamp`. Returns the number of deleted rows.
  """
  if not _SQL_IDENTIFIER.fullmatch(table):
    raise ValueError(f"invalid SQL table name: {table!r}")
  if not _SQL_IDENTIFIER.fullmatch(timestamp_column):
    raise ValueError(f"invalid SQL column name: {timestamp_column!r}")
  deleted = await storage.fetch_all(
    f"DELETE FROM {table} WHERE {timestamp_column} < ? RETURNING 1",
    (encode_timestamp(cutoff),),
  )
  return len(deleted)


@dataclass(frozen=True)
class ChatMessageRecord:
  """A message stored for a monitored group."""

  chat_jid: str
  message_id: str
  sender_jid: str
  text: str
  created_at: datetime


@dataclass(frozen=True)
class ChatReactionRecord:
  """A reaction stored for a message in a monitored group."""

  chat_jid: str
  target_message_id: str
  sender_jid: str
  emoji: str
  created_at: datetime


class MessageHistory(Protocol):
  """Read access to recorded group messages/reactions and account identity resolution."""

  async def get_latest_message_from_senders(
    self, chat_jid: str, sender_identifiers: Sequence[str], since: datetime
  ) -> ChatMessageRecord | None: ...

  async def get_messages_since(self, chat_jid: str, since: datetime) -> list[ChatMessageRecord]: ...

  async def get_reactions_for_message(
    self, chat_jid: str, target_message_id: str
  ) -> list[ChatReactionRecord]: ...

  async def account_identifiers(self, account: AccountName) -> list[str]:
    """Known identifiers (name, JIDs, LIDs, user parts) for a configured WhatsApp account."""
    ...

  async def canonical_sender_id(self, sender_jid: str) -> str:
    """Resolve a sender JID (including LIDs) to a canonical deduplication identifier."""
    ...


class RunBlocking(Protocol):
  """`await ctx.run_blocking(fn, *args)`: runs `fn` in a worker thread (never send from it)."""

  def __call__(self, function: Callable[..., _T], /, *args: object) -> Awaitable[_T]: ...


class ActionContext(Protocol):
  """The services an action may use. Read-only: actions never replace them."""

  @property
  def log(self) -> logging.Logger:
    """Named "waypost.actions.<type_name>"."""
    ...

  @property
  def defaults(self) -> Defaults: ...

  @property
  def whatsapp(self) -> WhatsAppSender: ...

  @property
  def gog(self) -> GogClient: ...

  @property
  def agy(self) -> AgyRunner: ...

  @property
  def alerts(self) -> AlertSink: ...

  @property
  def storage(self) -> PluginStorage: ...

  @property
  def messages(self) -> MessageHistory: ...

  @property
  def now(self) -> Callable[[], datetime]:
    """Clock returning a timezone-aware datetime in the target local timezone."""
    ...

  @property
  def run_blocking(self) -> RunBlocking: ...

  @property
  def home_assistant(self) -> HomeAssistantClient | None:
    """Home Assistant REST client, or None when `home_assistant:` is not configured."""
    ...
