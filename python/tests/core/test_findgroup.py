"""Ports cmd/findgroup/main_test.go, plus the IPC and cache paths of the command."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from waypost.findgroup import (
  FindGroupAccount,
  FindGroupConfig,
  FindGroupError,
  FindGroupOptions,
  format_diff,
  format_groups,
  is_match,
  load_findgroup_config,
  resolve_account_paths,
  run_findgroup,
)
from waypost.groupcache import (
  GroupCacheStore,
  GroupDiff,
  GroupRecord,
  GroupRename,
  SubgroupRecord,
)
from waypost.ipc.server import IpcServer
from waypost.ipc.types import ConfigureGroupRequest, CreateGroupRequest, StatusResponse
from waypost.storage import SqliteStorage
from waypost.whatsapp.backend import GroupDetails


@pytest.mark.parametrize(
  ("name", "expected"),
  [
    ("רק הודעות- קהילת בר לב", True),
    ("הודעות קהילת חמ\"ד 'בורג'", True),
    ("קהילת בר לב", True),
    ("מנחה במשרד", True),
    ("Random Family Chat", False),
    ("Class of 2026", False),
  ],
)
def test_is_match(name: str, expected: bool):
  assert is_match(name) is expected


def test_print_groups_and_matches():
  groups = [
    GroupRecord("120363001@g.us", "רק הודעות- קהילת בר לב"),
    GroupRecord(
      "120363002@g.us",
      "Other Group",
      is_parent=True,
      subgroups=(SubgroupRecord("120363002@g.us", "120363003@g.us", "הודעות תת-קבוצה"),),
    ),
  ]
  output = format_groups(groups)
  assert "Total Joined Groups: 2" in output
  assert "MATCHES FOUND (2)" in output
  assert "↳ [SubGroup]" in output
  assert 'JID: 120363001@g.us                      | Name: "רק הודעות- קהילת בר לב"' in output


def test_print_diff():
  diff = GroupDiff(
    added=(GroupRecord("new@g.us", "Brand New Group"),),
    removed=(GroupRecord("old@g.us", "Deleted Group"),),
    renamed=(GroupRename("renamed@g.us", "Old Name", "New Name"),),
  )
  output = format_diff(diff)
  assert "+ [NEW]" in output and "Brand New Group" in output
  assert "- [REMOVED]" in output and "Deleted Group" in output
  assert "~ [RENAMED]" in output and '"Old Name" -> "New Name"' in output
  assert "No changes detected" in format_diff(GroupDiff())


def test_resolve_account_paths():
  config = FindGroupConfig(
    db_path="./custom_whatsapp.db",
    app_db_path="./data/custom_app.db",
    accounts=(FindGroupAccount("secondary", "./whatsapp_secondary.db"),),
  )
  database, app_database = resolve_account_paths(config, "", "", "")
  assert database.endswith("custom_whatsapp.db")
  assert app_database.endswith("custom_app.db")

  database, app_database = resolve_account_paths(config, "secondary", "", "")
  assert "whatsapp_secondary.db" in database
  assert app_database == "data/app_secondary.db"

  with pytest.raises(FindGroupError, match='account "nonexistent" not found'):
    resolve_account_paths(config, "nonexistent", "", "")

  database, app_database = resolve_account_paths(
    config, "secondary", "/tmp/override.db", "/tmp/override_app.db"
  )
  assert (database, app_database) == ("/tmp/override.db", "/tmp/override_app.db")


def test_load_config(tmp_path: Path):
  path = tmp_path / "config.yaml"
  path.write_text(
    'db_path: "./my_wa.db"\n'
    'socket_path: "/tmp/custom_whatsapp.sock"\n'
    "unrelated_key: ignored\n"
    "accounts:\n"
    '  - name: "secondary"\n'
    '    db_path: "./sec.db"\n'
  )
  config = load_findgroup_config(str(path))
  assert config.db_path == "./my_wa.db"
  assert config.socket_path == "/tmp/custom_whatsapp.sock"
  assert config.accounts == (FindGroupAccount("secondary", "./sec.db"),)


# --- the command ------------------------------------------------------------------------------


class GroupsController:
  def __init__(self) -> None:
    self.calls: list[tuple[str, ...]] = []

  async def get_status(self) -> StatusResponse:
    return StatusResponse("running", 1, 1)

  async def get_groups(self, account_name: str, refresh: bool) -> list[GroupRecord]:
    self.calls.append(("groups", account_name, str(refresh)))
    return [GroupRecord("1@g.us", "From Service")]

  async def get_group_details(
    self,
    account_name: str,
    jid: str,
    *,
    include_invite_link: bool = False,
    include_requests: bool = False,
  ) -> GroupDetails:
    return GroupDetails(jid=jid, name="From Service")

  async def create_group(self, request: CreateGroupRequest) -> GroupDetails:
    return GroupDetails(jid="1@g.us", name=request.name)

  async def configure_group(self, request: ConfigureGroupRequest) -> GroupDetails:
    return GroupDetails(jid=request.jid, name=request.name or "From Service")

  async def get_group_invite_link(
    self, account_name: str, jid: str, *, revoke: bool = False
  ) -> str:
    return "https://chat.whatsapp.com/test"

  async def join_group_with_link(self, account_name: str, code: str) -> GroupDetails:
    return GroupDetails(jid="1@g.us", name="Joined")

  async def leave_group(self, account_name: str, jid: str) -> None:
    pass

  async def reconnect_account(self, account_name: str) -> None:
    self.calls.append(("reconnect", account_name))

  def pause_account(self, account_name: str, duration: timedelta) -> None:
    self.calls.append(("pause", account_name, str(duration)))

  async def send_message(self, account_name: str, recipient_jid: str, text: str) -> None:
    self.calls.append(("send", account_name, recipient_jid, text))


@pytest.fixture
def socket_path() -> Iterator[str]:
  directory = tempfile.mkdtemp(prefix="fg_", dir="/tmp")
  path = os.path.join(directory, "s.sock")
  yield path
  if os.path.lexists(path):
    os.remove(path)
  os.rmdir(directory)


async def test_lists_groups_through_the_running_service(socket_path: str, capsys):
  controller = GroupsController()
  server = IpcServer(socket_path, controller)
  await server.start()
  try:
    await run_findgroup(FindGroupOptions(config="/nonexistent.yaml", socket=socket_path))
    await run_findgroup(
      FindGroupOptions(config="/nonexistent.yaml", socket=socket_path, pause="1m")
    )
  finally:
    await server.close()
  output = capsys.readouterr().out
  assert "Connected to running waypost" in output
  assert '"From Service"' in output
  assert "Showing cached results from running service" in output
  assert 'Success: Account "" paused for 1m0s' in output
  assert controller.calls == [("groups", "", "False"), ("pause", "", "0:01:00")]


async def test_reconnect_needs_a_running_service(socket_path: str):
  with pytest.raises(FindGroupError, match="not running"):
    await run_findgroup(
      FindGroupOptions(config="/nonexistent.yaml", socket=socket_path, reconnect=True)
    )


async def test_lists_cached_groups_without_the_service(socket_path: str, tmp_path: Path, capsys):
  app_db = tmp_path / "app.db"
  storage = SqliteStorage(app_db)
  cache = GroupCacheStore(storage)
  await cache.create_schema()
  await cache.save_groups([GroupRecord("2@g.us", "Cached Group")], datetime(2026, 1, 1, tzinfo=UTC))
  storage.close()

  await run_findgroup(
    FindGroupOptions(config="/nonexistent.yaml", socket=socket_path, app_db=str(app_db))
  )
  output = capsys.readouterr().out
  assert '"Cached Group"' in output
  assert f"Showing cached results from {app_db}" in output


async def test_refresh_without_the_service_refuses_an_unpaired_session(
  socket_path: str, tmp_path: Path
):
  with pytest.raises(FindGroupError, match="empty or not logged in"):
    await run_findgroup(
      FindGroupOptions(
        config="/nonexistent.yaml",
        socket=socket_path,
        app_db=str(tmp_path / "app.db"),
        db=str(tmp_path / "missing.db"),
        refresh=True,
      )
    )


async def test_unknown_account_needs_a_readable_config(socket_path: str):
  with pytest.raises(FindGroupError, match="Failed to load config"):
    await run_findgroup(
      FindGroupOptions(config="/nonexistent.yaml", socket=socket_path, account="someone")
    )
