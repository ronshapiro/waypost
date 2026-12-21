"""Daily "HH:MM" jobs in local time. Port of `nextDailyRun` and Go's scheduler goroutines.

The commit checker and actions with `schedules()` run through this.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, time, timedelta, timezone

from waypost.tasks import TaskTracker

log = logging.getLogger(__name__)

# Sleeping in chunks lets the next-run time be recomputed, which absorbs DST and clock changes.
_MAX_SLEEP_SECONDS = 3600.0


def local_now() -> datetime:
  return datetime.now().astimezone()


def next_daily_run(now: datetime, at: time) -> datetime:
  """The next wall-clock moment `at` in `now`'s time zone that is strictly after `now`."""
  target_date = now.date()
  if (now.hour, now.minute, now.second, now.microsecond) >= (
    at.hour,
    at.minute,
    at.second,
    at.microsecond,
  ):
    target_date += timedelta(days=1)

  # ZoneInfo properly recalculates UTC offset for target_date.
  # For system local timezone (fixed-offset timezone from .astimezone()), converting naive
  # local target via .astimezone() attaches the correct DST offset for target_date.
  if now.tzinfo is not None and type(now.tzinfo) is not timezone:
    return datetime.combine(target_date, at, tzinfo=now.tzinfo)
  return datetime.combine(target_date, at).astimezone()


class DailyScheduler:
  """Runs named async jobs once a day. Each run is a tracked task, so shutdown waits for it."""

  def __init__(self, tracker: TaskTracker, clock: Callable[[], datetime] = local_now) -> None:
    self._tracker = tracker
    self._clock = clock
    self._loops: list[asyncio.Task[None]] = []
    self._stopped = False

  def add(self, name: str, at: time, job: Callable[[], Awaitable[None]]) -> None:
    self._loops.append(asyncio.get_running_loop().create_task(self._run_forever(name, at, job)))

  async def stop(self) -> None:
    """Stop scheduling new runs. Runs already started keep going (the tracker waits for them)."""
    self._stopped = True
    for loop_task in self._loops:
      loop_task.cancel()
    for loop_task in self._loops:
      try:
        await loop_task
      except asyncio.CancelledError:
        pass

  async def _run_forever(self, name: str, at: time, job: Callable[[], Awaitable[None]]) -> None:
    while not self._stopped:
      target = next_daily_run(self._clock(), at)
      log.info("[Scheduler] %s scheduled for %s", name, target.strftime("%Y-%m-%d %H:%M:%S"))
      while (remaining := (target - self._clock()).total_seconds()) > 0:
        await asyncio.sleep(min(remaining, _MAX_SLEEP_SECONDS))
        if self._stopped:
          return
        new_target = next_daily_run(self._clock(), at)
        if new_target != target and (target - self._clock()).total_seconds() > 0:
          target = new_target
      if self._stopped:
        return
      self._tracker.spawn(self._run_job(name, job), name=f"daily-{name}")

  async def _run_job(self, name: str, job: Callable[[], Awaitable[None]]) -> None:
    try:
      await job()
    except Exception:
      log.exception("[Scheduler Error] Daily job %s failed", name)
