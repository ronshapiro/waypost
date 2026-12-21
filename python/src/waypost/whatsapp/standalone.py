"""Connect one already-paired account outside the service, for the dev tools.

`waypost findgroup` (when the service is not running) and `waypost inspect` use it.
Pairing is not done here: an unpaired session is an error that points to `waypost pair`.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

from waypost.whatsapp.backend import BackendListener
from waypost.whatsapp.neonize_backend import NeonizeBackend, is_session_stored

_CONNECT_TIMEOUT = timedelta(seconds=30)


class StandaloneConnectError(Exception):
  pass


async def connect_existing_session(
  db_path: str,
  account_name: str,
  device_name: str,
  listener: BackendListener | None = None,
  timeout: timedelta = _CONNECT_TIMEOUT,
) -> NeonizeBackend:
  """A connected backend for `db_path`. The caller must `await backend.stop()` when done."""
  if not is_session_stored(db_path):
    raise StandaloneConnectError(
      f"Device store at {db_path} is empty or not logged in. "
      f"Run: waypost pair --account {account_name.lower()}"
    )
  listener = listener or BackendListener()
  connected = asyncio.Event()
  previous_on_connected = listener.on_connected

  async def on_connected() -> None:
    connected.set()
    if previous_on_connected is not None:
      await previous_on_connected()

  listener.on_connected = on_connected
  backend = NeonizeBackend(db_path, account_name, device_name)
  backend.set_listener(listener)
  await backend.connect()
  try:
    await asyncio.wait_for(connected.wait(), timeout.total_seconds())
  except TimeoutError:
    await backend.stop()
    raise StandaloneConnectError(
      f"account {account_name!r} did not connect within {timeout.total_seconds():g}s"
    ) from None
  return backend
