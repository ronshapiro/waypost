"""Config model of the `group_echo` action."""

from __future__ import annotations

import re
from typing import Annotated

from pydantic import AliasChoices, BaseModel, BeforeValidator, ConfigDict, Field

from waypost.api import (
  DEFAULT_USER_SERVER,
  ActionConfig,
  extract_digits,
  is_group,
  is_placeholder,
  split_jid,
  to_non_agent_device,
)

ALLOWED_PREFIX_PLACEHOLDERS = frozenset({"name", "phone", "number", "jid", "display"})
_PLACEHOLDER_TOKEN = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


class EchoJidEntry(BaseModel):
  """One allowed sender JID and an optional prefix format for echoed messages."""

  model_config = ConfigDict(extra="forbid")

  jid: str = ""
  prefix: str = Field(default="", validation_alias=AliasChoices("prefix", "format"))

  def normalized_jid(self) -> str:
    """Normalize to `user@server` (or `<digits>@s.whatsapp.net` for bare phone numbers)."""
    cleaned = self.jid.strip()
    if not cleaned or is_placeholder(cleaned):
      return cleaned
    if "@" in cleaned:
      return to_non_agent_device(cleaned)
    digits = extract_digits(cleaned)
    if digits and cleaned.lstrip("+").isdigit():
      return f"{digits}@{DEFAULT_USER_SERVER}"
    return cleaned


def _coerce_jid_entry(value: object) -> object:
  if isinstance(value, str):
    return {"jid": value}
  return value


EchoJidItem = Annotated[EchoJidEntry, BeforeValidator(_coerce_jid_entry)]


def is_valid_group_jid(jid: str) -> bool:
  user, _ = split_jid(jid.strip())
  return bool(user) and is_group(jid.strip())


def is_valid_sender_jid(jid: str) -> bool:
  cleaned = jid.strip()
  if not cleaned:
    return False
  if "@" in cleaned:
    user, server = split_jid(cleaned)
    return bool(user) and bool(server) and not is_group(cleaned)
  digits = extract_digits(cleaned)
  return bool(digits) and cleaned.lstrip("+").isdigit()


def unknown_prefix_placeholders(prefix: str) -> list[str]:
  """Return any `{token}` names in `prefix` that are not supported placeholders."""
  return [
    name for name in _PLACEHOLDER_TOKEN.findall(prefix) if name not in ALLOWED_PREFIX_PLACEHOLDERS
  ]


class GroupEchoConfig(ActionConfig):
  """Echo messages from configured sender JIDs between the rule group and target group."""

  target_group_jid: str = ""
  whatsapp_account: str = ""
  source_to_target: list[EchoJidItem] = []
  target_to_source: list[EchoJidItem] = []
