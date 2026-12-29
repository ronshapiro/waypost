"""End-to-end wiring of `Service` with fake WhatsApp backends (startup, routing, shutdown)."""

import asyncio
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta
from functools import partial
from pathlib import Path
from typing import ClassVar

import pytest
from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message

from fakes import FakeAgy, FakeBackend, FakeGit, FakeGog
from waypost.api import (
  Action,
  ActionConfig,
  ActionContext,
  AlertLevel,
  AppConfigView,
  DailySchedule,
  IncomingMessage,
)
from waypost.app import (
  Service,
  ServiceStartError,
  build_registry,
  dispatch_config_error_alert,
  neonize_backend_factory,
  run_service,
)
from waypost.cli import build_parser
from waypost.config import ConfigError, load_config_data
from waypost.registry import ActionRegistry
from waypost.whatsapp.backend import RawMessage, SendResult, WhatsAppSendError

ALERT_GROUP = "120363000000000001@g.us"
RULE_GROUP = "120363000000000002@g.us"
NOW = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)


class EchoConfig(ActionConfig):
  reply: str = "pong"


class EchoAction(Action):
  type_name = "echo"
  Config = EchoConfig

  def validate(self, app: AppConfigView) -> list[str]:
    return []

  def batch_key(self) -> str:
    return ""

  async def handle(self, ctx: ActionContext, messages: list[IncomingMessage]) -> None:
    assert isinstance(self.config, EchoConfig)
    # Blocking work in a thread, then send from the coroutine (plan §4.4).
    reply = await ctx.run_blocking(str.upper, self.config.reply)
    await ctx.whatsapp.send_text(None, messages[0].chat_jid, reply)


def make_service(
  tmp_path: Path,
  *extra_actions: type[Action],
  fake_gog: FakeGog | None = None,
  fake_agy: FakeAgy | None = None,
  **overrides: object,
) -> tuple[Service, dict[str, FakeBackend]]:
  data: dict[str, object] = {
    "db_path": str(tmp_path / "primary.db"),
    "app_db_path": str(tmp_path / "app.db"),
    "alert_group_jid": ALERT_GROUP,
    "alert_buffer_window": "50ms",
    "accounts": [{"name": "second", "db_path": str(tmp_path / "second.db")}],
    "rules": [{"group_jid": RULE_GROUP, "actions": [{"echo": {"reply": "pong"}}]}],
    # Short and unique: macOS limits socket paths to ~104 bytes; the service removes it on stop.
    "socket_path": f"/tmp/waypost_test_{uuid.uuid4().hex[:12]}.sock",
    # Off by default: its scheduler adds awaits to stop(), which changes the shutdown timing
    # that test_shutdown_disconnects_first... relies on. Tested on its own below.
    "commit_check": {"enabled": False},
  }
  data.update(overrides)
  registry = ActionRegistry()
  registry.register(EchoAction)
  for action_type in extra_actions:
    registry.register(action_type)
  loaded = load_config_data(data, registry)

  backends: dict[str, FakeBackend] = {}

  def factory(name: str, db_path: str, device_name: str) -> FakeBackend:
    backends[name] = FakeBackend()
    return backends[name]

  service = Service(
    loaded,
    backend_factory=factory,
    clock=lambda: NOW,
    git=FakeGit(),
    gog=fake_gog or FakeGog(),
    agy=fake_agy or FakeAgy(),
  )
  return service, backends


def group_message(text: str) -> RawMessage:
  return RawMessage(
    id="M1", chat_jid=RULE_GROUP, sender_jid="972501234567@s.whatsapp.net", sender_alt_jid="",
    push_name="Pat", timestamp=NOW, is_group=True, content=Message(conversation=text),
  )  # fmt: skip


async def test_startup_connects_accounts_and_sends_the_startup_message(tmp_path):
  service, backends = make_service(tmp_path)
  await service.start()
  try:
    assert backends["Primary"].connected and backends["second"].connected
    assert backends["Primary"].sent == [(ALERT_GROUP, "🟢 *Waypost Started*")]
  finally:
    await service.stop()


