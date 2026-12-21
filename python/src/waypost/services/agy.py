"""`AgyRunner` implementation: runs the Antigravity `agy` CLI once per call.

Behavior matches the Go `executeAgy`: fixed argv, cwd = temp dir, process killed on timeout,
JSON parsed from the combined output, the conversation archived, and a token report sent to
the debug group (if configured), even when the run failed.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import tempfile
from pathlib import Path

from waypost.api import (
  AgyError,
  AgyResult,
  AgyTimeout,
  AgyUsage,
  WhatsAppSender,
)
from waypost.services.agy_archive import archive_conversation
from waypost.services.agy_output import format_token_report

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 5 * 60
TOKEN_REPORT_SEND_TIMEOUT_SECONDS = 15


def _int(value: object) -> int:
  return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _text(value: object) -> str:
  return value if isinstance(value, str) else ""


def parse_agy_output(raw_output: str) -> AgyResult | None:
  """Decode agy's JSON; None if the output is not a JSON object."""
  try:
    data = json.loads(raw_output)
  except json.JSONDecodeError:
    return None
  if not isinstance(data, dict):
    return None
  usage = data.get("usage")
  usage = usage if isinstance(usage, dict) else {}
  duration = data.get("duration_seconds")
  return AgyResult(
    output=_text(data.get("response")),
    conversation_id=_text(data.get("conversation_id")),
    status=_text(data.get("status")),
    duration_seconds=float(duration) if isinstance(duration, int | float) else 0.0,
    num_turns=_int(data.get("num_turns")),
    usage=AgyUsage(
      input_tokens=_int(usage.get("input_tokens")),
      output_tokens=_int(usage.get("output_tokens")),
      thinking_tokens=_int(usage.get("thinking_tokens")),
      cache_read_tokens=_int(usage.get("cache_read_tokens")),
      total_tokens=_int(usage.get("total_tokens")),
    ),
    raw_output=raw_output,
    model=_text(data.get("model")),
  )


