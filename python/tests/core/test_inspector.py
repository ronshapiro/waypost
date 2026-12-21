"""The `waypost inspect` message card (cmd/inspector had no tests)."""

from datetime import UTC, datetime

from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message

from fakes import FakeBackend
from waypost.inspector import (
  format_message_card,
  resolve_chat_name,
  truncate_field,
  wrap_text,
)
from waypost.whatsapp.backend import RawMessage


def make_message(text: str, is_group: bool = True) -> RawMessage:
  return RawMessage(
    id="M1",
    chat_jid="120363001@g.us" if is_group else "972501234567@s.whatsapp.net",
    sender_jid="972501234567@s.whatsapp.net",
    sender_alt_jid="",
    push_name="Pat",
    timestamp=datetime(2026, 3, 1, 12, 0, tzinfo=UTC),
    is_group=is_group,
    content=Message(conversation=text),
  )


def test_truncate_field_and_wrap_text():
  assert truncate_field("short", 10) == "short"
  assert truncate_field("a" * 12, 10) == "aaaaaaa..."
  assert wrap_text("abcdefg", 3) == ["abc", "def", "g"]
  assert wrap_text("", 3) == [""]


def test_card_lines_are_all_the_same_width():
  card = format_message_card(make_message("line one\nline two " + "x" * 300), "Parents")
  lines = [line for line in card.splitlines() if line]
  assert {len(line) for line in lines} == {78}
  assert "| INCOMING GROUP CHAT" in card
  assert "| Chat Name    : Parents" in card
  assert "line one line two" in card  # newlines are flattened
  assert "..." in card  # the preview is cut at 200 characters


async def test_chat_name_falls_back_to_the_jid_user():
  backend = FakeBackend(group_names={"120363001@g.us": "Parents"})
  assert await resolve_chat_name(backend, make_message("hi")) == "Parents"
  assert await resolve_chat_name(FakeBackend(), make_message("hi")) == "120363001"
  assert await resolve_chat_name(backend, make_message("hi", is_group=False)) == "972501234567"
