"""The thin interface between the core and one WhatsApp connection.

`AccountClient`, the router and the sender depend only on `WhatsAppBackend`, never on
neonize. `neonize_backend.py` is the real implementation; `tests/fakes.py` has a fake one.
This is what keeps neonize's quirks (plan §7) in one file and everything else testable.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from waypost.api import DEFAULT_USER_SERVER, extract_digits, split_jid
from waypost.groupcache import GroupRecord


class WhatsAppSendError(Exception):
  """A message could not be sent (not connected, rejected by the server, ...)."""


class WhatsAppDownloadError(Exception):
  """Media could not be downloaded."""


class WhatsAppGroupError(Exception):
  """A WhatsApp group operation failed."""


@dataclass(frozen=True)
class GroupParticipantInfo:
  jid: str
  phone_jid: str = ""
  is_admin: bool = False
  is_super_admin: bool = False
  display_name: str = ""
  error: int = 0


@dataclass(frozen=True)
class GroupDetails:
  jid: str
  name: str
  topic: str = ""
  owner_jid: str = ""
  announce: bool = False
  locked: bool = False
  is_parent: bool = False
  default_membership_approval_mode: str = ""
  linked_parent_jid: str = ""
  is_default_sub: bool = False
  ephemeral_timer_seconds: int = 0
  participants: tuple[GroupParticipantInfo, ...] = ()
  invite_link: str = ""
  pending_requests: tuple[str, ...] = ()
  warnings: tuple[str, ...] = ()


MEMBER_ADD_MODES = frozenset({"admin_add", "all_member_add"})


def normalize_jid(jid: str) -> str:
  """Validate and normalize a full WhatsApp JID string (`user@server`)."""
  cleaned = jid.strip()
  user, server = split_jid(cleaned)
  if not user or not server or "@" not in cleaned:
    raise ValueError(f"not a JID: {jid!r}")
  return f"{user}@{server}"


def normalize_participant_jid(identifier: str) -> str:
  """Normalize a participant JID or phone number into `user@server`."""
  cleaned = identifier.strip()
  if "@" in cleaned:
    return normalize_jid(cleaned)
  digits = extract_digits(cleaned)
  if not digits:
    raise ValueError(f"invalid participant JID or phone number: {identifier!r}")
  return f"{digits}@{DEFAULT_USER_SERVER}"


def validate_create_group_spec(specification: CreateGroupSpec) -> None:
  """Validate group creation parameters before sending requests to WhatsApp."""
  if not specification.name.strip():
    raise ValueError("group name cannot be empty")
  for participant in specification.participants:
    normalize_participant_jid(participant)
  if specification.linked_parent is not None:
    normalize_jid(specification.linked_parent)


def validate_group_update(update: GroupSettingsUpdate) -> None:
  """Validate group configuration parameters before applying changes."""
  if update.name is not None and not update.name.strip():
    raise ValueError("group name cannot be empty")
  if update.member_add_mode is not None and update.member_add_mode not in MEMBER_ADD_MODES:
    allowed = ", ".join(sorted(MEMBER_ADD_MODES))
    raise ValueError(f"invalid member_add_mode {update.member_add_mode!r} (expected: {allowed})")
  if update.disappearing_timer_seconds is not None and update.disappearing_timer_seconds < 0:
    raise ValueError("disappearing_timer_seconds cannot be negative")
  if update.photo_path is not None and update.photo_bytes is not None:
    raise ValueError("specify either photo_path or photo_base64, not both")
  if update.photo_path is not None:
    if not update.photo_path.strip():
      raise ValueError("photo_path cannot be empty")
    if not Path(update.photo_path).is_file():
      raise ValueError(f"photo_path does not exist or is not a file: {update.photo_path!r}")
  if update.photo_bytes is not None and not update.photo_bytes:
    raise ValueError("group photo bytes cannot be empty")
  for field_values in (
    update.add_participants,
    update.remove_participants,
    update.promote_participants,
    update.demote_participants,
    update.approve_requests,
    update.reject_requests,
  ):
    for participant in field_values:
      normalize_participant_jid(participant)
  for parent_jid in (update.link_parent, update.unlink_parent):
    if parent_jid is not None:
      normalize_jid(parent_jid)
  for subgroup_jid in (*update.link_subgroups, *update.unlink_subgroups):
    normalize_jid(subgroup_jid)


@dataclass(frozen=True)
class CreateGroupSpec:
  name: str
  participants: tuple[str, ...] = ()
  linked_parent: str | None = None
  is_parent: bool = False
  default_membership_approval_mode: str = ""


@dataclass(frozen=True)
class GroupSettingsUpdate:
  name: str | None = None
  topic: str | None = None
  announce: bool | None = None
  locked: bool | None = None
  join_approval_mode: bool | None = None
  member_add_mode: str | None = None
  photo_path: str | None = None
  photo_bytes: bytes | None = None
  disappearing_timer_seconds: int | None = None
  add_participants: tuple[str, ...] = ()
  remove_participants: tuple[str, ...] = ()
  promote_participants: tuple[str, ...] = ()
  demote_participants: tuple[str, ...] = ()
  approve_requests: tuple[str, ...] = ()
  reject_requests: tuple[str, ...] = ()
  link_parent: str | None = None
  unlink_parent: str | None = None
  link_subgroups: tuple[str, ...] = ()
  unlink_subgroups: tuple[str, ...] = ()

  def has_changes(self) -> bool:
    scalar_fields = (
      self.name,
      self.topic,
      self.announce,
      self.locked,
      self.join_approval_mode,
      self.member_add_mode,
      self.photo_path,
      self.photo_bytes,
      self.disappearing_timer_seconds,
      self.link_parent,
      self.unlink_parent,
    )
    sequence_fields = (
      self.add_participants,
      self.remove_participants,
      self.promote_participants,
      self.demote_participants,
      self.approve_requests,
      self.reject_requests,
      self.link_subgroups,
      self.unlink_subgroups,
    )
    return any(value is not None for value in scalar_fields) or any(sequence_fields)


@dataclass(frozen=True)
class RawMessage:
  """A received message as the router needs it: neonize's `MessageEv` with JIDs as strings."""

  id: str
  chat_jid: str
  sender_jid: str
  sender_alt_jid: str  # the phone-number JID when the sender is a LID (and vice versa), or ""
  push_name: str
  timestamp: datetime  # tz-aware
  is_group: bool
  content: Any  # the waE2E `Message` protobuf
  is_from_me: bool = False