class AgyCli:
  """Runs `agy`. `whatsapp` and the token-debug target are optional (no report if unset)."""

  def __init__(
    self,
    agy_path: str = "",
    model: str = "",
    whatsapp: WhatsAppSender | None = None,
    token_debug_group_jid: str = "",
    token_debug_account: str = "",
    annotation_dirs: list[Path] | None = None,
  ) -> None:
    self.agy_path = agy_path or "agy"
    self.default_model = model.strip()
    self.whatsapp = whatsapp
    self.token_debug_group_jid = token_debug_group_jid.strip()
    self.token_debug_account = token_debug_account.strip()
    self.annotation_dirs = annotation_dirs  # None: agy's real ~/.gemini directories

  async def run(
    self,
    task_name: str,
    group_name: str,
    prompt: str,
    timeout: float,
    effort: str = "",
    model: str = "",
  ) -> AgyResult:
    """Run agy once. Raises `AgyTimeout` (killed) or `AgyError` (failure or bad JSON)."""
    effective_model = model.strip() or self.default_model
    arguments = [
      "-p",
      prompt,
      "--output-format",
      "json",
      "--disable-slash-commands",
      "--dangerously-skip-permissions",
    ]
    if effective_model:
      arguments += ["--model", effective_model]
    if effort:
      arguments += ["--effort", effort]
    effective_timeout = timeout if timeout > 0 else DEFAULT_TIMEOUT_SECONDS
    raw_output, exit_code, timed_out = await self._execute(arguments, effective_timeout)

    result = parse_agy_output(raw_output)
    if result is not None:
      if effective_model and not result.model:
        result = dataclasses.replace(result, model=effective_model)
      if result.conversation_id:
        await self._archive(task_name, result.conversation_id)

    failure: AgyError | None = None
    if timed_out:
      failure = AgyTimeout(f"agy timed out after {effective_timeout:g}s", raw_output)
    elif exit_code != 0:
      failure = AgyError(
        f"agy command failed: exit status {exit_code} (output: {raw_output})", raw_output
      )
    elif result is None:
      failure = AgyError(f"failed to parse agy json output (output: {raw_output})", raw_output)
    await self._send_token_report(
      task_name, group_name, result, failure, model_name=effective_model
    )
    if failure is not None:
      raise failure
    assert result is not None
    self._log_success(task_name, result, raw_output)
    return result

  async def _execute(self, arguments: list[str], timeout: float) -> tuple[str, int, bool]:
    """Spawn agy; return (combined output, exit code, timed out). Kills it on timeout."""
    try:
      process = await asyncio.create_subprocess_exec(
        self.agy_path,
        *arguments,
        cwd=tempfile.gettempdir(),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
      )
    except OSError as error:
      raise AgyError(f"agy failed to start: {error}") from error
    # Collect output as it arrives, so a timeout still yields what agy printed so far.
    output = bytearray()
    try:
      await asyncio.wait_for(_read_until_exit(process, output), timeout)
      timed_out = False
    except TimeoutError:
      await _kill_and_drain(process, output)
      timed_out = True
    except asyncio.CancelledError:
      await _kill_and_drain(process, output)
      raise
    return output.decode(errors="replace"), process.returncode or 0, timed_out

  async def _archive(self, task_name: str, conversation_id: str) -> None:
    try:
      await asyncio.to_thread(archive_conversation, conversation_id, self.annotation_dirs)
    except AgyError as error:
      log.warning(
        "[%s] Warning: failed to archive agy conversation %s: %s",
        task_name, conversation_id, error,
      )  # fmt: skip
    else:
      log.info("[%s] Archived agy conversation: %s", task_name, conversation_id)

  async def _send_token_report(
    self,
    task_name: str,
    group_name: str,
    result: AgyResult | None,
    failure: AgyError | None,
    model_name: str = "",
  ) -> None:
    if self.whatsapp is None or not self.token_debug_group_jid:
      return
    if "@" not in self.token_debug_group_jid:
      log.warning(
        "[Agy Tokens Debug Warning] Invalid agy_token_debug_group_jid %r",
        self.token_debug_group_jid,
      )
      return
    report = format_token_report(
      task_name,
      group_name,
      result,
      str(failure) if failure is not None else None,
      model_name=model_name,
    )
    try:
      await asyncio.wait_for(
        self.whatsapp.send_text(
          self.token_debug_account or None, self.token_debug_group_jid, report
        ),
        TOKEN_REPORT_SEND_TIMEOUT_SECONDS,
      )
    except Exception as error:  # a failed report must never fail the agy run
      log.warning(
        "[Agy Tokens Debug Warning] Failed to send token report to %s via %s: %s",
        self.token_debug_group_jid, self.token_debug_account, error,
      )  # fmt: skip
    else:
      log.info(
        "[Agy Tokens Debug] Sent token report to %s via account %s",
        self.token_debug_group_jid, self.token_debug_account,
      )  # fmt: skip

  @staticmethod
  def _log_success(task_name: str, result: AgyResult, raw_output: str) -> None:
    usage = result.usage
    model_suffix = f" [{result.model}]" if result.model else ""
    if usage.total_tokens > 0:
      log.info(
        "[%s Success%s] agy finished in %.1fs (tokens: %d input, %d cached, %d output, %d total). "
        "Output summary:\n%s",
        task_name,
        model_suffix,
        result.duration_seconds,
        usage.input_tokens,
        usage.cache_read_tokens,
        usage.output_tokens,
        usage.total_tokens,
        raw_output,
      )
    else:
      log.info(
        "[%s Success%s] agy finished successfully. Output summary:\n%s",
        task_name,
        model_suffix,
        raw_output,
      )


async def _read_into(process: asyncio.subprocess.Process, output: bytearray) -> None:
  assert process.stdout is not None
  while chunk := await process.stdout.read(65536):
    output.extend(chunk)


async def _read_until_exit(process: asyncio.subprocess.Process, output: bytearray) -> None:
  await _read_into(process, output)
  await process.wait()


async def _kill_and_drain(process: asyncio.subprocess.Process, output: bytearray) -> None:
  """Kill the process and collect the rest of its output (a grandchild may hold the pipe open)."""
  if process.returncode is None:
    process.kill()
  try:
    await asyncio.wait_for(_read_into(process, output), 5)
  except TimeoutError:
    pass
  await process.wait()
