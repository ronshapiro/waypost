"""The JSON bodies of the IPC API. Port of `pkg/ipc/types.go`; field names match Go's tags.

Both sides use these: the server encodes them, `client.py` decodes them. Fields Go marks
`omitempty` are left out of the JSON when empty, so the Go `findgroup` tool can talk to this
service and vice versa.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from waypost.groupcache import GroupRecord, SubgroupRecord
from waypost.whatsapp.backend import (
  CreateGroupSpec,
  GroupDetails,
  GroupParticipantInfo,
  GroupSettingsUpdate,
)

JsonObject = dict[str, Any]


class PartialGroupCreationError(Exception):
  """Group creation succeeded, but a follow-up configuration or invite-link step failed."""

  def __init__(self, jid: str, message: str) -> None:
    super().__init__(message)
    self.jid = jid


@dataclass(frozen=True)
class AccountStatus:
  name: str
  connected: bool
  jid: str = ""

  def to_json(self) -> JsonObject:
    body: JsonObject = {"name": self.name, "connected": self.connected}
    if self.jid:
      body["jid"] = self.jid
    return body

  @classmethod
  def from_json(cls, body: JsonObject) -> AccountStatus:
    return cls(str(body["name"]), bool(body["connected"]), str(body.get("jid", "")))


@dataclass(frozen=True)
class StatusResponse:
  """GET /status."""

  status: str
  pid: int
  uptime_seconds: int
  accounts: tuple[AccountStatus, ...] = ()
  running_commit: str = ""

  def to_json(self) -> JsonObject:
    body: JsonObject = {
      "status": self.status,
      "pid": self.pid,
      "uptime_seconds": self.uptime_seconds,
    }
    if self.running_commit:
      body["running_commit"] = self.running_commit
    body["accounts"] = [account.to_json() for account in self.accounts]
    return body

  @classmethod
  def from_json(cls, body: JsonObject) -> StatusResponse:
    return cls(
      status=str(body["status"]),
      pid=int(body["pid"]),
      uptime_seconds=int(body["uptime_seconds"]),
      accounts=tuple(AccountStatus.from_json(item) for item in body.get("accounts") or []),
      running_commit=str(body.get("running_commit", "")),
    )


@dataclass(frozen=True)
class GroupsResponse:
  """GET /groups."""

  account: str
  source: str
  groups: tuple[GroupRecord, ...]
  refreshed: bool

  def to_json(self) -> JsonObject:
    return {
      "account": self.account,
      "source": self.source,
      "groups": [group_to_json(group) for group in self.groups],
      "refreshed": self.refreshed,
    }

  @classmethod
  def from_json(cls, body: JsonObject) -> GroupsResponse:
    return cls(
      account=str(body.get("account", "")),
      source=str(body.get("source", "")),
      groups=tuple(group_from_json(item) for item in body.get("groups") or []),
      refreshed=bool(body.get("refreshed", False)),
    )


@dataclass(frozen=True)
class ActionResponse:
  """POST /reconnect, /pause, /groups/leave, and the error body of every endpoint."""

  success: bool
  message: str = ""
  jid: str = ""

  def to_json(self) -> JsonObject:
    body: JsonObject = {"success": self.success}
    if self.message:
      body["message"] = self.message
    if self.jid:
      body["jid"] = self.jid
    return body

  @classmethod
  def from_json(cls, body: JsonObject) -> ActionResponse:
    return cls(
      bool(body.get("success", False)),
      str(body.get("message", "")),
      str(body.get("jid", "")),
    )


@dataclass(frozen=True)
class CreateGroupRequest:
  """POST /groups."""

  name: str
  account: str = ""
  participants: tuple[str, ...] = ()
  linked_parent: str | None = None
  is_parent: bool = False
  default_membership_approval_mode: str = ""
  topic: str | None = None
  announce: bool | None = None
  locked: bool | None = None
  join_approval_mode: bool | None = None
  member_add_mode: str | None = None
  photo_path: str | None = None
  photo_base64: str | None = None
  disappearing_timer_seconds: int | None = None
  promote_participants: tuple[str, ...] = ()
  include_invite_link: bool = False

  def to_spec(self) -> CreateGroupSpec:
    return CreateGroupSpec(
      name=self.name,
      participants=self.participants,
      linked_parent=self.linked_parent,
      is_parent=self.is_parent,
      default_membership_approval_mode=self.default_membership_approval_mode,
    )

  def to_initial_update(self) -> GroupSettingsUpdate:
    return GroupSettingsUpdate(
      topic=self.topic,
      announce=self.announce,
      locked=self.locked,
      join_approval_mode=self.join_approval_mode,
      member_add_mode=self.member_add_mode,
      photo_path=self.photo_path,
      photo_bytes=_decode_photo_base64(self.photo_base64),
      disappearing_timer_seconds=self.disappearing_timer_seconds,
      promote_participants=self.promote_participants,
    )

  def to_json(self) -> JsonObject:
    body: JsonObject = {"name": self.name}
    _write_optional_fields(
      body,
      (
        ("account", self.account or None),
        ("participants", list(self.participants) if self.participants else None),
        ("linked_parent", self.linked_parent),
        ("is_parent", self.is_parent if self.is_parent else None),
        (
          "default_membership_approval_mode",
          self.default_membership_approval_mode or None,
        ),
        ("topic", self.topic),
        ("announce", self.announce),
        ("locked", self.locked),
        ("join_approval_mode", self.join_approval_mode),
        ("member_add_mode", self.member_add_mode),
        ("photo_path", self.photo_path),
        ("photo_base64", self.photo_base64),
        ("disappearing_timer_seconds", self.disappearing_timer_seconds),
        (
          "promote_participants",
          list(self.promote_participants) if self.promote_participants else None,
        ),
        ("include_invite_link", self.include_invite_link if self.include_invite_link else None),
      ),
    )
    return body

  @classmethod
  def from_json(cls, body: JsonObject) -> CreateGroupRequest:
    name = _require_string(body, "name")
    shared = _parse_shared_setting_fields(body)
    photo_base64 = shared["photo_base64"]
    if photo_base64 is not None:
      _decode_photo_base64(photo_base64)
    return cls(
      name=name,
      account=_optional_string(body, "account") or "",
      participants=_string_tuple(body, "participants"),
      linked_parent=_optional_string(body, "linked_parent"),
      is_parent=_flag_bool(body, "is_parent"),
      default_membership_approval_mode=(
        _optional_string(body, "default_membership_approval_mode") or ""
      ),
      topic=shared["topic"],
      announce=shared["announce"],
      locked=shared["locked"],
      join_approval_mode=shared["join_approval_mode"],
      member_add_mode=shared["member_add_mode"],
      photo_path=shared["photo_path"],
      photo_base64=photo_base64,
      disappearing_timer_seconds=shared["disappearing_timer_seconds"],
      promote_participants=_string_tuple(body, "promote_participants"),
      include_invite_link=_flag_bool(body, "include_invite_link"),
    )


@dataclass(frozen=True)
class ConfigureGroupRequest:
  """POST /groups/configure and PATCH /groups."""

  jid: str
  account: str = ""
  name: str | None = None
  topic: str | None = None
  announce: bool | None = None
  locked: bool | None = None
  join_approval_mode: bool | None = None
  member_add_mode: str | None = None
  photo_path: str | None = None
  photo_base64: str | None = None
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
  include_invite_link: bool = False
  revoke_invite_link: bool = False

  def to_update(self) -> GroupSettingsUpdate:
    return GroupSettingsUpdate(
      name=self.name,
      topic=self.topic,
      announce=self.announce,
      locked=self.locked,
      join_approval_mode=self.join_approval_mode,
      member_add_mode=self.member_add_mode,
      photo_path=self.photo_path,
      photo_bytes=_decode_photo_base64(self.photo_base64),
      disappearing_timer_seconds=self.disappearing_timer_seconds,
      add_participants=self.add_participants,
      remove_participants=self.remove_participants,
      promote_participants=self.promote_participants,
      demote_participants=self.demote_participants,
      approve_requests=self.approve_requests,
      reject_requests=self.reject_requests,
      link_parent=self.link_parent,
      unlink_parent=self.unlink_parent,
      link_subgroups=self.link_subgroups,
      unlink_subgroups=self.unlink_subgroups,
    )

  def to_json(self) -> JsonObject:
    body: JsonObject = {"jid": self.jid}
    _write_optional_fields(
      body,
      (
        ("account", self.account or None),
        ("name", self.name),
        ("topic", self.topic),
        ("announce", self.announce),
        ("locked", self.locked),
        ("join_approval_mode", self.join_approval_mode),
        ("member_add_mode", self.member_add_mode),
        ("photo_path", self.photo_path),
        ("photo_base64", self.photo_base64),
        ("disappearing_timer_seconds", self.disappearing_timer_seconds),
        ("add_participants", list(self.add_participants) if self.add_participants else None),
        (
          "remove_participants",
          list(self.remove_participants) if self.remove_participants else None,
        ),
        (
          "promote_participants",
          list(self.promote_participants) if self.promote_participants else None,
        ),
        (
          "demote_participants",
          list(self.demote_participants) if self.demote_participants else None,
        ),
        ("approve_requests", list(self.approve_requests) if self.approve_requests else None),
        ("reject_requests", list(self.reject_requests) if self.reject_requests else None),
        ("link_parent", self.link_parent),
        ("unlink_parent", self.unlink_parent),
        ("link_subgroups", list(self.link_subgroups) if self.link_subgroups else None),
        ("unlink_subgroups", list(self.unlink_subgroups) if self.unlink_subgroups else None),
        ("include_invite_link", self.include_invite_link if self.include_invite_link else None),
        ("revoke_invite_link", self.revoke_invite_link if self.revoke_invite_link else None),
      ),
    )
    return body

  @classmethod
  def from_json(cls, body: JsonObject) -> ConfigureGroupRequest:
    jid = _require_string(body, "jid")
    shared = _parse_shared_setting_fields(body)
    photo_base64 = shared["photo_base64"]
    if photo_base64 is not None:
      _decode_photo_base64(photo_base64)
    return cls(
      jid=jid,
      account=_optional_string(body, "account") or "",
      name=_optional_string(body, "name"),
      topic=shared["topic"],
      announce=shared["announce"],
      locked=shared["locked"],
      join_approval_mode=shared["join_approval_mode"],
      member_add_mode=shared["member_add_mode"],
      photo_path=shared["photo_path"],
      photo_base64=photo_base64,
      disappearing_timer_seconds=shared["disappearing_timer_seconds"],
      add_participants=_string_tuple(body, "add_participants"),
      remove_participants=_string_tuple(body, "remove_participants"),
      promote_participants=_string_tuple(body, "promote_participants"),
      demote_participants=_string_tuple(body, "demote_participants"),
      approve_requests=_string_tuple(body, "approve_requests"),
      reject_requests=_string_tuple(body, "reject_requests"),
      link_parent=_optional_string(body, "link_parent"),
      unlink_parent=_optional_string(body, "unlink_parent"),
      link_subgroups=_string_tuple(body, "link_subgroups"),
      unlink_subgroups=_string_tuple(body, "unlink_subgroups"),
      include_invite_link=_flag_bool(body, "include_invite_link"),
      revoke_invite_link=_flag_bool(body, "revoke_invite_link"),
    )


@dataclass(frozen=True)
class JoinGroupRequest:
  """POST /groups/join."""

  code: str
  account: str = ""

  def to_json(self) -> JsonObject:
    body: JsonObject = {"code": self.code}
    if self.account:
      body["account"] = self.account
    return body

  @classmethod
  def from_json(cls, body: JsonObject) -> JoinGroupRequest:
    return cls(
      code=_require_string(body, "code"),
      account=_optional_string(body, "account") or "",
    )


@dataclass(frozen=True)
class GroupDetailsResponse:
  """Response for GET /groups/info, POST /groups, POST /groups/configure, POST /groups/join."""

  account: str
  group: GroupDetails
  success: bool = True

  def to_json(self) -> JsonObject:
    return {
      "success": self.success,
      "account": self.account,
      "jid": self.group.jid,
      "group": group_details_to_json(self.group),
    }

  @classmethod
  def from_json(cls, body: JsonObject) -> GroupDetailsResponse:
    raw_group = body.get("group")
    if not isinstance(raw_group, dict):
      raise ValueError("missing or invalid 'group' object")
    return cls(
      account=str(body.get("account", "")),
      group=group_details_from_json(raw_group),
      success=_flag_bool(body, "success", default=True),
    )


@dataclass(frozen=True)
class InviteLinkResponse:
  """Response for GET/POST /groups/invite-link."""

  account: str
  jid: str
  invite_link: str
  success: bool = True

  def to_json(self) -> JsonObject:
    return {
      "success": self.success,
      "account": self.account,
      "jid": self.jid,
      "invite_link": self.invite_link,
    }

  @classmethod
  def from_json(cls, body: JsonObject) -> InviteLinkResponse:
    return cls(
      account=str(body.get("account", "")),
      jid=_require_string(body, "jid"),
      invite_link=_require_string(body, "invite_link"),
      success=_flag_bool(body, "success", default=True),
    )


def group_participant_to_json(participant: GroupParticipantInfo) -> JsonObject:
  body: JsonObject = {
    "jid": participant.jid,
    "is_admin": participant.is_admin,
    "is_super_admin": participant.is_super_admin,
  }
  if participant.phone_jid:
    body["phone_jid"] = participant.phone_jid
  if participant.display_name:
    body["display_name"] = participant.display_name
  if participant.error:
    body["error"] = participant.error
  return body


def group_participant_from_json(body: JsonObject) -> GroupParticipantInfo:
  return GroupParticipantInfo(
    jid=str(body["jid"]),
    phone_jid=str(body.get("phone_jid", "")),
    is_admin=_flag_bool(body, "is_admin"),
    is_super_admin=_flag_bool(body, "is_super_admin"),
    display_name=str(body.get("display_name", "")),
    error=int(body.get("error", 0)),
  )


def group_details_to_json(details: GroupDetails) -> JsonObject:
  body: JsonObject = {
    "jid": details.jid,
    "name": details.name,
    "topic": details.topic,
    "owner_jid": details.owner_jid,
    "announce": details.announce,
    "locked": details.locked,
    "is_parent": details.is_parent,
    "ephemeral_timer_seconds": details.ephemeral_timer_seconds,
    "participants": [group_participant_to_json(entry) for entry in details.participants],
  }
  _write_optional_fields(
    body,
    (
      ("default_membership_approval_mode", details.default_membership_approval_mode or None),
      ("linked_parent_jid", details.linked_parent_jid or None),
      ("is_default_sub", details.is_default_sub if details.is_default_sub else None),
      ("invite_link", details.invite_link or None),
      ("pending_requests", list(details.pending_requests) if details.pending_requests else None),
      ("warnings", list(details.warnings) if details.warnings else None),
    ),
  )
  return body


def group_details_from_json(body: JsonObject) -> GroupDetails:
  return GroupDetails(
    jid=str(body["jid"]),
    name=str(body.get("name", "")),
    topic=str(body.get("topic", "")),
    owner_jid=str(body.get("owner_jid", "")),
    announce=_flag_bool(body, "announce"),
    locked=_flag_bool(body, "locked"),
    is_parent=_flag_bool(body, "is_parent"),
    default_membership_approval_mode=str(body.get("default_membership_approval_mode", "")),
    linked_parent_jid=str(body.get("linked_parent_jid", "")),
    is_default_sub=_flag_bool(body, "is_default_sub"),
    ephemeral_timer_seconds=int(body.get("ephemeral_timer_seconds", 0)),
    participants=tuple(
      group_participant_from_json(entry) for entry in body.get("participants") or []
    ),
    invite_link=str(body.get("invite_link", "")),
    pending_requests=tuple(str(entry) for entry in body.get("pending_requests") or []),
    warnings=tuple(str(entry) for entry in body.get("warnings") or []),
  )


def _write_optional_fields(body: JsonObject, pairs: tuple[tuple[str, Any], ...]) -> None:
  for key, value in pairs:
    if value is not None:
      body[key] = value


def _parse_shared_setting_fields(body: JsonObject) -> dict[str, Any]:
  return {
    "topic": _optional_string(body, "topic"),
    "announce": _optional_bool(body, "announce"),
    "locked": _optional_bool(body, "locked"),
    "join_approval_mode": _optional_bool(body, "join_approval_mode"),
    "member_add_mode": _optional_string(body, "member_add_mode"),
    "photo_path": _optional_string(body, "photo_path"),
    "photo_base64": _optional_string(body, "photo_base64"),
    "disappearing_timer_seconds": _optional_int(body, "disappearing_timer_seconds"),
  }


def _require_string(body: JsonObject, key: str) -> str:
  value = body.get(key)
  if not isinstance(value, str) or not value.strip():
    raise ValueError(f"missing or invalid {key!r}: expected non-empty string")
  return value


def _optional_string(body: JsonObject, key: str) -> str | None:
  if key not in body or body[key] is None:
    return None
  value = body[key]
  if not isinstance(value, str):
    raise ValueError(f"invalid {key!r}: expected string")
  return value


def _optional_bool(body: JsonObject, key: str) -> bool | None:
  if key not in body or body[key] is None:
    return None
  value = body[key]
  if not isinstance(value, bool):
    raise ValueError(f"invalid {key!r}: expected boolean")
  return value


def _flag_bool(body: JsonObject, key: str, default: bool = False) -> bool:
  parsed = _optional_bool(body, key)
  return default if parsed is None else parsed


def _optional_int(body: JsonObject, key: str) -> int | None:
  if key not in body or body[key] is None:
    return None
  value = body[key]
  if isinstance(value, bool) or not isinstance(value, int):
    raise ValueError(f"invalid {key!r}: expected integer")
  return value


def _string_tuple(body: JsonObject, key: str) -> tuple[str, ...]:
  if key not in body or body[key] is None:
    return ()
  value = body[key]
  if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
    raise ValueError(f"invalid {key!r}: expected list of strings")
  return tuple(value)


def _decode_photo_base64(encoded: str | None) -> bytes | None:
  if encoded is None:
    return None
  try:
    decoded = base64.b64decode(encoded, validate=True)
  except (binascii.Error, ValueError) as error:
    raise ValueError(f"invalid 'photo_base64': {error}") from error
  if not decoded:
    raise ValueError("invalid 'photo_base64': decoded bytes cannot be empty")
  return decoded


def group_to_json(group: GroupRecord) -> JsonObject:
  """Go's `GroupRecord` JSON, minus `updated_at`: `GroupRecord` here does not carry it."""
  body: JsonObject = {"jid": group.jid, "name": group.name, "is_parent": group.is_parent}
  if group.subgroups:
    body["subgroups"] = [
      {"parent_jid": sub.parent_jid, "jid": sub.jid, "name": sub.name} for sub in group.subgroups
    ]
  return body


