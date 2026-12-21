"""Golden tests for `diff_groups`; ports `TestStore_DiffGroups` (`pkg/groupcache`)."""

import json
from pathlib import Path

import pytest

from waypost.groupcache import GroupRecord, SubgroupRecord, diff_groups

CASES = json.loads(
  (Path(__file__).resolve().parents[1] / "golden" / "groupcache_diff.json").read_text("utf-8")
)


def to_group(raw: dict) -> GroupRecord:
  return GroupRecord(
    jid=raw["jid"],
    name=raw["name"],
    is_parent=raw["is_parent"],
    subgroups=tuple(
      SubgroupRecord(s["parent_jid"], s["jid"], s["name"]) for s in raw.get("subgroups", [])
    ),
  )


def group_json(group: GroupRecord) -> dict:
  out: dict = {"jid": group.jid, "name": group.name, "is_parent": group.is_parent}
  if group.subgroups:
    out["subgroups"] = [sg_json(sg) for sg in group.subgroups]
  return out


def sg_json(sg: SubgroupRecord) -> dict:
  return {"parent_jid": sg.parent_jid, "jid": sg.jid, "name": sg.name}


def rename_json(rename) -> dict:
  return {"jid": rename.jid, "old_name": rename.old_name, "new_name": rename.new_name}


def diff_json(diff) -> dict:
  """Serialize like Go's `omitempty` JSON so it can be compared with the fixture."""
  out: dict = {}
  if diff.added:
    out["added"] = [group_json(g) for g in diff.added]
  if diff.removed:
    out["removed"] = [group_json(g) for g in diff.removed]
  if diff.renamed:
    out["renamed"] = [rename_json(r) for r in diff.renamed]
  if diff.modified_subgroups:
    out["modified_subgroups"] = []
    for sub in diff.modified_subgroups:
      entry: dict = {"parent_jid": sub.parent_jid}
      if sub.added:
        entry["added"] = [sg_json(s) for s in sub.added]
      if sub.removed:
        entry["removed"] = [sg_json(s) for s in sub.removed]
      if sub.renamed:
        entry["renamed"] = [rename_json(r) for r in sub.renamed]
      out["modified_subgroups"].append(entry)
  out["has_changes"] = diff.has_changes()
  return out


def without_updated_at(value):
  """`updated_at` is storage metadata (P4); the Python records do not carry it."""
  if isinstance(value, dict):
    return {k: without_updated_at(v) for k, v in value.items() if k != "updated_at"}
  if isinstance(value, list):
    return [without_updated_at(v) for v in value]
  return value


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_diff_groups_golden(case):
  cached = [to_group(g) for g in case["input"]["cached"] or []]
  fresh = [to_group(g) for g in case["input"]["fresh"] or []]
  got = diff_json(diff_groups(cached, fresh))
  assert got == without_updated_at(case["output"])
