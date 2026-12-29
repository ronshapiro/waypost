"""Ports `config_test.go`, plus checks that the real config files validate.

Wording differs from Go only where Go's message named a Go type (`field x not found in type
main.EmailAction`); the Python equivalent is `unknown field 'x'` under the action's name.
"""

from datetime import time, timedelta
from pathlib import Path

import pytest
import yaml

from waypost.actions.email import EmailAction
from waypost.app import build_registry
from waypost.config import (
  ConfigError,
  LoadedConfig,
  extract_best_effort_alert_target,
  load_config,
  load_config_data,
  load_plugin_configs,
)

REPO_ROOT = Path(__file__).resolve().parents[3]

ONE_EMAIL_RULE = """
rules:
  - group_jid: "123@g.us"
    actions:
      - email:
          target: "test@example.com"
"""


def load(text: str, *, allow_placeholders: bool = False) -> LoadedConfig:
  return load_config_data(
    yaml.safe_load(text), build_registry(), allow_placeholders=allow_placeholders
  )


def load_file(tmp_path: Path, text: str) -> LoadedConfig:
  path = tmp_path / "config.yaml"
  path.write_text(text, encoding="utf-8")
  return load_config(path, build_registry())


def error_text(text: str) -> str:
  with pytest.raises(ConfigError) as caught:
    load(text)
  return str(caught.value)


# --- TestLoadConfig_StrictYAML_UnknownFields ------------------------------------------


@pytest.mark.parametrize(
  ("text", "expected"),
  [
    (
      'db_path: "./t.db"\nunknown_top_level_param: "invalid"\nrules: []\n',
      "unknown field 'unknown_top_level_param'",
    ),
    (
      'rules:\n  - group_jid: "123@g.us"\n    non_existent_rule_field: 12345\n    actions:\n      - email:\n          target: "test@example.com"\n',
      "unknown field 'rules.0.non_existent_rule_field'",
    ),
    (
      'rules:\n  - group_jid: "123@g.us"\n    actions:\n      - telegram:\n          target: "test@example.com"\n',
      "unknown action type 'telegram'",
    ),
    (
      'rules:\n  - group_jid: "123@g.us"\n    actions:\n      - email:\n          target: "test@example.com"\n          unknown_email_field: true\n',
      "unknown field 'unknown_email_field'",
    ),
  ],
)
def test_load_config_strict_yaml_unknown_fields(text: str, expected: str):
  assert expected in error_text(text)


def test_load_config_malformed_yaml(tmp_path: Path):
  with pytest.raises(ConfigError, match="failed to parse yaml config"):
    load_file(tmp_path, "db_path: [unclosed list\nrules:\n")


def test_load_config_duplicate_keys_rejected(tmp_path: Path):
  with pytest.raises(ConfigError, match="duplicate key"):
    load_file(tmp_path, 'db_path: "a"\ndb_path: "b"\n')


def test_load_config_missing_file(tmp_path: Path):
  with pytest.raises(ConfigError, match="failed to read config file"):
    load_config(tmp_path / "nope.yaml", build_registry())


# --- TestConfig_Validation_Rules ------------------------------------------------------


def rule(actions: str, group_jid: str = '"123@g.us"') -> str:
  return f"rules:\n  - group_jid: {group_jid}\n    actions:\n{actions}"


