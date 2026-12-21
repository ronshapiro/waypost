"""Ports pkg/ipc/ipc_test.go and service_controller_test.go."""

from __future__ import annotations

import base64
import os
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiohttp
import pytest

from fakes import FakeBackend
from waypost.config import AppConfig
from waypost.groupcache import GroupCacheStore, GroupRecord, SubgroupRecord
from waypost.ipc.client import IpcClient, IpcError, IpcGroupError
from waypost.ipc.controller import AccountNotFoundError, IpcServiceController
from waypost.ipc.server import IpcServer, IpcStartError
from waypost.ipc.types import (
  AccountStatus,
  ConfigureGroupRequest,
  CreateGroupRequest,
  GroupDetailsResponse,
  GroupsResponse,
  InviteLinkResponse,
  JoinGroupRequest,
  PartialGroupCreationError,
  StatusResponse,
  go_duration_string,
)
from waypost.storage import SqliteStorage
from waypost.whatsapp.account import AccountClient
from waypost.whatsapp.accounts import AccountRegistry
from waypost.whatsapp.backend import GroupDetails, GroupParticipantInfo, WhatsAppGroupError

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
TEST_GROUP = GroupRecord("123456789@g.us", "Test Group")


class FakeController:
  def __init__(self, fail: bool = False, fail_partial: bool = False) -> None:
    self.fail = fail
    self.fail_partial = fail_partial
    self.calls: list[tuple[str, ...]] = []
    self.last_create_request: CreateGroupRequest | None = None
    self.last_configure_request: ConfigureGroupRequest | None = None

  async def get_status(self) -> StatusResponse:
    return StatusResponse(
      status="running",
      pid=12345,
      uptime_seconds=100,
      accounts=(
        AccountStatus("Primary", True, "12345@s.whatsapp.net"),
        AccountStatus("secondary", True, "67890@s.whatsapp.net"),
      ),
    )

  async def get_groups(self, account_name: str, refresh: bool) -> list[GroupRecord]:
    self.calls.append(("groups", account_name, str(refresh)))
    if self.fail:
      raise RuntimeError("simulated database failure")
    return [TEST_GROUP]

  async def get_group_details(
    self,
    account_name: str,
    jid: str,
    *,
    include_invite_link: bool = False,
    include_requests: bool = False,
  ) -> GroupDetails:
    self.calls.append(
      ("group_info", account_name, jid, str(include_invite_link), str(include_requests))
    )
    if self.fail:
      raise WhatsAppGroupError("simulated group info failure")
    return GroupDetails(
      jid=jid,
      name="Test Group",
      topic="Group description",
      owner_jid="12345@s.whatsapp.net",
      announce=True,
      locked=True,
      participants=(GroupParticipantInfo(jid="12345@s.whatsapp.net", is_super_admin=True),),
      invite_link="https://chat.whatsapp.com/TestInvite" if include_invite_link else "",
      pending_requests=("999@s.whatsapp.net",) if include_requests else (),
    )

  async def create_group(self, request: CreateGroupRequest) -> GroupDetails:
    self.calls.append(("create_group", request.account, request.name))
    self.last_create_request = request
    if self.fail_partial:
      raise PartialGroupCreationError("120363000111@g.us", "created group, config failed")
    if self.fail:
      raise WhatsAppGroupError("simulated create failure")
    return GroupDetails(
      jid="120363000111@g.us",
      name=request.name,
      topic=request.topic or "",
      announce=request.announce is True,
      locked=request.locked is True,
      is_parent=request.is_parent,
      linked_parent_jid=request.linked_parent or "",
      invite_link="https://chat.whatsapp.com/CreatedLink" if request.include_invite_link else "",
    )

  async def configure_group(self, request: ConfigureGroupRequest) -> GroupDetails:
    self.calls.append(("configure_group", request.account, request.jid))
    self.last_configure_request = request
    if self.fail:
      raise WhatsAppGroupError("simulated configure failure")
    return GroupDetails(
      jid=request.jid,
      name=request.name or "Configured Group",
      topic=request.topic or "",
      announce=request.announce is True,
      locked=request.locked is True,
      invite_link=(
        "https://chat.whatsapp.com/ConfiguredLink"
        if (request.include_invite_link or request.revoke_invite_link)
        else ""
      ),
    )

  async def get_group_invite_link(
    self, account_name: str, jid: str, *, revoke: bool = False
  ) -> str:
    self.calls.append(("invite_link", account_name, jid, str(revoke)))
    if self.fail:
      raise WhatsAppGroupError("simulated invite link failure")
    return "https://chat.whatsapp.com/Revoked" if revoke else "https://chat.whatsapp.com/Active"

  async def join_group_with_link(self, account_name: str, code: str) -> GroupDetails:
    self.calls.append(("join_group", account_name, code))
    if self.fail:
      raise WhatsAppGroupError("simulated join failure")
    return GroupDetails(jid="120363999@g.us", name="Joined via Link")

  async def leave_group(self, account_name: str, jid: str) -> None:
    self.calls.append(("leave_group", account_name, jid))
    if self.fail:
      raise WhatsAppGroupError("simulated leave failure")

  async def reconnect_account(self, account_name: str) -> None:
    self.calls.append(("reconnect", account_name))
    if self.fail:
      raise ConnectionError("simulated reconnect failure")

  def pause_account(self, account_name: str, duration: timedelta) -> None:
    self.calls.append(("pause", account_name, str(duration.total_seconds())))


