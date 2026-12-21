"""Debounce buffer for messages: bursts in one chat become one batch. Port of `batcher.go`.

Messages are grouped by (chat, action type, rule group, action batch key). Each new message
restarts the quiet-period timer, but a batch is never held longer than `max_buffer`
(4 x window, at least 10s), so a chatty group still gets processed.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Callable, Coroutine, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from waypost.api import Action, IncomingMessage
from waypost.tasks import TaskTracker

log = logging.getLogger(__name__)

_MINIMUM_MAX_BUFFER = timedelta(seconds=10)


@dataclass(frozen=True)
class BatchKey:
  """Identifies one buffering queue: which chat, rule and action the messages are for."""

  chat_jid: str
  rule_group_jid: str
  action: Action

  def as_string(self) -> str:
    return "::".join(
      (self.chat_jid, self.action.type_name, self.rule_group_jid, self.action.batch_key())
    )

  def __hash__(self) -> int:
    return hash(self.as_string())


BatchDispatch = Callable[[BatchKey, str, list[IncomingMessage]], Coroutine[Any, Any, None]]


@dataclass
class _Buffer:
  key: BatchKey
  group_name: str
  messages: list[IncomingMessage]
  first_message_time: datetime | None = None
  timer: asyncio.TimerHandle | None = None
  release_deferred: bool = False


def delete_media_file(message: IncomingMessage) -> None:
  """Remove a message's temp media file, ignoring a file that is already gone."""
  if message.media is not None and message.media.path:
    with contextlib.suppress(OSError):
      os.remove(message.media.path)


class MessageBatcher:
  """Buffers messages per key and hands each finished batch to `dispatch` as a tracked task."""

  def __init__(
    self, buffer_window: timedelta, dispatch: BatchDispatch, tracker: TaskTracker
  ) -> None:
    self._window = buffer_window
    # Port of Go batcher.go:37 (maxBufferDuration = 4 * window, floor 10s).
    # Caps total debounce delay so active group chatter cannot defer batch dispatch indefinitely.
    self._max_buffer = max(4 * buffer_window, _MINIMUM_MAX_BUFFER)
    self._dispatch = dispatch
    self._tracker = tracker
    self._buffers: dict[str, _Buffer] = {}
    self._inflight: dict[str, int] = {}
    self._closed = False

  def hold(self, key: BatchKey) -> None:
    """Defer timer-triggered dispatch for `key` while an incoming message is being prepared."""
    if self._closed:
      return
    key_text = key.as_string()
    self._inflight[key_text] = self._inflight.get(key_text, 0) + 1

  def release_hold(self, key: BatchKey) -> None:
    """End an in-flight hold and flush if the timer expired while the hold was active."""
    key_text = key.as_string()
    remaining = self._inflight.get(key_text, 0) - 1
    if remaining > 0:
      self._inflight[key_text] = remaining
      return
    self._inflight.pop(key_text, None)
    buffer = self._buffers.get(key_text)
    if buffer is not None and buffer.release_deferred:
      self._release(buffer)

  @contextlib.contextmanager
  def hold_keys(self, keys: Iterable[BatchKey]) -> Iterator[None]:
    """Hold batch dispatch for `keys` across an async step (e.g. media download)."""
    held = list(keys)
    for key in held:
      self.hold(key)
    try:
      yield
    finally:
      for key in held:
        self.release_hold(key)

  def _window_for(self, key: BatchKey) -> timedelta:
    override = key.action.buffer_window()
    return self._window if override is None else override

  def _max_buffer_for(self, key: BatchKey, window: timedelta) -> timedelta:
    override = key.action.max_buffer()
    if override is not None:
      return override
    if key.action.buffer_window() is not None:
      return max(4 * window, _MINIMUM_MAX_BUFFER)
    return self._max_buffer

  def enqueue(self, message: IncomingMessage, key: BatchKey, group_name: str) -> None:
    """Add a message to its buffer and (re)start the quiet-period timer."""
    if self._closed:
      delete_media_file(message)
      return

    buffer = self._buffers.setdefault(
      key.as_string(), _Buffer(key=key, group_name=group_name, messages=[])
    )
    if group_name:
      buffer.group_name = group_name
    buffer.messages.append(message)
    buffer.release_deferred = False

    window = self._window_for(key)
    if window <= timedelta(0):  # zero window: dispatch immediately
      self._release(buffer, force=True)
      return

    now = datetime.now()
    if buffer.first_message_time is None:
      buffer.first_message_time = now
    elapsed = now - buffer.first_message_time
    time_until_max = self._max_buffer_for(key, window) - elapsed
    delay = window
    if time_until_max < delay:
      delay = time_until_max if time_until_max > timedelta(0) else timedelta(milliseconds=1)

    if buffer.timer is not None:
      buffer.timer.cancel()
    buffer.timer = asyncio.get_running_loop().call_later(
      delay.total_seconds(), self._on_timer, buffer
    )

  def _on_timer(self, buffer: _Buffer) -> None:
    buffer.timer = None
    self._release(buffer)

  def _release(self, buffer: _Buffer, *, force: bool = False) -> None:
    """Move the buffered messages into a dispatch task (no-op for an empty buffer)."""
    if not force and self._inflight.get(buffer.key.as_string(), 0) > 0:
      buffer.release_deferred = True
      return
    buffer.release_deferred = False
    if buffer.timer is not None:
      buffer.timer.cancel()
      buffer.timer = None
    messages, buffer.messages = buffer.messages, []
    buffer.first_message_time = None
    if messages:
      messages.sort(key=lambda m: m.timestamp)
      self._tracker.spawn(
        self._dispatch(buffer.key, buffer.group_name, messages), name="batch-dispatch"
      )

  def flush_pending(self) -> None:
    """Dispatch everything buffered right now, without waiting for the dispatches."""
    for buffer in list(self._buffers.values()):
      self._release(buffer, force=True)

  async def flush(self) -> None:
    self.flush_pending()
    await self._tracker.wait()

  def close(self) -> None:
    """Stop accepting messages (new ones are dropped) and dispatch what is pending."""
    self._closed = True
    self.flush_pending()
