"""`waypost` command line entry point."""

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

from waypost.config import ConfigError
from waypost.group_cli import register_group_parser


def build_parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser(prog="waypost")
  subcommands = parser.add_subparsers(dest="command", required=True)
  import_threads = subcommands.add_parser(
    "import-threads", help="import email threads from the Go service's app.db"
  )
  import_threads.add_argument("--from", dest="source", type=Path, required=True)
  import_threads.add_argument("--config", default="config.yaml")

  run = subcommands.add_parser("run", help="run the persistent service")
  run.add_argument("--config", default="config.yaml")
  run.add_argument(
    "--wait-on-config-error",
    action=argparse.BooleanOptionalAction,
    default=True,
    help=(
      "on fatal config validation errors, send an alert and wait for a config change or stop "
      "signal instead of exiting (default: enabled)"
    ),
  )

  run_daily_doc = subcommands.add_parser(
    "run-daily-doc", help="send every daily_doc_message doc now, once, and exit"
  )
  run_daily_doc.add_argument("--config", default="config.yaml")

  run_daily_emoji_count = subcommands.add_parser(
    "run-daily-emoji-count",
    help="sync every daily_emoji_count_doc action now, once, and exit",
  )
  run_daily_emoji_count.add_argument("--config", default="config.yaml")

  run_jobs = subcommands.add_parser(
    "run-jobs", help="run every scheduled job for an action type now, once, and exit"
  )
  run_jobs.add_argument("--config", default="config.yaml")
  run_jobs.add_argument("type_name", help="action type, e.g. daily_doc_message or arvit_reminder")

  sync_plugins = subcommands.add_parser(
    "sync-plugins", help="install or upgrade external plugins declared under plugins: in config"
  )
  sync_plugins.add_argument("--config", default="config.yaml")

  plugins_state = subcommands.add_parser(
    "plugins-state",
    help="print a fingerprint of configured plugin sources and remote git commits",
  )
  plugins_state.add_argument("--config", default="config.yaml")
  action_command = subcommands.add_parser(
    "action-command", help="run an action's developer command (e.g. prayer_times_sync test-sync)"
  )
  action_command.add_argument("--config", default="config.yaml")
  action_command.add_argument("type_name", help="action type, e.g. prayer_times_sync")
  action_command.add_argument("name", help="command name")
  action_command.add_argument("arguments", nargs=argparse.REMAINDER)

  pair = subcommands.add_parser("pair", help="link an account as a new WhatsApp device (scan a QR)")
  pair.add_argument("--config", default="config.yaml")
  pair.add_argument("--account", default="primary", help='"primary" or a name under accounts:')

  check_commit = subcommands.add_parser(
    "check-commit", help="check that the checkout is on the latest GitHub commit, then exit"
  )
  check_commit.add_argument("--config", default="config.yaml")

  findgroup = subcommands.add_parser("findgroup", help="list joined groups and their JIDs")
  findgroup.add_argument("--config", default="config.yaml")
  findgroup.add_argument("--account", default="", help="account name under accounts:")
  findgroup.add_argument("--app-db", default="", help="group cache database")
  findgroup.add_argument("--db", default="", help="WhatsApp session database")
  findgroup.add_argument("--socket", default="", help="IPC socket of the running service")
  findgroup.add_argument("--reconnect", action="store_true", help="ask the service to reconnect")
  findgroup.add_argument("--pause", default="", help="ask the service to pause (e.g. 30s, 1m)")
  findgroup.add_argument("--refresh", action="store_true", help="fetch groups from WhatsApp")

  inspect = subcommands.add_parser("inspect", help="print a card for every incoming message")
  inspect.add_argument("--config", default="config.yaml")
  inspect.add_argument("--account", default="primary", help='"primary" or a name under accounts:')
  inspect.add_argument("--db", default="", help="WhatsApp session database (overrides --account)")

  register_group_parser(subcommands)
  return parser


