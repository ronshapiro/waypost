"""Media temp-file handling (port of prepareActionMediaPaths) and the TaskTracker."""

import asyncio
import os

import pytest
from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message

from fakes import FakeBackend
from waypost.api import MediaType
from waypost.tasks import TaskTracker
from waypost.whatsapp.backend import WhatsAppDownloadError
from waypost.whatsapp.media import download_to_temp_file, prepare_action_media_paths
from waypost.whatsapp.message import extract


def make_file(tmp_path, name: str = "photo.jpg", data: bytes = b"data") -> str:
  path = tmp_path / name
  path.write_bytes(data)
  return str(path)


def test_first_needing_action_gets_the_original_others_get_copies(tmp_path):
  original = make_file(tmp_path)
  paths = prepare_action_media_paths(original, [False, True, True, True])
  assert paths[0] is None
  assert paths[1] == original
  assert paths[2] not in (None, original) and paths[3] not in (None, original, paths[2])
  assert all(open(path, "rb").read() == b"data" for path in paths[1:])  # type: ignore[arg-type]
  assert paths[2].endswith(".jpg")  # type: ignore[union-attr]


def test_file_is_deleted_when_no_action_needs_it(tmp_path):
  original = make_file(tmp_path)
  assert prepare_action_media_paths(original, [False, False]) == [None, None]
  assert not os.path.exists(original)


def test_no_media_gives_no_paths():
  assert prepare_action_media_paths("", [True, True]) == [None, None]
  assert prepare_action_media_paths("", []) == []


async def test_download_writes_a_temp_file_with_the_right_extension():
  content = Message()
  content.documentMessage.mimetype = "application/pdf"
  content.documentMessage.fileName = "worksheet.pdf"
  path = await download_to_temp_file(FakeBackend(media_bytes=b"%PDF"), extract(content))
  try:
    assert path.endswith(".pdf")
    assert open(path, "rb").read() == b"%PDF"
  finally:
    os.remove(path)


async def test_download_failure_raises():
  content = Message()
  content.imageMessage.mimetype = "image/jpeg"
  with pytest.raises(WhatsAppDownloadError, match="download failed"):
    await download_to_temp_file(FakeBackend(media_bytes=None), extract(content))


async def test_unsupported_attachment_raises():
  extracted = extract(Message(conversation="x"))
  extracted.has_media, extracted.media_type = True, MediaType.IMAGE  # media_msg stays None
  with pytest.raises(WhatsAppDownloadError, match="unsupported"):
    await download_to_temp_file(FakeBackend(), extracted)


async def test_tracker_waits_for_tasks_including_ones_spawned_meanwhile():
  tracker = TaskTracker()
  done: list[str] = []

  async def child() -> None:
    await asyncio.sleep(0.02)
    done.append("child")

  async def parent() -> None:
    await asyncio.sleep(0.02)
    tracker.spawn(child())
    done.append("parent")

  tracker.spawn(parent())
  assert await tracker.wait(1)
  assert done == ["parent", "child"]
  assert tracker.pending_count == 0


async def test_tracker_wait_times_out_without_cancelling():
  tracker = TaskTracker()
  finished = asyncio.Event()

  async def slow() -> None:
    await asyncio.sleep(0.2)
    finished.set()

  tracker.spawn(slow())
  assert not await tracker.wait(0.02)
  assert await tracker.wait(1)
  assert finished.is_set()


async def test_tracker_logs_failures_and_keeps_going(caplog):
  tracker = TaskTracker()

  async def failing() -> None:
    raise RuntimeError("kaboom")

  tracker.spawn(failing(), name="failing-task")
  assert await tracker.wait(1)
  assert "failing-task" in caplog.text
