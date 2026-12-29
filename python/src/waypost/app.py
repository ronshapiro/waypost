"""Wires the service together and runs it: startup, steady state, shutdown (plan §3.3).

`build_registry` is the only place the core imports `waypost.actions`.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib
import logging
import shlex
import shutil
import signal
import sys
from collections.abc import Awaitable, Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import TypeVar

from waypost.actions import BUILTIN_ACTIONS
from waypost.actions.email.threadstore import ImportResult, ThreadStore
from waypost.alerts import (
  AlertBatcher,
  AlertEvent,
  AlertReporter,
  format_alert_email,
  format_alert_whatsapp,
  format_back_online_alert,
  format_reconnection_alert,
)
from waypost.api import (
  AccountName,
  Action,
  ActionContext,
  AgyRunner,
  AlertLevel,
  AlertSink,
  DailySchedule,
  Defaults,
  GogClient,
  HomeAssistantClient,
  MessageHistory,
  PluginStorage,
  RunBlocking,
  WhatsAppSender,
  is_group,
  to_non_agent_device,
)
from waypost.commit_checker import CommitChecker
from waypost.config import (
  BestEffortAlertTarget,
  ConfigError,
  LoadedConfig,
  Rule,
  extract_best_effort_alert_target,
  load_config,
  load_plugin_configs,
)
from waypost.groupcache import GroupCacheStore
from waypost.ipc.controller import IpcServiceController
from waypost.ipc.server import IpcServer, IpcStartError
from waypost.messagestore import MessageHistoryService, MessageStore
from waypost.outbox import Outbox
from waypost.registry import ActionRegistry
from waypost.routing import MessageRouter
from waypost.scheduler import DailyScheduler, local_now
from waypost.services.agy import AgyCli
from waypost.services.git import GitCli, GitClient, GitError, RunningCommit
from waypost.services.gog import GogCli
from waypost.services.process import CommandError, run_command
from waypost.sources.home_assistant import HomeAssistantListener, HomeAssistantRestClient
from waypost.storage import SqliteStorage
from waypost.tasks import TaskTracker
from waypost.whatsapp.account import AccountClient
from waypost.whatsapp.accounts import AccountRegistry, normalize_account_name
from waypost.whatsapp.backend import (
  BackendListener,
  SendResult,
  WhatsAppBackend,
  WhatsAppSendError,
)
from waypost.whatsapp.contacts import ContactResolver
from waypost.whatsapp.neonize_backend import NeonizeBackend, is_session_stored
from waypost.whatsapp.sender import WhatsAppService

log = logging.getLogger(__name__)

_T = TypeVar("_T")

STARTUP_MESSAGE = "🟢 *Waypost Started*"
SHUTDOWN_MESSAGE = "🔴 *Waypost Shutting Down*"
_STARTUP_SEND_TIMEOUT = timedelta(seconds=15)
_SHUTDOWN_SEND_TIMEOUT = timedelta(seconds=10)
_DRAIN_TIMEOUT = timedelta(seconds=300)
_ACCOUNT_CONNECT_TIMEOUT = timedelta(seconds=30)
_ALERT_EMAIL_TIMEOUT = timedelta(seconds=60)
_MESSAGE_PRUNE_INTERVAL = timedelta(hours=1)

# Creates the backend for (account name, session DB path, device name).
BackendFactory = Callable[[str, str, str], WhatsAppBackend]


def build_registry(*, include_entry_points: bool = True) -> ActionRegistry:
  """Register built-in actions and installed external plugins (`waypost.actions`)."""
  registry = ActionRegistry()
  for action_class in BUILTIN_ACTIONS:
    registry.register(action_class)
  if include_entry_points:
    registry.load_entry_points()
  return registry


class ServiceStartError(Exception):
  """The service cannot start (e.g. an account is not paired yet)."""


def neonize_backend_factory(account_name: str, db_path: str, device_name: str) -> WhatsAppBackend:
  """The real backend. Fails fast if the account is unpaired: pairing is `waypost pair`."""
  if not is_session_stored(db_path):
    raise ServiceStartError(
      f"account {account_name!r} is not paired. "
      f"Run: waypost pair --account {shlex.quote(account_name.lower())}"
    )
  return NeonizeBackend(db_path, account_name, device_name)


@dataclass(frozen=True)
class _ActionContext:
  """What one action sees as `ctx` (implements `api.ActionContext`)."""

  log: logging.Logger
  defaults: Defaults
  whatsapp: WhatsAppSender
  gog: GogClient
  agy: AgyRunner
  alerts: AlertSink
  storage: PluginStorage
  messages: MessageHistory
  now: Callable[[], datetime]
  run_blocking: RunBlocking
  home_assistant: HomeAssistantClient | None = None


class _BlockingRunner:
  """`await ctx.run_blocking(fn, *args)`: `fn` runs in a worker thread of our own pool.

  neonize keeps one default-executor thread busy per connected account, so sharing that pool
  could starve either side (docs/neonize-notes.md).
  """

  def __init__(self, executor: ThreadPoolExecutor) -> None:
    self._executor = executor

  def __call__(self, function: Callable[..., _T], /, *args: object) -> Awaitable[_T]:
    return asyncio.get_running_loop().run_in_executor(self._executor, partial(function, *args))


class Service:
  """The running service. `start()` brings everything up; `stop()` runs the shutdown sequence."""

  def __init__(
    self,
    loaded: LoadedConfig,
    backend_factory: BackendFactory = neonize_backend_factory,
    clock: Callable[[], datetime] = local_now,
    git: GitClient | None = None,
    gog: GogClient | None = None,
    agy: AgyRunner | None = None,
    home_assistant: HomeAssistantClient | None = None,
  ) -> None:
    self.loaded = loaded
    self.backend_factory = backend_factory
    self.clock = clock
    self._git = git or GitCli()
    self._injected_gog = gog
    self._injected_agy = agy
    self._injected_home_assistant = home_assistant
    self._home_assistant_client: HomeAssistantClient | None = None
    self._running_commit: RunningCommit | None = None
    self._running_commit_error = ""
    self._ipc_server: IpcServer | None = None
    self._home_assistant_task: asyncio.Task[None] | None = None
    self._commit_checker: CommitChecker | None = None
    self._prune_task: asyncio.Task[None] | None = None
    self._monitored_groups: set[str] = {
      to_non_agent_device(rule.group_jid) for rule in loaded.rules if rule.group_jid.strip()
    }
    for rule in loaded.rules:
      for action in rule.actions:
        for group_jid in action.additional_group_jids():
          if group_jid.strip():
            self._monitored_groups.add(to_non_agent_device(group_jid))
    self.accounts = AccountRegistry()
    # Separate trackers: flushing alerts must not wait for long-running actions.
    self._action_tracker = TaskTracker()
    self._alert_tracker = TaskTracker()

  async def start(self, *, one_shot: bool = False) -> None:
    """Bring the service up. `one_shot`: connect the accounts but do not listen for messages,
    run schedules or send lifecycle messages (for `run_jobs_now`)."""
    self._one_shot = one_shot
    self.loaded.require_complete()
    settings = self.loaded.settings
    loop = asyncio.get_running_loop()
    await self._record_running_commit()

    self._storage = SqliteStorage(settings.get_app_db_path())
    self._group_cache = GroupCacheStore(self._storage)
    await self._group_cache.create_schema()
    self._message_store = MessageStore(self._storage)
    await self._message_store.create_schema()
    self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="wa-blocking")

    self._create_accounts()
    self._message_history = MessageHistoryService(self._message_store, self.accounts)
    self._alert_batcher = self._build_alert_batcher()
    self._alerts = AlertReporter(self._alert_batcher, loop, self.clock)
    self._outbox = Outbox(self._storage)
    await self._outbox.create_schema()
    self._whatsapp = WhatsAppService(
      self.accounts,
      loop,
      alerts=self._alerts,
      outbox=self._outbox,
      on_sent=self._record_sent_message,
    )
    self._gog = self._injected_gog or GogCli(settings.gog_path)
    if self._injected_home_assistant is not None:
      self._home_assistant_client = self._injected_home_assistant
    elif settings.home_assistant is not None:
      self._home_assistant_client = HomeAssistantRestClient(settings.home_assistant)
    else:
      self._home_assistant_client = None
    self._agy = self._injected_agy or AgyCli(
      settings.agy_path,
      model=settings.get_agy_model(),
      whatsapp=self._whatsapp,
      token_debug_group_jid=settings.get_agy_token_debug_group_jid(),
      token_debug_account=settings.get_agy_token_debug_whatsapp_account(),
    )
    self._router = MessageRouter(
      rules=self.loaded.rules,
      backend=self.accounts.primary.backend,
      contacts=ContactResolver(self.accounts.primary.backend),
      context_for=self._context_for,
      alerts=self._alerts,
      tracker=self._action_tracker,
      buffer_window=settings.get_buffer_window(),
      group_cache=self._group_cache,
      message_store=self._message_store,
      sender_resolver=self._message_history.resolve_sender_jid,
      backends={normalize_account_name(account.name): account.backend for account in self.accounts},
      clock=self.clock,
      mark_as_read=settings.mark_as_read,
    )
    await self._connect_accounts(listen=not one_shot)

    self._scheduler = DailyScheduler(self._action_tracker, self.clock)
    if one_shot:
      return
    message_retention = settings.get_message_retention()
    retention_by_group = self._message_retention_by_group(message_retention)
    await self._prune_expired_messages_on_startup(message_retention, retention_by_group)
    await self._trim_action_caches(phase="startup")
    self._prune_task = asyncio.get_running_loop().create_task(
      self._periodic_prune_loop(message_retention, retention_by_group),
      name="message-store-prune",
    )
    self._start_action_schedules()
    await self._start_ipc_server()
    self._start_home_assistant_listener()
    self._start_commit_checker()

    log.info("[Main] Service running. Listening for group messages...")
    await self._send_lifecycle_message(STARTUP_MESSAGE, _STARTUP_SEND_TIMEOUT, "startup")
    self._report_config_validation_errors()
    self._action_tracker.spawn(self._replay_outbox(), name="replay-outbox")

  async def stop(self, reason: str = "") -> None:
    """Shutdown sequence (plan §3.3). Safe to call once.

    Accounts are disconnected BEFORE draining, so no new message is received while we wind
    down (it stays undelivered for the next start). Work still running may finish and try to
    send: `WhatsAppService` queues those sends in the outbox, replayed at the next startup.
    """
    log.info("[Main] Shutting down (%s)", reason or "no reason given")
    if not self._one_shot:
      await self._send_lifecycle_message(SHUTDOWN_MESSAGE, _SHUTDOWN_SEND_TIMEOUT, "shutdown")
    await self._stop_home_assistant_listener()
    if self._commit_checker is not None:
      await self._commit_checker.stop()
    await self._scheduler.stop()
    for account in self.accounts:
      await account.stop()

    log.info("[Main] WhatsApp client(s) stopped. Waiting for in-flight tasks (timeout: 5m)...")
    if await self._router.drain(_DRAIN_TIMEOUT):
      log.info("[Main] All in-flight tasks completed successfully.")
    else:
      log.warning("[Main] In-flight tasks did not finish within 5 minutes. Proceeding.")
    self._router.close()
    await self._alert_batcher.close()  # WhatsApp alerts go to the outbox; email still works

    for account in self.accounts:
      await account.close()
    if self._ipc_server is not None:
      await self._ipc_server.close()
    await self._stop_prune_task()
    self._executor.shutdown(wait=True)
    self._storage.close()
    log.info("[Main] Shutdown complete.")

  async def run_jobs_now(self, type_name: str) -> int:
    """Run the scheduled jobs of every `type_name` action once, now, one after another.

    Returns how many jobs ran. Used by `waypost run-daily-doc`.
    """
    executed = 0
    for rule, action, schedule in self._unique_schedules():
      if action.type_name != type_name:
        continue
      executed += 1
      log.info("[Main] Executing %s for rule (group: %s)...", schedule.name, rule.group_jid)
      await schedule.job(self._context_for(action))
    log.info("[Main] Finished executing %d %s job(s).", executed, type_name)
    return executed

  async def _replay_outbox(self) -> None:
    """Send messages queued by the previous run, oldest first; stop at the first failure."""
    for entry in await self._outbox.pending():
      try:
        await self._whatsapp.send_text(entry.account or None, entry.jid, entry.text)
      except Exception as error:
        log.warning("[Main Warning] Could not send queued message %d: %s", entry.id, error)
        return
      await self._outbox.remove(entry.id)
      log.info("[Main] Sent queued message %d to %s", entry.id, entry.jid)

  # --- peripherals: running commit, IPC, Home Assistant, commit checker -------------------

  async def _record_running_commit(self) -> None:
    """The commit this checkout is on, read once: the status API and commit checker use it."""
    try:
      self._running_commit = await self._git.running_commit()
    except GitError as error:
      self._running_commit_error = str(error)
      log.warning("[Main Warning] Could not determine the running commit: %s", error)
      return
    suffix = " (dirty build)" if self._running_commit.dirty else ""
    log.info("[Main] Running commit: %s%s", self._running_commit.commit, suffix)

  async def _recorded_running_commit(self) -> RunningCommit:
    if self._running_commit is None:
      raise GitError(self._running_commit_error or "not recorded")
    return self._running_commit

  async def _start_ipc_server(self) -> None:
    settings = self.loaded.settings
    controller = IpcServiceController(
      self.accounts,
      settings,
      running_commit=self._running_commit.commit if self._running_commit else "",
      clock=self.clock,
    )
    server = IpcServer(settings.get_socket_path(), controller)
    try:
      await server.start()
    except IpcStartError as error:
      log.warning("[Main Warning] Failed to start IPC server: %s", error)
      return
    self._ipc_server = server
    log.info("[Main] IPC server listening on %s", server.socket_path)

  def _start_home_assistant_listener(self) -> None:
    config = self.loaded.settings.home_assistant
    if config is None:
      return

    async def send(account: str, jid: str, text: str) -> None:
      await self._whatsapp.send_text(account, jid, text)

    listener = HomeAssistantListener(config, send)
    self._home_assistant_task = asyncio.get_running_loop().create_task(
      listener.run(), name="home-assistant"
    )

  async def _stop_home_assistant_listener(self) -> None:
    if self._home_assistant_task is None:
      return
    self._home_assistant_task.cancel()
    try:
      await self._home_assistant_task
    except asyncio.CancelledError:
      pass
    self._home_assistant_task = None

  def _start_commit_checker(self) -> None:
    settings = self.loaded.settings
    if not settings.is_commit_check_enabled():
      return
    self._commit_checker = CommitChecker(
      settings, self._git, self._recorded_running_commit, self._alerts
    )
    self._commit_checker.start(self._scheduler, self._action_tracker)

  # --- construction ----------------------------------------------------------------------

  def _create_accounts(self) -> None:
    settings = self.loaded.settings
    wanted = [("Primary", settings.db_path)]
    wanted += [(account.name, account.db_path) for account in settings.accounts]
    for name, db_path in wanted:
      backend = self.backend_factory(name, db_path, settings.device_name)
      account = AccountClient(name, backend)
      account.set_trouble_alert_callback(
        settings.get_reconnect_alert_threshold(),
        self._send_reconnection_alert,
        on_recovered=self._report_back_online,
      )
      self.accounts.register(name, account)

  async def _connect_accounts(self, *, listen: bool = True) -> None:
    for account in self.accounts:
      listener = BackendListener()
      if listen:
        account_name = account.name
        listener = BackendListener(
          on_message=lambda raw, name=account_name: self._router.handle_message(raw, name),
          on_group_info=self._router.handle_group_info,
          on_joined_group=self._router.handle_joined_group,
        )
      account.attach(listener)
    for account in self.accounts:
      log.info("[Main] Connecting WhatsApp account %s...", account.name)
      if not await account.connect(_ACCOUNT_CONNECT_TIMEOUT):
        # TODO: Send email-only alert on account connect timeout (plan P10/P11).
        log.warning(
          "[Main Warning] Account %s is not connected after %ss",
          account.name,
          _ACCOUNT_CONNECT_TIMEOUT,
        )

  def _build_alert_batcher(self) -> AlertBatcher:
    settings = self.loaded.settings

    async def send_email(subject: str, html_body: str) -> None:
      await self._send_alert_email(subject, html_body)

    async def send_whatsapp(group_jid: str, text: str) -> None:
      await self._whatsapp.send_text(settings.get_alert_whatsapp_account() or None, group_jid, text)

    return AlertBatcher(
      settings.get_alert_buffer_window(),
      settings.alert_email,
      settings.alert_group_jid,
      send_email,
      send_whatsapp,
      self._alert_tracker,
    )

  async def _record_sent_message(
    self, account: AccountName, jid: str, text: str, result: SendResult
  ) -> None:
    clean_chat = to_non_agent_device(jid)
    if not is_group(clean_chat) or clean_chat not in self._monitored_groups:
      return
    account_client = self.accounts.get(account)
    own_jid = to_non_agent_device(await account_client.backend.own_jid()) if account_client else ""
    sender_jid = own_jid or normalize_account_name(account)
    sent_at = result.timestamp or self.clock()
    message_id = result.message_id or f"sent_{int(sent_at.timestamp() * 1_000_000_000)}"
    await self._message_store.record_message(clean_chat, message_id, sender_jid, text, sent_at)

  def _message_retention_by_group(self, default_retention: timedelta) -> dict[str, timedelta]:
    by_group: dict[str, timedelta] = {}
    for rule in self.loaded.rules:
      clean_chat = to_non_agent_device(rule.group_jid)
      effective_retention = (
        rule.message_retention if rule.message_retention is not None else default_retention
      )
      if clean_chat in by_group:
        by_group[clean_chat] = max(by_group[clean_chat], effective_retention)
      else:
        by_group[clean_chat] = effective_retention
    return {
      chat_jid: retention
      for chat_jid, retention in by_group.items()
      if retention != default_retention
    }

  async def _prune_expired_messages_on_startup(
    self, retention: timedelta, retention_by_group: dict[str, timedelta] | None = None
  ) -> None:
    try:
      pruned = await self._message_store.prune_old_messages(
        retention, self.clock(), retention_by_chat=retention_by_group
      )
    except Exception as error:
      log.warning("[Main Warning] Failed to prune expired messages on startup: %s", error)
      return
    if pruned:
      log.info(
        "[Main] Pruned %d expired message/reaction record(s) on startup (default retention %s)",
        pruned,
        retention,
      )

  async def _periodic_prune_loop(
    self, retention: timedelta, retention_by_group: dict[str, timedelta] | None = None
  ) -> None:
    while True:
      await asyncio.sleep(_MESSAGE_PRUNE_INTERVAL.total_seconds())
      try:
        pruned = await self._message_store.prune_old_messages(
          retention, self.clock(), retention_by_chat=retention_by_group
        )
      except Exception as error:
        log.warning("[Main Warning] Periodic message prune failed: %s", error)
      else:
        if pruned:
          log.info(
            "[Main] Periodically pruned %d expired message/reaction record(s)"
            " (default retention %s)",
            pruned,
            retention,
          )
      await self._trim_action_caches(phase="periodic")

  def _unique_actions_by_type(self) -> list[Action]:
    """First configured action instance per `type_name`, in config order."""
    seen: set[str] = set()
    unique: list[Action] = []
    for rule in self.loaded.rules:
      for action in rule.actions:
        if action.type_name in seen:
          continue
        seen.add(action.type_name)
        unique.append(action)
    return unique

  async def _trim_action_caches(self, *, phase: str) -> None:
    for action in self._unique_actions_by_type():
      context = self._context_for(action)
      try:
        trimmed = await action.trim_cache(context)
      except Exception as error:
        log.warning(
          "[Main Warning] Failed to trim cache for %s (%s): %s",
          action.type_name,
          phase,
          error,
        )
        continue
      if trimmed:
        log.info(
          "[Main] Trimmed %d expired cache record(s) for %s (%s)",
          trimmed,
          action.type_name,
          phase,
        )

  async def _stop_prune_task(self) -> None:
    if self._prune_task is None:
      return
    self._prune_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
      await self._prune_task
    self._prune_task = None

  def _context_for(self, action: Action) -> ActionContext:
    settings = self.loaded.settings
    return _ActionContext(
      log=logging.getLogger(f"waypost.actions.{action.type_name}"),
      defaults=settings.defaults,
      whatsapp=self._whatsapp,
      gog=self._gog,
      agy=self._agy,
      alerts=self._alerts,
      storage=self._storage,
      messages=self._message_history,
      now=self.clock,
      run_blocking=_BlockingRunner(self._executor),
      home_assistant=self._home_assistant_client,
    )

  def _start_action_schedules(self) -> None:
    for _, action, schedule in self._unique_schedules():
      context = self._context_for(action)
      self._scheduler.add(schedule.name, schedule.at, partial(schedule.job, context))

  def _unique_schedules(self) -> list[tuple[Rule, Action, DailySchedule]]:
    """Every action's schedules, in config order, with `once_per_type` duplicates dropped."""
    seen: set[tuple[str, str]] = set()
    schedules: list[tuple[Rule, Action, DailySchedule]] = []
    for rule in self.loaded.rules:
      for action in rule.actions:
        for schedule in action.schedules():
          if schedule.once_per_type:
            key = (action.type_name, schedule.name)
            if key in seen:
              continue
            seen.add(key)
          schedules.append((rule, action, schedule))
    return schedules

  # --- operational messages --------------------------------------------------------------

  async def _send_alert_email(self, subject: str, html_body: str) -> None:
    settings = self.loaded.settings
    if not settings.alert_email:
      return
    async with asyncio.timeout(_ALERT_EMAIL_TIMEOUT.total_seconds()):
      await self._gog.gmail_send(
        account=settings.google_account,
        to=settings.alert_email,
        subject=subject,
        html_body=html_body,
      )

  async def _send_reconnection_alert(
    self, account_name: str, trouble_duration: timedelta, last_error: str | None
  ) -> None:
    """Emailed directly (not batched): the WhatsApp link may be the thing that is down."""
    if not self.loaded.settings.alert_email:
      log.warning("[%s Reconnect Alert Warning] No alert_email configured, skipping", account_name)
      return
    subject, message = format_reconnection_alert(account_name, trouble_duration, last_error)
    event = AlertEvent(self.clock(), "ERROR", "Reconnection", account_name, message)
    _, html_body = format_alert_email([event])
    try:
      await self._send_alert_email(subject, html_body)
    except Exception as error:
      log.error("[%s Reconnect Alert Error] Failed to send alert email: %s", account_name, error)

  async def _report_back_online(
    self, account_name: str, downtime: timedelta, last_error: str | None
  ) -> None:
    """The alert sent while the link was down is often lost (e.g. the network itself was down),
    so a long outage is also reported, through the usual alert channels, once it is over."""
    message = format_back_online_alert(account_name, downtime, last_error)
    self._alerts.report(AlertLevel.WARNING, "Reconnection", account_name, message)

  def _report_config_validation_errors(self) -> None:
    if not self.loaded.validation_errors:
      return
    details = "Service started in degraded mode (skipped invalid rule(s)/action(s)):\n" + "\n".join(
      self.loaded.validation_errors
    )
    context = self.loaded.config_path or "config.yaml"
    self._alerts.report(AlertLevel.ERROR, "Config", context, details)
    self._alert_batcher.flush_pending()

  async def _send_lifecycle_message(self, text: str, timeout: timedelta, what: str) -> None:
    settings = self.loaded.settings
    group_jid = settings.alert_group_jid.strip()
    if not group_jid:
      return
    account = settings.get_alert_whatsapp_account() or None
    try:
      async with asyncio.timeout(timeout.total_seconds()):
        await self._whatsapp.send_text(account, group_jid, text)
    except Exception as error:
      log.warning("[Main Warning] Failed to send %s message to %s: %s", what, group_jid, error)


