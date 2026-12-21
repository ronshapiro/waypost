"""`pair_account` ends on a scan, and also gives up when no new QR code arrives."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import Path

from waypost.whatsapp.backend import BackendListener
from waypost.whatsapp.pairing import pair_account

SHORT_IDLE = timedelta(milliseconds=200)


class FakePairingBackend:
  """Shows the given QR codes; `scan_after` codes (if set) are followed by a connection.

  Like neonize, `wait_connect_finished` never returns on its own.
  """

  def __init__(self, codes: list[bytes], *, scan_after: int | None = None) -> None:
    self.codes = codes
    self.scan_after = scan_after
    self.stopped = False
    self._on_qr: Callable[[bytes], Awaitable[None]] | None = None
    self._listener: BackendListener | None = None
    self._task: asyncio.Task[None] | None = None

  def set_qr_callback(self, callback: Callable[[bytes], Awaitable[None]]) -> None:
    self._on_qr = callback

  def set_listener(self, listener: BackendListener) -> None:
    self._listener = listener

  async def connect(self) -> None:
    self._task = asyncio.create_task(self._run())

  async def _run(self) -> None:
    assert self._on_qr is not None and self._listener is not None
    for shown, code in enumerate(self.codes, start=1):
      await self._on_qr(code)
      if shown == self.scan_after and self._listener.on_connected is not None:
        await self._listener.on_connected()
        return
      await asyncio.sleep(0.05)

  async def wait_connect_finished(self) -> None:
    await asyncio.Event().wait()

  async def stop(self) -> None:
    self.stopped = True
    if self._task is not None:
      self._task.cancel()


async def run_pairing(backend: FakePairingBackend, tmp_path: Path, shown: list[str]) -> bool:
  return await asyncio.wait_for(
    pair_account(
      "primary",
      str(tmp_path / "whatsapp.db"),
      "waypost",
      qr_directory=tmp_path,
      show=shown.append,
      qr_idle_timeout=SHORT_IDLE,
      backend=backend,
    ),
    timeout=5,
  )


async def test_gives_up_when_no_new_code_arrives(tmp_path: Path) -> None:
  backend = FakePairingBackend([b"code-1", b"code-2", b"code-3"])
  shown: list[str] = []

  assert await run_pairing(backend, tmp_path, shown) is False

  assert any("expired before it was scanned" in line for line in shown)
  assert backend.stopped
  assert (tmp_path / "whatsapp_py_primary_qr.png").exists()


async def test_succeeds_when_a_code_is_scanned(tmp_path: Path, monkeypatch) -> None:
  monkeypatch.setattr("waypost.whatsapp.pairing._FLUSH_SECONDS", 0)
  backend = FakePairingBackend([b"code-1", b"code-2"], scan_after=2)
  shown: list[str] = []

  assert await run_pairing(backend, tmp_path, shown) is True

  assert any("Paired and connected" in line for line in shown)
  assert backend.stopped