@pytest.mark.parametrize(
  ("text", "expected"),
  [
    (
      'rules:\n  - actions:\n      - email:\n          target: "test@example.com"\n',
      "'group_jid' is required",
    ),
    ('rules:\n  - group_jid: "123@g.us"\n', "'actions' is required and must not be empty"),
    (
      'rules:\n  - group_jid: "123@g.us"\n    actions: []\n',
      "'actions' is required and must not be empty",
    ),
    (
      'rules:\n  - group_jid: "123@g.us"\n    whatsapp_account: "missing_account"\n    actions:\n      - email:\n          target: "test@example.com"\n',
      "whatsapp_account 'missing_account' not found in accounts",
    ),
    (rule("      - {}\n"), "empty action in actions list"),
    (
      rule(
        '      - email:\n          target: "test@example.com"\n        group_echo:\n          target_group_jid: "456@g.us"\n'
      ),
      "multiple action types defined in a single action item",
    ),
    (rule("      - email: {}\n"), "action 'email' requires 'target'"),
    (rule('      - email:\n          target: "not an email address @"\n'), "invalid target"),
    (
      'google_account: "not an email @"\n' + ONE_EMAIL_RULE,
      "invalid google_account",
    ),
    (
      rule(
        '      - email:\n          target: "valid@example.com"\n          google_account: "invalid-account-email @"\n'
      ),
      "invalid google_account",
    ),
    (
      rule(
        '      - email:\n          target: "valid@example.com"\n          bcc: "bad bcc email @"\n'
      ),
      "invalid bcc",
    ),
    (
      rule(
        '      - email:\n          target: "valid@example.com"\n          message_action:\n            group_jid: "123@g.us"\n'
      ),
      "unknown field 'message_action'",
    ),
    (
      rule(
        '      - email:\n          target: "test@example.com"\n          prefix: "My Prefix"\n          no_prefix: true\n'
      ),
      "cannot specify both 'prefix' and 'no_prefix: true'",
    ),
    ('alert_email: "invalid alert email @"\n' + ONE_EMAIL_RULE, "invalid alert_email"),
    ('alert_group_jid: "invalid-jid"\n' + ONE_EMAIL_RULE, "invalid alert_group_jid"),
    ('alert_group_jid: "123456789@s.whatsapp.net"\n' + ONE_EMAIL_RULE, "must be a valid group JID"),
  ],
)
def test_config_validation_rules(text: str, expected: str):
  assert expected in error_text(text)


def test_error_names_the_rule():
  text = error_text(rule("      - email: {}\n"))
  assert 'rule #1 (group_jid: "123@g.us")' in text


def test_all_errors_are_reported_together():
  text = error_text('alert_email: "bad @"\ngoogle_account: "bad @"\n' + ONE_EMAIL_RULE)
  assert "invalid alert_email" in text and "invalid google_account" in text


# --- TestConfig_Validation_ValidCases -------------------------------------------------


def test_config_validation_valid_cases():
  config = load("""
db_path: "./custom.db"
agy_path: "/custom/bin/agy"
agy_model: "hydrogen"
gog_path: "/custom/bin/gog"
google_account: "master@example.com"
google_calendar: "default_team_cal"
alert_email: "alerts@example.com"
alert_group_jid: "111@g.us"
rules:
  - group_jid: "222@g.us"
    actions:
      - email:
          prefix: "Custom Notification Prefix"
          agy_subject: true
          target: "team@example.com"
          bcc: "bcc-admin@example.com"
  - group_jid: "333@g.us"
    actions:
      - email:
          target: "group@example.com"
          bcc: "bcc-alias@example.com"
          google_account: "custom-sender@example.com"
  - group_jid: "444@g.us"
    actions:
      - email:
          no_prefix: true
          target: "recipient@example.com"
""")
  settings = config.settings
  assert settings.db_path == "./custom.db"
  assert settings.agy_path == "/custom/bin/agy"
  assert settings.get_agy_model() == "hydrogen"
  assert settings.gog_path == "/custom/bin/gog"
  assert settings.google_calendar == "default_team_cal"
  assert settings.alert_email == "alerts@example.com"
  assert settings.alert_group_jid == "111@g.us"
  assert len(config.rules) == 3

  email_1 = config.rules[0].actions[0]
  assert isinstance(email_1, EmailAction)
  assert email_1.config.prefix == "Custom Notification Prefix"
  assert email_1.config.agy_subject
  assert email_1.config.bcc == "bcc-admin@example.com"
  assert email_1.config.google_account == "master@example.com"

  email_2 = config.rules[1].actions[0]
  assert isinstance(email_2, EmailAction)
  assert not email_2.config.agy_subject
  assert email_2.config.google_account == "custom-sender@example.com"

  email_3 = config.rules[2].actions[0]
  assert isinstance(email_3, EmailAction)
  assert email_3.config.no_prefix


