"""Service configuration: the core YAML schema plus the dynamic `actions:` union.

Port of `config.go`. The schema is the same as Go's, so the production `config.yaml` is the
single source of truth for both services. Each action's own settings live in a `Config` model
in that action's subpackage; this module only looks actions up in the registry.

Error messages keep the Go wording where a test or an operator might depend on it.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import time, timedelta
from pathlib import Path
from typing import Annotated, Any

import yaml
from pydantic import BaseModel, BeforeValidator, ConfigDict, TypeAdapter, ValidationError

from waypost.api import (
  Action,
  Defaults,
  Duration,
  RuleInfo,
  is_group,
  is_placeholder,
  is_valid_email_address,
  parse_duration,
  split_jid,
)
from waypost.registry import ActionRegistry

PRIMARY_ACCOUNT = "primary"


class ConfigError(Exception):
  """Raised when the config cannot be loaded; `messages` has one entry per problem."""

  def __init__(self, messages: list[str], header: str = "") -> None:
    self.messages = messages
    self.header = header
    super().__init__("\n".join([header, *messages]) if header else "\n".join(messages))


# ---------------------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------------------


def _is_primary(account: str) -> bool:
  return account.strip().casefold() == PRIMARY_ACCOUNT


def parse_hh_mm(text: str) -> time | None:
  """Parse "HH:MM" (24h, like Go's "15:04"); None if malformed."""
  match = re.fullmatch(r"(\d{1,2}):(\d{2})", text.strip())
  if match is None:
    return None
  hour, minute = int(match.group(1)), int(match.group(2))
  if hour > 23 or minute > 59:
    return None
  return time(hour, minute)


def _is_group_jid(jid: str) -> bool:
  user, _ = split_jid(jid)
  return bool(user) and is_group(jid)


# ---------------------------------------------------------------------------------------
# Core models
# ---------------------------------------------------------------------------------------


class _Model(BaseModel):
  model_config = ConfigDict(extra="forbid")


class AccountConfig(_Model):
  name: str = ""
  db_path: str = ""


class CommitCheckConfig(_Model):
  enabled: bool | None = None
  schedule_time: str = ""
  repo_url: str = ""
  branch: str = ""
  repo_path: str = ""


class HomeAssistantKind(_Model):
  account: str = ""
  jid: str = ""

  def get_account(self) -> str:
    return self.account.strip() or PRIMARY_ACCOUNT


class HomeAssistantConfig(_Model):
  """Home Assistant events `{kind, message}` are routed to an account + JID (see Go)."""

  url: str = ""
  event_type: str = ""
  user_agent: str = ""
  token_keychain_account: str = ""
  token_keychain_service: str = ""
  backup: HomeAssistantKind | None = None
  kinds: dict[str, HomeAssistantKind] = {}

  def get_event_type(self) -> str:
    return self.event_type or "whatsapp_send"

  def get_user_agent(self) -> str:
    return self.user_agent or "curl/8.7.1"  # Cloudflare rejects default Go/Python user agents

  def websocket_url(self) -> str:
    """Convert the configured base URL into the `/api/websocket` endpoint."""
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(self.url.strip())
    if not parts.netloc:
      raise ValueError(f"invalid url {self.url!r}")
    schemes = {"https": "wss", "wss": "wss", "http": "ws", "ws": "ws"}
    if parts.scheme not in schemes:
      raise ValueError(f"url {self.url!r} must be http(s) or ws(s)")
    path = parts.path.rstrip("/") + "/api/websocket"
    return urlunsplit((schemes[parts.scheme], parts.netloc, path, parts.query, ""))

  def rest_base_url(self) -> str:
    """Convert the configured URL into an HTTP(S) base URL without a trailing slash."""
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(self.url.strip())
    if not parts.netloc:
      raise ValueError(f"invalid url {self.url!r}")
    schemes = {"https": "https", "wss": "https", "http": "http", "ws": "http"}
    if parts.scheme not in schemes:
      raise ValueError(f"url {self.url!r} must be http(s) or ws(s)")
    path = parts.path.rstrip("/")
    return urlunsplit((schemes[parts.scheme], parts.netloc, path, "", ""))

  def validate_against(self, config: AppConfig) -> list[str]:
    errors: list[str] = []
    try:
      self.websocket_url()
    except ValueError as error:
      errors.append(f"home_assistant: {error}")
    if not self.kinds and self.backup is None:
      errors.append("home_assistant: must define 'backup' or at least one kind in 'kinds'")
    if self.backup is not None:
      if not self.backup.jid.strip():
        errors.append(f"home_assistant: backup has invalid jid {self.backup.jid!r}")
      account = self.backup.get_account()
      if not _is_primary(account) and not config.has_account(account):
        errors.append(f"home_assistant: backup account {account!r} not found in accounts")
    for name, kind in self.kinds.items():
      if not name.strip():
        errors.append("home_assistant: kind names must not be empty")
      if not kind.jid.strip():
        errors.append(f"home_assistant: kind {name!r} has invalid jid {kind.jid!r}")
      account = kind.get_account()
      if not _is_primary(account) and not config.has_account(account):
        errors.append(f"home_assistant: kind {name!r} account {account!r} not found in accounts")
    return errors


class PluginConfig(_Model):
  """An external action plugin package installed via `waypost sync-plugins`."""

  source: str = ""
  actions: list[str] = []


def _coerce_plugin(value: object) -> object:
  if isinstance(value, str):
    return {"source": value}
  return value


PluginEntry = Annotated[PluginConfig, BeforeValidator(_coerce_plugin)]


class RawRule(_Model):
  """A rule as written in YAML. Its action items are resolved through the registry later."""

  group_jid: str = ""
  whatsapp_account: str = ""
  message_retention: Duration | None = None
  actions: list[Any] = []


class AppConfig(_Model):
  """Top-level config. Field names and defaults match Go's `Config`/`LoadConfig`."""

  # Python-only: shown in WhatsApp -> Linked Devices when pairing (Go would reject this key).
  device_name: str = "waypost"

  db_path: str = "./whatsapp.db"
  app_db_path: str = ""
  accounts: list[AccountConfig] = []

  agy_path: str = "agy"
  agy_model: str = ""
  gog_path: str = "gog"

  google_account: str = ""
  google_calendar: str = ""
  google_calendar_id: str = ""

  alert_email: str = ""
  alert_group_jid: str = ""
  alert_whatsapp_account: str = ""
  alert_buffer_window: Duration | None = None
  reconnect_alert_threshold: Duration | None = None

  agy_token_debug_group_jid: str = ""
  agy_token_debug_whatsapp_account: str = ""

  buffer_window: Duration | None = None
  idle_window: Duration | None = None
  thread_retention: Duration | None = None
  message_retention: Duration | None = None
  mark_as_read: bool = False

  ollama_url: str = "http://127.0.0.1:11434"
  subject_comparison_group_jid: str = ""
  subject_comparison_whatsapp_account: str = ""
  subject_comparison_ollama_models: list[str] = []

  commit_check: CommitCheckConfig | None = None
  socket_path: str = ""
  plugins: list[PluginEntry] = []
  rules: list[RawRule] = []
  home_assistant: HomeAssistantConfig | None = None

  # Treat an empty string like "not set" for these.
  def model_post_init(self, _context: object) -> None:
    for name, default in (
      ("db_path", "./whatsapp.db"),
      ("agy_path", "agy"),
      ("gog_path", "gog"),
      ("ollama_url", "http://127.0.0.1:11434"),
    ):
      if not getattr(self, name):
        setattr(self, name, default)

  # --- accessors with defaults (Go `Get*` methods) -------------------------------------

  def has_account(self, name: str) -> bool:
    """True for "primary" and any account listed under `accounts:`."""
    return _is_primary(name) or any(account.name == name for account in self.accounts)

  @property
  def has_home_assistant(self) -> bool:
    return self.home_assistant is not None

  def declared_plugin_actions(self) -> set[str]:
    """Action type names explicitly listed under `plugins[*].actions`."""
    declared: set[str] = set()
    for plugin in self.plugins:
      for action_name in plugin.actions:
        cleaned = action_name.strip()
        if cleaned:
          declared.add(cleaned)
    return declared

  def get_account(self, name: str) -> AccountConfig | None:
    return next((account for account in self.accounts if account.name == name), None)

  @property
  def defaults(self) -> Defaults:
    return Defaults(
      google_account=self.google_account,
      google_calendar=self.get_calendar(),
      google_calendar_id=self.google_calendar_id,
      alert_email=self.alert_email,
      ollama_url=self.ollama_url,
      subject_comparison_group_jid=self.subject_comparison_group_jid.strip(),
      subject_comparison_whatsapp_account=self.subject_comparison_whatsapp_account.strip(),
      subject_comparison_ollama_models=tuple(
        model.strip() for model in self.subject_comparison_ollama_models if model.strip()
      ),
      idle_window=self.get_idle_window(),
      thread_retention=self.get_thread_retention(),
      mark_as_read=self.mark_as_read,
    )

  def get_calendar(self) -> str:
    return self.google_calendar_id or self.google_calendar

  def get_app_db_path(self) -> str:
    return self.app_db_path or self.db_path

  def get_socket_path(self) -> str:
    return self.socket_path.strip() or "/tmp/waypost.sock"

  def get_alert_whatsapp_account(self) -> str:
    return self.alert_whatsapp_account.strip()

  def get_agy_model(self) -> str:
    return self.agy_model.strip()

  def get_agy_token_debug_group_jid(self) -> str:
    return self.agy_token_debug_group_jid.strip()

  def get_agy_token_debug_whatsapp_account(self) -> str:
    return self.agy_token_debug_whatsapp_account.strip()

  def get_buffer_window(self) -> timedelta:
    return _positive_or(self.buffer_window, timedelta(seconds=60))

  def get_idle_window(self) -> timedelta:
    return _positive_or(self.idle_window, timedelta(minutes=2))

  def get_thread_retention(self) -> timedelta:
    return _positive_or(self.thread_retention, timedelta(days=30))

  def get_message_retention(self) -> timedelta:
    return _positive_or(self.message_retention, timedelta(hours=72))

  def get_alert_buffer_window(self) -> timedelta:
    return _positive_or(self.alert_buffer_window, timedelta(minutes=2))

  def get_reconnect_alert_threshold(self) -> timedelta:
    return _positive_or(self.reconnect_alert_threshold, timedelta(minutes=5))

  def is_commit_check_enabled(self) -> bool:
    if self.commit_check is None or self.commit_check.enabled is None:
      return True
    return self.commit_check.enabled

  def get_commit_check_schedule_time(self) -> time:
    """Defaults to 09:00. Raises ValueError on a malformed value."""
    text = self.commit_check.schedule_time.strip() if self.commit_check else ""
    if not text:
      return time(9, 0)
    parsed = parse_hh_mm(text)
    if parsed is None:
      raise ValueError(f"invalid commit_check schedule_time {text!r}: expected HH:MM format")
    return parsed

  def get_commit_check_repo_url(self) -> str:
    value = self.commit_check.repo_url.strip() if self.commit_check else ""
    return value or "https://github.com/ronshapiro/waypost.git"

  def get_commit_check_branch(self) -> str:
    value = self.commit_check.branch.strip() if self.commit_check else ""
    return value or "main"

  def get_commit_check_repo_path(self) -> str:
    value = self.commit_check.repo_path.strip() if self.commit_check else ""
    return value or "."

  # --- validation (Go `Config.Validate`, minus the rules) -----------------------------

  def validate_settings(self) -> list[str]:
    errors: list[str] = []

    if self.commit_check is not None and self.commit_check.schedule_time.strip():
      if not is_placeholder(self.commit_check.schedule_time):
        try:
          self.get_commit_check_schedule_time()
        except ValueError as error:
          errors.append(str(error))

    if self.alert_email and not is_valid_email_address(self.alert_email):
      errors.append(f"invalid alert_email {self.alert_email!r}")

    if (
      self.alert_group_jid
      and not is_placeholder(self.alert_group_jid)
      and not _is_group_jid(self.alert_group_jid)
    ):
      errors.append(
        f"invalid alert_group_jid {self.alert_group_jid!r}: "
        "must be a valid group JID (ending with @g.us)"
      )

    alert_account = self.get_alert_whatsapp_account()
    if alert_account and not self.has_account(alert_account):
      errors.append(
        f"invalid alert_whatsapp_account {alert_account!r}: account not found in accounts list"
      )

    if self.message_retention is not None and self.message_retention <= timedelta(0):
      errors.append(f"invalid message_retention {self.message_retention}: must be positive")

    if self.google_account and not is_valid_email_address(self.google_account):
      errors.append(f"invalid google_account {self.google_account!r}")

    seen_names: set[str] = set()
    seen_paths: set[str] = {self.db_path}
    for number, account in enumerate(self.accounts, start=1):
      name = account.name.strip()
      if not name:
        errors.append(f"account #{number}: 'name' is required")
      elif name in seen_names:
        errors.append(f"duplicate account name {name!r}")
      else:
        seen_names.add(name)

      path = account.db_path.strip()
      if not path:
        errors.append(f"account #{number}: 'db_path' is required")
      elif path == self.db_path:
        errors.append(f"account {name!r}: 'db_path' ({path!r}) conflicts with primary 'db_path'")
      elif path in seen_paths:
        errors.append(f"account {name!r}: duplicate 'db_path' {path!r}")
      else:
        seen_paths.add(path)

    for number, plugin in enumerate(self.plugins, start=1):
      if not plugin.source.strip():
        errors.append(f"plugin #{number}: 'source' is required")

    if self.home_assistant is not None:
      errors.extend(self.home_assistant.validate_against(self))
    return errors


def _positive_or(value: timedelta | None, default: timedelta) -> timedelta:
  return value if value is not None and value > timedelta(0) else default


# ---------------------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Rule:
  group_jid: str
  info: RuleInfo
  actions: list[Action]
  whatsapp_account: str = PRIMARY_ACCOUNT
  message_retention: timedelta | None = None


@dataclass(frozen=True)
class LoadedConfig:
  """A validated config: global settings, rules with instantiated actions, open placeholders."""

  settings: AppConfig
  rules: list[Rule]
  placeholders: list[str]  # paths of `<...>` values still to be filled in (test config only)
  validation_errors: list[str] = field(default_factory=list)
  config_path: str = ""

  def require_complete(self) -> None:
    """Called at service start-up: refuse to run while any placeholder remains."""
    if self.placeholders:
      raise ConfigError(
        [f"placeholder not filled in: {path}" for path in self.placeholders],
        header="config still contains placeholders",
      )


@dataclass(frozen=True)
class BestEffortAlertTarget:
  """Alert destinations extracted best-effort from a config file that failed validation."""

  alert_email: str
  google_account: str
  gog_path: str
  alert_group_jid: str
  alert_whatsapp_account: str
  db_path: str
  device_name: str
  account_db_paths: dict[str, str]

  def resolve_whatsapp_account(self) -> tuple[str, str] | None:
    """Return `(account_name, db_path)` for sending WhatsApp alerts, or None if unavailable."""
    if not self.alert_group_jid:
      return None
    requested = self.alert_whatsapp_account.strip()
    if not requested or _is_primary(requested):
      return ("Primary", self.db_path) if self.db_path else None
    account_path = self.account_db_paths.get(requested, "")
    if not account_path:
      return None
    return requested, account_path


_PLUGIN_LIST_ADAPTER: TypeAdapter[list[PluginEntry]] = TypeAdapter(list[PluginEntry])


def _parse_best_effort_mapping(text: str) -> dict[Any, Any] | None:
  """Parse a YAML mapping best-effort, falling back to prefixes before syntax errors."""
  try:
    parsed = yaml.safe_load(text)
    if isinstance(parsed, dict):
      return parsed
    return None
  except yaml.YAMLError as error:
    lines = text.splitlines()
    candidate_cutoffs: list[int] = []
    problem_mark = getattr(error, "problem_mark", None)
    if problem_mark is not None and isinstance(problem_mark.line, int):
      candidate_cutoffs.append(problem_mark.line)
    for index, line in enumerate(lines):
      if line.startswith("rules:"):
        candidate_cutoffs.append(index)
        break
    for cutoff in candidate_cutoffs:
      if cutoff <= 0:
        continue
      prefix = "\n".join(lines[:cutoff])
      try:
        parsed = yaml.safe_load(prefix)
      except yaml.YAMLError:
        continue
      if isinstance(parsed, dict):
        return parsed
  return None


def _string_value(mapping: dict[Any, Any], key: str) -> str:
  value = mapping.get(key)
  return value.strip() if isinstance(value, str) else ""


def extract_best_effort_alert_target(path: str | Path) -> BestEffortAlertTarget | None:
  """Extract alert settings from `path` even when full YAML/config validation fails."""
  try:
    text = Path(path).read_text(encoding="utf-8")
  except OSError:
    return None
  data = _parse_best_effort_mapping(text)
  if data is None:
    return None

  def _sanitize(value: str, extra_validator: Callable[[str], bool]) -> str:
    return value if value and not is_placeholder(value) and extra_validator(value) else ""

  account_db_paths: dict[str, str] = {}
  raw_accounts = data.get("accounts")
  if isinstance(raw_accounts, list):
    for entry in raw_accounts:
      if not isinstance(entry, dict):
        continue
      account_name = _string_value(entry, "name")
      account_db_path = _string_value(entry, "db_path")
      if account_name and account_db_path and not is_placeholder(account_db_path):
        account_db_paths[account_name] = account_db_path

  return BestEffortAlertTarget(
    alert_email=_sanitize(
      _string_value(data, "alert_email"),
      is_valid_email_address,
    ),
    google_account=_sanitize(
      _string_value(data, "google_account"),
      is_valid_email_address,
    ),
    gog_path=_string_value(data, "gog_path") or "gog",
    alert_group_jid=_sanitize(
      _string_value(data, "alert_group_jid"),
      _is_group_jid,
    ),
    alert_whatsapp_account=_string_value(data, "alert_whatsapp_account"),
    db_path=_string_value(data, "db_path"),
    device_name=_string_value(data, "device_name") or "waypost",
    account_db_paths=account_db_paths,
  )


def load_plugin_configs(path: str | Path) -> list[PluginConfig]:
  """Read only the `plugins:` section of `path`, ignoring rule/action validation errors."""
  config_file = Path(path)
  try:
    text = config_file.read_text(encoding="utf-8")
  except OSError as error:
    raise ConfigError([f"failed to read config file {config_file}: {error}"]) from None
  try:
    data = yaml.load(text, Loader=_UniqueKeyLoader)  # noqa: S506 - SafeLoader subclass
  except yaml.YAMLError as error:
    raise ConfigError([f"failed to parse yaml config {config_file}: {error}"]) from None
  if data is None:
    raise ConfigError([f"failed to parse yaml config {config_file}: file is empty"])
  if not isinstance(data, dict):
    raise ConfigError(
      ["top level of the config must be a mapping"],
      header=f"config validation failed for {config_file}:",
    )
  raw_plugins = data.get("plugins")
  if raw_plugins is None:
    return []
  try:
    plugins = _PLUGIN_LIST_ADAPTER.validate_python(raw_plugins)
  except ValidationError as error:
    raise ConfigError(
      _format_validation_error(error),
      header=f"config validation failed for {config_file}:",
    ) from None
  errors = [
    f"plugin #{number}: 'source' is required"
    for number, plugin in enumerate(plugins, start=1)
    if not plugin.source.strip()
  ]
  if errors:
    raise ConfigError(errors, header=f"config validation failed for {config_file}:")
  return plugins


class _UniqueKeyLoader(yaml.SafeLoader):
  """SafeLoader that rejects duplicate mapping keys (as Go's yaml.v3 does)."""

  def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
    seen: set[Any] = set()
    for key_node, _ in node.value:
      key = self.construct_object(key_node, deep=True)
      if key in seen:
        raise yaml.constructor.ConstructorError(
          None, None, f"duplicate key {key!r}", key_node.start_mark
        )
      seen.add(key)
    return super().construct_mapping(node, deep)


@dataclass(frozen=True)
class _RuleSourceSpan:
  rule_lines: tuple[int, int]
  action_lines: list[tuple[int, int]]


def _node_line_span(
  node: yaml.Node, source_lines: list[str], *, max_end_line: int | None = None
) -> tuple[int, int]:
  start_line = node.start_mark.line + 1
  end_line = node.end_mark.line if node.end_mark.column == 0 else node.end_mark.line + 1
  if max_end_line is not None:
    end_line = min(end_line, max_end_line)
  end_line = min(end_line, len(source_lines))
  while end_line > start_line and not source_lines[end_line - 1].strip():
    end_line -= 1
  return start_line, max(start_line, end_line)


def _sequence_item_spans(
  sequence_node: yaml.SequenceNode, source_lines: list[str]
) -> list[tuple[int, int]]:
  items = sequence_node.value
  return [
    _node_line_span(
      item,
      source_lines,
      max_end_line=items[index + 1].start_mark.line if index + 1 < len(items) else None,
    )
    for index, item in enumerate(items)
  ]


def _extract_rule_source_spans(source_text: str | None) -> list[_RuleSourceSpan]:
  if not source_text:
    return []
  source_lines = source_text.splitlines()
  try:
    root = yaml.compose(source_text, Loader=yaml.SafeLoader)
  except yaml.YAMLError:
    return []
  if not isinstance(root, yaml.MappingNode):
    return []
  rules_node: yaml.Node | None = None
  for key_node, value_node in root.value:
    if isinstance(key_node, yaml.ScalarNode) and key_node.value == "rules":
      rules_node = value_node
      break
  if not isinstance(rules_node, yaml.SequenceNode):
    return []

  rule_spans = _sequence_item_spans(rules_node, source_lines)
  spans: list[_RuleSourceSpan] = []
  for rule_node, rule_span in zip(rules_node.value, rule_spans, strict=True):
    action_spans: list[tuple[int, int]] = []
    if isinstance(rule_node, yaml.MappingNode):
      for key_node, value_node in rule_node.value:
        if isinstance(key_node, yaml.ScalarNode) and key_node.value == "actions":
          if isinstance(value_node, yaml.SequenceNode):
            action_spans = _sequence_item_spans(value_node, source_lines)
          break
    spans.append(_RuleSourceSpan(rule_lines=rule_span, action_lines=action_spans))
  return spans


def _format_source_snippet(
  raw_value: object,
  *,
  source_lines: list[str] | None = None,
  line_span: tuple[int, int] | None = None,
) -> str:
  if source_lines and line_span is not None:
    start_line, end_line = line_span
    if 1 <= start_line <= end_line <= len(source_lines):
      header = (
        f"Source (line {start_line}):"
        if start_line == end_line
        else f"Source (lines {start_line}-{end_line}):"
      )
      width = len(str(end_line))
      numbered = [
        f"  {line_number:>{width}}: {source_lines[line_number - 1]}"
        for line_number in range(start_line, end_line + 1)
      ]
      return "\n".join([header, *numbered])
  try:
    dumped = yaml.safe_dump(raw_value, sort_keys=False, allow_unicode=True).rstrip()
  except yaml.YAMLError:
    dumped = repr(raw_value)
  indented = "\n".join(f"  {line}" for line in dumped.splitlines())
  return f"YAML:\n{indented}"


def _attach_snippet(messages: list[str], snippet: str) -> list[str]:
  if not messages:
    return []
  return [*messages[:-1], f"{messages[-1]}\n{snippet}"]


def _rule_info_from_raw_entry(raw_entry: object, index: int) -> RuleInfo:
  if isinstance(raw_entry, dict):
    group_jid = raw_entry.get("group_jid")
    if isinstance(group_jid, str):
      return RuleInfo(group_jid=group_jid, index=index)
  return RuleInfo(group_jid="", index=index)


def _format_validation_error(
  error: ValidationError, *, model: type[BaseModel] | None = None
) -> list[str]:
  messages: list[str] = []
  for item in error.errors():
    location = ".".join(str(part) for part in item["loc"])
    if item["type"] == "extra_forbidden":
      if model is not None and len(item["loc"]) == 1 and model.model_fields:
        allowed = ", ".join(model.model_fields.keys())
        messages.append(f"unknown field {location!r} (allowed: {allowed})")
      else:
        messages.append(f"unknown field {location!r}")
    else:
      messages.append(f"field {location!r}: {item['msg']}")
  return messages


def _find_placeholders(node: object, path: str = "") -> list[str]:
  found: list[str] = []
  if isinstance(node, str):
    if is_placeholder(node):
      found.append(f"{path}: {node}")
  elif isinstance(node, dict):
    for key, value in node.items():
      found.extend(_find_placeholders(value, f"{path}.{key}" if path else str(key)))
  elif isinstance(node, list):
    for index, value in enumerate(node):
      found.extend(_find_placeholders(value, f"{path}[{index}]"))
  return found


def _build_action(
  item: object,
  rule: RuleInfo,
  registry: ActionRegistry,
  settings: AppConfig,
  *,
  allow_uninstalled_plugins: bool = False,
) -> tuple[Action | None, list[str]]:
  """Turn one `actions:` item into an Action; returns errors instead of raising."""
  if not isinstance(item, dict) or len(item) == 0:
    return None, [f"{rule.description}: empty action in actions list"]
  if len(item) > 1:
    return None, [f"{rule.description}: multiple action types defined in a single action item"]

  ((type_name, body),) = item.items()
  if type_name not in registry.names():
    declared_plugin_actions = settings.declared_plugin_actions()
    if allow_uninstalled_plugins and type_name in declared_plugin_actions:
      if body is None:
        return None, [f"{rule.description}: empty action in actions list"]
      if not isinstance(body, dict):
        return None, [f"{rule.description}: action {type_name!r}: expected mapping configuration"]
      return None, []
    supported = ", ".join(repr(name) for name in registry.names())
    if type_name in declared_plugin_actions:
      return None, [
        f"{rule.description}: action type {type_name!r} is declared in 'plugins' but not "
        "installed (run 'waypost sync-plugins' to install configured plugins)"
      ]
    return None, [f"{rule.description}: unknown action type {type_name!r}; supported: {supported}"]
  if body is None:  # `- email:` with nothing under it: same as Go's nil pointer
    return None, [f"{rule.description}: empty action in actions list"]

  action_class = registry.get(type_name)
  try:
    config = action_class.Config.model_validate(body).with_defaults(settings.defaults)
  except ValidationError as error:
    return None, [
      f"{rule.description}: action {action_class.type_name!r}: {message}"
      for message in _format_validation_error(error, model=action_class.Config)
    ]
  action = action_class(config, rule)
  return action, [f"{rule.description}: {message}" for message in action.validate(settings)]


def load_config_data(
  data: object,
  registry: ActionRegistry,
  *,
  allow_placeholders: bool = False,
  allow_uninstalled_plugins: bool = False,
  skip_invalid_rules: bool = False,
  source_text: str | None = None,
) -> LoadedConfig:
  """Validate already-parsed YAML data.

  Raises `ConfigError` listing every problem. When `skip_invalid_rules` is True, top-level
  config problems still raise `ConfigError`, while individual rule/action validation errors
  are skipped and recorded on `LoadedConfig.validation_errors`.
  """
  if not isinstance(data, dict):
    raise ConfigError(["top level of the config must be a mapping"])

  placeholders = _find_placeholders(data)
  if placeholders and not allow_placeholders:
    raise ConfigError(
      [f"{path}: placeholders are only allowed in config.test.yaml" for path in placeholders]
    )

  source_lines = source_text.splitlines() if source_text else None
  rule_spans = _extract_rule_source_spans(source_text)

  def _rule_snippet(rule_index: int, raw_entry: object) -> str:
    span = rule_spans[rule_index - 1].rule_lines if rule_index <= len(rule_spans) else None
    return _format_source_snippet(raw_entry, source_lines=source_lines, line_span=span)

  def _action_snippet(rule_index: int, action_index: int, item: object) -> str:
    span: tuple[int, int] | None = None
    if rule_index <= len(rule_spans):
      action_spans = rule_spans[rule_index - 1].action_lines
      if action_index <= len(action_spans):
        span = action_spans[action_index - 1]
    return _format_source_snippet(item, source_lines=source_lines, line_span=span)

  if skip_invalid_rules and ("rules" not in data or isinstance(data.get("rules"), list)):
    top_level_data = {**data, "rules": []}
    try:
      settings = AppConfig.model_validate(top_level_data)
    except ValidationError as error:
      raise ConfigError(_format_validation_error(error, model=AppConfig)) from None
    settings_errors = settings.validate_settings()
    if settings_errors:
      raise ConfigError(settings_errors)
    raw_rules_input = data.get("rules") or []
    rules: list[Rule] = []
    rule_errors: list[str] = []
    for index, raw_entry in enumerate(raw_rules_input, start=1):
      try:
        raw_rule = RawRule.model_validate(raw_entry)
      except ValidationError as error:
        info = _rule_info_from_raw_entry(raw_entry, index)
        formatted = [
          f"{info.description}: {message}"
          for message in _format_validation_error(error, model=RawRule)
        ]
        rule_errors.extend(_attach_snippet(formatted, _rule_snippet(index, raw_entry)))
        continue
      info = RuleInfo(group_jid=raw_rule.group_jid, index=index)
      if not raw_rule.group_jid.strip():
        rule_errors.append(
          f"{info.description}: 'group_jid' is required\n{_rule_snippet(index, raw_entry)}"
        )
        continue
      rule_account = raw_rule.whatsapp_account.strip()
      if rule_account and not settings.has_account(rule_account):
        rule_errors.append(
          f"{info.description}: whatsapp_account {rule_account!r} not found in accounts\n"
          f"{_rule_snippet(index, raw_entry)}"
        )
        continue
      if raw_rule.message_retention is not None and raw_rule.message_retention <= timedelta(0):
        rule_errors.append(
          f"{info.description}: 'message_retention' must be positive\n"
          f"{_rule_snippet(index, raw_entry)}"
        )
        continue
      if not raw_rule.actions:
        rule_errors.append(
          f"{info.description}: 'actions' is required and must not be empty\n"
          f"{_rule_snippet(index, raw_entry)}"
        )
        continue
      valid_actions: list[Action] = []
      for action_index, item in enumerate(raw_rule.actions, start=1):
        action, action_errors = _build_action(
          item,
          info,
          registry,
          settings,
          allow_uninstalled_plugins=allow_uninstalled_plugins,
        )
        if action_errors:
          rule_errors.extend(
            _attach_snippet(action_errors, _action_snippet(index, action_index, item))
          )
          continue
        if action is not None:
          valid_actions.append(action)
      if valid_actions:
        resolved_account = (
          PRIMARY_ACCOUNT if not rule_account or _is_primary(rule_account) else rule_account
        )
        rules.append(
          Rule(
            group_jid=raw_rule.group_jid,
            info=info,
            actions=valid_actions,
            whatsapp_account=resolved_account,
            message_retention=raw_rule.message_retention,
          )
        )
    return LoadedConfig(
      settings=settings,
      rules=rules,
      placeholders=placeholders,
      validation_errors=rule_errors,
    )

  try:
    settings = AppConfig.model_validate(data)
  except ValidationError as error:
    raise ConfigError(_format_validation_error(error, model=AppConfig)) from None

  errors = settings.validate_settings()
  rules = []
  for index, raw_rule in enumerate(settings.rules, start=1):
    info = RuleInfo(group_jid=raw_rule.group_jid, index=index)
    if not raw_rule.group_jid.strip():
      errors.append(f"{info.description}: 'group_jid' is required")
    rule_account = raw_rule.whatsapp_account.strip()
    if rule_account and not settings.has_account(rule_account):
      errors.append(f"{info.description}: whatsapp_account {rule_account!r} not found in accounts")
    if raw_rule.message_retention is not None and raw_rule.message_retention <= timedelta(0):
      errors.append(f"{info.description}: 'message_retention' must be positive")
    if not raw_rule.actions:
      errors.append(f"{info.description}: 'actions' is required and must not be empty")
      continue
    actions: list[Action] = []
    for action_index, item in enumerate(raw_rule.actions, start=1):
      action, action_errors = _build_action(
        item,
        info,
        registry,
        settings,
        allow_uninstalled_plugins=allow_uninstalled_plugins,
      )
      if action_errors:
        errors.extend(_attach_snippet(action_errors, _action_snippet(index, action_index, item)))
      if action is not None:
        actions.append(action)
    resolved_account = (
      PRIMARY_ACCOUNT if not rule_account or _is_primary(rule_account) else rule_account
    )
    rules.append(
      Rule(
        group_jid=raw_rule.group_jid,
        info=info,
        actions=actions,
        whatsapp_account=resolved_account,
        message_retention=raw_rule.message_retention,
      )
    )

  if errors:
    raise ConfigError(errors)
  return LoadedConfig(settings=settings, rules=rules, placeholders=placeholders)


def load_config(
  path: str | Path,
  registry: ActionRegistry,
  *,
  allow_placeholders: bool = False,
  allow_uninstalled_plugins: bool = False,
  skip_invalid_rules: bool = False,
) -> LoadedConfig:
  """Read, parse and validate a config file (port of Go's `LoadConfig`)."""
  path = Path(path)
  try:
    text = path.read_text(encoding="utf-8")
  except OSError as error:
    raise ConfigError([f"failed to read config file {path}: {error}"]) from None
  try:
    data = yaml.load(text, Loader=_UniqueKeyLoader)  # noqa: S506 - SafeLoader subclass
  except yaml.YAMLError as error:
    raise ConfigError([f"failed to parse yaml config {path}: {error}"]) from None
  if data is None:
    raise ConfigError([f"failed to parse yaml config {path}: file is empty"])
  try:
    loaded = load_config_data(
      data,
      registry,
      allow_placeholders=allow_placeholders,
      allow_uninstalled_plugins=allow_uninstalled_plugins,
      skip_invalid_rules=skip_invalid_rules,
      source_text=text,
    )
  except ConfigError as error:
    raise ConfigError(error.messages, header=f"config validation failed for {path}:") from None
  return replace(loaded, config_path=str(path))


__all__ = [
  "AccountConfig",
  "AppConfig",
  "BestEffortAlertTarget",
  "ConfigError",
  "Duration",
  "LoadedConfig",
  "PluginConfig",
  "Rule",
  "extract_best_effort_alert_target",
  "load_config",
  "load_config_data",
  "load_plugin_configs",
  "parse_duration",
]
