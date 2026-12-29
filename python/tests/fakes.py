"""Fakes for the P6 services (plan §8.3): record calls, return scripted results."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from waypost.api import (
  AgyError,
  AgyResult,
  CalendarEventResult,
  GmailSendResult,
  GogError,
  HomeAssistantError,
  HomeAssistantState,
)


@dataclass
class FakeGog:
  """Records every call as (method name, args); `fail_with` makes all calls raise GogError."""

  calls: list[tuple[str, tuple[object, ...]]] = field(default_factory=list)
  send_result: GmailSendResult = GmailSendResult("fake-message-id", "fake-thread-id")
  calendar_result: CalendarEventResult = CalendarEventResult("fake-event-id", "")
  doc_text: str = ""
  sheet_rows: list[list[str]] = field(default_factory=list)
  fail_with: str | None = None
  reply_fail_with: str | None = None  # only gmail_reply raises
  fail_methods: dict[str, str] = field(default_factory=dict)  # method name -> error text

  def _record(self, name: str, *arguments: object) -> None:
    self.calls.append((name, arguments))
    if self.fail_with is not None:
      raise GogError(self.fail_with)
    if name in self.fail_methods:
      raise GogError(self.fail_methods[name])

  async def gmail_send(
    self,
    *,
    account: str,
    to: str,
    subject: str,
    html_body: str,
    attachments: Sequence[str] = (),
    bcc: str = "",
  ) -> GmailSendResult:
    self._record("gmail_send", account, to, subject, html_body, tuple(attachments), bcc)
    return self.send_result

  async def gmail_reply(
    self,
    *,
    account: str,
    parent_message_id: str,
    to: str,
    html_body: str,
    attachments: Sequence[str] = (),
    bcc: str = "",
  ) -> GmailSendResult:
    self._record("gmail_reply", account, parent_message_id, to, html_body, tuple(attachments), bcc)
    if self.reply_fail_with is not None:
      raise GogError(self.reply_fail_with)
    return self.send_result

  async def docs_cat(self, *, account: str, doc_id: str, tab: str = "") -> str:
    self._record("docs_cat", account, doc_id, tab)
    return self.doc_text

  async def docs_clear(self, *, account: str, doc_id: str, tab: str = "") -> None:
    self._record("docs_clear", account, doc_id, tab)

  async def docs_write(self, *, account: str, doc_id: str, text: str, tab: str = "") -> None:
    self._record("docs_write", account, doc_id, text, tab)
    self.doc_text = text

  async def clear_and_set_text(
    self, *, account: str, doc_id: str, text: str, tab: str = ""
  ) -> None:
    self._record("clear_and_set_text", account, doc_id, text, tab)
    self.doc_text = text

  async def docs_raw(self, *, account: str, doc_id: str, tab: str) -> str:
    self._record("docs_raw", account, doc_id, tab)
    return self.doc_text

  async def docs_insert(
    self, *, account: str, doc_id: str, text: str, tab: str, index: int
  ) -> None:
    self._record("docs_insert", account, doc_id, text, tab, index)

  async def docs_insert_table(
    self,
    *,
    account: str,
    doc_id: str,
    tab: str,
    index: int,
    values: Sequence[Sequence[str]],
  ) -> None:
    self._record(
      "docs_insert_table",
      account,
      doc_id,
      tab,
      index,
      tuple(tuple(row) for row in values),
    )

  async def docs_insert_image(
    self, *, account: str, doc_id: str, tab: str, file_path: str, at: str
  ) -> None:
    self._record("docs_insert_image", account, doc_id, tab, file_path, at)

  async def docs_delete_text(self, *, account: str, doc_id: str, tab: str, at: str) -> None:
    self._record("docs_delete_text", account, doc_id, tab, at)

  async def docs_delete_range(
    self, *, account: str, doc_id: str, tab: str, start: int, end: int
  ) -> None:
    self._record("docs_delete_range", account, doc_id, tab, start, end)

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
  ) -> None:
    self._record(
      "docs_format", account, doc_id, tab, match, named_style, match_all, font_size, text_color
    )

  async def sheets_get(
    self, *, account: str, spreadsheet_id: str, range_name: str
  ) -> list[list[str]]:
    self._record("sheets_get", account, spreadsheet_id, range_name)
    return [list(row) for row in self.sheet_rows]

  async def sheets_clear(self, *, account: str, spreadsheet_id: str, range_name: str) -> None:
    self._record("sheets_clear", account, spreadsheet_id, range_name)
    self.sheet_rows = []

  async def sheets_update(
    self,
    *,
    account: str,
    spreadsheet_id: str,
    range_name: str,
    values: Sequence[Sequence[str]],
  ) -> None:
    self._record(
      "sheets_update",
      account,
      spreadsheet_id,
      range_name,
      tuple(tuple(row) for row in values),
    )
    self.sheet_rows = [[str(cell) for cell in row] for row in values]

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
  ) -> CalendarEventResult:
    self._record(
      "calendar_create",
      account,
      calendar_id,
      summary,
      start,
      end,
      description,
      location,
      tuple(reminders),
    )
    return self.calendar_result


@dataclass
class FakeHomeAssistant:
  """A `HomeAssistantClient` returning scripted entity states and recording service calls."""

  states: dict[str, HomeAssistantState] = field(default_factory=dict)
  fail_with: str | None = None
  calls: list[str] = field(default_factory=list)
  service_calls: list[tuple[str, str, dict[str, object]]] = field(default_factory=list)

  async def get_state(self, entity_id: str) -> HomeAssistantState:
    self.calls.append(entity_id)
    if self.fail_with is not None:
      raise HomeAssistantError(self.fail_with)
    if entity_id not in self.states:
      raise HomeAssistantError(f"entity {entity_id!r} not found")
    return self.states[entity_id]

  async def call_service(
    self,
    domain: str,
    service: str,
    data: Mapping[str, object] | None = None,
  ) -> None:
    payload = dict(data) if data is not None else {}
    self.service_calls.append((domain, service, payload))
    if self.fail_with is not None:
      raise HomeAssistantError(self.fail_with)


@dataclass
class FakeAgy:
  """Returns scripted results (or raises scripted errors) in order; records each prompt."""

  responses: list[AgyResult | AgyError] = field(default_factory=list)
  prompts: list[str] = field(default_factory=list)
  runs: list[tuple[str, str, float, str]] = field(default_factory=list)
  models: list[str] = field(default_factory=list)

  async def run(
    self,
    task_name: str,
    group_name: str,
    prompt: str,
    timeout: float,
    effort: str = "",
    model: str = "",
  ) -> AgyResult:
    self.prompts.append(prompt)
    self.runs.append((task_name, group_name, timeout, effort))
    self.models.append(model)
    response = self.responses.pop(0) if self.responses else AgyResult("", "fake-conversation")
    if isinstance(response, AgyError):
      raise response
    return response


# ---------------------------------------------------------------------------------------
# P5: WhatsApp backend and test actions
# ---------------------------------------------------------------------------------------

from waypost.api import (  # noqa: E402
  HIDDEN_USER_SERVER,
  Action,
  ActionConfig,
  ActionContext,
  AlertLevel,
  AppConfigView,
  Batching,
  ChatMessageRecord,
  ChatReactionRecord,
  IncomingMessage,
  MediaType,
  MessageHistory,
  MessagePreview,
  extract_digits,
  split_jid,
  to_non_agent_device,
)
from waypost.groupcache import GroupRecord  # noqa: E402
from waypost.messagestore import sender_matches  # noqa: E402
from waypost.whatsapp.backend import (  # noqa: E402
  BackendListener,
  ContactDetails,
  CreateGroupSpec,
  GroupDetails,
  GroupParticipantInfo,
  GroupSettingsUpdate,
  RawMessage,
  SendResult,
  WhatsAppDownloadError,
  WhatsAppGroupError,
  WhatsAppSendError,
  normalize_jid,
  normalize_participant_jid,
  validate_create_group_spec,
  validate_group_update,
)


@dataclass
class FakeBackend:
  """A `WhatsAppBackend` that records calls and lets tests script the connection state."""

  connected: bool = False
  auto_connect: bool = True  # connect() succeeds and fires on_connected
  connect_error: Exception | None = None
  send_errors: list[str] = field(default_factory=list)  # one popped per failed send
  sent: list[tuple[str, str]] = field(default_factory=list)
  read_receipts: list[tuple[str, tuple[str, ...], str, datetime | None]] = field(
    default_factory=list
  )
  read_chats: list[tuple[str, datetime | None, str, str, bool]] = field(default_factory=list)
  connect_calls: int = 0
  disconnect_calls: int = 0
  group_names: dict[str, str] = field(default_factory=dict)
  contacts: dict[str, ContactDetails] = field(default_factory=dict)
  lid_to_phone: dict[str, str] = field(default_factory=dict)
  media_bytes: bytes | None = b"media-bytes"
  listener: BackendListener = field(default_factory=BackendListener)
  jid: str = ""
  lid: str = ""
  joined_groups: list[GroupRecord] = field(default_factory=list)
  fetch_groups_calls: int = 0
  sent_counter: int = 0
  group_details: dict[str, GroupDetails] = field(default_factory=dict)
  group_invites: dict[str, str] = field(default_factory=dict)
  group_calls: list[tuple[str, object]] = field(default_factory=list)
  fail_group_step: dict[str, str] = field(default_factory=dict)
  created_group_counter: int = 0

  def set_listener(self, listener: BackendListener) -> None:
    self.listener = listener

  async def connect(self) -> None:
    self.connect_calls += 1
    if self.connect_error is not None:
      raise self.connect_error
    if self.auto_connect:
      await self.simulate_connected()

  async def simulate_connected(self) -> None:
    self.connected = True
    if self.listener.on_connected is not None:
      await self.listener.on_connected()

  async def disconnect(self) -> None:
    self.disconnect_calls += 1
    self.connected = False

  async def stop(self) -> None:
    self.connected = False

  async def is_connected(self) -> bool:
    return self.connected

  async def is_logged_in(self) -> bool:
    return True

  async def send_text(self, jid: str, text: str) -> SendResult:
    if self.send_errors:
      raise WhatsAppSendError(self.send_errors.pop(0))
    self.sent.append((jid, text))
    self.sent_counter += 1
    return SendResult(message_id=f"sent_{self.sent_counter}", timestamp=None)

  async def send_image(self, jid: str, image: bytes, caption: str = "") -> SendResult:
    if self.send_errors:
      raise WhatsAppSendError(self.send_errors.pop(0))
    self.sent.append((jid, caption or "[image]"))
    self.sent_counter += 1
    return SendResult(message_id=f"sent_{self.sent_counter}", timestamp=None)

  async def send_video(self, jid: str, video: bytes, caption: str = "") -> SendResult:
    if self.send_errors:
      raise WhatsAppSendError(self.send_errors.pop(0))
    self.sent.append((jid, caption or "[video]"))
    self.sent_counter += 1
    return SendResult(message_id=f"sent_{self.sent_counter}", timestamp=None)

  async def send_audio(self, jid: str, audio: bytes, ptt: bool = False) -> SendResult:
    if self.send_errors:
      raise WhatsAppSendError(self.send_errors.pop(0))
    self.sent.append((jid, "[voice]" if ptt else "[audio]"))
    self.sent_counter += 1
    return SendResult(message_id=f"sent_{self.sent_counter}", timestamp=None)

  async def send_document(
    self,
    jid: str,
    document: bytes,
    caption: str = "",
    file_name: str = "",
    mime_type: str = "",
  ) -> SendResult:
    if self.send_errors:
      raise WhatsAppSendError(self.send_errors.pop(0))
    self.sent.append((jid, caption or file_name or "[document]"))
    self.sent_counter += 1
    return SendResult(message_id=f"sent_{self.sent_counter}", timestamp=None)

  async def send_reaction(
    self, jid: str, message_id: str, sender_jid: str, emoji: str
  ) -> SendResult:
    if self.send_errors:
      raise WhatsAppSendError(self.send_errors.pop(0))
    self.sent.append((jid, f"[reaction:{message_id}:{sender_jid}:{emoji}]"))
    self.sent_counter += 1
    return SendResult(message_id=f"sent_{self.sent_counter}", timestamp=None)

  async def mark_read(
    self,
    chat_jid: str,
    message_ids: Sequence[str],
    sender_jid: str,
    timestamp: datetime | None = None,
  ) -> None:
    if self.send_errors:
      raise WhatsAppSendError(self.send_errors.pop(0))
    cleaned_ids = tuple(message_id.strip() for message_id in message_ids if message_id.strip())
    if cleaned_ids:
      self.read_receipts.append((chat_jid, cleaned_ids, sender_jid, timestamp))

  async def mark_chat_read(
    self,
    chat_jid: str,
    *,
    last_message_timestamp: datetime | None = None,
    last_message_id: str = "",
    last_message_sender_jid: str = "",
    last_message_from_me: bool = False,
  ) -> None:
    if self.send_errors:
      raise WhatsAppSendError(self.send_errors.pop(0))
    self.read_chats.append(
      (
        chat_jid,
        last_message_timestamp,
        last_message_id,
        last_message_sender_jid,
        last_message_from_me,
      )
    )

  async def download_media(self, kind: str, media: object) -> bytes:
    if self.media_bytes is None:
      raise WhatsAppDownloadError("download failed")
    return self.media_bytes

  async def group_name(self, jid: str) -> str:
    return self.group_names.get(jid, "")

  async def contact(self, jid: str) -> ContactDetails | None:
    return self.contacts.get(jid)

  async def phone_jid_for_lid(self, lid_jid: str) -> str | None:
    return self.lid_to_phone.get(lid_jid)

  async def own_jid(self) -> str:
    return self.jid

  async def own_lid(self) -> str:
    return self.lid

  async def fetch_groups(self) -> list[GroupRecord]:
    self.fetch_groups_calls += 1
    return list(self.joined_groups)

  async def get_group_details(
    self,
    jid: str,
    *,
    include_invite_link: bool = False,
    include_requests: bool = False,
  ) -> GroupDetails:
    self.group_calls.append(("get_group_details", (jid, include_invite_link, include_requests)))
    if "get_group_details" in self.fail_group_step:
      raise WhatsAppGroupError(self.fail_group_step["get_group_details"])
    details = self.group_details.get(jid)
    if details is None:
      raise WhatsAppGroupError(f"group not found: {jid}")
    invite_link = self.group_invites.get(jid, "") if include_invite_link else details.invite_link
    pending = details.pending_requests if include_requests else ()
    return replace(details, invite_link=invite_link, pending_requests=pending)

  async def create_group(self, specification: CreateGroupSpec) -> GroupDetails:
    validate_create_group_spec(specification)
    self.group_calls.append(("create_group", specification))
    if "create_group" in self.fail_group_step:
      raise WhatsAppGroupError(self.fail_group_step["create_group"])
    self.created_group_counter += 1
    created_jid = f"120363000000000{self.created_group_counter:03d}@g.us"
    participants = tuple(
      GroupParticipantInfo(jid=normalize_participant_jid(participant))
      for participant in specification.participants
    )
    details = GroupDetails(
      jid=created_jid,
      name=specification.name,
      owner_jid=self.jid,
      is_parent=specification.is_parent or specification.default_membership_approval_mode != "",
      default_membership_approval_mode=specification.default_membership_approval_mode,
      linked_parent_jid=(
        normalize_jid(specification.linked_parent) if specification.linked_parent else ""
      ),
      participants=participants,
    )
    self.group_details[created_jid] = details
    self.group_invites[created_jid] = f"https://chat.whatsapp.com/Fake{self.created_group_counter}"
    return details

  async def configure_group(self, jid: str, update: GroupSettingsUpdate) -> GroupDetails:
    target_jid = normalize_jid(jid)
    validate_group_update(update)
    self.group_calls.append(("configure_group", (target_jid, update)))
    if "configure_group" in self.fail_group_step:
      raise WhatsAppGroupError(self.fail_group_step["configure_group"])
    current = self.group_details.get(target_jid) or GroupDetails(jid=target_jid, name="")
    participants = {entry.jid: entry for entry in current.participants}
    for added in update.add_participants:
      normalized = normalize_participant_jid(added)
      participants.setdefault(normalized, GroupParticipantInfo(jid=normalized))
    for promoted in update.promote_participants:
      normalized = normalize_participant_jid(promoted)
      existing = participants.get(normalized, GroupParticipantInfo(jid=normalized))
      participants[normalized] = replace(existing, is_admin=True)
    for demoted in update.demote_participants:
      normalized = normalize_participant_jid(demoted)
      if normalized in participants:
        participants[normalized] = replace(participants[normalized], is_admin=False)
    for removed in update.remove_participants:
      participants.pop(normalize_participant_jid(removed), None)
    linked_parent_jid = current.linked_parent_jid
    if update.link_parent is not None:
      linked_parent_jid = normalize_jid(update.link_parent)
    if update.unlink_parent is not None and linked_parent_jid == normalize_jid(
      update.unlink_parent
    ):
      linked_parent_jid = ""
    updated = replace(
      current,
      name=update.name if update.name is not None else current.name,
      topic=update.topic if update.topic is not None else current.topic,
      announce=update.announce if update.announce is not None else current.announce,
      locked=update.locked if update.locked is not None else current.locked,
      linked_parent_jid=linked_parent_jid,
      ephemeral_timer_seconds=(
        update.disappearing_timer_seconds
        if update.disappearing_timer_seconds is not None
        else current.ephemeral_timer_seconds
      ),
      participants=tuple(participants.values()),
    )
    self.group_details[target_jid] = updated
    return updated

  async def get_group_invite_link(self, jid: str, *, revoke: bool = False) -> str:
    target_jid = normalize_jid(jid)
    self.group_calls.append(("get_group_invite_link", (target_jid, revoke)))
    if "get_group_invite_link" in self.fail_group_step:
      raise WhatsAppGroupError(self.fail_group_step["get_group_invite_link"])
    suffix = "Revoked" if revoke else "Active"
    link = f"https://chat.whatsapp.com/{suffix}-{target_jid.split('@', 1)[0]}"
    self.group_invites[target_jid] = link
    return link

  async def leave_group(self, jid: str) -> None:
    target_jid = normalize_jid(jid)
    self.group_calls.append(("leave_group", target_jid))
    if "leave_group" in self.fail_group_step:
      raise WhatsAppGroupError(self.fail_group_step["leave_group"])
    self.group_details.pop(target_jid, None)

  async def join_group_with_link(self, code: str) -> str:
    self.group_calls.append(("join_group_with_link", code))
    if "join_group_with_link" in self.fail_group_step:
      raise WhatsAppGroupError(self.fail_group_step["join_group_with_link"])
    joined_jid = "120363999000000001@g.us"
    self.group_details.setdefault(joined_jid, GroupDetails(jid=joined_jid, name="Joined Group"))
    return joined_jid

  async def deliver(self, raw: RawMessage) -> None:
    """Pretend the server delivered `raw` (as neonize's handler would)."""
    assert self.listener.on_message is not None
    await self.listener.on_message(raw)


class RecordingAlerts:
  """An `AlertSink` that just remembers what was reported."""

  def __init__(self) -> None:
    self.reports: list[tuple[str, str, str, str]] = []

  def report(self, level: AlertLevel, source: str, context: str, message: str) -> None:
    self.reports.append(
      (str(level.value if hasattr(level, "value") else level), source, context, message)
    )


class RecordingAction(Action):
  """A configurable test action that records what it receives."""

  type_name = "recording"
  Config = ActionConfig

  def __init__(self, key: str = "", type_name: str = "recording", **options: object) -> None:
    mark_as_read_option: bool | None = options.get("mark_as_read")  # type: ignore[assignment]
    super().__init__(ActionConfig(mark_as_read=mark_as_read_option), None)  # type: ignore[arg-type]
    # Real actions set these as class attributes; the fake sets them per instance.
    setattr(self, "type_name", type_name)  # noqa: B010
    self.key = key
    self.wants = bool(options.get("wants", True))
    self.media_types: set[MediaType] = set(options.get("media_types", set()))  # type: ignore[arg-type]
    self.fail_with: str | None = options.get("fail_with")  # type: ignore[assignment]
    self._buffer_window: timedelta | None = options.get("buffer_window")  # type: ignore[assignment]
    self._max_buffer: timedelta | None = options.get("max_buffer")  # type: ignore[assignment]
    setattr(self, "batching", Batching.BUFFERED if options.get("buffered") else Batching.NONE)  # noqa: B010
    self.calls: list[list[IncomingMessage]] = []
    self.seen_files: list[bool] = []

  def validate(self, app: AppConfigView) -> list[str]:
    return []

  def wants_message(self, message: MessagePreview) -> bool:
    return self.wants

  def needs_media(self, media_type: MediaType) -> bool:
    return media_type in self.media_types

  def batch_key(self) -> str:
    return self.key

  def buffer_window(self) -> timedelta | None:
    return self._buffer_window

  def max_buffer(self) -> timedelta | None:
    return self._max_buffer

  async def handle(self, ctx: ActionContext, messages: list[IncomingMessage]) -> None:
    import os

    self.calls.append(messages)
    self.seen_files.extend(bool(m.media and os.path.exists(m.media.path)) for m in messages)
    if self.fail_with:
      raise RuntimeError(self.fail_with)


# ---------------------------------------------------------------------------------------
# P7: an ActionContext built from fakes
# ---------------------------------------------------------------------------------------

import asyncio  # noqa: E402
import logging  # noqa: E402
from collections.abc import Awaitable, Callable  # noqa: E402
from datetime import UTC  # noqa: E402
from typing import TypeVar  # noqa: E402

from waypost.api import AccountName, Defaults, PluginStorage  # noqa: E402

_T = TypeVar("_T")


@dataclass(frozen=True)
class SentImage:
  """One recorded `FakeWhatsApp.send_image` call."""

  account: AccountName
  jid: str
  image: bytes
  caption: str = ""


@dataclass(frozen=True)
class SentVideo:
  """One recorded `FakeWhatsApp.send_video` call."""

  account: AccountName
  jid: str
  video: bytes
  caption: str = ""


@dataclass(frozen=True)
class SentAudio:
  """One recorded `FakeWhatsApp.send_audio` call."""

  account: AccountName
  jid: str
  audio: bytes
  ptt: bool = False


@dataclass(frozen=True)
class SentDocument:
  """One recorded `FakeWhatsApp.send_document` call."""

  account: AccountName
  jid: str
  document: bytes
  caption: str = ""
  file_name: str = ""
  mime_type: str = ""


@dataclass(frozen=True)
class SentReaction:
  """One recorded `FakeWhatsApp.send_reaction` call."""

  account: AccountName
  jid: str
  message_id: str
  sender_jid: str
  emoji: str


@dataclass(frozen=True)
class MarkedRead:
  """One recorded `FakeWhatsApp.mark_read` call."""

  account: AccountName
  jid: str
  message_ids: tuple[str, ...]
  sender_jid: str
  timestamp: datetime | None = None


@dataclass(frozen=True)
class MarkedChatRead:
  """One recorded `FakeWhatsApp.mark_chat_read` call."""

  account: AccountName
  jid: str
  last_message_timestamp: datetime | None = None
  last_message_id: str = ""
  last_message_sender_jid: str = ""
  last_message_from_me: bool = False


@dataclass
class FakeWhatsApp:
  """A `WhatsAppSender` that records (account, jid, text); `fail_with` makes sends raise."""

  sent: list[tuple[AccountName, str, str]] = field(default_factory=list)
  sent_images: list[SentImage] = field(default_factory=list)
  sent_videos: list[SentVideo] = field(default_factory=list)
  sent_audios: list[SentAudio] = field(default_factory=list)
  sent_documents: list[SentDocument] = field(default_factory=list)
  sent_reactions: list[SentReaction] = field(default_factory=list)
  marked_read: list[MarkedRead] = field(default_factory=list)
  marked_chats_read: list[MarkedChatRead] = field(default_factory=list)
  fail_with: str | None = None

  def send_text(self, account: AccountName, jid: str, text: str) -> Awaitable[None]:
    async def send() -> None:
      if self.fail_with is not None:
        raise WhatsAppSendError(self.fail_with)
      self.sent.append((account, jid, text))

    return send()

  def send_image(
    self, account: AccountName, jid: str, image: bytes, caption: str = ""
  ) -> Awaitable[None]:
    async def send() -> None:
      if self.fail_with is not None:
        raise WhatsAppSendError(self.fail_with)
      self.sent_images.append(SentImage(account=account, jid=jid, image=image, caption=caption))

    return send()

  def send_video(
    self, account: AccountName, jid: str, video: bytes, caption: str = ""
  ) -> Awaitable[None]:
    async def send() -> None:
      if self.fail_with is not None:
        raise WhatsAppSendError(self.fail_with)
      self.sent_videos.append(SentVideo(account=account, jid=jid, video=video, caption=caption))

    return send()

  def send_audio(
    self, account: AccountName, jid: str, audio: bytes, ptt: bool = False
  ) -> Awaitable[None]:
    async def send() -> None:
      if self.fail_with is not None:
        raise WhatsAppSendError(self.fail_with)
      self.sent_audios.append(SentAudio(account=account, jid=jid, audio=audio, ptt=ptt))

    return send()

  def send_document(
    self,
    account: AccountName,
    jid: str,
    document: bytes,
    caption: str = "",
    file_name: str = "",
    mime_type: str = "",
  ) -> Awaitable[None]:
    async def send() -> None:
      if self.fail_with is not None:
        raise WhatsAppSendError(self.fail_with)
      self.sent_documents.append(
        SentDocument(
          account=account,
          jid=jid,
          document=document,
          caption=caption,
          file_name=file_name,
          mime_type=mime_type,
        )
      )

    return send()

  def send_reaction(
    self, account: AccountName, jid: str, message_id: str, sender_jid: str, emoji: str
  ) -> Awaitable[None]:
    async def send() -> None:
      if self.fail_with is not None:
        raise WhatsAppSendError(self.fail_with)
      self.sent_reactions.append(SentReaction(account, jid, message_id, sender_jid, emoji))

    return send()

  def mark_read(
    self,
    account: AccountName,
    jid: str,
    message_ids: str | Sequence[str],
    sender_jid: str,
    *,
    timestamp: datetime | None = None,
  ) -> Awaitable[None]:
    raw_ids = (message_ids,) if isinstance(message_ids, str) else message_ids
    cleaned_ids = tuple(message_id.strip() for message_id in raw_ids if message_id.strip())

    async def send() -> None:
      if self.fail_with is not None:
        raise WhatsAppSendError(self.fail_with)
      if cleaned_ids:
        self.marked_read.append(MarkedRead(account, jid, cleaned_ids, sender_jid, timestamp))

    return send()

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
    async def send() -> None:
      if self.fail_with is not None:
        raise WhatsAppSendError(self.fail_with)
      self.marked_chats_read.append(
        MarkedChatRead(
          account,
          jid,
          last_message_timestamp,
          last_message_id,
          last_message_sender_jid,
          last_message_from_me,
        )
      )

    return send()

  def send_text_from_thread(
    self,
    account: AccountName,
    jid: str,
    text: str,
    timeout: timedelta = timedelta(seconds=30),
  ) -> None:
    raise AssertionError("actions under test should not send from threads")


@dataclass
class FakeClock:
  """A settable clock; `advance` moves it forward."""

  current: datetime = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)

  def __call__(self) -> datetime:
    return self.current

  def advance(self, delta: timedelta) -> None:
    self.current += delta


