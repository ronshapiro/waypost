"""Read a secret from the macOS Keychain (`security find-generic-password -w`)."""

from __future__ import annotations

from datetime import timedelta

from waypost.services.process import CommandError, run_command

_TIMEOUT = timedelta(seconds=30)


class KeychainError(Exception):
  pass


async def read_generic_password(account: str, service: str) -> str:
  try:
    output = await run_command(
      ["security", "find-generic-password", "-a", account, "-s", service, "-w"],
      timeout=_TIMEOUT,
    )
  except CommandError as error:
    raise KeychainError(f"keychain lookup ({account}/{service}) failed: {error}") from error
  return output.strip()