def test_defaults_match_go():
  settings = load(ONE_EMAIL_RULE).settings
  assert settings.db_path == "./whatsapp.db"
  assert settings.agy_path == "agy"
  assert settings.agy_model == ""
  assert settings.gog_path == "gog"
  assert settings.ollama_url == "http://127.0.0.1:11434"
  assert settings.device_name == "waypost"
  assert settings.get_app_db_path() == "./whatsapp.db"


# --- TestConfig_Durations -------------------------------------------------------------


def test_config_durations_strings():
  settings = load(
    'buffer_window: "8s"\nidle_window: "20m"\nthread_retention: "48h"\n' + ONE_EMAIL_RULE
  ).settings
  assert settings.get_buffer_window() == timedelta(seconds=8)
  assert settings.get_idle_window() == timedelta(minutes=20)
  assert settings.get_thread_retention() == timedelta(hours=48)


def test_config_durations_defaults():
  settings = load(ONE_EMAIL_RULE).settings
  assert settings.get_buffer_window() == timedelta(seconds=60)
  assert settings.get_idle_window() == timedelta(minutes=2)
  assert settings.get_thread_retention() == timedelta(days=30)
  assert settings.get_alert_buffer_window() == timedelta(minutes=2)
  assert settings.get_reconnect_alert_threshold() == timedelta(minutes=5)


def test_config_durations_require_units():
  for raw_value in ("10", "600", '"45"', '"0"'):
    assert "invalid duration format" in error_text(f"buffer_window: {raw_value}\n" + ONE_EMAIL_RULE)


@pytest.mark.parametrize(
  ("text", "expected"),
  [
    ("7d", timedelta(days=7)),
    ("1d12h", timedelta(hours=36)),
    ("0.5d", timedelta(hours=12)),
    ("720h", timedelta(hours=720)),
    ("1h30m", timedelta(minutes=90)),
    ("1.5s", timedelta(seconds=1.5)),
    ("250ms", timedelta(milliseconds=250)),
    ("0s", timedelta(0)),
  ],
)
def test_duration_strings(text: str, expected: timedelta):
  settings = load(f'buffer_window: "{text}"\n' + ONE_EMAIL_RULE).settings
  assert settings.buffer_window == expected


@pytest.mark.parametrize("bad", ['"soon"', '"5x"', '"45"', '"0"', '"--5s"', "10", "1.5", "true"])
def test_duration_invalid(bad: str):
  assert "invalid duration format" in error_text(f"buffer_window: {bad}\n" + ONE_EMAIL_RULE)


def test_alert_buffer_window_override():
  settings = load('alert_buffer_window: "30s"\n' + ONE_EMAIL_RULE).settings
  assert settings.get_alert_buffer_window() == timedelta(seconds=30)


# --- TestConfig_CalendarResolution ----------------------------------------------------


# --- TestConfig_RejectsUnknownTopLevelField ---------------------------------------------


def test_top_level_rejects_unknown_field():
  top_level_text = error_text('unknown_top_level_field: "value"\n' + ONE_EMAIL_RULE)
  assert "unknown field 'unknown_top_level_field'" in top_level_text


# --- TestConfig_CrossActionParameterRejections ----------------------------------------


@pytest.mark.parametrize(
  ("action_yaml", "field"),
  [
    (
      'email:\n          target: "test@example.com"\n          target_group_jid: "456@g.us"',
      "target_group_jid",
    ),
    ('email:\n          target: "test@example.com"\n          doc_id: "doc-123"', "doc_id"),
    (
      'group_echo:\n          target_group_jid: "456@g.us"\n          target: "t@example.com"',
      "target",
    ),
  ],
)
def test_cross_action_parameter_rejections(action_yaml: str, field: str):
  assert f"unknown field '{field}'" in error_text(rule(f"      - {action_yaml}\n"))


