"""Right-to-left detection for message text. Port of `rtl.go`."""

from __future__ import annotations

import re
import unicodedata

# `[^ \t\n\f\r...]` spells out Go's ASCII-only `\s`, so Unicode whitespace behaves the same.
_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]+\)")
_AUTO_LINK = re.compile(r"<https?://[^>]+>")
_URL = re.compile(r"(?:https?|ftp)://[^ \t\n\f\r<>\"'`]+")
_WWW = re.compile(r"\bwww\.[^ \t\n\f\r<>\"'`]+", re.ASCII)


def strip_urls(text: str) -> str:
  """Remove URLs but keep the anchor text of markdown links."""
  text = _MD_LINK.sub(r"\1", text)
  text = _AUTO_LINK.sub("", text)
  text = _URL.sub("", text)
  return _WWW.sub("", text)


def determine_direction(text: str) -> tuple[str, bool]:
  """Return ("rtl" | "ltr", True), or ("", False) when no letters remain after URL stripping."""
  rtl = ltr = 0
  for ch in strip_urls(text):
    # Only letters and marks carry direction; digits, spaces, symbols and emoji are ignored.
    if unicodedata.category(ch)[0] not in ("L", "M"):
      continue
    bidi_class = unicodedata.bidirectional(ch)
    if bidi_class in ("R", "AL"):
      rtl += 1
    elif bidi_class == "L":
      ltr += 1
  if rtl == 0 and ltr == 0:
    return "", False
  return ("rtl" if rtl > ltr else "ltr"), True


def is_majority_rtl(text: str) -> bool:
  direction, ok = determine_direction(text)
  return ok and direction == "rtl"
