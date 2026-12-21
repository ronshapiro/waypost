"""Ports `threadstore_test.go` (legacy-migration test becomes the Go-database import test)."""

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from waypost.actions.email.threadstore import ThreadStore
from waypost.cli import main
from waypost.storage import SqliteStorage

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
IDLE_WINDOW = timedelta(minutes=15)
CHAT = "123456789@g.us"
TARGET = "parent@example.com"


async def open_store(path: Path) -> tuple[ThreadStore, SqliteStorage]:
  storage = SqliteStorage(path)
  store = ThreadStore(storage)
  await store.create_schema()
  return store, storage


async def test_basic_lifecycle(tmp_path: Path):
  store, storage = await open_store(tmp_path / "threads.db")
  assert await store.get_active_thread(CHAT, TARGET, IDLE_WINDOW, NOW) is None

  created = await store.create_thread(CHAT, TARGET, "gmail_msg_101", "gmail_thread_101", "S", NOW)
  assert created.id != 0
  assert created.email_message_id == "gmail_msg_101"
  assert created.target_email == TARGET
  await store.add_whatsapp_message_mappings(created.id, CHAT, TARGET, ["WA_MSG_1", "WA_MSG_2"], NOW)

  active = await store.get_active_thread(CHAT, TARGET, IDLE_WINDOW, NOW + timedelta(minutes=5))
  assert active is not None and active.id == created.id
  assert (
    await store.get_active_thread(CHAT, TARGET, IDLE_WINDOW, NOW + timedelta(minutes=20)) is None
  )

  # Quoting a message resumes the thread even after the idle window.
  quoted = await store.get_thread_by_whatsapp_message_id(CHAT, TARGET, "WA_MSG_2")
  assert quoted is not None and quoted.id == created.id

  reply_time = NOW + timedelta(minutes=10)
  await store.update_thread(created.id, "gmail_msg_102", reply_time)
  after_reply = await store.get_active_thread(
    CHAT, TARGET, IDLE_WINDOW, NOW + timedelta(minutes=20)
  )
  assert after_reply is not None and after_reply.email_message_id == "gmail_msg_102"

  # An empty message id keeps the stored one.
  await store.update_thread(created.id, "", reply_time)
  kept = await store.get_active_thread(CHAT, TARGET, IDLE_WINDOW, reply_time)
  assert kept is not None and kept.email_message_id == "gmail_msg_102"
  storage.close()


async def test_chats_are_isolated(tmp_path: Path):
  store, storage = await open_store(tmp_path / "threads.db")
  chat_a, chat_b = "a@g.us", "b@g.us"
  thread_a = await store.create_thread(chat_a, TARGET, "email_A1", "thread_A", "A", NOW)
  await store.add_whatsapp_message_mappings(thread_a.id, chat_a, TARGET, ["SAME_ID"], NOW)
  thread_b = await store.create_thread(chat_b, TARGET, "email_B1", "thread_B", "B", NOW)
  await store.add_whatsapp_message_mappings(thread_b.id, chat_b, TARGET, ["SAME_ID"], NOW)

  found_a = await store.get_thread_by_whatsapp_message_id(chat_a, TARGET, "SAME_ID")
  found_b = await store.get_thread_by_whatsapp_message_id(chat_b, TARGET, "SAME_ID")
  assert found_a is not None and found_a.id == thread_a.id
  assert found_b is not None and found_b.id == thread_b.id
  active_a = await store.get_active_thread(chat_a, TARGET, IDLE_WINDOW, NOW)
  assert active_a is not None and active_a.id == thread_a.id
  storage.close()


async def test_target_emails_are_isolated_and_normalized(tmp_path: Path):
  store, storage = await open_store(tmp_path / "threads.db")
  thread_one = await store.create_thread(CHAT, " Parent1@Example.com ", "m1", "t1", "T", NOW)
  thread_two = await store.create_thread(CHAT, "parent2@example.com", "m2", "t2", "T", NOW)
  assert thread_one.target_email == "parent1@example.com"
  await store.add_whatsapp_message_mappings(thread_one.id, CHAT, "parent1@example.com", ["W"], NOW)
  await store.add_whatsapp_message_mappings(thread_two.id, CHAT, "parent2@example.com", ["W"], NOW)

  active_one = await store.get_active_thread(CHAT, "PARENT1@example.com", IDLE_WINDOW, NOW)
  quote_two = await store.get_thread_by_whatsapp_message_id(CHAT, "parent2@example.com", "W")
  assert active_one is not None and active_one.id == thread_one.id
  assert quote_two is not None and quote_two.id == thread_two.id
  storage.close()


async def test_persists_across_restarts(tmp_path: Path):
  path = tmp_path / "threads.db"
  store, storage = await open_store(path)
  thread = await store.create_thread(CHAT, TARGET, "msg_initial", "thread_initial", "S", NOW)
  await store.add_whatsapp_message_mappings(thread.id, CHAT, TARGET, ["P1", "P2"], NOW)
  storage.close()

  reopened, reopened_storage = await open_store(path)
  active = await reopened.get_active_thread(CHAT, TARGET, IDLE_WINDOW, NOW + timedelta(minutes=2))
  quoted = await reopened.get_thread_by_whatsapp_message_id(CHAT, TARGET, "P1")
  assert active is not None and active.email_message_id == "msg_initial"
  assert quoted is not None and quoted.email_message_id == "msg_initial"
  reopened_storage.close()


