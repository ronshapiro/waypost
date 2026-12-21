"""Cached WhatsApp group list, with diffing so group renames/additions can be reported.

Port of `pkg/groupcache`. Same schema as Go (`cached_groups`, `cached_subgroups`) so the Go
`app.db` keeps working. Fetching live groups from WhatsApp lives with the neonize wrapper
(`whatsapp/`), not here: this module is pure storage and comparison.
"""

from dataclasses import dataclass, field
from datetime import datetime

from waypost.api import encode_timestamp
from waypost.storage import SqliteStorage

SCHEMA_STATEMENTS = (
  """
  CREATE TABLE IF NOT EXISTS cached_groups (
    jid TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    is_parent BOOLEAN NOT NULL DEFAULT 0,
    updated_at TIMESTAMP NOT NULL
  )
  """,
  #
  "CREATE INDEX IF NOT EXISTS idx_cached_groups_name ON cached_groups(name)",
  #
  """
  CREATE TABLE IF NOT EXISTS cached_subgroups (
    parent_jid TEXT NOT NULL,
    jid TEXT NOT NULL,
    name TEXT NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    PRIMARY KEY (parent_jid, jid),
    FOREIGN KEY (parent_jid) REFERENCES cached_groups(jid) ON DELETE CASCADE
  )
  """,
  #
  "CREATE INDEX IF NOT EXISTS idx_cached_subgroups_parent ON cached_subgroups(parent_jid)",
)


@dataclass(frozen=True)
class SubgroupRecord:
  parent_jid: str
  jid: str
  name: str


@dataclass(frozen=True)
class GroupRecord:
  jid: str
  name: str
  is_parent: bool = False
  subgroups: tuple[SubgroupRecord, ...] = ()


@dataclass(frozen=True)
class GroupRename:
  jid: str
  old_name: str
  new_name: str


@dataclass(frozen=True)
class SubgroupDiff:
  parent_jid: str
  added: tuple[SubgroupRecord, ...] = ()
  removed: tuple[SubgroupRecord, ...] = ()
  renamed: tuple[GroupRename, ...] = ()

  def has_changes(self) -> bool:
    return bool(self.added or self.removed or self.renamed)


@dataclass(frozen=True)
class GroupDiff:
  added: tuple[GroupRecord, ...] = ()
  removed: tuple[GroupRecord, ...] = ()
  renamed: tuple[GroupRename, ...] = ()
  modified_subgroups: tuple[SubgroupDiff, ...] = field(default=())

  def has_changes(self) -> bool:
    return bool(self.added or self.removed or self.renamed or self.modified_subgroups)


def diff_groups(cached: list[GroupRecord], fresh: list[GroupRecord]) -> GroupDiff:
  """Differences between the cached snapshot and a fresh one, sorted for stable output."""
  cached_by_jid = {group.jid: group for group in cached}
  fresh_jids = {group.jid for group in fresh}
  added: list[GroupRecord] = []
  renamed: list[GroupRename] = []
  modified_subgroups: list[SubgroupDiff] = []

  for fresh_group in fresh:
    cached_group = cached_by_jid.get(fresh_group.jid)
    if cached_group is None:
      added.append(fresh_group)
      continue
    if cached_group.name != fresh_group.name:
      renamed.append(GroupRename(fresh_group.jid, cached_group.name, fresh_group.name))
    if fresh_group.is_parent or cached_group.is_parent:
      subgroup_diff = _diff_subgroups(
        cached_group.jid, cached_group.subgroups, fresh_group.subgroups
      )
      if subgroup_diff.has_changes():
        modified_subgroups.append(subgroup_diff)

  removed = [group for group in cached if group.jid not in fresh_jids]
  return GroupDiff(
    added=tuple(sorted(added, key=lambda group: group.name)),
    removed=tuple(sorted(removed, key=lambda group: group.name)),
    renamed=tuple(sorted(renamed, key=lambda rename: rename.old_name)),
    modified_subgroups=tuple(modified_subgroups),
  )


def _diff_subgroups(
  parent_jid: str,
  cached: tuple[SubgroupRecord, ...],
  fresh: tuple[SubgroupRecord, ...],
) -> SubgroupDiff:
  cached_by_jid = {subgroup.jid: subgroup for subgroup in cached}
  fresh_jids = {subgroup.jid for subgroup in fresh}
  added: list[SubgroupRecord] = []
  renamed: list[GroupRename] = []
  for fresh_subgroup in fresh:
    cached_subgroup = cached_by_jid.get(fresh_subgroup.jid)
    if cached_subgroup is None:
      added.append(fresh_subgroup)
    elif cached_subgroup.name != fresh_subgroup.name:
      renamed.append(GroupRename(fresh_subgroup.jid, cached_subgroup.name, fresh_subgroup.name))
  removed = tuple(subgroup for subgroup in cached if subgroup.jid not in fresh_jids)
  return SubgroupDiff(parent_jid, tuple(added), removed, tuple(renamed))


