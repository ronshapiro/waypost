"""Explicit registry mapping YAML action names (and aliases) to `Action` classes."""

from __future__ import annotations

import logging
from importlib.metadata import entry_points

from waypost.api import Action

ACTION_ENTRY_POINT_GROUP = "waypost.actions"

log = logging.getLogger(__name__)


class ActionRegistry:
  def __init__(self) -> None:
    self._actions_by_name: dict[str, type[Action]] = {}

  def register(self, action_class: type[Action]) -> None:
    """Register a class under its `type_name` and aliases; duplicate names are rejected."""
    names = (action_class.type_name, *action_class.aliases)
    for name in names:
      if name in self._actions_by_name:
        raise ValueError(f"action type {name!r} is already registered")
    if len(set(names)) != len(names):
      raise ValueError(f"action {action_class.type_name!r} lists a name twice")
    for name in names:
      self._actions_by_name[name] = action_class

  def load_entry_points(self, group: str = ACTION_ENTRY_POINT_GROUP) -> list[type[Action]]:
    """Discover and register installed action plugins exposed via Python entry points."""
    loaded: list[type[Action]] = []
    for entry_point in sorted(entry_points(group=group), key=lambda item: item.name):
      candidate = entry_point.load()
      if (
        not isinstance(candidate, type) or not issubclass(candidate, Action) or candidate is Action
      ):
        raise TypeError(
          f"entry point {entry_point.name!r} ({entry_point.value}) must resolve to an Action "
          f"subclass, got {candidate!r}"
        )
      self.register(candidate)
      loaded.append(candidate)
      log.info(
        "[Registry] Loaded external action plugin %r from entry point %r (%s)",
        candidate.type_name,
        entry_point.name,
        entry_point.value,
      )
    return loaded

  def get(self, type_name: str) -> type[Action]:
    try:
      return self._actions_by_name[type_name]
    except KeyError:
      raise KeyError(f"unknown action type {type_name!r}; supported: {self.names()}") from None

  def names(self) -> list[str]:
    """All registered names including aliases, sorted (for 'supported actions' error text)."""
    return sorted(self._actions_by_name)
