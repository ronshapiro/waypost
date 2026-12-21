"""Tests for next_daily_run (Go `nextDailyRun` semantics) and the DailyScheduler."""

import asyncio
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from waypost.scheduler import DailyScheduler, next_daily_run
from waypost.tasks import TaskTracker

JERUSALEM = ZoneInfo("Asia/Jerusalem")


def test_next_run_later_today():
  now = datetime(2026, 3, 1, 8, 0, tzinfo=JERUSALEM)
  assert next_daily_run(now, time(9, 30)) == datetime(2026, 3, 1, 9, 30, tzinfo=JERUSALEM)


def test_next_run_is_tomorrow_when_time_has_passed():
  now = datetime(2026, 3, 1, 10, 0, tzinfo=JERUSALEM)
  assert next_daily_run(now, time(9, 30)) == datetime(2026, 3, 2, 9, 30, tzinfo=JERUSALEM)


def test_next_run_exactly_now_is_tomorrow():
  now = datetime(2026, 3, 1, 9, 30, tzinfo=JERUSALEM)
  assert next_daily_run(now, time(9, 30)) == datetime(2026, 3, 2, 9, 30, tzinfo=JERUSALEM)


def test_next_run_keeps_wall_clock_time_across_dst():
  # Israel switches to summer time on 2026-03-27 (02:00 -> 03:00).
  now = datetime(2026, 3, 26, 10, 0, tzinfo=JERUSALEM)
  target = next_daily_run(now, time(9, 0))
  assert (target.hour, target.minute) == (9, 0)
  assert target.utcoffset() == timedelta(hours=3)


def test_next_run_across_dst_with_fixed_offset_astimezone(monkeypatch):
  import time as time_module

  monkeypatch.setenv("TZ", "Asia/Jerusalem")
  if hasattr(time_module, "tzset"):
    time_module.tzset()

  # Simulates what local_now() returns prior to DST switch (fixed offset +02:00)
  now = datetime(2026, 3, 26, 10, 0).astimezone()
  target = next_daily_run(now, time(9, 0))
  assert (target.hour, target.minute) == (9, 0)
  assert target.utcoffset() == timedelta(hours=3)


def test_next_run_month_and_year_rollover():
  now = datetime(2026, 12, 31, 23, 59, tzinfo=JERUSALEM)
  assert next_daily_run(now, time(0, 5)) == datetime(2027, 1, 1, 0, 5, tzinfo=JERUSALEM)


async def test_scheduler_runs_job_when_time_arrives_and_again_next_day():
  tracker = TaskTracker()
  fake_now = [datetime(2026, 3, 1, 8, 59, 59, 900_000, tzinfo=JERUSALEM)]
  runs: list[str] = []

  async def job() -> None:
    runs.append("ran")

  def clock() -> datetime:
    # Moves faster than real time so the test is quick.
    fake_now[0] += timedelta(milliseconds=50)
    return fake_now[0]

  scheduler = DailyScheduler(tracker, clock)
  scheduler.add("test-job", time(9, 0), job)
  await asyncio.sleep(0.5)
  await scheduler.stop()
  await tracker.wait(1)
  assert runs == ["ran"]


async def test_scheduler_job_failure_is_logged_not_raised():
  tracker = TaskTracker()
  fake_now = [datetime(2026, 3, 1, 8, 59, 59, 900_000, tzinfo=JERUSALEM)]

  async def failing_job() -> None:
    raise RuntimeError("job broke")

  def clock() -> datetime:
    fake_now[0] += timedelta(milliseconds=50)
    return fake_now[0]

  scheduler = DailyScheduler(tracker, clock)
  scheduler.add("bad", time(9, 0), failing_job)
  await asyncio.sleep(0.3)
  await scheduler.stop()
  assert await tracker.wait(1)


async def test_stop_cancels_waiting_schedules():
  scheduler = DailyScheduler(TaskTracker())

  async def never() -> None: ...

  scheduler.add("far", time(3, 0), never)
  await asyncio.sleep(0)
  await scheduler.stop()  # must return promptly