# --- TestConfig_Validation_Accounts ---------------------------------------------------


def test_accounts_valid():
  config = load(
    'db_path: "./whatsapp.db"\naccounts:\n  - name: "actions"\n    db_path: "./whatsapp_actions.db"\n'
    '  - name: "alerts"\n    db_path: "./whatsapp_alerts.db"\n' + ONE_EMAIL_RULE
  )
  assert len(config.settings.accounts) == 2
  account = config.settings.get_account("actions")
  assert account is not None and account.db_path == "./whatsapp_actions.db"
  assert config.settings.get_account("nonexistent") is None


@pytest.mark.parametrize(
  ("accounts", "expected"),
  [
    ('  - db_path: "./a.db"\n', "account #1: 'name' is required"),
    ('  - name: "actions"\n', "account #1: 'db_path' is required"),
    (
      '  - name: "actions"\n    db_path: "./a.db"\n  - name: "actions"\n    db_path: "./b.db"\n',
      "duplicate account name 'actions'",
    ),
    (
      '  - name: "actions"\n    db_path: "./whatsapp.db"\n',
      "account 'actions': 'db_path' ('./whatsapp.db') conflicts with primary 'db_path'",
    ),
    (
      '  - name: "a1"\n    db_path: "./a.db"\n  - name: "a2"\n    db_path: "./a.db"\n',
      "account 'a2': duplicate 'db_path' './a.db'",
    ),
  ],
)
def test_accounts_invalid(accounts: str, expected: str):
  assert expected in error_text('db_path: "./whatsapp.db"\naccounts:\n' + accounts + ONE_EMAIL_RULE)


# --- TestLoadConfig_AgyTokenDebug / AlertWhatsAppAccount / SocketPath ----------------


def test_load_config_agy_token_debug():
  settings = load("""
accounts:
  - name: &secondary_account "secondary"
    db_path: "./whatsapp_secondary.db"
agy_token_debug_group_jid: "123456789@g.us"
agy_token_debug_whatsapp_account: *secondary_account
rules: []
""").settings
  assert settings.get_agy_token_debug_group_jid() == "123456789@g.us"
  assert settings.get_agy_token_debug_whatsapp_account() == "secondary"


def test_alert_whatsapp_account():
  accounts = (
    'accounts:\n  - name: "secondary"\n    db_path: "./r.db"\nalert_group_jid: "111@g.us"\n'
  )
  assert (
    load(
      accounts + 'alert_whatsapp_account: "secondary"\n' + ONE_EMAIL_RULE
    ).settings.get_alert_whatsapp_account()
    == "secondary"
  )
  primary = load(
    'alert_group_jid: "111@g.us"\nalert_whatsapp_account: "primary"\n' + ONE_EMAIL_RULE
  )
  assert primary.settings.get_alert_whatsapp_account() == "primary"
  assert "invalid alert_whatsapp_account 'non_existent'" in error_text(
    'accounts:\n  - name: "other_account"\n    db_path: "./o.db"\nalert_whatsapp_account: "non_existent"\n'
    + ONE_EMAIL_RULE
  )


def test_socket_path():
  assert load(ONE_EMAIL_RULE).settings.get_socket_path() == "/tmp/waypost.sock"
  assert (
    load('socket_path: "/tmp/custom_whatsapp.sock"\n' + ONE_EMAIL_RULE).settings.get_socket_path()
    == "/tmp/custom_whatsapp.sock"
  )


# --- commit_check and home_assistant (no dedicated Go tests; behavior from config.go) ---


