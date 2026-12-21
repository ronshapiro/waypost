"""Tracking of in-flight background work, so shutdown can wait for it (plan §3.2).

This is the Python stand-in for Go's `sync.WaitGroup` around goroutines.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

log = logging.getLogger(__name__)


class TaskTracker:
  """Starts coroutines as tasks, remembers them until they finish, and can wait for all."""

  def __init__(self) -> None:
    self._tasks: set[asyncio.Task[Any]] = set()

  def spawn(
    self, coroutine: Coroutine[Any, Any, Any], name: str | None = None
  ) -> asyncio.Task[Any]:
    """Run `coroutine` as a tracked task. Must be called on the event loop."""
    task = asyncio.get_running_loop().create_task(coroutine, name=name)
    self._tasks.add(task)
    task.add_done_callback(self._on_done)
    return task

  def _on_done(self, task: asyncio.Task[Any]) -> None:
    self._tasks.discard(task)
    if not task.cancelled() and (error := task.exception()) is not None:
      log.error("[Tasks] Unhandled error in task %s", task.get_name(), exc_info=error)

  @property
  def pending_count(self) -> int:
    return len(self._tasks)

  async def wait(self, timeout: float | None = None) -> bool:
    """Wait until every tracked task (including ones spawned meanwhile) finished.

    Returns False if `timeout` seconds passed first. Tasks are not cancelled on timeout.
    """
    try:
      async with asyncio.timeout(timeout):
        while self._tasks:
          await asyncio.wait(set(self._tasks))
    except TimeoutError:
      return False
    return True