_CONFIG_RETRY_POLL_INTERVAL = timedelta(seconds=2)


@dataclass(frozen=True)
class _ConfigFileSnapshot:
  """Fingerprint of a config file so edits or replacements trigger a reload attempt."""

  exists: bool
  modified_time_ns: int
  size_bytes: int
  content_digest: bytes


def _config_file_snapshot(config_path: str) -> _ConfigFileSnapshot:
  """Return a fingerprint of `config_path` so edits or replacements trigger a retry."""
  path = Path(config_path)
  try:
    stat_result = path.stat()
    digest = hashlib.sha256(path.read_bytes()).digest()
  except OSError:
    return _ConfigFileSnapshot(exists=False, modified_time_ns=0, size_bytes=0, content_digest=b"")
  return _ConfigFileSnapshot(
    exists=True,
    modified_time_ns=stat_result.st_mtime_ns,
    size_bytes=stat_result.st_size,
    content_digest=digest,
  )


async def _dispatch_fatal_config_email(
  target: BestEffortAlertTarget,
  event: AlertEvent,
  gog_factory: Callable[[str], GogClient],
) -> None:
  try:
    subject, html_body = format_alert_email([event])
    gog_client = gog_factory(target.gog_path)
    async with asyncio.timeout(_ALERT_EMAIL_TIMEOUT.total_seconds()):
      await gog_client.gmail_send(
        account=target.google_account,
        to=target.alert_email,
        subject=subject,
        html_body=html_body,
      )
  except Exception as error:
    log.error(
      "[Config Alert Error] Failed to dispatch alert email to %s: %s",
      target.alert_email,
      error,
    )
  else:
    log.info(
      "[Config Alert Success] Dispatched config validation alert email to %s",
      target.alert_email,
    )


