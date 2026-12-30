"""Local control API: HTTP over a Unix socket. Port of `pkg/ipc/server.go`.

`waypost findgroup` (and the Go `findgroup`) use it to list groups, and to reconnect or
pause an account without restarting the service. Same endpoints and JSON as Go:

- `GET /status`
- `GET /groups?account=<name>&refresh=<bool>`
- `GET /groups/info?account=<name>&jid=<jid>&include_invite_link=<bool>&include_requests=<bool>`
- `POST /groups` (create a group and optionally configure it)
- `POST /groups/configure` & `PATCH /groups` (configure group settings, participants, links)
- `GET /groups/invite-link` & `POST /groups/invite-link`
- `POST /groups/join`
- `POST /groups/leave`
- `POST /reconnect?account=<name>` (empty account: all accounts)
- `POST /pause?account=<name>&duration=<30s>` (empty account: all accounts)
"""

from __future__ import annotations

import json
import logging
import os
from datetime import timedelta
from pathlib import Path
from typing import Protocol

from aiohttp import web

from waypost.groupcache import GroupRecord
from waypost.ipc.client import IpcClient
from waypost.ipc.types import (
  ActionResponse,
  ConfigureGroupRequest,
  CreateGroupRequest,
  GroupDetailsResponse,
  GroupsResponse,
  InviteLinkResponse,
  JoinGroupRequest,
  JsonObject,
  PartialGroupCreationError,
  StatusResponse,
  go_duration_string,
)
from waypost.parsing import parse_duration
from waypost.text.gostr import quote_string
from waypost.whatsapp.backend import GroupDetails

log = logging.getLogger(__name__)

_SHUTDOWN_TIMEOUT = timedelta(seconds=3)
_DEFAULT_PAUSE = "30s"


class ServiceController(Protocol):
  """What the running service exposes over IPC. Errors are raised as exceptions."""

  async def get_status(self) -> StatusResponse: ...

  async def get_groups(self, account_name: str, refresh: bool) -> list[GroupRecord]: ...

  async def get_group_details(
    self,
    account_name: str,
    jid: str,
    *,
    include_invite_link: bool = False,
    include_requests: bool = False,
  ) -> GroupDetails: ...

  async def create_group(self, request: CreateGroupRequest) -> GroupDetails: ...

  async def configure_group(self, request: ConfigureGroupRequest) -> GroupDetails: ...

  async def get_group_invite_link(
    self, account_name: str, jid: str, *, revoke: bool = False
  ) -> str: ...

  async def join_group_with_link(self, account_name: str, code: str) -> GroupDetails: ...

  async def leave_group(self, account_name: str, jid: str) -> None: ...

  async def reconnect_account(self, account_name: str) -> None: ...

  def pause_account(self, account_name: str, duration: timedelta) -> None: ...

  async def send_message(self, account_name: str, recipient_jid: str, text: str) -> None: ...


class IpcStartError(Exception):
  """The socket is in use by another running instance, or cannot be created."""