async def test_concurrent_access(tmp_path: Path):
  store, storage = await open_store(tmp_path / "threads.db")

  async def worker(worker_id: int) -> None:
    chat, email, whatsapp_id = (
      f"chat_{worker_id}@g.us",
      f"user_{worker_id}@example.com",
      f"wa_{worker_id}",
    )
    thread = await store.create_thread(chat, email, f"msg_{worker_id}", "thread_id", "S", NOW)
    await store.add_whatsapp_message_mappings(thread.id, chat, email, [whatsapp_id], NOW)
    assert await store.get_active_thread(chat, email, IDLE_WINDOW, NOW) is not None
    assert await store.get_thread_by_whatsapp_message_id(chat, email, whatsapp_id) is not None

  await asyncio.gather(*(worker(worker_id) for worker_id in range(10)))
  storage.close()


async def test_prune_old_threads(tmp_path: Path):
  store, storage = await open_store(tmp_path / "threads.db")
  retention = timedelta(days=30)
  old_time, recent_time = NOW - timedelta(days=40), NOW - timedelta(days=10)
  old = await store.create_thread("c@g.us", "u@example.com", "old", "old_t", "Old", old_time)
  await store.add_whatsapp_message_mappings(old.id, "c@g.us", "u@example.com", ["old_wa"], old_time)
  recent = await store.create_thread("c@g.us", "u@example.com", "new", "new_t", "New", recent_time)
  await store.add_whatsapp_message_mappings(
    recent.id, "c@g.us", "u@example.com", ["new_wa"], recent_time
  )

  assert await store.prune_old_threads(retention, NOW) == 1
  assert await store.get_thread_by_whatsapp_message_id("c@g.us", "u@example.com", "old_wa") is None
  kept = await store.get_thread_by_whatsapp_message_id("c@g.us", "u@example.com", "new_wa")
  assert kept is not None and kept.id == recent.id
  assert await store.prune_old_threads(timedelta(0), NOW) == 0
  storage.close()


def write_go_style_database(path: Path) -> None:
  """A database as the Go service wrote it: nanosecond timestamps with a local offset."""
  connection = sqlite3.connect(path)
  connection.executescript(
    """
    CREATE TABLE email_threads (
      id INTEGER PRIMARY KEY AUTOINCREMENT, chat_jid TEXT NOT NULL,
      target_email TEXT NOT NULL DEFAULT '', email_message_id TEXT NOT NULL,
      email_thread_id TEXT NOT NULL, subject TEXT NOT NULL,
      created_at TIMESTAMP NOT NULL, last_active_at TIMESTAMP NOT NULL);
    CREATE TABLE whatsapp_message_threads (
      whatsapp_msg_id TEXT NOT NULL, chat_jid TEXT NOT NULL,
      target_email TEXT NOT NULL DEFAULT '',
      thread_id INTEGER NOT NULL REFERENCES email_threads(id) ON DELETE CASCADE,
      created_at TIMESTAMP NOT NULL,
      PRIMARY KEY (whatsapp_msg_id, chat_jid, target_email));
    INSERT INTO email_threads VALUES
      (7, 'chat1@g.us', 'to1@example.com', 'legacy_msg_1', 'legacy_thread_1', 'Subject 1',
       '2026-03-01 14:00:00.123456789+02:00', '2026-03-01 14:05:00.5+02:00');
    INSERT INTO whatsapp_message_threads VALUES
      ('wa_1', 'chat1@g.us', 'to1@example.com', 7, '2026-03-01 14:00:00.123456789+02:00');
    """
  )
  connection.commit()
  connection.close()


async def test_import_from_go_database_is_idempotent(tmp_path: Path):
  go_database = tmp_path / "go_app.db"
  write_go_style_database(go_database)
  store, storage = await open_store(tmp_path / "new" / "app.db")

  first = await store.import_threads(go_database)
  second = await store.import_threads(go_database)
  assert (first.threads, first.message_mappings) == (1, 1)
  assert (second.threads, second.message_mappings) == (1, 1)

  found = await store.get_thread_by_whatsapp_message_id("chat1@g.us", "to1@example.com", "wa_1")
  assert found is not None
  assert (found.id, found.email_thread_id, found.subject) == (7, "legacy_thread_1", "Subject 1")
  assert found.created_at == datetime(2026, 3, 1, 12, 0, 0, 123456, tzinfo=UTC)
  assert len(await storage.fetch_all("SELECT id FROM email_threads")) == 1
  storage.close()


def test_import_threads_command(tmp_path: Path, capsys):
  go_database = tmp_path / "go_app.db"
  write_go_style_database(go_database)
  config = tmp_path / "config.yaml"
  config.write_text(f'app_db_path: "{tmp_path / "out" / "app.db"}"\nrules: []\n')

  assert main(["import-threads", "--from", str(go_database), "--config", str(config)]) == 0
  assert "imported 1 thread(s) and 1 mapping(s)" in capsys.readouterr().out
  assert (
    main(["import-threads", "--from", str(tmp_path / "missing.db"), "--config", str(config)]) == 1
  )
