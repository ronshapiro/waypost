"""`waypost group`: create, inspect, and configure WhatsApp groups over IPC."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import yaml

from waypost.findgroup import (
  DEFAULT_SOCKET_PATH,
  FindGroupError,
  load_findgroup_config,
  resolve_existing_path,
)
from waypost.ipc.client import IpcClient, IpcError, IpcGroupError
from waypost.ipc.types import (
  ConfigureGroupRequest,
  CreateGroupRequest,
  GroupDetailsResponse,
)
from waypost.parsing import parse_duration
from waypost.text.gostr import quote_string
from waypost.whatsapp.backend import MEMBER_ADD_MODES, GroupDetails


class GroupCliError(Exception):
  pass


def register_group_parser(subcommands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
  """Register `waypost group {create,configure,info,invite-link,join,leave}`."""
  group_parser = subcommands.add_parser(
    "group", help="create, inspect, and configure groups via the running service"
  )
  group_subcommands = group_parser.add_subparsers(dest="group_command", required=True)

  create_parser = group_subcommands.add_parser("create", help="create a new WhatsApp group")
  _add_common_arguments(create_parser)
  create_parser.add_argument("--name", required=True, help="group name/subject")
  create_parser.add_argument(
    "--participant",
    dest="participants",
    action="append",
    default=[],
    help="participant JID or phone number (repeatable)",
  )
  create_parser.add_argument(
    "--linked-parent", default=None, help="community parent JID to link as a subgroup"
  )
  create_parser.add_argument(
    "--is-parent", action="store_true", help="create as a community parent group"
  )
  create_parser.add_argument(
    "--approval-mode",
    default="",
    help="community default membership approval mode (for --is-parent)",
  )
  _add_shared_setting_arguments(create_parser)
  create_parser.add_argument(
    "--invite-link", action="store_true", help="fetch and include the group invite link"
  )

  configure_parser = group_subcommands.add_parser(
    "configure", help="configure settings, participants, or links on an existing group"
  )
  _add_common_arguments(configure_parser)
  configure_parser.add_argument("--jid", required=True, help="target group JID")
  configure_parser.add_argument("--name", default=None, help="new group name/subject")
  _add_shared_setting_arguments(configure_parser)
  configure_parser.add_argument(
    "--add",
    dest="add_participants",
    action="append",
    default=[],
    help="add participant (repeatable)",
  )
  configure_parser.add_argument(
    "--remove",
    dest="remove_participants",
    action="append",
    default=[],
    help="remove participant (repeatable)",
  )
  configure_parser.add_argument(
    "--demote",
    dest="demote_participants",
    action="append",
    default=[],
    help="demote admin participant (repeatable)",
  )
  configure_parser.add_argument(
    "--approve-request",
    dest="approve_requests",
    action="append",
    default=[],
    help="approve pending join request JID (repeatable)",
  )
  configure_parser.add_argument(
    "--reject-request",
    dest="reject_requests",
    action="append",
    default=[],
    help="reject pending join request JID (repeatable)",
  )
  configure_parser.add_argument("--link-parent", default=None, help="link group to community JID")
  configure_parser.add_argument(
    "--unlink-parent", default=None, help="unlink group from community JID"
  )
  configure_parser.add_argument(
    "--link-subgroup",
    dest="link_subgroups",
    action="append",
    default=[],
    help="link child subgroup JID to this community (repeatable)",
  )
  configure_parser.add_argument(
    "--unlink-subgroup",
    dest="unlink_subgroups",
    action="append",
    default=[],
    help="unlink child subgroup JID from this community (repeatable)",
  )
  configure_parser.add_argument(
    "--invite-link", action="store_true", help="fetch and include the group invite link"
  )
  configure_parser.add_argument(
    "--revoke-invite-link", action="store_true", help="revoke and return a new invite link"
  )

  info_parser = group_subcommands.add_parser("info", help="show live metadata for one group")
  _add_common_arguments(info_parser)
  info_parser.add_argument("--jid", required=True, help="group JID")
  info_parser.add_argument("--invite-link", action="store_true", help="include the invite link")
  info_parser.add_argument("--requests", action="store_true", help="include pending join requests")

  invite_parser = group_subcommands.add_parser("invite-link", help="get or revoke a group link")
  _add_common_arguments(invite_parser)
  invite_parser.add_argument("--jid", required=True, help="group JID")
  invite_parser.add_argument("--revoke", action="store_true", help="revoke the previous link")

  join_parser = group_subcommands.add_parser("join", help="join a group by invite code or link")
  _add_common_arguments(join_parser)
  join_parser.add_argument("--code", required=True, help="invite code or chat.whatsapp.com link")

  leave_parser = group_subcommands.add_parser("leave", help="leave a WhatsApp group")
  _add_common_arguments(leave_parser)
  leave_parser.add_argument("--jid", required=True, help="group JID")


def _add_common_arguments(parser: argparse.ArgumentParser) -> None:
  parser.add_argument("--config", default="config.yaml")
  parser.add_argument("--account", default="", help="account name under accounts:")
  parser.add_argument("--socket", default="", help="IPC socket of the running service")
  parser.add_argument("--json", action="store_true", help="output JSON instead of text")


def _add_shared_setting_arguments(parser: argparse.ArgumentParser) -> None:
  parser.add_argument("--topic", default=None, help="group description/topic")
  parser.add_argument(
    "--announce",
    action=argparse.BooleanOptionalAction,
    default=None,
    help="only admins can send messages",
  )
  parser.add_argument(
    "--locked",
    action=argparse.BooleanOptionalAction,
    default=None,
    help="only admins can edit group info",
  )
  parser.add_argument(
    "--join-approval",
    dest="join_approval_mode",
    action=argparse.BooleanOptionalAction,
    default=None,
    help="require admin approval before joining",
  )
  parser.add_argument(
    "--member-add-mode",
    choices=sorted(MEMBER_ADD_MODES),
    default=None,
    help="who can add members to the group",
  )
  parser.add_argument("--photo", default=None, help="path to group icon image file")
  parser.add_argument(
    "--disappearing-timer",
    default=None,
    help="disappearing messages timer (seconds or duration like 24h, 0 to disable)",
  )
  parser.add_argument(
    "--promote",
    dest="promote_participants",
    action="append",
    default=[],
    help="promote participant to admin (repeatable)",
  )


_REPO_ROOT = Path(__file__).resolve().parents[3]


def resolve_socket_path(config_path: str, explicit_socket: str) -> str:
  if explicit_socket:
    return explicit_socket
  resolved = resolve_existing_path(config_path)
  if not Path(resolved).exists() and not Path(config_path).is_absolute():
    repo_candidate = _REPO_ROOT / config_path
    if repo_candidate.exists():
      resolved = str(repo_candidate)
  try:
    config = load_findgroup_config(resolved)
  except (OSError, yaml.YAMLError, FindGroupError) as error:
    if config_path != "config.yaml":
      raise GroupCliError(f"failed to load config from {config_path}: {error}") from error
    return DEFAULT_SOCKET_PATH
  return config.socket_path or DEFAULT_SOCKET_PATH


def parse_disappearing_timer_seconds(value: str | None) -> int | None:
  if value is None:
    return None
  stripped = value.strip()
  if re.fullmatch(r"[+-]?\d+", stripped):
    seconds = int(stripped)
  else:
    try:
      duration = parse_duration(stripped)
    except ValueError as error:
      raise GroupCliError(f"invalid disappearing timer {value!r}: {error}") from error
    seconds = round(duration.total_seconds())
  if seconds < 0:
    raise GroupCliError(f"disappearing timer cannot be negative: {value!r}")
  return seconds


def resolve_photo_path(value: str | None) -> str | None:
  if value is None:
    return None
  resolved = Path(value).expanduser().resolve()
  if not resolved.is_file():
    raise GroupCliError(f"photo file not found: {value!r}")
  return str(resolved)


def format_group_details(details: GroupDetails) -> str:
  lines = [
    f"JID: {details.jid}",
    f"Name: {quote_string(details.name)}",
  ]
  if details.owner_jid:
    lines.append(f"Owner: {details.owner_jid}")
  if details.topic:
    lines.append(f"Topic: {quote_string(details.topic)}")
  lines.append(f"Announce: {details.announce} | Locked: {details.locked}")
  if details.is_parent:
    mode = details.default_membership_approval_mode or "default"
    lines.append(f"Community Parent: True (default approval: {mode})")
  if details.linked_parent_jid:
    lines.append(f"Linked Parent: {details.linked_parent_jid}")
  if details.ephemeral_timer_seconds:
    lines.append(f"Disappearing Timer: {details.ephemeral_timer_seconds}s")
  if details.invite_link:
    lines.append(f"Invite Link: {details.invite_link}")
  lines.append(f"Participants ({len(details.participants)}):")
  for participant in details.participants:
    role = (
      " [superadmin]"
      if participant.is_super_admin
      else (" [admin]" if participant.is_admin else "")
    )
    phone = f" ({participant.phone_jid})" if participant.phone_jid else ""
    lines.append(f"  - {participant.jid}{phone}{role}")
  if details.pending_requests:
    lines.append(f"Pending Join Requests ({len(details.pending_requests)}):")
    for requester in details.pending_requests:
      lines.append(f"  - {requester}")
  if details.warnings:
    lines.append("Warnings:")
    for warning in details.warnings:
      lines.append(f"  ! {warning}")
  return "\n".join(lines)


async def run_group_cli(arguments: argparse.Namespace) -> str:
  socket_path = resolve_socket_path(arguments.config, arguments.socket)
  client = IpcClient(socket_path)
  if not await client.is_available():
    raise GroupCliError(f"waypost is not running on {socket_path}; start the service first")

  command = arguments.group_command
  try:
    if command == "create":
      return await _run_create(client, arguments)
    if command == "configure":
      return await _run_configure(client, arguments)
    if command == "info":
      response = await client.get_group_info(
        arguments.jid,
        arguments.account,
        include_invite_link=arguments.invite_link,
        include_requests=arguments.requests,
      )
      return _format_details_output(response, arguments.json)
    if command == "invite-link":
      invite_response = await client.get_group_invite_link(
        arguments.jid, arguments.account, revoke=arguments.revoke
      )
      if arguments.json:
        return json.dumps(invite_response.to_json(), ensure_ascii=False, indent=2)
      return f"JID: {invite_response.jid}\nInvite Link: {invite_response.invite_link}"
    if command == "join":
      response = await client.join_group(arguments.code, arguments.account)
      return _format_details_output(response, arguments.json)
    if command == "leave":
      leave_response = await client.leave_group(arguments.jid, arguments.account)
      if arguments.json:
        return json.dumps(leave_response.to_json(), ensure_ascii=False, indent=2)
      return leave_response.message
  except IpcGroupError as error:
    suffix = f" (created group JID: {error.jid})" if error.jid else ""
    raise GroupCliError(f"{error}{suffix}") from error
  except IpcError as error:
    raise GroupCliError(str(error)) from error
  raise GroupCliError(f"unknown group command: {command!r}")


async def _run_create(client: IpcClient, arguments: argparse.Namespace) -> str:
  request = CreateGroupRequest(
    name=arguments.name,
    account=arguments.account,
    participants=tuple(arguments.participants),
    linked_parent=arguments.linked_parent,
    is_parent=arguments.is_parent,
    default_membership_approval_mode=arguments.approval_mode,
    topic=arguments.topic,
    announce=arguments.announce,
    locked=arguments.locked,
    join_approval_mode=arguments.join_approval_mode,
    member_add_mode=arguments.member_add_mode,
    photo_path=resolve_photo_path(arguments.photo),
    disappearing_timer_seconds=parse_disappearing_timer_seconds(arguments.disappearing_timer),
    promote_participants=tuple(arguments.promote_participants),
    include_invite_link=arguments.invite_link,
  )
  response = await client.create_group(request)
  return _format_details_output(response, arguments.json)


async def _run_configure(client: IpcClient, arguments: argparse.Namespace) -> str:
  request = ConfigureGroupRequest(
    jid=arguments.jid,
    account=arguments.account,
    name=arguments.name,
    topic=arguments.topic,
    announce=arguments.announce,
    locked=arguments.locked,
    join_approval_mode=arguments.join_approval_mode,
    member_add_mode=arguments.member_add_mode,
    photo_path=resolve_photo_path(arguments.photo),
    disappearing_timer_seconds=parse_disappearing_timer_seconds(arguments.disappearing_timer),
    add_participants=tuple(arguments.add_participants),
    remove_participants=tuple(arguments.remove_participants),
    promote_participants=tuple(arguments.promote_participants),
    demote_participants=tuple(arguments.demote_participants),
    approve_requests=tuple(arguments.approve_requests),
    reject_requests=tuple(arguments.reject_requests),
    link_parent=arguments.link_parent,
    unlink_parent=arguments.unlink_parent,
    link_subgroups=tuple(arguments.link_subgroups),
    unlink_subgroups=tuple(arguments.unlink_subgroups),
    include_invite_link=arguments.invite_link,
    revoke_invite_link=arguments.revoke_invite_link,
  )
  response = await client.configure_group(request)
  return _format_details_output(response, arguments.json)


def _format_details_output(response: GroupDetailsResponse, as_json: bool) -> str:
  if as_json:
    return json.dumps(response.to_json(), ensure_ascii=False, indent=2)
  return format_group_details(response.group)