async def _dispatch_fatal_config_whatsapp(
  target: BestEffortAlertTarget,
  event: AlertEvent,
  backend_factory: BackendFactory,
) -> None:
  resolved = target.resolve_whatsapp_account()
  if resolved is None:
    log.warning(
      "[Config Alert Warning] Cannot resolve WhatsApp alert account %r; skipping WhatsApp alert",
      target.alert_whatsapp_account or "Primary",
    )
    return
  account_name, db_path = resolved
  try:
    backend = backend_factory(account_name, db_path, target.device_name)
  except Exception as error:
    log.error(
      "[Config Alert Error] Could not initialize WhatsApp account %r for config alert: %s",
      account_name,
      error,
    )
    return

  account = AccountClient(account_name, backend)
  account.attach(BackendListener())
  try:
    if not await account.connect(_ACCOUNT_CONNECT_TIMEOUT):
      log.error(
        "[Config Alert Error] WhatsApp account %r did not connect within %s",
        account_name,
        _ACCOUNT_CONNECT_TIMEOUT,
      )
      return
    message = format_alert_whatsapp([event])
    async with asyncio.timeout(_STARTUP_SEND_TIMEOUT.total_seconds()):
      await backend.send_text(target.alert_group_jid, message)
  except Exception as error:
    log.error(
      "[Config Alert Error] Failed to dispatch WhatsApp alert to %s: %s",
      target.alert_group_jid,
      error,
    )
  else:
    log.info(
      "[Config Alert Success] Dispatched config validation alert to WhatsApp group %s",
      target.alert_group_jid,
    )
  finally:
    await account.stop()
    await account.close()


