"""Routing parts of handler_test.go, plus the media and batching rules from plan §4.2."""

import asyncio
import os
from datetime import UTC, datetime, timedelta

from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message

from fakes import FakeBackend, RecordingAction, RecordingAlerts
from waypost.api import Action, IncomingReaction, MediaType, RuleInfo
from waypost.config import Rule
from waypost.groupcache import GroupCacheStore
from waypost.messagestore import MessageStore
from waypost.routing import MessageRouter
from waypost.storage import SqliteStorage
from waypost.tasks import TaskTracker
from waypost.whatsapp.backend import GroupNameChange, JoinedGroupInfo, RawMessage
from waypost.whatsapp.contacts import ContactResolver

CHAT = "123456789@g.us"
SENDER = "972501234567@s.whatsapp.net"
NOW = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)


def text_message(
  text: str,
  chat: str = CHAT,
  is_group: bool = True,
  *,
  message_id: str = "MSG1",
  is_from_me: bool = False,
) -> RawMessage:
  return RawMessage(
    id=message_id, chat_jid=chat, sender_jid=SENDER, sender_alt_jid="", push_name="Pat",
    timestamp=NOW, is_group=is_group, content=Message(conversation=text), is_from_me=is_from_me,
  )  # fmt: skip


def image_message(caption: str = "") -> RawMessage:
  content = Message()
  content.imageMessage.mimetype = "image/png"
  content.imageMessage.caption = caption
  return RawMessage(
    id="IMG1", chat_jid=CHAT, sender_jid=SENDER, sender_alt_jid="", push_name="Pat",
    timestamp=NOW, is_group=True, content=content,
  )  # fmt: skip


def video_message() -> RawMessage:
  content = Message()
  content.videoMessage.mimetype = "video/mp4"
  return RawMessage(
    id="VID1", chat_jid=CHAT, sender_jid=SENDER, sender_alt_jid="", push_name="Pat",
    timestamp=NOW, is_group=True, content=content,
  )  # fmt: skip


class Harness:
  def __init__(
    self,
    actions: list[RecordingAction],
    buffer_window: timedelta | float = timedelta(seconds=0.03),
    *,
    mark_as_read: bool = False,
  ) -> None:
    self.backend = FakeBackend(connected=True, group_names={CHAT: "Test Group"})
    self.alerts = RecordingAlerts()
    self.tracker = TaskTracker()
    self.actions = actions
    rules = [Rule(CHAT, RuleInfo(CHAT, 1), list[Action](actions))]
    window = (
      buffer_window if isinstance(buffer_window, timedelta) else timedelta(seconds=buffer_window)
    )
    self.router = MessageRouter(
      rules=rules,
      backend=self.backend,
      contacts=ContactResolver(self.backend),
      context_for=lambda action: None,  # type: ignore[arg-type,return-value]
      alerts=self.alerts,
      tracker=self.tracker,
      buffer_window=window,
      clock=lambda: NOW,
      mark_as_read=mark_as_read,
    )

  async def send(self, raw: RawMessage) -> None:
    await self.router.handle_message(raw)
    await asyncio.sleep(0.1)
    await self.tracker.wait(2)


async def test_non_group_messages_are_ignored():
  action = RecordingAction()
  harness = Harness([action])
  await harness.send(text_message("hi", is_group=False))
  assert action.calls == []


async def test_messages_without_text_or_media_are_ignored():
  action = RecordingAction()
  harness = Harness([action])
  await harness.send(text_message("   "))
  assert action.calls == []


async def test_chats_without_a_rule_are_ignored():
  action = RecordingAction()
  harness = Harness([action])
  await harness.send(text_message("hi", chat="999@g.us"))
  assert action.calls == []


async def test_message_fields_are_filled_in():
  action = RecordingAction()
  harness = Harness([action])
  await harness.send(text_message("hello"))
  [[message]] = action.calls
  assert message.id == "MSG1"
  assert message.group_name == "Test Group"
  assert message.sender_name == "Pat"
  assert message.sender_phone == "972501234567"
  assert message.text == "hello"
  assert message.timestamp == NOW
  assert message.media is None
  assert message.quoted_message_id is None


