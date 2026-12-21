"""Ports home_assistant_listener_test.go (the config cases are in test_config.py)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

import pytest
from aiohttp import web
from websockets.asyncio.server import ServerConnection, serve
from websockets.http11 import Request, Response

from waypost.api import HomeAssistantState
from waypost.config import HomeAssistantConfig, HomeAssistantKind
from waypost.sources import home_assistant
from waypost.sources.home_assistant import (
  HomeAssistantError,
  HomeAssistantListener,
  HomeAssistantRestClient,
)

EVENT_TYPE = "whatsapp_send"
USER_AGENT = "curl/8.7.1"


@asynccontextmanager
async def fake_home_assistant(
  token: str, events: list[dict[str, Any]], connections: list[int] | None = None
) -> AsyncIterator[str]:
  """Speaks enough of Home Assistant's WebSocket API to exercise the listener. Yields its URL."""

  def check_request(connection: ServerConnection, request: Request) -> Response | None:
    if request.path != "/api/websocket":
      return connection.respond(404, "not found\n")
    if request.headers.get("User-Agent") != USER_AGENT:
      return connection.respond(403, f"bad ua {request.headers.get('User-Agent')}\n")
    return None

  async def handler(connection: ServerConnection) -> None:
    if connections is not None:
      connections.append(1)
    await connection.send(json.dumps({"type": "auth_required"}))
    auth = json.loads(await connection.recv())
    if auth.get("access_token") != token:
      await connection.send(json.dumps({"type": "auth_invalid", "message": "nope"}))
      return
    await connection.send(json.dumps({"type": "auth_ok"}))
    subscribe = json.loads(await connection.recv())
    if subscribe.get("type") != "subscribe_events" or subscribe.get("event_type") != EVENT_TYPE:
      return
    await connection.send(json.dumps({"id": subscribe["id"], "type": "result", "success": True}))
    await connection.send(json.dumps({"id": 99, "type": "pong"}))  # ignored
    for data in events:
      event = {"event_type": EVENT_TYPE, "data": data}
      await connection.send(json.dumps({"id": subscribe["id"], "type": "event", "event": event}))
    await connection.wait_closed()

  async with serve(handler, "127.0.0.1", 0, process_request=check_request) as server:
    port = next(iter(server.sockets)).getsockname()[1]
    yield f"http://127.0.0.1:{port}"


async def run_listener(
  config: HomeAssistantConfig, token: str, expected_count: int
) -> list[tuple[str, str, str]]:
  sent: list[tuple[str, str, str]] = []
  done = asyncio.Event()

  async def send(account: str, jid: str, text: str) -> None:
    sent.append((account, jid, text))
    if len(sent) == expected_count:
      done.set()

  async def read_token() -> str:
    return token

  listener = HomeAssistantListener(
    config, send, token=read_token, initial_backoff=timedelta(seconds=0.01)
  )
  task = asyncio.create_task(listener.run())
  try:
    await asyncio.wait_for(done.wait(), 3)
  finally:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
      await task
  return sent


async def test_sends_mapped_messages():
  events = [
    {"kind": "unknown", "message": "dropped"},
    {"kind": "door", "message": ""},
    {"kind": "door", "message": "Front door open"},
    {"kind": "alerts", "message": "Second"},
  ]
  async with fake_home_assistant("secret", events) as url:
    config = HomeAssistantConfig(
      url=url,
      kinds={
        "door": HomeAssistantKind(jid="111@g.us"),
        "alerts": HomeAssistantKind(account="secondary", jid="222@s.whatsapp.net"),
      },
    )
    sent = await run_listener(config, "secret", 2)
  assert sent == [
    ("primary", "111@g.us", "Front door open"),
    ("secondary", "222@s.whatsapp.net", "Second"),
  ]


