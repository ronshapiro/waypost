"""Ports batcher_test.go (the MessageBatcher and BufferKey tests)."""

import asyncio
import os
import tempfile
from datetime import UTC, datetime, timedelta

from fakes import RecordingAction
from waypost.api import IncomingMessage, MediaAttachment, MediaType
from waypost.batching import BatchKey, MessageBatcher
from waypost.tasks import TaskTracker

CHAT = "123456789@g.us"


def make_message(message_id: str, text: str = "hello", **extra: object) -> IncomingMessage:
  timestamp = extra.pop("timestamp", datetime.now(UTC))
  return IncomingMessage(
    id=message_id,
    chat_jid=CHAT,
    group_name="Test Group",
    sender_jid="972500000000@s.whatsapp.net",
    sender_name="",
    sender_phone="",
    timestamp=timestamp,  # type: ignore[arg-type]
    text=text,
    **extra,  # type: ignore[arg-type]
  )


class Collector:
  def __init__(self) -> None:
    self.batches: list[tuple[BatchKey, str, list[IncomingMessage]]] = []

  async def __call__(self, key: BatchKey, group_name: str, batch: list[IncomingMessage]) -> None:
    self.batches.append((key, group_name, batch))


def make_batcher(
  window: timedelta | float,
) -> tuple[MessageBatcher, Collector, TaskTracker]:
  collector = Collector()
  tracker = TaskTracker()
  duration = window if isinstance(window, timedelta) else timedelta(seconds=window)
  return MessageBatcher(duration, collector, tracker), collector, tracker


def test_batch_key_as_string():
  action = RecordingAction("test@example.com", type_name="email")
  key = BatchKey(CHAT, CHAT, action)
  assert key.as_string() == f"{CHAT}::email::{CHAT}::test@example.com"


async def test_groups_rapid_messages():
  batcher, collector, _ = make_batcher(0.05)
  key = BatchKey(CHAT, CHAT, RecordingAction("test@example.com"))
  for number in range(3):
    batcher.enqueue(make_message(f"m{number}"), key, "Test Group")
    await asyncio.sleep(0.01)
  await asyncio.sleep(0.15)
  assert [len(batch) for _, _, batch in collector.batches] == [3]


async def test_separate_batches_after_interval():
  batcher, collector, _ = make_batcher(0.03)
  key = BatchKey(CHAT, CHAT, RecordingAction("a"))
  batcher.enqueue(make_message("m1"), key, "G")
  await asyncio.sleep(0.1)
  batcher.enqueue(make_message("m2"), key, "G")
  await asyncio.sleep(0.1)
  assert [len(batch) for _, _, batch in collector.batches] == [1, 1]


async def test_flush_dispatches_immediately_and_waits():
  batcher, collector, _ = make_batcher(60)
  key = BatchKey(CHAT, CHAT, RecordingAction("a"))
  batcher.enqueue(make_message("m1"), key, "G")
  batcher.enqueue(make_message("m2"), key, "G")
  assert collector.batches == []
  await batcher.flush()
  assert [len(batch) for _, _, batch in collector.batches] == [2]


async def test_zero_window_dispatches_each_message_at_once():
  batcher, collector, tracker = make_batcher(0)
  key = BatchKey(CHAT, CHAT, RecordingAction("a"))
  batcher.enqueue(make_message("m1"), key, "G")
  await tracker.wait()
  assert len(collector.batches) == 1


async def test_closed_batcher_drops_messages_and_removes_temp_media():
  batcher, collector, _ = make_batcher(0.05)
  descriptor, path = tempfile.mkstemp()
  os.close(descriptor)
  media = MediaAttachment(path=path, media_type=MediaType.IMAGE)
  batcher.close()
  batcher.enqueue(make_message("m1", media=media), BatchKey(CHAT, CHAT, RecordingAction("a")), "G")
  await asyncio.sleep(0.1)
  assert collector.batches == []
  assert not os.path.exists(path)


async def test_close_dispatches_pending_messages():
  batcher, collector, tracker = make_batcher(60)
  batcher.enqueue(make_message("m1"), BatchKey(CHAT, CHAT, RecordingAction("a")), "G")
  batcher.close()
  await tracker.wait()
  assert len(collector.batches) == 1


async def test_enqueue_and_flush_interleaved_loses_nothing():
  batcher, collector, tracker = make_batcher(0.02)
  key = BatchKey(CHAT, CHAT, RecordingAction("a"))
  total = 100
  for number in range(total):
    batcher.enqueue(make_message(f"m{number}"), key, "G")
    if number % 7 == 0:
      batcher.flush_pending()
    await asyncio.sleep(0)
  await batcher.flush()
  await tracker.wait()
  assert sum(len(batch) for _, _, batch in collector.batches) == total


async def test_max_buffer_forces_dispatch_during_a_constant_stream(monkeypatch):
  batcher, collector, _ = make_batcher(0.05)
  batcher._max_buffer = timedelta(seconds=0.12)  # pyright: ignore[reportPrivateUsage]
  key = BatchKey(CHAT, CHAT, RecordingAction("a"))
  for number in range(10):  # a message every 30ms keeps resetting the 50ms quiet timer
    batcher.enqueue(make_message(f"m{number}"), key, "G")
    await asyncio.sleep(0.03)
  assert len(collector.batches) >= 1


