"""Tests for the action registry (new in the Python rewrite; no Go counterpart)."""

from dataclasses import dataclass
from typing import Any

import pytest

from waypost import registry as registry_module
from waypost.api import Action, ActionConfig, AppConfigView
from waypost.registry import ActionRegistry


def make_action(name: str, aliases: tuple[str, ...] = ()) -> type[Action]:
  class FakeAction(Action):
    type_name = name
    Config = ActionConfig

    def validate(self, app: AppConfigView) -> list[str]:
      return []

    def batch_key(self) -> str:
      return ""

  FakeAction.aliases = aliases
  return FakeAction


def test_register_and_get_by_name_and_alias():
  registry = ActionRegistry()
  action_class = make_action("daily_doc_message", ("daily_doc_whatsapp",))
  registry.register(action_class)
  assert registry.get("daily_doc_message") is action_class
  assert registry.get("daily_doc_whatsapp") is action_class
  assert registry.names() == ["daily_doc_message", "daily_doc_whatsapp"]


def test_duplicate_name_rejected():
  registry = ActionRegistry()
  registry.register(make_action("email"))
  with pytest.raises(ValueError, match="already registered"):
    registry.register(make_action("email"))


def test_alias_colliding_with_existing_name_rejected():
  registry = ActionRegistry()
  registry.register(make_action("email"))
  with pytest.raises(ValueError, match="already registered"):
    registry.register(make_action("other", ("email",)))
  assert registry.names() == ["email"]


def test_get_unknown_lists_supported_names():
  registry = ActionRegistry()
  registry.register(make_action("email"))
  with pytest.raises(KeyError, match="supported"):
    registry.get("nope")


def test_build_registry_registers_builtin_actions():
  from waypost.app import build_registry

  expected = [
    "email",
    "group_echo",
  ]
  assert build_registry(include_entry_points=False).names() == expected
  assert set(expected).issubset(build_registry().names())


@dataclass
class _FakeEntryPoint:
  name: str
  value: str
  loaded: Any

  def load(self) -> Any:
    return self.loaded


def test_load_entry_points_registers_external_actions(monkeypatch: pytest.MonkeyPatch):
  external_action = make_action("arvit_reminder", ("arvit",))
  fake_points = [_FakeEntryPoint("arvit_reminder", "pkg:ArvitAction", external_action)]
  monkeypatch.setattr(registry_module, "entry_points", lambda *, group: fake_points)

  registry = ActionRegistry()
  loaded = registry.load_entry_points()
  assert loaded == [external_action]
  assert registry.get("arvit_reminder") is external_action
  assert registry.get("arvit") is external_action


def test_load_entry_points_rejects_non_action(monkeypatch: pytest.MonkeyPatch):
  fake_points = [_FakeEntryPoint("bad", "pkg:NotAnAction", object)]
  monkeypatch.setattr(registry_module, "entry_points", lambda *, group: fake_points)

  registry = ActionRegistry()
  with pytest.raises(TypeError, match="Action subclass"):
    registry.load_entry_points()


def test_parse_git_plugin_source():
  from waypost.app import _parse_git_plugin_source

  assert _parse_git_plugin_source("git+https://github.com/org/repo.git") == (
    "https://github.com/org/repo.git",
    "HEAD",
  )
  assert _parse_git_plugin_source("git+https://github.com/org/repo.git@v1.0#egg=pkg") == (
    "https://github.com/org/repo.git",
    "v1.0",
  )
  assert _parse_git_plugin_source("git+ssh://git@github.com/org/repo.git") == (
    "ssh://git@github.com/org/repo.git",
    "HEAD",
  )
  assert _parse_git_plugin_source("../local-plugin") is None


async def test_load_config_with_plugins_auto_syncs_missing_actions(
  tmp_path: Any, monkeypatch: pytest.MonkeyPatch
):
  from waypost import app as app_module

  config_file = tmp_path / "config.yaml"
  config_file.write_text(
    "plugins:\n"
    '  - source: "git+https://github.com/example/plugin.git"\n'
    "    actions:\n"
    '      - "custom_plugin"\n'
    "rules:\n"
    '  - group_jid: "120363000000000001@g.us"\n'
    "    actions:\n"
    "      - custom_plugin: {}\n"
  )

  installed = False
  sync_calls: list[str] = []
  plugin_action = make_action("custom_plugin")

  def fake_build_registry(*, include_entry_points: bool = True) -> ActionRegistry:
    registry = ActionRegistry()
    if installed:
      registry.register(plugin_action)
    return registry

  async def fake_sync_plugins(path: str) -> list[str]:
    nonlocal installed
    sync_calls.append(path)
    installed = True
    return ["git+https://github.com/example/plugin.git"]

  monkeypatch.setattr(app_module, "build_registry", fake_build_registry)
  monkeypatch.setattr(app_module, "sync_plugins", fake_sync_plugins)

  loaded, registry = await app_module.load_config_with_plugins(str(config_file))
  assert sync_calls == [str(config_file)]
  assert "custom_plugin" in registry.names()
  assert len(loaded.rules) == 1
  assert isinstance(loaded.rules[0].actions[0], plugin_action)