@dataclass
class FakeMessageHistory:
  """In-memory `MessageHistory` for action unit tests."""

  recorded_messages: list[ChatMessageRecord] = field(default_factory=list)
  recorded_reactions: list[ChatReactionRecord] = field(default_factory=list)
  identifiers_by_account: dict[str, list[str]] = field(default_factory=dict)
  lid_to_phone: dict[str, str] = field(default_factory=dict)

  async def get_latest_message_from_senders(
    self, chat_jid: str, sender_identifiers: Sequence[str], since: datetime
  ) -> ChatMessageRecord | None:
    clean_chat = to_non_agent_device(chat_jid)
    candidates = [
      record
      for record in self.recorded_messages
      if to_non_agent_device(record.chat_jid) == clean_chat and record.created_at >= since
    ]
    for record in reversed(candidates):
      if sender_matches(record.sender_jid, sender_identifiers):
        return record
    return None

  async def get_messages_since(self, chat_jid: str, since: datetime) -> list[ChatMessageRecord]:
    clean_chat = to_non_agent_device(chat_jid)
    return sorted(
      [
        record
        for record in self.recorded_messages
        if to_non_agent_device(record.chat_jid) == clean_chat and record.created_at >= since
      ],
      key=lambda record: record.created_at,
    )

  async def get_reactions_for_message(
    self, chat_jid: str, target_message_id: str
  ) -> list[ChatReactionRecord]:
    clean_chat = to_non_agent_device(chat_jid)
    return [
      record
      for record in self.recorded_reactions
      if to_non_agent_device(record.chat_jid) == clean_chat
      and record.target_message_id == target_message_id
    ]

  async def account_identifiers(self, account: AccountName) -> list[str]:
    key = (account or "primary").strip().lower() or "primary"
    if key in self.identifiers_by_account:
      return list(self.identifiers_by_account[key])
    return [key] if account and account.strip() else []

  async def canonical_sender_id(self, sender_jid: str) -> str:
    clean = to_non_agent_device(sender_jid)
    resolved = self.lid_to_phone.get(clean, clean)
    user, server = split_jid(resolved)
    if user and server != HIDDEN_USER_SERVER:
      return extract_digits(user) or resolved
    return extract_digits(user) or resolved