async def test_separates_actions_and_calendars():
  batcher, collector, _ = make_batcher(0.03)
  email = RecordingAction("test@example.com", type_name="email")
  homework_one = RecordingAction("בורג ב2", type_name="homework_event")
  homework_two = RecordingAction("primary", type_name="homework_event")

  for message_id, action in (("E1", email), ("H1", homework_one), ("H2", homework_two)):
    batcher.enqueue(make_message(message_id), BatchKey(CHAT, CHAT, action), "Group")
  await asyncio.sleep(0.1)

  keys = sorted(
    f"{key.action.type_name}::{key.action.batch_key()}" for key, _, _ in collector.batches
  )
  assert keys == [
    "email::test@example.com",
    "homework_event::primary",
    "homework_event::בורג ב2",
  ]


async def test_latest_group_name_wins():
  batcher, collector, _ = make_batcher(60)
  key = BatchKey(CHAT, CHAT, RecordingAction("a"))
  batcher.enqueue(make_message("m1"), key, "Old Name")
  batcher.enqueue(make_message("m2"), key, "New Name")
  await batcher.flush()
  assert collector.batches[0][1] == "New Name"


async def test_batch_messages_sorted_by_timestamp():
  batcher, collector, _ = make_batcher(60)
  key = BatchKey(CHAT, CHAT, RecordingAction("a"))
  from datetime import timedelta

  now = datetime.now(UTC)
  # Enqueue out of order (e.g. later message finished earlier)
  second_message = make_message("m2", text="second", timestamp=now + timedelta(seconds=2))
  first_message = make_message("m1", text="first", timestamp=now)
  batcher.enqueue(second_message, key, "Group")
  batcher.enqueue(first_message, key, "Group")
  await batcher.flush()
  batch = collector.batches[0][2]
  assert [message.id for message in batch] == ["m1", "m2"]


async def test_per_action_buffer_window_overrides_global_window():
  batcher, collector, _ = make_batcher(0.03)
  default_action = RecordingAction("a", buffered=True)
  longer_action = RecordingAction(
    "b",
    buffered=True,
    buffer_window=timedelta(seconds=0.12),
    max_buffer=timedelta(seconds=0.3),
  )
  default_key = BatchKey(CHAT, CHAT, default_action)
  longer_key = BatchKey(CHAT, CHAT, longer_action)

  batcher.enqueue(make_message("m1"), default_key, "Group")
  batcher.enqueue(make_message("m2"), longer_key, "Group")
  await asyncio.sleep(0.06)

  assert [batch[0].id for _, _, batch in collector.batches] == ["m1"]
  batcher.enqueue(make_message("m3"), longer_key, "Group")
  await asyncio.sleep(0.16)
  assert [[message.id for message in batch] for _, _, batch in collector.batches] == [
    ["m1"],
    ["m2", "m3"],
  ]


async def test_per_action_max_buffer_override_caps_stream():
  batcher, collector, _ = make_batcher(0.5)
  action = RecordingAction(
    "hw",
    buffered=True,
    buffer_window=timedelta(seconds=0.05),
    max_buffer=timedelta(seconds=0.09),
  )
  key = BatchKey(CHAT, CHAT, action)
  for number in range(5):
    batcher.enqueue(make_message(f"m{number}"), key, "Group")
    await asyncio.sleep(0.03)
  assert len(collector.batches) >= 1
  await batcher.flush()


async def test_hold_defers_timer_until_enqueue_or_release():
  batcher, collector, tracker = make_batcher(0.03)
  key = BatchKey(CHAT, CHAT, RecordingAction("hw", buffered=True))
  batcher.enqueue(make_message("m1"), key, "Group")

  batcher.hold(key)
  await asyncio.sleep(0.06)
  assert collector.batches == []

  batcher.enqueue(make_message("m2"), key, "Group")
  batcher.release_hold(key)
  await asyncio.sleep(0.06)
  await tracker.wait()
  assert [[message.id for message in batch] for _, _, batch in collector.batches] == [["m1", "m2"]]


async def test_release_hold_flushes_deferred_batch_when_second_message_aborted():
  batcher, collector, tracker = make_batcher(0.03)
  key = BatchKey(CHAT, CHAT, RecordingAction("hw", buffered=True))
  batcher.enqueue(make_message("m1"), key, "Group")

  batcher.hold(key)
  await asyncio.sleep(0.06)
  assert collector.batches == []

  batcher.release_hold(key)
  await tracker.wait()
  assert [[message.id for message in batch] for _, _, batch in collector.batches] == [["m1"]]


async def test_flush_pending_ignores_active_hold():
  batcher, collector, tracker = make_batcher(60)
  key = BatchKey(CHAT, CHAT, RecordingAction("hw", buffered=True))
  batcher.enqueue(make_message("m1"), key, "Group")
  batcher.hold(key)
  await batcher.flush()
  batcher.release_hold(key)
  await tracker.wait()
  assert [[message.id for message in batch] for _, _, batch in collector.batches] == [["m1"]]