@pytest.fixture
def socket_path() -> Iterator[str]:
  """A short path under /tmp: macOS limits Unix socket paths to ~104 bytes."""
  directory = tempfile.mkdtemp(prefix="ipc_", dir="/tmp")
  path = os.path.join(directory, "test.sock")
  yield path
  if os.path.lexists(path):
    os.remove(path)
  os.rmdir(directory)


async def started_server(socket_path: str, controller: object) -> IpcServer:
  server = IpcServer(socket_path, controller)  # type: ignore[arg-type]
  await server.start()
  return server


async def test_ipc_server_and_client(socket_path: str):
  controller = FakeController()
  server = await started_server(socket_path, controller)
  client = IpcClient(socket_path)
  try:
    assert await client.is_available()
    assert oct(os.stat(socket_path).st_mode & 0o777) == "0o600"

    status = await client.get_status()
    assert status.status == "running"
    assert len(status.accounts) == 2

    groups = await client.get_groups("primary", refresh=False)
    assert [group.name for group in groups.groups] == ["Test Group"]
    assert groups.source == "waypost"
    assert not groups.refreshed

    reconnected = await client.reconnect("secondary")
    assert reconnected.success
    assert reconnected.message == 'Successfully reconnected account "secondary"'

    paused = await client.pause("secondary", timedelta(seconds=10))
    assert paused.success
    assert paused.message == 'Account "secondary" paused for 10s'
    assert ("pause", "secondary", "10.0") in controller.calls
  finally:
    await server.close()
  assert not os.path.exists(socket_path)


async def test_ipc_stale_socket_cleanup(socket_path: str):
  Path(socket_path).write_text("stale data")
  server = await started_server(socket_path, FakeController())
  try:
    assert await IpcClient(socket_path).is_available()
  finally:
    await server.close()


async def test_ipc_server_duplicate_rejection(socket_path: str):
  first = await started_server(socket_path, FakeController())
  try:
    with pytest.raises(IpcStartError, match="already listening"):
      await started_server(socket_path, FakeController())
    assert await IpcClient(socket_path).is_available()  # the first one keeps its socket
  finally:
    await first.close()


async def test_ipc_controller_errors(socket_path: str):
  server = await started_server(socket_path, FakeController(fail=True))
  client = IpcClient(socket_path)
  try:
    with pytest.raises(IpcError, match="simulated database failure"):
      await client.get_groups("primary", refresh=True)
    with pytest.raises(IpcError, match="simulated reconnect failure"):
      await client.reconnect("primary")
  finally:
    await server.close()


