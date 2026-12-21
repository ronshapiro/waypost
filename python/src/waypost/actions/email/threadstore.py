"""Email-thread continuity: which Gmail thread a WhatsApp chat is currently talking in.

Port of `threadstore.go`. The schema is identical to the Go service's so that its `app.db`
can be imported at cutover (`waypost import-threads`). Timestamps use the fixed-width UTC
format from `waypost.api.encode_timestamp`.
"""

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from waypost.api import PluginStorage, SqlValue, decode_timestamp, encode_timestamp

SCHEMA_STATEMENTS = (
  """
  CREATE TABLE IF NOT EXISTS email_threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_jid TEXT NOT NULL,
    target_email TEXT NOT NULL DEFAULT '',
    email_message_id TEXT NOT NULL,
    email_thread_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL,
    last_active_at TIMESTAMP NOT NULL
  )
  """,
  #
  """
  CREATE INDEX IF NOT EXISTS idx_email_threads_chat_target_active
  ON email_threads (chat_jid, target_email, last_active_at)
  """,
  #
  """
  CREATE INDEX IF NOT EXISTS idx_email_threads_last_active
  ON email_threads (last_active_at)
  """,
  #
  """
  CREATE TABLE IF NOT EXISTS whatsapp_message_threads (
    whatsapp_msg_id TEXT NOT NULL,
    chat_jid TEXT NOT NULL,
    target_email TEXT NOT NULL DEFAULT '',
    thread_id INTEGER NOT NULL REFERENCES email_threads(id) ON DELETE CASCADE,
    created_at TIMESTAMP NOT NULL,
    PRIMARY KEY (whatsapp_msg_id, chat_jid, target_email)
  )
  """,
  #
  """
  CREATE INDEX IF NOT EXISTS idx_wa_msg_lookup
  ON whatsapp_message_threads (whatsapp_msg_id, chat_jid, target_email)
  """,
)

THREAD_COLUMNS = (
  "id, chat_jid, target_email, email_message_id, email_thread_id, subject, "
  "created_at, last_active_at"
)


@dataclass(frozen=True)
class ThreadRecord:
  """A tracked email thread tied to one WhatsApp chat and one recipient."""

  id: int
  chat_jid: str
  target_email: str
  email_message_id: str
  email_thread_id: str
  subject: str
  created_at: datetime
  last_active_at: datetime


@dataclass(frozen=True)
class ImportResult:
  threads: int
  message_mappings: int


def _normalize_email(target_email: str) -> str:
  return target_email.strip().lower()


def _record_from_row(row: tuple[SqlValue, ...]) -> ThreadRecord:
  identifier, chat_jid, target_email, message_id, thread_id, subject, created, active = row
  return ThreadRecord(
    id=int(identifier),  # type: ignore[arg-type]
    chat_jid=str(chat_jid),
    target_email=str(target_email),
    email_message_id=str(message_id),
    email_thread_id=str(thread_id),
    subject=str(subject),
    created_at=decode_timestamp(str(created)),
    last_active_at=decode_timestamp(str(active)),
  )