async def dispatch_config_error_alert(
  config_path: str,
  error: ConfigError,
  *,
  clock: Callable[[], datetime] = local_now,
  backend_factory: BackendFactory = neonize_backend_factory,
  gog_factory: Callable[[str], GogClient] = GogCli,
) -> None:
  """Send a best-effort alert via email and/or WhatsApp when fatal config validation fails."""
  target = extract_best_effort_alert_target(config_path)
  if target is None or (not target.alert_email and not target.alert_group_jid):
    log.warning(
      "[Config Alert Warning] No usable alert_email or alert_group_jid found in %s; skipping alert",
      config_path,
    )
    return
  event = AlertEvent(clock(), "ERROR", "Config", str(config_path), str(error))
  jobs: list[Awaitable[None]] = []
  if target.alert_email:
    jobs.append(_dispatch_fatal_config_email(target, event, gog_factory))
  if target.alert_group_jid:
    jobs.append(_dispatch_fatal_config_whatsapp(target, event, backend_factory))
  await asyncio.gather(*jobs)


async def _wait_for_config_change_or_stop(
  config_path: str,
  initial_snapshot: _ConfigFileSnapshot,
  stop_requested: asyncio.Event,
  poll_interval: timedelta,
) -> bool:
  """Wait until `config_path` changes (True) or `stop_requested` is set (False)."""
  poll_seconds = max(poll_interval.total_seconds(), 0.01)
  while not stop_requested.is_set():
    try:
      await asyncio.wait_for(stop_requested.wait(), timeout=poll_seconds)
      return False
    except TimeoutError:
      if _config_file_snapshot(config_path) != initial_snapshot:
        return True
  return False