def test_commit_check_defaults_and_validation():
  settings = load(ONE_EMAIL_RULE).settings
  assert settings.is_commit_check_enabled()
  assert settings.get_commit_check_schedule_time() == time(9, 0)
  assert settings.get_commit_check_branch() == "main"
  assert settings.get_commit_check_repo_path() == "."
  assert settings.get_commit_check_repo_url().endswith("waypost.git")
  disabled = load(
    'commit_check:\n  enabled: false\n  schedule_time: "07:15"\n' + ONE_EMAIL_RULE
  ).settings
  assert not disabled.is_commit_check_enabled()
  assert disabled.get_commit_check_schedule_time() == time(7, 15)
  assert "invalid commit_check schedule_time" in error_text(
    'commit_check:\n  schedule_time: "9am"\n' + ONE_EMAIL_RULE
  )


def test_home_assistant_validation():
  assert "must define 'backup' or at least one kind" in error_text(
    'home_assistant:\n  url: "https://ha.example.com"\n'
  )
  assert "invalid url" in error_text(
    'home_assistant:\n  url: "nonsense"\n  backup:\n    jid: "1@g.us"\n'
  )
  assert "must be http(s) or ws(s)" in error_text(
    'home_assistant:\n  url: "ftp://ha.example.com"\n  backup:\n    jid: "1@g.us"\n'
  )
  text = error_text(
    'home_assistant:\n  url: "https://ha.example.com"\n  kinds:\n    fridge:\n      account: "ghost"\n      jid: ""\n'
  )
  assert "kind 'fridge' has invalid jid" in text
  assert "kind 'fridge' account 'ghost' not found in accounts" in text


def test_home_assistant_websocket_url():
  settings = load(
    'home_assistant:\n  url: "https://ha.example.com/base/"\n  backup:\n    jid: "1@g.us"\n'
  ).settings
  assert settings.home_assistant is not None
  assert settings.home_assistant.websocket_url() == "wss://ha.example.com/base/api/websocket"
  assert settings.home_assistant.get_event_type() == "whatsapp_send"


# --- placeholders ---------------------------------------------------------------------

PLACEHOLDER_CONFIG = """
alert_group_jid: "<py-test alerts JID>"
rules:
  - group_jid: "<py-test email JID>"
    actions:
      - email:
          target: "<target@example.com>"
"""


def test_placeholders_rejected_by_default():
  text = error_text(PLACEHOLDER_CONFIG)
  assert "placeholders are only allowed in config.test.yaml" in text


def test_placeholders_accepted_when_allowed_but_block_startup():
  config = load(PLACEHOLDER_CONFIG, allow_placeholders=True)
  assert len(config.placeholders) == 3
  with pytest.raises(ConfigError, match="placeholder not filled in: alert_group_jid"):
    config.require_complete()


# --- real config files ----------------------------------------------------------------


@pytest.mark.parametrize("name", ["config.example.yaml"])
def test_production_config_validates_under_python_schema(name: str):
  config = load_config(REPO_ROOT / name, build_registry(), allow_uninstalled_plugins=True)
  assert config.rules
  config.require_complete()


def test_plugins_config_accepts_mapping_and_string_entries():
  config = load(
    "plugins:\n"
    '  - source: "git+https://github.com/example/plugin-a.git"\n'
    "    actions:\n"
    '      - "custom_a"\n'
    '  - "git+https://github.com/example/plugin-b.git"\n'
  )
  assert len(config.settings.plugins) == 2
  assert config.settings.plugins[0].source == "git+https://github.com/example/plugin-a.git"
  assert config.settings.plugins[0].actions == ["custom_a"]
  assert config.settings.plugins[1].source == "git+https://github.com/example/plugin-b.git"
  assert config.settings.declared_plugin_actions() == {"custom_a"}


def test_plugins_config_requires_non_empty_source():
  text = error_text('plugins:\n  - source: ""\n')
  assert "plugin #1: 'source' is required" in text


