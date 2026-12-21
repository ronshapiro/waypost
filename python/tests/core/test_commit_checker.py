"""Ports commit_checker_test.go (the config cases are in test_config.py)."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from fakes import FakeGit, RecordingAlerts
from waypost import commit_checker as commit_checker_module
from waypost.commit_checker import CommitChecker, commits_match
from waypost.config import AppConfig
from waypost.scheduler import DailyScheduler
from waypost.services.git import (
  GitCli,
  GitError,
  RunningCommit,
  extract_github_repository,
  git_environment,
)
from waypost.tasks import TaskTracker

COMMIT = "62ead43bbdcbd062cfb97b65b53b15705afe90b5"


@pytest.mark.parametrize(
  ("running", "remote", "expected"),
  [
    (COMMIT, COMMIT, True),
    (COMMIT.upper(), COMMIT, True),
    ("62ead43", COMMIT, True),
    (COMMIT, "62ead43", True),
    (COMMIT, "279ba99000000000000000000000000000000000", False),
    ("", COMMIT, False),
    (COMMIT, "", False),
  ],
)
def test_commits_match(running: str, remote: str, expected: bool):
  assert commits_match(running, remote) is expected


@pytest.mark.parametrize(
  ("url", "expected"),
  [
    ("https://github.com/ronshapiro/waypost.git", "ronshapiro/waypost"),
    ("https://github.com/ronshapiro/waypost", "ronshapiro/waypost"),
    ("git@github.com:ronshapiro/waypost.git", "ronshapiro/waypost"),
    ("https://gitlab.com/some/repo.git", ""),
    ("", ""),
  ],
)
def test_extract_github_repository(url: str, expected: str):
  assert extract_github_repository(url) == expected


def make_checker(
  git: FakeGit, running: RunningCommit | Exception
) -> tuple[CommitChecker, RecordingAlerts]:
  alerts = RecordingAlerts()

  async def running_commit() -> RunningCommit:
    if isinstance(running, Exception):
      raise running
    return running

  return CommitChecker(AppConfig(), git, running_commit, alerts), alerts


async def test_check_commit_match():
  git = FakeGit(remote=COMMIT)
  checker, alerts = make_checker(git, RunningCommit(COMMIT, dirty=False))
  result = await checker.check_commit()
  assert result.matches and not result.is_dirty_build and result.ok
  assert alerts.reports == []
  assert git.remote_calls == [("https://github.com/ronshapiro/waypost.git", "main")]


async def test_check_commit_mismatch():
  git = FakeGit(remote="2" * 40, status=" M handler.go\n?? untracked.txt")
  checker, alerts = make_checker(git, RunningCommit("1" * 40, dirty=False))
  result = await checker.check_commit()
  assert not result.matches and not result.ok
  [(level, source, context, message)] = alerts.reports
  assert (level, source, context) == ("error", "CommitChecker", "GitSync")
  assert message == (
    f"Running commit ({'1' * 40}) does not match latest GitHub commit ({'2' * 40}) on main. "
    "Local git status has uncommitted changes:\n M handler.go\n?? untracked.txt\n"
    "The main branch locally is dirty and needs to be cleaned."
  )


async def test_check_commit_dirty_build():
  checker, alerts = make_checker(FakeGit(remote=COMMIT), RunningCommit(COMMIT, dirty=True))
  result = await checker.check_commit()
  assert result.matches and result.is_dirty_build and not result.ok
  [(level, _, _, message)] = alerts.reports
  assert level == "error"
  assert "built from a dirty working tree" in message


async def test_check_commit_running_commit_error():
  checker, alerts = make_checker(FakeGit(remote=COMMIT), GitError("no checkout"))
  result = await checker.check_commit()
  assert result.error_message == "Could not determine running commit: no checkout"
  assert [(level, context) for level, _, context, _ in alerts.reports] == [("warning", "Local")]


async def test_check_commit_remote_commit_error():
  checker, alerts = make_checker(
    FakeGit(remote=COMMIT, remote_error="network timeout"), RunningCommit(COMMIT, False)
  )
  result = await checker.check_commit()
  assert "network timeout" in result.error_message
  assert result.running_commit == COMMIT
  assert [(level, context) for level, _, context, _ in alerts.reports] == [("warning", "GitHub")]


async def test_scheduler_runs_the_startup_check_and_stops(monkeypatch: pytest.MonkeyPatch):
  from datetime import timedelta

  monkeypatch.setattr(commit_checker_module, "_STARTUP_DELAY", timedelta(seconds=0.01))
  git = FakeGit(remote=COMMIT)
  checker, _ = make_checker(git, RunningCommit(COMMIT, False))
  tracker = TaskTracker()
  scheduler = DailyScheduler(tracker)
  checker.start(scheduler, tracker)
  await asyncio.sleep(0.05)
  assert await tracker.wait(1)
  assert len(git.remote_calls) == 1
  await checker.stop()
  await scheduler.stop()


async def test_stop_cancels_a_pending_startup_check():
  git = FakeGit(remote=COMMIT)
  checker, _ = make_checker(git, RunningCommit(COMMIT, False))
  tracker = TaskTracker()
  scheduler = DailyScheduler(tracker)
  checker.start(scheduler, tracker)
  await checker.stop()
  await scheduler.stop()
  assert git.remote_calls == []


# --- GitCli against real (local) repositories ------------------------------------------------


def git(cwd: Path, *arguments: str) -> str:
  """Run git on the temp repo only. The clean environment matters: under the pre-commit hook,
  GIT_DIR/GIT_INDEX_FILE point at the real repository, and git would act on that instead."""
  identity = ["-c", "user.email=test@example.com", "-c", "user.name=Test"]
  return subprocess.run(
    ["git", *identity, *arguments],
    cwd=cwd,
    env=git_environment(),
    check=True,
    capture_output=True,
    text=True,
  ).stdout.strip()


@pytest.fixture
def repository(tmp_path: Path) -> Path:
  repo = tmp_path / "repo"
  repo.mkdir()
  git(repo, "init", "-q", "-b", "main")
  (repo / "file.txt").write_text("one\n")
  git(repo, "add", ".")
  git(repo, "commit", "-q", "-m", "first")
  return repo


async def test_git_cli_running_commit_and_dirty_state(repository: Path):
  head = git(repository, "rev-parse", "HEAD")
  cli = GitCli(str(repository / "."))
  assert await cli.running_commit() == RunningCommit(head, dirty=False)
  (repository / "file.txt").write_text("changed\n")
  assert await cli.running_commit() == RunningCommit(head, dirty=True)
  assert await cli.local_status(str(repository)) == "M file.txt"


async def test_git_cli_remote_commit_from_a_local_remote(repository: Path):
  head = git(repository, "rev-parse", "HEAD")
  cli = GitCli(str(repository))
  assert await cli.remote_commit(str(repository), "main") == head
  with pytest.raises(GitError, match="no commit hash returned"):
    await cli.remote_commit(str(repository), "no-such-branch")


async def test_git_cli_outside_a_checkout(tmp_path: Path):
  with pytest.raises(GitError, match="could not read the git checkout"):
    await GitCli(str(tmp_path)).running_commit()


async def test_git_cli_ignores_hook_repository_variables(
  repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
  """Git hooks export GIT_DIR / GIT_INDEX_FILE; GitCli must still read the repo in its cwd."""
  decoy = tmp_path / "decoy"
  decoy.mkdir()
  git(decoy, "init", "-q", "-b", "main")
  monkeypatch.setenv("GIT_DIR", str(decoy / ".git"))
  monkeypatch.setenv("GIT_INDEX_FILE", str(decoy / ".git" / "index"))
  head = git(repository, "rev-parse", "HEAD")  # the helper strips them too
  assert await GitCli(str(repository)).running_commit() == RunningCommit(head, dirty=False)