async def _load_service_config_or_wait(
  config_path: str,
  *,
  stop_requested: asyncio.Event,
  wait_on_config_error: bool,
  config_poll_interval: timedelta,
  backend_factory: BackendFactory,
  clock: Callable[[], datetime],
  gog_factory: Callable[[str], GogClient],
) -> LoadedConfig | None:
  last_alerted_error: str | None = None
  while True:
    snapshot = _config_file_snapshot(config_path)
    try:
      loaded, _ = await load_config_with_plugins(
        config_path, allow_placeholders=True, skip_invalid_rules=True
      )
      loaded.require_complete()
      return loaded
    except ConfigError as error:
      error_text = str(error)
      log.error("[Main] Config validation failed: %s", error_text)
      if error_text != last_alerted_error:
        await dispatch_config_error_alert(
          config_path,
          error,
          clock=clock,
          backend_factory=backend_factory,
          gog_factory=gog_factory,
        )
        last_alerted_error = error_text
      if not wait_on_config_error:
        raise
      log.error(
        "[Main] Waiting for %s to change or for a stop signal instead of exiting.",
        config_path,
      )
      if not await _wait_for_config_change_or_stop(
        config_path, snapshot, stop_requested, config_poll_interval
      ):
        return None
      log.info("[Main] Detected change to %s; retrying config load...", config_path)