def test_uninstalled_plugin_action_fails_by_default_with_hint_and_passes_when_allowed():
  raw = yaml.safe_load(
    "plugins:\n"
    '  - source: "git+https://github.com/example/plugin-a.git"\n'
    "    actions:\n"
    '      - "custom_a"\n'
    "rules:\n"
    '  - group_jid: "120363000000000001@g.us"\n'
    "    actions:\n"
    "      - custom_a:\n"
    '          schedule_time: "19:00"\n'
  )
  registry = build_registry(include_entry_points=False)
  with pytest.raises(ConfigError, match="waypost sync-plugins"):
    load_config_data(raw, registry)

  loaded = load_config_data(raw, registry, allow_uninstalled_plugins=True)
  assert len(loaded.rules) == 1
  assert loaded.rules[0].actions == []


def test_unset_action_fields_take_global_defaults():
  config = load(
    'google_account: "master@example.com"\n'
    + rule('      - email:\n          target: "a@example.com"\n')
  )
  [email] = config.rules[0].actions
  assert isinstance(email, EmailAction)
  assert email.config.google_account == "master@example.com"


# --- message_retention ----------------------------------------------------------------


def test_message_retention_custom():
  config = load('message_retention: "48h"\n' + ONE_EMAIL_RULE)
  assert config.settings.get_message_retention() == timedelta(hours=48)


def test_message_retention_default():
  assert load(ONE_EMAIL_RULE).settings.get_message_retention() == timedelta(hours=72)


@pytest.mark.parametrize("value", ["0s", "-1h"])
def test_message_retention_non_positive_global_error(value: str):
  with pytest.raises(ConfigError, match="message_retention.*must be positive"):
    load(f'message_retention: "{value}"\n' + ONE_EMAIL_RULE)


def test_message_retention_rule_override():
  config = load(
    """
message_retention: "48h"
rules:
  - group_jid: "123@g.us"
    message_retention: "168h"
    actions:
      - email:
          target: "test@example.com"
  - group_jid: "456@g.us"
    actions:
      - email:
          target: "test@example.com"
"""
  )
  assert config.rules[0].message_retention == timedelta(hours=168)
  assert config.rules[1].message_retention is None


@pytest.mark.parametrize("value", ["0s", "-30m"])
def test_message_retention_non_positive_rule_error(value: str):
  with pytest.raises(ConfigError, match="message_retention.*must be positive"):
    load(
      f"""
rules:
  - group_jid: "123@g.us"
    message_retention: "{value}"
    actions:
      - email:
          target: "test@example.com"
"""
    )


def test_message_retention_non_positive_rule_skipped_in_degraded_mode():
  config = load_config_data(
    yaml.safe_load(
      """
rules:
  - group_jid: "123@g.us"
    message_retention: "0s"
    actions:
      - email:
          target: "test@example.com"
  - group_jid: "456@g.us"
    message_retention: "24h"
    actions:
      - email:
          target: "test@example.com"
"""
    ),
    build_registry(),
    skip_invalid_rules=True,
  )
  assert len(config.rules) == 1
  assert config.rules[0].group_jid == "456@g.us"
  assert config.rules[0].message_retention == timedelta(hours=24)
  assert any("message_retention" in error for error in config.validation_errors)


# --- mark_as_read ---------------------------------------------------------------------


def test_mark_as_read_global_and_action_overrides():
  default_config = load(ONE_EMAIL_RULE)
  assert default_config.settings.mark_as_read is False
  assert default_config.settings.defaults.mark_as_read is False
  assert default_config.rules[0].actions[0].mark_as_read() is None

  overridden = load("""
mark_as_read: true
rules:
  - group_jid: "123@g.us"
    actions:
      - email:
          target: "inherit@example.com"
      - email:
          target: "disabled@example.com"
          mark_as_read: false
      - group_echo:
          target_group_jid: "456@g.us"
          source_to_target:
            - "972501234567"
          mark_as_read: true
""")
  assert overridden.settings.mark_as_read is True
  assert overridden.settings.defaults.mark_as_read is True
  inherit_action, disabled_action, enabled_action = overridden.rules[0].actions
  assert inherit_action.mark_as_read() is None
  assert disabled_action.mark_as_read() is False
  assert enabled_action.mark_as_read() is True

  assert "field 'mark_as_read'" in error_text('mark_as_read: "not-a-bool"\n' + ONE_EMAIL_RULE)