async def test_messages_route_by_configured_account(tmp_path):
  service, backends = make_service(
    tmp_path,
    rules=[
      {"group_jid": RULE_GROUP, "actions": [{"echo": {"reply": "from-primary"}}]},
      {
        "group_jid": RULE_GROUP,
        "whatsapp_account": "second",
        "actions": [{"echo": {"reply": "from-second"}}],
      },
    ],
  )
  await service.start()
  try:
    assert backends["Primary"].listener.on_message is not None
    assert backends["second"].listener.on_message is not None

    await backends["second"].deliver(group_message("ping"))
    await asyncio.sleep(0.1)
    assert (RULE_GROUP, "FROM-SECOND") in backends["Primary"].sent
    assert (RULE_GROUP, "FROM-PRIMARY") not in backends["Primary"].sent

    await backends["Primary"].deliver(group_message("ping"))
    await asyncio.sleep(0.1)
    assert (RULE_GROUP, "FROM-PRIMARY") in backends["Primary"].sent
  finally:
    await service.stop()


async def test_shutdown_disconnects_first_and_queues_late_sends_for_next_start(tmp_path):
  service, backends = make_service(tmp_path)
  await service.start()
  await backends["Primary"].deliver(group_message("ping"))
  await service.stop("Signal: SIGTERM")

  sent = backends["Primary"].sent
  assert (ALERT_GROUP, "🔴 *Waypost Shutting Down*") in sent
  assert not backends["Primary"].connected and not backends["second"].connected
  # The running action's reply could not be sent after the disconnect: it is queued instead.
  assert (RULE_GROUP, "PONG") not in sent

  second_run, second_backends = make_service(tmp_path)
  await second_run.start()
  try:
    await second_run._action_tracker.wait()  # pyright: ignore[reportPrivateUsage]
    assert second_backends["Primary"].sent[:2] == [
      (ALERT_GROUP, "🟢 *Waypost Started*"),
      (RULE_GROUP, "PONG"),
    ]
    assert await second_run._outbox.pending() == []  # pyright: ignore[reportPrivateUsage]
  finally:
    await second_run.stop()


async def test_queued_message_stays_queued_when_the_replay_send_fails(tmp_path):
  service, backends = make_service(tmp_path)
  await service.start()
  await backends["Primary"].deliver(group_message("ping"))
  await service.stop()

  failing, failing_backends = make_service(tmp_path)
  original = FakeBackend.send_text

  async def fail_once(self: FakeBackend, jid: str, text: str) -> SendResult:
    if text == "PONG":
      raise WhatsAppSendError("still offline")
    return await original(self, jid, text)

  FakeBackend.send_text = fail_once  # type: ignore[method-assign]
  try:
    await failing.start()
    await failing._action_tracker.wait()  # pyright: ignore[reportPrivateUsage]
    assert len(await failing._outbox.pending()) == 1  # pyright: ignore[reportPrivateUsage]
  finally:
    FakeBackend.send_text = original  # type: ignore[method-assign]
    await failing.stop()


async def test_alert_message_goes_to_the_configured_alert_account(tmp_path):
  service, backends = make_service(tmp_path, alert_whatsapp_account="second")
  await service.start()
  try:
    assert backends["second"].sent == [(ALERT_GROUP, "🟢 *Waypost Started*")]
    assert backends["Primary"].sent == []
  finally:
    await service.stop()


async def test_alert_email_dispatches_with_configured_alert_account(tmp_path: Path):
  fake_gog = FakeGog()
  service, backends = make_service(
    tmp_path,
    alert_email="alert-test@example.com",
    alert_whatsapp_account="second",
    fake_gog=fake_gog,
  )
  await service.start()
  try:
    service._alerts.report(AlertLevel.ERROR, "TestSource", "TestContext", "Test failure message")
    await service._alert_batcher.flush()
    assert len(fake_gog.calls) == 1
    method_name, arguments = fake_gog.calls[0]
    assert method_name == "gmail_send"
    assert "alert-test@example.com" in arguments
    assert backends["second"].sent
  finally:
    await service.stop()


