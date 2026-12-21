"""Port of emailsender_test.go plus coverage of the other gog invocations."""

import stat
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from waypost.api import CalendarEventResult, GmailSendResult, GogError
from waypost.services.gog import GogCli, parse_gog_calendar_result, parse_gog_email_result


def write_fake_gog(directory: Path, script_body: str) -> str:
  path = directory / "fake-gog.sh"
  path.write_text("#!/bin/sh\n" + script_body)
  path.chmod(path.stat().st_mode | stat.S_IEXEC)
  return str(path)


def capturing_gog(directory: Path, reply: str) -> tuple[GogCli, Path, Path]:
  stdin_file = directory / "stdin.txt"
  args_file = directory / "args.txt"
  script = f'cat > "{stdin_file}"\necho "$@" > "{args_file}"\necho \'{reply}\'\n'
  return GogCli(write_fake_gog(directory, script)), stdin_file, args_file


async def test_send_streams_body_via_stdin(tmp_path: Path):
  gog, stdin_file, args_file = capturing_gog(
    tmp_path, '{"messageId": "msg_test_123", "threadId": "thread_test_456"}'
  )
  payload = "A" * (2 * 1024 * 1024)  # would exceed the OS argv limit

  result = await gog.gmail_send(
    account="test-account@example.com",
    to="recipient@example.com",
    subject="Test Subject",
    html_body=payload,
    attachments=["/tmp/attachment.png"],
    bcc="bcc@example.com",
  )

  assert result == GmailSendResult("msg_test_123", "thread_test_456")
  arguments = args_file.read_text()
  assert arguments.startswith("--account test-account@example.com gmail send --body-html-file -")
  assert "--to recipient@example.com" in arguments
  assert "--subject Test Subject" in arguments
  assert "--bcc bcc@example.com" in arguments
  assert "--attach /tmp/attachment.png" in arguments
  assert payload[:100] not in arguments
  assert stdin_file.read_text() == payload


async def test_reply_puts_parent_id_before_body_flag(tmp_path: Path):
  gog, stdin_file, args_file = capturing_gog(
    tmp_path, '{"messageId": "msg_reply_789", "threadId": "thread_reply_789"}'
  )
  payload = "B" * (2 * 1024 * 1024)

  result = await gog.gmail_reply(
    account="test-account@example.com",
    parent_message_id="parent_msg_001",
    to="recipient@example.com",
    html_body=payload,
    bcc="b@x.com",
  )

  assert result == GmailSendResult("msg_reply_789", "thread_reply_789")
  assert "reply parent_msg_001 --body-html-file -" in args_file.read_text()
  assert "--subject" not in args_file.read_text()
  assert stdin_file.read_text() == payload


async def test_empty_body_defaults_to_empty_paragraph(tmp_path: Path):
  gog, stdin_file, args_file = capturing_gog(tmp_path, '{"messageId": "m", "threadId": "t"}')

  await gog.gmail_send(
    account="", to="recipient@example.com", subject="Empty Subject", html_body="   "
  )

  assert stdin_file.read_text() == "<p></p>"
  assert "--account" not in args_file.read_text()


async def test_failure_includes_stderr(tmp_path: Path):
  gog = GogCli(write_fake_gog(tmp_path, 'echo "quota exceeded" >&2\nexit 3\n'))

  with pytest.raises(GogError, match=r"gog gmail send failed.*quota exceeded"):
    await gog.gmail_send(account="", to="a@b.c", subject="s", html_body="body")


async def test_missing_binary_is_a_gog_error(tmp_path: Path):
  with pytest.raises(GogError, match="failed to start"):
    await GogCli(str(tmp_path / "does-not-exist")).docs_cat(account="", doc_id="doc")


async def test_timeout_kills_gog(tmp_path: Path):
  gog = GogCli(write_fake_gog(tmp_path, "sleep 30\n"), timeout_seconds=0.2)

  with pytest.raises(GogError, match="timed out"):
    await gog.docs_cat(account="", doc_id="doc")


def test_parse_result_id_spellings():
  assert parse_gog_email_result('{"id": "a", "threadId": "t"}') == GmailSendResult("a", "t")
  assert parse_gog_email_result('{"message_id": "a", "thread_id": "t"}') == GmailSendResult(
    "a", "t"
  )
  assert parse_gog_email_result('{"message": {"id": "a", "threadId": "t"}}') == GmailSendResult(
    "a", "t"
  )


def test_parse_result_thread_falls_back_to_message_id():
  assert parse_gog_email_result('{"id": "a"}') == GmailSendResult("a", "a")


