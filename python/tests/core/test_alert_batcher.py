"""Ports alert_batcher_test.go, plus the AlertReporter thread-safety test from plan §4.4."""

import asyncio
import logging
from datetime import datetime, timedelta

import pytest

from waypost.alerts import AlertBatcher, AlertEvent, AlertReporter
from waypost.api import AlertLevel
from waypost.tasks import TaskTracker

GROUP = "123456789@g.us"


class Sinks:
  def __init__(self) -> None:
    self.emails: list[tuple[str, str]] = []
    self.whatsapps: list[tuple[str, str]] = []

  async def email(self, subject: str, html_body: str) -> None:
    self.emails.append((subject, html_body))

  async def whatsapp(self, group_jid: str, text: str) -> None:
    self.whatsapps.append((group_jid, text))


def make_batcher(
  window: timedelta | float,
  sinks: Sinks,
  email: str = "alerts@example.com",
  group: str = GROUP,
) -> AlertBatcher:
  duration = window if isinstance(window, timedelta) else timedelta(seconds=window)
  return AlertBatcher(duration, email, group, sinks.email, sinks.whatsapp, TaskTracker())


def event(level: str, source: str, context: str, message: str) -> AlertEvent:
  return AlertEvent(datetime.now(), level, source, context, message)


async def test_enqueue_and_batch():
  sinks = Sinks()
  batcher = make_batcher(0.05, sinks)
  batcher.enqueue(event("ERROR", "PrayerTimes", "תפארת ישראל", "Google API error: Invalid index"))
  batcher.enqueue(event("WARNING", "PrayerTimes", "בר לב", "On-demand cleanup failed"))
  batcher.enqueue(event("ERROR", "Email", "מועצה דתית", "gog failed to send email"))
  await asyncio.sleep(0.15)
  await batcher.flush()

  assert len(sinks.emails) == 1
  subject, body = sinks.emails[0]
  assert "2 error(s), 1 warning(s)" in subject
  assert "תפארת ישראל" in body and "Invalid index" in body

  assert len(sinks.whatsapps) == 1
  target, text = sinks.whatsapps[0]
  assert target == GROUP
  assert "3 events" in text
  assert "תפארת ישראל" in text and "Invalid index" in text


async def test_single_event_formatting():
  sinks = Sinks()
  batcher = make_batcher(0.02, sinks)
  batcher.enqueue(event("WARNING", "Email", "Group A", "slow"))
  await asyncio.sleep(0.1)
  await batcher.flush()
  assert sinks.emails[0][0] == "[ALERT] Waypost: [WARNING] Email (Group A)"
  assert "Waypost Alert*" in sinks.whatsapps[0][1]
  assert "events)" not in sinks.whatsapps[0][1]


async def test_flush_and_close():
  sinks = Sinks()
  batcher = make_batcher(60, sinks)
  batcher.enqueue(event("ERROR", "A", "b", "first"))
  await batcher.flush()
  assert len(sinks.emails) == 1

  batcher.enqueue(event("ERROR", "A", "b", "second"))
  await batcher.close()
  assert len(sinks.emails) == 2

  batcher.enqueue(event("ERROR", "A", "b", "dropped"))  # closed: ignored
  await batcher.flush()
  assert len(sinks.emails) == 2


async def test_default_window_when_not_positive():
  assert make_batcher(0, Sinks())._window == timedelta(seconds=120)  # pyright: ignore[reportPrivateUsage]


async def test_email_failure_does_not_stop_whatsapp_dispatch(caplog: pytest.LogCaptureFixture):
  sinks = Sinks()

  async def failing_email(subject: str, html_body: str) -> None:
    raise RuntimeError("gog exploded")

  batcher = AlertBatcher(
    timedelta(seconds=60), "a@example.com", GROUP, failing_email, sinks.whatsapp, TaskTracker()
  )
  batcher.enqueue(event("ERROR", "A", "b", "boom"))
  with caplog.at_level(logging.ERROR):
    await batcher.flush()
  assert len(sinks.whatsapps) == 1
  assert "Failed to dispatch alert email" in caplog.text


async def test_whatsapp_failure_does_not_stop_email_dispatch():
  sinks = Sinks()

  async def failing_whatsapp(group_jid: str, text: str) -> None:
    raise RuntimeError("not connected")

  batcher = AlertBatcher(
    timedelta(seconds=60), "a@example.com", GROUP, sinks.email, failing_whatsapp, TaskTracker()
  )
  batcher.enqueue(event("ERROR", "A", "b", "boom"))
  await batcher.flush()
  assert len(sinks.emails) == 1


async def test_destinations_left_empty_are_skipped():
  sinks = Sinks()
  batcher = make_batcher(60, sinks, email="", group="")
  batcher.enqueue(event("ERROR", "A", "b", "x"))
  await batcher.flush()
  assert sinks.emails == [] and sinks.whatsapps == []


async def test_reporter_enqueues_and_ignores_alert_batcher_source():
  sinks = Sinks()
  batcher = make_batcher(60, sinks)
  reporter = AlertReporter(batcher, asyncio.get_running_loop())
  reporter.report(AlertLevel.ERROR, "Email", "Group", "failed")
  reporter.report(AlertLevel.ERROR, "AlertBatcher", "x", "recursion guard")
  await batcher.flush()
  assert len(sinks.emails) == 1
  assert "failed" in sinks.emails[0][1]
  assert "recursion guard" not in sinks.emails[0][1]


async def test_reporter_defaults_event_level_and_timestamp():
  sinks = Sinks()
  batcher = make_batcher(60, sinks)
  reporter = AlertReporter(batcher, asyncio.get_running_loop())
  reporter.report(AlertLevel.WARNING, "Email", "Group", "slow")
  await batcher.flush()
  assert "[WARNING]" in sinks.emails[0][0]


async def test_reporter_works_from_a_worker_thread():
  sinks = Sinks()
  batcher = make_batcher(60, sinks)
  reporter = AlertReporter(batcher, asyncio.get_running_loop())
  await asyncio.to_thread(reporter.report, AlertLevel.ERROR, "Worker", "ctx", "from a thread")
  await asyncio.sleep(0)  # let call_soon_threadsafe run
  await batcher.flush()
  assert len(sinks.emails) == 1
  assert "from a thread" in sinks.emails[0][1]


async def test_reporter_without_a_batcher_only_logs():
  reporter = AlertReporter(None, asyncio.get_running_loop())
  reporter.report(AlertLevel.ERROR, "Email", "Group", "failed")  # must not raise


def test_format_back_online_alert():
  from waypost.alerts import format_back_online_alert

  assert format_back_online_alert("Primary", timedelta(minutes=7, seconds=3), "no route") == (
    'WhatsApp account "Primary" is back online after 7m3s disconnected.\nLast error: no route'
  )
  assert format_back_online_alert("Primary", timedelta(minutes=6), None) == (
    'WhatsApp account "Primary" is back online after 6m0s disconnected.'
  )
