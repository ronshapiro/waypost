"""Ports the BufferedMessage helper tests from batcher_test.go / handler_test.go."""

from datetime import UTC, datetime

import pytest

from waypost.api import (
  IncomingMessage,
  MediaAttachment,
  MediaType,
  extract_digits,
  format_phone_number,
)


def make_message(**overrides: object) -> IncomingMessage:
  fields: dict[str, object] = {
    "id": "m1",
    "chat_jid": "1203@g.us",
    "group_name": "Group",
    "sender_jid": "972501234567@s.whatsapp.net",
    "sender_name": "",
    "sender_phone": "",
    "timestamp": datetime(2026, 1, 1, tzinfo=UTC),
    "text": "",
  }
  fields.update(overrides)
  return IncomingMessage(**fields)  # type: ignore[arg-type]


@pytest.mark.parametrize(
  ("raw", "expected"),
  [
    ("", ""),
    ("+972501234567", "+972501234567"),
    ("972501234567", "+972501234567"),
    ("12345", "12345"),
    ("abc1234567", "abc1234567"),
    ("  972501234567 ", "+972501234567"),
  ],
)
def test_format_phone_number(raw: str, expected: str):
  assert format_phone_number(raw) == expected


def test_extract_digits():
  assert extract_digits("+972 (50) 123-4567") == "972501234567"


@pytest.mark.parametrize(
  ("overrides", "expected"),
  [
    ({"sender_name": " Alice "}, "Alice"),
    ({"sender_phone": "972501234567"}, "+972501234567"),
    ({}, "972501234567"),
    ({"sender_jid": ""}, "Unknown"),
  ],
)
def test_sender_display(overrides: dict[str, object], expected: str):
  assert make_message(**overrides).sender_display() == expected


@pytest.mark.parametrize(
  ("overrides", "expected"),
  [
    (
      {"sender_name": "Alice", "sender_phone": "972501234567"},
      "Alice (+972501234567)",
    ),
    ({"sender_name": "Alice"}, "Alice (972501234567@s.whatsapp.net)"),
    ({"sender_name": "Alice", "sender_jid": ""}, "Alice"),
    ({"sender_phone": "972501234567"}, "+972501234567"),
    ({}, "972501234567@s.whatsapp.net"),
    ({"sender_jid": ""}, "Unknown"),
  ],
)
def test_sender_with_contact_info(overrides: dict[str, object], expected: str):
  assert make_message(**overrides).sender_with_contact_info() == expected


def test_phone_digits_prefers_phone_then_jid_but_not_for_lid():
  assert make_message(sender_phone="+972 50").phone_digits() == "97250"
  assert make_message().phone_digits() == "972501234567"
  assert make_message(sender_jid="1234567890@lid").phone_digits() == ""


def test_display_body_text():
  assert make_message(text="hello").display_body_text() == "hello"
  assert make_message().display_body_text() == ""
  document = MediaAttachment("/tmp/x", MediaType.DOCUMENT, file_name="a<b>.pdf")
  assert (
    make_message(media=document).display_body_text() == "<i>(Document attached: a&lt;b&gt;.pdf)</i>"
  )
  video = MediaAttachment("/tmp/x", MediaType.VIDEO)
  assert make_message(media=video).display_body_text() == "<i>(Video attached)</i>"
  image = MediaAttachment("/tmp/x", MediaType.IMAGE)
  assert make_message(media=image).display_body_text() == ""