class GroupCacheStore:
  """SQLite-backed cache of the joined groups and community subgroups."""

  def __init__(self, storage: SqliteStorage) -> None:
    self._storage = storage

  async def create_schema(self) -> None:
    for statement in SCHEMA_STATEMENTS:
      await self._storage.execute(statement)

  async def get_groups(self) -> list[GroupRecord]:
    """All cached groups (case-insensitive name order), parents carrying their subgroups."""
    group_rows = await self._storage.fetch_all(
      "SELECT jid, name, is_parent FROM cached_groups ORDER BY name COLLATE NOCASE ASC"
    )
    subgroup_rows = await self._storage.fetch_all(
      "SELECT parent_jid, jid, name FROM cached_subgroups ORDER BY name COLLATE NOCASE ASC"
    )
    subgroups_by_parent: dict[str, list[SubgroupRecord]] = {}
    for parent_jid, jid, name in subgroup_rows:
      subgroups_by_parent.setdefault(str(parent_jid), []).append(
        SubgroupRecord(str(parent_jid), str(jid), str(name))
      )
    return [
      GroupRecord(
        jid=str(jid),
        name=str(name),
        is_parent=bool(is_parent),
        subgroups=tuple(subgroups_by_parent.get(str(jid), [])) if is_parent else (),
      )
      for jid, name, is_parent in group_rows
    ]

  async def save_groups(self, fresh: list[GroupRecord], now: datetime) -> None:
    """Replace the cache with `fresh`, dropping groups that are gone."""
    stamp = encode_timestamp(now)
    fresh_jids = {group.jid for group in fresh}
    existing = await self._storage.fetch_all("SELECT jid FROM cached_groups")
    for (jid,) in existing:
      if jid not in fresh_jids:
        await self.remove_group(str(jid))
    for group in fresh:
      await self.add_or_update_group(group, now)
      if group.is_parent:
        await self._storage.execute(
          "DELETE FROM cached_subgroups WHERE parent_jid = ?", (group.jid,)
        )
        await self._storage.execute_many(
          "INSERT INTO cached_subgroups (parent_jid, jid, name, updated_at) VALUES (?, ?, ?, ?) "
          "ON CONFLICT(parent_jid, jid) DO UPDATE SET "
          "name = excluded.name, updated_at = excluded.updated_at",
          [(group.jid, sub.jid, sub.name, stamp) for sub in group.subgroups],
        )

  async def update_group_name(self, jid: str, name: str, now: datetime) -> None:
    stamp = encode_timestamp(now)
    await self._storage.execute(
      "UPDATE cached_groups SET name = ?, updated_at = ? WHERE jid = ?", (name, stamp, jid)
    )
    await self._storage.execute(
      "UPDATE cached_subgroups SET name = ?, updated_at = ? WHERE jid = ?", (name, stamp, jid)
    )

  async def add_or_update_group(self, group: GroupRecord, now: datetime) -> None:
    await self._storage.execute(
      "INSERT INTO cached_groups (jid, name, is_parent, updated_at) VALUES (?, ?, ?, ?) "
      "ON CONFLICT(jid) DO UPDATE SET name = excluded.name, "
      "is_parent = excluded.is_parent, updated_at = excluded.updated_at",
      (group.jid, group.name, int(group.is_parent), encode_timestamp(now)),
    )

  async def remove_group(self, jid: str) -> None:
    await self._storage.execute("DELETE FROM cached_groups WHERE jid = ?", (jid,))

  async def upsert_subgroup_if_parent_cached(
    self, parent_jid: str, subgroup: SubgroupRecord, now: datetime
  ) -> None:
    """Record `subgroup` under `parent_jid` if the parent group is already cached."""
    rows = await self._storage.fetch_all("SELECT 1 FROM cached_groups WHERE jid = ?", (parent_jid,))
    if not rows:
      return
    stamp = encode_timestamp(now)
    await self._storage.execute(
      "UPDATE cached_groups SET is_parent = 1, updated_at = ? WHERE jid = ?",
      (stamp, parent_jid),
    )
    await self._storage.execute(
      "INSERT INTO cached_subgroups (parent_jid, jid, name, updated_at) VALUES (?, ?, ?, ?) "
      "ON CONFLICT(parent_jid, jid) DO UPDATE SET name = excluded.name, "
      "updated_at = excluded.updated_at",
      (parent_jid, subgroup.jid, subgroup.name, stamp),
    )

  async def remove_subgroup(self, parent_jid: str, subgroup_jid: str) -> None:
    await self._storage.execute(
      "DELETE FROM cached_subgroups WHERE parent_jid = ? AND jid = ?",
      (parent_jid, subgroup_jid),
    )
