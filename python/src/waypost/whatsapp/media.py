"""Media handling for the router: download to a temp file, one copy per action that needs it.

The core owns these temp files: it deletes them after the action's `handle` returns
(a deliberate improvement over Go, where each action cleaned up its own).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import tempfile
from pathlib import Path

from waypost.whatsapp.backend import WhatsAppBackend, WhatsAppDownloadError
from waypost.whatsapp.message import ExtractedMessage, extension

log = logging.getLogger(__name__)


def _write_temp_file(prefix: str, suffix: str, data: bytes) -> str:
  descriptor, path = tempfile.mkstemp(prefix=prefix, suffix=suffix)
  try:
    with os.fdopen(descriptor, "wb") as handle:
      handle.write(data)
  except BaseException:
    with contextlib.suppress(OSError):
      os.remove(path)
    raise
  return path


async def download_to_temp_file(backend: WhatsAppBackend, extracted: ExtractedMessage) -> str:
  """Download the message's media into a temp file and return its path.

  Raises `WhatsAppDownloadError` (including for attachment kinds that cannot be downloaded).
  """
  if extracted.media_msg is None:
    raise WhatsAppDownloadError("unsupported attachment type; attachment could not be downloaded")
  try:
    data = await backend.download_media(extracted.media_kind, extracted.media_msg)
  except WhatsAppDownloadError:
    raise
  except Exception as error:
    raise WhatsAppDownloadError(f"failed to download media from whatsapp: {error}") from error
  suffix = extension(extracted.media_type, extracted.mime_type, extracted.file_name)
  return await asyncio.to_thread(_write_temp_file, "whatsapp_media_", suffix, data)


def _copy_temp_file(source: str) -> str:
  descriptor, path = tempfile.mkstemp(prefix="whatsapp_media_copy_", suffix=Path(source).suffix)
  os.close(descriptor)
  shutil.copyfile(source, path)
  return path


def prepare_action_media_paths(media_path: str, needs_media: list[bool]) -> list[str | None]:
  """Give each action that needs the media its own file (first gets the original).

  `needs_media[i]` says whether action `i` needs it. If none do, the file is deleted.
  """
  paths: list[str | None] = [None] * len(needs_media)
  if not media_path:
    return paths
  original_used = False
  for index, needed in enumerate(needs_media):
    if not needed:
      continue
    if not original_used:
      paths[index] = media_path
      original_used = True
      continue
    try:
      paths[index] = _copy_temp_file(media_path)
    except OSError as error:
      log.error("[Handler Error] Failed to copy media for action %d: %s", index, error)
  if not original_used:
    with contextlib.suppress(OSError):
      os.remove(media_path)
  return paths