async def test_failed_startup_message_does_not_stop_the_service(tmp_path):
  service, backends = make_service(tmp_path, alert_group_jid="")
  await service.start()
  await service.stop()
  assert backends["Primary"].sent == []  # no alert group configured: nothing to send


async def test_placeholders_block_startup(tmp_path):
  registry = ActionRegistry()
  registry.register(EchoAction)
  loaded = load_config_data(
    {"db_path": "x.db", "alert_group_jid": "<py-test alerts JID>"},
    registry,
    allow_placeholders=True,
  )
  with pytest.raises(ConfigError, match="placeholder"):
    await Service(loaded, backend_factory=lambda *_: FakeBackend()).start()


def test_real_backend_factory_refuses_an_unpaired_account(tmp_path):
  with pytest.raises(ServiceStartError, match="waypost pair --account primary"):
    neonize_backend_factory("Primary", str(tmp_path / "missing.db"), "waypost")


def test_build_registry_is_unchanged():
  assert "email" in build_registry().names()


async def test_ipc_server_runs_while_the_service_does(tmp_path):
  from waypost.ipc.client import IpcClient

  service, backends = make_service(tmp_path)
  backends_jid = "111@s.whatsapp.net"
  await service.start()
  socket_path = service.loaded.settings.get_socket_path()
  try:
    backends["Primary"].jid = backends_jid
    status = await IpcClient(socket_path).get_status()
    assert status.running_commit == "0" * 40
    assert [(a.name, a.connected, a.jid) for a in status.accounts] == [
      ("Primary", True, backends_jid),
      ("second", True, ""),
    ]
    await IpcClient(socket_path).pause("second", timedelta(seconds=30))
    assert service.accounts.get("second").is_paused()  # pyright: ignore[reportOptionalMemberAccess]
  finally:
    await service.stop()
  assert not Path(socket_path).exists()


async def test_commit_checker_is_scheduled_when_enabled(tmp_path, monkeypatch):
  from waypost import commit_checker

  monkeypatch.setattr(commit_checker, "_STARTUP_DELAY", timedelta(seconds=0.01))
  service, _ = make_service(tmp_path, commit_check={"enabled": True})
  git = FakeGit(remote="1" * 40)  # does not match the running "000..." commit
  service._git = git  # pyright: ignore[reportPrivateUsage]
  await service.start()
  try:
    await asyncio.sleep(0.05)
    await service._action_tracker.wait(1)  # pyright: ignore[reportPrivateUsage]
    assert len(git.remote_calls) == 1
  finally:
    await service.stop()


async def test_home_assistant_listener_starts_and_stops_with_the_service(tmp_path, monkeypatch):
  from waypost import app

  runs: list[str] = []

  class FakeListener:
    def __init__(self, config: object, send: object) -> None:
      self.send = send

    async def run(self) -> None:
      runs.append("started")
      try:
        await asyncio.Event().wait()
      finally:
        runs.append("stopped")

  monkeypatch.setattr(app, "HomeAssistantListener", FakeListener)
  service, _ = make_service(
    tmp_path,
    home_assistant={"url": "https://ha.example.com", "kinds": {"door": {"jid": RULE_GROUP}}},
  )
  await service.start()
  await asyncio.sleep(0)
  await service.stop()
  assert runs == ["started", "stopped"]


class ScheduledAction(Action):
  """One job per rule, plus one `once_per_type` job that every rule returns."""

  type_name = "scheduled"
  Config = EchoConfig
  runs: ClassVar[list[str]] = []

  def validate(self, app: AppConfigView) -> list[str]:
    return []

  def batch_key(self) -> str:
    return ""

  async def handle(self, ctx: ActionContext, messages: list[IncomingMessage]) -> None:
    pass

  def schedules(self) -> list[DailySchedule]:
    assert isinstance(self.config, EchoConfig)
    reply = self.config.reply
    return [
      DailySchedule(f"per-rule-{reply}", time(4), partial(self._record, f"per-rule-{reply}")),
      DailySchedule("shared", time(4), partial(self._record, "shared"), once_per_type=True),
    ]

  async def _record(self, name: str, ctx: ActionContext) -> None:
    self.runs.append(name)