# --- degraded loading, best-effort alert extraction & plugin-only parsing --------------


def test_skip_invalid_rules_keeps_valid_rules_and_valid_sibling_actions(tmp_path: Path):
  config_file = tmp_path / "config.yaml"
  config_file.write_text(
    """
rules:
  - group_jid: "123@g.us"
    actions:
      - email:
          target: "valid@example.com"
      - email:
          target: "not an email @"
  - group_jid: "456@g.us"
    non_existent_rule_field: true
    actions:
      - email:
          target: "other@example.com"
  - group_jid: "789@g.us"
    actions:
      - unknown_action:
          foo: "bar"
  - group_jid: "999@g.us"
    actions:
      - email:
          target: "still-good@example.com"
""",
    encoding="utf-8",
  )

  loaded = load_config(config_file, build_registry(), skip_invalid_rules=True)
  assert [rule_item.group_jid for rule_item in loaded.rules] == ["123@g.us", "999@g.us"]
  assert len(loaded.rules[0].actions) == 1
  assert len(loaded.rules[1].actions) == 1
  assert loaded.config_path == str(config_file)
  assert any("invalid target" in message for message in loaded.validation_errors)
  assert any("non_existent_rule_field" in message for message in loaded.validation_errors)
  assert any(
    "unknown action type 'unknown_action'" in message for message in loaded.validation_errors
  )


def test_skip_invalid_rules_still_raises_on_fatal_top_level_errors():
  with pytest.raises(ConfigError, match="unknown field 'bogus_top_level'"):
    load_config_data(
      {"bogus_top_level": 1, "rules": []},
      build_registry(),
      skip_invalid_rules=True,
    )

  with pytest.raises(ConfigError, match="invalid alert_email"):
    load_config_data(
      {"alert_email": "not-an-email @", "rules": []},
      build_registry(),
      skip_invalid_rules=True,
    )

  with pytest.raises(ConfigError, match="field 'rules'"):
    load_config_data(
      {"rules": "not-a-list"},
      build_registry(),
      skip_invalid_rules=True,
    )


def test_extract_best_effort_alert_target_handles_yaml_syntax_errors_and_anchors(tmp_path: Path):
  config_file = tmp_path / "config.yaml"
  config_file.write_text(
    """
device_name: "waypost"
db_path: "./primary.db"
accounts:
  - name: &alert_acct "secondary"
    db_path: "./secondary.db"
gog_path: "/opt/homebrew/bin/gog"
google_account: "wa.forwarder@gmail.com"
alert_email: &personal_gmail "alerts@example.com"
alert_group_jid: "111@g.us"
alert_whatsapp_account: *alert_acct
rules:
  - group_jid: [unclosed yaml syntax error
""",
    encoding="utf-8",
  )

  target = extract_best_effort_alert_target(config_file)
  assert target is not None
  assert target.alert_email == "alerts@example.com"
  assert target.google_account == "wa.forwarder@gmail.com"
  assert target.gog_path == "/opt/homebrew/bin/gog"
  assert target.alert_group_jid == "111@g.us"
  assert target.resolve_whatsapp_account() == ("secondary", "./secondary.db")


