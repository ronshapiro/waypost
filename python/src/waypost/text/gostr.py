"""String helpers that reproduce Go's `html.EscapeString` and `%q` byte-for-byte.

The golden tests compare against output produced by the Go service, so these must not be
swapped for `html.escape` (which writes `&quot;`/`&#x27;`) or `json.dumps`.
"""

from __future__ import annotations

_HTML_ESCAPES = str.maketrans({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&#34;", "'": "&#39;"})

_QUOTE_ESCAPES = {
  "\a": "\\a",
  "\b": "\\b",
  "\f": "\\f",
  "\n": "\\n",
  "\r": "\\r",
  "\t": "\\t",
  "\v": "\\v",
  "\\": "\\\\",
  '"': '\\"',
}


def escape_html(text: str) -> str:
  """Go's `html.EscapeString`."""
  return text.translate(_HTML_ESCAPES)


def quote_string(text: str) -> str:
  """Go's `%q` / `strconv.Quote` for a string."""
  out = ['"']
  for ch in text:
    if ch in _QUOTE_ESCAPES:
      out.append(_QUOTE_ESCAPES[ch])
    elif ch.isprintable():
      out.append(ch)
    elif ord(ch) < 0x80:
      out.append(f"\\x{ord(ch):02x}")
    elif ord(ch) < 0x10000:
      out.append(f"\\u{ord(ch):04x}")
    else:
      out.append(f"\\U{ord(ch):08x}")
  out.append('"')
  return "".join(out)


def go_duration(seconds: int) -> str:
  """Go's `time.Duration.String()` for a whole number of seconds (e.g. 90 -> "1m30s")."""
  if seconds == 0:
    return "0s"
  sign = "-" if seconds < 0 else ""
  seconds = abs(seconds)
  hours, rest = divmod(seconds, 3600)
  minutes, secs = divmod(rest, 60)
  if hours:
    return f"{sign}{hours}h{minutes}m{secs}s"
  if minutes:
    return f"{sign}{minutes}m{secs}s"
  return f"{sign}{secs}s"


def round_half_away(value: float) -> int:
  """Go's `Duration.Round` rounds halves away from zero; Python's `round` rounds to even."""
  return int(value + 0.5) if value >= 0 else -int(-value + 0.5)
