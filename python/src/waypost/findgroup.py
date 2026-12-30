"""`waypost findgroup`: list joined groups and their JIDs. Port of `cmd/findgroup`.

If the service is running, it asks it over IPC (and `--reconnect` / `--pause` control it).
Otherwise it reads the local group cache, or connects to WhatsApp itself to refresh it.
The config is read loosely (only the paths), so a half-filled config still works.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from waypost.groupcache import GroupCacheStore, GroupDiff, GroupRecord, diff_groups
from waypost.ipc.client import IpcClient, IpcError
from waypost.parsing import parse_duration
from waypost.storage import SqliteStorage
from waypost.text.gostr import quote_string
from waypost.whatsapp.account import sanitize_account_name
from waypost.whatsapp.standalone import StandaloneConnectError, connect_existing_session

DEFAULT_SOCKET_PATH = "/tmp/waypost.sock"
_PYTHON_PROJECT = Path(__file__).resolve().parents[2]  # python/ (holds state/)
_MATCH_WORDS = ("רק הודעות", "בר לב", "הודעות", "מנחה")


class FindGroupError(Exception):
  pass


@dataclass(frozen=True)
class FindGroupAccount:
  name: str = ""
  db_path: str = ""


@dataclass(frozen=True)
class FindGroupConfig:
  db_path: str = ""
  app_db_path: str = ""
  socket_path: str = ""
  device_name: str = ""
  accounts: tuple[FindGroupAccount, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class FindGroupOptions:
  config: str = "config.yaml"
  account: str = ""
  app_db: str = ""
  db: str = ""
  socket: str = ""
  reconnect: bool = False
  pause: str = ""
  refresh: bool = False


def load_findgroup_config(path: str) -> FindGroupConfig:
  """Just the keys findgroup needs; other keys are ignored. Raises OSError / yaml.YAMLError."""
  data = yaml.safe_load(Path(path).read_text()) or {}
  if not isinstance(data, dict):
    raise FindGroupError(f"{path} is not a YAML mapping")
  accounts = tuple(
    FindGroupAccount(str(item.get("name", "")), str(item.get("db_path", "")))
    for item in data.get("accounts") or []
    if isinstance(item, dict)
  )
  return FindGroupConfig(
    db_path=str(data.get("db_path") or ""),
    app_db_path=str(data.get("app_db_path") or ""),
    socket_path=str(data.get("socket_path") or ""),
    device_name=str(data.get("device_name") or ""),
    accounts=accounts,
  )


def resolve_existing_path(path: str, base: Path = _PYTHON_PROJECT) -> str:
  """`path` if it exists, else the same path under `base`, else its file name under `base`.

  Lets the tool run from any directory (Go did the same with a hard-coded checkout path).
  """
  if not path or Path(path).exists():
    return path
  for candidate in (base / path, base / Path(path).name):
    if candidate.exists():
      return str(candidate)
  return path


def resolve_account_paths(
  config: FindGroupConfig | None, account_name: str, explicit_db: str, explicit_app_db: str
) -> tuple[str, str]:
  """(session DB, group-cache DB) for the account. Explicit flags win over the config."""
  db_path, app_db_path = explicit_db, explicit_app_db
  wanted = account_name.strip()
  if wanted and wanted.lower() != "primary":
    accounts = config.accounts if config else ()
    found = next((a for a in accounts if a.name.lower() == wanted.lower()), None)
    if found is None:
      available = ", ".join(a.name for a in accounts)
      raise FindGroupError(
        f"account {quote_string(wanted)} not found in config. Available accounts: {available}"
      )
    db_path = db_path or found.db_path
    if not app_db_path:
      base_directory = Path(config.app_db_path).parent if config and config.app_db_path else None
      base = str(base_directory) if base_directory is not None else "./data"
      app_db_path = str(Path(base) / f"app_{sanitize_account_name(wanted)}.db")
  else:
    db_path = db_path or (config.db_path if config and config.db_path else "./whatsapp.db")
    app_db_path = app_db_path or (
      config.app_db_path if config and config.app_db_path else "./data/app.db"
    )
  return resolve_existing_path(db_path), resolve_existing_path(app_db_path)


# --- output ------------------------------------------------------------------------------


def is_match(name: str) -> bool:
  """Names worth highlighting: the school/community announcement groups."""
  return any(word in name for word in _MATCH_WORDS)


def format_groups(groups: list[GroupRecord]) -> str:
  lines = [f"=== Total Joined Groups: {len(groups)} ===", ""]
  matches: list[str] = []
  for group in groups:
    lines.append(f"JID: {group.jid:<35} | Name: {quote_string(group.name)}")
    if is_match(group.name):
      matches.append(f"Group: {quote_string(group.name)} -> {group.jid}")
    for subgroup in group.subgroups:
      lines.append(f"  ↳ [SubGroup] JID: {subgroup.jid:<31} | Name: {quote_string(subgroup.name)}")
      if is_match(subgroup.name):
        matches.append(f"SubGroup: {quote_string(subgroup.name)} -> {subgroup.jid}")
  lines += ["", "========================================", f"MATCHES FOUND ({len(matches)}):"]
  lines += [f" -> {match}" for match in matches]
  lines.append("========================================")
  return "\n".join(lines)


def format_diff(diff: GroupDiff) -> str:
  if not diff.has_changes():
    return "\n[Cache Status] No changes detected since last refresh."
  lines = ["", "========================================", "CHANGES DETECTED SINCE LAST RUN:"]
  for group in diff.added:
    lines.append(f" + [NEW] JID: {group.jid:<35} | Name: {quote_string(group.name)}")
  for group in diff.removed:
    lines.append(f" - [REMOVED] JID: {group.jid:<31} | Name: {quote_string(group.name)}")
  for rename in diff.renamed:
    lines.append(
      f" ~ [RENAMED] JID: {rename.jid:<31} | "
      f"{quote_string(rename.old_name)} -> {quote_string(rename.new_name)}"
    )
  for modified in diff.modified_subgroups:
    lines.append(f" ~ [COMMUNITY SUBGROUPS MODIFIED] Parent JID: {modified.parent_jid}")
    for sub in modified.added:
      lines.append(f"    + [NEW SUBGROUP] JID: {sub.jid:<31} | Name: {quote_string(sub.name)}")
    for sub in modified.removed:
      lines.append(f"    - [REMOVED SUBGROUP] JID: {sub.jid:<27} | Name: {quote_string(sub.name)}")
    for rename in modified.renamed:
      lines.append(
        f"    ~ [RENAMED SUBGROUP] JID: {rename.jid:<27} | "
        f"{quote_string(rename.old_name)} -> {quote_string(rename.new_name)}"
      )
  lines.append("========================================")
  return "\n".join(lines)


# --- the command -------------------------------------------------------------------------


async def run_findgroup(options: FindGroupOptions) -> None:
  """Raises `FindGroupError` for anything that should end the command with an error."""
  config_path = resolve_existing_path(options.config)
  try:
    config: FindGroupConfig | None = load_findgroup_config(config_path)
  except (OSError, yaml.YAMLError, FindGroupError) as error:
    if options.account:
      raise FindGroupError(f"Failed to load config from {config_path}: {error}") from error
    config = None

  socket_path = options.socket or (config.socket_path if config else "") or DEFAULT_SOCKET_PATH
  client = IpcClient(socket_path)
  if await client.is_available():
    if await _ask_running_service(client, socket_path, options):
      return
  elif options.reconnect or options.pause:
    raise FindGroupError("waypost is not running; cannot perform reconnect or pause operations")

  await _list_without_service(config, options)


async def _ask_running_service(
  client: IpcClient, socket_path: str, options: FindGroupOptions
) -> bool:
  """Handle the request through the service. False: fall back to the local database."""
  if options.reconnect:
    try:
      response = await client.reconnect(options.account)
    except IpcError as error:
      raise FindGroupError(
        f"Failed to reconnect account {options.account!r} via IPC: {error}"
      ) from error
    print(f"Success: {response.message}")
    return True
  if options.pause:
    try:
      duration = parse_duration(options.pause)
    except ValueError as error:
      raise FindGroupError(f"Invalid pause duration {options.pause!r}: {error}") from error
    try:
      response = await client.pause(options.account, duration)
    except IpcError as error:
      raise FindGroupError(
        f"Failed to pause account {options.account!r} via IPC: {error}"
      ) from error
    print(f"Success: {response.message}")
    return True

  print(f"Connected to running waypost via {socket_path}")
  if options.account:
    print(f"Using account: {options.account}")
  if options.refresh:
    print("Requesting WhatsApp group refresh from running service...")
  try:
    response = await client.get_groups(options.account, options.refresh)
  except (IpcError, OSError) as error:
    print(f"[Warning] IPC query failed: {error}. Falling back to local database...")
    return False
  print(format_groups(list(response.groups)))
  if response.refreshed:
    print("\n(Refreshed live from WhatsApp via running waypost)")
  else:
    print("\n(Showing cached results from running service. Run with --refresh to update)")
  return True


async def _list_without_service(config: FindGroupConfig | None, options: FindGroupOptions) -> None:
  db_path, app_db_path = resolve_account_paths(config, options.account, options.db, options.app_db)
  if options.account:
    print(f"Using account: {options.account} (DB: {db_path})")

  storage = SqliteStorage(app_db_path)
  try:
    cache = GroupCacheStore(storage)
    await cache.create_schema()
    cached = await cache.get_groups()
    if cached and not options.refresh:
      print(format_groups(cached))
      print(
        f"\n(Showing cached results from {app_db_path}. "
        "Run with --refresh to query WhatsApp for updates)"
      )
      return

    if cached:
      print("Refreshing groups from WhatsApp server directly (service is not running)...")
    else:
      print(
        "No cached groups found. "
        "Fetching groups from WhatsApp server directly (service is not running)..."
      )
    device_name = (config.device_name if config else "") or "waypost"
    fresh = await _fetch_directly(db_path, options.account or "primary", device_name)
    print(format_groups(fresh))
    if cached:
      print(format_diff(diff_groups(cached, fresh)))
    await cache.save_groups(fresh, datetime.now().astimezone())
    print(f"\n(Cached {len(fresh)} group(s) to {app_db_path})")
  finally:
    storage.close()


async def _fetch_directly(db_path: str, account_name: str, device_name: str) -> list[GroupRecord]:
  try:
    backend = await connect_existing_session(
      db_path, account_name, device_name, timeout=timedelta(seconds=30)
    )
  except StandaloneConnectError as error:
    raise FindGroupError(str(error)) from error
  try:
    print(f"Logged in account JID: {await backend.own_jid()}\n")
    try:
      return await backend.fetch_groups()
    except Exception as error:
      raise FindGroupError(f"Failed to fetch groups from WhatsApp server: {error}") from error
  finally:
    await backend.stop()