async def test_backup_destination():
  events = [
    {"kind": "door", "message": "Front door open"},
    {"kind": "iec_kwh_usage", "message": "⚡ IEC: +1.50 kWh"},
    {"kind": "empty_alert", "message": ""},
    {"kind": "water_leak", "message": "Sensor wet"},
  ]
  async with fake_home_assistant("secret", events) as url:
    config = HomeAssistantConfig(
      url=url,
      backup=HomeAssistantKind(account="secondary", jid="999@g.us"),
      kinds={"door": HomeAssistantKind(jid="111@g.us")},
    )
    sent = await run_listener(config, "secret", 3)
  assert sent == [
    ("primary", "111@g.us", "Front door open"),
    ("secondary", "999@g.us", "[iec_kwh_usage] ⚡ IEC: +1.50 kWh"),
    ("secondary", "999@g.us", "[water_leak] Sensor wet"),
  ]


def test_resolve_destination():
  config = HomeAssistantConfig(
    backup=HomeAssistantKind(account="secondary", jid="backup@g.us"),
    kinds={"door": HomeAssistantKind(account="primary", jid="door@g.us")},
  )
  listener = HomeAssistantListener(config, send=_never_send)

  assert listener.resolve_destination("door", "Front door open") == (
    config.kinds["door"],
    "Front door open",
  )
  assert listener.resolve_destination("iec_kwh_usage", "1.5 kWh") == (
    config.backup,
    "[iec_kwh_usage] 1.5 kWh",
  )
  assert listener.resolve_destination("", "No kind") == (config.backup, "No kind")

  without_backup = HomeAssistantListener(
    HomeAssistantConfig(kinds={"door": HomeAssistantKind(jid="door@g.us")}), send=_never_send
  )
  assert without_backup.resolve_destination("unknown", "Dropped") is None


async def test_bad_token_does_not_send():
  async with fake_home_assistant("secret", [{"kind": "door", "message": "x"}]) as url:
    config = HomeAssistantConfig(url=url, kinds={"door": HomeAssistantKind(jid="111@g.us")})

    async def wrong_token() -> str:
      return "wrong"

    listener = HomeAssistantListener(config, send=_never_send, token=wrong_token)
    with pytest.raises(HomeAssistantError, match="authentication failed"):
      await listener.run_once()


