"""Run a short command and return its stdout. Used by the git and keychain helpers.

gog and agy have their own runners (they need stdin, merged stderr, or archiving); this one is
for small read-only commands such as `git rev-parse HEAD`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from datetime import timedelta

DEFAULT_TIMEOUT = timedelta(minutes=2)


class CommandError(Exception):
  """The command could not start, exited non-zero, or timed out."""


async def run_command(
  arguments: Sequence[str],
  cwd: str | None = None,
  timeout: timedelta = DEFAULT_TIMEOUT,
  env: Mapping[str, str] | None = None,
) -> str:
  """stdout of `arguments`. Raises `CommandError`; the process is killed on timeout/cancel."""
  description = " ".join(arguments[:2])
  try:
    process = await asyncio.create_subprocess_exec(
      *arguments,
      cwd=cwd,
      env=env,
      stdin=asyncio.subprocess.DEVNULL,
      stdout=asyncio.subprocess.PIPE,
      stderr=asyncio.subprocess.PIPE,
    )
  except OSError as error:
    raise CommandError(f"{description} failed to start: {error}") from error
  try:
    stdout, stderr = await asyncio.wait_for(process.communicate(), timeout.total_seconds())
  except TimeoutError:
    await _kill(process)
    raise CommandError(f"{description} timed out after {timeout.total_seconds():g}s") from None
  except asyncio.CancelledError:
    await _kill(process)
    raise
  if process.returncode != 0:
    detail = stderr.decode(errors="replace").strip()
    raise CommandError(f"{description} failed: exit status {process.returncode} ({detail})")
  return stdout.decode(errors="replace")


async def _kill(process: asyncio.subprocess.Process) -> None:
  if process.returncode is None:
    process.kill()
    await process.wait()
