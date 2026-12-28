"""Port of the agy tests in handler_test.go (token report, execution, usage parsing)."""

import stat
import tempfile
from datetime import timedelta
from pathlib import Path

import pytest

from waypost.api import AccountName, AgyError, AgyResult, AgyTimeout, AgyUsage
from waypost.services.agy import AgyCli, parse_agy_output
from waypost.services.agy_output import format_token_report

SUCCESS_JSON = (
  '{"conversation_id":"conv-test-execute","status":"SUCCESS","response":"EVENT_CREATED: History",'
  '"duration_seconds":8.2,"num_turns":1,"usage":{"input_tokens":5000,"cache_read_tokens":2000,'
  '"output_tokens":300,"total_tokens":5300}}'
)


class RecordingSender:
  def __init__(self, fail: bool = False) -> None:
    self.sent: list[tuple[AccountName, str, str]] = []
    self.fail = fail

  async def send_text(self, account: AccountName, jid: str, text: str) -> None:
    if self.fail:
      raise RuntimeError("offline")
    self.sent.append((account, jid, text))

  async def send_image(
    self, account: AccountName, jid: str, image: bytes, caption: str = ""
  ) -> None:
    if self.fail:
      raise RuntimeError("offline")
    self.sent.append((account, jid, caption or "[image]"))

  async def send_video(
    self, account: AccountName, jid: str, video: bytes, caption: str = ""
  ) -> None:
    if self.fail:
      raise RuntimeError("offline")
    self.sent.append((account, jid, caption or "[video]"))

  async def send_audio(
    self, account: AccountName, jid: str, audio: bytes, ptt: bool = False
  ) -> None:
    if self.fail:
      raise RuntimeError("offline")
    self.sent.append((account, jid, "[voice]" if ptt else "[audio]"))

  async def send_document(
    self,
    account: AccountName,
    jid: str,
    document: bytes,
    caption: str = "",
    file_name: str = "",
    mime_type: str = "",
  ) -> None:
    if self.fail:
      raise RuntimeError("offline")
    self.sent.append((account, jid, caption or file_name or "[document]"))

  async def send_reaction(
    self, account: AccountName, jid: str, message_id: str, sender_jid: str, emoji: str
  ) -> None:
    if self.fail:
      raise RuntimeError("offline")
    self.sent.append((account, jid, f"[reaction:{message_id}:{sender_jid}:{emoji}]"))

  async def mark_read(
    self,
    account: AccountName,
    jid: str,
    message_ids: object,
    sender_jid: str,
    *,
    timestamp: object = None,
  ) -> None:
    if self.fail:
      raise RuntimeError("offline")

  async def mark_chat_read(
    self,
    account: AccountName,
    jid: str,
    *,
    last_message_timestamp: object = None,
    last_message_id: str = "",
    last_message_sender_jid: str = "",
    last_message_from_me: bool = False,
  ) -> None:
    if self.fail:
      raise RuntimeError("offline")

  def send_text_from_thread(
    self,
    account: AccountName,
    jid: str,
    text: str,
    timeout: timedelta = timedelta(seconds=30),
  ) -> None:
    raise NotImplementedError


def fake_agy(directory: Path, script_body: str) -> str:
  path = directory / "fake-agy.sh"
  path.write_text("#!/bin/sh\n" + script_body)
  path.chmod(path.stat().st_mode | stat.S_IEXEC)
  return str(path)


def make_cli(tmp_path: Path, script_body: str, sender: RecordingSender | None = None) -> AgyCli:
  return AgyCli(
    fake_agy(tmp_path, script_body),
    whatsapp=sender,
    token_debug_group_jid="123456789@g.us",
    token_debug_account="secondary",
    annotation_dirs=[tmp_path / "annotations"],
  )


def test_usage_parsing():
  result = parse_agy_output(
    '{"conversation_id":"c","status":"SUCCESS","response":"EVENT_CREATED: Math",'
    '"duration_seconds":14.5,"num_turns":2,"usage":{"input_tokens":10000,'
    '"output_tokens":800,"thinking_tokens":250,"cache_read_tokens":5000,"total_tokens":10800}}'
  )

  assert result is not None
  assert result.output == "EVENT_CREATED: Math"
  assert result.num_turns == 2
  assert result.duration_seconds == 14.5
  assert result.usage == AgyUsage(10000, 800, 250, 5000, 10800)


def test_unparseable_output_is_none():
  assert parse_agy_output("oops") is None
  assert parse_agy_output("[1, 2]") is None


