"""The `group_echo` action: copy messages from selected JIDs between two groups."""

from __future__ import annotations

import hashlib
import re
from collections import OrderedDict
from collections.abc import Sequence
from pathlib import Path
from typing import ClassVar

from waypost.actions.group_echo.config import (
  ALLOWED_PREFIX_PLACEHOLDERS,
  EchoJidEntry,
  GroupEchoConfig,
  is_valid_group_jid,
  is_valid_sender_jid,
  unknown_prefix_placeholders,
)
from waypost.api import (
  DEFAULT_USER_SERVER,
  AccountName,
  Action,
  ActionContext,
  AppConfigView,
  Batching,
  IncomingMessage,
  MediaAttachment,
  MediaType,
  RuleInfo,
  format_phone_number,
  is_placeholder,
  split_jid,
  to_non_agent_device,
)

_MAX_RECENT_ECHOES = 500
_PLACEHOLDER_PATTERN = re.compile(r"\{(" + "|".join(sorted(ALLOWED_PREFIX_PLACEHOLDERS)) + r")\}")


def format_echo_prefix(template: str, message: IncomingMessage) -> str:
  """Render a sender prefix template using the incoming message's sender metadata."""
  if not template:
    return ""
  phone_digits = message.phone_digits()
  formatted_phone = format_phone_number(phone_digits) if phone_digits else ""
  if not formatted_phone:
    user, server = split_jid(message.sender_jid)
    if server and user:
      formatted_phone = user
  values = {
    "name": message.sender_name.strip() or message.sender_display(),
    "phone": formatted_phone,
    "number": formatted_phone,
    "jid": to_non_agent_device(message.sender_jid),
    "display": message.sender_display(),
  }
  return _PLACEHOLDER_PATTERN.sub(lambda match: values[match.group(1)], template)


def _match_sender_entry(
  entries: Sequence[EchoJidEntry], message: IncomingMessage
) -> EchoJidEntry | None:
  sender_jid = to_non_agent_device(message.sender_jid)
  phone_digits = message.phone_digits()
  phone_jid = f"{phone_digits}@{DEFAULT_USER_SERVER}" if phone_digits else ""
  for entry in entries:
    normalized = entry.normalized_jid()
    if normalized == sender_jid or (phone_jid and normalized == phone_jid):
      return entry
  return None


def _sha256_bytes(payload: bytes) -> str:
  return hashlib.sha256(payload).hexdigest()


def _read_bytes(path: str) -> bytes:
  return Path(path).read_bytes()