class IpcServer:
  def __init__(self, socket_path: str, controller: ServiceController) -> None:
    self.socket_path = socket_path
    self._controller = controller
    self._runner: web.AppRunner | None = None

  async def start(self) -> None:
    """Listen on the socket. A stale socket file from a crashed run is removed first."""
    Path(self.socket_path).parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(self.socket_path):
      if await IpcClient(self.socket_path).is_available():
        raise IpcStartError(
          f"another service instance is already listening on socket {self.socket_path}"
        )
      try:
        os.remove(self.socket_path)
      except OSError as error:
        raise IpcStartError(
          f"failed to remove stale socket file {self.socket_path}: {error}"
        ) from error

    application = web.Application()
    application.router.add_get("/status", self._handle_status)
    application.router.add_get("/groups", self._handle_groups)
    application.router.add_get("/groups/info", self._handle_group_info)
    application.router.add_post("/groups", self._handle_create_group)
    application.router.add_post("/groups/configure", self._handle_configure_group)
    application.router.add_patch("/groups", self._handle_configure_group)
    application.router.add_get("/groups/invite-link", self._handle_group_invite_link)
    application.router.add_post("/groups/invite-link", self._handle_group_invite_link)
    application.router.add_post("/groups/join", self._handle_join_group)
    application.router.add_post("/groups/leave", self._handle_leave_group)
    application.router.add_post("/reconnect", self._handle_reconnect)
    application.router.add_post("/pause", self._handle_pause)
    application.router.add_post("/send", self._handle_send)

    runner = web.AppRunner(application, shutdown_timeout=_SHUTDOWN_TIMEOUT.total_seconds())
    await runner.setup()
    try:
      await web.UnixSite(runner, self.socket_path).start()
    except OSError as error:
      await runner.cleanup()
      raise IpcStartError(f"failed to listen on unix socket {self.socket_path}: {error}") from error
    self._runner = runner
    os.chmod(self.socket_path, 0o600)  # the owning user only

  async def close(self) -> None:
    if self._runner is not None:
      await self._runner.cleanup()
      self._runner = None
    try:
      os.remove(self.socket_path)
    except FileNotFoundError:
      pass

  # --- handlers --------------------------------------------------------------------------

  async def _handle_status(self, request: web.Request) -> web.Response:
    status = await self._controller.get_status()
    return _json_response(status.to_json())

  async def _handle_groups(self, request: web.Request) -> web.Response:
    account_name = request.query.get("account", "")
    refresh = _parse_go_bool(request.query.get("refresh", ""))
    try:
      groups = await self._controller.get_groups(account_name, refresh)
    except Exception as error:
      return _error_response(error)
    response = GroupsResponse(account_name, "waypost", tuple(groups), refresh)
    return _json_response(response.to_json())

  async def _handle_group_info(self, request: web.Request) -> web.Response:
    account_name = request.query.get("account", "").strip()
    jid = request.query.get("jid", "").strip()
    if not jid:
      return _error_response(ValueError("missing required query parameter 'jid'"))
    include_invite_link = _parse_go_bool(request.query.get("include_invite_link", ""))
    include_requests = _parse_go_bool(request.query.get("include_requests", ""))
    try:
      details = await self._controller.get_group_details(
        account_name,
        jid,
        include_invite_link=include_invite_link,
        include_requests=include_requests,
      )
    except Exception as error:
      return _error_response(error)
    return _json_response(GroupDetailsResponse(account_name, details).to_json())

  async def _handle_create_group(self, request: web.Request) -> web.Response:
    try:
      body = await _read_json_body(request, query_keys=("account",))
      create_request = CreateGroupRequest.from_json(body)
      details = await self._controller.create_group(create_request)
    except Exception as error:
      return _error_response(error)
    return _json_response(GroupDetailsResponse(create_request.account, details).to_json())

  async def _handle_configure_group(self, request: web.Request) -> web.Response:
    try:
      body = await _read_json_body(request, query_keys=("account", "jid"))
      configure_request = ConfigureGroupRequest.from_json(body)
      details = await self._controller.configure_group(configure_request)
    except Exception as error:
      return _error_response(error)
    return _json_response(GroupDetailsResponse(configure_request.account, details).to_json())

  async def _handle_group_invite_link(self, request: web.Request) -> web.Response:
    try:
      body = await _read_optional_json_or_query(request, query_keys=("account", "jid"))
      account_name = _extract_string(body, "account")
      jid = _extract_string(body, "jid")
      if not jid:
        raise ValueError("missing required 'jid'")
      revoke = _extract_bool_flag(body, request.query.get("revoke", ""), "revoke")
      invite_link = await self._controller.get_group_invite_link(account_name, jid, revoke=revoke)
    except Exception as error:
      return _error_response(error)
    return _json_response(InviteLinkResponse(account_name, jid, invite_link).to_json())

  async def _handle_join_group(self, request: web.Request) -> web.Response:
    try:
      body = await _read_optional_json_or_query(request, query_keys=("account", "code"))
      join_request = JoinGroupRequest.from_json(body)
      details = await self._controller.join_group_with_link(join_request.account, join_request.code)
    except Exception as error:
      return _error_response(error)
    return _json_response(GroupDetailsResponse(join_request.account, details).to_json())

  async def _handle_leave_group(self, request: web.Request) -> web.Response:
    try:
      body = await _read_optional_json_or_query(request, query_keys=("account", "jid"))
      account_name = _extract_string(body, "account")
      jid = _extract_string(body, "jid")
      if not jid:
        raise ValueError("missing required 'jid'")
      await self._controller.leave_group(account_name, jid)
    except Exception as error:
      return _error_response(error)
    message = f"Left group {quote_string(jid)}"
    return _json_response(ActionResponse(True, message, jid=jid).to_json())

  async def _handle_reconnect(self, request: web.Request) -> web.Response:
    account_name = request.query.get("account", "").strip()
    try:
      await self._controller.reconnect_account(account_name)
    except Exception as error:
      return _error_response(error)
    message = f"Successfully reconnected account {quote_string(account_name)}"
    return _json_response(ActionResponse(True, message).to_json())

  async def _handle_pause(self, request: web.Request) -> web.Response:
    account_name = request.query.get("account", "").strip()
    duration_text = request.query.get("duration", "").strip() or _DEFAULT_PAUSE
    try:
      duration = parse_duration(duration_text)
    except ValueError as error:
      return web.Response(status=400, text=f"Invalid duration: {error}\n")
    try:
      self._controller.pause_account(account_name, duration)
    except Exception as error:
      return _error_response(error)
    message = f"Account {quote_string(account_name)} paused for {go_duration_string(duration)}"
    return _json_response(ActionResponse(True, message).to_json())

  async def _handle_send(self, request: web.Request) -> web.Response:
    try:
      body = await _read_json_body(request, query_keys=("account", "jid"))
      account_name = _extract_string(body, "account")
      recipient_jid = _extract_string(body, "jid")
      message_text = _extract_string(body, "text")
      if not recipient_jid:
        raise ValueError("missing required 'jid'")
      if not message_text:
        raise ValueError("missing required 'text'")
      await self._controller.send_message(account_name, recipient_jid, message_text)
    except Exception as error:
      return _error_response(error)
    return _json_response(
      ActionResponse(
        True, f"Sent message to {quote_string(recipient_jid)}", jid=recipient_jid
      ).to_json()
    )