async def test_once_per_type_schedules_run_once_for_all_rules(tmp_path):
  ScheduledAction.runs.clear()
  rules = [
    {"group_jid": f"12036300000000001{index}@g.us", "actions": [{"scheduled": {"reply": reply}}]}
    for index, reply in enumerate(["a", "b", "c"])
  ]
  service, _ = make_service(tmp_path, ScheduledAction, rules=rules)
  await service.start(one_shot=True)
  try:
    assert await service.run_jobs_now("scheduled") == 4
  finally:
    await service.stop()
  assert ScheduledAction.runs == ["per-rule-a", "shared", "per-rule-b", "per-rule-c"]


async def test_degraded_startup_runs_valid_rules_and_alerts_immediately(tmp_path: Path):
  registry = ActionRegistry()
  registry.register(EchoAction)
  loaded = load_config_data(
    {
      "db_path": str(tmp_path / "primary.db"),
      "app_db_path": str(tmp_path / "app.db"),
      "alert_email": "alerts@example.com",
      "alert_group_jid": ALERT_GROUP,
      "alert_whatsapp_account": "second",
      "alert_buffer_window": "10m",
      "accounts": [{"name": "second", "db_path": str(tmp_path / "second.db")}],
      "socket_path": f"/tmp/waypost_test_{uuid.uuid4().hex[:12]}.sock",
      "commit_check": {"enabled": False},
      "rules": [
        {"group_jid": RULE_GROUP, "actions": [{"echo": {"reply": "ok"}}]},
        {"group_jid": "120363000000000099@g.us", "actions": [{"broken_plugin": {"subtitle": "x"}}]},
      ],
    },
    registry,
    skip_invalid_rules=True,
  )
  assert len(loaded.rules) == 1
  assert len(loaded.validation_errors) == 1

  backends: dict[str, FakeBackend] = {}

  def factory(name: str, db_path: str, device_name: str) -> FakeBackend:
    backends[name] = FakeBackend()
    return backends[name]

  fake_gog = FakeGog()
  service = Service(
    loaded,
    backend_factory=factory,
    clock=lambda: NOW,
    git=FakeGit(),
    gog=fake_gog,
    agy=FakeAgy(),
  )
  await service.start()
  try:
    await service._alert_tracker.wait(1)  # pyright: ignore[reportPrivateUsage]
    # Alert is flushed immediately without waiting 10m for alert_buffer_window.
    assert len(fake_gog.calls) == 1
    method_name, arguments = fake_gog.calls[0]
    assert method_name == "gmail_send"
    assert "alerts@example.com" in arguments
    assert any(
      group == ALERT_GROUP and "broken_plugin" in text and "degraded mode" in text
      for group, text in backends["second"].sent
    )
    # Valid rule continues handling messages normally.
    await backends["Primary"].deliver(group_message("ping"))
    await asyncio.sleep(0.1)
    assert (RULE_GROUP, "OK") in backends["Primary"].sent
  finally:
    await service.stop()


async def test_dispatch_config_error_alert_sends_email_and_whatsapp(tmp_path: Path):
  config_file = tmp_path / "config.yaml"
  config_file.write_text(
    f"""
db_path: "{tmp_path / "primary.db"}"
accounts:
  - name: "second"
    db_path: "{tmp_path / "second.db"}"
google_account: "sender@example.com"
alert_email: "alerts@example.com"
alert_group_jid: "{ALERT_GROUP}"
alert_whatsapp_account: "second"
unknown_top_level: true
""",
    encoding="utf-8",
  )

  backends: dict[str, FakeBackend] = {}

  def factory(name: str, db_path: str, device_name: str) -> FakeBackend:
    backends[name] = FakeBackend()
    return backends[name]

  fake_gog = FakeGog()
  await dispatch_config_error_alert(
    str(config_file),
    ConfigError(["unknown field 'unknown_top_level'"]),
    clock=lambda: NOW,
    backend_factory=factory,
    gog_factory=lambda _path: fake_gog,
  )

  assert len(fake_gog.calls) == 1
  assert fake_gog.calls[0][0] == "gmail_send"
  assert "alerts@example.com" in fake_gog.calls[0][1]
  assert "second" in backends
  assert not backends["second"].connected  # cleanly disconnected after alert
  assert any(
    group == ALERT_GROUP and "unknown_top_level" in text for group, text in backends["second"].sent
  )