async def test_ipc_pause_rejects_a_bad_duration(socket_path: str):
  import aiohttp

  server = await started_server(socket_path, FakeController())
  try:
    connector = aiohttp.UnixConnector(path=socket_path)
    async with (
      aiohttp.ClientSession(connector=connector) as session,
      session.post("http://unix/pause", params={"duration": "soon"}) as response,
    ):
      assert response.status == 400
      assert "Invalid duration" in await response.text()
      async with session.post("http://unix/status") as wrong_method:
        assert wrong_method.status == 405
  finally:
    await server.close()


async def test_client_is_unavailable_without_a_server(socket_path: str):
  assert not await IpcClient(socket_path).is_available()


def test_groups_json_round_trip_matches_go_field_names():
  parent = GroupRecord(
    "1@g.us", "Community", is_parent=True, subgroups=(SubgroupRecord("1@g.us", "2@g.us", "Sub"),)
  )
  response = GroupsResponse("primary", "waypost", (parent, TEST_GROUP), True)
  body = response.to_json()
  assert body["groups"][0] == {
    "jid": "1@g.us",
    "name": "Community",
    "is_parent": True,
    "subgroups": [{"parent_jid": "1@g.us", "jid": "2@g.us", "name": "Sub"}],
  }
  assert "subgroups" not in body["groups"][1]  # omitempty
  assert GroupsResponse.from_json(body) == response


def test_status_json_omits_empty_fields():
  body = StatusResponse("running", 1, 2, (AccountStatus("Primary", False),)).to_json()
  assert "running_commit" not in body
  assert body["accounts"] == [{"name": "Primary", "connected": False}]


@pytest.mark.parametrize(
  ("duration", "expected"),
  [
    (timedelta(0), "0s"),
    (timedelta(seconds=10), "10s"),
    (timedelta(seconds=90), "1m30s"),
    (timedelta(hours=1), "1h0m0s"),
    (timedelta(milliseconds=500), "500ms"),
    (timedelta(seconds=1.5), "1.5s"),
  ],
)
def test_go_duration_string(duration: timedelta, expected: str):
  assert go_duration_string(duration) == expected


# --- service controller (service_controller_test.go) --------------------------------------


def make_controller(
  tmp_path: Path, secondary: bool = True
) -> tuple[IpcServiceController, dict[str, FakeBackend]]:
  accounts = AccountRegistry()
  backends = {"Primary": FakeBackend(connected=True, jid="111@s.whatsapp.net")}
  if secondary:
    backends["secondary"] = FakeBackend()
  for name, backend in backends.items():
    account = AccountClient(name, backend)
    account.attach(backend.listener)
    accounts.register(name, account)
  settings = AppConfig(app_db_path=str(tmp_path / "app.db"))
  return IpcServiceController(accounts, settings, "abc123", clock=lambda: NOW), backends


async def test_service_controller_get_status(tmp_path: Path):
  controller, _ = make_controller(tmp_path)
  status = await controller.get_status()
  assert status.status == "running"
  assert status.pid == os.getpid()
  assert status.running_commit == "abc123"
  assert status.accounts == (
    AccountStatus("Primary", True, "111@s.whatsapp.net"),
    AccountStatus("secondary", False, ""),
  )


async def test_service_controller_get_groups_cached(tmp_path: Path):
  storage = SqliteStorage(tmp_path / "app.db")
  cache = GroupCacheStore(storage)
  await cache.create_schema()
  await cache.save_groups([GroupRecord("120363001@g.us", "Community Chat")], NOW)
  storage.close()

  controller, backends = make_controller(tmp_path)
  groups = await controller.get_groups("primary", refresh=False)
  assert [group.name for group in groups] == ["Community Chat"]
  assert backends["Primary"].fetch_groups_calls == 0


async def test_service_controller_get_groups_refresh_saves_per_account_cache(tmp_path: Path):
  controller, backends = make_controller(tmp_path)
  backends["secondary"].joined_groups = [GroupRecord("9@g.us", "Fresh")]

  groups = await controller.get_groups("secondary", refresh=True)
  assert [group.name for group in groups] == ["Fresh"]
  assert backends["secondary"].connect_calls == 1  # ensure_connected reconnected it

  storage = SqliteStorage(tmp_path / "app_secondary.db")
  try:
    assert [group.jid for group in await GroupCacheStore(storage).get_groups()] == ["9@g.us"]
  finally:
    storage.close()