class ThreadStore:
  """CRUD over `email_threads` and `whatsapp_message_threads`."""

  def __init__(self, storage: PluginStorage) -> None:
    self._storage = storage

  async def create_schema(self) -> None:
    for statement in SCHEMA_STATEMENTS:
      await self._storage.execute(statement)

  async def get_thread_by_whatsapp_message_id(
    self, chat_jid: str, target_email: str, whatsapp_message_id: str
  ) -> ThreadRecord | None:
    """The thread a quoted WhatsApp message belongs to (valid regardless of idle time)."""
    if not whatsapp_message_id or not chat_jid:
      return None
    rows = await self._storage.fetch_all(
      f"""
      SELECT {", ".join("t." + column.strip() for column in THREAD_COLUMNS.split(","))}
      FROM email_threads t
      JOIN whatsapp_message_threads m ON t.id = m.thread_id
      WHERE m.chat_jid = ? AND m.target_email = ? AND m.whatsapp_msg_id = ?
      LIMIT 1
      """,
      (chat_jid, _normalize_email(target_email), whatsapp_message_id),
    )
    return _record_from_row(rows[0]) if rows else None

  async def get_active_thread(
    self, chat_jid: str, target_email: str, idle_window: timedelta, now: datetime
  ) -> ThreadRecord | None:
    """Most recent thread for the chat/recipient, or None if absent or idle too long."""
    if not chat_jid:
      return None
    rows = await self._storage.fetch_all(
      f"""
      SELECT {THREAD_COLUMNS} FROM email_threads
      WHERE chat_jid = ? AND target_email = ?
      ORDER BY last_active_at DESC
      LIMIT 1
      """,
      (chat_jid, _normalize_email(target_email)),
    )
    if not rows:
      return None
    record = _record_from_row(rows[0])
    if idle_window > timedelta(0) and now - record.last_active_at > idle_window:
      return None
    return record

  async def create_thread(
    self,
    chat_jid: str,
    target_email: str,
    email_message_id: str,
    email_thread_id: str,
    subject: str,
    now: datetime,
  ) -> ThreadRecord:
    normalized_email = _normalize_email(target_email)
    stamp = encode_timestamp(now)
    rows = await self._storage.fetch_all(
      """
      INSERT INTO email_threads
        (chat_jid, target_email, email_message_id, email_thread_id, subject,
         created_at, last_active_at)
      VALUES (?, ?, ?, ?, ?, ?, ?)
      RETURNING id
      """,
      (chat_jid, normalized_email, email_message_id, email_thread_id, subject, stamp, stamp),
    )
    return ThreadRecord(
      id=int(rows[0][0]),  # type: ignore[arg-type]
      chat_jid=chat_jid,
      target_email=normalized_email,
      email_message_id=email_message_id,
      email_thread_id=email_thread_id,
      subject=subject,
      created_at=decode_timestamp(stamp),
      last_active_at=decode_timestamp(stamp),
    )

  async def update_thread(
    self, thread_id: int, email_message_id: str, last_active_at: datetime
  ) -> None:
    """Bump activity; an empty `email_message_id` keeps the stored one."""
    await self._storage.execute(
      """
      UPDATE email_threads
      SET email_message_id = CASE WHEN ? != '' THEN ? ELSE email_message_id END,
          last_active_at = ?
      WHERE id = ?
      """,
      (email_message_id, email_message_id, encode_timestamp(last_active_at), thread_id),
    )

  async def add_whatsapp_message_mappings(
    self,
    thread_id: int,
    chat_jid: str,
    target_email: str,
    whatsapp_message_ids: list[str],
    now: datetime,
  ) -> None:
    """Remember which WhatsApp messages went into a thread so quoting them resumes it."""
    stamp = encode_timestamp(now)
    normalized_email = _normalize_email(target_email)
    rows: list[tuple[SqlValue, ...]] = [
      (message_id, chat_jid, normalized_email, thread_id, stamp)
      for message_id in whatsapp_message_ids
      if message_id.strip()
    ]
    if not rows:
      return
    await self._storage.execute_many(
      """
      INSERT INTO whatsapp_message_threads
        (whatsapp_msg_id, chat_jid, target_email, thread_id, created_at)
      VALUES (?, ?, ?, ?, ?)
      ON CONFLICT(whatsapp_msg_id, chat_jid, target_email)
      DO UPDATE SET thread_id = excluded.thread_id, created_at = excluded.created_at
      """,
      rows,
    )

  async def prune_old_threads(self, retention: timedelta, now: datetime) -> int:
    """Delete threads idle longer than `retention` (mappings cascade). Returns threads deleted."""
    if retention <= timedelta(0):
      return 0
    cutoff = encode_timestamp(now - retention)
    deleted = await self._storage.fetch_all(
      "DELETE FROM email_threads WHERE last_active_at < ? RETURNING id", (cutoff,)
    )
    await self._storage.execute(
      "DELETE FROM whatsapp_message_threads WHERE created_at < ?", (cutoff,)
    )
    return len(deleted)

  async def import_threads(self, source_database: Path) -> ImportResult:
    """Copy threads and mappings from the Go service's database; existing rows are kept."""
    threads, mappings = _read_source_rows(source_database)
    if threads:
      await self._storage.execute_many(
        f"INSERT INTO email_threads ({THREAD_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(id) DO NOTHING",
        threads,
      )
    if mappings:
      await self._storage.execute_many(
        """
        INSERT INTO whatsapp_message_threads
          (whatsapp_msg_id, chat_jid, target_email, thread_id, created_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(whatsapp_msg_id, chat_jid, target_email) DO NOTHING
        """,
        mappings,
      )
    return ImportResult(threads=len(threads), message_mappings=len(mappings))


def _read_source_rows(
  source_database: Path,
) -> tuple[list[tuple[SqlValue, ...]], list[tuple[SqlValue, ...]]]:
  """Read the Go database read-only, re-encoding timestamps into our fixed-width UTC form."""
  if not source_database.exists():
    raise FileNotFoundError(f"source database not found: {source_database}")
  connection = sqlite3.connect(f"file:{source_database}?mode=ro", uri=True)
  try:
    existing_tables = {
      name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    threads: list[tuple[SqlValue, ...]] = []
    mappings: list[tuple[SqlValue, ...]] = []
    if "email_threads" in existing_tables:
      threads = [
        (*row[:6], _reencode(row[6]), _reencode(row[7]))
        for row in connection.execute(f"SELECT {THREAD_COLUMNS} FROM email_threads")
      ]
    if "whatsapp_message_threads" in existing_tables:
      mappings = [
        (*row[:4], _reencode(row[4]))
        for row in connection.execute(
          "SELECT whatsapp_msg_id, chat_jid, target_email, thread_id, created_at "
          "FROM whatsapp_message_threads"
        )
      ]
  finally:
    connection.close()
  return threads, mappings


def _reencode(stored: str) -> str:
  return encode_timestamp(decode_timestamp(stored))