async def test_dispatch_config_error_alert_emails_even_if_whatsapp_unpaired(tmp_path: Path):
  config_file = tmp_path / "config.yaml"
  config_file.write_text(
    f"""
db_path: "{tmp_path / "missing.db"}"
alert_email: "alerts@example.com"
alert_group_jid: "{ALERT_GROUP}"
unknown_top_level: true
""",
    encoding="utf-8",
  )

  def failing_factory(name: str, db_path: str, device_name: str) -> FakeBackend:
    raise ServiceStartError("account is not paired")

  fake_gog = FakeGog()
  await dispatch_config_error_alert(
    str(config_file),
    ConfigError(["unknown field 'unknown_top_level'"]),
    clock=lambda: NOW,
    backend_factory=failing_factory,
    gog_factory=lambda _path: fake_gog,
  )

  assert len(fake_gog.calls) == 1
  assert fake_gog.calls[0][0] == "gmail_send"


async def _wait_until(
  predicate: Callable[[], bool],
  *,
  timeout: float = 5.0,
  interval: float = 0.01,
) -> None:
  deadline = asyncio.get_running_loop().time() + timeout
  while not predicate():
    if asyncio.get_running_loop().time() >= deadline:
      raise TimeoutError(f"condition not met within {timeout}s")
    await asyncio.sleep(interval)


async def test_run_service_parks_on_fatal_config_error_and_recovers_on_fix(
  tmp_path: Path, caplog: pytest.LogCaptureFixture
):
  caplog.set_level(logging.ERROR, logger="waypost.app")
  config_file = tmp_path / "config.yaml"
  socket_path = f"/tmp/waypost_test_{uuid.uuid4().hex[:12]}.sock"
  config_file.write_text(
    f"""
db_path: "{tmp_path / "primary.db"}"
app_db_path: "{tmp_path / "app.db"}"
alert_email: "alerts@example.com"
alert_group_jid: "{ALERT_GROUP}"
socket_path: "{socket_path}"
commit_check:
  enabled: false
unknown_top_level: true
rules: []
""",
    encoding="utf-8",
  )

  backends: list[FakeBackend] = []

  def factory(name: str, db_path: str, device_name: str) -> FakeBackend:
    backend = FakeBackend()
    backends.append(backend)
    return backend

  def parked_count() -> int:
    return sum("Waiting for" in record.message for record in caplog.records)

  fake_gog = FakeGog()
  stop_requested = asyncio.Event()
  task = asyncio.create_task(
    run_service(
      str(config_file),
      wait_on_config_error=True,
      config_poll_interval=timedelta(milliseconds=20),
      backend_factory=factory,
      clock=lambda: NOW,
      git=FakeGit(),
      gog_factory=lambda _path: fake_gog,
      stop_requested=stop_requested,
    )
  )

  try:
    await _wait_until(lambda: task.done() or parked_count() >= 1)
    assert not task.done()  # parked instead of exiting/crash-looping
    assert len(fake_gog.calls) == 1  # alerted once, no spam

    # Writing a different comment with the exact same error must not send a duplicate alert.
    config_file.write_text(
      config_file.read_text(encoding="utf-8") + "# still broken\n", encoding="utf-8"
    )
    await _wait_until(lambda: task.done() or parked_count() >= 2)
    assert not task.done()
    assert len(fake_gog.calls) == 1

    # Fixing the config lets the service start automatically.
    config_file.write_text(
      f"""
db_path: "{tmp_path / "primary.db"}"
app_db_path: "{tmp_path / "app.db"}"
alert_email: "alerts@example.com"
alert_group_jid: "{ALERT_GROUP}"
socket_path: "{socket_path}"
commit_check:
  enabled: false
rules: []
""",
      encoding="utf-8",
    )
    await _wait_until(
      lambda: (
        task.done()
        or any((ALERT_GROUP, "🟢 *Waypost Started*") in backend.sent for backend in backends)
      )
    )
    assert not task.done()
    assert any((ALERT_GROUP, "🟢 *Waypost Started*") in backend.sent for backend in backends)
  finally:
    stop_requested.set()
    await asyncio.wait_for(task, timeout=5)