@dataclass(frozen=True)
class ContactDetails:
  """A saved contact (empty strings when a name is not set)."""

  full_name: str = ""
  first_name: str = ""
  business_name: str = ""
  push_name: str = ""


@dataclass(frozen=True)
class GroupNameChange:
  jid: str
  new_name: str  # "" when the event did not rename the group
  deleted: bool


@dataclass(frozen=True)
class JoinedGroupInfo:
  jid: str
  name: str
  is_parent: bool


@dataclass(frozen=True)
class SendResult:
  """Metadata returned after sending a WhatsApp message."""

  message_id: str = ""
  timestamp: datetime | None = None


@dataclass
class BackendListener:
  """Async callbacks a backend invokes on the service event loop. Unset ones are skipped."""

  on_connected: Callable[[], Awaitable[None]] | None = None
  on_disconnected: Callable[[], Awaitable[None]] | None = None
  on_logged_out: Callable[[str], Awaitable[None]] | None = None
  on_stream_replaced: Callable[[], Awaitable[None]] | None = None
  on_paired: Callable[[], Awaitable[None]] | None = None
  on_message: Callable[[RawMessage], Awaitable[None]] | None = None
  on_group_info: Callable[[GroupNameChange], Awaitable[None]] | None = None
  on_joined_group: Callable[[JoinedGroupInfo], Awaitable[None]] | None = None


