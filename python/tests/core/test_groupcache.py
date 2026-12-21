"""Ports `pkg/groupcache/groupcache_test.go`, plus storage-level checks."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from waypost.groupcache import (
  GroupCacheStore,
  GroupRecord,
  SubgroupRecord,
  diff_groups,
)
from waypost.storage import SqliteStorage

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)


async def open_cache(path: Path) -> tuple[GroupCacheStore, SqliteStorage]:
  storage = SqliteStorage(path)
  cache = GroupCacheStore(storage)
  await cache.create_schema()
  return cache, storage


async def test_basic_lifecycle(tmp_path: Path):
  cache, storage = await open_cache(tmp_path / "data" / "app.db")
  assert await cache.get_groups() == []

  community = GroupRecord(
    "120363002@g.us",
    "Neighborhood Community",
    is_parent=True,
    subgroups=(
      SubgroupRecord("120363002@g.us", "120363003@g.us", "General Chat"),
      SubgroupRecord("120363002@g.us", "120363004@g.us", "Security Alerts"),
    ),
  )
  await cache.save_groups([GroupRecord("120363001@g.us", "Class Announcements"), community], NOW)

  loaded = {group.jid: group for group in await cache.get_groups()}
  assert len(loaded) == 2
  assert [sub.name for sub in loaded["120363002@g.us"].subgroups] == [
    "General Chat",
    "Security Alerts",
  ]

  await cache.update_group_name(
    "120363001@g.us", "Class Announcements (Renamed)", NOW + timedelta(minutes=1)
  )
  renamed = {group.jid: group for group in await cache.get_groups()}["120363001@g.us"]
  assert renamed.name == "Class Announcements (Renamed)"

  await cache.remove_group("120363001@g.us")
  assert [group.jid for group in await cache.get_groups()] == ["120363002@g.us"]
  storage.close()


async def test_save_groups_drops_missing_groups_and_their_subgroups(tmp_path: Path):
  cache, storage = await open_cache(tmp_path / "app.db")
  community = GroupRecord(
    "c@g.us", "C", is_parent=True, subgroups=(SubgroupRecord("c@g.us", "s@g.us", "S"),)
  )
  await cache.save_groups([community, GroupRecord("g@g.us", "G")], NOW)
  await cache.save_groups([GroupRecord("g@g.us", "G2")], NOW)

  assert [(group.jid, group.name) for group in await cache.get_groups()] == [("g@g.us", "G2")]
  assert await storage.fetch_all("SELECT jid FROM cached_subgroups") == []  # cascade
  storage.close()


async def test_groups_sorted_case_insensitively(tmp_path: Path):
  cache, storage = await open_cache(tmp_path / "app.db")
  await cache.save_groups(
    [
      GroupRecord("1@g.us", "banana"),
      GroupRecord("2@g.us", "Apple"),
      GroupRecord("3@g.us", "cherry"),
    ],
    NOW,
  )
  assert [group.name for group in await cache.get_groups()] == ["Apple", "banana", "cherry"]
  storage.close()


async def test_concurrent_access(tmp_path: Path):
  cache, storage = await open_cache(tmp_path / "data" / "app.db")

  async def worker() -> None:
    await cache.add_or_update_group(GroupRecord("group@g.us", "Test Group"), NOW)
    await cache.get_groups()

  await asyncio.gather(*(worker() for _ in range(15)))
  assert len(await cache.get_groups()) == 1
  storage.close()


def test_diff_groups():
  community_cached = GroupRecord(
    "comm@g.us",
    "Community",
    is_parent=True,
    subgroups=(
      SubgroupRecord("comm@g.us", "sg1@g.us", "Subgroup 1"),
      SubgroupRecord("comm@g.us", "sg2@g.us", "Subgroup 2 Old"),
    ),
  )
  community_fresh = GroupRecord(
    "comm@g.us",
    "Community",
    is_parent=True,
    subgroups=(
      SubgroupRecord("comm@g.us", "sg1@g.us", "Subgroup 1"),
      SubgroupRecord("comm@g.us", "sg2@g.us", "Subgroup 2 New"),
      SubgroupRecord("comm@g.us", "sg3@g.us", "Subgroup 3 New"),
    ),
  )
  cached = [
    GroupRecord("g1@g.us", "Group 1"),
    GroupRecord("g2@g.us", "Group 2 Old Name"),
    GroupRecord("g3@g.us", "Group 3 To Remove"),
    community_cached,
  ]
  fresh = [
    GroupRecord("g1@g.us", "Group 1"),
    GroupRecord("g2@g.us", "Group 2 New Name"),
    GroupRecord("g4@g.us", "Group 4 New"),
    community_fresh,
  ]

  diff = diff_groups(cached, fresh)

  assert diff.has_changes()
  assert [group.jid for group in diff.added] == ["g4@g.us"]
  assert [group.jid for group in diff.removed] == ["g3@g.us"]
  assert [(rename.jid, rename.new_name) for rename in diff.renamed] == [
    ("g2@g.us", "Group 2 New Name")
  ]
  assert len(diff.modified_subgroups) == 1
  subgroup_diff = diff.modified_subgroups[0]
  assert [sub.jid for sub in subgroup_diff.added] == ["sg3@g.us"]
  assert [rename.new_name for rename in subgroup_diff.renamed] == ["Subgroup 2 New"]


def test_identical_snapshots_have_no_changes():
  groups = [GroupRecord("g@g.us", "G")]
  assert not diff_groups(groups, list(groups)).has_changes()


@pytest.mark.parametrize("naive", [datetime(2026, 1, 1)])
async def test_naive_timestamps_are_rejected(tmp_path: Path, naive: datetime):
  cache, storage = await open_cache(tmp_path / "app.db")
  with pytest.raises(ValueError):
    await cache.add_or_update_group(GroupRecord("g@g.us", "G"), naive)
  storage.close()
