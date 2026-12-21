"""Port of the archive test in handler_test.go."""

from pathlib import Path

import pytest

from waypost.api import AgyError
from waypost.services.agy_archive import archive_conversation


def test_creates_annotation_in_every_directory(tmp_path: Path):
  dirs = [tmp_path / "one", tmp_path / "two" / "nested"]

  archive_conversation("conv-123", dirs)

  for directory in dirs:
    content = (directory / "conv-123.pbtxt").read_text()
    assert "archived:true" in content
    assert "archival_status_timestamp:{seconds:" in content


def test_appends_to_an_existing_annotation(tmp_path: Path):
  (tmp_path / "conv_2.pbtxt").write_text('title:"Hello"\n')

  archive_conversation("conv_2", [tmp_path])

  content = (tmp_path / "conv_2.pbtxt").read_text()
  assert content.startswith('title:"Hello" archived:true')


def test_is_idempotent(tmp_path: Path):
  archive_conversation("conv_2", [tmp_path])
  first = (tmp_path / "conv_2.pbtxt").read_text()

  archive_conversation("conv_2", [tmp_path])

  assert (tmp_path / "conv_2.pbtxt").read_text() == first


@pytest.mark.parametrize("bad_id", ["../etc/passwd", "", "  ", "a b", "é"])
def test_rejects_unsafe_ids(tmp_path: Path, bad_id: str):
  with pytest.raises(AgyError):
    archive_conversation(bad_id, [tmp_path])


def test_requires_a_directory():
  with pytest.raises(AgyError, match="no annotation directories"):
    archive_conversation("abc", [])


def test_fails_only_when_no_directory_is_writable(tmp_path: Path):
  blocker = tmp_path / "file"
  blocker.write_text("x")  # a file where a directory is needed

  with pytest.raises(AgyError, match="failed to write"):
    archive_conversation("abc", [blocker / "sub"])

  archive_conversation("abc", [blocker / "sub", tmp_path / "ok"])  # one success is enough
  assert (tmp_path / "ok" / "abc.pbtxt").exists()