def test_parse_result_scans_past_log_noise():
  noisy = 'warning {not json\nsent: {"messageId": "m1", "threadId": "t1"}\ndone'
  assert parse_gog_email_result(noisy) == GmailSendResult("m1", "t1")


def test_parse_result_without_id_is_none():
  assert parse_gog_email_result("no json here") is None
  assert parse_gog_email_result('{"ok": true}') is None


async def test_docs_commands_use_the_syncer_argument_order(tmp_path: Path):
  args_file = tmp_path / "args.txt"
  gog = GogCli(write_fake_gog(tmp_path, f'echo "$@" >> "{args_file}"\necho \'{{"tabs": []}}\'\n'))

  assert await gog.docs_raw(account="me@x.com", doc_id="DOC", tab="t.0") == '{"tabs": []}\n'
  await gog.docs_insert(account="me@x.com", doc_id="DOC", text="hello", tab="t.0", index=12)
  await gog.docs_insert_image(
    account="me@x.com", doc_id="DOC", tab="t.0", file_path="/img.png", at="PLACEHOLDER"
  )
  await gog.docs_delete_text(account="me@x.com", doc_id="DOC", tab="t.0", at="PLACEHOLDER")
  await gog.docs_delete_range(account="me@x.com", doc_id="DOC", tab="t.0", start=3, end=9)
  await gog.docs_format(
    account="me@x.com",
    doc_id="DOC",
    tab="t.0",
    match="stamp",
    named_style="NORMAL_TEXT",
    font_size=8,
    text_color="#666666",
  )
  await gog.docs_format(
    account="", doc_id="DOC", tab="t.0", match="line", named_style="NORMAL_TEXT", match_all=True
  )

  assert args_file.read_text().splitlines() == [
    "--account me@x.com --readonly docs raw DOC --tab t.0 --json",
    "--account me@x.com docs insert DOC hello --tab t.0 --index 12",
    "--account me@x.com --force docs insert-image DOC --tab t.0 --file /img.png --at PLACEHOLDER",
    "--account me@x.com --force docs delete DOC --tab t.0 --at PLACEHOLDER",
    "--account me@x.com --force docs delete DOC --tab t.0 --start 3 --end 9",
    "--account me@x.com docs format DOC --tab t.0 --match stamp --named-style NORMAL_TEXT"
    " --font-size 8 --text-color #666666",
    "docs format DOC --tab t.0 --match line --match-all --named-style NORMAL_TEXT",
  ]


async def test_docs_cat_and_clear_use_trailing_account_flag(tmp_path: Path):
  args_file = tmp_path / "args.txt"
  gog = GogCli(write_fake_gog(tmp_path, f'echo "$@" >> "{args_file}"\necho "doc text"\n'))

  assert await gog.docs_cat(account="me@x.com", doc_id="DOC") == "doc text\n"
  await gog.docs_clear(account="me@x.com", doc_id="DOC")
  await gog.docs_write(account="me@x.com", doc_id="DOC", text="3", tab="t.0")
  await gog.clear_and_set_text(account="me@x.com", doc_id="DOC", text="5", tab="t.0")

  assert args_file.read_text().splitlines() == [
    "docs cat DOC -a me@x.com",
    "docs clear DOC --force --no-input -a me@x.com",
    "docs write DOC --text 3 --tab t.0 -a me@x.com",
    "docs clear DOC --force --no-input --tab t.0 -a me@x.com",
    "docs write DOC --text 5 --tab t.0 -a me@x.com",
  ]


async def test_clear_and_set_text_stops_when_clear_fails(tmp_path: Path):
  args_file = tmp_path / "args.txt"
  script = f'echo "$@" >> "{args_file}"\necho "permission denied" >&2\nexit 1\n'
  gog = GogCli(write_fake_gog(tmp_path, script))

  with pytest.raises(GogError, match="permission denied"):
    await gog.clear_and_set_text(account="me@x.com", doc_id="DOC", text="5")

  assert args_file.read_text().splitlines() == ["docs clear DOC --force --no-input -a me@x.com"]


async def test_clear_and_set_text_reports_when_write_fails_after_clear(tmp_path: Path):
  args_file = tmp_path / "args.txt"
  script = (
    f'echo "$@" >> "{args_file}"\n'
    'case "$*" in *"docs write"*) echo "quota exceeded" >&2; exit 1 ;; esac\n'
  )
  gog = GogCli(write_fake_gog(tmp_path, script))

  with pytest.raises(GogError, match=r"cleared doc DOC, but failed to write text:.*quota exceeded"):
    await gog.clear_and_set_text(account="me@x.com", doc_id="DOC", text="5")

  assert args_file.read_text().splitlines() == [
    "docs clear DOC --force --no-input -a me@x.com",
    "docs write DOC --text 5 -a me@x.com",
  ]


