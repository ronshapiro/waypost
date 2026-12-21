"""Client for the IPC API in `server.py`. Port of `pkg/ipc/client.go`.

Used by `waypost findgroup`, and by the server itself to tell a live socket from a stale one.
"""

from __future__ import annotations

import json
import os
from datetime import timedelta
from typing import Any

import aiohttp

from waypost.ipc.types import (
  ActionResponse,
  ConfigureGroupRequest,
  CreateGroupRequest,
  GroupDetailsResponse,
  GroupsResponse,
  InviteLinkResponse,
  JoinGroupRequest,
  JsonObject,
  StatusResponse,
)

# A refresh fetches every group from WhatsApp, which can take a while.
_REQUEST_TIMEOUT = timedelta(seconds=120)
_AVAILABILITY_TIMEOUT = timedelta(seconds=1)
_BASE_URL = "http://unix"


class IpcError(Exception):
  """The service answered with an error, or could not be reached."""


class IpcGroupError(IpcError):
  """A group IPC call failed, optionally carrying `jid` if creation succeeded before failing."""

  def __init__(self, message: str, *, jid: str = "") -> None:
    super().__init__(message)
    self.jid = jid


class IpcClient:
  def __init__(self, socket_path: str) -> None:
    self.socket_path = socket_path

  async def is_available(self) -> bool:
    """True if the socket exists and the service answers GET /status within a second."""
    if not os.path.exists(self.socket_path):
      return False
    try:
      await self.get_status(timeout=_AVAILABILITY_TIMEOUT)
    except (IpcError, OSError, aiohttp.ClientError, TimeoutError):
      return False
    return True

  async def get_status(self, timeout: timedelta = _REQUEST_TIMEOUT) -> StatusResponse:
    status, body = await self._request("GET", "/status", {}, timeout)
    if status != 200:
      raise IpcError(f"server returned status {status}")
    return StatusResponse.from_json(_decode(body, "status"))

  async def get_groups(self, account_name: str, refresh: bool) -> GroupsResponse:
    parameters = {"refresh": "true" if refresh else "false"}
    if account_name:
      parameters["account"] = account_name
    status, body = await self._request("GET", "/groups", parameters)
    _raise_for_status(status, body)
    return GroupsResponse.from_json(_decode(body, "groups"))

  async def get_group_info(
    self,
    jid: str,
    account_name: str = "",
    *,
    include_invite_link: bool = False,
    include_requests: bool = False,
  ) -> GroupDetailsResponse:
    parameters = {
      "jid": jid,
      "include_invite_link": "true" if include_invite_link else "false",
      "include_requests": "true" if include_requests else "false",
    }
    if account_name:
      parameters["account"] = account_name
    status, body = await self._request("GET", "/groups/info", parameters)
    _raise_for_status(status, body)
    return GroupDetailsResponse.from_json(_decode(body, "group info"))

  async def create_group(self, request: CreateGroupRequest) -> GroupDetailsResponse:
    status, body = await self._request("POST", "/groups", {}, json_body=request.to_json())
    _raise_for_status(status, body)
    return GroupDetailsResponse.from_json(_decode(body, "create group"))

  async def configure_group(self, request: ConfigureGroupRequest) -> GroupDetailsResponse:
    status, body = await self._request("POST", "/groups/configure", {}, json_body=request.to_json())
    _raise_for_status(status, body)
    return GroupDetailsResponse.from_json(_decode(body, "configure group"))

  async def get_group_invite_link(
    self, jid: str, account_name: str = "", *, revoke: bool = False
  ) -> InviteLinkResponse:
    payload: JsonObject = {"jid": jid, "revoke": revoke}
    if account_name:
      payload["account"] = account_name
    status, body = await self._request("POST", "/groups/invite-link", {}, json_body=payload)
    _raise_for_status(status, body)
    return InviteLinkResponse.from_json(_decode(body, "invite link"))

  async def join_group(self, code: str, account_name: str = "") -> GroupDetailsResponse:
    request = JoinGroupRequest(code=code, account=account_name)
    status, body = await self._request("POST", "/groups/join", {}, json_body=request.to_json())
    _raise_for_status(status, body)
    return GroupDetailsResponse.from_json(_decode(body, "join group"))

  async def leave_group(self, jid: str, account_name: str = "") -> ActionResponse:
    payload: JsonObject = {"jid": jid}
    if account_name:
      payload["account"] = account_name
    status, body = await self._request("POST", "/groups/leave", {}, json_body=payload)
    _raise_for_status(status, body)
    return ActionResponse.from_json(_decode(body, "leave group"))

  async def reconnect(self, account_name: str) -> ActionResponse:
    parameters = {"account": account_name} if account_name else {}
    return await self._action("/reconnect", parameters, "reconnect")

  async def pause(self, account_name: str, duration: timedelta) -> ActionResponse:
    parameters = {"duration": f"{duration.total_seconds():g}s"}
    if account_name:
      parameters["account"] = account_name
    return await self._action("/pause", parameters, "pause")

  async def _action(self, path: str, parameters: dict[str, str], what: str) -> ActionResponse:
    status, body = await self._request("POST", path, parameters)
    response = ActionResponse.from_json(_decode(body, what))
    if status != 200 and not response.success:
      raise IpcError(f"{what} failed: {response.message}")
    return response

  async def _request(
    self,
    method: str,
    path: str,
    parameters: dict[str, str],
    timeout: timedelta = _REQUEST_TIMEOUT,
    *,
    json_body: JsonObject | None = None,
  ) -> tuple[int, str]:
    connector = aiohttp.UnixConnector(path=self.socket_path)
    client_timeout = aiohttp.ClientTimeout(total=timeout.total_seconds())
    async with (
      aiohttp.ClientSession(connector=connector, timeout=client_timeout) as session,
      session.request(method, _BASE_URL + path, params=parameters, json=json_body) as response,
    ):
      return response.status, await response.text()


def _raise_for_status(status: int, body: str) -> None:
  if status == 200:
    return
  parsed = _parse_error_response(body)
  if parsed is not None and parsed.message:
    if parsed.jid:
      raise IpcGroupError(f"service error ({status}): {parsed.message}", jid=parsed.jid)
    raise IpcError(f"service error ({status}): {parsed.message}")
  raise IpcError(f"server returned status {status}")


def _decode(body: str, what: str) -> JsonObject:
  try:
    decoded: Any = json.loads(body)
  except json.JSONDecodeError as error:
    raise IpcError(f"failed to decode {what} response: {error}") from error
  if not isinstance(decoded, dict):
    raise IpcError(f"failed to decode {what} response: not a JSON object")
  return decoded


def _parse_error_response(body: str) -> ActionResponse | None:
  try:
    return ActionResponse.from_json(_decode(body, "error"))
  except IpcError:
    return None