async def test_run_service_exits_cleanly_on_stop_signal_while_parked(
  tmp_path: Path, caplog: pytest.LogCaptureFixture
):
  caplog.set_level(logging.ERROR, logger="waypost.app")
  config_file = tmp_path / "config.yaml"
  config_file.write_text("unknown_top_level: true\n", encoding="utf-8")

  stop_requested = asyncio.Event()
  task = asyncio.create_task(
    run_service(
      str(config_file),
      wait_on_config_error=True,
      config_poll_interval=timedelta(milliseconds=20),
      backend_factory=lambda *_: FakeBackend(),
      clock=lambda: NOW,
      git=FakeGit(),
      gog_factory=lambda _path: FakeGog(),
      stop_requested=stop_requested,
    )
  )

  try:
    await _wait_until(
      lambda: task.done() or any("Waiting for" in record.message for record in caplog.records)
    )
    assert not task.done()
  finally:
    stop_requested.set()
    await asyncio.wait_for(task, timeout=2)


async def test_run_service_no_wait_flag_alerts_and_raises_immediately(tmp_path: Path):
  config_file = tmp_path / "config.yaml"
  config_file.write_text(
    'alert_email: "alerts@example.com"\nunknown_top_level: true\n',
    encoding="utf-8",
  )
  fake_gog = FakeGog()
  with pytest.raises(ConfigError, match="unknown field 'unknown_top_level'"):
    await run_service(
      str(config_file),
      wait_on_config_error=False,
      backend_factory=lambda *_: FakeBackend(),
      clock=lambda: NOW,
      gog_factory=lambda _path: fake_gog,
    )
  assert len(fake_gog.calls) == 1


def test_cli_wait_on_config_error_flag_defaults_on():
  parser = build_parser()
  assert parser.parse_args(["run"]).wait_on_config_error is True
  assert parser.parse_args(["run", "--no-wait-on-config-error"]).wait_on_config_error is False
  assert parser.parse_args(["run", "--wait-on-config-error"]).wait_on_config_error is True