async def test_docs_insert_table_and_sheets_commands(tmp_path: Path):
  args_file = tmp_path / "args.txt"
  stdin_file = tmp_path / "stdin.txt"
  script = (
    f'cat >> "{stdin_file}"\n'
    f'echo "$@" >> "{args_file}"\n'
    'echo \'{"range": "Sheet1!A1:B2", "values": [["h1", "h2"], ["v1", "v2"]]}\'\n'
  )
  gog = GogCli(write_fake_gog(tmp_path, script))

  await gog.docs_insert_table(
    account="me@x.com", doc_id="DOC", tab="t.0", index=295, values=[["a", "b"], ["c", "d"]]
  )
  rows = await gog.sheets_get(account="me@x.com", spreadsheet_id="SHEET", range_name="Sheet1!A1:B2")
  assert rows == [["h1", "h2"], ["v1", "v2"]]
  await gog.sheets_clear(account="me@x.com", spreadsheet_id="SHEET", range_name="Sheet1!A1:B2")
  await gog.sheets_update(
    account="me@x.com",
    spreadsheet_id="SHEET",
    range_name="Sheet1!A1",
    values=[["x", "y"]],
  )

  assert args_file.read_text().splitlines() == [
    '--account me@x.com docs insert-table DOC --tab t.0 --index 295 --rows 2 --cols 2 --values-json [["a", "b"], ["c", "d"]]',
    "--account me@x.com --readonly sheets get SHEET Sheet1!A1:B2 --json",
    "--account me@x.com --force --no-input sheets clear SHEET Sheet1!A1:B2",
    "--account me@x.com sheets update SHEET Sheet1!A1 --input RAW --values-json @-",
  ]
  assert stdin_file.read_text() == '[["x", "y"]]'


async def test_calendar_create_invokes_gog_and_parses_result(monkeypatch: pytest.MonkeyPatch):
  recorded: list[tuple[str, list[str]]] = []
  reply = '{"event": {"id": "evt_123", "htmlLink": "https://calendar.google.com/event?eid=123"}}'
  gog = GogCli("fake-gog")

  async def fake_run(
    description: str,
    arguments: list[str],
    stdin: str | None = None,
    merge_stderr: bool = False,
  ) -> str:
    recorded.append((description, list(arguments)))
    return reply

  monkeypatch.setattr(gog, "_run", fake_run)
  tz = timezone(timedelta(hours=2))
  start = datetime(2026, 12, 2, 20, 2, tzinfo=tz)
  end = datetime(2026, 12, 2, 20, 7, tzinfo=tz)

  result = await gog.calendar_create(
    account="me@x.com",
    calendar_id="primary",
    summary="Alarm: Arvit at Yishai (20:10)",
    start=start,
    end=end,
    description="Set via WhatsApp",
    location="Yishai",
    reminders=("popup:1m",),
  )

  assert result == CalendarEventResult(
    event_id="evt_123",
    html_link="https://calendar.google.com/event?eid=123",
  )
  assert recorded == [
    (
      "calendar create",
      [
        "--account",
        "me@x.com",
        "calendar",
        "create",
        "primary",
        "--summary",
        "Alarm: Arvit at Yishai (20:10)",
        "--from",
        "2026-12-02T20:02:00+02:00",
        "--to",
        "2026-12-02T20:07:00+02:00",
        "--json",
        "--no-input",
        "--description",
        "Set via WhatsApp",
        "--location",
        "Yishai",
        "--reminder",
        "popup:1m",
      ],
    )
  ]


async def test_calendar_create_rejects_naive_datetimes(tmp_path: Path):
  gog = GogCli(write_fake_gog(tmp_path, "exit 0\n"))
  with pytest.raises(ValueError, match="timezone-aware"):
    await gog.calendar_create(
      account="me@x.com",
      calendar_id="primary",
      summary="Alarm",
      start=datetime(2026, 12, 2, 20, 2),
      end=datetime(2026, 12, 2, 20, 7, tzinfo=UTC),
    )


def test_parse_gog_calendar_result_variants():
  assert parse_gog_calendar_result('{"id": "a", "htmlLink": "https://x"}') == CalendarEventResult(
    "a", "https://x"
  )
  assert parse_gog_calendar_result('{"event": {"id": "b"}}') == CalendarEventResult("b", "")
  assert parse_gog_calendar_result("not json") == CalendarEventResult("", "")
