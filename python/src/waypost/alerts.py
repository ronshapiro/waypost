"""Alerts: formatting, buffering and dispatch. Port of `alert.go` and `alert_batcher.go`.

`AlertReporter` is what actions see as `ctx.alerts`. It logs the alert and hands it to the
`AlertBatcher`, which waits for a quiet window and then sends one email and one WhatsApp
message for the whole batch.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from waypost.api import (
  AlertLevel,
  escape_html,
  quote_string,
)
from waypost.scheduler import local_now
from waypost.tasks import TaskTracker
from waypost.text.gostr import go_duration, round_half_away

log = logging.getLogger(__name__)

_MAX_WHATSAPP_MESSAGE_CHARS = 1000


@dataclass(frozen=True)
class AlertEvent:
  timestamp: datetime
  level: str  # "ERROR" or "WARNING" (case-insensitive)
  source: str  # e.g. "Email", "GroupEcho", "Reconnection"
  context: str  # e.g. group name, account name
  message: str


def _is_warning(event: AlertEvent) -> bool:
  return event.level.upper() == "WARNING"


def format_alert_email(events: list[AlertEvent]) -> tuple[str, str]:
  """Subject and styled HTML body for a batch of alerts."""
  warning_count = sum(1 for event in events if _is_warning(event))
  error_count = len(events) - warning_count

  if len(events) == 1:
    first = events[0]
    subject = f"[ALERT] Waypost: [{first.level.upper()}] {first.source} ({first.context})"
  elif warning_count == 0:
    subject = f"[ALERT] Waypost: {error_count} error(s)"
  elif error_count == 0:
    subject = f"[ALERT] Waypost: {warning_count} warning(s)"
  else:
    subject = f"[ALERT] Waypost: {error_count} error(s), {warning_count} warning(s)"

  parts = [
    "<div style=\"font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, "
    'Helvetica, Arial, sans-serif; color: #222; max-width: 800px;">',
    '<h2 style="color: #d32f2f; margin-bottom: 8px;">Waypost Alerts</h2>',
    f'<p style="color: #666; font-size: 14px; margin-top: 0;">Total events: {len(events)}</p>',
    '<table style="width: 100%; border-collapse: collapse; margin-top: 16px; font-size: 14px;">',
    '<thead><tr style="background-color: #f5f5f5; text-align: left; '
    'border-bottom: 2px solid #ddd;">',
    '<th style="padding: 8px;">Time</th>',
    '<th style="padding: 8px;">Level</th>',
    '<th style="padding: 8px;">Source</th>',
    '<th style="padding: 8px;">Context</th>',
    '<th style="padding: 8px;">Details</th>',
    "</tr></thead><tbody>",
  ]
  for event in events:
    level_color = "#f57c00" if _is_warning(event) else "#d32f2f"
    parts += [
      '<tr style="border-bottom: 1px solid #eee;">',
      '<td style="padding: 8px; white-space: nowrap; vertical-align: top;">'
      f"{event.timestamp.strftime('%Y-%m-%d %H:%M:%S')}</td>",
      f'<td style="padding: 8px; font-weight: bold; color: {level_color}; '
      f'vertical-align: top;">{escape_html(event.level.upper())}</td>',
      f'<td style="padding: 8px; vertical-align: top;">{escape_html(event.source)}</td>',
      f'<td style="padding: 8px; vertical-align: top;">{escape_html(event.context)}</td>',
      '<td style="padding: 8px; word-break: break-word; vertical-align: top;">'
      '<pre style="margin: 0; font-family: monospace; white-space: pre-wrap;">'
      f"{escape_html(event.message)}</pre></td>",
      "</tr>",
    ]
  parts.append("</tbody></table></div>")
  return subject, "".join(parts)


def format_alert_whatsapp(events: list[AlertEvent]) -> str:
  if len(events) == 1:
    out = ["⚠️ *Waypost Alert*\n\n"]
  else:
    out = [f"⚠️ *Waypost Alerts* ({len(events)} events)\n\n"]

  for index, event in enumerate(events):
    if index > 0:
      out.append("\n\n")
    context = f" ({event.context})" if event.context else ""
    stamp = event.timestamp.strftime("%H:%M:%S")
    out.append(f"• *[{stamp} {event.level.upper()} - {event.source}]*{context}\n")
    message = event.message.strip()
    if len(message) > _MAX_WHATSAPP_MESSAGE_CHARS:  # Go counts runes; so does len(str)
      message = message[:_MAX_WHATSAPP_MESSAGE_CHARS] + "..."
    out.append(message)
  return "".join(out)


def format_reconnection_alert(
  account_name: str, trouble_duration: timedelta, last_error: str | None
) -> tuple[str, str]:
  """Email subject and alert message for an account that cannot reconnect."""
  rounded = go_duration(round_half_away(trouble_duration.total_seconds()))
  subject = (
    f"[ALERT] Waypost: Account {quote_string(account_name)} failed to reconnect after {rounded}"
  )
  error = last_error if last_error is not None else "Unknown reconnection error"
  message = (
    f"WhatsApp account {quote_string(account_name)} has been disconnected and failing to "
    f"reconnect for {rounded}.\nLast error: {error}"
  )
  return subject, message


def format_back_online_alert(account_name: str, downtime: timedelta, last_error: str | None) -> str:
  """Alert message for an account that reconnected after a long outage."""
  rounded = go_duration(round_half_away(downtime.total_seconds()))
  message = (
    f"WhatsApp account {quote_string(account_name)} is back online after {rounded} disconnected."
  )
  if last_error is not None:
    message += f"\nLast error: {last_error}"
  return message


# ---------------------------------------------------------------------------------------
# Buffering and dispatch
# ---------------------------------------------------------------------------------------

_DEFAULT_BUFFER_WINDOW = timedelta(seconds=120)
_DISPATCH_TIMEOUT = timedelta(seconds=60)

SendAlertEmail = Callable[[str, str], Awaitable[None]]  # (subject, html_body)
SendAlertWhatsApp = Callable[[str, str], Awaitable[None]]  # (group_jid, text)


class AlertBatcher:
  """Collects alerts for `buffer_window`, then dispatches them as one batch."""

  def __init__(
    self,
    buffer_window: timedelta,
    alert_email: str,
    alert_group_jid: str,
    send_email: SendAlertEmail | None,
    send_whatsapp: SendAlertWhatsApp | None,
    tracker: TaskTracker,
  ) -> None:
    self._window = buffer_window if buffer_window > timedelta(0) else _DEFAULT_BUFFER_WINDOW
    self._alert_email = alert_email
    self._alert_group_jid = alert_group_jid
    self._send_email = send_email
    self._send_whatsapp = send_whatsapp
    self._tracker = tracker
    self._events: list[AlertEvent] = []
    self._timer: asyncio.TimerHandle | None = None
    self._closed = False

  def enqueue(self, event: AlertEvent) -> None:
    """Add an event. Must run on the event loop (`AlertReporter` takes care of that)."""
    if self._closed:
      return
    self._events.append(event)
    if self._timer is None:
      self._timer = asyncio.get_running_loop().call_later(
        self._window.total_seconds(), self.flush_pending
      )

  def flush_pending(self) -> None:
    """Dispatch buffered alerts now, without waiting for the dispatch to finish."""
    if self._timer is not None:
      self._timer.cancel()
      self._timer = None
    events, self._events = self._events, []
    if events:
      self._tracker.spawn(self._dispatch(events), name="alert-dispatch")

  async def flush(self) -> None:
    self.flush_pending()
    await self._tracker.wait()

  async def close(self) -> None:
    self._closed = True
    await self.flush()

  async def _dispatch(self, events: list[AlertEvent]) -> None:
    jobs: list[Awaitable[None]] = []
    if self._alert_email and self._send_email is not None:
      jobs.append(self._dispatch_email(events))
    if self._alert_group_jid and self._send_whatsapp is not None:
      jobs.append(self._dispatch_whatsapp(events))
    try:
      async with asyncio.timeout(_DISPATCH_TIMEOUT.total_seconds()):
        await asyncio.gather(*jobs)
    except TimeoutError:
      log.error("[AlertBatcher Error] Alert dispatch timed out after %s", _DISPATCH_TIMEOUT)

  # Failures are only logged, never reported as alerts: that could loop forever.
  async def _dispatch_email(self, events: list[AlertEvent]) -> None:
    assert self._send_email is not None
    try:
      subject, html_body = format_alert_email(events)
      await self._send_email(subject, html_body)
    except Exception as error:
      log.error(
        "[AlertBatcher Error] Failed to dispatch alert email to %s: %s", self._alert_email, error
      )
    else:
      log.info(
        "[AlertBatcher Success] Dispatched %d alert(s) to email %s", len(events), self._alert_email
      )

  async def _dispatch_whatsapp(self, events: list[AlertEvent]) -> None:
    assert self._send_whatsapp is not None
    try:
      await self._send_whatsapp(self._alert_group_jid, format_alert_whatsapp(events))
    except Exception as error:
      log.error(
        "[AlertBatcher Error] Failed to dispatch alert WhatsApp message to %s: %s",
        self._alert_group_jid,
        error,
      )
    else:
      log.info(
        "[AlertBatcher Success] Dispatched %d alert(s) to WhatsApp group %s",
        len(events),
        self._alert_group_jid,
      )


class AlertReporter:
  """Implements `api.AlertSink`: safe to call from any thread, it only enqueues."""

  def __init__(
    self,
    batcher: AlertBatcher | None,
    loop: asyncio.AbstractEventLoop,
    clock: Callable[[], datetime] = local_now,
  ) -> None:
    self._batcher = batcher
    self._loop = loop
    self._clock = clock

  def report(self, level: AlertLevel, source: str, context: str, message: str) -> None:
    log.log(
      logging.WARNING if level == AlertLevel.WARNING else logging.ERROR,
      "[%s %s] %s: %s",
      source,
      level.value.upper(),
      context,
      message,
    )
    # Never turn the batcher's own failures into alerts (would loop).
    if source.lower() == "alertbatcher" or self._batcher is None:
      return
    event = AlertEvent(self._clock(), level.value.upper(), source, context, message)
    if self._on_loop_thread():
      self._batcher.enqueue(event)
    else:
      self._loop.call_soon_threadsafe(self._batcher.enqueue, event)

  def _on_loop_thread(self) -> bool:
    try:
      return asyncio.get_running_loop() is self._loop
    except RuntimeError:
      return False
