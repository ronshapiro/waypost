"""Message routing: which actions get an incoming message, and how. Port of `handleMessage`.

Steps for one group message (each is its own method below):

1. ignore non-group messages and messages with neither text nor media;
2. find the rules for the chat, and the actions that want this message (`wants_message`,
   asked BEFORE any download);
3. download the media once if some action needs it, and give each such action its own copy;
4. build an `IncomingMessage` per action and either buffer it (`Batching.BUFFERED`) or run the
   action right away.

The core deletes the temp media files after the action's `handle` returns.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from waypost.api import (
  Action,
  ActionContext,
  AlertLevel,
  AlertSink,
  Batching,
  IncomingMessage,
  IncomingReaction,
  MediaAttachment,
  MessagePreview,
  split_jid,
  to_non_agent_device,
)
from waypost.batching import BatchKey, MessageBatcher, delete_media_file
from waypost.config import Rule
from waypost.groupcache import GroupCacheStore, GroupRecord
from waypost.messagestore import MessageStore
from waypost.tasks import TaskTracker
from waypost.whatsapp.accounts import PRIMARY_ACCOUNT, normalize_account_name
from waypost.whatsapp.backend import (
  GroupNameChange,
  JoinedGroupInfo,
  RawMessage,
  WhatsAppBackend,
  WhatsAppDownloadError,
)
from waypost.whatsapp.contacts import ContactResolver
from waypost.whatsapp.media import download_to_temp_file, prepare_action_media_paths
from waypost.whatsapp.message import (
  ExtractedMessage,
  ExtractedReaction,
  extract,
  extract_reaction,
)

log = logging.getLogger(__name__)

_EVENT_DRAIN = timedelta(seconds=5)


@dataclass(frozen=True)
class _Delivery:
  """One action that will receive the current message."""

  rule: Rule
  action: Action


class MessageRouter:
  def __init__(
    self,
    *,
    rules: list[Rule],
    backend: WhatsAppBackend,
    contacts: ContactResolver,
    context_for: Callable[[Action], ActionContext],
    alerts: AlertSink,
    tracker: TaskTracker,
    buffer_window: timedelta,
    group_cache: GroupCacheStore | None = None,
    message_store: MessageStore | None = None,
    sender_resolver: Callable[[str, str], Awaitable[str]] | None = None,
    backends: Mapping[str, WhatsAppBackend] | None = None,
    clock: Callable[[], datetime],
    mark_as_read: bool = False,
  ) -> None:
    self._rules = rules
    self._backend = backend
    self._contacts = contacts
    self._account_backends: dict[str, tuple[WhatsAppBackend, ContactResolver]] = {}
    if backends is not None:
      for account_name, account_backend in backends.items():
        normalized = normalize_account_name(account_name)
        if normalized == PRIMARY_ACCOUNT and account_backend is backend:
          self._account_backends[normalized] = (backend, contacts)
        else:
          self._account_backends[normalized] = (account_backend, ContactResolver(account_backend))
    self._context_for = context_for
    self._alerts = alerts
    self._tracker = tracker
    self._group_cache = group_cache
    self._message_store = message_store
    self._sender_resolver = sender_resolver
    self._clock = clock
    self._mark_as_read = mark_as_read
    self._batcher = MessageBatcher(buffer_window, self._dispatch_batch, tracker)
    self._group_names: dict[str, str] = {}
    self._chat_locks: dict[tuple[str, str], asyncio.Lock] = {}
    self._active_events: set[asyncio.Task[object]] = set()
    self._shutting_down = False

  # --- entry points called by the backend -------------------------------------------------

  def _account_context(self, account_name: str) -> tuple[str, WhatsAppBackend, ContactResolver]:
    normalized = normalize_account_name(account_name)
    pair = self._account_backends.get(normalized)
    if pair is not None:
      return normalized, pair[0], pair[1]
    return normalized, self._backend, self._contacts

  async def handle_message(self, raw: RawMessage, account_name: str = PRIMARY_ACCOUNT) -> None:
    """Never raises: neonize would swallow the exception silently (plan §7)."""
    if self._shutting_down:
      return
    task = asyncio.current_task()
    if task is not None:
      self._active_events.add(task)
    normalized_account, backend, contacts = self._account_context(account_name)
    lock = self._chat_locks.setdefault((normalized_account, raw.chat_jid), asyncio.Lock())
    try:
      async with lock:
        await self._route(raw, normalized_account, backend, contacts)
    except Exception as error:
      log.exception("[Handler Error] Failed to process message %s", raw.id)
      self._alerts.report(AlertLevel.ERROR, "Handler", raw.chat_jid, f"routing failed: {error}")
    finally:
      if task is not None:
        self._active_events.discard(task)

  async def handle_group_info(self, change: GroupNameChange) -> None:
    if change.new_name:
      self._group_names[change.jid] = change.new_name
      if self._group_cache is not None:
        await self._group_cache.update_group_name(change.jid, change.new_name, self._clock())
    if change.deleted:
      self._group_names.pop(change.jid, None)
      if self._group_cache is not None:
        await self._group_cache.remove_group(change.jid)

  async def handle_joined_group(self, joined: JoinedGroupInfo) -> None:
    if joined.name:
      self._group_names[joined.jid] = joined.name
    if self._group_cache is not None:
      record = GroupRecord(jid=joined.jid, name=joined.name, is_parent=joined.is_parent)
      await self._group_cache.add_or_update_group(record, self._clock())

  # --- routing ---------------------------------------------------------------------------

  async def _route(
    self,
    raw: RawMessage,
    account_name: str,
    backend: WhatsAppBackend,
    contacts: ContactResolver,
  ) -> None:
    if not raw.is_group:
      return
    chat_jid = to_non_agent_device(raw.chat_jid)
    matched_rules = [
      rule
      for rule in self._rules
      if normalize_account_name(rule.whatsapp_account) == account_name
      and self._rule_matches_chat(rule, chat_jid)
    ]
    if not matched_rules:
      return

    reaction = extract_reaction(raw.content)
    if reaction is not None:
      await self._record_reaction(raw, chat_jid, reaction)
      await self._deliver_reaction(raw, matched_rules, backend, contacts, reaction)
      return

    extracted = extract(raw.content)
    if not extracted.text.strip() and not extracted.has_media:
      return

    await self._record_message(raw, chat_jid, extracted.text)

    group_name = await self._group_name(raw.chat_jid, backend)
    deliveries = self._deliveries_for(matched_rules, chat_jid, extracted, group_name)
    if not deliveries:
      return

    buffered_keys = [
      BatchKey(raw.chat_jid, item.rule.group_jid, item.action)
      for item in deliveries
      if item.action.batching is Batching.BUFFERED
    ]
    with self._batcher.hold_keys(buffered_keys):
      media_path, download_error = await self._download_if_needed(
        extracted, deliveries, group_name, backend
      )
      sender_name = await contacts.sender_name(raw.sender_jid, raw.push_name, raw.sender_alt_jid)
      sender_phone = await contacts.sender_phone(raw.sender_jid, raw.sender_alt_jid)
      needs_media = [self._needs_media(item.action, extracted) for item in deliveries]
      media_paths = prepare_action_media_paths(media_path, needs_media)

      for item, action_media_path in zip(deliveries, media_paths, strict=True):
        message = IncomingMessage(
          id=raw.id,
          chat_jid=raw.chat_jid,
          group_name=group_name,
          sender_jid=raw.sender_jid,
          sender_name=sender_name,
          sender_phone=sender_phone,
          timestamp=raw.timestamp,
          text=extracted.text,
          media=self._attachment(extracted, action_media_path),
          download_error=download_error,
          quoted_message_id=extracted.quoted_message_id or None,
          quoted_sender=extracted.quoted_sender or None,
          quoted_text=extracted.quoted_text or None,
          is_from_me=raw.is_from_me,
        )
        self._deliver(item, message, group_name)

    if (
      not raw.is_from_me
      and raw.id
      and any(self._should_mark_as_read(item.action) for item in deliveries)
    ):
      await self._mark_message_read(raw, account_name, backend)

  def _should_mark_as_read(self, action: Action) -> bool:
    override = action.mark_as_read()
    return self._mark_as_read if override is None else override

  async def _mark_message_read(
    self, raw: RawMessage, account_name: str, backend: WhatsAppBackend
  ) -> None:
    try:
      await backend.mark_read(raw.chat_jid, [raw.id], raw.sender_jid, self._clock())
    except Exception as error:
      log.warning(
        "[Handler Warning] Failed to mark message %s as read in %s (account %s): %s",
        raw.id,
        raw.chat_jid,
        account_name,
        error,
      )

  async def _resolve_sender(self, sender_jid: str, sender_alt_jid: str) -> str:
    if self._sender_resolver is not None:
      return await self._sender_resolver(sender_jid, sender_alt_jid)
    return await self._contacts.phone_jid(sender_jid, sender_alt_jid)

  async def _record_reaction(
    self, raw: RawMessage, chat_jid: str, reaction: ExtractedReaction
  ) -> None:
    if self._message_store is None:
      return
    sender_jid = await self._resolve_sender(raw.sender_jid, raw.sender_alt_jid)
    try:
      await self._message_store.record_reaction(
        chat_jid, reaction.target_message_id, sender_jid, reaction.emoji, raw.timestamp
      )
    except Exception as error:
      log.warning("[Reaction Warning] Failed to record reaction in group %s: %s", chat_jid, error)
    else:
      log.info(
        "[Reaction] Recorded reaction %r from %s on message %s in group %s",
        reaction.emoji,
        sender_jid,
        reaction.target_message_id,
        chat_jid,
      )

  async def _record_message(self, raw: RawMessage, chat_jid: str, text: str) -> None:
    if self._message_store is None or not raw.id:
      return
    sender_jid = await self._resolve_sender(raw.sender_jid, raw.sender_alt_jid)
    try:
      await self._message_store.record_message(chat_jid, raw.id, sender_jid, text, raw.timestamp)
    except Exception as error:
      log.warning(
        "[MessageStore Warning] Failed to record message %s in group %s: %s",
        raw.id,
        chat_jid,
        error,
      )

  @staticmethod
  def _action_matches_chat(action: Action, chat_jid: str) -> bool:
    return any(
      to_non_agent_device(jid) == chat_jid for jid in action.additional_group_jids() if jid.strip()
    )

  @classmethod
  def _rule_matches_chat(cls, rule: Rule, chat_jid: str) -> bool:
    if to_non_agent_device(rule.group_jid) == chat_jid:
      return True
    return any(cls._action_matches_chat(action, chat_jid) for action in rule.actions)

  def _deliveries_for(
    self, rules: list[Rule], chat_jid: str, extracted: ExtractedMessage, group_name: str
  ) -> list[_Delivery]:
    preview = MessagePreview(text=extracted.text, media_type=extracted.media_type)
    deliveries: list[_Delivery] = []
    for rule in rules:
      is_primary_group = to_non_agent_device(rule.group_jid) == chat_jid
      for action in rule.actions:
        if not is_primary_group and not self._action_matches_chat(action, chat_jid):
          continue
        try:
          wants = action.wants_message(preview)
        except Exception as error:
          log.exception(
            "[%s Error] wants_message failed for group %s", action.type_name, group_name
          )
          self._alerts.report(
            AlertLevel.ERROR, action.type_name, group_name, f"wants_message error: {error}"
          )
          continue
        if wants:
          deliveries.append(_Delivery(rule, action))
        else:
          log.info("[Handler] %s skipped a message in group %s", action.type_name, group_name)
    return deliveries

  @staticmethod
  def _needs_media(action: Action, extracted: ExtractedMessage) -> bool:
    return extracted.media_type is not None and action.needs_media(extracted.media_type)

  async def _download_if_needed(
    self,
    extracted: ExtractedMessage,
    deliveries: list[_Delivery],
    group_name: str,
    backend: WhatsAppBackend | None = None,
  ) -> tuple[str, str | None]:
    """Returns (temp file path or "", download error text or None)."""
    if not extracted.has_media:
      return "", None
    if not any(self._needs_media(item.action, extracted) for item in deliveries):
      log.info(
        "[Handler] Not downloading %s for group %s: no action needs it",
        extracted.media_type,
        group_name,
      )
      return "", None
    try:
      return await download_to_temp_file(backend or self._backend, extracted), None
    except WhatsAppDownloadError as error:
      log.error(
        "[Handler Error] Failed to download attached %s for group %s: %s",
        extracted.media_type,
        group_name,
        error,
      )
      return "", str(error)

  @staticmethod
  def _attachment(extracted: ExtractedMessage, path: str | None) -> MediaAttachment | None:
    """Like Go, the media type is passed on even without a file (`path` is "" then)."""
    if extracted.media_type is None:
      return None
    return MediaAttachment(
      path=path or "",
      media_type=extracted.media_type,
      mime_type=extracted.mime_type,
      file_name=extracted.file_name,
    )

  def _deliver(self, item: _Delivery, message: IncomingMessage, group_name: str) -> None:
    key = BatchKey(message.chat_jid, item.rule.group_jid, item.action)
    if item.action.batching is Batching.BUFFERED:
      self._batcher.enqueue(message, key, group_name)
    else:
      self._tracker.spawn(self._dispatch_batch(key, group_name, [message]), name="action")

  async def _dispatch_batch(
    self, key: BatchKey, group_name: str, batch: list[IncomingMessage]
  ) -> None:
    """Run the action; whatever happens, report failures and delete the temp media."""
    action = key.action
    try:
      await action.handle(self._context_for(action), batch)
    except Exception as error:
      log.exception("[%s Error] Action failed for group %s", action.type_name, group_name)
      self._alerts.report(AlertLevel.ERROR, action.type_name, group_name, str(error))
    finally:
      for message in batch:
        delete_media_file(message)

  async def _deliver_reaction(
    self,
    raw: RawMessage,
    matched_rules: list[Rule],
    backend: WhatsAppBackend,
    contacts: ContactResolver,
    reaction: ExtractedReaction,
  ) -> None:
    reaction_actions = [
      action
      for rule in matched_rules
      for action in rule.actions
      if type(action).handle_reaction is not Action.handle_reaction
    ]
    if not reaction_actions:
      return
    group_name = await self._group_name(raw.chat_jid, backend)
    sender_name = await contacts.sender_name(raw.sender_jid, raw.push_name, raw.sender_alt_jid)
    sender_phone = await contacts.sender_phone(raw.sender_jid, raw.sender_alt_jid)
    incoming_reaction = IncomingReaction(
      chat_jid=raw.chat_jid,
      group_name=group_name,
      target_message_id=reaction.target_message_id,
      sender_jid=raw.sender_jid,
      sender_name=sender_name,
      sender_phone=sender_phone,
      timestamp=raw.timestamp,
      emoji=reaction.emoji,
    )
    for action in reaction_actions:
      self._tracker.spawn(
        self._dispatch_reaction(action, group_name, incoming_reaction), name="reaction"
      )

  async def _dispatch_reaction(
    self, action: Action, group_name: str, reaction: IncomingReaction
  ) -> None:
    """Run an action's reaction handler and report failures."""
    try:
      await action.handle_reaction(self._context_for(action), reaction)
    except Exception as error:
      log.exception("[%s Error] Reaction handler failed for group %s", action.type_name, group_name)
      self._alerts.report(AlertLevel.ERROR, action.type_name, group_name, str(error))

  async def _group_name(self, chat_jid: str, backend: WhatsAppBackend | None = None) -> str:
    if chat_jid in self._group_names:
      return self._group_names[chat_jid]
    try:
      name = await (backend or self._backend).group_name(chat_jid)
    except Exception as error:
      log.warning("[Handler Warning] Could not fetch group name for %s: %s", chat_jid, error)
      name = ""
    # Like Go, remember the JID's user part when the lookup fails.
    self._group_names[chat_jid] = name or split_jid(chat_jid)[0]
    return self._group_names[chat_jid]

  # --- shutdown --------------------------------------------------------------------------

  async def drain(self, timeout: timedelta) -> bool:
    """Stop taking new events, then wait for all in-flight work. False if `timeout` passed.

    Port of `WaitForInFlight`: finish events being routed (up to 5s), dispatch whatever is
    still buffered right away, then wait for every action task.
    """
    self._shutting_down = True
    loop = asyncio.get_running_loop()
    started = loop.time()
    if self._active_events:
      drain_timeout = min(_EVENT_DRAIN.total_seconds(), timeout.total_seconds())
      await asyncio.wait(set(self._active_events), timeout=drain_timeout)
    self._batcher.close()
    elapsed_seconds = loop.time() - started
    remaining = timeout - timedelta(seconds=elapsed_seconds)
    if remaining <= timedelta(0):
      return False
    return await self._tracker.wait(remaining.total_seconds())

  def close(self) -> None:
    self._batcher.close()
