"""Shared parsing helpers for Waypost core and action plugins.

Part of the public plugin API surface alongside `waypost.api`.
"""

from __future__ import annotations

import re
from datetime import time, timedelta

_DURATION_UNITS = {
  "ns": 1e-9,
  "us": 1e-6,
  "µs": 1e-6,
  "ms": 1e-3,
  "s": 1.0,
  "m": 60.0,
  "h": 3600.0,
  "d": 86400.0,
}
_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?|\.\d+)(ns|us|µs|ms|s|m|h|d)")
_HH_MM_PATTERN = re.compile(r"([0-9]{1,2}):([0-9]{2})")
_GOOGLE_DOC_MARKER = "/document/d/"


def parse_duration(value: object) -> timedelta:
  """Accept duration strings ("5s", "2m", "1h30m", "720h", "7d") with explicit units."""
  if isinstance(value, timedelta):
    return value
  if not isinstance(value, str):
    raise ValueError(f"invalid duration format {value!r} (e.g. '5s', '15m', '7d')")
  text = value.strip()
  sign = -1 if text.startswith("-") else 1
  body = text[1:] if text[:1] in ("+", "-") else text
  position = 0
  seconds = 0.0
  while position < len(body):
    match = _DURATION_PART.match(body, position)
    if match is None:
      raise ValueError(f"invalid duration format {value!r} (e.g. '5s', '15m', '7d')")
    seconds += float(match.group(1)) * _DURATION_UNITS[match.group(2)]
    position = match.end()
  if position == 0:
    raise ValueError(f"invalid duration format {value!r} (e.g. '5s', '15m', '7d')")
  return timedelta(seconds=sign * seconds)


def _parse_hh_mm(text: str) -> time | None:
  """Parse a 24-hour ASCII `HH:MM` clock string; return None if empty or malformed."""
  match = _HH_MM_PATTERN.fullmatch(text.strip())
  if match is None:
    return None
  hour, minute = int(match.group(1)), int(match.group(2))
  if hour > 23 or minute > 59:
    return None
  return time(hour, minute)


def parse_clock_time(text: str, *, field_name: str = "time") -> time:
  """Parse a 24-hour `HH:MM` clock string; raise ValueError when empty or malformed."""
  stripped = text.strip()
  if not stripped:
    raise ValueError(f"missing {field_name}")
  parsed = _parse_hh_mm(stripped)
  if parsed is None:
    raise ValueError(f"invalid {field_name} {stripped!r}: expected HH:MM format")
  return parsed


def parse_time_range(
  text: str,
  *,
  field_name: str = "time_range",
  allow_equal: bool = False,
) -> tuple[time, time]:
  """Parse a `HH:MM-HH:MM` time range; raise ValueError when malformed or inverted."""
  stripped = text.strip()
  parts = stripped.split("-")
  if len(parts) != 2:
    raise ValueError(f"invalid {field_name} {stripped!r}: expected HH:MM-HH:MM format")
  start_time = _parse_hh_mm(parts[0])
  end_time = _parse_hh_mm(parts[1])
  if start_time is None or end_time is None:
    raise ValueError(f"invalid {field_name} {stripped!r}: expected HH:MM-HH:MM format")
  if allow_equal:
    if start_time > end_time:
      raise ValueError(f"invalid {field_name} {stripped!r}: start time must not be after end time")
  elif start_time >= end_time:
    raise ValueError(f"invalid {field_name} {stripped!r}: start time must be before end time")
  return (start_time, end_time)


def extract_doc_id(raw_value: str) -> str:
  """Extract a Google Doc ID from either a full docs.google.com URL or a bare ID."""
  trimmed = raw_value.strip()
  if _GOOGLE_DOC_MARKER in trimmed:
    _, _, remainder = trimmed.partition(_GOOGLE_DOC_MARKER)
    document_id, _, _ = remainder.partition("/")
    return document_id.strip()
  return trimmed
