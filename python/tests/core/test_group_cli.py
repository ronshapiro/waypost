"""Tests for `waypost group` CLI commands over IPC."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest

from waypost.cli import build_parser, main
from waypost.group_cli import (
  GroupCliError,
  format_group_details,
  parse_disappearing_timer_seconds,
  resolve_socket_path,
  run_group_cli,
)
from waypost.groupcache import GroupRecord
from waypost.ipc.server import IpcServer
from waypost.ipc.types import (
  ConfigureGroupRequest,
  CreateGroupRequest,
  PartialGroupCreationError,
  StatusResponse,
)
from waypost.whatsapp.backend import GroupDetails, GroupParticipantInfo


class RecordingGroupController:
  def __init__(self, *, fail_partial: bool = False) -> None:
    self.fail_partial = fail_partial
    self.last_create: CreateGroupRequest | None = None
    self.last_configure: ConfigureGroupRequest | None = None
    self.calls: list[tuple[object, ...]] = []

  async def get_status(self) -> StatusResponse:
    return StatusResponse("running", 1, 1)

  async def get_groups(self, account_name: str, refresh: bool) -> list[GroupRecord]:
    return []

  async def get_group_details(
    self,
    account_name: str,
    jid: str,
    *,
    include_invite_link: bool = False,
    include_requests: bool = False,
  ) -> GroupDetails:
    self.calls.append(("info", account_name, jid, include_invite_link, include_requests))
    return GroupDetails(
      jid=jid,
      name="Class 3A",
      topic="Updates",
      owner_jid="111@s.whatsapp.net",
      announce=True,
      locked=True,
      participants=(GroupParticipantInfo("111@s.whatsapp.net", is_super_admin=True),),
      invite_link="https://chat.whatsapp.com/InfoLink" if include_invite_link else "",
      pending_requests=("222@lid",) if include_requests else (),
    )

  async def create_group(self, request: CreateGroupRequest) -> GroupDetails:
    self.last_create = request
    self.calls.append(("create", request.account, request.name))
    if self.fail_partial:
      raise PartialGroupCreationError("120363000222@g.us", "topic failed")
    return GroupDetails(
      jid="120363000222@g.us",
      name=request.name,
      topic=request.topic or "",
      announce=request.announce is True,
      locked=request.locked is True,
      is_parent=request.is_parent,
      linked_parent_jid=request.linked_parent or "",
      ephemeral_timer_seconds=request.disappearing_timer_seconds or 0,
      invite_link="https://chat.whatsapp.com/NewGroup" if request.include_invite_link else "",
    )

  async def configure_group(self, request: ConfigureGroupRequest) -> GroupDetails:
    self.last_configure = request
    self.calls.append(("configure", request.account, request.jid))
    return GroupDetails(
      jid=request.jid,
      name=request.name or "Class 3A",
      announce=request.announce is True,
      locked=request.locked is True,
      invite_link="https://chat.whatsapp.com/RevokedLink" if request.revoke_invite_link else "",
    )

  async def get_group_invite_link(
    self, account_name: str, jid: str, *, revoke: bool = False
  ) -> str:
    self.calls.append(("invite-link", account_name, jid, revoke))
    return "https://chat.whatsapp.com/Revoked" if revoke else "https://chat.whatsapp.com/Active"

  async def join_group_with_link(self, account_name: str, code: str) -> GroupDetails:
    self.calls.append(("join", account_name, code))
    return GroupDetails(jid="120363999@g.us", name="Joined Group")

  async def leave_group(self, account_name: str, jid: str) -> None:
    self.calls.append(("leave", account_name, jid))

  async def reconnect_account(self, account_name: str) -> None:
    pass

  def pause_account(self, account_name: str, duration: timedelta) -> None:
    pass


@pytest.fixture
def socket_path() -> Iterator[str]:
  directory = tempfile.mkdtemp(prefix="grp_", dir="/tmp")
  path = os.path.join(directory, "s.sock")
  yield path
  if os.path.lexists(path):
    os.remove(path)
  os.rmdir(directory)


async def test_group_cli_create_configure_info_invite_join_leave(socket_path: str, tmp_path: Path):
  photo_file = tmp_path / "icon.png"
  photo_file.write_bytes(b"png")
  controller = RecordingGroupController()
  server = IpcServer(socket_path, controller)  # type: ignore[arg-type]
  await server.start()
  parser = build_parser()
  try:
    create_output = await run_group_cli(
      parser.parse_args(
        [
          "group",
          "create",
          "--socket",
          socket_path,
          "--account",
          "secondary",
          "--name",
          "Class 3A",
          "--participant",
          "972501234567",
          "--linked-parent",
          "120363999@g.us",
          "--topic",
          "Announcements",
          "--announce",
          "--locked",
          "--join-approval",
          "--member-add-mode",
          "admin_add",
          "--photo",
          str(photo_file),
          "--disappearing-timer",
          "24h",
          "--promote",
          "972501234567",
          "--invite-link",
          "--json",
        ]
      )
    )
    created_json = json.loads(create_output)
    assert created_json["jid"] == "120363000222@g.us"
    assert created_json["group"]["invite_link"] == "https://chat.whatsapp.com/NewGroup"
    assert controller.last_create is not None
    assert controller.last_create.disappearing_timer_seconds == 86400
    assert controller.last_create.photo_path == str(photo_file.resolve())

    configure_output = await run_group_cli(
      parser.parse_args(
        [
          "group",
          "configure",
          "--socket",
          socket_path,
          "--jid",
          "120363000222@g.us",
          "--no-announce",
          "--no-locked",
          "--add",
          "972507654321",
          "--revoke-invite-link",
        ]
      )
    )
    assert "JID: 120363000222@g.us" in configure_output
    assert "Announce: False | Locked: False" in configure_output
    assert controller.last_configure is not None
    assert controller.last_configure.add_participants == ("972507654321",)

    info_output = await run_group_cli(
      parser.parse_args(
        [
          "group",
          "info",
          "--socket",
          socket_path,
          "--jid",
          "120363000222@g.us",
          "--invite-link",
          "--requests",
        ]
      )
    )
    assert "Pending Join Requests (1):" in info_output
    assert "Invite Link: https://chat.whatsapp.com/InfoLink" in info_output

    invite_output = await run_group_cli(
      parser.parse_args(
        ["group", "invite-link", "--socket", socket_path, "--jid", "120363000222@g.us", "--revoke"]
      )
    )
    assert "Invite Link: https://chat.whatsapp.com/Revoked" in invite_output

    join_output = await run_group_cli(
      parser.parse_args(["group", "join", "--socket", socket_path, "--code", "Abc123", "--json"])
    )
    assert json.loads(join_output)["jid"] == "120363999@g.us"

    leave_output = await run_group_cli(
      parser.parse_args(["group", "leave", "--socket", socket_path, "--jid", "120363000222@g.us"])
    )
    assert "Left group" in leave_output
  finally:
    await server.close()


async def test_group_cli_errors(socket_path: str):
  parser = build_parser()
  with pytest.raises(GroupCliError, match="not running"):
    await run_group_cli(
      parser.parse_args(["group", "info", "--socket", socket_path, "--jid", "1@g.us"])
    )

  server = IpcServer(socket_path, RecordingGroupController(fail_partial=True))  # type: ignore[arg-type]
  await server.start()
  try:
    with pytest.raises(GroupCliError, match="created group JID: 120363000222@g.us"):
      await run_group_cli(
        parser.parse_args(["group", "create", "--socket", socket_path, "--name", "Partial"])
      )
  finally:
    await server.close()

  with pytest.raises(GroupCliError, match="cannot be negative"):
    parse_disappearing_timer_seconds("-10s")
  assert parse_disappearing_timer_seconds("0") == 0
  with pytest.raises(GroupCliError, match="failed to load config"):
    resolve_socket_path("/nonexistent.yaml", "")
  assert resolve_socket_path("/nonexistent.yaml", socket_path) == socket_path


def test_group_cli_main_returns_nonzero_when_service_unavailable(socket_path: str, capsys):
  exit_code = main(["group", "info", "--socket", socket_path, "--jid", "1@g.us"])
  assert exit_code == 1
  assert "not running" in capsys.readouterr().err


def test_format_group_details_includes_all_sections():
  output = format_group_details(
    GroupDetails(
      jid="100@g.us",
      name="Community",
      owner_jid="1@s.whatsapp.net",
      topic="Rules",
      is_parent=True,
      default_membership_approval_mode="request_required",
      linked_parent_jid="99@g.us",
      ephemeral_timer_seconds=86400,
      invite_link="https://chat.whatsapp.com/Link",
      participants=(
        GroupParticipantInfo("1@s.whatsapp.net", is_super_admin=True),
        GroupParticipantInfo("2@lid", phone_jid="972501234567@s.whatsapp.net", is_admin=True),
      ),
      pending_requests=("3@lid",),
      warnings=("some warning",),
    )
  )
  assert "Community Parent: True" in output
  assert "Linked Parent: 99@g.us" in output
  assert "Disappearing Timer: 86400s" in output
  assert "2@lid (972501234567@s.whatsapp.net) [admin]" in output
  assert "Pending Join Requests (1):" in output
  assert "! some warning" in output
