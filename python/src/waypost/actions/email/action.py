"""The `email` action: forward a batch of WhatsApp messages as one email.

Port of `dispatchEmailBatch` and the subject helpers around it in `handler.go`. For each batch:

1. find the email thread to continue: the thread of a quoted message, else the chat's thread
   if it was active within `idle_window`, else none (a new thread);
2. render the batch as HTML (images inline as base64, other media as attachments);
3. reply in the thread, or send a new email. A failed reply falls back to a new email;
4. remember the thread and which WhatsApp messages went into it.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import ClassVar

from waypost.actions.email.config import EmailConfig
from waypost.actions.email.render import render_bundle_to_html
from waypost.actions.email.subject import (
  build_agy_batch_subject_prompt,
  build_email_subject,
  clean_subject_line,
  select_primary_message_for_subject,
)
from waypost.actions.email.subject_comparison import read_message_images, run_subject_comparison
from waypost.actions.email.threadstore import ThreadRecord, ThreadStore
from waypost.api import (
  Action,
  ActionContext,
  AgyError,
  AlertLevel,
  AppConfigView,
  Batching,
  GogError,
  IncomingMessage,
  MediaType,
  RuleInfo,
  is_valid_email_address,
)

AGY_SUBJECT_TIMEOUT = timedelta(minutes=4)
AGY_SUBJECT_EFFORT = "medium"
_MAX_ALERT_DETAILS = 500

# One lock per (chat, recipient): two batches for the same thread must not both start one.
_thread_locks: dict[tuple[str, str], asyncio.Lock] = {}
# Keep strong references to background subject comparison tasks until they finish.
_comparison_tasks: set[asyncio.Task[None]] = set()


class EmailAction(Action):
  type_name = "email"
  Config = EmailConfig
  batching: ClassVar[Batching] = Batching.BUFFERED

  config: EmailConfig

  def __init__(self, config: EmailConfig, rule: RuleInfo) -> None:
    super().__init__(config, rule)
    self._schema_ready = False

  def validate(self, app: AppConfigView) -> list[str]:
    errors: list[str] = []
    if self.config.no_prefix and self.config.prefix.strip():
      errors.append("cannot specify both 'prefix' and 'no_prefix: true'")
    if not self.config.target.strip():
      errors.append("action 'email' requires 'target'")
    elif not is_valid_email_address(self.config.target):
      errors.append(f"invalid target {self.config.target!r}")
    if self.config.bcc.strip() and not is_valid_email_address(self.config.bcc):
      errors.append(f"invalid bcc {self.config.bcc!r}")
    if self.config.google_account and not is_valid_email_address(self.config.google_account):
      errors.append(f"invalid google_account {self.config.google_account!r}")
    return errors

  def needs_media(self, media_type: MediaType) -> bool:
    return True

  def batch_key(self) -> str:
    return self.config.target

  # --- handling ----------------------------------------------------------------------------

  async def handle(self, ctx: ActionContext, messages: list[IncomingMessage]) -> None:
    if not messages:
      return
    chat_jid = messages[0].chat_jid
    group_name = messages[0].group_name
    target_email = self.config.target.strip().lower()
    store = await self._thread_store(ctx)

    async with _thread_locks.setdefault((chat_jid, target_email), asyncio.Lock()):
      thread = await self._find_thread(ctx, store, chat_jid, target_email, messages)
      html_body, attachments = await ctx.run_blocking(render_bundle_to_html, messages)
      if thread is not None and thread.email_message_id:
        await self._reply(ctx, store, thread, messages, html_body, attachments)
      else:
        await self._send_new(ctx, store, chat_jid, group_name, messages, html_body, attachments)

  async def _find_thread(
    self,
    ctx: ActionContext,
    store: ThreadStore,
    chat_jid: str,
    target_email: str,
    messages: list[IncomingMessage],
  ) -> ThreadRecord | None:
    """Thread continuity: an explicit quote first, then the chat's recently active thread."""
    for message in messages:
      if not message.quoted_message_id:
        continue
      thread = await store.get_thread_by_whatsapp_message_id(
        chat_jid, target_email, message.quoted_message_id
      )
      if thread is not None:
        ctx.log.info(
          "[Handler Threading] Found matching thread %d (parent msg %s) via quote ID %s",
          thread.id,
          thread.email_message_id,
          message.quoted_message_id,
        )
        return thread

    idle_window = ctx.defaults.idle_window
    thread = await store.get_active_thread(chat_jid, target_email, idle_window, ctx.now())
    if thread is not None:
      ctx.log.info(
        "[Handler Threading] Found active thread %d (parent msg %s) within idle window %s",
        thread.id,
        thread.email_message_id,
        idle_window,
      )
    return thread

  async def _reply(
    self,
    ctx: ActionContext,
    store: ThreadStore,
    thread: ThreadRecord,
    messages: list[IncomingMessage],
    html_body: str,
    attachments: list[str],
  ) -> None:
    ctx.log.info(
      "[Email] Sending reply to thread %s for group %s (To: %s)",
      thread.email_message_id,
      messages[0].group_name,
      self.config.target,
    )
    try:
      result = await ctx.gog.gmail_reply(
        account=self.config.google_account,
        parent_message_id=thread.email_message_id,
        to=self.config.target,
        html_body=html_body,
        attachments=attachments,
        bcc=self.config.bcc,
      )
    except GogError as error:
      ctx.log.warning(
        "[Email Error] Failed to send reply email via gog: %s. Falling back to new email thread.",
        error,
      )
      await self._send_new(
        ctx, store, thread.chat_jid, messages[0].group_name, messages, html_body, attachments,
        is_fallback=True,
      )  # fmt: skip
      return

    ctx.log.info(
      "[Email Success] Reply sent to thread %s (New Msg ID: %s, Thread ID: %s)",
      thread.email_message_id,
      result.message_id,
      result.thread_id,
    )
    now = ctx.now()
    await store.update_thread(thread.id, result.message_id, now)
    await store.add_whatsapp_message_mappings(
      thread.id, thread.chat_jid, thread.target_email, _message_ids(messages), now
    )

  async def _send_new(
    self,
    ctx: ActionContext,
    store: ThreadStore,
    chat_jid: str,
    group_name: str,
    messages: list[IncomingMessage],
    html_body: str,
    attachments: list[str],
    *,
    is_fallback: bool = False,
  ) -> None:
    subject = await self.determine_subject(ctx, group_name, messages)
    if not is_fallback:
      ctx.log.info(
        "[Email] Sending new email thread to %s with subject: %r", self.config.target, subject
      )
    try:
      result = await ctx.gog.gmail_send(
        account=self.config.google_account,
        to=self.config.target,
        subject=subject,
        html_body=html_body,
        attachments=attachments,
        bcc=self.config.bcc,
      )
    except GogError as error:
      what = (
        "Fallback send email to {} also failed" if is_fallback else "Failed to send email to {}"
      )
      message = f"{what.format(self.config.target)}: {error}"
      ctx.alerts.report(AlertLevel.ERROR, "Email", group_name, message)
      return

    ctx.log.info(
      "[Email Success] %s sent to %s (Msg ID: %s, Thread ID: %s)",
      "Fallback email" if is_fallback else "Email",
      self.config.target,
      result.message_id,
      result.thread_id,
    )
    now = ctx.now()
    target_email = self.config.target.strip().lower()
    message_id = result.message_id or f"msg_{int(now.timestamp() * 1_000_000_000)}"
    thread = await store.create_thread(
      chat_jid, target_email, message_id, result.thread_id or message_id, subject, now
    )
    await store.add_whatsapp_message_mappings(
      thread.id, chat_jid, target_email, _message_ids(messages), now
    )

  # --- subject -----------------------------------------------------------------------------

  async def determine_subject(
    self, ctx: ActionContext, group_name: str, messages: list[IncomingMessage]
  ) -> str:
    """agy's summary when `agy_subject` is on (and there is something to summarize), else the
    first sentence of the most substantive message. Port of `determineBatchEmailSubject`."""
    if self.config.agy_subject and any(_has_subject_content(message) for message in messages):
      agy_subject = await self._agy_subject(ctx, group_name, messages)
      if agy_subject:
        return self._with_prefix(group_name, agy_subject)

    primary = select_primary_message_for_subject(messages)
    if primary is None:
      return self._with_prefix(group_name, "New Message")
    media = primary.media
    return build_email_subject(
      group_name,
      primary.text,
      media.media_type if media is not None else None,
      media.file_name if media is not None else "",
      no_prefix=self.config.no_prefix,
      prefix=self.config.prefix,
    )

  async def _agy_subject(
    self, ctx: ActionContext, group_name: str, messages: list[IncomingMessage]
  ) -> str:
    """Ask agy for a subject; "" (after a warning alert) when that fails."""
    ctx.log.info(
      "[Handler] Attempting agy subject extraction for group %s (%d messages in batch)...",
      group_name,
      len(messages),
    )
    try:
      result = await ctx.agy.run(
        "Subject Extraction",
        group_name,
        build_agy_batch_subject_prompt(group_name, messages),
        AGY_SUBJECT_TIMEOUT.total_seconds(),
        AGY_SUBJECT_EFFORT,
        model=self.config.agy_model,
      )
      subject = clean_subject_line(result.output)
      if not subject:
        raise AgyError("agy returned empty subject")
    except AgyError as error:
      ctx.log.warning(
        "[Handler Warning] agy subject extraction failed: %s. Falling back to default subject.",
        error,
      )
      details = str(error).strip()
      if len(details) > _MAX_ALERT_DETAILS:
        details = details[:_MAX_ALERT_DETAILS] + "..."
      ctx.alerts.report(
        AlertLevel.WARNING,
        "Antigravity",
        group_name,
        f"agy subject extraction failed: {details}. Falling back to default subject.",
      )
      await self._schedule_subject_comparison(ctx, group_name, messages, "", str(error))
      return ""
    ctx.log.info("[Handler] Successfully extracted agy subject: %r", subject)
    await self._schedule_subject_comparison(ctx, group_name, messages, subject, "")
    return subject

  async def _schedule_subject_comparison(
    self,
    ctx: ActionContext,
    group_name: str,
    messages: list[IncomingMessage],
    agy_subject: str,
    agy_error: str,
  ) -> None:
    if (
      not ctx.defaults.subject_comparison_group_jid
      or not ctx.defaults.subject_comparison_ollama_models
      or not ctx.defaults.ollama_url
    ):
      return
    prompt = build_agy_batch_subject_prompt(group_name, messages, include_file_path=False)
    images = await ctx.run_blocking(read_message_images, messages)
    task = asyncio.create_task(
      run_subject_comparison(ctx, group_name, len(messages), agy_subject, agy_error, prompt, images)
    )
    _comparison_tasks.add(task)
    task.add_done_callback(_comparison_tasks.discard)

  def _with_prefix(self, group_name: str, subject: str) -> str:
    if self.config.no_prefix:
      return subject
    return f"[{self.config.prefix.strip() or group_name}]: {subject}"

  # --- storage -----------------------------------------------------------------------------

  async def _thread_store(self, ctx: ActionContext) -> ThreadStore:
    """The thread store over `ctx.storage`; its tables are created on first use."""
    store = ThreadStore(ctx.storage)
    if not self._schema_ready:
      await store.create_schema()
      self._schema_ready = True
    return store

  async def trim_cache(self, ctx: ActionContext) -> int:
    store = await self._thread_store(ctx)
    retention = ctx.defaults.thread_retention
    pruned = await store.prune_old_threads(retention, ctx.now())
    if pruned:
      ctx.log.info("[Handler] Pruned %d expired email thread(s) older than %s", pruned, retention)
    return pruned


def _has_subject_content(message: IncomingMessage) -> bool:
  """Text, or any media except video (agy cannot watch videos)."""
  if message.text.strip():
    return True
  return message.media is not None and message.media.media_type != MediaType.VIDEO


def _message_ids(messages: list[IncomingMessage]) -> list[str]:
  return [message.id for message in messages if message.id]
