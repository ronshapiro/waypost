"""Sending WhatsApp text for actions and the core, with Go's retry behavior.

Implements `api.WhatsAppSender`, including the wrong-thread safety net from plan §4.4.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from typing import Any

from waypost.api import AccountName, AlertLevel, AlertSink, WrongThreadError
from waypost.outbox import Outbox
from waypost.whatsapp.accounts import AccountRegistry
from waypost.whatsapp.backend import SendResult, WhatsAppSendError

log = logging.getLogger(__name__)

_SEND_ATTEMPTS = 3
_PRE_SEND_RECONNECT_TIMEOUT = timedelta(seconds=10)
_RETRY_RECONNECT_TIMEOUT = timedelta(seconds=5)
_DEFAULT_RETRY_DELAY = timedelta(seconds=1)

_WRONG_THREAD_HINT = (
  "WhatsApp messages must be sent from the service's event loop thread. Do the blocking work "
  "in ctx.run_blocking, return its result, and send from the coroutine (see "
  "docs/python-rewrite-plan.md section 4.4). If a worker thread truly must send, use "
  "ctx.whatsapp.send_text_from_thread."
)


SentMessageCallback = Callable[[AccountName, str, str, SendResult], Awaitable[None]]


class WhatsAppService:
  def __init__(
    self,
    accounts: AccountRegistry,
    loop: asyncio.AbstractEventLoop,
    retry_delay: timedelta = _DEFAULT_RETRY_DELAY,
    alerts: AlertSink | None = None,
    outbox: Outbox | None = None,
    on_sent: SentMessageCallback | None = None,
  ) -> None:
    self._outbox = outbox
    self._alerts = alerts
    self._accounts = accounts
    self._loop = loop
    self._retry_delay = retry_delay
    self._on_sent = on_sent

  def _on_loop_thread(self) -> bool:
    try:
      return asyncio.get_running_loop() is self._loop
    except RuntimeError:
      return False

  def send_text(self, account: AccountName, jid: str, text: str) -> Awaitable[None]:
    """Plain `def` so a call from the wrong thread fails immediately, not silently."""
    if not self._on_loop_thread():
      raise self._wrong_thread(
        "send_text", f"send_text called off the service loop. {_WRONG_THREAD_HINT}"
      )
    return self._send_with_retry(
      account,
      jid,
      lambda client: client.backend.send_text(jid, text),
      outbox_text=text,
      sent_text=text,
    )

  def send_image(
    self, account: AccountName, jid: str, image: bytes, caption: str = ""
  ) -> Awaitable[None]:
    """Plain `def` so a call from the wrong thread fails immediately, not silently."""
    return self._enqueue_send(
      "send_image",
      account,
      jid,
      lambda client: client.backend.send_image(jid, image, caption),
      sent_text=caption or "[image]",
    )

  def send_video(
    self, account: AccountName, jid: str, video: bytes, caption: str = ""
  ) -> Awaitable[None]:
    """Plain `def` so a call from the wrong thread fails immediately, not silently."""
    return self._enqueue_send(
      "send_video",
      account,
      jid,
      lambda client: client.backend.send_video(jid, video, caption),
      sent_text=caption or "[video]",
    )

  def send_audio(
    self, account: AccountName, jid: str, audio: bytes, ptt: bool = False
  ) -> Awaitable[None]:
    """Plain `def` so a call from the wrong thread fails immediately, not silently."""
    return self._enqueue_send(
      "send_audio",
      account,
      jid,
      lambda client: client.backend.send_audio(jid, audio, ptt=ptt),
      sent_text="[voice]" if ptt else "[audio]",
    )

  def send_document(
    self,
    account: AccountName,
    jid: str,
    document: bytes,
    caption: str = "",
    file_name: str = "",
    mime_type: str = "",
  ) -> Awaitable[None]:
    """Plain `def` so a call from the wrong thread fails immediately, not silently."""
    return self._enqueue_send(
      "send_document",
      account,
      jid,
      lambda client: client.backend.send_document(
        jid, document, caption=caption, file_name=file_name, mime_type=mime_type
      ),
      sent_text=caption or file_name or "[document]",
    )

  def _enqueue_send(
    self,
    method: str,
    account: AccountName,
    jid: str,
    operation: Callable[[Any], Awaitable[SendResult]],
    *,
    sent_text: str,
  ) -> Awaitable[None]:
    if not self._on_loop_thread():
      raise self._wrong_thread(
        method, f"{method} called off the service loop. {_WRONG_THREAD_HINT}"
      )
    return self._send_with_retry(
      account,
      jid,
      operation,
      outbox_text=None,
      sent_text=sent_text,
    )

  def send_reaction(
    self, account: AccountName, jid: str, message_id: str, sender_jid: str, emoji: str
  ) -> Awaitable[None]:
    """Plain `def` so a call from the wrong thread fails immediately, not silently."""
    if not self._on_loop_thread():
      raise self._wrong_thread(
        "send_reaction", f"send_reaction called off the service loop. {_WRONG_THREAD_HINT}"
      )
    return self._send_with_retry(
      account,
      jid,
      lambda client: client.backend.send_reaction(jid, message_id, sender_jid, emoji),
      outbox_text=None,
      sent_text="",
      record_sent=False,
    )

  def mark_read(
    self,
    account: AccountName,
    jid: str,
    message_ids: str | Sequence[str],
    sender_jid: str,
    *,
    timestamp: datetime | None = None,
  ) -> Awaitable[None]:
    """Plain `def` so a call from the wrong thread fails immediately, not silently."""
    if not self._on_loop_thread():
      raise self._wrong_thread(
        "mark_read", f"mark_read called off the service loop. {_WRONG_THREAD_HINT}"
      )
    raw_message_ids = (message_ids,) if isinstance(message_ids, str) else message_ids
    cleaned_message_ids = tuple(
      message_id.strip() for message_id in raw_message_ids if message_id.strip()
    )
    if not cleaned_message_ids:
      return _noop()
    return self._send_with_retry(
      account,
      jid,
      lambda client: client.backend.mark_read(jid, cleaned_message_ids, sender_jid, timestamp),
      outbox_text=None,
      sent_text="",
      record_sent=False,
      operation_label="mark messages as read",
      success_message=f"Marked {len(cleaned_message_ids)} message(s) as read in {jid}",
    )

  def mark_chat_read(
    self,
    account: AccountName,
    jid: str,
    *,
    last_message_timestamp: datetime | None = None,
    last_message_id: str = "",
    last_message_sender_jid: str = "",
    last_message_from_me: bool = False,
  ) -> Awaitable[None]:
    """Plain `def` so a call from the wrong thread fails immediately, not silently."""
    if not self._on_loop_thread():
      raise self._wrong_thread(
        "mark_chat_read", f"mark_chat_read called off the service loop. {_WRONG_THREAD_HINT}"
      )
    return self._send_with_retry(
      account,
      jid,
      lambda client: client.backend.mark_chat_read(
        jid,
        last_message_timestamp=last_message_timestamp,
        last_message_id=last_message_id,
        last_message_sender_jid=last_message_sender_jid,
        last_message_from_me=last_message_from_me,
      ),
      outbox_text=None,
      sent_text="",
      record_sent=False,
      operation_label="mark chat as read",
      success_message=f"Marked chat {jid} as read",
    )

  def send_text_from_thread(
    self,
    account: AccountName,
    jid: str,
    text: str,
    timeout: timedelta = timedelta(seconds=30),
  ) -> None:
    """The sanctioned bridge for worker threads: schedule the send on the loop and wait."""
    if self._on_loop_thread():
      raise self._wrong_thread(
        "send_text_from_thread",
        "send_text_from_thread called on the event loop; it would deadlock. "
        "Use `await ctx.whatsapp.send_text(...)` instead.",
      )
    send_future = asyncio.run_coroutine_threadsafe(
      self._send_with_retry(
        account,
        jid,
        lambda client: client.backend.send_text(jid, text),
        outbox_text=text,
        sent_text=text,
      ),
      self._loop,
    )
    try:
      send_future.result(timeout.total_seconds())
    except TimeoutError:
      send_future.cancel()
      raise

  def _wrong_thread(self, method: str, message: str) -> WrongThreadError:
    """Build the error, and alert (email via the alert batcher): this is always a code bug.

    The alert is sent here, not only by whoever catches the error, so it cannot be lost if
    the caller swallows the exception. `AlertSink.report` is safe from any thread.
    """
    if self._alerts is not None:
      self._alerts.report(AlertLevel.ERROR, "WrongThread", method, message)
    return WrongThreadError(message)

  async def _send_with_retry(
    self,
    account: AccountName,
    jid: str,
    send_fn: Callable[[Any], Awaitable[SendResult | None]],
    *,
    outbox_text: str | None,
    sent_text: str,
    record_sent: bool = True,
    operation_label: str = "send message",
    success_message: str | None = None,
  ) -> None:
    client = self._accounts.get(account)
    if client is None:
      raise WhatsAppSendError(f"account {account or 'primary'!r} sender not found")

    async def add_to_outbox(*, extra_text: str = "") -> bool:
      if client.closed and self._outbox is not None and outbox_text is not None:
        # Shutting down: the account is disconnected for good. Keep the message for next start.
        await self._outbox.add(account, jid, outbox_text)
        log.warning(
          "[%s Warning] Account closed%s; queued message to %s for next startup",
          client.name,
          extra_text,
          jid,
        )
        return True
      return False

    if await add_to_outbox():
      # Shutting down: the account is disconnected for good. Keep the message for next start.
      return

    try:
      await client.ensure_connected(_PRE_SEND_RECONNECT_TIMEOUT)
    except ConnectionError as error:
      log.warning(
        "[%s Warning] ensure_connected failed before %s: %s", client.name, operation_label, error
      )
      if await add_to_outbox(extra_text=" before send"):
        return
    if not await client.backend.is_connected():
      if await add_to_outbox():
        return
      raise WhatsAppSendError(f"account {client.name!r} client is not connected")

    last_error: WhatsAppSendError | None = None
    for attempt in range(1, _SEND_ATTEMPTS + 1):
      try:
        result = await send_fn(client)
      except WhatsAppSendError as error:
        last_error = error
        if await add_to_outbox(extra_text=f" during send attempt {attempt}"):
          return
        log.warning(
          "[WhatsApp Message Warning] %s attempt %d failed: %s", operation_label, attempt, error
        )
        if "not connected" in str(error):
          try:
            await client.ensure_connected(_RETRY_RECONNECT_TIMEOUT)
          except ConnectionError:
            pass
        if attempt < _SEND_ATTEMPTS:
          await asyncio.sleep(self._retry_delay.total_seconds())
      else:
        log.info(
          "[WhatsApp Message Success] %s via account %s",
          success_message or f"Sent message to {jid}",
          client.name,
        )
        if record_sent and self._on_sent is not None and result is not None:
          try:
            await self._on_sent(account, jid, sent_text, result)
          except Exception:
            log.exception("[WhatsApp Message Warning] Failed to record sent message to %s", jid)
        return
    if await add_to_outbox(extra_text=" after send attempts"):
      return
    raise WhatsAppSendError(
      f"failed to {operation_label} after {_SEND_ATTEMPTS} attempts: {last_error}"
    )


async def _noop() -> None:
  return None