async def test_reconnects_after_the_connection_drops():
  connections: list[int] = []
  sent: list[str] = []

  async def send(account: str, jid: str, text: str) -> None:
    sent.append(text)

  async def read_token() -> str:
    return "wrong"  # every connection is refused, so the listener keeps reconnecting

  async with fake_home_assistant("secret", [], connections) as url:
    config = HomeAssistantConfig(url=url, kinds={"door": HomeAssistantKind(jid="111@g.us")})
    listener = HomeAssistantListener(
      config, send, token=read_token, initial_backoff=timedelta(seconds=0.01)
    )
    task = asyncio.create_task(listener.run())
    await asyncio.sleep(0.3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
      await task
  assert len(connections) >= 2
  assert sent == []


async def test_a_failed_send_is_logged_and_the_next_one_still_goes_out():
  calls: list[str] = []

  async def flaky_send(account: str, jid: str, text: str) -> None:
    calls.append(text)
    if text == "first":
      raise RuntimeError("not connected")

  config = HomeAssistantConfig(kinds={"door": HomeAssistantKind(jid="111@g.us")})
  listener = HomeAssistantListener(config, flaky_send)
  await listener.handle_event({"kind": "door", "message": "first"})
  await listener.handle_event({"kind": "door", "message": "second"})
  await listener.handle_event("not an object")
  assert calls == ["first", "second"]


async def test_token_comes_from_the_environment_first(monkeypatch: pytest.MonkeyPatch):
  monkeypatch.setenv("HA_TOKEN", "  from-env  ")
  assert await home_assistant.token_source(HomeAssistantConfig())() == "from-env"


async def test_token_falls_back_to_the_keychain(monkeypatch: pytest.MonkeyPatch):
  monkeypatch.delenv("HA_TOKEN", raising=False)
  lookups: list[tuple[str, str]] = []

  async def fake_keychain(account: str, service: str) -> str:
    lookups.append((account, service))
    return "from-keychain"

  monkeypatch.setattr(home_assistant, "read_generic_password", fake_keychain)
  assert await home_assistant.token_source(HomeAssistantConfig())() == "from-keychain"
  config = HomeAssistantConfig(token_keychain_account="a", token_keychain_service="s")
  await home_assistant.token_source(config)()
  assert lookups == [("ha_api", "home-assistant-token"), ("a", "s")]


async def _never_send(account: str, jid: str, text: str) -> None:
  raise AssertionError("send must not be called")


@asynccontextmanager
async def fake_home_assistant_rest(
  token: str,
  states: dict[str, dict[str, Any]],
  service_calls: list[tuple[str, str, dict[str, Any]]] | None = None,
) -> AsyncIterator[str]:
  async def handle_state(request: web.Request) -> web.Response:
    if request.headers.get("User-Agent") != USER_AGENT:
      return web.Response(status=403, text="bad user agent")
    if request.headers.get("Authorization") != f"Bearer {token}":
      return web.Response(status=401, text="unauthorized")
    entity_id = request.match_info["entity_id"]
    if entity_id not in states:
      return web.Response(status=404, text="not found")
    return web.json_response(states[entity_id])

  async def handle_service(request: web.Request) -> web.Response:
    if request.headers.get("User-Agent") != USER_AGENT:
      return web.Response(status=403, text="bad user agent")
    if request.headers.get("Authorization") != f"Bearer {token}":
      return web.Response(status=401, text="unauthorized")
    domain = request.match_info["domain"]
    service = request.match_info["service"]
    body = await request.json()
    if service_calls is not None:
      service_calls.append((domain, service, body))
    if domain == "missing":
      return web.Response(status=404, text="service not found")
    return web.json_response([])

  app = web.Application()
  app.router.add_get("/api/states/{entity_id}", handle_state)
  app.router.add_post("/api/services/{domain}/{service}", handle_service)
  runner = web.AppRunner(app)
  await runner.setup()
  site = web.TCPSite(runner, "127.0.0.1", 0)
  await site.start()
  try:
    server = site._server
    assert isinstance(server, asyncio.Server)
    port = server.sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
  finally:
    await runner.cleanup()


async def test_rest_client_reads_entity_state():
  payloads = {
    "person.ron_shapiro": {
      "entity_id": "person.ron_shapiro",
      "state": "home",
      "attributes": {"friendly_name": "Ron Shapiro"},
    }
  }
  async with fake_home_assistant_rest("secret", payloads) as url:
    config = HomeAssistantConfig(url=url)

    async def read_token() -> str:
      return "secret"

    client = HomeAssistantRestClient(config, token=read_token)
    result = await client.get_state("person.ron_shapiro")
    assert result == HomeAssistantState(
      entity_id="person.ron_shapiro",
      state="home",
      attributes={"friendly_name": "Ron Shapiro"},
    )


async def test_rest_client_raises_on_http_error():
  async with fake_home_assistant_rest("secret", {}) as url:
    config = HomeAssistantConfig(url=url)

    async def read_token() -> str:
      return "secret"

    client = HomeAssistantRestClient(config, token=read_token)
    with pytest.raises(HomeAssistantError, match="HTTP 404"):
      await client.get_state("person.missing")


async def test_rest_client_calls_service():
  recorded: list[tuple[str, str, dict[str, Any]]] = []
  async with fake_home_assistant_rest("secret", {}, service_calls=recorded) as url:
    config = HomeAssistantConfig(url=url)

    async def read_token() -> str:
      return "secret"

    client = HomeAssistantRestClient(config, token=read_token)
    await client.call_service("button", "press", {"entity_id": "button.roborock_qrevo_deep_clean"})
    assert recorded == [("button", "press", {"entity_id": "button.roborock_qrevo_deep_clean"})]

    with pytest.raises(HomeAssistantError, match="HTTP 404"):
      await client.call_service("missing", "action", {})
