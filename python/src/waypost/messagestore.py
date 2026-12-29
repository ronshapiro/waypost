"""Generic SQLite store for messages and reactions in monitored groups, with TTL pruning.

Stores incoming and outgoing messages (`chat_messages`) and reactions (`chat_reactions`) for
groups configured in `rules:`, pruning records older than `message_retention`. Actions read
this history and resolve participant identities through `waypost.api.MessageHistory`.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta

from waypost.api import (
  HIDDEN_USER_SERVER,
  AccountName,
  ChatMessageRecord,
  ChatReactionRecord,
  PluginStorage,
  SqlValue,
  decode_timestamp,
  encode_timestamp,
  extract_digits,
  is_lid,
  split_jid,
  to_non_agent_device,
)
from waypost.whatsapp.accounts import AccountRegistry, normalize_account_name

log = logging.getLogger(__name__)

SCHEMA_STATEMENTS = (
  """
  CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_jid TEXT NOT NULL,
    message_id TEXT NOT NULL,
    sender_jid TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL,
    UNIQUE(chat_jid, message_id)
  )
  """,
  """
  CREATE INDEX IF NOT EXISTS idx_chat_messages_chat_time
  ON chat_messages (chat_jid, created_at)
  """,
  """
  CREATE TABLE IF NOT EXISTS chat_reactions (
    chat_jid TEXT NOT NULL,
    target_message_id TEXT NOT NULL,
    sender_jid TEXT NOT NULL,
    emoji TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL,
    PRIMARY KEY (chat_jid, target_message_id, sender_jid)
  )
  """,
  """
  CREATE INDEX IF NOT EXISTS idx_chat_reactions_chat_target
  ON chat_reactions (chat_jid, target_message_id)
  """,
  """
  CREATE INDEX IF NOT EXISTS idx_chat_reactions_created_at
  ON chat_reactions (created_at)
  """,
)


def _message_from_row(row: tuple[SqlValue, ...]) -> ChatMessageRecord:
  chat_jid, message_id, sender_jid, text, created_at = row
  return ChatMessageRecord(
    chat_jid=str(chat_jid),
    message_id=str(message_id),
    sender_jid=str(sender_jid),
    text=str(text),
    created_at=decode_timestamp(str(created_at)),
  )


def _reaction_from_row(row: tuple[SqlValue, ...]) -> ChatReactionRecord:
  chat_jid, target_message_id, sender_jid, emoji, created_at = row
  return ChatReactionRecord(
    chat_jid=str(chat_jid),
    target_message_id=str(target_message_id),
    sender_jid=str(sender_jid),
    emoji=str(emoji),
    created_at=decode_timestamp(str(created_at)),
  )


def sender_matches(candidate_sender: str, identifiers: Sequence[str]) -> bool:
  """True when `candidate_sender` matches any identifier by JID, user part, or phone digits."""
  if not identifiers:
    return True
  clean_candidate = to_non_agent_device(candidate_sender).strip()
  if not clean_candidate:
    return False
  candidate_user = split_jid(clean_candidate)[0] or clean_candidate
  candidate_digits = extract_digits(candidate_user)
  candidate_has_server = "@" in clean_candidate
  candidate_server = split_jid(clean_candidate)[1] if candidate_has_server else ""

  for identifier in identifiers:
    clean_identifier = to_non_agent_device(identifier).strip()
    if not clean_identifier:
      continue
    if clean_candidate.casefold() == clean_identifier.casefold():
      return True
    identifier_has_server = "@" in clean_identifier
    if candidate_has_server and identifier_has_server:
      if candidate_server != split_jid(clean_identifier)[1]:
        continue
    identifier_user = split_jid(clean_identifier)[0] or clean_identifier
    if candidate_user.casefold() == identifier_user.casefold():
      return True
    identifier_digits = extract_digits(identifier_user)
    if candidate_digits and identifier_digits and candidate_digits == identifier_digits:
      return True
  return False


class MessageStore:
  """CRUD and TTL pruning over `chat_messages` and `chat_reactions`."""

  def __init__(self, storage: PluginStorage) -> None:
    self._storage = storage

  async def create_schema(self) -> None:
    for statement in SCHEMA_STATEMENTS:
      await self._storage.execute(statement)

  async def record_message(
    self,
    chat_jid: str,
    message_id: str,
    sender_jid: str,
    text: str,
    created_at: datetime,
  ) -> None:
    clean_chat = to_non_agent_device(chat_jid)
    clean_sender = to_non_agent_device(sender_jid)
    await self._storage.execute(
      """
      INSERT INTO chat_messages (chat_jid, message_id, sender_jid, text, created_at)
      VALUES (?, ?, ?, ?, ?)
      ON CONFLICT(chat_jid, message_id) DO UPDATE SET
        sender_jid = CASE
          WHEN excluded.sender_jid != '' AND excluded.sender_jid NOT LIKE '%@lid'
            THEN excluded.sender_jid
          WHEN chat_messages.sender_jid = ''
            THEN excluded.sender_jid
          ELSE chat_messages.sender_jid
        END,
        text = excluded.text,
        created_at = excluded.created_at
      """,
      (clean_chat, message_id, clean_sender, text, encode_timestamp(created_at)),
    )

  async def record_reaction(
    self,
    chat_jid: str,
    target_message_id: str,
    sender_jid: str,
    emoji: str,
    created_at: datetime,
  ) -> None:
    clean_chat = to_non_agent_device(chat_jid)
    clean_sender = to_non_agent_device(sender_jid)
    await self._storage.execute(
      """
      INSERT INTO chat_reactions (chat_jid, target_message_id, sender_jid, emoji, created_at)
      VALUES (?, ?, ?, ?, ?)
      ON CONFLICT(chat_jid, target_message_id, sender_jid) DO UPDATE SET
        emoji = excluded.emoji,
        created_at = excluded.created_at
      """,
      (clean_chat, target_message_id, clean_sender, emoji, encode_timestamp(created_at)),
    )

  async def get_latest_message_from_senders(
    self, chat_jid: str, sender_identifiers: Sequence[str], since: datetime
  ) -> ChatMessageRecord | None:
    rows = await self._storage.fetch_all(
      """
      SELECT chat_jid, message_id, sender_jid, text, created_at
      FROM chat_messages
      WHERE chat_jid = ? AND created_at >= ?
      ORDER BY created_at DESC, id DESC
      """,
      (to_non_agent_device(chat_jid), encode_timestamp(since)),
    )
    for row in rows:
      record = _message_from_row(row)
      if sender_matches(record.sender_jid, sender_identifiers):
        return record
    return None

  async def get_messages_since(self, chat_jid: str, since: datetime) -> list[ChatMessageRecord]:
    rows = await self._storage.fetch_all(
      """
      SELECT chat_jid, message_id, sender_jid, text, created_at
      FROM chat_messages
      WHERE chat_jid = ? AND created_at >= ?
      ORDER BY created_at ASC, id ASC
      """,
      (to_non_agent_device(chat_jid), encode_timestamp(since)),
    )
    return [_message_from_row(row) for row in rows]

  async def get_reactions_for_message(
    self, chat_jid: str, target_message_id: str
  ) -> list[ChatReactionRecord]:
    rows = await self._storage.fetch_all(
      """
      SELECT chat_jid, target_message_id, sender_jid, emoji, created_at
      FROM chat_reactions
      WHERE chat_jid = ? AND target_message_id = ?
      """,
      (to_non_agent_device(chat_jid), target_message_id),
    )
    return [_reaction_from_row(row) for row in rows]

  async def prune_old_messages(
    self,
    retention: timedelta,
    now: datetime,
    retention_by_chat: Mapping[str, timedelta] | None = None,
  ) -> int:
    """Delete messages and reactions older than `retention` (or per-chat override).

    Returns total rows deleted.
    """
    normalized_overrides: dict[str, timedelta] = {}
    if retention_by_chat:
      for chat_jid, chat_retention in retention_by_chat.items():
        clean_chat = to_non_agent_device(chat_jid)
        if not clean_chat:
          continue
        normalized_overrides[clean_chat] = chat_retention

    if not normalized_overrides:
      if retention <= timedelta(0):
        return 0
      cutoff = encode_timestamp(now - retention)
      deleted_messages = await self._storage.fetch_all(
        "DELETE FROM chat_messages WHERE created_at < ? RETURNING message_id", (cutoff,)
      )
      deleted_reactions = await self._storage.fetch_all(
        "DELETE FROM chat_reactions WHERE created_at < ? RETURNING target_message_id", (cutoff,)
      )
      return len(deleted_messages) + len(deleted_reactions)

    total_deleted = 0
    for chat_jid, chat_retention in normalized_overrides.items():
      if chat_retention <= timedelta(0):
        continue
      cutoff = encode_timestamp(now - chat_retention)
      deleted_messages = await self._storage.fetch_all(
        "DELETE FROM chat_messages WHERE chat_jid = ? AND created_at < ? RETURNING message_id",
        (chat_jid, cutoff),
      )
      deleted_reactions = await self._storage.fetch_all(
        "DELETE FROM chat_reactions WHERE chat_jid = ? AND created_at < ?"
        " RETURNING target_message_id",
        (chat_jid, cutoff),
      )
      total_deleted += len(deleted_messages) + len(deleted_reactions)

    if retention > timedelta(0):
      override_chats = tuple(normalized_overrides)
      placeholders = ", ".join("?" for _ in override_chats)
      cutoff = encode_timestamp(now - retention)
      deleted_messages = await self._storage.fetch_all(
        f"DELETE FROM chat_messages WHERE chat_jid NOT IN ({placeholders}) AND created_at < ?"
        " RETURNING message_id",
        (*override_chats, cutoff),
      )
      deleted_reactions = await self._storage.fetch_all(
        f"DELETE FROM chat_reactions WHERE chat_jid NOT IN ({placeholders}) AND created_at < ?"
        " RETURNING target_message_id",
        (*override_chats, cutoff),
      )
      total_deleted += len(deleted_messages) + len(deleted_reactions)

    return total_deleted


class MessageHistoryService:
  """Implements `api.MessageHistory` over `MessageStore` and connected WhatsApp accounts."""

  def __init__(self, store: MessageStore, accounts: AccountRegistry | None = None) -> None:
    self._store = store
    self._accounts = accounts

  async def resolve_sender_jid(self, sender_jid: str, sender_alt_jid: str = "") -> str:
    """Resolve a LID to a phone JID using alternate JID, own accounts, and backend stores."""
    clean = to_non_agent_device(sender_jid)
    if not clean or not is_lid(clean):
      return clean
    if sender_alt_jid and not is_lid(sender_alt_jid):
      return to_non_agent_device(sender_alt_jid)
    if self._accounts is None:
      return clean

    for account in self._accounts:
      try:
        own_lid = to_non_agent_device(await account.backend.own_lid())
        if own_lid == clean:
          own_jid = to_non_agent_device(await account.backend.own_jid())
          if own_jid and not is_lid(own_jid):
            return own_jid
      except Exception as error:
        log.debug("[MessageHistory] own LID lookup failed for %s: %s", account.name, error)

    for account in self._accounts:
      try:
        found = await account.backend.phone_jid_for_lid(clean)
      except Exception as error:
        log.debug("[MessageHistory] LID lookup failed on %s for %s: %s", account.name, clean, error)
        continue
      if found and not is_lid(found):
        return to_non_agent_device(found)
    return clean

  async def canonical_sender_id(self, sender_jid: str) -> str:
    """Resolve `sender_jid` to digits (when phone-based) or non-AD JID for deduplication."""
    resolved = await self.resolve_sender_jid(sender_jid)
    user, server = split_jid(resolved)
    if user and server != HIDDEN_USER_SERVER:
      digits = extract_digits(user)
      if digits:
        return digits
    if user:
      digits = extract_digits(user)
      return digits or resolved
    return resolved.strip()

  async def account_identifiers(self, account: AccountName) -> list[str]:
    """Return known identifiers (account name, JIDs, LIDs, user parts) for `account`."""
    identifiers: list[str] = []
    raw_name = (account or "").strip()
    if raw_name:
      identifiers.append(raw_name)
      identifiers.append(normalize_account_name(raw_name))

    if self._accounts is not None:
      client = self._accounts.get(account)
      if client is not None:
        own_jid = to_non_agent_device(await client.backend.own_jid())
        if own_jid:
          identifiers.append(own_jid)
          user = split_jid(own_jid)[0]
          if user:
            identifiers.append(user)
            if digits := extract_digits(user):
              identifiers.append(digits)
        own_lid = to_non_agent_device(await client.backend.own_lid())
        if own_lid:
          identifiers.append(own_lid)
          lid_user = split_jid(own_lid)[0]
          if lid_user:
            identifiers.append(lid_user)

    return list(dict.fromkeys(item for item in identifiers if item))

  async def get_latest_message_from_senders(
    self, chat_jid: str, sender_identifiers: Sequence[str], since: datetime
  ) -> ChatMessageRecord | None:
    messages = await self._store.get_messages_since(chat_jid, since)
    for record in reversed(messages):
      if sender_matches(record.sender_jid, sender_identifiers):
        return record
      if is_lid(record.sender_jid):
        resolved = await self.resolve_sender_jid(record.sender_jid)
        if resolved != record.sender_jid and sender_matches(resolved, sender_identifiers):
          return record
    return None

  async def get_messages_since(self, chat_jid: str, since: datetime) -> list[ChatMessageRecord]:
    return await self._store.get_messages_since(chat_jid, since)

  async def get_reactions_for_message(
    self, chat_jid: str, target_message_id: str
  ) -> list[ChatReactionRecord]:
    return await self._store.get_reactions_for_message(chat_jid, target_message_id)
