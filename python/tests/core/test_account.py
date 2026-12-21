"""Ports account_test.go, using a fake backend instead of a whatsmeow client."""

import asyncio
from datetime import timedelta

import pytest

from fakes import FakeBackend
from waypost.whatsapp import account as account_module
from waypost.whatsapp.account import AccountClient, sanitize_account_name


@pytest.mark.parametrize(
  ("raw", "expected"),
  [
    ("actions", "actions"),
    ("Action Sender", "action_sender"),
    ("My/Account\\Name", "my_account_name"),
    ("  spaced  ", "spaced"),
  ],
)
def test_sanitize_account_name(raw: str, expected: str):
  assert sanitize_account_name(raw) == expected


async def test_pause_and_is_paused():
  account = AccountClient("test_account", FakeBackend())
  assert not account.is_paused()
  account.pause(timedelta(seconds=0.5))
  assert account.is_paused()
  assert account.pause_remaining() > timedelta(0)
  await account.close()


async def test_ensure_connected_validation():
  backend = FakeBackend()
  closed = AccountClient("test_account", backend)
  await closed.close()
  with pytest.raises(ConnectionError, match="closed"):
    await closed.ensure_connected(timedelta(seconds=1))

  paused = AccountClient("paused_account", backend)
  paused.pause(timedelta(seconds=10))
  with pytest.raises(ConnectionError, match="paused"):
    await paused.ensure_connected(timedelta(seconds=1))
  await paused.close()


async def test_ensure_connected_reconnects_when_disconnected():
  backend = FakeBackend()
  account = AccountClient("a", backend)
  account.attach(backend.listener)
  await account.ensure_connected(timedelta(seconds=1))
  assert backend.connected
  assert backend.connect_calls == 1
  await account.close()


async def test_ensure_connected_reports_connect_failure_as_trouble():
  backend = FakeBackend(connect_error=OSError("network down"))
  account = AccountClient("a", backend)
  with pytest.raises(ConnectionError, match="network down"):
    await account.ensure_connected(timedelta(seconds=1))
  assert account._last_reconnect_error == "network down"  # pyright: ignore[reportPrivateUsage]
  await account.close()


async def test_schedule_reconnect_after_close_does_nothing():
  account = AccountClient("test_reconnect", FakeBackend())
  await account.close()
  account.schedule_reconnect()  # must not start a task or raise
  assert account._reconnect_task is None  # pyright: ignore[reportPrivateUsage]


async def test_handle_stream_replaced_flapping():
  account = AccountClient("test_flapping", FakeBackend())

  account.handle_stream_replaced()  # first replacement: 30s
  assert account.is_paused()
  assert account.replacement_count == 1
  assert account.flapping_backoff == timedelta(seconds=30)

  account.handle_stream_replaced()  # again right away: flapping, 60s
  assert account.replacement_count == 2
  assert account.flapping_backoff == timedelta(seconds=60)

  account.handle_stream_replaced()  # keeps doubling
  assert account.flapping_backoff == timedelta(seconds=120)

  account.reset_flapping()
  assert not account.is_paused()
  assert account.replacement_count == 0
  await account.close()


async def test_flapping_backoff_is_capped_at_fifteen_minutes():
  account = AccountClient("capped", FakeBackend())
  for _ in range(12):
    account.handle_stream_replaced()
  assert account.flapping_backoff == timedelta(seconds=900)
  await account.close()


async def test_replacement_after_quiet_period_starts_over():
  now = [0.0]
  account = AccountClient("quiet", FakeBackend(), clock=lambda: now[0])
  account.handle_stream_replaced()
  account.handle_stream_replaced()
  now[0] = 500
  account.handle_stream_replaced()
  assert account.replacement_count == 1
  assert account.flapping_backoff == timedelta(seconds=30)
  await account.close()


