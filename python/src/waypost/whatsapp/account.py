"""One WhatsApp account's connection policy. Port of `account.go`.

whatsmeow (inside neonize) already reconnects by itself, as it does in the Go service. This
class adds the Go service's *policy* on top:

- `ensure_connected`: reconnect right now before a send, if the link is down.
- a background reconnect loop with 5s -> 60s backoff, for when the link stays down.
- `StreamReplaced` flap detection: if another client keeps taking over the session, back off
  30s -> 60s -> x2, capped at 15 minutes, instead of fighting for it.
- a "trouble" timer: if reconnecting takes longer than a threshold, call the alert callback once.
  That alert is often undeliverable (when the network itself is down), so when the link comes
  back after being down at least that long, the "recovered" callback is called too.
- pause/unpause, used by the flap backoff and the IPC `pause` command.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine
from datetime import timedelta
from typing import Any

from waypost.whatsapp.backend import BackendListener, WhatsAppBackend

log = logging.getLogger(__name__)

TroubleAlert = Callable[[str, timedelta, str | None], Awaitable[None]]  # name, duration, last error

_INITIAL_RECONNECT_BACKOFF = timedelta(seconds=5)
_MAX_RECONNECT_BACKOFF = timedelta(seconds=60)
_RECONNECT_WAIT = timedelta(seconds=15)
_DEFAULT_TROUBLE_THRESHOLD = timedelta(seconds=300)
_FLAP_WINDOW = timedelta(seconds=120)  # two replacements within this window count as flapping
_FIRST_REPLACE_BACKOFF = timedelta(seconds=30)
_FLAP_BACKOFF_FLOOR = timedelta(seconds=60)
_MAX_FLAP_BACKOFF = timedelta(seconds=900)


def sanitize_account_name(name: str) -> str:
  """Lowercase, trimmed, spaces and path separators replaced by `_` (Go `sanitizeAccountName`)."""
  sanitized = name.strip().lower()
  for character in (" ", "/", "\\"):
    sanitized = sanitized.replace(character, "_")
  return sanitized


class AccountClient:
  """Owns one `WhatsAppBackend` and keeps it connected. Everything runs on the event loop."""

  def __init__(
    self,
    name: str,
    backend: WhatsAppBackend,
    clock: Callable[[], float] = time.monotonic,
  ) -> None:
    self.name = name
    self.backend = backend
    self._clock = clock
    self._closed = False
    self._connected_event = asyncio.Event()
    self._reconnect_lock = asyncio.Lock()
    self._reconnect_task: asyncio.Task[None] | None = None
    self._pause_until = 0.0

    self.replacement_count = 0
    self.flapping_backoff = timedelta(0)
    self._last_replaced_time: float | None = None

    self._trouble_since: float | None = None
    self._trouble_alerted = False
    self._trouble_timer: asyncio.TimerHandle | None = None
    self._last_reconnect_error: str | None = None
    self._trouble_threshold = _DEFAULT_TROUBLE_THRESHOLD
    self._on_trouble: TroubleAlert | None = None
    self._on_recovered: TroubleAlert | None = None
    self._background: set[asyncio.Task[None]] = set()

  # --- wiring ----------------------------------------------------------------------------

  def attach(self, listener: BackendListener) -> None:
    """Register this account's connection handlers on `listener` and give it to the backend.

    The caller may have set message handlers on `listener` already; they are kept.
    """
    listener.on_connected = self._handle_connected
    listener.on_disconnected = self._handle_disconnected
    listener.on_logged_out = self._handle_logged_out
    listener.on_stream_replaced = self._handle_stream_replaced
    self.backend.set_listener(listener)

  async def _handle_connected(self) -> None:
    log.info("[%s] Connected to WhatsApp Web websocket!", self.name)
    self._connected_event.set()
    self.clear_reconnect_trouble()
    self.reset_flapping()

  async def _handle_disconnected(self) -> None:
    self._connected_event.clear()
    log.warning(
      "[%s Warning] Disconnected from WhatsApp server. Scheduling auto-reconnection...", self.name
    )
    self.mark_reconnect_trouble(None)
    self.schedule_reconnect()

  async def _handle_logged_out(self, reason: str) -> None:
    self._connected_event.clear()
    log.warning("[%s] Logged out from WhatsApp: %s", self.name, reason)

  async def _handle_stream_replaced(self) -> None:
    self._connected_event.clear()
    self.mark_reconnect_trouble("stream replaced by another client connection")
    self.handle_stream_replaced()

  # --- lifecycle -------------------------------------------------------------------------

  async def connect(self, timeout: timedelta = timedelta(seconds=30)) -> bool:
    """Start the connection and wait up to `timeout` for it. Returns whether it is up."""
    await self.backend.connect()
    return await self.wait_for_connection(timeout)

  async def wait_for_connection(self, timeout: timedelta) -> bool:
    if self._connected_event.is_set():
      return True
    try:
      await asyncio.wait_for(self._connected_event.wait(), timeout.total_seconds())
    except TimeoutError:
      return await self.backend.is_connected()
    return True

  async def stop(self) -> None:
    """Disconnect and stop all background reconnecting."""
    self._closed = True
    self.clear_reconnect_trouble()
    tasks = list(self._background)
    if self._reconnect_task is not None:
      tasks.append(self._reconnect_task)
    for task in tasks:
      task.cancel()
    for task in tasks:
      try:
        await task
      except asyncio.CancelledError:
        pass
    if await self.backend.is_connected():
      await self.backend.disconnect()

  async def close(self) -> None:
    await self.stop()
    await self.backend.stop()

  @property
  def closed(self) -> bool:
    return self._closed

  # --- pause -----------------------------------------------------------------------------

  def is_paused(self) -> bool:
    return self._clock() < self._pause_until

  def pause_remaining(self) -> timedelta:
    return timedelta(seconds=max(0.0, self._pause_until - self._clock()))

  def unpause(self) -> None:
    self._pause_until = 0.0

  def pause(self, duration: timedelta) -> None:
    """Disconnect and hold off reconnecting for `duration`. Call from the event loop."""
    if self._closed:
      return
    self._pause_until = self._clock() + duration.total_seconds()
    log.info("[%s] Pausing account connection for %.0fs...", self.name, duration.total_seconds())
    self._spawn(self._disconnect_if_connected())
    self.schedule_reconnect()

  async def _disconnect_if_connected(self) -> None:
    if await self.backend.is_connected():
      await self.backend.disconnect()
      self._connected_event.clear()

  # --- StreamReplaced flapping -----------------------------------------------------------

  def reset_flapping(self) -> None:
    self.replacement_count = 0
    self.flapping_backoff = timedelta(0)
    self._last_replaced_time = None
    self.unpause()

  def handle_stream_replaced(self) -> None:
    """Another client took over the session: pause, with a longer pause if it keeps happening."""
    if self._closed:
      return
    now = self._clock()
    recent = (
      self._last_replaced_time is not None
      and timedelta(seconds=now - self._last_replaced_time) < _FLAP_WINDOW
    )
    if recent:
      self.replacement_count += 1
    else:
      self.replacement_count = 1
      self.flapping_backoff = _FIRST_REPLACE_BACKOFF
    self._last_replaced_time = now

    if self.replacement_count >= 2:
      if self.flapping_backoff < _FLAP_BACKOFF_FLOOR:
        self.flapping_backoff = _FLAP_BACKOFF_FLOOR
      else:
        self.flapping_backoff = min(self.flapping_backoff * 2, _MAX_FLAP_BACKOFF)
      log.warning(
        "[%s Warning] WhatsApp stream replaced %d times recently (flapping detected). "
        "Backing off reconnection to %.0fs...",
        self.name,
        self.replacement_count,
        self.flapping_backoff.total_seconds(),
      )
    else:
      log.warning(
        "[%s Warning] WhatsApp stream replaced by another client connection. "
        "Scheduling reconnection in %.0fs...",
        self.name,
        self.flapping_backoff.total_seconds(),
      )
    self.pause(self.flapping_backoff)

  # --- reconnecting ----------------------------------------------------------------------

  async def ensure_connected(self, timeout: timedelta = timedelta(0)) -> None:
    """Make sure the link is up, reconnecting right now if needed. Raises `ConnectionError`."""
    if self._closed:
      raise ConnectionError(f"account client {self.name!r} is closed")
    if self.is_paused():
      seconds_remaining = self.pause_remaining().total_seconds()
      raise ConnectionError(
        f"account {self.name!r} is currently paused for another {seconds_remaining:.0f}s"
      )
    if await self.backend.is_connected():
      self.clear_reconnect_trouble()
      return

    async with self._reconnect_lock:
      if await self.backend.is_connected():
        self.clear_reconnect_trouble()
        return
      log.info("[%s] Client is disconnected; attempting immediate reconnection...", self.name)
      try:
        await self.backend.connect()
      except Exception as error:
        if "already connected" not in str(error):
          self.mark_reconnect_trouble(str(error))
          raise ConnectionError(f"failed to reconnect account {self.name!r}: {error}") from error

    if timeout > timedelta(0) and not await self.wait_for_connection(timeout):
      message = (
        f"timed out after {timeout.total_seconds():g}s waiting for account {self.name!r} connection"
      )
      self.mark_reconnect_trouble(message)
      raise ConnectionError(message)

    self.clear_reconnect_trouble()
    log.info("[%s] Successfully reconnected to WhatsApp server!", self.name)

  def schedule_reconnect(self) -> None:
    """Start the background reconnect loop unless it is already running."""
    if self._closed:
      return
    if self._reconnect_task is not None and not self._reconnect_task.done():
      return
    self._reconnect_task = asyncio.get_running_loop().create_task(self._reconnect_loop())

  async def _reconnect_loop(self) -> None:
    try:
      await self._reconnect_until_connected()
    finally:
      self._reconnect_task = None
      if not self._closed and not self.is_paused():
        # Go re-checks here too: the link may have dropped while the loop was finishing.
        self._spawn(self._reschedule_if_disconnected())

  async def _reschedule_if_disconnected(self) -> None:
    if not self._closed and not await self.backend.is_connected():
      self.schedule_reconnect()

  async def _reconnect_until_connected(self) -> None:
    backoff = _INITIAL_RECONNECT_BACKOFF
    while not self._closed:
      await asyncio.sleep(backoff.total_seconds())
      if self._closed:
        return
      # A loop, not an `if`: the pause may be extended while we sleep (e.g. a second IPC
      # `pause` command), and the new end time must be respected.
      while self.is_paused() and not self._closed:
        remaining = self.pause_remaining()
        log.info(
          "[%s] Reconnect loop waiting for pause window to expire (%.0fs remaining)...",
          self.name,
          remaining.total_seconds(),
        )
        await asyncio.sleep(remaining.total_seconds())
      if await self.backend.is_connected():
        log.info("[%s] Reconnect loop confirmed client is connected.", self.name)
        self.clear_reconnect_trouble()
        return

      log.info("[%s] Attempting automatic reconnection to WhatsApp server...", self.name)
      if await self._try_reconnect(backoff):
        return
      backoff = min(backoff * 2, _MAX_RECONNECT_BACKOFF)

  async def _try_reconnect(self, backoff: timedelta) -> bool:
    """One reconnect attempt. Returns True when the connection is back."""
    try:
      async with self._reconnect_lock:
        await self.backend.connect()
    except Exception as error:
      if "already connected" not in str(error):
        self.mark_reconnect_trouble(str(error))
        log.warning(
          "[%s Warning] Automatic reconnection failed: %s. Retrying in %.0fs...",
          self.name,
          error,
          backoff.total_seconds(),
        )
        return False

    if await self.wait_for_connection(_RECONNECT_WAIT):
      log.info("[%s] Automatic reconnection successful!", self.name)
      self.clear_reconnect_trouble()
      return True
    self.mark_reconnect_trouble(
      f"reconnection timed out after {_RECONNECT_WAIT.total_seconds():g}s"
    )
    log.warning(
      "[%s Warning] connect() returned no error but the link did not come up. Retrying in %.0fs...",
      self.name,
      backoff.total_seconds(),
    )
    return False

  # --- trouble alert ---------------------------------------------------------------------

  def set_trouble_alert_callback(
    self, threshold: timedelta, callback: TroubleAlert, on_recovered: TroubleAlert | None = None
  ) -> None:
    """Alert via `callback` if reconnecting takes longer than `threshold`, and via
    `on_recovered` (with the downtime) when a link that was down that long comes back."""
    self._trouble_threshold = threshold
    self._on_trouble = callback
    self._on_recovered = on_recovered
    if self._trouble_since is not None and not self._trouble_alerted:
      elapsed = timedelta(seconds=self._clock() - self._trouble_since)
      self._start_trouble_timer(max(timedelta(0), threshold - elapsed))

  def mark_reconnect_trouble(self, error: str | None) -> None:
    """Note that the link is down. The first call starts the alert timer."""
    if self._closed:
      return
    if error is not None:
      self._last_reconnect_error = error
    if self._trouble_since is None:
      self._trouble_since = self._clock()
      self._trouble_alerted = False
      self._start_trouble_timer(self._effective_threshold())

  def clear_reconnect_trouble(self) -> None:
    """The link is up (or the account is stopping). Reports a long outage as recovered."""
    if self._trouble_since is not None and not self._closed and self._on_recovered is not None:
      downtime = timedelta(seconds=self._clock() - self._trouble_since)
      if downtime >= self._effective_threshold():
        self._spawn(
          self._report_recovered(self._on_recovered, downtime, self._last_reconnect_error)
        )
    self._trouble_since = None
    self._trouble_alerted = False
    self._last_reconnect_error = None
    if self._trouble_timer is not None:
      self._trouble_timer.cancel()
      self._trouble_timer = None

  async def _report_recovered(
    self, callback: TroubleAlert, downtime: timedelta, last_error: str | None
  ) -> None:
    await callback(self.name, downtime, last_error)

  def _effective_threshold(self) -> timedelta:
    if self._trouble_threshold > timedelta(0):
      return self._trouble_threshold
    return _DEFAULT_TROUBLE_THRESHOLD

  def _start_trouble_timer(self, delay: timedelta) -> None:
    if self._trouble_timer is not None:
      self._trouble_timer.cancel()
    self._trouble_timer = asyncio.get_running_loop().call_later(
      delay.total_seconds(), lambda: self._spawn(self._dispatch_trouble_alert())
    )

  async def _dispatch_trouble_alert(self) -> None:
    if self._closed or self._trouble_since is None or self._trouble_alerted:
      return
    if await self.backend.is_connected():  # recovered without anyone noticing
      self.clear_reconnect_trouble()
      return
    self._trouble_alerted = True
    duration = timedelta(seconds=self._clock() - self._trouble_since)
    if self._on_trouble is not None:
      await self._on_trouble(self.name, duration, self._last_reconnect_error)

  # --- helpers ---------------------------------------------------------------------------

  def _spawn(self, coroutine: Coroutine[Any, Any, None]) -> None:
    if self._closed:
      if asyncio.iscoroutine(coroutine):
        coroutine.close()
      return
    task = asyncio.get_running_loop().create_task(coroutine)
    self._background.add(task)
    task.add_done_callback(self._background.discard)
