"""The `group_echo` action: echo messages from selected senders between two WhatsApp groups."""

from waypost.actions.group_echo.action import GroupEchoAction
from waypost.actions.group_echo.config import EchoJidEntry, GroupEchoConfig

__all__ = ["EchoJidEntry", "GroupEchoAction", "GroupEchoConfig"]