async def test_wants_message_false_skips_the_action():
  skipped, used = RecordingAction(wants=False), RecordingAction()
  harness = Harness([skipped, used])
  await harness.send(text_message("hello"))
  assert skipped.calls == []
  assert len(used.calls) == 1


async def test_buffered_actions_get_one_batch_for_a_burst():
  action = RecordingAction("target", buffered=True)
  harness = Harness([action])
  for text in ("one", "two", "three"):
    await harness.router.handle_message(text_message(text))
  await asyncio.sleep(0.15)
  await harness.tracker.wait(2)
  assert [[m.text for m in batch] for batch in action.calls] == [["one", "two", "three"]]


async def test_unbuffered_actions_get_each_message_separately():
  action = RecordingAction()
  harness = Harness([action])
  for text in ("one", "two"):
    await harness.router.handle_message(text_message(text))
  await asyncio.sleep(0.05)
  await harness.tracker.wait(2)
  assert sorted(batch[0].text for batch in action.calls) == ["one", "two"]


async def test_media_is_downloaded_only_when_an_action_needs_it():
  uninterested = RecordingAction()
  harness = Harness([uninterested])
  await harness.send(image_message("caption"))
  [[message]] = uninterested.calls
  assert message.media is not None and message.media.path == ""
  assert message.media.media_type is MediaType.IMAGE
  assert message.download_error is None


async def test_each_needing_action_gets_its_own_file_and_core_deletes_them():
  first = RecordingAction("a", media_types={MediaType.IMAGE})
  second = RecordingAction("b", media_types={MediaType.IMAGE})
  third = RecordingAction("c")  # does not need media
  harness = Harness([first, second, third])
  await harness.send(image_message("caption"))

  [[message_one]], [[message_two]], [[message_three]] = first.calls, second.calls, third.calls
  assert message_one.media is not None and message_two.media is not None
  assert message_one.media.path != message_two.media.path
  assert message_one.media.media_type is MediaType.IMAGE
  assert message_one.media.mime_type == "image/png"
  assert message_one.media.path.endswith(".png")
  assert message_three.media is not None and message_three.media.path == ""
  assert first.seen_files == [True] and second.seen_files == [True]  # existed during handle
  assert not os.path.exists(message_one.media.path)  # deleted afterwards
  assert not os.path.exists(message_two.media.path)


async def test_download_failure_is_passed_to_the_action():
  harness = Harness([RecordingAction(media_types={MediaType.IMAGE})])
  harness.backend.media_bytes = None
  await harness.send(image_message("caption"))
  [[message]] = harness.actions[0].calls
  assert message.media is not None and message.media.path == ""
  assert message.download_error is not None and "download failed" in message.download_error
  assert message.text == "caption"


async def test_video_is_not_downloaded_unless_needed():
  action = RecordingAction(media_types={MediaType.IMAGE})
  harness = Harness([action])
  await harness.send(video_message())
  [[message]] = action.calls
  assert message.media is not None and message.media.path == ""
  assert message.media.media_type is MediaType.VIDEO and message.download_error is None


async def test_action_failure_becomes_an_alert_and_does_not_leak_media():
  action = RecordingAction(media_types={MediaType.IMAGE}, fail_with="agy exploded")
  harness = Harness([action])
  await harness.send(image_message("x"))
  [[message]] = action.calls
  assert harness.alerts.reports == [("error", "recording", "Test Group", "agy exploded")]
  assert message.media is not None and not os.path.exists(message.media.path)


async def test_one_failing_action_does_not_stop_the_others():
  failing = RecordingAction(fail_with="bad")
  healthy = RecordingAction()
  harness = Harness([failing, healthy])
  await harness.send(text_message("hello"))
  assert len(healthy.calls) == 1