async def test_service_controller_get_groups_fetches_when_cache_is_empty(tmp_path: Path):
  controller, backends = make_controller(tmp_path)
  backends["Primary"].joined_groups = [TEST_GROUP]
  assert await controller.get_groups("", refresh=False) == [TEST_GROUP]
  assert backends["Primary"].fetch_groups_calls == 1


async def test_service_controller_resolve_account_not_found(tmp_path: Path):
  controller, _ = make_controller(tmp_path)
  with pytest.raises(AccountNotFoundError, match='account "unknown_account" not found'):
    await controller.get_groups("unknown_account", refresh=False)


async def test_service_controller_pause_account(tmp_path: Path):
  controller, _ = make_controller(tmp_path)
  controller.pause_account("secondary", timedelta(seconds=10))
  assert controller._accounts.get("secondary").is_paused()  # pyright: ignore
  assert not controller._accounts.primary.is_paused()  # pyright: ignore
  with pytest.raises(AccountNotFoundError):
    controller.pause_account("non_existent", timedelta(seconds=5))
  for account in controller._accounts:  # pyright: ignore
    await account.close()


async def test_service_controller_reconnect_all_collects_failures(tmp_path: Path):
  controller, backends = make_controller(tmp_path)
  backends["secondary"].connect_error = OSError("network down")
  with pytest.raises(ConnectionError, match="reconnection failed for some accounts: secondary"):
    await controller.reconnect_account("")
  for account in controller._accounts:  # pyright: ignore
    await account.close()


# --- group creation & configuration IPC ------------------------------------------------


async def test_ipc_group_endpoints_end_to_end(socket_path: str):
  controller = FakeController()
  server = await started_server(socket_path, controller)
  client = IpcClient(socket_path)
  encoded_photo = base64.b64encode(b"fake-jpeg").decode("ascii")
  try:
    created = await client.create_group(
      CreateGroupRequest(
        name="Class 3A",
        account="secondary",
        participants=("972501234567",),
        linked_parent="120363000000000000@g.us",
        topic="Homework updates",
        announce=True,
        locked=True,
        join_approval_mode=True,
        member_add_mode="admin_add",
        photo_base64=encoded_photo,
        disappearing_timer_seconds=86400,
        promote_participants=("972501234567",),
        include_invite_link=True,
      )
    )
    assert created.group.jid == "120363000111@g.us"
    assert created.group.invite_link == "https://chat.whatsapp.com/CreatedLink"
    assert controller.last_create_request is not None
    assert controller.last_create_request.photo_base64 == encoded_photo

    configured = await client.configure_group(
      ConfigureGroupRequest(
        jid="120363000111@g.us",
        account="primary",
        name="Class 3A Renamed",
        announce=False,
        add_participants=("972507654321",),
        revoke_invite_link=True,
      )
    )
    assert configured.group.name == "Class 3A Renamed"
    assert configured.group.invite_link == "https://chat.whatsapp.com/ConfiguredLink"

    info = await client.get_group_info(
      "120363000111@g.us", include_invite_link=True, include_requests=True
    )
    assert info.group.topic == "Group description"
    assert info.group.pending_requests == ("999@s.whatsapp.net",)
    assert info.group.invite_link == "https://chat.whatsapp.com/TestInvite"

    invite = await client.get_group_invite_link("120363000111@g.us", revoke=True)
    assert invite.invite_link == "https://chat.whatsapp.com/Revoked"

    joined = await client.join_group("https://chat.whatsapp.com/Abc123")
    assert joined.group.jid == "120363999@g.us"

    left = await client.leave_group("120363000111@g.us")
    assert left.success
    assert left.jid == "120363000111@g.us"
  finally:
    await server.close()


