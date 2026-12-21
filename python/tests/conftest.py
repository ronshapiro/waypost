"""Global pytest fixtures and safeguards for waypost."""

import asyncio
import subprocess
from pathlib import Path

import pytest

FORBIDDEN_BINARIES = {"gog"}


def _check_forbidden_command(
  executable_or_argument: object, all_arguments: tuple[object, ...]
) -> str | None:
  base_name = Path(str(executable_or_argument)).name.lower()
  if base_name in FORBIDDEN_BINARIES:
    return f"Invocation of real '{base_name}' binary is forbidden in tests: {all_arguments}"
  arguments_as_strings = [str(argument).lower() for argument in all_arguments]
  if "calendar" in arguments_as_strings:
    return f"Subprocess execution with 'calendar' is forbidden in tests: {all_arguments}"
  return None


@pytest.fixture(autouse=True)
def prevent_real_gog_and_calendar_calls(monkeypatch: pytest.MonkeyPatch) -> None:
  """Autouse fixture ensuring no tests invoke the real `gog` CLI or make calendar subprocess calls."""
  original_asyncio_exec = asyncio.create_subprocess_exec
  original_asyncio_shell = asyncio.create_subprocess_shell
  original_popen_init = subprocess.Popen.__init__

  async def guarded_asyncio_create_subprocess_exec(
    program: object, *arguments: object, **keyword_arguments: object
  ) -> asyncio.subprocess.Process:
    full_arguments = (program, *arguments)
    forbidden_reason = _check_forbidden_command(program, full_arguments)
    if forbidden_reason is not None:
      raise RuntimeError(forbidden_reason)
    return await original_asyncio_exec(program, *arguments, **keyword_arguments)  # type: ignore[arg-type]

  async def guarded_asyncio_create_subprocess_shell(
    command_string: object, **keyword_arguments: object
  ) -> asyncio.subprocess.Process:
    normalized_command = str(command_string).lower()
    if "calendar" in normalized_command or "gog" in normalized_command:
      raise RuntimeError(f"Shell subprocess with gog or calendar is forbidden: {command_string}")
    return await original_asyncio_shell(command_string, **keyword_arguments)  # type: ignore[arg-type]

  def guarded_popen_init(
    self: subprocess.Popen[str],
    command_arguments: object,
    *positional_arguments: object,
    **keyword_arguments: object,
  ) -> None:
    if isinstance(command_arguments, (list, tuple)) and command_arguments:
      forbidden_reason = _check_forbidden_command(command_arguments[0], tuple(command_arguments))
      if forbidden_reason is not None:
        raise RuntimeError(forbidden_reason)
    elif isinstance(command_arguments, str):
      normalized_command = command_arguments.lower()
      if "calendar" in normalized_command or "gog" in normalized_command:
        raise RuntimeError(f"Subprocess with gog or calendar is forbidden: {command_arguments}")
    original_popen_init(self, command_arguments, *positional_arguments, **keyword_arguments)  # type: ignore[arg-type]

  monkeypatch.setattr(asyncio, "create_subprocess_exec", guarded_asyncio_create_subprocess_exec)
  monkeypatch.setattr(asyncio, "create_subprocess_shell", guarded_asyncio_create_subprocess_shell)
  monkeypatch.setattr(subprocess.Popen, "__init__", guarded_popen_init)
