"""Golden tests for `waypost.whatsapp.message`, against protos built by Go.

Ports `pkg/message/message_test.go`; fixtures come from `pkg/message/golden_test.go`
(`go test ./pkg/message -run TestGolden -update-golden`).
"""

import json
from pathlib import Path

import pytest
from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import FutureProofMessage, Message

from waypost.api import MediaType
from waypost.whatsapp.message import (
  ExtractedReaction,
  extension,
  extract,
  extract_reaction,
  extract_summary,
  unwrap,
)

DATA = json.loads(
  (Path(__file__).resolve().parents[1] / "golden" / "message.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("case", DATA["extract"], ids=[c["name"] for c in DATA["extract"]])
def test_extract_golden(case):
  msg = Message.FromString(bytes.fromhex(case["proto_hex"]))
  got = extract(msg)
  want = case["extracted"]
  assert got.text == want["text"]
  assert got.media_kind == want["media_kind"]
  assert (got.media_type.value if got.media_type else "") == want["media_type"]
  assert got.mime_type == want["mime_type"]
  assert got.file_name == want["file_name"]
  assert got.has_media == want["has_media"]
  assert got.quoted_message_id == want["quoted_message_id"]
  assert got.quoted_sender == want["quoted_sender"]
  assert got.quoted_text == want["quoted_text"]
  assert extract_summary(msg) == case["summary"]


@pytest.mark.parametrize("case", DATA["extension"], ids=[c["name"] for c in DATA["extension"]])
def test_extension_golden(case):
  media_type = MediaType(case["media_type"]) if case["media_type"] else None
  assert extension(media_type, case["mime"], case["file_name"]) == case["ext"]


def test_unwrap_none_and_plain():
  assert unwrap(None) is None
  plain = Message(conversation="hi")
  assert unwrap(plain) is plain


def test_extract_summary_none():
  assert extract_summary(None) == "[Media/Other Message]"


def test_extract_reaction():
  assert extract_reaction(None) is None
  assert extract_reaction(Message(conversation="plain")) is None

  direct = Message()
  direct.reactionMessage.key.ID = "target_1"
  direct.reactionMessage.text = "👍"
  assert extract_reaction(direct) == ExtractedReaction("target_1", "👍")

  wrapped = Message(ephemeralMessage=FutureProofMessage(message=direct))
  assert extract_reaction(wrapped) == ExtractedReaction("target_1", "👍")

  removal = Message()
  removal.reactionMessage.key.ID = "target_1"
  removal.reactionMessage.text = ""
  assert extract_reaction(removal) == ExtractedReaction("target_1", "")

  missing_key = Message()
  missing_key.reactionMessage.text = "👍"
  assert extract_reaction(missing_key) is None