class GroupEchoAction(Action):
  """Echo messages from configured sender JIDs between source and target groups."""

  type_name = "group_echo"
  Config = GroupEchoConfig
  batching: ClassVar[Batching] = Batching.NONE

  config: GroupEchoConfig

  def __init__(self, config: GroupEchoConfig, rule: RuleInfo) -> None:
    super().__init__(config, rule)
    # Tracks recently sent echoes to prevent infinite loops when the sending account is also
    # listed in the reverse direction.
    self._recent_echoes: OrderedDict[tuple[str, ...], None] = OrderedDict()

  def source_group_jid(self) -> str:
    """Return the rule's `group_jid` normalized."""
    return to_non_agent_device(self.rule.group_jid.strip())

  def target_group_jid(self) -> str:
    """Return the configured target group JID."""
    return to_non_agent_device(self.config.target_group_jid.strip())

  def additional_group_jids(self) -> set[str]:
    """Listen to `target_group_jid` in addition to `rule.group_jid`."""
    target = self.target_group_jid()
    if target and target != self.source_group_jid():
      return {target}
    return set()

  def validate(self, app: AppConfigView) -> list[str]:
    errors: list[str] = []
    source = self.source_group_jid()
    target = self.target_group_jid()

    if not target:
      errors.append(f"action {self.type_name!r} requires 'target_group_jid'")
    elif not is_placeholder(target) and not is_valid_group_jid(target):
      errors.append(
        f"invalid target_group_jid {self.config.target_group_jid!r}: expected group JID"
      )

    if source and target and source == target:
      errors.append("'group_jid' and 'target_group_jid' must be different groups")

    if not self.config.source_to_target and not self.config.target_to_source:
      errors.append(
        f"action {self.type_name!r} requires at least one entry in "
        "'source_to_target' or 'target_to_source'"
      )

    for direction_name, entries in (
      ("source_to_target", self.config.source_to_target),
      ("target_to_source", self.config.target_to_source),
    ):
      for index, entry in enumerate(entries, start=1):
        if not entry.jid.strip():
          errors.append(f"{direction_name}[{index}]: 'jid' is required")
        elif not is_placeholder(entry.jid) and not is_valid_sender_jid(entry.jid):
          errors.append(f"{direction_name}[{index}]: invalid jid {entry.jid!r}")
        unknown = unknown_prefix_placeholders(entry.prefix)
        if unknown:
          allowed = ", ".join(f"{{{name}}}" for name in sorted(ALLOWED_PREFIX_PLACEHOLDERS))
          errors.append(
            f"{direction_name}[{index}]: unknown prefix placeholder(s) "
            f"{', '.join(unknown)}; supported: {allowed}"
          )

    whatsapp_account = self.config.whatsapp_account.strip()
    if whatsapp_account and not app.has_account(whatsapp_account):
      errors.append(f"whatsapp account {whatsapp_account!r} not found in configured accounts")
    return errors

  def needs_media(self, media_type: MediaType) -> bool:
    return True

  async def handle(self, ctx: ActionContext, messages: list[IncomingMessage]) -> None:
    account = self.config.whatsapp_account.strip() or self.rule.account or None
    source_jid = self.source_group_jid()
    target_jid = self.target_group_jid()

    for message in messages:
      chat_jid = to_non_agent_device(message.chat_jid)
      if chat_jid == source_jid:
        entries = self.config.source_to_target
        destination_jid = target_jid
      elif chat_jid == target_jid:
        entries = self.config.target_to_source
        destination_jid = source_jid
      else:
        continue

      entry = _match_sender_entry(entries, message)
      if entry is None:
        continue

      media_bytes = await self._load_media_bytes(ctx, message.media)
      if self._consume_if_echoed(chat_jid, message, media_bytes):
        continue

      prefix = format_echo_prefix(entry.prefix, message)
      await self._send_echo(ctx, account, destination_jid, message, prefix, media_bytes)

  async def _load_media_bytes(
    self, ctx: ActionContext, media: MediaAttachment | None
  ) -> bytes | None:
    if media is None or not media.path:
      return None
    return await ctx.run_blocking(_read_bytes, media.path)

  def _remember_echo(self, fingerprint: tuple[str, ...]) -> None:
    self._recent_echoes[fingerprint] = None
    self._recent_echoes.move_to_end(fingerprint)
    while len(self._recent_echoes) > _MAX_RECENT_ECHOES:
      self._recent_echoes.popitem(last=False)

  def _consume_if_echoed(
    self, chat_jid: str, message: IncomingMessage, media_bytes: bytes | None
  ) -> bool:
    if message.media is not None and media_bytes is not None:
      fingerprint = (
        chat_jid,
        message.media.media_type.value,
        _sha256_bytes(media_bytes),
        message.text,
      )
    else:
      fingerprint = (chat_jid, "text", message.text)
    if fingerprint in self._recent_echoes:
      del self._recent_echoes[fingerprint]
      return True
    return False

  async def _send_echo(
    self,
    ctx: ActionContext,
    account: AccountName,
    destination_jid: str,
    message: IncomingMessage,
    prefix: str,
    media_bytes: bytes | None,
  ) -> None:
    media = message.media
    if media is not None and media_bytes is not None:
      caption = f"{prefix}{message.text}" if message.text else prefix.rstrip()
      if media.media_type == MediaType.IMAGE:
        self._remember_echo(
          (destination_jid, MediaType.IMAGE.value, _sha256_bytes(media_bytes), caption)
        )
        await ctx.whatsapp.send_image(account, destination_jid, media_bytes, caption=caption)
        return
      if media.media_type == MediaType.VIDEO:
        self._remember_echo(
          (destination_jid, MediaType.VIDEO.value, _sha256_bytes(media_bytes), caption)
        )
        await ctx.whatsapp.send_video(account, destination_jid, media_bytes, caption=caption)
        return
      if media.media_type in (MediaType.AUDIO, MediaType.VOICE):
        if prefix.strip():
          prefix_text = prefix.rstrip()
          self._remember_echo((destination_jid, "text", prefix_text))
          await ctx.whatsapp.send_text(account, destination_jid, prefix_text)
        ptt = media.media_type == MediaType.VOICE
        self._remember_echo(
          (destination_jid, media.media_type.value, _sha256_bytes(media_bytes), "")
        )
        await ctx.whatsapp.send_audio(account, destination_jid, media_bytes, ptt=ptt)
        return
      if media.media_type == MediaType.DOCUMENT:
        self._remember_echo(
          (destination_jid, MediaType.DOCUMENT.value, _sha256_bytes(media_bytes), caption)
        )
        await ctx.whatsapp.send_document(
          account,
          destination_jid,
          media_bytes,
          caption=caption,
          file_name=media.file_name,
          mime_type=media.mime_type,
        )
        return

    text = f"{prefix}{message.text}" if message.text else prefix.rstrip()
    if not text:
      return
    self._remember_echo((destination_jid, "text", text))
    await ctx.whatsapp.send_text(account, destination_jid, text)
