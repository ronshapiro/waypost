"""SQLite access for the core and for actions (through `ActionContext.storage`).

One connection per database file, guarded by a lock and run on worker threads so the event
loop never blocks on disk. WAL and a 5s busy timeout let the Go service's old file and this
one coexist, matching the Go connection string (`_journal_mode=WAL&_busy_timeout=5000`).
"""

import asyncio
import sqlite3
import threading
from pathlib import Path

from waypost.api import SqlValue

BUSY_TIMEOUT_MILLISECONDS = 5000


class SqliteStorage:
  """Implements `waypost.api.PluginStorage` over a single sqlite3 connection."""

  def __init__(self, database_path: str | Path) -> None:
    path = Path(database_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # isolation_level=None: we issue BEGIN/COMMIT ourselves in execute_many.
    self._connection = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    self._lock = threading.Lock()
    self._connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MILLISECONDS}")
    self._connection.execute("PRAGMA journal_mode = WAL")
    self._connection.execute("PRAGMA foreign_keys = ON")

  async def execute(self, sql: str, parameters: tuple[SqlValue, ...] = ()) -> None:
    await asyncio.to_thread(self._execute_blocking, sql, parameters)

  async def execute_many(self, sql: str, parameter_rows: list[tuple[SqlValue, ...]]) -> None:
    await asyncio.to_thread(self._execute_many_blocking, sql, parameter_rows)

  async def fetch_all(
    self, sql: str, parameters: tuple[SqlValue, ...] = ()
  ) -> list[tuple[SqlValue, ...]]:
    return await asyncio.to_thread(self._fetch_all_blocking, sql, parameters)

  def close(self) -> None:
    with self._lock:
      self._connection.close()

  def _execute_blocking(self, sql: str, parameters: tuple[SqlValue, ...]) -> None:
    with self._lock:
      self._connection.execute(sql, parameters)

  def _execute_many_blocking(self, sql: str, rows: list[tuple[SqlValue, ...]]) -> None:
    with self._lock:
      self._connection.execute("BEGIN")
      try:
        self._connection.executemany(sql, rows)
      except BaseException:
        self._connection.execute("ROLLBACK")
        raise
      self._connection.execute("COMMIT")

  def _fetch_all_blocking(
    self, sql: str, parameters: tuple[SqlValue, ...]
  ) -> list[tuple[SqlValue, ...]]:
    with self._lock:
      return self._connection.execute(sql, parameters).fetchall()
