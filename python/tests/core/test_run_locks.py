"""Tests for `RunLocks` per-event-loop weakref lock helper."""

import asyncio
import gc
import weakref

import pytest

from waypost.api import RunLocks


def test_for_current_loop_requires_running_loop():
  locks = RunLocks()
  with pytest.raises(RuntimeError, match="no running event loop"):
    locks.for_current_loop()


async def test_serializes_concurrent_coroutines_within_loop():
  locks = RunLocks()
  active = 0
  most_active = 0

  async def worker() -> None:
    nonlocal active, most_active
    async with locks:
      active += 1
      most_active = max(most_active, active)
      await asyncio.sleep(0.02)
      active -= 1

  await asyncio.gather(*(worker() for _ in range(3)))
  assert most_active == 1


async def test_releases_lock_when_body_raises():
  locks = RunLocks()
  with pytest.raises(ValueError, match="boom"):
    async with locks:
      raise ValueError("boom")
  assert not locks.for_current_loop().locked()


def test_isolates_locks_across_event_loops_and_allows_gc():
  locks = RunLocks()

  async def capture_lock() -> asyncio.Lock:
    async with locks:
      return locks.for_current_loop()

  def run_isolated_loop() -> tuple[weakref.ref[asyncio.AbstractEventLoop], int]:
    loop = asyncio.new_event_loop()
    try:
      first = loop.run_until_complete(capture_lock())
      second = loop.run_until_complete(capture_lock())
      assert first is second
      return weakref.ref(loop), id(first)
    finally:
      loop.close()

  first_loop_reference, first_lock_identifier = run_isolated_loop()
  second_loop_reference, second_lock_identifier = run_isolated_loop()
  assert first_lock_identifier != second_lock_identifier

  gc.collect()
  assert first_loop_reference() is None
  assert second_loop_reference() is None
  assert len(locks._locks) == 0