async def test_group_name_falls_back_to_jid_user_and_is_cached():
  action = RecordingAction()
  harness = Harness([action])
  harness.backend.group_names.clear()
  await harness.send(text_message("one"))
  harness.backend.group_names[CHAT] = "Renamed Later"
  await harness.send(text_message("two"))
  assert [batch[0].group_name for batch in action.calls] == ["123456789"] * 2


async def test_group_info_event_updates_name_and_cache(tmp_path):
  storage = SqliteStorage(tmp_path / "app.db")
  store = GroupCacheStore(storage)
  await store.create_schema()
  action = RecordingAction()
  harness = Harness([action])
  harness.router._group_cache = store  # pyright: ignore[reportPrivateUsage]

  await harness.router.handle_joined_group(JoinedGroupInfo(CHAT, "Joined Name", False))
  await harness.send(text_message("one"))
  await harness.router.handle_group_info(GroupNameChange(CHAT, "Renamed", False))
  await harness.send(text_message("two"))

  assert [batch[0].group_name for batch in action.calls] == ["Joined Name", "Renamed"]
  assert [(group.jid, group.name) for group in await store.get_groups()] == [(CHAT, "Renamed")]

  await harness.router.handle_group_info(GroupNameChange(CHAT, "", True))
  assert await store.get_groups() == []
  storage.close()


async def test_drain_flushes_buffers_and_waits_for_actions():
  action = RecordingAction("k", buffered=True)
  harness = Harness([action], buffer_window=timedelta(seconds=60))
  await harness.router.handle_message(text_message("pending"))
  assert action.calls == []
  assert await harness.router.drain(timedelta(seconds=5))
  assert len(action.calls) == 1


async def test_messages_after_drain_started_are_ignored():
  action = RecordingAction()
  harness = Harness([action])
  await harness.router.drain(timedelta(seconds=1))
  await harness.send(text_message("too late"))
  assert action.calls == []


async def test_routing_errors_are_alerted_not_raised():
  harness = Harness([RecordingAction()])
  bad = RawMessage("X", CHAT, SENDER, "", "", NOW, True, content="not a protobuf")
  await harness.router.handle_message(bad)  # must not raise
  assert harness.alerts.reports and harness.alerts.reports[0][1] == "Handler"


async def test_wants_message_failure_does_not_block_other_actions():
  class ExplodingAction(RecordingAction):
    def wants_message(self, preview):
      raise RuntimeError("wants_message exploded")

  good_action = RecordingAction()
  bad_action = ExplodingAction()
  harness = Harness([bad_action, good_action])
  await harness.send(text_message("test"))
  assert len(good_action.calls) == 1
  assert any(source == "recording" for _, source, _, _ in harness.alerts.reports)


async def test_media_download_holds_existing_batch_until_enqueue():
  action = RecordingAction("hw", media_types={MediaType.IMAGE}, buffered=True)
  harness = Harness([action], buffer_window=timedelta(seconds=0.04))
  download_started = asyncio.Event()
  allow_download = asyncio.Event()
  download_calls = 0

  async def gated_download(kind: str, media: object) -> bytes:
    nonlocal download_calls
    download_calls += 1
    if download_calls == 2:
      download_started.set()
      await allow_download.wait()
    return b"image-bytes"

  harness.backend.download_media = gated_download  # type: ignore[method-assign]

  await harness.router.handle_message(image_message("first"))
  second_task = asyncio.create_task(harness.router.handle_message(image_message("second")))
  await download_started.wait()
  await asyncio.sleep(0.08)  # longer than the 40ms buffer window
  assert action.calls == []

  allow_download.set()
  await second_task
  await asyncio.sleep(0.08)
  await harness.tracker.wait(2)
  assert [[message.text for message in batch] for batch in action.calls] == [["first", "second"]]