async def test_ipc_patch_groups_and_get_invite_link_aliases(socket_path: str):
  controller = FakeController()
  server = await started_server(socket_path, controller)
  try:
    connector = aiohttp.UnixConnector(path=socket_path)
    async with aiohttp.ClientSession(connector=connector) as session:
      async with session.patch(
        "http://unix/groups",
        params={"jid": "120363000111@g.us"},
        json={"announce": True},
      ) as patch_response:
        assert patch_response.status == 200
        patch_json = await patch_response.json()
        assert patch_json["jid"] == "120363000111@g.us"
        assert patch_json["group"]["announce"] is True

      async with session.get(
        "http://unix/groups/invite-link",
        params={"jid": "120363000111@g.us"},
      ) as link_response:
        assert link_response.status == 200
        assert (await link_response.json())["invite_link"] == "https://chat.whatsapp.com/Active"
  finally:
    await server.close()


async def test_ipc_group_validation_and_partial_creation_errors(socket_path: str):
  server = await started_server(socket_path, FakeController(fail_partial=True))
  client = IpcClient(socket_path)
  try:
    with pytest.raises(IpcGroupError, match="created group") as caught:
      await client.create_group(CreateGroupRequest(name="Partial Group"))
    assert caught.value.jid == "120363000111@g.us"

    connector = aiohttp.UnixConnector(path=socket_path)
    async with aiohttp.ClientSession(connector=connector) as session:
      async with session.post("http://unix/groups", data="not json") as bad_json:
        assert bad_json.status == 400
      async with session.post("http://unix/groups", json={"participants": []}) as missing_name:
        assert missing_name.status == 400
      async with session.post(
        "http://unix/groups",
        params={"account": "primary"},
        json={"account": "secondary", "name": "Conflict"},
      ) as conflict:
        assert conflict.status == 400
      async with session.get("http://unix/groups/info") as missing_jid:
        assert missing_jid.status == 400
      async with session.post(
        "http://unix/groups/configure",
        json={"jid": "1@g.us", "disappearing_timer_seconds": True},
      ) as bad_int:
        assert bad_int.status == 400
  finally:
    await server.close()


def test_group_ipc_types_round_trip():
  create_request = CreateGroupRequest(
    name="Parents",
    account="primary",
    participants=("972501234567",),
    linked_parent="100@g.us",
    is_parent=True,
    default_membership_approval_mode="request_required",
    topic="Updates",
    announce=True,
    locked=False,
    join_approval_mode=True,
    member_add_mode="admin_add",
    disappearing_timer_seconds=604800,
    promote_participants=("972501234567",),
    include_invite_link=True,
  )
  assert CreateGroupRequest.from_json(create_request.to_json()) == create_request

  configure_request = ConfigureGroupRequest(
    jid="100@g.us",
    name="Renamed",
    add_participants=("972501112222",),
    remove_participants=("972503334444",),
    promote_participants=("972501112222",),
    demote_participants=("972505556666",),
    approve_requests=("11@lid",),
    reject_requests=("22@lid",),
    link_parent="200@g.us",
    unlink_parent="300@g.us",
    link_subgroups=("400@g.us",),
    unlink_subgroups=("500@g.us",),
    revoke_invite_link=True,
  )
  assert ConfigureGroupRequest.from_json(configure_request.to_json()) == configure_request

  details = GroupDetails(
    jid="100@g.us",
    name="Parents",
    topic="Updates",
    owner_jid="111@s.whatsapp.net",
    announce=True,
    locked=True,
    is_parent=True,
    default_membership_approval_mode="request_required",
    linked_parent_jid="99@g.us",
    is_default_sub=True,
    ephemeral_timer_seconds=86400,
    participants=(
      GroupParticipantInfo(
        jid="11@lid",
        phone_jid="111@s.whatsapp.net",
        is_admin=True,
        is_super_admin=True,
        display_name="Admin",
      ),
    ),
    invite_link="https://chat.whatsapp.com/XYZ",
    pending_requests=("22@lid",),
    warnings=("one warning",),
  )
  response = GroupDetailsResponse("primary", details)
  assert GroupDetailsResponse.from_json(response.to_json()) == response

  invite_response = InviteLinkResponse("primary", "100@g.us", "https://chat.whatsapp.com/XYZ")
  assert InviteLinkResponse.from_json(invite_response.to_json()) == invite_response

  join_request = JoinGroupRequest(code="XYZ", account="primary")
  assert JoinGroupRequest.from_json(join_request.to_json()) == join_request

  with pytest.raises(ValueError, match="photo_base64"):
    CreateGroupRequest.from_json({"name": "Bad", "photo_base64": "not-valid-base64!"})


