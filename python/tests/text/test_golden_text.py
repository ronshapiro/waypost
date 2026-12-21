"""Golden tests against fixtures written by the Go `golden_test.go` (see plan §8.2).

Regenerate the fixtures with `go test -run TestGolden -update-golden .` from the repo root.
"""

import json
from pathlib import Path

import pytest

from waypost.text.html import first_paragraph_direction, render_markdown_to_html
from waypost.text.rtl import determine_direction, is_majority_rtl, strip_urls

GOLDEN = Path(__file__).resolve().parents[1] / "golden"


def load(name: str) -> list[dict]:
  return json.loads((GOLDEN / f"{name}.json").read_text(encoding="utf-8"))


RTL = load("rtl")
HTML = load("markdown_html")


@pytest.mark.parametrize("case", RTL, ids=[c["name"] for c in RTL])
def test_rtl_golden(case):
  text, want = case["input"], case["output"]
  assert determine_direction(text) == (want["direction"], want["ok"])
  assert is_majority_rtl(text) == want["majority_rtl"]
  assert strip_urls(text) == want["stripped"]
  assert first_paragraph_direction(text) == want["first_paragraph_direction"]


@pytest.mark.parametrize("case", HTML, ids=[c["name"] for c in HTML])
def test_markdown_html_golden(case):
  inp = case["input"]
  if "sender_phone" in inp:
    got = render_markdown_to_html(inp["sender_name"], inp["sender_phone"], inp["text"])
  else:
    got = render_markdown_to_html(inp["sender_name"], inp["text"])
  assert got == case["output"]