async def test_router_records_messages_and_reactions_only_for_monitored_groups(tmp_path):
  storage = SqliteStorage(tmp_path / "app.db")
  store = MessageStore(storage)
  await store.create_schema()
  action = RecordingAction(wants=False)
  harness = Harness([action])
  harness.router._message_store = store  # pyright: ignore[reportPrivateUsage]

  await harness.send(text_message("אני בא 👍"))

  reaction_content = Message()
  reaction_content.reactionMessage.key.ID = "MSG1"
  reaction_content.reactionMessage.key.remoteJID = CHAT
  reaction_content.reactionMessage.text = "❤️"
  await harness.send(
    RawMessage(
      id="REACT1",
      chat_jid=CHAT,
      sender_jid="888@lid",
      sender_alt_jid="222@s.whatsapp.net",
      push_name="Pat",
      timestamp=NOW + timedelta(minutes=1),
      is_group=True,
      content=reaction_content,
    )
  )

  # Unmonitored group is ignored
  await harness.send(text_message("ignored 👍", chat="999@g.us"))

  # Reactions are not dispatched to actions, and skipped messages still get stored
  assert action.calls == []
  messages = await store.get_messages_since(CHAT, NOW)
  assert [(message.message_id, message.text) for message in messages] == [("MSG1", "אני בא 👍")]
  reactions = await store.get_reactions_for_message(CHAT, "MSG1")
  assert [(reaction.sender_jid, reaction.emoji) for reaction in reactions] == [
    ("222@s.whatsapp.net", "❤️")
  ]
  assert await store.get_messages_since("999@g.us", NOW) == []
  storage.close()


async def test_router_routes_per_account_and_uses_receiving_backend(tmp_path):
  primary_backend = FakeBackend(connected=True, group_names={CHAT: "Primary Group"})
  second_backend = FakeBackend(
    connected=True,
    group_names={CHAT: "Second Group"},
    media_bytes=b"png-bytes",
  )
  primary_action = RecordingAction(media_types={MediaType.IMAGE})
  second_action = RecordingAction(media_types={MediaType.IMAGE})
  tracker = TaskTracker()
  router = MessageRouter(
    rules=[
      Rule(CHAT, RuleInfo(CHAT, 1), [primary_action], whatsapp_account="primary"),
      Rule(CHAT, RuleInfo(CHAT, 2), [second_action], whatsapp_account="second"),
    ],
    backend=primary_backend,
    contacts=ContactResolver(primary_backend),
    backends={"primary": primary_backend, "second": second_backend},
    context_for=lambda action: None,  # type: ignore[arg-type,return-value]
    alerts=RecordingAlerts(),
    tracker=tracker,
    buffer_window=timedelta(seconds=0.01),
    clock=lambda: NOW,
  )

  await router.handle_message(image_message("times"), account_name="second")
  await asyncio.sleep(0.05)
  await tracker.wait(2)

  assert primary_action.calls == []
  assert len(second_action.calls) == 1
  delivered = second_action.calls[0][0]
  assert delivered.group_name == "Second Group"
  assert delivered.media is not None and delivered.media.path
  assert not os.path.exists(delivered.media.path)


async def test_router_dispatches_reactions_to_actions_that_handle_reactions():
  class ReactionAction(RecordingAction):
    def __init__(self) -> None:
      super().__init__()
      self.reactions: list[IncomingReaction] = []

    async def handle_reaction(self, ctx, reaction: IncomingReaction) -> None:
      self.reactions.append(reaction)

  action = ReactionAction()
  harness = Harness([action])

  reaction_content = Message()
  reaction_content.reactionMessage.key.ID = "MSG1"
  reaction_content.reactionMessage.key.remoteJID = CHAT
  reaction_content.reactionMessage.text = "👍"
  await harness.send(
    RawMessage(
      id="REACT1",
      chat_jid=CHAT,
      sender_jid="888@lid",
      sender_alt_jid="222@s.whatsapp.net",
      push_name="Pat",
      timestamp=NOW,
      is_group=True,
      content=reaction_content,
    )
  )
  await harness.tracker.wait(2)

  assert len(action.reactions) == 1
  reaction = action.reactions[0]
  assert reaction.target_message_id == "MSG1"
  assert reaction.emoji == "👍"
  assert reaction.sender_phone == "222"