def test_extract_best_effort_alert_target_handles_invalid_fields_and_missing_file(tmp_path: Path):
  assert extract_best_effort_alert_target(tmp_path / "missing.yaml") is None

  config_file = tmp_path / "config.yaml"
  config_file.write_text(
    """
db_path: "./primary.db"
alert_email: "bad @"
alert_group_jid: "111@g.us"
alert_whatsapp_account: "missing_account"
""",
    encoding="utf-8",
  )
  target = extract_best_effort_alert_target(config_file)
  assert target is not None
  assert target.alert_email == ""
  assert target.alert_group_jid == "111@g.us"
  assert target.resolve_whatsapp_account() is None

  no_db_config = tmp_path / "no_db.yaml"
  no_db_config.write_text('alert_group_jid: "111@g.us"\n', encoding="utf-8")
  no_db_target = extract_best_effort_alert_target(no_db_config)
  assert no_db_target is not None
  assert no_db_target.db_path == ""
  assert no_db_target.resolve_whatsapp_account() is None


def test_load_plugin_configs_ignores_broken_rules(tmp_path: Path):
  config_file = tmp_path / "config.yaml"
  config_file.write_text(
    """
plugins:
  - source: "git+https://github.com/example/plugin.git"
    actions:
      - "zmanim_table"
rules:
  - group_jid: "111@g.us"
    actions:
      - email:
          target: "not-a-valid-email @"
          unknown_field: 123
""",
    encoding="utf-8",
  )
  plugins = load_plugin_configs(config_file)
  assert len(plugins) == 1
  assert plugins[0].source == "git+https://github.com/example/plugin.git"
  assert plugins[0].actions == ["zmanim_table"]


def test_skip_invalid_rules_includes_group_jid_allowed_fields_and_source_lines(tmp_path: Path):
  config_file = tmp_path / "config.yaml"
  config_file.write_text(
    "accounts:\n"
    '  - name: "secondary"\n'
    '    db_path: "./secondary.db"\n'
    "rules:\n"
    '  - group_jid: "123@g.us"\n'
    '    whatsapp_account: "secondary"\n'
    "    actions:\n"
    "      - email:\n"
    '          target: "valid@example.com"\n'
    '  - group_jid: "456@g.us"\n'
    "    bogus_rule_field: true\n"
    "    actions:\n"
    "      - email:\n"
    '          target: "other@example.com"\n'
    '  - group_jid: "789@g.us"\n'
    "    actions:\n"
    "      - email:\n"
    '          target: "still-good@example.com"\n'
    "      - email:\n"
    "          bogus_action_field: 1\n"
    '          target: "also-good@example.com"\n',
    encoding="utf-8",
  )

  loaded = load_config(config_file, build_registry(), skip_invalid_rules=True)
  assert [rule_item.group_jid for rule_item in loaded.rules] == ["123@g.us", "789@g.us"]
  assert loaded.rules[0].whatsapp_account == "secondary"
  assert len(loaded.validation_errors) == 2

  rule_error, action_error = loaded.validation_errors
  assert 'rule #2 (group_jid: "456@g.us")' in rule_error
  assert "unknown field 'bogus_rule_field'" in rule_error
  assert "allowed: group_jid, whatsapp_account, message_retention, actions" in rule_error
  assert "Source (lines 10-14):" in rule_error
  assert "11:     bogus_rule_field: true" in rule_error

  assert 'rule #3 (group_jid: "789@g.us")' in action_error
  assert "unknown field 'bogus_action_field'" in action_error
  assert "Source (lines 19-21):" in action_error
  assert "20:           bogus_action_field: 1" in action_error


def test_skip_invalid_rules_falls_back_to_yaml_dump_without_source_text():
  loaded = load_config_data(
    {
      "rules": [
        {
          "group_jid": "456@g.us",
          "whatsapp_account": "missing_account",
          "actions": [{"email": {"target": "other@example.com"}}],
        }
      ]
    },
    build_registry(),
    skip_invalid_rules=True,
  )
  assert loaded.rules == []
  assert len(loaded.validation_errors) == 1
  error = loaded.validation_errors[0]
  assert 'rule #1 (group_jid: "456@g.us")' in error
  assert "whatsapp_account 'missing_account' not found in accounts" in error
  assert "YAML:" in error
  assert "whatsapp_account: missing_account" in error