async def test_service_controller_create_configure_join_and_leave_sync_cache(tmp_path: Path):
  controller, backends = make_controller(tmp_path)
  storage = SqliteStorage(tmp_path / "app.db")
  cache = GroupCacheStore(storage)
  await cache.create_schema()
  await cache.add_or_update_group(
    GroupRecord("120363900000000000@g.us", "Community", is_parent=True), NOW
  )
  storage.close()

  created = await controller.create_group(
    CreateGroupRequest(
      name="Subgroup One",
      participants=("972501234567",),
      linked_parent="120363900000000000@g.us",
      topic="Daily announcements",
      announce=True,
      locked=True,
      promote_participants=("972501234567",),
      include_invite_link=True,
    )
  )
  assert created.name == "Subgroup One"
  assert created.announce is True
  assert created.locked is True
  assert created.participants[0].is_admin is True
  assert created.invite_link.startswith("https://chat.whatsapp.com/")

  verify_storage = SqliteStorage(tmp_path / "app.db")
  try:
    cached = await GroupCacheStore(verify_storage).get_groups()
    cached_by_jid = {group.jid: group for group in cached}
    assert created.jid in cached_by_jid
    assert cached_by_jid["120363900000000000@g.us"].subgroups == (
      SubgroupRecord("120363900000000000@g.us", created.jid, "Subgroup One"),
    )
  finally:
    verify_storage.close()

  updated = await controller.configure_group(
    ConfigureGroupRequest(
      jid=created.jid,
      name="Subgroup Renamed",
      unlink_parent="120363900000000000@g.us",
      revoke_invite_link=True,
    )
  )
  assert updated.name == "Subgroup Renamed"
  assert "Revoked-" in updated.invite_link

  joined = await controller.join_group_with_link("", "InviteCode")
  assert joined.jid == "120363999000000001@g.us"

  await controller.leave_group("", created.jid)

  verify_after_leave = SqliteStorage(tmp_path / "app.db")
  try:
    cached_after = await GroupCacheStore(verify_after_leave).get_groups()
    cached_after_jids = {group.jid for group in cached_after}
    assert created.jid not in cached_after_jids
    assert joined.jid in cached_after_jids
    parent = next(group for group in cached_after if group.jid == "120363900000000000@g.us")
    assert parent.subgroups == ()
  finally:
    verify_after_leave.close()

  backends["Primary"].fail_group_step["configure_group"] = "topic rejected"
  with pytest.raises(PartialGroupCreationError) as partial_error:
    await controller.create_group(CreateGroupRequest(name="Half Created", topic="Boom"))
  assert partial_error.value.jid.endswith("@g.us")

  with pytest.raises(ValueError, match="no changes"):
    await controller.configure_group(ConfigureGroupRequest(jid=joined.jid))


async def test_ipc_send_endpoint(tmp_path: Path):
  import tempfile

  controller, backends = make_controller(tmp_path)
  with tempfile.TemporaryDirectory(dir="/tmp", prefix="wa-ipc-") as socket_dir:
    socket_path = str(Path(socket_dir) / "ipc.sock")
    server = IpcServer(socket_path, controller)
    await server.start()
    try:
      connector = aiohttp.UnixConnector(path=socket_path)
      async with aiohttp.ClientSession(connector=connector) as session:
        async with session.post(
          "http://unix/send",
          json={"account": "secondary", "jid": "120363001@g.us", "text": "hello"},
        ) as response:
          assert response.status == 200
          payload = await response.json()
          assert payload["success"] is True
          assert payload["jid"] == "120363001@g.us"

        async with session.post(
          "http://unix/send",
          json={"jid": "120363001@g.us", "text": ""},
        ) as bad_response:
          assert bad_response.status == 400
    finally:
      await server.close()

  assert backends["secondary"].sent == [("120363001@g.us", "hello")]
