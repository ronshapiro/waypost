"""The real `WhatsAppBackend`, over neonize's async client. The only module that uses neonize.

Every neonize quirk from plan §7 / `docs/neonize-notes.md` is handled here:

- event handlers are registered before `connect()` and wrapped so exceptions are logged
  (neonize silently drops them);
- `is_connected` / `is_logged_in` are properties returning awaitables, and must not be read
  before `connect()` (a nil-pointer panic in Go);
- text is sent as `Message(conversation=...)`, never as a `str`;
- media is downloaded by re-wrapping the sub-message found by `unwrap` as a top-level field.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from neonize.aioze.client import ClientFactory, NewAClient
from neonize.aioze.events import (
  ConnectedEv,
  DisconnectedEv,
  GroupInfoEv,
  JoinedGroupEv,
  LoggedOutEv,
  MessageEv,
  PairStatusEv,
  StreamReplacedEv,
)
from neonize.proto.Neonize_pb2 import (
  JID,
  GroupLinkedParent,
  GroupParent,
  MutationInfo,
  PatchInfo,
)
from neonize.proto.waCommon.WACommon_pb2 import MessageKey
from neonize.proto.waCompanionReg.WAWebProtobufsCompanionReg_pb2 import DeviceProps
from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message
from neonize.proto.waSyncAction.WAWebProtobufSyncAction_pb2 import (
  MarkChatAsReadAction,
  SyncActionMessage,
  SyncActionMessageRange,
  SyncActionValue,
)
from neonize.utils.enum import (
  GroupMemberAddMode,
  ParticipantChange,
  ParticipantRequestChange,
  ReceiptType,
)
from neonize.utils.jid import Jid2String, build_jid

from waypost.api import is_group, split_jid
from waypost.groupcache import GroupRecord, SubgroupRecord
from waypost.whatsapp.backend import (
  BackendListener,
  ContactDetails,
  CreateGroupSpec,
  GroupDetails,
  GroupNameChange,
  GroupParticipantInfo,
  GroupSettingsUpdate,
  JoinedGroupInfo,
  RawMessage,
  SendResult,
  WhatsAppBackend,
  WhatsAppDownloadError,
  WhatsAppGroupError,
  WhatsAppSendError,
  normalize_jid,
  normalize_participant_jid,
  validate_create_group_spec,
  validate_group_update,
)

log = logging.getLogger(__name__)

QrCallback = Callable[[bytes], Awaitable[None]]

# neonize's download_any only looks at top-level fields, and a push-to-talk video is a
# VideoMessage, so it is re-wrapped as `videoMessage`.
_DOWNLOAD_FIELD = {"ptvMessage": "videoMessage"}


def to_neonize_jid(jid: str) -> JID:
  user, server = split_jid(normalize_jid(jid))
  return build_jid(user, server)


def to_participant_neonize_jid(identifier: str) -> JID:
  return to_neonize_jid(normalize_participant_jid(identifier))


def from_neonize_jid(jid: JID) -> str:
  return Jid2String(jid) if jid.User else ""


def is_session_stored(db_path: str) -> bool:
  """True if the session DB already holds a paired device (without creating the file)."""
  if not Path(db_path).exists():
    return False
  return len(ClientFactory.get_all_devices_from_db(db_path)) > 0


class NeonizeBackend(WhatsAppBackend):
  def __init__(self, db_path: str, account_name: str, device_name: str) -> None:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    # DeviceProps is only sent when pairing; it is a process-wide global in whatsmeow, so
    # every client must pass the same value.
    props = DeviceProps(os=device_name, platformType=DeviceProps.DESKTOP)
    self._client = NewAClient(db_path, uuid=account_name, props=props)
    self._account_name = account_name
    self._started = False
    self._disconnected = False

  # --- registration ----------------------------------------------------------------------

  def set_qr_callback(self, callback: QrCallback) -> None:
    """For pairing: called with the QR payload, again on every rotation. Before `connect`."""

    async def on_qr(_client: NewAClient, data: bytes) -> None:
      await callback(data)

    self._client.qr(on_qr)

  def set_listener(self, listener: BackendListener) -> None:
    self._register(ConnectedEv, listener.on_connected)
    self._register(DisconnectedEv, listener.on_disconnected)
    self._register(StreamReplacedEv, listener.on_stream_replaced)
    self._register(PairStatusEv, listener.on_paired)
    # Bound to locals so the lambdas keep the non-None callback (and type checkers see that).
    if (on_logged_out := listener.on_logged_out) is not None:
      self._register(LoggedOutEv, lambda event: on_logged_out(str(event.Reason)), with_event=True)
    if (on_message := listener.on_message) is not None:
      self._register(MessageEv, lambda event: on_message(_raw_message(event)), with_event=True)
    if (on_group_info := listener.on_group_info) is not None:
      self._register(
        GroupInfoEv, lambda event: on_group_info(_group_change(event)), with_event=True
      )
    if (on_joined_group := listener.on_joined_group) is not None:
      self._register(
        JoinedGroupEv, lambda event: on_joined_group(_joined_group(event)), with_event=True
      )

  def _register(
    self,
    event_type: Any,
    callback: Callable[..., Awaitable[None]] | None,
    *,
    with_event: bool = False,
  ) -> None:
    if callback is None:
      return
    name = getattr(event_type, "__name__", str(event_type))

    async def handler(_client: NewAClient, event: Any) -> None:
      # neonize drops exceptions raised here without a trace, so log them ourselves.
      try:
        await (callback(event) if with_event else callback())
      except Exception:
        log.exception("[%s] Error in %s handler", self._account_name, name)

    self._client.event(event_type)(handler)

  # --- connection ------------------------------------------------------------------------

  async def connect(self) -> None:
    task = self._client.connect_task if self._started else None
    if task is not None and not task.done():
      if await self.is_connected():
        self._disconnected = False
        return
      if not self._disconnected:
        # whatsmeow's own auto-reconnection loop is active. Avoid stopping and restarting
        # the client on transient disconnects, which leaks SQLite container handles.
        return
      # We previously called disconnect() explicitly (e.g. pause). Restart cleanly so
      # pause/unpause reconnects.
      await self._client.stop()
      with contextlib.suppress(Exception, asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    await self._client.connect()
    self._started = True
    self._disconnected = False

  async def disconnect(self) -> None:
    if self._started:
      self._disconnected = True
      await self._client.disconnect()

  async def stop(self) -> None:
    if self._started:
      self._disconnected = False
      await self._client.stop()
      self._started = False

  async def is_connected(self) -> bool:
    return self._started and bool(await self._awaitable_property("is_connected"))

  async def is_logged_in(self) -> bool:
    return self._started and bool(await self._awaitable_property("is_logged_in"))

  def _awaitable_property(self, name: str) -> Awaitable[bool]:
    """neonize types these properties as `bool`, but at runtime they return awaitables."""
    return getattr(self._client, name)

  async def wait_connect_finished(self) -> None:
    """Returns when the Go connection call ends (for pairing: the QR codes all expired)."""
    task: Any = self._client.connect_task
    with contextlib.suppress(Exception):
      await task

  # --- operations ------------------------------------------------------------------------

  async def send_text(self, jid: str, text: str) -> SendResult:
    # Not a bare str: neonize would send extendedTextMessage and parse @mentions.
    return await _run_send(
      self._client.send_message(to_neonize_jid(jid), Message(conversation=text))
    )

  async def send_image(self, jid: str, image: bytes, caption: str = "") -> SendResult:
    return await _run_send(
      self._client.send_image(to_neonize_jid(jid), image, caption=caption or None)
    )

  async def send_video(self, jid: str, video: bytes, caption: str = "") -> SendResult:
    return await _run_send(
      self._client.send_video(to_neonize_jid(jid), video, caption=caption or None)
    )

  async def send_audio(self, jid: str, audio: bytes, ptt: bool = False) -> SendResult:
    return await _run_send(self._client.send_audio(to_neonize_jid(jid), audio, ptt=ptt))

  async def send_document(
    self,
    jid: str,
    document: bytes,
    caption: str = "",
    file_name: str = "",
    mime_type: str = "",
  ) -> SendResult:
    return await _run_send(
      self._client.send_document(
        to_neonize_jid(jid),
        document,
        caption=caption or None,
        filename=file_name or None,
        mimetype=mime_type or None,
      )
    )

  async def send_reaction(
    self, jid: str, message_id: str, sender_jid: str, emoji: str
  ) -> SendResult:
    async def send() -> Any:
      chat = to_neonize_jid(jid)
      reaction = await self._client.build_reaction(
        chat, to_neonize_jid(sender_jid), message_id, emoji
      )
      return await self._client.send_message(chat, reaction)

    return await _run_send(send())

  async def mark_read(
    self,
    chat_jid: str,
    message_ids: Sequence[str],
    sender_jid: str,
    timestamp: datetime | None = None,
  ) -> None:
    cleaned_message_ids = [message_id.strip() for message_id in message_ids if message_id.strip()]
    if not cleaned_message_ids:
      return
    chat = to_neonize_jid(chat_jid)
    sender = to_neonize_jid(sender_jid or chat_jid)
    timestamp_seconds = int(timestamp.timestamp()) if timestamp is not None else None
    try:
      await self._client.mark_read(
        *cleaned_message_ids,
        chat=chat,
        sender=sender,
        receipt=ReceiptType.READ,
        timestamp=timestamp_seconds,
      )
    except Exception as error:
      raise WhatsAppSendError(str(error) or type(error).__name__) from error

  async def mark_chat_read(
    self,
    chat_jid: str,
    *,
    last_message_timestamp: datetime | None = None,
    last_message_id: str = "",
    last_message_sender_jid: str = "",
    last_message_from_me: bool = False,
  ) -> None:
    patch = _build_mark_chat_read_patch(
      chat_jid,
      last_message_timestamp=last_message_timestamp,
      last_message_id=last_message_id,
      last_message_sender_jid=last_message_sender_jid,
      last_message_from_me=last_message_from_me,
    )
    try:
      await self._client.send_app_state(patch)
    except Exception as error:
      raise WhatsAppSendError(str(error) or type(error).__name__) from error

  async def download_media(self, kind: str, media: Any) -> bytes:
    field = _DOWNLOAD_FIELD.get(kind, kind)
    try:
      return await self._client.download_any(Message(**{field: media}))
    except Exception as error:
      raise WhatsAppDownloadError(str(error) or type(error).__name__) from error

  async def group_name(self, jid: str) -> str:
    info = await self._client.get_group_info(to_neonize_jid(jid))
    return info.GroupName.Name

  async def contact(self, jid: str) -> ContactDetails | None:
    info = await self._client.contact.get_contact(to_neonize_jid(jid))
    if not info.Found:
      return None
    return ContactDetails(
      full_name=info.FullName,
      first_name=info.FirstName,
      business_name=info.BusinessName,
      push_name=info.PushName,
    )

  async def phone_jid_for_lid(self, lid_jid: str) -> str | None:
    found = await self._client.get_pn_from_lid(to_neonize_jid(lid_jid))
    return from_neonize_jid(found) or None

  async def own_jid(self) -> str:
    if not self._started:
      return ""
    try:
      me = await self._client.get_me()
    except Exception:
      return ""
    return from_neonize_jid(me.JID)

  async def own_lid(self) -> str:
    if not self._started:
      return ""
    try:
      me = await self._client.get_me()
    except Exception:
      return ""
    return from_neonize_jid(me.LID)

  async def fetch_groups(self) -> list[GroupRecord]:
    """Port of Go `groupcache.FetchGroups`."""
    groups: list[GroupRecord] = []
    for joined in await self._client.get_joined_groups():
      groups.append(await self._group_record(joined))
    return groups

  async def _group_record(self, joined: Any) -> GroupRecord:
    jid = from_neonize_jid(joined.JID)
    name = joined.GroupName.Name
    is_parent = joined.GroupParent.IsParent
    if not name:
      # The joined-groups list sometimes omits the subject; ask for the group itself.
      with contextlib.suppress(Exception):
        info = await self._client.get_group_info(joined.JID)
        name = info.GroupName.Name or name
        is_parent = is_parent or info.GroupParent.IsParent
    subgroups: tuple[SubgroupRecord, ...] = ()
    if is_parent:
      try:
        targets = await self._client.get_sub_groups(joined.JID)
      except Exception as error:
        log.warning(
          "[%s Warning] Could not fetch subgroups of %s: %s", self._account_name, jid, error
        )
      else:
        subgroups = tuple(
          SubgroupRecord(jid, from_neonize_jid(target.JID), target.GroupName.Name)
          for target in targets
        )
    return GroupRecord(jid=jid, name=name, is_parent=is_parent, subgroups=subgroups)

  async def get_group_details(
    self,
    jid: str,
    *,
    include_invite_link: bool = False,
    include_requests: bool = False,
  ) -> GroupDetails:
    target_jid = to_neonize_jid(jid)
    info = await _run_group_operation("fetch group info", self._client.get_group_info(target_jid))
    invite_link = ""
    if include_invite_link:
      invite_link = await _run_group_operation(
        "fetch group invite link", self._client.get_group_invite_link(target_jid, revoke=False)
      )
    pending_requests: tuple[str, ...] = ()
    if include_requests:
      requests = await _run_group_operation(
        "fetch group join requests", self._client.get_group_request_participants(target_jid)
      )
      pending_requests = tuple(
        request_jid
        for request in requests
        if (request_jid := from_neonize_jid(request.Participant))
      )
    return _group_details(info, invite_link=invite_link, pending_requests=pending_requests)

  async def create_group(self, specification: CreateGroupSpec) -> GroupDetails:
    validate_create_group_spec(specification)
    participants = [
      to_participant_neonize_jid(participant) for participant in specification.participants
    ]
    linked_parent = (
      GroupLinkedParent(LinkedParentJID=to_neonize_jid(specification.linked_parent))
      if specification.linked_parent is not None
      else None
    )
    group_parent = None
    if specification.is_parent or specification.default_membership_approval_mode:
      group_parent = GroupParent(
        IsParent=True,
        DefaultMembershipApprovalMode=specification.default_membership_approval_mode,
      )
    info = await _run_group_operation(
      "create group",
      self._client.create_group(
        specification.name,
        participants=participants,
        linked_parent=linked_parent,
        group_parent=group_parent,
      ),
    )
    warnings = _collect_participant_warnings("add participant", info.Participants)
    return _group_details(info, warnings=tuple(warnings))

  async def configure_group(self, jid: str, update: GroupSettingsUpdate) -> GroupDetails:
    target_jid = to_neonize_jid(jid)
    validate_group_update(update)
    warnings = await self._apply_participant_updates(target_jid, update)
    await self._apply_group_settings(target_jid, update)
    await self._apply_community_links(target_jid, update)
    info = await _run_group_operation(
      "fetch updated group info", self._client.get_group_info(target_jid)
    )
    return _group_details(info, warnings=tuple(warnings))

  async def _apply_participant_updates(
    self, target_jid: JID, update: GroupSettingsUpdate
  ) -> list[str]:
    warnings: list[str] = []
    participant_operations = (
      (update.add_participants, ParticipantChange.ADD, "add participants"),
      (update.promote_participants, ParticipantChange.PROMOTE, "promote participants"),
      (update.demote_participants, ParticipantChange.DEMOTE, "demote participants"),
      (update.remove_participants, ParticipantChange.REMOVE, "remove participants"),
    )
    for targets, change, label in participant_operations:
      if not targets:
        continue
      participant_jids = [to_participant_neonize_jid(target) for target in targets]
      changed = await _run_group_operation(
        label, self._client.update_group_participants(target_jid, participant_jids, change)
      )
      warnings.extend(_collect_participant_warnings(label, changed))

    request_operations = (
      (update.approve_requests, ParticipantRequestChange.APPROVE, "approve join requests"),
      (update.reject_requests, ParticipantRequestChange.REJECT, "reject join requests"),
    )
    for targets, change, label in request_operations:
      if not targets:
        continue
      participant_jids = [to_participant_neonize_jid(target) for target in targets]
      changed = await _run_group_operation(
        label,
        self._client.update_group_request_participants(target_jid, participant_jids, change),
      )
      warnings.extend(_collect_participant_warnings(label, changed))
    return warnings

  async def _apply_group_settings(self, target_jid: JID, update: GroupSettingsUpdate) -> None:
    if update.name is not None:
      await _run_group_operation(
        "set group name", self._client.set_group_name(target_jid, update.name)
      )
    if update.topic is not None:
      await _run_group_operation(
        "set group topic", self._client.set_group_topic(target_jid, "", "", update.topic)
      )
    if update.announce is not None:
      await _run_group_operation(
        "set group announce mode", self._client.set_group_announce(target_jid, update.announce)
      )
    if update.locked is not None:
      await _run_group_operation(
        "set group locked mode", self._client.set_group_locked(target_jid, update.locked)
      )
    if update.join_approval_mode is not None:
      await _run_group_operation(
        "set group join approval mode",
        self._client.set_group_join_approval_mode(target_jid, update.join_approval_mode),
      )
    if update.member_add_mode is not None:
      await _run_group_operation(
        "set group member add mode",
        self._client.set_group_member_add_mode(
          target_jid, GroupMemberAddMode(update.member_add_mode)
        ),
      )
    if update.disappearing_timer_seconds is not None:
      await _run_group_operation(
        "set group disappearing timer",
        self._client.set_disappearing_timer(
          target_jid, timedelta(seconds=update.disappearing_timer_seconds)
        ),
      )
    photo_bytes = update.photo_bytes
    if photo_bytes is None and update.photo_path is not None:
      photo_bytes = await asyncio.to_thread(Path(update.photo_path).read_bytes)
    if photo_bytes is not None:
      await _run_group_operation(
        "set group photo", self._client.set_group_photo(target_jid, photo_bytes)
      )

  async def _apply_community_links(self, target_jid: JID, update: GroupSettingsUpdate) -> None:
    if update.link_parent is not None:
      await _run_group_operation(
        "link group to parent",
        self._client.link_group(to_neonize_jid(update.link_parent), target_jid),
      )
    if update.unlink_parent is not None:
      await _run_group_operation(
        "unlink group from parent",
        self._client.unlink_group(to_neonize_jid(update.unlink_parent), target_jid),
      )
    for subgroup_jid in update.link_subgroups:
      await _run_group_operation(
        f"link subgroup {subgroup_jid}",
        self._client.link_group(target_jid, to_neonize_jid(subgroup_jid)),
      )
    for subgroup_jid in update.unlink_subgroups:
      await _run_group_operation(
        f"unlink subgroup {subgroup_jid}",
        self._client.unlink_group(target_jid, to_neonize_jid(subgroup_jid)),
      )

  async def get_group_invite_link(self, jid: str, *, revoke: bool = False) -> str:
    return await _run_group_operation(
      "get group invite link",
      self._client.get_group_invite_link(to_neonize_jid(jid), revoke=revoke),
    )

  async def leave_group(self, jid: str) -> None:
    await _run_group_operation("leave group", self._client.leave_group(to_neonize_jid(jid)))

  async def join_group_with_link(self, code: str) -> str:
    cleaned = code.strip()
    if not cleaned:
      raise ValueError("invite code or link cannot be empty")
    joined = await _run_group_operation(
      "join group with link", self._client.join_group_with_link(cleaned)
    )
    return from_neonize_jid(joined)


async def _run_send(coroutine: Awaitable[Any]) -> SendResult:
  try:
    response = await coroutine
  except Exception as error:
    raise WhatsAppSendError(str(error) or type(error).__name__) from error
  return SendResult(
    message_id=response.ID,
    timestamp=_parse_send_timestamp(response.Timestamp),
  )


async def _run_group_operation[Result](action: str, coroutine: Awaitable[Result]) -> Result:
  try:
    return await coroutine
  except ValueError:
    raise
  except Exception as error:
    detail = str(error) or type(error).__name__
    raise WhatsAppGroupError(f"{action} failed: {detail}") from error


def _collect_participant_warnings(action: str, entries: Iterable[Any]) -> list[str]:
  warnings: list[str] = []
  for entry in entries:
    if not entry.Error:
      continue
    target = from_neonize_jid(entry.JID) or from_neonize_jid(entry.PhoneNumber) or "unknown"
    message = f"{action} for {target} failed with WhatsApp error {entry.Error}"
    if entry.HasField("AddRequest") and entry.AddRequest.Code:
      message += f" (invite code: {entry.AddRequest.Code})"
    warnings.append(message)
  return warnings


def _group_details(
  info: Any,
  *,
  invite_link: str = "",
  pending_requests: tuple[str, ...] = (),
  warnings: tuple[str, ...] = (),
) -> GroupDetails:
  participants = tuple(
    GroupParticipantInfo(
      jid=from_neonize_jid(participant.JID),
      phone_jid=from_neonize_jid(participant.PhoneNumber),
      is_admin=participant.IsAdmin,
      is_super_admin=participant.IsSuperAdmin,
      display_name=participant.DisplayName,
      error=participant.Error,
    )
    for participant in info.Participants
  )
  topic = "" if info.GroupTopic.TopicDeleted else info.GroupTopic.Topic
  ephemeral_seconds = (
    info.GroupEphemeral.DisappearingTimer if info.GroupEphemeral.IsEphemeral else 0
  )
  return GroupDetails(
    jid=from_neonize_jid(info.JID),
    name=info.GroupName.Name,
    topic=topic,
    owner_jid=from_neonize_jid(info.OwnerJID),
    announce=info.GroupAnnounce.IsAnnounce,
    locked=info.GroupLocked.isLocked,
    is_parent=info.GroupParent.IsParent,
    default_membership_approval_mode=info.GroupParent.DefaultMembershipApprovalMode,
    linked_parent_jid=from_neonize_jid(info.GroupLinkedParent.LinkedParentJID),
    is_default_sub=info.GroupIsDefaultSub.IsDefaultSubGroup,
    ephemeral_timer_seconds=ephemeral_seconds,
    participants=participants,
    invite_link=invite_link,
    pending_requests=pending_requests,
    warnings=warnings,
  )


def _parse_send_timestamp(raw_timestamp: int) -> datetime | None:
  if raw_timestamp <= 0:
    return None
  seconds = raw_timestamp / 1000 if raw_timestamp >= 1_000_000_000_000 else raw_timestamp
  return datetime.fromtimestamp(seconds, tz=UTC)


def _build_mark_chat_read_patch(
  chat_jid: str,
  *,
  last_message_timestamp: datetime | None = None,
  last_message_id: str = "",
  last_message_sender_jid: str = "",
  last_message_from_me: bool = False,
  now_nanoseconds: int | None = None,
) -> PatchInfo:
  """Build the App State Sync `PatchInfo` protobuf that marks a chat as read across devices.

  WhatsApp has two distinct "read" operations:
  - `client.mark_read(...)` sends read receipts for specific message IDs (blue ticks).
  - Marking an entire chat/thread as read (clearing its unread badge across linked devices
    without needing every message ID) is an App State Sync mutation (`markChatAsRead` in the
    `regular_low` collection), the same mechanism WhatsApp uses to sync pin/archive/mute state.

  `whatsmeow` provides `appstate.BuildMarkChatAsRead` (in `appstate/encode.go`) to construct
  this mutation, but `neonize` does not wrap that helper — it only exposes the raw
  `client.send_app_state(PatchInfo)` call. This function constructs the equivalent `PatchInfo`
  protobuf payload in Python.

  Note: `goneonize`'s `DecodePatchInfo` dereferences `PatchInfo.Timestamp` without a nil check
  and interprets it as Unix nanoseconds (`time.Unix(0, *patchInfo.Timestamp)`), so `Timestamp`
  must always be populated.
  """
  normalized_chat_jid = normalize_jid(chat_jid)
  current_nanoseconds = time.time_ns() if now_nanoseconds is None else now_nanoseconds
  current_milliseconds = current_nanoseconds // 1_000_000
  last_timestamp_seconds = (
    int(last_message_timestamp.timestamp())
    if last_message_timestamp is not None
    else current_nanoseconds // 1_000_000_000
  )
  cleaned_message_id = last_message_id.strip()
  if cleaned_message_id:
    participant = (
      normalize_jid(last_message_sender_jid)
      if not last_message_from_me
      and is_group(normalized_chat_jid)
      and last_message_sender_jid.strip()
      else None
    )
    message_key = MessageKey(
      remoteJID=normalized_chat_jid,
      fromMe=last_message_from_me,
      ID=cleaned_message_id,
      participant=participant,
    )
    message_range = SyncActionMessageRange(
      lastMessageTimestamp=last_timestamp_seconds,
      messages=[SyncActionMessage(key=message_key, timestamp=last_timestamp_seconds)],
    )
  else:
    message_range = SyncActionMessageRange(lastMessageTimestamp=last_timestamp_seconds)

  return PatchInfo(
    Timestamp=current_nanoseconds,
    Type=PatchInfo.WAPatchName.REGULAR_LOW,
    Mutations=[
      MutationInfo(
        Index=["markChatAsRead", normalized_chat_jid],
        Version=3,
        Value=SyncActionValue(
          timestamp=current_milliseconds,
          markChatAsReadAction=MarkChatAsReadAction(read=True, messageRange=message_range),
        ),
      )
    ],
  )


def _raw_message(event: Any) -> RawMessage:
  info = event.Info
  source = info.MessageSource
  return RawMessage(
    id=info.ID,
    chat_jid=from_neonize_jid(source.Chat),
    sender_jid=from_neonize_jid(source.Sender),
    sender_alt_jid=from_neonize_jid(source.SenderAlt),
    push_name=info.Pushname,
    timestamp=datetime.fromtimestamp(info.Timestamp / 1000, tz=UTC),  # Unix milliseconds
    is_group=source.IsGroup,
    content=event.Message,
    is_from_me=source.IsFromMe,
  )


def _group_change(event: Any) -> GroupNameChange:
  return GroupNameChange(
    jid=from_neonize_jid(event.JID),
    new_name=event.Name.Name if event.HasField("Name") else "",
    deleted=event.HasField("Delete"),
  )


def _joined_group(event: Any) -> JoinedGroupInfo:
  group = event.GroupInfo
  return JoinedGroupInfo(
    jid=from_neonize_jid(group.JID),
    name=group.GroupName.Name,
    is_parent=group.GroupParent.IsParent,
  )
