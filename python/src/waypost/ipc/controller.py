"""What the IPC endpoints do inside the running service. Port of `service_controller.go`."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

from waypost.config import AppConfig
from waypost.groupcache import GroupCacheStore, GroupRecord, SubgroupRecord
from waypost.ipc.server import ServiceController
from waypost.ipc.types import (
  AccountStatus,
  ConfigureGroupRequest,
  CreateGroupRequest,
  PartialGroupCreationError,
  StatusResponse,
)
from waypost.scheduler import local_now
from waypost.storage import SqliteStorage
from waypost.text.gostr import quote_string
from waypost.whatsapp.account import AccountClient, sanitize_account_name
from waypost.whatsapp.accounts import PRIMARY_ACCOUNT, AccountRegistry
from waypost.whatsapp.backend import (
  GroupDetails,
  normalize_jid,
  validate_create_group_spec,
  validate_group_update,
)

log = logging.getLogger(__name__)

_CONNECT_TIMEOUT = timedelta(seconds=15)


class AccountNotFoundError(LookupError):
  pass


def group_cache_path(settings: AppConfig, account_name: str) -> str:
  """The primary account caches groups in `app_db_path`; others in `app_<name>.db` beside it."""
  sanitized = sanitize_account_name(account_name)
  if not sanitized or sanitized == PRIMARY_ACCOUNT:
    return settings.get_app_db_path()
  return str(Path(settings.get_app_db_path()).parent / f"app_{sanitized}.db")


class IpcServiceController(ServiceController):
  def __init__(
    self,
    accounts: AccountRegistry,
    settings: AppConfig,
    running_commit: str = "",
    clock: Callable[[], datetime] = local_now,
  ) -> None:
    self._accounts = accounts
    self._settings = settings
    self._running_commit = running_commit
    self._clock = clock
    self._started = time.monotonic()

  async def get_status(self) -> StatusResponse:
    statuses = [
      AccountStatus(
        name=account.name,
        connected=await account.backend.is_connected(),
        jid=await account.backend.own_jid(),
      )
      for account in self._accounts
    ]
    return StatusResponse(
      status="running",
      pid=os.getpid(),
      uptime_seconds=int(time.monotonic() - self._started),
      accounts=tuple(statuses),
      running_commit=self._running_commit,
    )

  async def get_groups(self, account_name: str, refresh: bool) -> list[GroupRecord]:
    """Cached groups, or live ones from WhatsApp when `refresh` is set or the cache is empty."""
    account = self._resolve(account_name)
    storage = SqliteStorage(group_cache_path(self._settings, account_name))
    try:
      cache = GroupCacheStore(storage)
      await cache.create_schema()
      cached = await cache.get_groups()
      if cached and not refresh:
        return cached

      try:
        await account.ensure_connected(_CONNECT_TIMEOUT)
      except ConnectionError as error:
        raise ConnectionError(
          f"failed to connect account {quote_string(account.name)} before fetching groups: {error}"
        ) from error
      try:
        fresh = await account.backend.fetch_groups()
      except Exception as error:
        raise RuntimeError(f"failed to fetch joined groups from WhatsApp: {error}") from error
      try:
        await cache.save_groups(fresh, self._clock())
      except Exception as error:
        log.warning("[IPC Controller Warning] Failed to save group cache: %s", error)
      return fresh
    finally:
      storage.close()

  async def get_group_details(
    self,
    account_name: str,
    jid: str,
    *,
    include_invite_link: bool = False,
    include_requests: bool = False,
  ) -> GroupDetails:
    target_jid = normalize_jid(jid)
    account = await self._connected_account(account_name, "fetching group info")
    details = await account.backend.get_group_details(
      target_jid,
      include_invite_link=include_invite_link,
      include_requests=include_requests,
    )
    await self._sync_cache_for_group(account_name, details)
    return details

  async def create_group(self, request: CreateGroupRequest) -> GroupDetails:
    specification = request.to_spec()
    initial_update = request.to_initial_update()
    validate_create_group_spec(specification)
    validate_group_update(initial_update)

    account = await self._connected_account(request.account, "creating group")
    details = await account.backend.create_group(specification)
    await self._sync_cache_for_group(request.account, details)

    try:
      if initial_update.has_changes():
        updated = await account.backend.configure_group(details.jid, initial_update)
        details = replace(updated, warnings=details.warnings + updated.warnings)
        await self._sync_cache_for_group(request.account, details)
      if request.include_invite_link:
        invite_link = await account.backend.get_group_invite_link(details.jid, revoke=False)
        details = replace(details, invite_link=invite_link)
    except Exception as error:
      raise PartialGroupCreationError(
        details.jid,
        f"created group {details.jid}, but follow-up configuration failed: {error}",
      ) from error
    return details

  async def configure_group(self, request: ConfigureGroupRequest) -> GroupDetails:
    target_jid = normalize_jid(request.jid)
    update = request.to_update()
    validate_group_update(update)
    if (
      not update.has_changes()
      and not request.include_invite_link
      and not request.revoke_invite_link
    ):
      raise ValueError("configure request has no changes to apply")

    account = await self._connected_account(request.account, "configuring group")
    if update.has_changes():
      details = await account.backend.configure_group(target_jid, update)
    else:
      details = await account.backend.get_group_details(target_jid)

    if request.revoke_invite_link or request.include_invite_link:
      invite_link = await account.backend.get_group_invite_link(
        target_jid, revoke=request.revoke_invite_link
      )
      details = replace(details, invite_link=invite_link)

    await self._sync_cache_for_group(
      request.account,
      details,
      unlink_parent=update.unlink_parent,
      link_subgroups=update.link_subgroups,
      unlink_subgroups=update.unlink_subgroups,
    )
    return details

  async def get_group_invite_link(
    self, account_name: str, jid: str, *, revoke: bool = False
  ) -> str:
    target_jid = normalize_jid(jid)
    account = await self._connected_account(account_name, "getting group invite link")
    return await account.backend.get_group_invite_link(target_jid, revoke=revoke)

  async def join_group_with_link(self, account_name: str, code: str) -> GroupDetails:
    if not code.strip():
      raise ValueError("invite code or link cannot be empty")
    account = await self._connected_account(account_name, "joining group")
    joined_jid = await account.backend.join_group_with_link(code)
    details = await account.backend.get_group_details(joined_jid)
    await self._sync_cache_for_group(account_name, details)
    return details

  async def leave_group(self, account_name: str, jid: str) -> None:
    target_jid = normalize_jid(jid)
    account = await self._connected_account(account_name, "leaving group")
    await account.backend.leave_group(target_jid)
    await self._remove_group_from_cache(account_name, target_jid)

  async def _connected_account(self, account_name: str, operation: str) -> AccountClient:
    account = self._resolve(account_name)
    try:
      await account.ensure_connected(_CONNECT_TIMEOUT)
    except ConnectionError as error:
      raise ConnectionError(
        f"failed to connect account {quote_string(account.name)} before {operation}: {error}"
      ) from error
    return account

  async def _sync_cache_for_group(
    self,
    account_name: str,
    details: GroupDetails,
    *,
    unlink_parent: str | None = None,
    link_subgroups: tuple[str, ...] = (),
    unlink_subgroups: tuple[str, ...] = (),
  ) -> None:
    storage = SqliteStorage(group_cache_path(self._settings, account_name))
    try:
      cache = GroupCacheStore(storage)
      await cache.create_schema()
      now = self._clock()
      await cache.add_or_update_group(
        GroupRecord(jid=details.jid, name=details.name, is_parent=details.is_parent),
        now,
      )
      if details.linked_parent_jid:
        await cache.upsert_subgroup_if_parent_cached(
          details.linked_parent_jid,
          SubgroupRecord(details.linked_parent_jid, details.jid, details.name),
          now,
        )
      if unlink_parent is not None:
        await cache.remove_subgroup(normalize_jid(unlink_parent), details.jid)
      if link_subgroups:
        cached_names = {group.jid: group.name for group in await cache.get_groups()}
        for subgroup_jid in link_subgroups:
          normalized = normalize_jid(subgroup_jid)
          await cache.upsert_subgroup_if_parent_cached(
            details.jid,
            SubgroupRecord(details.jid, normalized, cached_names.get(normalized, "")),
            now,
          )
      for subgroup_jid in unlink_subgroups:
        await cache.remove_subgroup(details.jid, normalize_jid(subgroup_jid))
    except Exception as error:
      log.warning("[IPC Controller Warning] Failed to update group cache: %s", error)
    finally:
      storage.close()

  async def _remove_group_from_cache(self, account_name: str, jid: str) -> None:
    storage = SqliteStorage(group_cache_path(self._settings, account_name))
    try:
      cache = GroupCacheStore(storage)
      await cache.create_schema()
      await cache.remove_group(jid)
    except Exception as error:
      log.warning("[IPC Controller Warning] Failed to remove group from cache: %s", error)
    finally:
      storage.close()

  async def reconnect_account(self, account_name: str) -> None:
    """Reconnect now; an empty name means every account (errors are collected, not fatal)."""
    if account_name.strip():
      account = self._resolve(account_name)
      account.reset_flapping()
      await account.ensure_connected(_CONNECT_TIMEOUT)
      return

    failures: list[str] = []
    for account in self._accounts:
      account.reset_flapping()
      try:
        await account.ensure_connected(_CONNECT_TIMEOUT)
      except ConnectionError as error:
        label = PRIMARY_ACCOUNT if account is self._accounts.primary else account.name
        failures.append(f"{label}: {error}")
    if failures:
      raise ConnectionError(f"reconnection failed for some accounts: {'; '.join(failures)}")

  def pause_account(self, account_name: str, duration: timedelta) -> None:
    """Disconnect and hold off reconnecting; an empty name means every account."""
    if account_name.strip():
      self._resolve(account_name).pause(duration)
      return
    for account in self._accounts:
      account.pause(duration)

  async def send_message(self, account_name: str, recipient_jid: str, text: str) -> None:
    """Send a text message to recipient_jid using the resolved account."""
    account = self._resolve(account_name)
    await account.ensure_connected(_CONNECT_TIMEOUT)
    await account.backend.send_text(recipient_jid, text)

  def _resolve(self, account_name: str) -> AccountClient:
    account = self._accounts.get(account_name.strip())
    if account is not None:
      return account
    available = ", ".join(account.name for account in self._accounts)
    raise AccountNotFoundError(
      f"account {quote_string(account_name.strip())} not found. Available accounts: {available}"
    )
