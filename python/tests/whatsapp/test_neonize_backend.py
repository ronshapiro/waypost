"""Offline checks of the neonize adapter's conversions (no connection is made)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from neonize.proto.Neonize_pb2 import (
  JID,
  GroupInfo,
  GroupInfoEvent,
  GroupParticipant,
  GroupParticipantRequest,
  PatchInfo,
)
from neonize.proto.Neonize_pb2 import Message as MessageEv
from neonize.utils.enum import (
  GroupMemberAddMode,
  ParticipantChange,
  ParticipantRequestChange,
  ReceiptType,
)

from waypost.whatsapp import neonize_backend as backend_module
from waypost.whatsapp.backend import (
  CreateGroupSpec,
  GroupSettingsUpdate,
  WhatsAppGroupError,
  WhatsAppSendError,
  normalize_jid,
  normalize_participant_jid,
  validate_group_update,
)
from waypost.whatsapp.neonize_backend import (
  NeonizeBackend,
  from_neonize_jid,
  is_session_stored,
  to_neonize_jid,
)


def test_jid_round_trip():
  jid = to_neonize_jid("123456789@g.us")
  assert (jid.User, jid.Server) == ("123456789", "g.us")
  assert from_neonize_jid(jid) == "123456789@g.us"


def test_empty_jid_converts_to_empty_string():
  assert from_neonize_jid(JID()) == ""


def test_message_event_conversion():
  event = MessageEv()
  event.Info.ID = "ABC"
  event.Info.Pushname = "Pat"
  event.Info.Timestamp = 1_772_366_400_000  # Unix milliseconds
  event.Info.MessageSource.Chat.User = "1203"
  event.Info.MessageSource.Chat.Server = "g.us"
  event.Info.MessageSource.Sender.User = "99"
  event.Info.MessageSource.Sender.Server = "lid"
  event.Info.MessageSource.SenderAlt.User = "972501234567"
  event.Info.MessageSource.SenderAlt.Server = "s.whatsapp.net"
  event.Info.MessageSource.IsGroup = True
  event.Info.MessageSource.IsFromMe = True
  event.Message.conversation = "hello"

  raw = backend_module._raw_message(event)  # pyright: ignore[reportPrivateUsage]
  assert raw.id == "ABC"
  assert raw.chat_jid == "1203@g.us"
  assert raw.sender_jid == "99@lid"
  assert raw.sender_alt_jid == "972501234567@s.whatsapp.net"
  assert raw.push_name == "Pat"
  assert raw.timestamp == datetime.fromtimestamp(1_772_366_400, tz=UTC)
  assert raw.is_group
  assert raw.is_from_me
  assert raw.content.conversation == "hello"


def test_group_info_event_conversion():
  event = GroupInfoEvent()
  event.JID.User, event.JID.Server = "1203", "g.us"
  assert backend_module._group_change(event).new_name == ""  # pyright: ignore[reportPrivateUsage]
  event.Name.Name = "New Name"
  change = backend_module._group_change(event)  # pyright: ignore[reportPrivateUsage]
  assert (change.jid, change.new_name, change.deleted) == ("1203@g.us", "New Name", False)
  event.Delete.Deleted = True
  assert backend_module._group_change(event).deleted  # pyright: ignore[reportPrivateUsage]


def test_missing_session_file_is_not_paired(tmp_path):
  assert not is_session_stored(str(tmp_path / "nothing.db"))


def test_parse_send_timestamp_handles_seconds_milliseconds_and_zero():
  assert backend_module._parse_send_timestamp(0) is None  # pyright: ignore[reportPrivateUsage]
  assert backend_module._parse_send_timestamp(1_772_366_400) == datetime.fromtimestamp(  # pyright: ignore[reportPrivateUsage]
    1_772_366_400, tz=UTC
  )
  assert backend_module._parse_send_timestamp(1_772_366_400_500) == datetime.fromtimestamp(  # pyright: ignore[reportPrivateUsage]
    1_772_366_400.5, tz=UTC
  )


def test_jid_and_update_validation(tmp_path: Path):
  assert normalize_jid(" 120363.0:1@g.us ") == "120363@g.us"
  assert normalize_participant_jid("+972-50-123-4567") == "972501234567@s.whatsapp.net"
  assert normalize_participant_jid("4455@lid") == "4455@lid"

  with pytest.raises(ValueError, match="not a JID"):
    to_neonize_jid("@g.us")
  with pytest.raises(ValueError, match="invalid participant"):
    normalize_participant_jid("abc")
  with pytest.raises(ValueError, match="invalid member_add_mode"):
    validate_group_update(GroupSettingsUpdate(member_add_mode="nobody"))
  with pytest.raises(ValueError, match="cannot be negative"):
    validate_group_update(GroupSettingsUpdate(disappearing_timer_seconds=-1))
  with pytest.raises(ValueError, match="not both"):
    image = tmp_path / "icon.png"
    image.write_bytes(b"png")
    validate_group_update(GroupSettingsUpdate(photo_path=str(image), photo_bytes=b"png"))
  with pytest.raises(ValueError, match="does not exist"):
    validate_group_update(GroupSettingsUpdate(photo_path=str(tmp_path / "missing.png")))


def _build_proto_group_info(jid_user: str = "120363001", name: str = "Test Group") -> GroupInfo:
  info = GroupInfo()
  info.JID.User, info.JID.Server = jid_user, "g.us"
  info.OwnerJID.User, info.OwnerJID.Server = "111", "s.whatsapp.net"
  info.GroupName.Name = name
  info.GroupTopic.Topic = "Group topic"
  info.GroupAnnounce.IsAnnounce = True
  info.GroupLocked.isLocked = True
  info.GroupParent.IsParent = True
  info.GroupParent.DefaultMembershipApprovalMode = "request_required"
  info.GroupLinkedParent.LinkedParentJID.User = "120363999"
  info.GroupLinkedParent.LinkedParentJID.Server = "g.us"
  info.GroupIsDefaultSub.IsDefaultSubGroup = True
  info.GroupEphemeral.IsEphemeral = True
  info.GroupEphemeral.DisappearingTimer = 86400

  participant = info.Participants.add()
  participant.JID.User, participant.JID.Server = "555", "lid"
  participant.PhoneNumber.User, participant.PhoneNumber.Server = "972501234567", "s.whatsapp.net"
  participant.IsAdmin = True
  participant.DisplayName = "Pat"
  participant.Error = 403
  participant.AddRequest.Code = "REQ123"
  return info


def test_group_details_conversion():
  info = _build_proto_group_info()
  details = backend_module._group_details(  # pyright: ignore[reportPrivateUsage]
    info,
    invite_link="https://chat.whatsapp.com/ABC",
    pending_requests=("777@lid",),
    warnings=("warn",),
  )
  assert details.jid == "120363001@g.us"
  assert details.name == "Test Group"
  assert details.topic == "Group topic"
  assert details.owner_jid == "111@s.whatsapp.net"
  assert details.announce is True
  assert details.locked is True
  assert details.is_parent is True
  assert details.default_membership_approval_mode == "request_required"
  assert details.linked_parent_jid == "120363999@g.us"
  assert details.is_default_sub is True
  assert details.ephemeral_timer_seconds == 86400
  assert details.invite_link == "https://chat.whatsapp.com/ABC"
  assert details.pending_requests == ("777@lid",)
  assert details.warnings == ("warn",)
  assert len(details.participants) == 1
  assert details.participants[0].jid == "555@lid"
  assert details.participants[0].phone_jid == "972501234567@s.whatsapp.net"
  assert details.participants[0].is_admin is True
  assert details.participants[0].error == 403

  info.GroupTopic.TopicDeleted = True
  deleted_topic = backend_module._group_details(info)  # pyright: ignore[reportPrivateUsage]
  assert deleted_topic.topic == ""


class FakeNeonizeAsyncClient:
  def __init__(self, group_info: GroupInfo) -> None:
    self.group_info = group_info
    self.calls: list[tuple[str, tuple[Any, ...]]] = []
    self.fail_on: str | None = None

  async def create_group(
    self, name: str, participants: list[JID], linked_parent: Any = None, group_parent: Any = None
  ) -> GroupInfo:
    self.calls.append(("create_group", (name, participants, linked_parent, group_parent)))
    if self.fail_on == "create_group":
      raise RuntimeError("boom")
    return self.group_info

  async def get_group_info(self, jid: JID) -> GroupInfo:
    self.calls.append(("get_group_info", (jid,)))
    return self.group_info

  async def get_group_invite_link(self, jid: JID, revoke: bool = False) -> str:
    self.calls.append(("get_group_invite_link", (jid, revoke)))
    return "https://chat.whatsapp.com/Invite"

  async def get_group_request_participants(self, jid: JID) -> list[GroupParticipantRequest]:
    self.calls.append(("get_group_request_participants", (jid,)))
    request = GroupParticipantRequest()
    request.Participant.User, request.Participant.Server = "888", "lid"
    return [request]

  async def update_group_participants(
    self, jid: JID, participants: list[JID], action: ParticipantChange
  ) -> list[GroupParticipant]:
    self.calls.append(("update_group_participants", (jid, participants, action)))
    entry = GroupParticipant()
    entry.JID.CopyFrom(participants[0])
    if action == ParticipantChange.ADD:
      entry.Error = 403
      entry.AddRequest.Code = "INVITE_ME"
    return [entry]

  async def update_group_request_participants(
    self, jid: JID, participants: list[JID], action: ParticipantRequestChange
  ) -> list[GroupParticipant]:
    self.calls.append(("update_group_request_participants", (jid, participants, action)))
    return []

  async def set_group_name(self, jid: JID, name: str) -> None:
    self.calls.append(("set_group_name", (jid, name)))

  async def set_group_topic(self, jid: JID, previous_id: str, new_id: str, topic: str) -> None:
    self.calls.append(("set_group_topic", (jid, previous_id, new_id, topic)))

  async def set_group_announce(self, jid: JID, announce: bool) -> None:
    self.calls.append(("set_group_announce", (jid, announce)))

  async def set_group_locked(self, jid: JID, locked: bool) -> None:
    self.calls.append(("set_group_locked", (jid, locked)))

  async def set_group_join_approval_mode(self, jid: JID, mode: bool) -> None:
    self.calls.append(("set_group_join_approval_mode", (jid, mode)))

  async def set_group_member_add_mode(self, jid: JID, mode: GroupMemberAddMode) -> None:
    self.calls.append(("set_group_member_add_mode", (jid, mode)))

  async def set_disappearing_timer(self, jid: JID, timer: timedelta) -> None:
    self.calls.append(("set_disappearing_timer", (jid, timer)))

  async def set_group_photo(self, jid: JID, photo: bytes) -> str:
    self.calls.append(("set_group_photo", (jid, photo)))
    return "pic-1"

  async def link_group(self, parent: JID, child: JID) -> None:
    self.calls.append(("link_group", (parent, child)))

  async def unlink_group(self, parent: JID, child: JID) -> None:
    self.calls.append(("unlink_group", (parent, child)))

  async def leave_group(self, jid: JID) -> None:
    self.calls.append(("leave_group", (jid,)))

  async def join_group_with_link(self, code: str) -> JID:
    self.calls.append(("join_group_with_link", (code,)))
    joined = JID()
    joined.User, joined.Server = "120363777", "g.us"
    return joined


async def test_neonize_backend_group_operations(tmp_path: Path):
  backend = NeonizeBackend(str(tmp_path / "session.db"), "primary", "waypost")
  fake_client = FakeNeonizeAsyncClient(_build_proto_group_info())
  backend._client = fake_client  # type: ignore[assignment]  # pyright: ignore[reportPrivateUsage]

  created = await backend.create_group(
    CreateGroupSpec(
      name="Class 3A",
      participants=("+972501234567",),
      linked_parent="120363999@g.us",
      is_parent=True,
      default_membership_approval_mode="request_required",
    )
  )
  assert created.jid == "120363001@g.us"
  assert "INVITE_ME" not in created.invite_link
  assert any("WhatsApp error 403" in warning for warning in created.warnings)

  _, create_arguments = fake_client.calls[0]
  assert create_arguments[0] == "Class 3A"
  assert (create_arguments[1][0].User, create_arguments[1][0].Server) == (
    "972501234567",
    "s.whatsapp.net",
  )
  assert create_arguments[2].LinkedParentJID.User == "120363999"
  assert create_arguments[3].IsParent is True

  photo_file = tmp_path / "group.jpg"
  photo_file.write_bytes(b"jpeg-data")
  configured = await backend.configure_group(
    "120363001@g.us",
    GroupSettingsUpdate(
      name="Renamed",
      topic="New Topic",
      announce=True,
      locked=False,
      join_approval_mode=True,
      member_add_mode="admin_add",
      photo_path=str(photo_file),
      disappearing_timer_seconds=86400,
      add_participants=("972501112222",),
      promote_participants=("972501112222",),
      demote_participants=("972501112222",),
      remove_participants=("972501112222",),
      approve_requests=("888@lid",),
      reject_requests=("999@lid",),
      link_parent="120363888@g.us",
      unlink_parent="120363777@g.us",
      link_subgroups=("120363111@g.us",),
      unlink_subgroups=("120363222@g.us",),
    ),
  )
  assert any("INVITE_ME" in warning for warning in configured.warnings)

  call_names = [name for name, _ in fake_client.calls]
  assert "set_group_name" in call_names
  assert "set_group_topic" in call_names
  assert "set_group_announce" in call_names
  assert "set_group_locked" in call_names
  assert "set_group_join_approval_mode" in call_names
  assert "set_group_member_add_mode" in call_names
  assert "set_disappearing_timer" in call_names
  assert "set_group_photo" in call_names
  assert "link_group" in call_names
  assert "unlink_group" in call_names

  timer_call = next(
    arguments for name, arguments in fake_client.calls if name == "set_disappearing_timer"
  )
  assert timer_call[1] == timedelta(seconds=86400)
  photo_call = next(arguments for name, arguments in fake_client.calls if name == "set_group_photo")
  assert photo_call[1] == b"jpeg-data"

  details = await backend.get_group_details(
    "120363001@g.us", include_invite_link=True, include_requests=True
  )
  assert details.invite_link == "https://chat.whatsapp.com/Invite"
  assert details.pending_requests == ("888@lid",)

  assert (
    await backend.get_group_invite_link("120363001@g.us", revoke=True)
    == "https://chat.whatsapp.com/Invite"
  )
  assert await backend.join_group_with_link("InviteCode") == "120363777@g.us"
  await backend.leave_group("120363001@g.us")

  fake_client.fail_on = "create_group"
  with pytest.raises(WhatsAppGroupError, match="create group failed: boom"):
    await backend.create_group(CreateGroupSpec(name="Fail"))


async def test_send_reaction(tmp_path: Path):
  class FakeReactionResponse:
    ID = "rxn-msg-1"
    Timestamp = 1_772_366_400

  class FakeReactionClient:
    def __init__(self) -> None:
      self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def build_reaction(
      self, chat: JID, sender: JID, message_id: str, reaction: str
    ) -> object:
      self.calls.append(("build_reaction", (chat, sender, message_id, reaction)))
      return {"reaction": reaction}

    async def send_message(self, chat: JID, message: object) -> FakeReactionResponse:
      self.calls.append(("send_message", (chat, message)))
      return FakeReactionResponse()

  backend = NeonizeBackend(str(tmp_path / "session.db"), "primary", "waypost")
  fake_client = FakeReactionClient()
  backend._client = fake_client  # type: ignore[assignment]

  result = await backend.send_reaction(
    "120363001@g.us", "msg-42", "972501234567@s.whatsapp.net", "✅"
  )
  assert result.message_id == "rxn-msg-1"
  assert len(fake_client.calls) == 2
  build_name, (chat, sender, message_id, emoji) = fake_client.calls[0]
  assert build_name == "build_reaction"
  assert (chat.User, chat.Server) == ("120363001", "g.us")
  assert (sender.User, sender.Server) == ("972501234567", "s.whatsapp.net")
  assert message_id == "msg-42"
  assert emoji == "✅"
  send_name, (send_chat, send_msg) = fake_client.calls[1]
  assert send_name == "send_message"
  assert (send_chat.User, send_chat.Server) == ("120363001", "g.us")
  assert send_msg == {"reaction": "✅"}


async def test_mark_read(tmp_path: Path):
  class FakeReadClient:
    def __init__(self) -> None:
      self.calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
      self.fail_error: Exception | None = None

    async def mark_read(self, *message_ids: str, **kwargs: Any) -> None:
      self.calls.append((message_ids, kwargs))
      if self.fail_error is not None:
        raise self.fail_error

  backend = NeonizeBackend(str(tmp_path / "session.db"), "primary", "waypost")
  fake_client = FakeReadClient()
  backend._client = fake_client  # type: ignore[assignment]

  read_time = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
  await backend.mark_read(
    "120363001@g.us",
    ["msg-1", " msg-2 ", ""],
    "972501234567@s.whatsapp.net",
    read_time,
  )
  assert len(fake_client.calls) == 1
  message_ids, kwargs = fake_client.calls[0]
  assert message_ids == ("msg-1", "msg-2")
  assert (kwargs["chat"].User, kwargs["chat"].Server) == ("120363001", "g.us")
  assert (kwargs["sender"].User, kwargs["sender"].Server) == ("972501234567", "s.whatsapp.net")
  assert kwargs["receipt"] is ReceiptType.READ
  assert kwargs["timestamp"] == int(read_time.timestamp())

  # Empty IDs are a no-op.
  await backend.mark_read("120363001@g.us", ["", "  "], "972501234567@s.whatsapp.net")
  assert len(fake_client.calls) == 1

  # Empty sender falls back to chat JID (e.g. DM chats).
  await backend.mark_read("972501234567@s.whatsapp.net", ["dm-1"], "")
  dm_ids, dm_kwargs = fake_client.calls[1]
  assert dm_ids == ("dm-1",)
  assert (dm_kwargs["sender"].User, dm_kwargs["sender"].Server) == (
    "972501234567",
    "s.whatsapp.net",
  )
  assert dm_kwargs["timestamp"] is None

  fake_client.fail_error = RuntimeError("receipt rejected")
  with pytest.raises(WhatsAppSendError, match="receipt rejected"):
    await backend.mark_read("120363001@g.us", ["msg-3"], "972501234567@s.whatsapp.net")


async def test_mark_chat_read(tmp_path: Path):
  class FakeAppStateClient:
    def __init__(self) -> None:
      self.patches: list[PatchInfo] = []
      self.fail_error: Exception | None = None

    async def send_app_state(self, patch_info: PatchInfo) -> None:
      self.patches.append(patch_info)
      if self.fail_error is not None:
        raise self.fail_error

  backend = NeonizeBackend(str(tmp_path / "session.db"), "primary", "waypost")
  fake_client = FakeAppStateClient()
  backend._client = fake_client  # type: ignore[assignment]

  last_time = datetime(2026, 3, 1, 12, 30, tzinfo=UTC)
  await backend.mark_chat_read(
    "120363001.0:1@g.us",
    last_message_timestamp=last_time,
    last_message_id="msg-99",
    last_message_sender_jid="972501234567.0:2@s.whatsapp.net",
  )
  assert len(fake_client.patches) == 1
  patch = fake_client.patches[0]
  assert patch.HasField("Timestamp")
  assert patch.Timestamp > 1_000_000_000_000_000_000  # nanoseconds
  assert patch.Type == PatchInfo.WAPatchName.REGULAR_LOW
  assert len(patch.Mutations) == 1
  mutation = patch.Mutations[0]
  assert list(mutation.Index) == ["markChatAsRead", "120363001@g.us"]
  assert mutation.Version == 3
  action = mutation.Value.markChatAsReadAction
  assert action.read is True
  assert action.messageRange.lastMessageTimestamp == int(last_time.timestamp())
  assert len(action.messageRange.messages) == 1
  key = action.messageRange.messages[0].key
  assert key.remoteJID == "120363001@g.us"
  assert key.fromMe is False
  assert key.ID == "msg-99"
  assert key.participant == "972501234567@s.whatsapp.net"

  # Without a last message key, sends chat-level range only.
  await backend.mark_chat_read("972501234567@s.whatsapp.net")
  dm_action = fake_client.patches[1].Mutations[0].Value.markChatAsReadAction
  assert dm_action.read is True
  assert list(dm_action.messageRange.messages) == []

  # When last_message_from_me is True, participant is omitted.
  await backend.mark_chat_read(
    "120363001@g.us",
    last_message_timestamp=last_time,
    last_message_id="own-1",
    last_message_sender_jid="972501234567@s.whatsapp.net",
    last_message_from_me=True,
  )
  own_key = (
    fake_client.patches[2].Mutations[0].Value.markChatAsReadAction.messageRange.messages[0].key
  )
  assert own_key.fromMe is True
  assert not own_key.HasField("participant")

  fake_client.fail_error = RuntimeError("app state failed")
  with pytest.raises(WhatsAppSendError, match="app state failed"):
    await backend.mark_chat_read("120363001@g.us")
