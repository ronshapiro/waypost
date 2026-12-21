"""Registry of the named WhatsApp accounts ("primary" plus the ones under `accounts:`)."""

from __future__ import annotations

from collections.abc import Iterator

from waypost.api import AccountName
from waypost.whatsapp.account import AccountClient, sanitize_account_name

PRIMARY_ACCOUNT = "primary"


def normalize_account_name(name: AccountName) -> str:
  """Account names are case-insensitive; empty or missing means the primary account."""
  return sanitize_account_name(name or "") or PRIMARY_ACCOUNT


class AccountRegistry:
  def __init__(self) -> None:
    self._accounts: dict[str, AccountClient] = {}

  def register(self, name: str, account: AccountClient) -> None:
    self._accounts[normalize_account_name(name)] = account

  def get(self, name: AccountName) -> AccountClient | None:
    return self._accounts.get(normalize_account_name(name))

  @property
  def primary(self) -> AccountClient:
    return self._accounts[PRIMARY_ACCOUNT]

  def __iter__(self) -> Iterator[AccountClient]:
    return iter(self._accounts.values())
