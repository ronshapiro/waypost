"""`waypost pair`: link a new device by scanning a QR code. Port of Go's `-pair-account`.

Prints the QR in the terminal and also writes `whatsapp_py_<account>_qr.png` (copied to
`$ANTIGRAVITY_ARTIFACT_DIR` if set), refreshed whenever the code rotates. Unlike the Go
service this never loops forever: when every QR code has expired, it gives up and returns False.

neonize does not report the end of the QR codes: its Go side prints "Login event: timeout" and
then blocks until the process is interrupted. So "expired" means no new code arrived within
`QR_IDLE_TIMEOUT` (whatsmeow shows the first code for 60s and each later one for 20s).
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import segno

from waypost.whatsapp.account import sanitize_account_name
from waypost.whatsapp.backend import BackendListener
from waypost.whatsapp.neonize_backend import NeonizeBackend, is_session_stored

log = logging.getLogger(__name__)

_FLUSH_SECONDS = 3.0  # lets receipts and sync events settle before disconnecting
QR_IDLE_TIMEOUT = timedelta(seconds=90)


def qr_file_name(account_name: str) -> str:
  return f"whatsapp_py_{sanitize_account_name(account_name)}_qr.png"


def save_qr_png(data: bytes, account_name: str, directory: Path, artifact_dir: Path | None) -> Path:
  """Write the QR as a PNG into `directory`, and copy it into `artifact_dir` if that exists."""
  path = directory / qr_file_name(account_name)
  segno.make_qr(data).save(str(path), scale=8)
  if artifact_dir is not None and artifact_dir.is_dir():
    shutil.copyfile(path, artifact_dir / path.name)
  return path


async def pair_account(
  account_name: str,
  db_path: str,
  device_name: str,
  *,
  qr_directory: Path = Path("."),
  artifact_dir: Path | None = None,
  show: Callable[[str], None] = print,
  qr_idle_timeout: timedelta = QR_IDLE_TIMEOUT,
  backend: Any = None,
) -> bool:
  """Pair `account_name` (or confirm it is already paired). True once paired and connected.

  `backend` is for tests; it defaults to a `NeonizeBackend` on `db_path`.
  """
  if backend is None:
    if is_session_stored(db_path):
      show(f"[{account_name}] Already paired (session found in {db_path}).")
      return True
    backend = NeonizeBackend(db_path, account_name, device_name)

  connected = asyncio.Event()
  qr_shown = asyncio.Event()

  async def on_connected() -> None:
    connected.set()

  async def on_qr(data: bytes) -> None:
    show(segno.make_qr(data).terminal(compact=True) or "")
    path = save_qr_png(data, account_name, qr_directory, artifact_dir)
    show(f"[{account_name}] Scan the QR code (WhatsApp > Linked Devices). Also saved to {path}")
    qr_shown.set()

  async def wait_until_codes_stop() -> None:
    """Returns once no new QR code has arrived for `qr_idle_timeout`."""
    while True:
      try:
        await asyncio.wait_for(qr_shown.wait(), qr_idle_timeout.total_seconds())
      except TimeoutError:
        return
      qr_shown.clear()

  backend.set_qr_callback(on_qr)
  backend.set_listener(BackendListener(on_connected=on_connected))
  await backend.connect()
  try:
    connected_wait = asyncio.ensure_future(connected.wait())
    finished_wait = asyncio.ensure_future(backend.wait_connect_finished())
    codes_stopped_wait = asyncio.ensure_future(wait_until_codes_stop())
    done, pending = await asyncio.wait(
      {connected_wait, finished_wait, codes_stopped_wait}, return_when=asyncio.FIRST_COMPLETED
    )
    for task in pending:
      task.cancel()
    if connected_wait not in done:
      show(f"[{account_name}] The QR code expired before it was scanned. Run the command again.")
      return False
    show(f"[{account_name}] Paired and connected!")
    await asyncio.sleep(_FLUSH_SECONDS)
    return True
  finally:
    await backend.stop()
