"""Config model of the `email` action."""

from typing import Self

from waypost.api import ActionConfig, Defaults


class EmailConfig(ActionConfig):
  target: str = ""
  bcc: str = ""
  prefix: str = ""
  no_prefix: bool = False
  agy_subject: bool = False
  agy_model: str = ""
  google_account: str = ""

  def with_defaults(self, defaults: Defaults) -> Self:
    return self.model_copy(
      update={"google_account": self.google_account or defaults.google_account}
    )
