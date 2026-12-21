"""The fakes must satisfy the real protocols, or action tests would silently drift."""

from fakes import FakeAgy, FakeGog, FakeMessageHistory
from waypost.api import AgyRunner, GogClient, MessageHistory
from waypost.messagestore import MessageHistoryService, MessageStore
from waypost.services.agy import AgyCli
from waypost.services.gog import GogCli
from waypost.storage import SqliteStorage


def test_fakes_and_real_services_satisfy_the_protocols(tmp_path):
  storage = SqliteStorage(tmp_path / "app.db")
  try:
    gog: list[GogClient] = [FakeGog(), GogCli()]
    agy: list[AgyRunner] = [FakeAgy(), AgyCli()]
    history: list[MessageHistory] = [
      FakeMessageHistory(),
      MessageHistoryService(MessageStore(storage)),
    ]
    assert len(gog) == len(agy) == len(history) == 2
  finally:
    storage.close()
