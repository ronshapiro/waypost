"""Tests for the `group_echo` action, config validation, media echoing, and loop prevention."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message

from fakes import (
  FakeBackend,
  FakeContext,
  FakeWhatsApp,
  RecordingAlerts,
  SentAudio,
  SentDocument,
  SentImage,
  SentVideo,
)
from waypost.actions.group_echo import GroupEchoAction, GroupEchoConfig
from waypost.api import (
  Action,
  IncomingMessage,
  MediaAttachment,
  MediaType,
  RuleInfo,
)
from waypost.app import build_registry
from waypost.config import ConfigError, Rule, load_config_data
from waypost.routing import MessageRouter
from waypost.storage import SqliteStorage
from waypost.tasks import TaskTracker
from waypost.whatsapp.backend import RawMessage
from waypost.whatsapp.contacts import ContactResolver

SOURCE_GROUP = "120363111111111111@g.us"
TARGET_GROUP = "120363222222222222@g.us"
ALT_SOURCE_GROUP = "120363333333333333@g.us"

ALICE_JID = "972501111111@s.whatsapp.net"
BOB_JID = "972502222222@s.whatsapp.net"
CHARLIE_JID = "972503333333@s.whatsapp.net"
ALICE_LID = "11111111111111@lid"

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


class _FakeAppConfig:
  def __init__(self, accounts: set[str] | None = None) -> None:
    self._accounts = accounts or {"primary"}

  @property
  def defaults(self):
    raise NotImplementedError

  @property
  def has_home_assistant(self) -> bool:
    return False

  def has_account(self, name: str) -> bool:
    return name == "primary" or name in self._accounts


def make_action(group_jid: str = SOURCE_GROUP, **options: object) -> GroupEchoAction:
  data = {
    "target_group_jid": TARGET_GROUP,
    "source_to_target": [ALICE_JID],
    **options,
  }
  config = GroupEchoConfig.model_validate(data)
  return GroupEchoAction(config, RuleInfo(group_jid, 1))


def make_message(
  *,
  chat_jid: str = SOURCE_GROUP,
  sender_jid: str = ALICE_JID,
  sender_name: str = "Alice",
  sender_phone: str = "972501111111",
  text: str = "Hello",
  media: MediaAttachment | None = None,
) -> IncomingMessage:
  return IncomingMessage(
    id="MSG1",
    chat_jid=chat_jid,
    group_name="Group",
    sender_jid=sender_jid,
    sender_name=sender_name,
    sender_phone=sender_phone,
    timestamp=NOW,
    text=text,
    media=media,
  )


# --- Config & Validation ------------------------------------------------------------------


def test_load_config_data_registers_and_parses_group_echo():
  yaml_data = {
    "rules": [
      {
        "group_jid": SOURCE_GROUP,
        "actions": [
          {
            "group_echo": {
              "target_group_jid": TARGET_GROUP,
              "source_to_target": [
                ALICE_JID,
                {"jid": BOB_JID, "prefix": "*{name} ({phone}):* "},
              ],
              "target_to_source": [
                {"jid": CHARLIE_JID, "format": "[{display}] "},
              ],
            }
          }
        ],
      }
    ]
  }
  loaded = load_config_data(yaml_data, build_registry())
  assert len(loaded.rules) == 1
  action = loaded.rules[0].actions[0]
  assert isinstance(action, GroupEchoAction)
  assert action.source_group_jid() == SOURCE_GROUP
  assert action.target_group_jid() == TARGET_GROUP
  assert action.additional_group_jids() == {TARGET_GROUP}
  assert action.config.source_to_target[0].prefix == ""
  assert action.config.source_to_target[1].prefix == "*{name} ({phone}):* "
  assert action.config.target_to_source[0].prefix == "[{display}] "


def test_validation_rejects_missing_target_and_empty_directions():
  action = GroupEchoAction(GroupEchoConfig(), RuleInfo(SOURCE_GROUP, 1))
  errors = action.validate(_FakeAppConfig())
  assert any("target_group_jid" in error for error in errors)
  assert any("source_to_target" in error for error in errors)


def test_validation_rejects_same_source_and_target():
  action = make_action(target_group_jid=SOURCE_GROUP)
  errors = action.validate(_FakeAppConfig())
  assert any("different groups" in error for error in errors)


def test_validation_rejects_unknown_placeholder_and_bad_jid():
  action = make_action(
    source_to_target=[{"jid": "not-a-jid", "prefix": "{unknown}: "}],
    whatsapp_account="missing_acc",
  )
  errors = action.validate(_FakeAppConfig())
  assert any("invalid jid" in error for error in errors)
  assert any("unknown prefix placeholder" in error for error in errors)
  assert any("missing_acc" in error for error in errors)


def test_additional_group_jids_returns_target_set():
  action = make_action(group_jid=SOURCE_GROUP, target_group_jid=TARGET_GROUP)
  assert action.additional_group_jids() == {TARGET_GROUP}


def test_load_config_data_raises_on_invalid_group_echo():
  yaml_data = {
    "rules": [
      {
        "group_jid": SOURCE_GROUP,
        "actions": [{"group_echo": {"target_group_jid": "bad"}}],
      }
    ]
  }
  try:
    load_config_data(yaml_data, build_registry())
  except ConfigError as error:
    assert "target_group_jid" in str(error)
  else:
    raise AssertionError("expected ConfigError")


# --- Text, Prefix, and Sender Matching ----------------------------------------------------


def make_context(tmp_path: Path, sender: FakeWhatsApp) -> FakeContext:
  return FakeContext(storage=SqliteStorage(tmp_path / "app.db"), whatsapp=sender)


async def test_echoes_bidirectional_with_per_jid_prefixes(tmp_path: Path):
  sender = FakeWhatsApp()
  ctx = make_context(tmp_path, sender)
  action = make_action(
    source_to_target=[
      ALICE_JID,
      {"jid": BOB_JID, "prefix": "{name} ({number}): "},
    ],
    target_to_source=[
      {"jid": CHARLIE_JID, "prefix": "[{display}] "},
    ],
  )

  # Alice (plain JID, no prefix) in source -> target
  await action.handle(ctx, [make_message(chat_jid=SOURCE_GROUP, sender_jid=ALICE_JID, text="Hi")])
  # Bob (with prefix) in source -> target
  await action.handle(
    ctx,
    [
      make_message(
        chat_jid=SOURCE_GROUP,
        sender_jid=BOB_JID,
        sender_name="Bob",
        sender_phone="972502222222",
        text="Update",
      )
    ],
  )
  # Charlie in target -> source
  await action.handle(
    ctx,
    [
      make_message(
        chat_jid=TARGET_GROUP,
        sender_jid=CHARLIE_JID,
        sender_name="Charlie",
        sender_phone="972503333333",
        text="Reply",
      )
    ],
  )
  # Unlisted sender in source -> ignored
  await action.handle(
    ctx,
    [
      make_message(
        chat_jid=SOURCE_GROUP,
        sender_jid=CHARLIE_JID,
        sender_name="Charlie",
        sender_phone="972503333333",
        text="Ignored",
      )
    ],
  )

  assert sender.sent == [
    (None, TARGET_GROUP, "Hi"),
    (None, TARGET_GROUP, "Bob (+972502222222): Update"),
    (None, SOURCE_GROUP, "[Charlie] Reply"),
  ]


async def test_matches_lid_sender_via_resolved_phone_and_device_suffix(tmp_path: Path):
  sender = FakeWhatsApp()
  ctx = make_context(tmp_path, sender)
  action = make_action(
    source_to_target=[{"jid": "972501111111", "prefix": "{name}: "}],
  )

  await action.handle(
    ctx,
    [
      make_message(
        chat_jid=SOURCE_GROUP,
        sender_jid=ALICE_LID,
        sender_name="Alice",
        sender_phone="972501111111",
        text="From LID",
      ),
      make_message(
        chat_jid=SOURCE_GROUP,
        sender_jid="972501111111:12@s.whatsapp.net",
        sender_name="Alice",
        sender_phone="972501111111",
        text="From device",
      ),
    ],
  )

  assert sender.sent == [
    (None, TARGET_GROUP, "Alice: From LID"),
    (None, TARGET_GROUP, "Alice: From device"),
  ]


# --- Media Echoing ------------------------------------------------------------------------


async def test_echoes_image_video_document_audio_and_voice(tmp_path: Path):
  sender = FakeWhatsApp()
  ctx = make_context(tmp_path, sender)
  action = make_action(
    source_to_target=[{"jid": ALICE_JID, "prefix": "{name}: "}],
  )

  img_path = tmp_path / "pic.png"
  img_path.write_bytes(b"png-bytes")
  vid_path = tmp_path / "clip.mp4"
  vid_path.write_bytes(b"mp4-bytes")
  doc_path = tmp_path / "notes.pdf"
  doc_path.write_bytes(b"pdf-bytes")
  aud_path = tmp_path / "song.mp3"
  aud_path.write_bytes(b"mp3-bytes")
  ptt_path = tmp_path / "voice.ogg"
  ptt_path.write_bytes(b"ogg-bytes")

  await action.handle(
    ctx,
    [
      make_message(
        text="Look",
        media=MediaAttachment(str(img_path), MediaType.IMAGE, "image/png"),
      ),
      make_message(
        text="",
        media=MediaAttachment(str(vid_path), MediaType.VIDEO, "video/mp4"),
      ),
      make_message(
        text="Agenda",
        media=MediaAttachment(str(doc_path), MediaType.DOCUMENT, "application/pdf", "notes.pdf"),
      ),
      make_message(
        text="",
        media=MediaAttachment(str(aud_path), MediaType.AUDIO, "audio/mpeg"),
      ),
      make_message(
        text="",
        media=MediaAttachment(str(ptt_path), MediaType.VOICE, "audio/ogg"),
      ),
    ],
  )

  assert sender.sent_images == [
    SentImage(account=None, jid=TARGET_GROUP, image=b"png-bytes", caption="Alice: Look")
  ]
  assert sender.sent_videos == [
    SentVideo(account=None, jid=TARGET_GROUP, video=b"mp4-bytes", caption="Alice:")
  ]
  assert sender.sent_documents == [
    SentDocument(
      account=None,
      jid=TARGET_GROUP,
      document=b"pdf-bytes",
      caption="Alice: Agenda",
      file_name="notes.pdf",
      mime_type="application/pdf",
    )
  ]
  assert sender.sent == [
    (None, TARGET_GROUP, "Alice:"),
    (None, TARGET_GROUP, "Alice:"),
  ]
  assert sender.sent_audios == [
    SentAudio(account=None, jid=TARGET_GROUP, audio=b"mp3-bytes", ptt=False),
    SentAudio(account=None, jid=TARGET_GROUP, audio=b"ogg-bytes", ptt=True),
  ]


# --- Loop Prevention ----------------------------------------------------------------------


async def test_loop_prevention_skips_echoed_message_returning_from_target(tmp_path: Path):
  sender = FakeWhatsApp()
  ctx = make_context(tmp_path, sender)
  action = make_action(
    source_to_target=[{"jid": ALICE_JID, "prefix": "{name}: "}],
    target_to_source=[{"jid": ALICE_JID, "prefix": "{name}: "}],
  )

  # Alice sends in source -> echoed to target
  await action.handle(ctx, [make_message(chat_jid=SOURCE_GROUP, sender_jid=ALICE_JID, text="Ping")])
  assert sender.sent == [(None, TARGET_GROUP, "Alice: Ping")]

  # WhatsApp delivers that exact echoed message back in target from Alice's account -> skipped!
  await action.handle(
    ctx, [make_message(chat_jid=TARGET_GROUP, sender_jid=ALICE_JID, text="Alice: Ping")]
  )
  assert len(sender.sent) == 1

  # Alice genuinely writes a new message in target -> echoed to source!
  await action.handle(
    ctx, [make_message(chat_jid=TARGET_GROUP, sender_jid=ALICE_JID, text="Real reply")]
  )
  assert sender.sent == [
    (None, TARGET_GROUP, "Alice: Ping"),
    (None, SOURCE_GROUP, "Alice: Real reply"),
  ]


# --- Router Integration -------------------------------------------------------------------


async def test_router_delivers_both_source_and_target_group_messages_to_group_echo(tmp_path: Path):
  sender = FakeWhatsApp()
  ctx = make_context(tmp_path, sender)
  action = make_action(
    source_to_target=[ALICE_JID],
    target_to_source=[{"jid": BOB_JID, "prefix": "{name}: "}],
  )
  backend = FakeBackend(
    connected=True,
    group_names={SOURCE_GROUP: "Source", TARGET_GROUP: "Target"},
  )
  tracker = TaskTracker()
  router = MessageRouter(
    rules=[Rule(SOURCE_GROUP, RuleInfo(SOURCE_GROUP, 1), list[Action]([action]))],
    backend=backend,
    contacts=ContactResolver(backend),
    context_for=lambda _action: ctx,
    alerts=RecordingAlerts(),
    tracker=tracker,
    buffer_window=timedelta(seconds=0.03),
    clock=lambda: NOW,
  )

  await router.handle_message(
    RawMessage(
      id="M1",
      chat_jid=SOURCE_GROUP,
      sender_jid=ALICE_JID,
      sender_alt_jid="",
      push_name="Alice",
      timestamp=NOW,
      is_group=True,
      content=Message(conversation="Hello target"),
    )
  )
  await router.handle_message(
    RawMessage(
      id="M2",
      chat_jid=TARGET_GROUP,
      sender_jid=BOB_JID,
      sender_alt_jid="",
      push_name="Bob",
      timestamp=NOW,
      is_group=True,
      content=Message(conversation="Hello source"),
    )
  )
  await asyncio.sleep(0.05)
  await tracker.wait(2)

  assert sender.sent == [
    (None, TARGET_GROUP, "Hello target"),
    (None, SOURCE_GROUP, "Bob: Hello source"),
  ]
