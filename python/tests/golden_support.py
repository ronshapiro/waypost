"""Shared helpers for the golden tests (fixtures written by the Go `TestGolden*` tests)."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from waypost.api import IncomingMessage, MediaAttachment, MediaType

GOLDEN = Path(__file__).resolve().parent / "golden"
REPO_ROOT = GOLDEN.parents[2]
GO_ASSETS = "python/tests/golden/assets"


def load(name: str) -> Any:
  return json.loads((GOLDEN / f"{name}.json").read_text(encoding="utf-8"))


def names(cases: list[dict]) -> list[str]:
  return [case["name"] for case in cases]


def localize(text: str) -> str:
  """Fixtures name asset files relative to the repo root; make them absolute."""
  return text.replace(GO_ASSETS, str(REPO_ROOT / GO_ASSETS))


def to_incoming(raw: dict) -> IncomingMessage:
  media = None
  if raw["media_type"] or raw["file_name"]:
    media = MediaAttachment(
      path=localize(raw["media_path"]),
      media_type=MediaType(raw["media_type"]),
      mime_type=raw["mime_type"],
      file_name=raw["file_name"],
    )
  return IncomingMessage(
    id=raw["id"],
    chat_jid="",
    group_name="",
    sender_jid=raw["sender_jid"],
    sender_name=raw["sender_name"],
    sender_phone=raw["sender_phone"],
    timestamp=datetime.fromisoformat(raw["timestamp"]),
    text=raw["text"],
    media=media,
    download_error=raw["download_error"] or None,
  )