async def test_trouble_alert_triggered():
  reports: list[tuple[str, str | None]] = []
  fired = asyncio.Event()

  async def on_trouble(name: str, duration: timedelta, error: str | None) -> None:
    reports.append((name, error))
    fired.set()

  account = AccountClient("test_trouble_account", FakeBackend())
  account.set_trouble_alert_callback(timedelta(seconds=0.05), on_trouble)
  account.mark_reconnect_trouble("websocket unreachable")
  await asyncio.wait_for(fired.wait(), 0.5)
  assert reports == [("test_trouble_account", "websocket unreachable")]
  await account.close()


async def test_trouble_alert_cancelled_on_recovery():
  fired = asyncio.Event()

  async def on_trouble(name: str, duration: timedelta, error: str | None) -> None:
    fired.set()

  account = AccountClient("test_recovery_account", FakeBackend())
  account.set_trouble_alert_callback(timedelta(seconds=0.1), on_trouble)
  account.mark_reconnect_trouble(None)
  await asyncio.sleep(0.03)
  account.clear_reconnect_trouble()
  await asyncio.sleep(0.15)
  assert not fired.is_set()
  await account.close()


async def test_trouble_alert_cancelled_on_stop():
  fired = asyncio.Event()

  async def on_trouble(name: str, duration: timedelta, error: str | None) -> None:
    fired.set()

  account = AccountClient("test_stop_account", FakeBackend())
  account.set_trouble_alert_callback(timedelta(seconds=0.1), on_trouble)
  account.mark_reconnect_trouble(None)
  await account.stop()
  await asyncio.sleep(0.15)
  assert not fired.is_set()


async def test_trouble_alert_skipped_when_link_recovered_silently():
  backend = FakeBackend()
  fired = asyncio.Event()

  async def on_trouble(name: str, duration: timedelta, error: str | None) -> None:
    fired.set()

  account = AccountClient("quiet_recovery", backend)
  account.set_trouble_alert_callback(timedelta(seconds=0.05), on_trouble)
  account.mark_reconnect_trouble(None)
  backend.connected = True  # came back without a Connected event
  await asyncio.sleep(0.12)
  assert not fired.is_set()
  await account.close()


async def test_alert_fires_only_once_per_trouble_episode():
  calls: list[str] = []

  async def on_trouble(name: str, duration: timedelta, error: str | None) -> None:
    calls.append(name)

  account = AccountClient("once", FakeBackend())
  account.set_trouble_alert_callback(timedelta(seconds=0.03), on_trouble)
  account.mark_reconnect_trouble("a")
  account.mark_reconnect_trouble("b")
  await asyncio.sleep(0.12)
  assert calls == ["once"]
  await account.close()


async def test_reconnect_loop_reconnects_and_clears_trouble(monkeypatch: pytest.MonkeyPatch):
  monkeypatch.setattr(account_module, "_INITIAL_RECONNECT_BACKOFF", timedelta(seconds=0.01))
  backend = FakeBackend()
  account = AccountClient("loop", backend)
  account.attach(backend.listener)
  account.mark_reconnect_trouble("down")

  account.schedule_reconnect()
  account.schedule_reconnect()  # second call is a no-op while the loop runs
  await asyncio.sleep(0.15)

  assert backend.connected
  assert backend.connect_calls == 1
  assert account._trouble_since is None  # pyright: ignore[reportPrivateUsage]
  await account.close()


async def test_reconnect_loop_retries_after_failures(monkeypatch: pytest.MonkeyPatch):
  monkeypatch.setattr(account_module, "_INITIAL_RECONNECT_BACKOFF", timedelta(seconds=0.01))
  backend = FakeBackend(connect_error=OSError("still down"))
  account = AccountClient("retry", backend)
  account.attach(backend.listener)

  account.schedule_reconnect()
  await asyncio.sleep(0.12)
  assert backend.connect_calls >= 2
  assert account._last_reconnect_error == "still down"  # pyright: ignore[reportPrivateUsage]

  backend.connect_error = None
  await asyncio.sleep(0.15)
  assert backend.connected
  await account.close()


