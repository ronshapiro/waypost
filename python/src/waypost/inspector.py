"""`waypost inspect`: print a card for every incoming message. Port of `cmd/inspector`.

Handy for finding a chat's JID: post something in the chat and read it off the card.
It connects with the account's own session, so it refuses to run while the service is
running on that session (WhatsApp would keep kicking one of the two connections off).
"""

from __future__ import annotations

import asyncio
import signal
from datetime import datetime

from waypost.api import split_jid
from waypost.whatsapp.backend import BackendListener, RawMessage, WhatsAppBackend
from waypost.whatsapp.message import extract_summary
from waypost.whatsapp.standalone import connect_existing_session

_CARD_WIDTH = 78
_PREVIEW_LENGTH = 200
_FIELD_WIDTH = 59


def truncate_field(value: str, max_length: int) -> str:
  if len(value) <= max_length:
    return value
  return value[: max_length - 3] + "..."


def wrap_text(text: str, width: int) -> list[str]:
  """Hard-wrap at exactly `width` characters (no word breaking), as the Go tool did."""
  width = width if width > 0 else 70
  return [text[start : start + width] for start in range(0, len(text), width)] or [""]


def _rfc3339(timestamp: datetime) -> str:
  text = timestamp.astimezone().isoformat(timespec="seconds")
  return text.removesuffix("+00:00") + "Z" if text.endswith("+00:00") else text


def format_message_card(message: RawMessage, chat_name: str) -> str:
  preview = extract_summary(message.content)
  if len(preview) > _PREVIEW_LENGTH:
    preview = preview[: _PREVIEW_LENGTH - 3] + "..."
  preview = preview.replace("\n", " ")
  chat_type = "GROUP CHAT" if message.is_group else "DIRECT CHAT"
  separator = "+" + "-" * (_CARD_WIDTH - 2) + "+"

  def row(label: str, value: str) -> str:
    return f"| {label:<12} : {truncate_field(value, _FIELD_WIDTH):<{_FIELD_WIDTH}} |"

  lines = [
    "",
    separator,
    f"| {'INCOMING ' + chat_type:<74} |",
    separator,
    row("Chat JID", message.chat_jid),
    row("Chat Name", chat_name),
    row("Sender JID", message.sender_jid),
    row("Time", _rfc3339(message.timestamp)),
    separator,
    f"| {'Text Preview (first 200 chars):':<74} |",
  ]
  lines += [f"| {line:<74} |" for line in wrap_text(preview, _CARD_WIDTH - 4)]
  lines += [separator, ""]
  return "\n".join(lines)


async def resolve_chat_name(backend: WhatsAppBackend, message: RawMessage) -> str:
  user, _ = split_jid(message.chat_jid)
  if message.is_group:
    try:
      name = await backend.group_name(message.chat_jid)
    except Exception:
      name = ""
    return name or user
  return user or message.chat_jid


async def run_inspector(db_path: str, account_name: str, device_name: str) -> None:
  """Print message cards until SIGINT/SIGTERM. Raises `StandaloneConnectError`."""
  backend_holder: list[WhatsAppBackend] = []

  async def on_message(message: RawMessage) -> None:
    chat_name = await resolve_chat_name(backend_holder[0], message) if backend_holder else ""
    print(format_message_card(message, chat_name), flush=True)

  print("[Inspector] Starting WhatsApp Message & JID Inspector...")
  backend = await connect_existing_session(
    db_path, account_name, device_name, BackendListener(on_message=on_message)
  )
  backend_holder.append(backend)
  print("[Inspector] Connected! Listening for incoming messages to inspect JIDs...")

  stop = asyncio.Event()
  loop = asyncio.get_running_loop()
  for received in (signal.SIGINT, signal.SIGTERM):
    loop.add_signal_handler(received, stop.set)
  try:
    await stop.wait()
  finally:
    print("[Inspector] Shutting down inspector...")
    await backend.stop()