def test_token_report_full():
  result = AgyResult(
    output="x",
    conversation_id="conv-debug-123",
    status="SUCCESS",
    num_turns=2,
    usage=AgyUsage(10000, 800, 250, 5000, 10800),
  )

  report = format_token_report("Homework Analysis", "Grade 5 Parents", result, None)

  assert report == (
    "🤖 [Grade 5 Parents || Homework Analysis]\n"
    "input: 10000 || output: 800 (thinking: 250) || total turns: 2\n"
    "Conversation: conv-debug-123"
  )


def test_token_report_includes_cost_estimate_above_threshold():
  result = AgyResult(
    output="x",
    conversation_id="conv-debug-123",
    status="SUCCESS",
    num_turns=1,
    usage=AgyUsage(input_tokens=30000, output_tokens=1000, total_tokens=31000),
  )

  report = format_token_report("Subject", "Group A", result, None)

  assert "Flash cost estimate: $0.0026" in report


def test_token_report_omits_cost_estimate_below_or_equal_threshold():
  result = AgyResult(
    output="x",
    conversation_id="conv-debug-123",
    status="SUCCESS",
    num_turns=1,
    usage=AgyUsage(input_tokens=10000, output_tokens=500, total_tokens=10500),
  )

  report = format_token_report("Subject", "Group A", result, None)

  assert "Flash cost estimate:" not in report


def test_token_report_hydrogen_pricing_above_threshold():
  result = AgyResult(
    output="x",
    conversation_id="conv-debug-123",
    status="SUCCESS",
    num_turns=2,
    usage=AgyUsage(10000, 800, 250, 5000, 10800),
    model="gemini-4-hydrogen-medium",
  )

  report = format_token_report("Subject", "Group A", result, None)

  # Hydrogen is 2x Flash. 1083.75 * 2 = 2167.5 / 1M = $0.0022 > $0.002.
  assert "Hydrogen cost estimate: $0.0022" in report


def test_token_report_hydrogen_pricing_below_threshold():
  result = AgyResult(
    output="x",
    conversation_id="conv-debug-123",
    status="SUCCESS",
    num_turns=1,
    usage=AgyUsage(input_tokens=5000, output_tokens=200, total_tokens=5200),
    model="hydrogen",
  )

  report = format_token_report("Subject", "Group A", result, None)

  assert "Hydrogen cost estimate:" not in report
  assert "Flash cost estimate:" not in report


def test_token_report_omits_default_task_name_and_success_status():
  result = AgyResult(output="", conversation_id="c", status="SUCCESS")

  report = format_token_report("antigravity", "G", result, None)

  assert report == "🤖 [G]\nConversation: c"
  assert "Task:" not in report
  assert "Status:" not in report


@pytest.mark.parametrize("num_turns", [0, 1])
def test_token_report_omits_total_turns_when_not_greater_than_one(num_turns: int):
  result = AgyResult(
    output="x",
    conversation_id="",
    status="SUCCESS",
    num_turns=num_turns,
    usage=AgyUsage(input_tokens=100, output_tokens=50, total_tokens=150),
  )

  report = format_token_report("T", "G", result, None)

  assert report == "🤖 [G || T]\ninput: 100 || output: 50"
  assert "total turns" not in report


def test_token_report_failure_status():
  result = AgyResult(output="", conversation_id="c", status="SUCCESS")
  assert "Status: FAILED (timeout)" in format_token_report("T", "G", result, "timeout")
  assert "Status: ERROR" in format_token_report("T", "G", AgyResult("", "c", status="ERROR"), None)
  assert "Status: FAILED (boom)" in format_token_report("T", "G", None, "boom")


async def test_run_parses_archives_and_reports(tmp_path: Path):
  sender = RecordingSender()
  cli = make_cli(tmp_path, f"cat <<'EOF'\n{SUCCESS_JSON}\nEOF\n", sender)

  result = await cli.run("Test Execution", "Test Group", "Analyze message", timeout=10)

  assert result.conversation_id == "conv-test-execute"
  assert result.output == "EVENT_CREATED: History"
  assert result.usage.total_tokens == 5300
  assert result.raw_output.strip() == SUCCESS_JSON
  assert (tmp_path / "annotations" / "conv-test-execute.pbtxt").exists()
  [(account, jid, text)] = sender.sent
  assert (account, jid) == ("secondary", "123456789@g.us")
  assert "🤖 [Test Group || Test Execution]" in text
  assert "input: 5000 || output: 300\n" in text
  assert "total turns" not in text


