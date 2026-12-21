"""Durable queue for WhatsApp messages that could not be sent because we are shutting down.

At shutdown the accounts are disconnected first (so no new messages are received), but actions
still running may finish and want to send. `WhatsAppService` stores those sends here, and the
next startup sends them before anything else.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from waypost.api import AccountName, PluginStorage, encode_timestamp

_SCHEMA = (
  "CREATE TABLE IF NOT EXISTS whatsapp_outbox ("
  "id INTEGER PRIMARY KEY AUTOINCREMENT, "
  "account TEXT NOT NULL, jid TEXT NOT NULL, text TEXT NOT NULL, created_at TEXT NOT NULL)"
)


@dataclass(frozen=True)
class OutboxEntry:
  id: int
  account: str  # "" means the primary account
  jid: str
  text: str


class Outbox:
  def __init__(self, storage: PluginStorage) -> None:
    self._storage = storage

  async def create_schema(self) -> None:
    await self._storage.execute(_SCHEMA)

  async def add(self, account: AccountName, jid: str, text: str) -> None:
    await self._storage.execute(
      "INSERT INTO whatsapp_outbox (account, jid, text, created_at) VALUES (?, ?, ?, ?)",
      (account or "", jid, text, encode_timestamp(datetime.now(UTC))),
    )

  async def pending(self) -> list[OutboxEntry]:
    rows = await self._storage.fetch_all(
      "SELECT id, account, jid, text FROM whatsapp_outbox ORDER BY id"
    )
    return [OutboxEntry(int(r[0]), str(r[1]), str(r[2]), str(r[3])) for r in rows]  # type: ignore[arg-type]

  async def remove(self, entry_id: int) -> None:
    await self._storage.execute("DELETE FROM whatsapp_outbox WHERE id = ?", (entry_id,))