async def test_mark_as_read_defaults_off_and_respects_action_opt_in():
  default_harness = Harness([RecordingAction()])
  await default_harness.send(text_message("hello"))
  assert default_harness.backend.read_receipts == []

  opt_in_harness = Harness([RecordingAction(mark_as_read=True)])
  await opt_in_harness.send(text_message("hello", message_id="M42"))
  assert opt_in_harness.backend.read_receipts == [(CHAT, ("M42",), SENDER, NOW)]


async def test_mark_as_read_global_and_action_override():
  global_on = Harness([RecordingAction()], mark_as_read=True)
  await global_on.send(text_message("hello", message_id="M1"))
  assert global_on.backend.read_receipts == [(CHAT, ("M1",), SENDER, NOW)]

  overridden_off = Harness([RecordingAction(mark_as_read=False)], mark_as_read=True)
  await overridden_off.send(text_message("hello", message_id="M2"))
  assert overridden_off.backend.read_receipts == []


async def test_mark_as_read_only_applies_to_claimed_incoming_messages():
  unclaimed = Harness([RecordingAction(wants=False, mark_as_read=True)], mark_as_read=True)
  await unclaimed.send(text_message("ignored", message_id="M1"))
  assert unclaimed.backend.read_receipts == []

  # Action that wants the message opted out, while the action with mark_as_read=True skipped it.
  split = Harness(
    [
      RecordingAction(wants=False, mark_as_read=True),
      RecordingAction(wants=True, mark_as_read=False),
    ],
    mark_as_read=False,
  )
  await split.send(text_message("only second wants", message_id="M2"))
  assert split.backend.read_receipts == []

  # Multiple actions wanting the same message with mark_as_read=True only send one receipt.
  deduped = Harness(
    [RecordingAction(mark_as_read=True), RecordingAction(mark_as_read=True)],
    mark_as_read=True,
  )
  await deduped.send(text_message("both want", message_id="M3"))
  assert deduped.backend.read_receipts == [(CHAT, ("M3",), SENDER, NOW)]

  # Own messages are never marked as read.
  own_harness = Harness([RecordingAction(mark_as_read=True)], mark_as_read=True)
  await own_harness.send(text_message("from me", message_id="M4", is_from_me=True))
  assert own_harness.backend.read_receipts == []
  assert own_harness.actions[0].calls[0][0].is_from_me is True


async def test_mark_as_read_failure_does_not_block_action_delivery():
  action = RecordingAction(mark_as_read=True)
  harness = Harness([action])
  harness.backend.send_errors.append("receipt failed")
  await harness.send(text_message("still delivered", message_id="M5"))
  assert len(action.calls) == 1
  assert action.calls[0][0].text == "still delivered"
  assert harness.backend.read_receipts == []


async def test_mark_as_read_uses_receiving_account_backend():
  primary_backend = FakeBackend(connected=True, group_names={CHAT: "Primary"})
  second_backend = FakeBackend(connected=True, group_names={CHAT: "Second"})
  second_action = RecordingAction(mark_as_read=True)
  tracker = TaskTracker()
  router = MessageRouter(
    rules=[Rule(CHAT, RuleInfo(CHAT, 1), [second_action], whatsapp_account="second")],
    backend=primary_backend,
    contacts=ContactResolver(primary_backend),
    backends={"primary": primary_backend, "second": second_backend},
    context_for=lambda action: None,  # type: ignore[arg-type,return-value]
    alerts=RecordingAlerts(),
    tracker=tracker,
    buffer_window=timedelta(seconds=0.01),
    clock=lambda: NOW,
  )

  await router.handle_message(text_message("hi", message_id="M9"), account_name="second")
  await tracker.wait(2)
  assert primary_backend.read_receipts == []
  assert second_backend.read_receipts == [(CHAT, ("M9",), SENDER, NOW)]