@dataclass
class FakeContext:
  """An `ActionContext` made of fakes. `storage` must be supplied by the test (e.g. sqlite)."""

  storage: PluginStorage
  defaults: Defaults = field(default_factory=Defaults)
  whatsapp: FakeWhatsApp = field(default_factory=FakeWhatsApp)
  gog: FakeGog = field(default_factory=FakeGog)
  agy: FakeAgy = field(default_factory=FakeAgy)
  alerts: RecordingAlerts = field(default_factory=RecordingAlerts)
  messages: MessageHistory = field(default_factory=FakeMessageHistory)
  now: FakeClock = field(default_factory=FakeClock)
  log: logging.Logger = field(default_factory=lambda: logging.getLogger("waypost.actions.test"))
  home_assistant: FakeHomeAssistant | None = None

  def run_blocking(self, function: Callable[..., _T], /, *args: object) -> Awaitable[_T]:
    return asyncio.to_thread(function, *args)


# ---------------------------------------------------------------------------------------
# P8: git
# ---------------------------------------------------------------------------------------

from waypost.services.git import GitError, RunningCommit  # noqa: E402


class FakeGit:
  """A `GitClient` with scripted answers; records the remote lookups."""

  def __init__(
    self,
    remote: str = "0" * 40,
    status: str = "",
    remote_error: str = "",
    running: RunningCommit | None = None,
  ) -> None:
    self.remote = remote
    self.status = status
    self.remote_error = remote_error
    self.running = running or RunningCommit("0" * 40, dirty=False)
    self.remote_calls: list[tuple[str, str]] = []

  async def running_commit(self) -> RunningCommit:
    return self.running

  async def remote_commit(self, repo_url: str, branch: str) -> str:
    self.remote_calls.append((repo_url, branch))
    if self.remote_error:
      raise GitError(self.remote_error)
    return self.remote

  async def local_status(self, repo_path: str) -> str:
    return self.status