async def test_disconnect_event_marks_trouble_and_schedules_reconnect(
  monkeypatch: pytest.MonkeyPatch,
):
  monkeypatch.setattr(account_module, "_INITIAL_RECONNECT_BACKOFF", timedelta(seconds=0.01))
  backend = FakeBackend()
  account = AccountClient("evt", backend)
  account.attach(backend.listener)
  await backend.simulate_connected()

  backend.connected = False
  assert backend.listener.on_disconnected is not None
  await backend.listener.on_disconnected()
  assert account._trouble_since is not None  # pyright: ignore[reportPrivateUsage]
  await asyncio.sleep(0.15)
  assert backend.connected
  await account.close()


async def test_stream_replaced_event_pauses_the_account():
  backend = FakeBackend()
  account = AccountClient("evt", backend)
  account.attach(backend.listener)
  assert backend.listener.on_stream_replaced is not None
  await backend.listener.on_stream_replaced()
  assert account.is_paused()
  assert account.flapping_backoff == timedelta(seconds=30)
  await account.close()


async def test_reconnect_loop_respects_an_extended_pause(monkeypatch: pytest.MonkeyPatch):
  monkeypatch.setattr(account_module, "_INITIAL_RECONNECT_BACKOFF", timedelta(seconds=0.01))
  backend = FakeBackend(connected=True)
  account = AccountClient("extended", backend)
  account.attach(backend.listener)
  account.pause(timedelta(seconds=0.1))
  await asyncio.sleep(0.05)
  account.pause(timedelta(seconds=0.3))  # extended while the loop sleeps out the first pause
  await asyncio.sleep(0.15)  # the first pause is over, the extended one is not
  assert not backend.connected
  await asyncio.sleep(0.3)
  assert backend.connected
  await account.close()


# --- back-online alert ---------------------------------------------------------------------

Report = tuple[str, timedelta, str | None]


def account_with_recovery_reports(
  backend: FakeBackend, now: list[float]
) -> tuple[AccountClient, list[Report]]:
  """Threshold 5m, on a manual clock (the real-time alert timer never fires in these tests)."""
  recovered: list[Report] = []

  async def on_trouble(name: str, duration: timedelta, error: str | None) -> None:
    pass

  async def on_recovered(name: str, downtime: timedelta, error: str | None) -> None:
    recovered.append((name, downtime, error))

  account = AccountClient("Primary", backend, clock=lambda: now[0])
  account.attach(backend.listener)
  account.set_trouble_alert_callback(timedelta(minutes=5), on_trouble, on_recovered)
  return account, recovered


async def test_back_online_is_reported_after_a_long_outage():
  backend = FakeBackend()
  now = [1000.0]
  account, recovered = account_with_recovery_reports(backend, now)

  account.mark_reconnect_trouble("dial tcp: no route to host")
  now[0] += 7 * 60
  await backend.simulate_connected()
  await asyncio.sleep(0)

  assert recovered == [("Primary", timedelta(minutes=7), "dial tcp: no route to host")]
  account.clear_reconnect_trouble()  # a second "connected" signal reports nothing more
  await asyncio.sleep(0)
  assert len(recovered) == 1
  await account.close()


async def test_back_online_is_not_reported_after_a_short_outage():
  backend = FakeBackend()
  now = [1000.0]
  account, recovered = account_with_recovery_reports(backend, now)

  account.mark_reconnect_trouble(None)
  now[0] += 60
  await backend.simulate_connected()
  await asyncio.sleep(0)

  assert recovered == []
  await account.close()


async def test_back_online_is_not_reported_when_the_account_stops():
  backend = FakeBackend()
  now = [1000.0]
  account, recovered = account_with_recovery_reports(backend, now)

  account.mark_reconnect_trouble(None)
  now[0] += 7 * 60
  await account.stop()
  await asyncio.sleep(0)

  assert recovered == []
