"""Built-in actions. Each subpackage is self-contained and imports only `waypost.api`."""

from waypost.actions.email import EmailAction
from waypost.actions.group_echo import GroupEchoAction
from waypost.api import Action

BUILTIN_ACTIONS: list[type[Action]] = [
  EmailAction,
  GroupEchoAction,
]