async def test_argv_matches_go(tmp_path: Path):
  args_file = tmp_path / "args.txt"
  cli = make_cli(
    tmp_path, f'printf "%s\\n" "$@" > "{args_file}"\npwd -P >> "{args_file}"\necho \'{{}}\'\n'
  )

  await cli.run("T", "G", "the prompt", timeout=10, effort="medium")

  *arguments, working_directory = args_file.read_text().splitlines()
  assert arguments == [
    "-p", "the prompt", "--output-format", "json", "--disable-slash-commands",
    "--dangerously-skip-permissions", "--effort", "medium",
  ]  # fmt: skip
  assert Path(working_directory).resolve() == Path(tempfile.gettempdir()).resolve()


async def test_effort_omitted_when_empty(tmp_path: Path):
  args_file = tmp_path / "args.txt"
  cli = make_cli(tmp_path, f'printf "%s\\n" "$@" > "{args_file}"\necho \'{{}}\'\n')

  await cli.run("T", "G", "p", timeout=10)

  assert "--effort" not in args_file.read_text()


async def test_model_passed_when_set(tmp_path: Path):
  args_file = tmp_path / "args.txt"
  cli = make_cli(tmp_path, f'printf "%s\\n" "$@" > "{args_file}"\necho \'{{}}\'\n')

  await cli.run("T", "G", "p", timeout=10, model="gemini-4-hydrogen-medium")

  arguments = args_file.read_text().splitlines()
  assert "--model" in arguments
  model_index = arguments.index("--model")
  assert arguments[model_index + 1] == "gemini-4-hydrogen-medium"


async def test_default_model_used_when_set(tmp_path: Path):
  args_file = tmp_path / "args.txt"
  cli = AgyCli(
    fake_agy(tmp_path, f'printf "%s\\n" "$@" > "{args_file}"\necho \'{{}}\'\n'),
    model="hydrogen",
    annotation_dirs=[tmp_path / "annotations"],
  )

  await cli.run("T", "G", "p", timeout=10)

  arguments = args_file.read_text().splitlines()
  assert "--model" in arguments
  model_index = arguments.index("--model")
  assert arguments[model_index + 1] == "hydrogen"


async def test_nonzero_exit_raises_and_still_reports(tmp_path: Path):
  sender = RecordingSender()
  cli = make_cli(tmp_path, 'echo "model overloaded"\nexit 2\n', sender)

  with pytest.raises(AgyError, match="model overloaded") as raised:
    await cli.run("Homework", "G", "p", timeout=10)

  assert not isinstance(raised.value, AgyTimeout)
  assert raised.value.output == "model overloaded\n"
  assert "Status: FAILED" in sender.sent[0][2]


async def test_invalid_json_raises(tmp_path: Path):
  cli = make_cli(tmp_path, "echo 'not json'\n")

  with pytest.raises(AgyError, match="failed to parse agy json output"):
    await cli.run("T", "G", "p", timeout=10)


async def test_timeout_kills_process_and_raises_agy_timeout(tmp_path: Path):
  sender = RecordingSender()
  cli = make_cli(tmp_path, "exec sleep 30\n", sender)

  with pytest.raises(AgyTimeout):
    await cli.run("Homework", "G", "p", timeout=0.3)

  assert "Status: FAILED (agy timed out" in sender.sent[0][2]


async def test_timeout_keeps_the_partial_output(tmp_path: Path):
  cli = make_cli(tmp_path, "echo 'thinking...'\nexec sleep 30\n")

  with pytest.raises(AgyTimeout) as raised:
    await cli.run("Homework", "G", "p", timeout=0.5)

  assert raised.value.output == "thinking...\n"


async def test_failed_token_report_does_not_fail_the_run(tmp_path: Path):
  cli = make_cli(tmp_path, f"echo '{SUCCESS_JSON}'\n", RecordingSender(fail=True))

  result = await cli.run("T", "G", "p", timeout=10)

  assert result.conversation_id == "conv-test-execute"


async def test_no_report_without_target(tmp_path: Path):
  sender = RecordingSender()
  cli = AgyCli(
    fake_agy(tmp_path, f"echo '{SUCCESS_JSON}'\n"),
    whatsapp=sender,
    annotation_dirs=[tmp_path / "annotations"],
  )

  await cli.run("T", "G", "p", timeout=10)

  assert sender.sent == []


async def test_missing_binary_is_an_agy_error(tmp_path: Path):
  with pytest.raises(AgyError, match="failed to start"):
    await AgyCli(str(tmp_path / "nope")).run("T", "G", "p", timeout=1)
