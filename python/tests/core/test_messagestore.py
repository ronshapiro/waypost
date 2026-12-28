"""Ports `messagestore_test.go`, plus tests for `MessageHistoryService` LID/account resolution."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from fakes import FakeBackend
from waypost.messagestore import MessageHistoryService, MessageStore, sender_matches
from waypost.storage import SqliteStorage
from waypost.whatsapp.account import AccountClient
from waypost.whatsapp.accounts import AccountRegistry

NOW = datetime(2026, 11, 3, 11, 30, tzinfo=UTC)
CHAT = "123456789@g.us"


async def open_store(path: Path) -> tuple[MessageStore, SqliteStorage]:
  storage = SqliteStorage(path)
  store = MessageStore(storage)
  await store.create_schema()
  return store, storage


async def test_sqlite_message_store_lifecycle(tmp_path: Path):
  store, storage = await open_store(tmp_path / "messages.db")
  try:
    await store.record_message(CHAT, "msg_1", "111@s.whatsapp.net", "Daily prompt message", NOW)
    await store.record_message(
      CHAT, "msg_2", "222@s.whatsapp.net", "I will be there 👍", NOW + timedelta(minutes=5)
    )
    await store.record_message(
      CHAT, "msg_3", "333@s.whatsapp.net", "No emoji here", NOW + timedelta(minutes=10)
    )

    prompt = await store.get_latest_message_from_senders(
      CHAT, ["secondary", "111"], NOW - timedelta(minutes=1)
    )
    assert prompt is not None
    assert prompt.message_id == "msg_1"

    messages = await store.get_messages_since(CHAT, NOW)
    assert [message.message_id for message in messages] == ["msg_1", "msg_2", "msg_3"]

    await store.record_reaction(
      CHAT, "msg_1", "222@s.whatsapp.net", "👍", NOW + timedelta(minutes=1)
    )
    await store.record_reaction(
      CHAT, "msg_1", "444@s.whatsapp.net", "❤️", NOW + timedelta(minutes=2)
    )
    # Removing a reaction updates the existing row with an empty emoji string.
    await store.record_reaction(CHAT, "msg_1", "444@s.whatsapp.net", "", NOW + timedelta(minutes=3))

    reactions = await store.get_reactions_for_message(CHAT, "msg_1")
    assert len(reactions) == 2
    by_sender = {reaction.sender_jid: reaction.emoji for reaction in reactions}
    assert by_sender == {
      "222@s.whatsapp.net": "👍",
      "444@s.whatsapp.net": "",
    }

    pruned = await store.prune_old_messages(timedelta(hours=2), NOW + timedelta(hours=3))
    assert pruned == 5
    assert await store.get_messages_since(CHAT, NOW - timedelta(hours=1)) == []
    assert await store.get_reactions_for_message(CHAT, "msg_1") == []
  finally:
    storage.close()


async def test_record_message_preserves_phone_jid_over_unresolved_lid(tmp_path: Path):
  store, storage = await open_store(tmp_path / "messages.db")
  try:
    await store.record_message(CHAT, "msg_1", "111:2@s.whatsapp.net", "Prompt", NOW)
    await store.record_message(CHAT, "msg_1", "555@lid", "Prompt", NOW)

    messages = await store.get_messages_since(CHAT, NOW)
    assert len(messages) == 1
    assert messages[0].sender_jid == "111@s.whatsapp.net"
  finally:
    storage.close()


async def test_prune_disabled_for_non_positive_retention(tmp_path: Path):
  store, storage = await open_store(tmp_path / "messages.db")
  try:
    await store.record_message(CHAT, "msg_1", "222@s.whatsapp.net", "Hi", NOW)
    assert await store.prune_old_messages(timedelta(0), NOW + timedelta(days=10)) == 0
    assert len(await store.get_messages_since(CHAT, NOW)) == 1
  finally:
    storage.close()


async def test_prune_old_messages_respects_per_chat_overrides(tmp_path: Path):
  store, storage = await open_store(tmp_path / "messages.db")
  short_chat = "short@g.us"
  long_chat = "long@g.us"
  default_chat = "default@g.us"
  try:
    for chat in (short_chat, long_chat, default_chat):
      await store.record_message(chat, "m1", "222@s.whatsapp.net", "Old", NOW)
      await store.record_reaction(chat, "m1", "333@s.whatsapp.net", "👍", NOW)

    # 3 hours later: short (1h) and default (2h) are pruned; long (5h) is kept.
    pruned = await store.prune_old_messages(
      timedelta(hours=2),
      NOW + timedelta(hours=3),
      retention_by_chat={
        short_chat: timedelta(hours=1),
        long_chat: timedelta(hours=5),
      },
    )
    assert pruned == 4
    assert await store.get_messages_since(short_chat, NOW) == []
    assert await store.get_reactions_for_message(short_chat, "m1") == []
    assert await store.get_messages_since(default_chat, NOW) == []
    assert await store.get_reactions_for_message(default_chat, "m1") == []
    assert len(await store.get_messages_since(long_chat, NOW)) == 1
    assert len(await store.get_reactions_for_message(long_chat, "m1")) == 1
  finally:
    storage.close()


def test_sender_matches():
  assert sender_matches("111:3@s.whatsapp.net", ["111@s.whatsapp.net"])
  assert sender_matches("111@s.whatsapp.net", ["111"])
  assert sender_matches("secondary", ["secondary"])
  assert not sender_matches("123@lid", ["123@s.whatsapp.net"])
  assert not sender_matches("222@s.whatsapp.net", ["111"])


async def test_message_history_service_resolves_lids_and_accounts(tmp_path: Path):
  store, storage = await open_store(tmp_path / "messages.db")
  try:
    primary_backend = FakeBackend(
      jid="999:1@s.whatsapp.net",
      lid_to_phone={"666@lid": "222@s.whatsapp.net"},
    )
    secondary_backend = FakeBackend(
      jid="111:2@s.whatsapp.net",
      lid="555@lid",
      lid_to_phone={"777@lid": "333@s.whatsapp.net"},
    )
    accounts = AccountRegistry()
    accounts.register("Primary", AccountClient("Primary", primary_backend))
    accounts.register("secondary", AccountClient("secondary", secondary_backend))

    history = MessageHistoryService(store, accounts)

    assert await history.resolve_sender_jid("666@lid") == "222@s.whatsapp.net"
    assert await history.resolve_sender_jid("777@lid") == "333@s.whatsapp.net"
    assert await history.resolve_sender_jid("555@lid") == "111@s.whatsapp.net"
    assert await history.canonical_sender_id("666@lid") == "222"
    assert await history.canonical_sender_id("888@lid") == "888"

    identifiers = await history.account_identifiers("secondary")
    assert "secondary" in identifiers
    assert "111@s.whatsapp.net" in identifiers
    assert "111" in identifiers
    assert "555@lid" in identifiers

    # Message stored with an unresolved LID still matches via secondary account's own LID/PN map.
    await store.record_message(CHAT, "prompt_1", "555@lid", "Prompt", NOW)
    found = await history.get_latest_message_from_senders(CHAT, ["111"], NOW)
    assert found is not None and found.message_id == "prompt_1"
  finally:
    storage.close()
