"""`GogClient` implementation: runs the `gog` Google Workspace CLI as a subprocess.

Argument order and stream handling match the Go service exactly, because `gog` is the same
binary: gmail commands read the HTML body from stdin (a body can exceed the OS argv limit),
and parse the JSON result from stdout only.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from datetime import datetime

from waypost.api import CalendarEventResult, GmailSendResult, GogError

log = logging.getLogger(__name__)

EMPTY_HTML_BODY = "<p></p>"
DEFAULT_TIMEOUT_SECONDS = 300.0


def _as_text(value: object) -> str:
  return value if isinstance(value, str) else ""


def _ids_from_object(result: object) -> tuple[str, str]:
  """Pull (message id, thread id) from one decoded JSON value; ("", "") if there is none.

  gog has used several spellings over time, hence the fallbacks (same order as the Go code).
  """
  if not isinstance(result, dict):
    return "", ""
  nested = result.get("message")
  nested = nested if isinstance(nested, dict) else {}
  message_id = (
    _as_text(result.get("messageId"))
    or _as_text(result.get("id"))
    or _as_text(result.get("message_id"))
    or _as_text(nested.get("messageId"))
    or _as_text(nested.get("id"))
  )
  thread_id = (
    _as_text(result.get("threadId"))
    or _as_text(result.get("thread_id"))
    or _as_text(nested.get("threadId"))
  )
  return message_id, thread_id or message_id


def parse_gog_email_result(output: str) -> GmailSendResult | None:
  """Extract the sent message's IDs from gog's stdout.

  Tries the whole output as JSON, then scans for any `{` that starts a decodable object with
  an ID (gog may print log lines around the JSON). Returns None if no ID is found.
  """
  try:
    message_id, thread_id = _ids_from_object(json.loads(output))
    if message_id:
      return GmailSendResult(message_id, thread_id)
  except json.JSONDecodeError:
    pass
  decoder = json.JSONDecoder()
  for position, character in enumerate(output):
    if character != "{":
      continue
    try:
      candidate, _ = decoder.raw_decode(output, position)
    except json.JSONDecodeError:
      continue
    message_id, thread_id = _ids_from_object(candidate)
    if message_id:
      return GmailSendResult(message_id, thread_id)
  return None


class GogCli:
  """Runs `gog`. One instance is shared by all actions; every call names its account."""

  def __init__(self, gog_path: str = "", timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS) -> None:
    self.gog_path = gog_path or "gog"
    self.timeout_seconds = timeout_seconds

  # -- gmail ----------------------------------------------------------------------------

  async def gmail_send(
    self,
    *,
    account: str,
    to: str,
    subject: str,
    html_body: str,
    attachments: Sequence[str] = (),
    bcc: str = "",
  ) -> GmailSendResult:
    return await self._gmail("send", account, "", to, subject, html_body, attachments, bcc)

  async def gmail_reply(
    self,
    *,
    account: str,
    parent_message_id: str,
    to: str,
    html_body: str,
    attachments: Sequence[str] = (),
    bcc: str = "",
  ) -> GmailSendResult:
    return await self._gmail(
      "reply", account, parent_message_id, to, "", html_body, attachments, bcc
    )

  async def _gmail(
    self,
    action: str,
    account: str,
    parent_message_id: str,
    to: str,
    subject: str,
    html_body: str,
    attachments: Sequence[str],
    bcc: str,
  ) -> GmailSendResult:
    arguments = ["--account", account] if account else []
    arguments += ["gmail", action]
    if parent_message_id:
      arguments.append(parent_message_id)
    arguments += ["--body-html-file", "-", "--json"]
    for flag, value in (("--to", to), ("--subject", subject), ("--bcc", bcc)):
      if value.strip():
        arguments += [flag, value.strip()]
    for attachment in attachments:
      if attachment.strip():
        arguments += ["--attach", attachment]
    body = html_body if html_body.strip() else EMPTY_HTML_BODY
    stdout = await self._run(f"gmail {action}", arguments, stdin=body)
    return parse_gog_email_result(stdout) or GmailSendResult("", "")

  # -- docs -----------------------------------------------------------------------------

  async def docs_cat(self, *, account: str, doc_id: str, tab: str = "") -> str:
    arguments = ["docs", "cat", doc_id]
    if tab:
      arguments += ["--tab", tab]
    if account:
      arguments += ["-a", account]
    return await self._run("docs cat", arguments)

  async def docs_clear(self, *, account: str, doc_id: str, tab: str = "") -> None:
    arguments = ["docs", "clear", doc_id, "--force", "--no-input"]
    if tab:
      arguments += ["--tab", tab]
    if account:
      arguments += ["-a", account]
    await self._run("docs clear", arguments, merge_stderr=True)

  async def docs_write(self, *, account: str, doc_id: str, text: str, tab: str = "") -> None:
    arguments = ["docs", "write", doc_id, "--text", text]
    if tab:
      arguments += ["--tab", tab]
    if account:
      arguments += ["-a", account]
    await self._run("docs write", arguments, merge_stderr=True)

  async def clear_and_set_text(
    self, *, account: str, doc_id: str, text: str, tab: str = ""
  ) -> None:
    """Clear a Google Doc (or tab) and replace its contents with `text`."""
    await self.docs_clear(account=account, doc_id=doc_id, tab=tab)
    try:
      await self.docs_write(account=account, doc_id=doc_id, text=text, tab=tab)
    except GogError as error:
      raise GogError(f"cleared doc {doc_id}, but failed to write text: {error}") from error

  async def docs_raw(self, *, account: str, doc_id: str, tab: str) -> str:
    return await self._docs(account, ["--readonly", "docs", "raw", doc_id, "--tab", tab, "--json"])

  async def docs_insert(
    self, *, account: str, doc_id: str, text: str, tab: str, index: int
  ) -> None:
    await self._docs(account, ["docs", "insert", doc_id, text, "--tab", tab, "--index", str(index)])

  async def docs_insert_table(
    self,
    *,
    account: str,
    doc_id: str,
    tab: str,
    index: int,
    values: Sequence[Sequence[str]],
  ) -> None:
    if not values or not values[0]:
      return
    rows = len(values)
    columns = len(values[0])
    payload = json.dumps([[str(cell) for cell in row] for row in values], ensure_ascii=False)
    await self._docs(
      account,
      [
        "docs",
        "insert-table",
        doc_id,
        "--tab",
        tab,
        "--index",
        str(index),
        "--rows",
        str(rows),
        "--cols",
        str(columns),
        "--values-json",
        payload,
      ],
    )

  async def docs_insert_image(
    self, *, account: str, doc_id: str, tab: str, file_path: str, at: str
  ) -> None:
    await self._docs(
      account,
      ["--force", "docs", "insert-image", doc_id, "--tab", tab, "--file", file_path, "--at", at],
    )

  async def docs_delete_text(self, *, account: str, doc_id: str, tab: str, at: str) -> None:
    await self._docs(account, ["--force", "docs", "delete", doc_id, "--tab", tab, "--at", at])

  async def docs_delete_range(
    self, *, account: str, doc_id: str, tab: str, start: int, end: int
  ) -> None:
    await self._docs(
      account,
      ["--force", "docs", "delete", doc_id, "--tab", tab, "--start", str(start), "--end", str(end)],
    )

  async def docs_format(
    self,
    *,
    account: str,
    doc_id: str,
    tab: str,
    match: str,
    named_style: str,
    match_all: bool = False,
    font_size: int | None = None,
    text_color: str = "",
  ) -> None:
    arguments = ["docs", "format", doc_id, "--tab", tab, "--match", match]
    if match_all:
      arguments.append("--match-all")
    arguments += ["--named-style", named_style]
    if font_size is not None:
      arguments += ["--font-size", str(font_size)]
    if text_color:
      arguments += ["--text-color", text_color]
    await self._docs(account, arguments)

  async def _docs(self, account: str, arguments: list[str]) -> str:
    """Run a docs subcommand with `--account` first and stderr merged (like Go's syncer)."""
    prefix = ["--account", account] if account else []
    description = " ".join(arguments)
    return await self._run(description, prefix + arguments, merge_stderr=True)

  # -- sheets ---------------------------------------------------------------------------

  async def sheets_get(
    self, *, account: str, spreadsheet_id: str, range_name: str
  ) -> list[list[str]]:
    stdout = await self._docs(
      account, ["--readonly", "sheets", "get", spreadsheet_id, range_name, "--json"]
    )
    try:
      data = json.loads(stdout)
    except json.JSONDecodeError as error:
      raise GogError(f"gog sheets get returned invalid JSON: {error}") from error
    raw_values = data.get("values") if isinstance(data, dict) else None
    if not isinstance(raw_values, list):
      return []
    return [[str(cell) for cell in row] for row in raw_values if isinstance(row, list)]

  async def sheets_clear(self, *, account: str, spreadsheet_id: str, range_name: str) -> None:
    await self._docs(
      account, ["--force", "--no-input", "sheets", "clear", spreadsheet_id, range_name]
    )

  async def sheets_update(
    self,
    *,
    account: str,
    spreadsheet_id: str,
    range_name: str,
    values: Sequence[Sequence[str]],
  ) -> None:
    if not values:
      return
    prefix = ["--account", account] if account else []
    arguments = [
      "sheets",
      "update",
      spreadsheet_id,
      range_name,
      "--input",
      "RAW",
      "--values-json",
      "@-",
    ]
    payload = json.dumps([[str(cell) for cell in row] for row in values], ensure_ascii=False)
    await self._run(" ".join(arguments), prefix + arguments, stdin=payload, merge_stderr=True)

  # -- calendar -------------------------------------------------------------------------

  async def calendar_create(
    self,
    *,
    account: str,
    calendar_id: str,
    summary: str,
    start: datetime,
    end: datetime,
    description: str = "",
    location: str = "",
    reminders: Sequence[str] = (),
  ) -> CalendarEventResult:
    if start.tzinfo is None or end.tzinfo is None:
      raise ValueError("calendar_create start and end timestamps must be timezone-aware")
    prefix = ["--account", account] if account else []
    arguments = [
      "calendar",
      "create",
      calendar_id,
      "--summary",
      summary,
      "--from",
      start.isoformat(),
      "--to",
      end.isoformat(),
      "--json",
      "--no-input",
    ]
    if description.strip():
      arguments += ["--description", description]
    if location.strip():
      arguments += ["--location", location]
    for reminder in reminders:
      if reminder.strip():
        arguments += ["--reminder", reminder.strip()]
    stdout = await self._run("calendar create", prefix + arguments)
    return parse_gog_calendar_result(stdout)

  # -- process --------------------------------------------------------------------------

  async def _run(
    self,
    description: str,
    arguments: Sequence[str],
    stdin: str | None = None,
    merge_stderr: bool = False,
  ) -> str:
    """Run gog and return stdout. Raises `GogError` on a non-zero exit, timeout or spawn error."""
    try:
      process = await asyncio.create_subprocess_exec(
        self.gog_path,
        *arguments,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT if merge_stderr else asyncio.subprocess.PIPE,
      )
    except OSError as error:
      raise GogError(f"gog {description} failed to start: {error}") from error
    try:
      stdout, stderr = await asyncio.wait_for(
        process.communicate(stdin.encode() if stdin is not None else None),
        self.timeout_seconds,
      )
    except TimeoutError:
      await _kill(process)
      raise GogError(f"gog {description} timed out after {self.timeout_seconds:g}s") from None
    except asyncio.CancelledError:
      await _kill(process)
      raise
    output = stdout.decode(errors="replace")
    if process.returncode != 0:
      detail = output if merge_stderr else (stderr or b"").decode(errors="replace")
      label = "output" if merge_stderr else "stderr"
      raise GogError(
        f"gog {description} failed: exit status {process.returncode} ({label}: {detail.strip()})"
      )
    return output


async def _kill(process: asyncio.subprocess.Process) -> None:
  if process.returncode is None:
    process.kill()
  await process.wait()


def parse_gog_calendar_result(output: str) -> CalendarEventResult:
  """Extract event id and html link from `gog calendar create --json` stdout."""
  try:
    parsed = json.loads(output)
  except json.JSONDecodeError:
    return CalendarEventResult("")
  if not isinstance(parsed, dict):
    return CalendarEventResult("")
  nested = parsed.get("event")
  source = nested if isinstance(nested, dict) else parsed
  event_id = _as_text(source.get("id")) or _as_text(parsed.get("id"))
  html_link = _as_text(source.get("htmlLink")) or _as_text(parsed.get("htmlLink"))
  return CalendarEventResult(event_id=event_id, html_link=html_link)