async def run_service(
  config_path: str,
  *,
  wait_on_config_error: bool = True,
  config_poll_interval: timedelta = _CONFIG_RETRY_POLL_INTERVAL,
  backend_factory: BackendFactory = neonize_backend_factory,
  clock: Callable[[], datetime] = local_now,
  git: GitClient | None = None,
  gog_factory: Callable[[str], GogClient] = GogCli,
  stop_requested: asyncio.Event | None = None,
) -> None:
  """Load the config, run until SIGINT/SIGTERM, then shut down cleanly."""
  stop_event = stop_requested or asyncio.Event()
  signal_name = ""

  def request_stop(received: signal.Signals) -> None:
    nonlocal signal_name
    signal_name = received.name
    stop_event.set()

  loop = asyncio.get_running_loop()
  for received in (signal.SIGINT, signal.SIGTERM):
    loop.add_signal_handler(received, request_stop, received)

  try:
    loaded = await _load_service_config_or_wait(
      config_path,
      stop_requested=stop_event,
      wait_on_config_error=wait_on_config_error,
      config_poll_interval=config_poll_interval,
      backend_factory=backend_factory,
      clock=clock,
      gog_factory=gog_factory,
    )
    if loaded is None:
      log.info(
        "[Main] Received signal %s while waiting on config error. Stopping...",
        signal_name or "STOP",
      )
      return

    service = Service(
      loaded,
      backend_factory=backend_factory,
      clock=clock,
      git=git,
      gog=gog_factory(loaded.settings.gog_path),
    )
    await service.start()
    await stop_event.wait()
    log.info("[Main] Received signal %s. Stopping...", signal_name)
    await service.stop(f"Signal: {signal_name}")
  finally:
    for received in (signal.SIGINT, signal.SIGTERM):
      loop.remove_signal_handler(received)