def _parse_go_bool(text: str) -> bool:
  """Go's `strconv.ParseBool`; anything it rejects counts as false (as in the Go server)."""
  return text in ("1", "t", "T", "true", "TRUE", "True")


def _json_response(body: JsonObject, status: int = 200) -> web.Response:
  # A trailing newline, like Go's json.Encoder.
  text = json.dumps(body, ensure_ascii=False) + "\n"
  return web.Response(status=status, text=text, content_type="application/json")


def _error_response(error: Exception) -> web.Response:
  log.warning("[IPC Server] Request failed: %s", error)
  created_jid = error.jid if isinstance(error, PartialGroupCreationError) else ""
  status = 400 if isinstance(error, ValueError) else 500
  return _json_response(
    ActionResponse(False, str(error), jid=created_jid).to_json(),
    status=status,
  )


async def _read_json_body(request: web.Request, *, query_keys: tuple[str, ...] = ()) -> JsonObject:
  raw_text = await request.text()
  if not raw_text.strip():
    raise ValueError("expected JSON request body")
  try:
    decoded = json.loads(raw_text)
  except json.JSONDecodeError as error:
    raise ValueError(f"invalid JSON body: {error}") from error
  if not isinstance(decoded, dict):
    raise ValueError("expected JSON object body")
  _merge_query_params(decoded, request, query_keys)
  return decoded


async def _read_optional_json_or_query(
  request: web.Request, *, query_keys: tuple[str, ...] = ()
) -> JsonObject:
  raw_text = (await request.text()).strip()
  body: JsonObject = {}
  if raw_text:
    try:
      decoded = json.loads(raw_text)
    except json.JSONDecodeError as error:
      raise ValueError(f"invalid JSON body: {error}") from error
    if not isinstance(decoded, dict):
      raise ValueError("expected JSON object body")
    body = decoded
  _merge_query_params(body, request, query_keys)
  return body


def _merge_query_params(
  body: JsonObject, request: web.Request, query_keys: tuple[str, ...]
) -> None:
  for key in query_keys:
    query_value = request.query.get(key, "").strip()
    if not query_value:
      continue
    existing = body.get(key)
    if existing is not None:
      if not isinstance(existing, str):
        raise ValueError(f"invalid {key!r}: expected string")
      if existing.strip():
        if existing.strip() != query_value:
          raise ValueError(f"conflicting {key!r} in query parameter and JSON body")
        continue
    body[key] = query_value


def _extract_string(body: JsonObject, key: str) -> str:
  if key not in body or body[key] is None:
    return ""
  value = body[key]
  if not isinstance(value, str):
    raise ValueError(f"invalid {key!r}: expected string")
  return value.strip()


def _extract_bool_flag(body: JsonObject, query_value: str, key: str) -> bool:
  if key in body and body[key] is not None:
    value = body[key]
    if not isinstance(value, bool):
      raise ValueError(f"invalid {key!r}: expected boolean")
    return value
  return _parse_go_bool(query_value)
