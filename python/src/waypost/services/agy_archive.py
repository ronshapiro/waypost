"""Mark finished Antigravity (`agy`) conversations as archived.

agy keeps one `<conversation id>.pbtxt` annotation file per conversation. Writing
`archived:true` into it hides the conversation from agy's history UI, so the service's many
automated runs do not clutter it. Port of the Go `archive.go`.
"""

from __future__ import annotations

import re
import time
from collections.abc import Sequence
from pathlib import Path

from waypost.api import AgyError

_CONVERSATION_ID = re.compile(r"[A-Za-z0-9_-]+")


def default_annotation_dirs() -> list[Path]:
  base = Path.home() / ".gemini"
  return [
    base / "antigravity-cli" / "annotations",
    base / "antigravity" / "annotations",
  ]


def archive_conversation(
  conversation_id: str, annotation_dirs: Sequence[Path] | None = None
) -> None:
  """Archive the conversation in every annotation dir. Idempotent.

  Raises `AgyError` for an unsafe ID, or when it could not be written to ANY directory.
  """
  directories = default_annotation_dirs() if annotation_dirs is None else list(annotation_dirs)
  trimmed_id = conversation_id.strip()
  if not trimmed_id:
    raise AgyError("conversation ID is empty")
  if not _CONVERSATION_ID.fullmatch(trimmed_id):  # blocks directory traversal
    raise AgyError(f"invalid characters in conversation ID: {trimmed_id!r}")
  if not directories:
    raise AgyError("no annotation directories provided")

  now = time.time_ns()
  snippet = (
    f"archived:true archival_status_timestamp:"
    f"{{seconds:{now // 1_000_000_000} nanos:{now % 1_000_000_000}}}"
  )
  wrote_any = False
  last_error: OSError | None = None
  for directory in directories:
    try:
      _archive_in_directory(directory / f"{trimmed_id}.pbtxt", snippet)
      wrote_any = True
    except OSError as error:
      last_error = error
  if not wrote_any and last_error is not None:
    raise AgyError(
      f"failed to write annotation for conversation {trimmed_id}: {last_error}"
    ) from last_error


def _archive_in_directory(annotation_file: Path, snippet: str) -> None:
  annotation_file.parent.mkdir(parents=True, exist_ok=True)
  try:
    existing = annotation_file.read_text()
  except FileNotFoundError:
    annotation_file.write_text(snippet + "\n")
    return
  if "archived:true" in existing or "archived: true" in existing:
    return
  stripped = existing.strip()
  annotation_file.write_text((f"{stripped} {snippet}" if stripped else snippet) + "\n")