async def run_jobs_once(config_path: str, type_name: str) -> int:
  """Connect, run every `type_name` action's scheduled jobs once, and shut down."""
  loaded, _ = await load_config_with_plugins(config_path, allow_placeholders=True)
  service = Service(loaded)
  await service.start(one_shot=True)
  try:
    return await service.run_jobs_now(type_name)
  finally:
    await service.stop("one-shot run finished")


class _OfflineWhatsApp:
  """`ctx.whatsapp` for action commands: there is no WhatsApp connection."""

  def send_text(self, account: AccountName, jid: str, text: str) -> Awaitable[None]:
    raise WhatsAppSendError("WhatsApp is not connected in action commands")

  def send_image(
    self, account: AccountName, jid: str, image: bytes, caption: str = ""
  ) -> Awaitable[None]:
    raise WhatsAppSendError("WhatsApp is not connected in action commands")

  def send_video(
    self, account: AccountName, jid: str, video: bytes, caption: str = ""
  ) -> Awaitable[None]:
    raise WhatsAppSendError("WhatsApp is not connected in action commands")

  def send_audio(
    self, account: AccountName, jid: str, audio: bytes, ptt: bool = False
  ) -> Awaitable[None]:
    raise WhatsAppSendError("WhatsApp is not connected in action commands")

  def send_document(
    self,
    account: AccountName,
    jid: str,
    document: bytes,
    caption: str = "",
    file_name: str = "",
    mime_type: str = "",
  ) -> Awaitable[None]:
    raise WhatsAppSendError("WhatsApp is not connected in action commands")

  def send_reaction(
    self, account: AccountName, jid: str, message_id: str, sender_jid: str, emoji: str
  ) -> Awaitable[None]:
    raise WhatsAppSendError("WhatsApp is not connected in action commands")

  def mark_read(
    self,
    account: AccountName,
    jid: str,
    message_ids: str | Sequence[str],
    sender_jid: str,
    *,
    timestamp: datetime | None = None,
  ) -> Awaitable[None]:
    raise WhatsAppSendError("WhatsApp is not connected in action commands")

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
    raise WhatsAppSendError("WhatsApp is not connected in action commands")

  def send_text_from_thread(
    self, account: AccountName, jid: str, text: str, timeout: timedelta = timedelta(seconds=30)
  ) -> None:
    raise WhatsAppSendError("WhatsApp is not connected in action commands")


class _LoggingAlerts:
  """`ctx.alerts` for action commands: alerts are only logged."""

  def report(self, level: AlertLevel, source: str, context: str, message: str) -> None:
    log.warning("[Alert %s] %s (%s): %s", level.value.upper(), source, context, message)


async def run_action_command(
  config_path: str, type_name: str, command: str, arguments: list[str]
) -> int:
  """Run one of an action type's `commands()` with an offline context. Returns its exit code."""
  loaded, registry = await load_config_with_plugins(config_path, allow_placeholders=True)
  action_class = registry.get(type_name)
  commands = action_class.commands()
  if command not in commands:
    known = ", ".join(sorted(commands)) or "none"
    raise ConfigError([f"action {type_name!r} has no command {command!r} (commands: {known})"])

  settings = loaded.settings
  storage = SqliteStorage(settings.get_app_db_path())
  home_assistant_client = (
    HomeAssistantRestClient(settings.home_assistant)
    if settings.home_assistant is not None
    else None
  )
  message_store = MessageStore(storage)
  await message_store.create_schema()
  context = _ActionContext(
    log=logging.getLogger(f"waypost.actions.{action_class.type_name}"),
    defaults=settings.defaults,
    whatsapp=_OfflineWhatsApp(),
    gog=GogCli(settings.gog_path),
    agy=AgyCli(settings.agy_path, model=settings.get_agy_model()),
    alerts=_LoggingAlerts(),
    storage=storage,
    messages=MessageHistoryService(message_store),
    now=local_now,
    run_blocking=asyncio.to_thread,
    home_assistant=home_assistant_client,
  )
  try:
    return await commands[command](context, arguments)
  finally:
    storage.close()