def main(argv: list[str] | None = None) -> int:
  arguments = build_parser().parse_args(argv)
  if arguments.command == "import-threads":
    return _run_import_threads(arguments.config, arguments.source)
  if arguments.command == "run":
    return _run_service(arguments.config, wait_on_config_error=arguments.wait_on_config_error)
  if arguments.command == "run-daily-doc":
    return _run_jobs_once(arguments.config, "daily_doc_message")
  if arguments.command == "run-daily-emoji-count":
    return _run_jobs_once(arguments.config, "daily_emoji_count_doc")
  if arguments.command == "run-jobs":
    return _run_jobs_once(arguments.config, arguments.type_name)
  if arguments.command == "sync-plugins":
    return _run_sync_plugins(arguments.config)
  if arguments.command == "plugins-state":
    return _run_plugins_state(arguments.config)
  if arguments.command == "action-command":
    return _run_action_command(
      arguments.config, arguments.type_name, arguments.name, arguments.arguments
    )
  if arguments.command == "pair":
    return _run_pair(arguments.config, arguments.account)
  if arguments.command == "check-commit":
    return _run_check_commit(arguments.config)
  if arguments.command == "findgroup":
    return _run_findgroup(arguments)
  if arguments.command == "inspect":
    return _run_inspect(arguments.config, arguments.account, arguments.db)
  if arguments.command == "group":
    return _run_group(arguments)
  return 2


def _configure_logging() -> None:
  logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def _run_service(config_path: str, *, wait_on_config_error: bool = True) -> int:
  from waypost.app import ServiceStartError, run_service

  _configure_logging()
  try:
    asyncio.run(run_service(config_path, wait_on_config_error=wait_on_config_error))
  except (ConfigError, ServiceStartError) as error:
    print(f"[Main] cannot start: {error}", file=sys.stderr)
    return 1
  return 0


def _run_jobs_once(config_path: str, type_name: str) -> int:
  from waypost.app import ServiceStartError, run_jobs_once

  _configure_logging()
  try:
    asyncio.run(run_jobs_once(config_path, type_name))
  except (ConfigError, ServiceStartError) as error:
    print(f"[Main] cannot start: {error}", file=sys.stderr)
    return 1
  return 0


def _run_sync_plugins(config_path: str) -> int:
  from waypost.app import ServiceStartError, sync_plugins

  _configure_logging()
  try:
    asyncio.run(sync_plugins(config_path))
  except (ConfigError, ServiceStartError) as error:
    print(f"[Main] sync-plugins failed: {error}", file=sys.stderr)
    return 1
  return 0


def _run_plugins_state(config_path: str) -> int:
  from waypost.app import ServiceStartError, plugins_state_fingerprint

  try:
    fingerprint = asyncio.run(plugins_state_fingerprint(config_path))
  except (ConfigError, ServiceStartError) as error:
    print(f"[Main] plugins-state failed: {error}", file=sys.stderr)
    return 1
  if fingerprint:
    print(fingerprint)
  return 0


def _run_action_command(
  config_path: str, type_name: str, name: str, command_arguments: list[str]
) -> int:
  from waypost.app import run_action_command

  _configure_logging()
  try:
    return asyncio.run(run_action_command(config_path, type_name, name, command_arguments))
  except (ConfigError, KeyError) as error:
    print(f"[Main] action-command failed: {error}", file=sys.stderr)
    return 1


def _run_pair(config_path: str, account_name: str) -> int:
  from waypost.app import build_registry
  from waypost.config import load_config
  from waypost.whatsapp.pairing import pair_account

  _configure_logging()
  try:
    settings = load_config(
      config_path, build_registry(), allow_placeholders=True, allow_uninstalled_plugins=True
    ).settings
  except ConfigError as error:
    print(f"[Main] cannot load config: {error}", file=sys.stderr)
    return 1

  wanted = account_name.strip()
  if wanted.lower() == "primary":
    db_path = settings.db_path
  elif (account := settings.get_account(wanted)) is not None:
    db_path = account.db_path
  else:
    known = ", ".join(f"{a.name!r} ({a.db_path})" for a in settings.accounts)
    print(
      f"[Main] account {wanted!r} not found in {config_path}. Available: {known}", file=sys.stderr
    )
    return 1

  artifact_dir = os.environ.get("ANTIGRAVITY_ARTIFACT_DIR")
  paired = asyncio.run(
    pair_account(
      wanted,
      db_path,
      settings.device_name,
      artifact_dir=Path(artifact_dir) if artifact_dir else None,
    )
  )
  return 0 if paired else 1


