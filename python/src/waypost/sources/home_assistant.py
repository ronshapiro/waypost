"""Home Assistant events -> WhatsApp messages. Port of `home_assistant_listener.go`.

Home Assistant automations fire `event_type` (default `whatsapp_send`) with event data
`{kind, message}`. This listener subscribes over Home Assistant's WebSocket API, looks `kind`
up in `home_assistant.kinds` (falling back to `backup`, with the kind as a `[kind]` prefix) and
sends `message` to that account and JID. It reconnects with backoff, 1s doubling to 60s.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import timedelta
from typing import Any
from urllib.parse import quote

import aiohttp
from websockets.asyncio.client import ClientConnection, connect

from waypost.api import HomeAssistantError as HomeAssistantError
from waypost.api import HomeAssistantState
from waypost.config import HomeAssistantConfig, HomeAssistantKind
from waypost.services.keychain import KeychainError, read_generic_password

log = logging.getLogger(__name__)

TOKEN_ENVIRONMENT_VARIABLE = "HA_TOKEN"
_DEFAULT_KEYCHAIN_ACCOUNT = "ha_api"
_DEFAULT_KEYCHAIN_SERVICE = "home-assistant-token"
_DIAL_TIMEOUT = timedelta(seconds=15)
_REST_TIMEOUT = timedelta(seconds=15)
_READ_TIMEOUT = timedelta(seconds=90)
_WRITE_TIMEOUT = timedelta(seconds=10)
_PING_INTERVAL = timedelta(seconds=30)
_MAX_BACKOFF = timedelta(seconds=60)
_MAX_MESSAGE_BYTES = 1 << 20
_EVENT_QUEUE_SIZE = 100
_SUBSCRIBE_ID = 1

SendFunction = Callable[[str, str, str], Awaitable[None]]  # account, jid, text
TokenSource = Callable[[], Awaitable[str]]
JsonObject = dict[str, Any]


def token_source(config: HomeAssistantConfig) -> TokenSource:
  """`$HA_TOKEN`, else the macOS Keychain entry named in the config."""

  async def read_token() -> str:
    token = os.environ.get(TOKEN_ENVIRONMENT_VARIABLE, "").strip()
    if token:
      return token
    account = config.token_keychain_account or _DEFAULT_KEYCHAIN_ACCOUNT
    service = config.token_keychain_service or _DEFAULT_KEYCHAIN_SERVICE
    try:
      return await read_generic_password(account, service)
    except KeychainError as error:
      raise HomeAssistantError(f"no ${TOKEN_ENVIRONMENT_VARIABLE} and {error}") from error

  return read_token


class HomeAssistantListener:
  def __init__(
    self,
    config: HomeAssistantConfig,
    send: SendFunction,
    token: TokenSource | None = None,
    initial_backoff: timedelta = timedelta(seconds=1),
  ) -> None:
    self._config = config
    self._send = send
    self._token = token or token_source(config)
    self._initial_backoff = initial_backoff

  async def run(self) -> None:
    """Keep a subscription open until cancelled, reconnecting with backoff."""
    delay = self._initial_backoff
    while True:
      started = time.monotonic()
      try:
        await self.run_once()
        error: Exception = HomeAssistantError("connection closed")
      except Exception as raised:  # any failure just means: reconnect
        error = raised
      if time.monotonic() - started > _MAX_BACKOFF.total_seconds():
        delay = self._initial_backoff  # it was healthy for a while; restart the backoff
      log.warning(
        "[HomeAssistant] Disconnected: %s. Reconnecting in %gs...", error, delay.total_seconds()
      )
      await asyncio.sleep(delay.total_seconds())
      delay = min(delay * 2, _MAX_BACKOFF)

  async def run_once(self) -> None:
    """One connection: authenticate, subscribe, forward events until the socket fails."""
    url = self._config.websocket_url()
    try:
      token = await self._token()
    except Exception as error:
      raise HomeAssistantError(f"get token: {error}") from error

    async with connect(
      url,
      user_agent_header=self._config.get_user_agent(),
      open_timeout=_DIAL_TIMEOUT.total_seconds(),
      ping_interval=None,  # we send Home Assistant's own pings instead (see _keep_alive)
      max_size=_MAX_MESSAGE_BYTES,
    ) as connection:
      await self._authenticate(connection, token)
      await self._subscribe(connection, url)
      await self._forward_events(connection)

  # --- protocol --------------------------------------------------------------------------

  async def _authenticate(self, connection: ClientConnection, token: str) -> None:
    """auth_required -> auth -> auth_ok."""
    first = await _read(connection)
    if first.get("type") != "auth_required":
      raise HomeAssistantError(f"expected auth_required, got {first}")
    await _write(connection, {"type": "auth", "access_token": token})
    reply = await _read(connection)
    if reply.get("type") != "auth_ok":
      raise HomeAssistantError(
        f"authentication failed: {reply.get('type', '')} {reply.get('message', '')}"
      )

  async def _subscribe(self, connection: ClientConnection, url: str) -> None:
    event_type = self._config.get_event_type()
    await _write(
      connection, {"id": _SUBSCRIBE_ID, "type": "subscribe_events", "event_type": event_type}
    )
    reply = await _read(connection)
    if reply.get("type") != "result" or not reply.get("success"):
      raise HomeAssistantError(f"subscribe to {event_type!r} failed: {reply}")
    backup = ", backup configured" if self._config.backup is not None else ""
    log.info(
      "[HomeAssistant] Subscribed to %r events on %s (%d kind(s)%s)",
      event_type,
      url,
      len(self._config.kinds),
      backup,
    )

  async def _forward_events(self, connection: ClientConnection) -> None:
    """Read events and hand them to one sender task.

    A slow WhatsApp send never stalls the socket, and a single sender keeps messages in the
    order they were fired.
    """
    queue: asyncio.Queue[Any] = asyncio.Queue(_EVENT_QUEUE_SIZE)
    sender = asyncio.create_task(self._send_queued(queue))
    keep_alive = asyncio.create_task(_keep_alive(connection))
    try:
      await self._read_events(connection, queue)
    except asyncio.CancelledError:
      raise  # shutting down: drop what is still queued
    except Exception:
      await queue.join()  # the socket failed: send what was already received, then reconnect
      raise
    finally:
      keep_alive.cancel()
      sender.cancel()

  async def _read_events(self, connection: ClientConnection, queue: asyncio.Queue[Any]) -> None:
    """Runs until reading fails (the socket closed or went silent for too long)."""
    while True:
      message = await _read(connection)
      if message.get("type") != "event" or message.get("id") != _SUBSCRIBE_ID:
        continue  # pongs, etc.
      event = message.get("event")
      data = event.get("data") if isinstance(event, dict) else None
      try:
        queue.put_nowait(data)
      except asyncio.QueueFull:
        log.error("[HomeAssistant Error] Event queue full; dropping event")

  async def _send_queued(self, queue: asyncio.Queue[Any]) -> None:
    while True:
      data = await queue.get()
      try:
        await self.handle_event(data)
      finally:
        queue.task_done()

  # --- events ----------------------------------------------------------------------------

  async def handle_event(self, data: object) -> None:
    if not isinstance(data, dict):
      log.error("[HomeAssistant Error] Invalid event_data %s", json.dumps(data))
      return
    kind = data.get("kind", "")
    message = data.get("message", "")
    if not isinstance(kind, str) or not isinstance(message, str):
      log.error("[HomeAssistant Error] Invalid event_data %s", json.dumps(data))
      return
    if not message.strip():
      log.error("[HomeAssistant Error] Event for kind %r has an empty message", kind)
      return
    resolved = self.resolve_destination(kind, message)
    if resolved is None:
      configured = ", ".join(self._config.kinds)
      log.error("[HomeAssistant Error] Unknown kind %r (configured: %s)", kind, configured)
      return
    destination, text = resolved
    await self._send_to(destination, kind, text)

  def resolve_destination(self, kind: str, message: str) -> tuple[HomeAssistantKind, str] | None:
    """The configured destination for `kind`, else `backup` with a "[kind] " prefix."""
    if kind in self._config.kinds:
      return self._config.kinds[kind], message
    if self._config.backup is None:
      return None
    prefix = f"[{kind.strip()}] " if kind.strip() else ""
    return self._config.backup, prefix + message

  async def _send_to(self, destination: HomeAssistantKind, kind: str, text: str) -> None:
    jid = destination.jid.strip()
    account = destination.get_account()
    log.info("[HomeAssistant] Sending %r message to %s via account %s", kind, jid, account)
    try:
      await self._send(account, jid, text)
    except Exception as error:
      log.error("[HomeAssistant Error] Failed to send %r message to %s: %s", kind, jid, error)


async def _read(connection: ClientConnection) -> JsonObject:
  raw = await asyncio.wait_for(connection.recv(), _READ_TIMEOUT.total_seconds())
  try:
    decoded = json.loads(raw)
  except json.JSONDecodeError as error:
    raise HomeAssistantError(f"decode {raw!r}: {error}") from error
  if not isinstance(decoded, dict):
    raise HomeAssistantError(f"decode {raw!r}: not a JSON object")
  return decoded


async def _write(connection: ClientConnection, body: JsonObject) -> None:
  await asyncio.wait_for(connection.send(json.dumps(body)), _WRITE_TIMEOUT.total_seconds())


async def _keep_alive(connection: ClientConnection) -> None:
  """Home Assistant is silent between events, so ping it to notice a dead tunnel.

  If a ping cannot be written, close the connection; the reader then fails and reconnects.
  """
  ping_id = _SUBSCRIBE_ID + 1
  while True:
    await asyncio.sleep(_PING_INTERVAL.total_seconds())
    try:
      await _write(connection, {"id": ping_id, "type": "ping"})
    except Exception:
      await connection.close()
      return
    ping_id += 1


class HomeAssistantRestClient:
  """Home Assistant REST API client implementing `api.HomeAssistantClient`."""

  def __init__(
    self,
    config: HomeAssistantConfig,
    token: TokenSource | None = None,
    timeout: timedelta = _REST_TIMEOUT,
  ) -> None:
    self._config = config
    self._token = token or token_source(config)
    self._timeout = timeout

  async def _request(
    self,
    method: str,
    path: str,
    json_body: Mapping[str, object] | None = None,
  ) -> str:
    try:
      access_token = await self._token()
    except HomeAssistantError:
      raise
    except Exception as error:
      raise HomeAssistantError(f"get token: {error}") from error

    base_url = self._config.rest_base_url()
    url = f"{base_url}{path}"
    headers = {
      "Authorization": f"Bearer {access_token}",
      "User-Agent": self._config.get_user_agent(),
      "Accept": "application/json",
    }
    timeout = aiohttp.ClientTimeout(total=self._timeout.total_seconds())
    try:
      async with (
        aiohttp.ClientSession(timeout=timeout) as session,
        session.request(method, url, headers=headers, json=json_body) as response,
      ):
        body = await response.text()
        if response.status not in (200, 201):
          raise HomeAssistantError(
            f"{method} {url} returned HTTP {response.status}: {body.strip()[:300]}"
          )
        return body
    except HomeAssistantError:
      raise
    except (aiohttp.ClientError, TimeoutError) as error:
      raise HomeAssistantError(f"{method} {url} failed: {error}") from error

  async def get_state(self, entity_id: str) -> HomeAssistantState:
    cleaned_entity_id = entity_id.strip()
    if not cleaned_entity_id:
      raise HomeAssistantError("entity_id must not be empty")
    path = f"/api/states/{quote(cleaned_entity_id, safe='')}"
    body = await self._request("GET", path)
    url = f"{self._config.rest_base_url()}{path}"
    try:
      payload = json.loads(body)
    except json.JSONDecodeError as error:
      raise HomeAssistantError(f"GET {url} returned invalid JSON: {error}") from error
    if not isinstance(payload, dict) or not isinstance(payload.get("state"), str):
      raise HomeAssistantError(f"GET {url} returned unexpected payload: {payload!r}")
    raw_attributes = payload.get("attributes")
    attributes = raw_attributes if isinstance(raw_attributes, dict) else {}
    return HomeAssistantState(
      entity_id=str(payload.get("entity_id") or cleaned_entity_id),
      state=payload["state"],
      attributes=attributes,
    )

  async def call_service(
    self,
    domain: str,
    service: str,
    data: Mapping[str, object] | None = None,
  ) -> None:
    cleaned_domain = domain.strip()
    cleaned_service = service.strip()
    if not cleaned_domain or not cleaned_service:
      raise HomeAssistantError("domain and service must not be empty")
    path = f"/api/services/{quote(cleaned_domain, safe='')}/{quote(cleaned_service, safe='')}"
    await self._request("POST", path, json_body=dict(data) if data is not None else {})