def group_from_json(body: JsonObject) -> GroupRecord:
  return GroupRecord(
    jid=str(body["jid"]),
    name=str(body.get("name", "")),
    is_parent=bool(body.get("is_parent", False)),
    subgroups=tuple(
      SubgroupRecord(str(sub.get("parent_jid", "")), str(sub["jid"]), str(sub.get("name", "")))
      for sub in body.get("subgroups") or []
    ),
  )


def go_duration_string(duration: timedelta) -> str:
  """Go's `time.Duration.String()` ("30s", "1m30s", "1h0m0s", "500ms") for the reply messages."""
  microseconds = round(duration / timedelta(microseconds=1))
  if microseconds == 0:
    return "0s"
  sign = "-" if microseconds < 0 else ""
  microseconds = abs(microseconds)
  if microseconds < 1_000:
    return f"{sign}{microseconds}µs"
  if microseconds < 1_000_000:
    return f"{sign}{_trim_decimal(microseconds / 1_000)}ms"
  hours, remainder = divmod(microseconds, 3_600_000_000)
  minutes, remainder = divmod(remainder, 60_000_000)
  seconds = _trim_decimal(remainder / 1_000_000)
  if hours:
    return f"{sign}{hours}h{minutes}m{seconds}s"
  if minutes:
    return f"{sign}{minutes}m{seconds}s"
  return f"{sign}{seconds}s"


def _trim_decimal(value: float) -> str:
  return f"{value:.6f}".rstrip("0").rstrip(".")