_PLUGIN_INSTALL_TIMEOUT = timedelta(minutes=5)
_PLUGIN_LS_REMOTE_TIMEOUT = timedelta(seconds=30)


def _resolve_plugin_source(source: str, config_dir: Path) -> str:
  cleaned = source.strip()
  if cleaned.startswith(("~", "./", "../")):
    return str((config_dir / Path(cleaned).expanduser()).resolve())
  return cleaned


def _parse_git_plugin_source(source: str) -> tuple[str, str] | None:
  """Extract `(repo_url, ref)` from a `git+<url>[@<ref>][#...]` requirement, else None."""
  from urllib.parse import urlsplit, urlunsplit

  cleaned = source.strip()
  if not cleaned.startswith("git+"):
    return None
  without_prefix = cleaned.removeprefix("git+")
  without_fragment = without_prefix.split("#", 1)[0]
  parts = urlsplit(without_fragment)
  if "@" in parts.path:
    repo_path, _, ref_part = parts.path.rpartition("@")
    if ref_part:
      repo_url = urlunsplit((parts.scheme, parts.netloc, repo_path, parts.query, ""))
      return repo_url, ref_part
  return without_fragment, "HEAD"


async def plugins_state_fingerprint(config_path: str) -> str:
  """Return a stable fingerprint of configured plugins (including remote git HEAD commits)."""
  plugins = load_plugin_configs(config_path)
  config_dir = Path(config_path).resolve().parent
  lines: list[str] = []
  for plugin in plugins:
    source = _resolve_plugin_source(plugin.source, config_dir)
    if not source:
      continue
    parsed_git = _parse_git_plugin_source(source)
    if parsed_git is not None:
      repo_url, ref = parsed_git
      try:
        output = await run_command(
          ["git", "ls-remote", repo_url, ref],
          timeout=_PLUGIN_LS_REMOTE_TIMEOUT,
        )
      except CommandError as error:
        raise ServiceStartError(f"failed to query plugin remote {repo_url!r}: {error}") from error
      first_line = next((line for line in output.splitlines() if line.strip()), "")
      commit = first_line.split()[0] if first_line else "unknown"
      lines.append(f"{source}={commit}")
    else:
      lines.append(source)
  return "\n".join(lines)


async def load_config_with_plugins(
  config_path: str,
  *,
  allow_placeholders: bool = True,
  skip_invalid_rules: bool = False,
) -> tuple[LoadedConfig, ActionRegistry]:
  """Load `config_path`, automatically installing any missing configured plugins first."""
  registry = build_registry()
  plugins = load_plugin_configs(config_path)
  declared_actions: set[str] = set()
  for plugin in plugins:
    for action_name in plugin.actions:
      cleaned = action_name.strip()
      if cleaned:
        declared_actions.add(cleaned)
  missing = declared_actions - set(registry.names())
  if missing and plugins:
    log.info(
      "[Plugins] Missing configured plugin action(s) %s; syncing plugins automatically...",
      ", ".join(sorted(missing)),
    )
    await sync_plugins(config_path)
    importlib.invalidate_caches()
    registry = build_registry()
  return (
    load_config(
      config_path,
      registry,
      allow_placeholders=allow_placeholders,
      skip_invalid_rules=skip_invalid_rules,
    ),
    registry,
  )


async def sync_plugins(config_path: str) -> list[str]:
  """Install or upgrade external plugins declared under `plugins:` in `config_path`."""
  plugins = load_plugin_configs(config_path)
  config_dir = Path(config_path).resolve().parent
  sources = [
    _resolve_plugin_source(plugin.source, config_dir) for plugin in plugins if plugin.source.strip()
  ]
  if not sources:
    log.info("[Plugins] No external plugins configured in %s.", config_path)
    return []

  uv_binary = shutil.which("uv")
  if uv_binary:
    command = [uv_binary, "pip", "install", "--python", sys.executable, "--upgrade", *sources]
  else:
    command = [sys.executable, "-m", "pip", "install", "--upgrade", *sources]

  log.info("[Plugins] Installing %d plugin(s): %s", len(sources), ", ".join(sources))
  try:
    await run_command(command, timeout=_PLUGIN_INSTALL_TIMEOUT)
  except CommandError as error:
    raise ServiceStartError(f"failed to install plugins: {error}") from error
  log.info("[Plugins] Installed %d plugin(s) successfully.", len(sources))
  return sources


async def import_email_threads(config_path: str, source_database: Path) -> ImportResult:
  """Copy the Go service's email threads into this service's app database (cutover step)."""
  loaded = load_config(
    config_path, build_registry(), allow_placeholders=True, allow_uninstalled_plugins=True
  )
  storage = SqliteStorage(loaded.settings.get_app_db_path())
  try:
    store = ThreadStore(storage)
    await store.create_schema()
    return await store.import_threads(source_database)
  finally:
    storage.close()
