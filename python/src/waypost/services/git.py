"""git and GitHub lookups for the commit checker. Port of the `Default*` functions in
`commit_checker.go`.

The Go service read its commit from the binary's build info. This service runs from a git
checkout, so the running commit is `git rev-parse HEAD` of that checkout, recorded once at
startup, and a "dirty build" is a checkout with uncommitted changes at that moment.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from waypost.services.process import CommandError, run_command

DEFAULT_REPO_URL = "https://github.com/ronshapiro/waypost.git"
DEFAULT_BRANCH = "main"
# The directory of this package: git finds the checkout that contains it.
SERVICE_CHECKOUT = str(Path(__file__).resolve().parent)


# Variables that point git at a specific repository. Git sets them for hooks, so a check run
# from inside a hook (e.g. the test suite in pre-commit) would otherwise inspect, or change,
# the hook's repository instead of the one in `cwd`.
REPOSITORY_ENVIRONMENT_VARIABLES = (
  "GIT_DIR",
  "GIT_WORK_TREE",
  "GIT_INDEX_FILE",
  "GIT_COMMON_DIR",
  "GIT_OBJECT_DIRECTORY",
  "GIT_ALTERNATE_OBJECT_DIRECTORIES",
  "GIT_PREFIX",
)


class GitError(Exception):
  pass


def git_environment() -> dict[str, str]:
  """The current environment minus `REPOSITORY_ENVIRONMENT_VARIABLES`."""
  return {
    name: value
    for name, value in os.environ.items()
    if name not in REPOSITORY_ENVIRONMENT_VARIABLES
  }


async def _git(arguments: list[str], cwd: str | None = None) -> str:
  return await run_command(["git", *arguments], cwd=cwd, env=git_environment())


@dataclass(frozen=True)
class RunningCommit:
  commit: str
  dirty: bool


class GitClient(Protocol):
  async def running_commit(self) -> RunningCommit: ...

  async def remote_commit(self, repo_url: str, branch: str) -> str: ...

  async def local_status(self, repo_path: str) -> str: ...


class GitCli(GitClient):
  def __init__(self, checkout: str = SERVICE_CHECKOUT) -> None:
    self.checkout = checkout

  async def running_commit(self) -> RunningCommit:
    """HEAD of the checkout the service runs from, and whether it has uncommitted changes."""
    try:
      commit = (await _git(["rev-parse", "HEAD"], cwd=self.checkout)).strip()
      status = await _git(["status", "--porcelain"], cwd=self.checkout)
    except CommandError as error:
      raise GitError(f"could not read the git checkout at {self.checkout}: {error}") from error
    if not commit:
      raise GitError(f"git rev-parse HEAD returned nothing in {self.checkout}")
    return RunningCommit(commit, bool(status.strip()))

  async def remote_commit(self, repo_url: str, branch: str) -> str:
    """The branch's latest commit: `git ls-remote`, falling back to `gh api`."""
    repo_url = repo_url.strip() or DEFAULT_REPO_URL
    branch = branch.strip() or DEFAULT_BRANCH
    reference = f"refs/heads/{branch}"

    ls_remote_error: CommandError | None = None
    try:
      output = await _git(["ls-remote", repo_url, reference])
    except CommandError as error:
      ls_remote_error = error
    else:
      for line in output.splitlines():
        tokens = line.split()
        if tokens and len(tokens[0]) >= 7:
          return tokens[0]

    repository = extract_github_repository(repo_url)
    if repository:
      endpoint = f"repos/{repository}/commits/{branch}"
      try:
        sha = (await run_command(["gh", "api", endpoint, "--jq", ".sha"])).strip()
      except CommandError:
        sha = ""
      if len(sha) >= 7:
        return sha

    if ls_remote_error is not None:
      raise GitError(
        f"failed to fetch remote commit from {repo_url} ({reference}): {ls_remote_error}"
      )
    raise GitError(f"no commit hash returned for {reference} at {repo_url}")

  async def local_status(self, repo_path: str) -> str:
    """`git status --porcelain` of `repo_path` (default: the current directory)."""
    try:
      output = await _git(["status", "--porcelain"], cwd=repo_path.strip() or ".")
    except CommandError as error:
      raise GitError(str(error)) from error
    return output.strip()


def extract_github_repository(repo_url: str) -> str:
  """ "owner/repo" from an https or ssh GitHub URL, or "" for anything else."""
  cleaned = repo_url.strip().removesuffix(".git")
  for marker in ("github.com/", "github.com:"):
    if marker in cleaned:
      return cleaned.split(marker, 1)[1].strip("/")
  return ""