def _run_check_commit(config_path: str) -> int:
  from waypost.app import build_registry
  from waypost.commit_checker import CommitChecker
  from waypost.config import load_config
  from waypost.services.git import GitCli

  _configure_logging()
  try:
    settings = load_config(
      config_path, build_registry(), allow_placeholders=True, allow_uninstalled_plugins=True
    ).settings
  except ConfigError as error:
    print(f"[Main] cannot load config: {error}", file=sys.stderr)
    return 1

  logging.info("[Main] Verifying running commit against GitHub...")
  git = GitCli()
  result = asyncio.run(CommitChecker(settings, git, git.running_commit).check_commit())
  if result.error_message:
    print(f"[Main] Commit verification check failed: {result.error_message}", file=sys.stderr)
    return 1
  if not result.ok:
    return 1
  logging.info(
    "[Main] Commit verification successful: running commit matches latest GitHub commit."
  )
  return 0


def _run_findgroup(arguments: argparse.Namespace) -> int:
  from waypost.findgroup import FindGroupError, FindGroupOptions, run_findgroup

  options = FindGroupOptions(
    config=arguments.config,
    account=arguments.account,
    app_db=arguments.app_db,
    db=arguments.db,
    socket=arguments.socket,
    reconnect=arguments.reconnect,
    pause=arguments.pause,
    refresh=arguments.refresh,
  )
  try:
    asyncio.run(run_findgroup(options))
  except FindGroupError as error:
    print(f"[findgroup] {error}", file=sys.stderr)
    return 1
  return 0


def _run_inspect(config_path: str, account_name: str, explicit_db: str) -> int:
  from waypost.app import build_registry
  from waypost.config import load_config
  from waypost.inspector import run_inspector
  from waypost.ipc.client import IpcClient
  from waypost.whatsapp.standalone import StandaloneConnectError

  _configure_logging()
  try:
    settings = load_config(
      config_path, build_registry(), allow_placeholders=True, allow_uninstalled_plugins=True
    ).settings
  except ConfigError as error:
    print(f"[Inspector] cannot load config: {error}", file=sys.stderr)
    return 1
  if account_name.strip().lower() == "primary":
    db_path = settings.db_path
  elif (account := settings.get_account(account_name.strip())) is not None:
    db_path = account.db_path
  else:
    print(f"[Inspector] account {account_name!r} not found in {config_path}", file=sys.stderr)
    return 1
  db_path = explicit_db or db_path

  if asyncio.run(IpcClient(settings.get_socket_path()).is_available()):
    print(
      f"[Inspector] the service is running ({settings.get_socket_path()}). Stop it first: "
      "two connections on one session keep replacing each other.",
      file=sys.stderr,
    )
    return 1
  try:
    asyncio.run(run_inspector(db_path, account_name, settings.device_name))
  except StandaloneConnectError as error:
    print(f"[Inspector] {error}", file=sys.stderr)
    return 1
  return 0


def _run_import_threads(config_path: str, source: Path) -> int:
  from waypost.app import import_email_threads

  try:
    result = asyncio.run(import_email_threads(config_path, source))
  except (ConfigError, FileNotFoundError) as error:
    print(f"[Main] import-threads failed: {error}", file=sys.stderr)
    return 1
  print(f"[Main] imported {result.threads} thread(s) and {result.message_mappings} mapping(s)")
  return 0


def _run_group(arguments: argparse.Namespace) -> int:
  from waypost.group_cli import GroupCliError, run_group_cli

  try:
    output = asyncio.run(run_group_cli(arguments))
  except GroupCliError as error:
    print(f"[group] {error}", file=sys.stderr)
    return 1
  print(output)
  return 0


if __name__ == "__main__":
  sys.exit(main())