class WhatsAppBackend(Protocol):
  """One account's connection. All methods run on the service event loop."""

  def set_listener(self, listener: BackendListener) -> None:
    """Register callbacks. Must be called before `connect`."""
    ...

  async def connect(self) -> None:
    """Start (or restart) the connection. Does not wait for it to be established."""
    ...

  async def disconnect(self) -> None: ...

  async def stop(self) -> None:
    """Disconnect for good and release the connection's resources."""
    ...

  async def is_connected(self) -> bool: ...

  async def is_logged_in(self) -> bool:
    """True once this account is paired (it has a stored device identity)."""
    ...

  async def send_text(self, jid: str, text: str) -> SendResult:
    """Send a plain `conversation` message. Raises `WhatsAppSendError`."""
    ...

  async def send_image(self, jid: str, image: bytes, caption: str = "") -> SendResult:
    """Send an image message from raw bytes. Raises `WhatsAppSendError`."""
    ...

  async def send_video(self, jid: str, video: bytes, caption: str = "") -> SendResult:
    """Send a video message from raw bytes. Raises `WhatsAppSendError`."""
    ...

  async def send_audio(self, jid: str, audio: bytes, ptt: bool = False) -> SendResult:
    """Send an audio or voice (ptt) message from raw bytes. Raises `WhatsAppSendError`."""
    ...

  async def send_document(
    self,
    jid: str,
    document: bytes,
    caption: str = "",
    file_name: str = "",
    mime_type: str = "",
  ) -> SendResult:
    """Send a document message from raw bytes. Raises `WhatsAppSendError`."""
    ...

  async def send_reaction(
    self, jid: str, message_id: str, sender_jid: str, emoji: str
  ) -> SendResult:
    """React to a message with an emoji. Raises `WhatsAppSendError`."""
    ...

  async def mark_read(
    self,
    chat_jid: str,
    message_ids: Sequence[str],
    sender_jid: str,
    timestamp: datetime | None = None,
  ) -> None:
    """Send read receipts for `message_ids` from `sender_jid` in `chat_jid`.

    Raises `WhatsAppSendError`.
    """
    ...

  async def mark_chat_read(
    self,
    chat_jid: str,
    *,
    last_message_timestamp: datetime | None = None,
    last_message_id: str = "",
    last_message_sender_jid: str = "",
    last_message_from_me: bool = False,
  ) -> None:
    """Mark an entire chat/thread as read via app-state sync. Raises `WhatsAppSendError`."""
    ...

  async def download_media(self, kind: str, media: Any) -> bytes:
    """Download the media sub-message `media` found in field `kind` (e.g. "imageMessage").

    Raises `WhatsAppDownloadError`.
    """
    ...

  async def group_name(self, jid: str) -> str:
    """The group's subject, or "" when it cannot be fetched."""
    ...

  async def contact(self, jid: str) -> ContactDetails | None:
    """The saved contact for `jid`, or None when there is none."""
    ...

  async def phone_jid_for_lid(self, lid_jid: str) -> str | None:
    """The phone-number JID behind a LID, if the store knows it."""
    ...

  async def own_jid(self) -> str:
    """This account's own JID, or "" when it is not known (not paired or not started)."""
    ...

  async def own_lid(self) -> str:
    """This account's own LID, or "" when it is not known (not paired or not started)."""
    ...

  async def fetch_groups(self) -> list[GroupRecord]:
    """Every joined group, live from the server, with community subgroups filled in."""
    ...

  async def get_group_details(
    self,
    jid: str,
    *,
    include_invite_link: bool = False,
    include_requests: bool = False,
  ) -> GroupDetails:
    """Detailed live metadata for a single group. Raises `WhatsAppGroupError`."""
    ...

  async def create_group(self, specification: CreateGroupSpec) -> GroupDetails:
    """Create a group (or community / community subgroup). Raises `WhatsAppGroupError`."""
    ...

  async def configure_group(self, jid: str, update: GroupSettingsUpdate) -> GroupDetails:
    """Apply settings, participant updates, and community links to `jid`."""
    ...

  async def get_group_invite_link(self, jid: str, *, revoke: bool = False) -> str:
    """Get or revoke a group's invite link. Raises `WhatsAppGroupError`."""
    ...

  async def leave_group(self, jid: str) -> None:
    """Leave a group. Raises `WhatsAppGroupError`."""
    ...

  async def join_group_with_link(self, code: str) -> str:
    """Join a group via invite code or URL; returns the joined group's JID."""
    ...