async def test_plugins_state_fingerprint_succeeds_even_with_invalid_rule_config(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
  from waypost import app as app_module

  config_file = tmp_path / "config.yaml"
  config_file.write_text(
    """
plugins:
  - source: "git+https://github.com/example/plugin.git"
    actions:
      - "zmanim_table"
rules:
  - group_jid: "123456789@g.us"
    actions:
      - email:
          target: "not-a-valid-email @"
""",
    encoding="utf-8",
  )

  async def fake_run_command(command: list[str], *, timeout: timedelta) -> str:
    return "deadbeef1234567890\tHEAD\n"

  monkeypatch.setattr(app_module, "run_command", fake_run_command)
  fingerprint = await app_module.plugins_state_fingerprint(str(config_file))
  assert fingerprint == "git+https://github.com/example/plugin.git=deadbeef1234567890"


class CacheTrimmingAction(EchoAction):
  type_name = "cache_trimming"
  trim_calls: ClassVar[list[str]] = []

  async def trim_cache(self, ctx: ActionContext) -> int:
    self.trim_calls.append(self.rule.group_jid)
    return 2


async def test_trim_cache_runs_once_per_action_type_on_startup(tmp_path: Path):
  CacheTrimmingAction.trim_calls.clear()
  rules = [
    {"group_jid": f"12036300000000001{index}@g.us", "actions": [{"cache_trimming": {"reply": r}}]}
    for index, r in enumerate(["first", "second"])
  ]
  service, _ = make_service(tmp_path, CacheTrimmingAction, rules=rules)
  await service.start()
  try:
    assert CacheTrimmingAction.trim_calls == ["120363000000000010@g.us"]
  finally:
    await service.stop()


async def test_prune_table_before_deletes_expired_rows_and_validates_identifiers(tmp_path: Path):
  from waypost.api import encode_timestamp, prune_table_before
  from waypost.storage import SqliteStorage

  storage = SqliteStorage(tmp_path / "app.db")
  try:
    await storage.execute(
      "CREATE TABLE sample_cache (cache_key TEXT PRIMARY KEY, updated_at TEXT NOT NULL)"
    )
    await storage.execute(
      "INSERT INTO sample_cache (cache_key, updated_at) VALUES (?, ?), (?, ?)",
      (
        "old",
        encode_timestamp(NOW - timedelta(days=5)),
        "fresh",
        encode_timestamp(NOW - timedelta(hours=1)),
      ),
    )
    deleted = await prune_table_before(
      storage, "sample_cache", "updated_at", NOW - timedelta(days=2)
    )
    assert deleted == 1
    rows = await storage.fetch_all("SELECT cache_key FROM sample_cache")
    assert rows == [("fresh",)]

    with pytest.raises(ValueError, match="invalid SQL table name"):
      await prune_table_before(storage, "sample_cache; DROP TABLE", "updated_at", NOW)
    with pytest.raises(ValueError, match="invalid SQL column name"):
      await prune_table_before(storage, "sample_cache", "updated_at; --", NOW)
  finally:
    storage.close()


async def test_service_mark_as_read_global_override_and_code_api(tmp_path: Path):
  class PreciseReadAction(Action):
    type_name = "precise_read"
    Config = ActionConfig

    def validate(self, app: AppConfigView) -> list[str]:
      return []

    async def handle(self, ctx: ActionContext, messages: list[IncomingMessage]) -> None:
      for message in messages:
        if "read-msg" in message.text:
          await ctx.whatsapp.mark_read(None, message.chat_jid, message.id, message.sender_jid)
        if "read-chat" in message.text:
          await ctx.whatsapp.mark_chat_read(
            None,
            message.chat_jid,
            last_message_timestamp=message.timestamp,
            last_message_id=message.id,
            last_message_sender_jid=message.sender_jid,
          )

  other_group = "120363000000000003@g.us"
  service, backends = make_service(
    tmp_path,
    PreciseReadAction,
    mark_as_read=True,
    rules=[
      # Inherits global mark_as_read=True
      {"group_jid": RULE_GROUP, "actions": [{"echo": {"reply": "pong"}}]},
      # Overrides global mark_as_read=True with False, and marks explicitly from code
      {"group_jid": other_group, "actions": [{"precise_read": {"mark_as_read": False}}]},
    ],
  )
  await service.start()
  try:
    await backends["Primary"].deliver(group_message("auto read"))
    await asyncio.sleep(0.05)
    assert backends["Primary"].read_receipts == [
      (RULE_GROUP, ("M1",), "972501234567@s.whatsapp.net", NOW)
    ]

    backends["Primary"].read_receipts.clear()
    await backends["Primary"].deliver(
      RawMessage(
        id="M2",
        chat_jid=other_group,
        sender_jid="972501234567@s.whatsapp.net",
        sender_alt_jid="",
        push_name="Pat",
        timestamp=NOW,
        is_group=True,
        content=Message(conversation="ignore me"),
      )
    )
    await asyncio.sleep(0.05)
    assert backends["Primary"].read_receipts == []
    assert backends["Primary"].read_chats == []

    await backends["Primary"].deliver(
      RawMessage(
        id="M3",
        chat_jid=other_group,
        sender_jid="972501234567@s.whatsapp.net",
        sender_alt_jid="",
        push_name="Pat",
        timestamp=NOW,
        is_group=True,
        content=Message(conversation="read-msg and read-chat"),
      )
    )
    await asyncio.sleep(0.05)
    assert backends["Primary"].read_receipts == [
      (other_group, ("M3",), "972501234567@s.whatsapp.net", None)
    ]
    assert backends["Primary"].read_chats == [
      (other_group, NOW, "M3", "972501234567@s.whatsapp.net", False)
    ]
  finally:
    await service.stop()
