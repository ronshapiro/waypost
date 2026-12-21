"""Daily check that the running service is on the latest GitHub commit. Port of `commit_checker.go`.

auto-update keeps the deploy checkout on `main`. If it gets stuck (a dirty checkout, a failed
pull), this raises an alert instead of letting the service quietly run old code. It runs one
minute after startup and then daily at `commit_check.schedule_time` (default 09:00).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import time, timedelta

from waypost.api import AlertLevel, AlertSink
from waypost.config import AppConfig
from waypost.scheduler import DailyScheduler
from waypost.services.git import GitClient, RunningCommit
from waypost.tasks import TaskTracker

log = logging.getLogger(__name__)

_SOURCE = "CommitChecker"
_CHECK_TIMEOUT = timedelta(minutes=2)
_STARTUP_DELAY = timedelta(minutes=1)
_DIRTY_SUFFIX = "The main branch locally is dirty and needs to be cleaned."

RunningCommitSource = Callable[[], Awaitable[RunningCommit]]


@dataclass(frozen=True)
class CommitCheckResult:
  running_commit: str = ""
  is_dirty_build: bool = False
  remote_commit: str = ""
  matches: bool = False
  local_status: str = ""
  error_message: str = ""  # set when the check could not be completed

  @property
  def ok(self) -> bool:
    return not self.error_message and self.matches and not self.is_dirty_build


def commits_match(running_commit: str, remote_commit: str) -> bool:
  """Equal ignoring case, where either side may be an abbreviated hash of the other."""
  running = running_commit.strip().lower()
  remote = remote_commit.strip().lower()
  if not running or not remote:
    return False
  return remote.startswith(running) or running.startswith(remote)


class CommitChecker:
  def __init__(
    self,
    settings: AppConfig,
    git: GitClient,
    running_commit: RunningCommitSource,
    alerts: AlertSink | None = None,
  ) -> None:
    self._settings = settings
    self._git = git
    self._running_commit = running_commit
    self._alerts = alerts
    self._startup_task: asyncio.Task[None] | None = None

  # --- the check -------------------------------------------------------------------------

  async def check_commit(self) -> CommitCheckResult:
    """Compare the running commit with GitHub; alert on a mismatch or a dirty checkout."""
    try:
      running = await self._running_commit()
    except Exception as error:
      message = f"Could not determine running commit: {error}"
      self._alert(AlertLevel.WARNING, "Local", message)
      return CommitCheckResult(error_message=message)

    repo_url = self._settings.get_commit_check_repo_url()
    branch = self._settings.get_commit_check_branch()
    try:
      remote_commit = await self._git.remote_commit(repo_url, branch)
    except Exception as error:
      message = f"Failed to query latest GitHub commit on {repo_url} ({branch}): {error}"
      self._alert(AlertLevel.WARNING, "GitHub", message)
      return CommitCheckResult(running.commit, running.dirty, error_message=message)

    try:
      local_status = await self._git.local_status(self._settings.get_commit_check_repo_path())
    except Exception:
      local_status = ""  # only used to make the alert more helpful

    result = CommitCheckResult(
      running_commit=running.commit,
      is_dirty_build=running.dirty,
      remote_commit=remote_commit,
      matches=commits_match(running.commit, remote_commit),
      local_status=local_status,
    )
    if not result.matches:
      self._alert(
        AlertLevel.ERROR,
        "GitSync",
        f"Running commit ({running.commit}) does not match latest GitHub commit "
        f"({remote_commit}) on {branch}.{_status_detail(local_status)}{_DIRTY_SUFFIX}",
      )
    elif result.is_dirty_build:
      self._alert(
        AlertLevel.ERROR,
        "GitSync",
        f"Running binary matches commit ({running.commit}) but was built from a dirty working "
        f"tree.{_status_detail(local_status)}{_DIRTY_SUFFIX}",
      )
    else:
      log.info(
        "[CommitChecker] Running commit verified: %s matches latest GitHub commit on %s.",
        running.commit,
        branch,
      )
    return result

  def _alert(self, level: AlertLevel, context: str, message: str) -> None:
    if self._alerts is not None:
      self._alerts.report(level, _SOURCE, context, message)  # also logs it
    else:
      log.error("[CommitChecker %s] %s: %s", level.value.upper(), context, message)

  # --- scheduling ------------------------------------------------------------------------

  def start(self, scheduler: DailyScheduler, tracker: TaskTracker) -> None:
    """Check one minute from now, then every day at the configured time."""
    try:
      at = self._settings.get_commit_check_schedule_time()
    except ValueError as error:
      log.error("[CommitChecker Error] Invalid schedule time: %s. Defaulting to 09:00.", error)
      at = time(9, 0)
    self._startup_task = asyncio.get_running_loop().create_task(self._check_after_startup(tracker))
    scheduler.add("commit check", at, self._scheduled_check)

  async def stop(self) -> None:
    """Cancel the pending startup check. Daily runs stop with the scheduler."""
    if self._startup_task is not None:
      self._startup_task.cancel()
      try:
        await self._startup_task
      except asyncio.CancelledError:
        pass
      self._startup_task = None

  async def _check_after_startup(self, tracker: TaskTracker) -> None:
    await asyncio.sleep(_STARTUP_DELAY.total_seconds())
    log.info("[CommitChecker] Running initial startup commit verification check...")
    tracker.spawn(self._scheduled_check(), name="commit-check-startup")

  async def _scheduled_check(self) -> None:
    try:
      async with asyncio.timeout(_CHECK_TIMEOUT.total_seconds()):
        result = await self.check_commit()
    except TimeoutError:
      log.error("[CommitChecker Error] Commit check timed out after %s", _CHECK_TIMEOUT)
      return
    if result.error_message:
      log.error("[CommitChecker Error] Commit check error: %s", result.error_message)


def _status_detail(local_status: str) -> str:
  if not local_status.strip():
    return ""
  return f" Local git status has uncommitted changes:\n{local_status}\n"
