"""Shadow-compare local Ollama models against agy for email subject extraction."""

from __future__ import annotations

import base64
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import aiohttp

from waypost.actions.email.subject import clean_subject_line
from waypost.api import ActionContext, IncomingMessage, MediaType

OLLAMA_SUBJECT_TIMEOUT = timedelta(seconds=120)
_MAX_ERROR_LENGTH = 200


class OllamaSubjectError(RuntimeError):
  """Raised when an Ollama subject extraction request fails."""


@dataclass(frozen=True)
class ModelComparisonResult:
  model: str
  subject: str = ""
  error: str = ""
  elapsed_seconds: float = 0.0


def read_message_images(messages: list[IncomingMessage]) -> list[str]:
  """Read and base64-encode image attachments for Ollama vision requests."""
  encoded_images: list[str] = []
  for message in messages:
    media = message.media
    if media is None or media.media_type != MediaType.IMAGE or not media.path:
      continue
    path = Path(media.path)
    if not path.is_file():
      continue
    try:
      encoded_images.append(base64.b64encode(path.read_bytes()).decode("ascii"))
    except OSError:
      continue
  return encoded_images


async def extract_subject_with_ollama(
  ollama_url: str,
  model: str,
  prompt: str,
  images: list[str],
  timeout: timedelta = OLLAMA_SUBJECT_TIMEOUT,
) -> tuple[str, float]:
  """Call Ollama `/api/chat` for one model and return `(subject, elapsed_seconds)`."""
  user_message: dict[str, object] = {"role": "user", "content": prompt}
  if images:
    user_message["images"] = images
  payload: dict[str, object] = {
    "model": model,
    "messages": [user_message],
    "stream": False,
    "options": {"temperature": 0.0, "num_predict": 1024},
  }
  url = ollama_url.rstrip("/") + "/api/chat"
  client_timeout = aiohttp.ClientTimeout(total=timeout.total_seconds())
  started_at = time.monotonic()
  try:
    async with (
      aiohttp.ClientSession(timeout=client_timeout) as session,
      session.post(url, json=payload) as response,
    ):
      if response.status != 200:
        raise OllamaSubjectError(f"ollama returned HTTP status {response.status}")
      reply = await response.json(content_type=None)
  except (aiohttp.ClientError, TimeoutError) as error:
    raise OllamaSubjectError(f"call ollama: {error or type(error).__name__}") from error
  except ValueError as error:
    raise OllamaSubjectError(f"decode ollama response: {error}") from error
  elapsed_seconds = time.monotonic() - started_at

  if not isinstance(reply, dict):
    raise OllamaSubjectError("decode ollama response: not a JSON object")
  if error_value := reply.get("error"):
    raise OllamaSubjectError(f"ollama error: {error_value}")

  message = reply.get("message")
  raw_content = ""
  if isinstance(message, dict):
    raw_content = str(message.get("content") or message.get("thinking") or "")
  subject = clean_subject_line(raw_content)
  if not subject:
    raise OllamaSubjectError("ollama returned empty subject")
  return subject, elapsed_seconds


def _truncate_error(text: str) -> str:
  cleaned = " ".join(text.split())
  if len(cleaned) > _MAX_ERROR_LENGTH:
    return cleaned[:_MAX_ERROR_LENGTH] + "..."
  return cleaned


def format_comparison_report(
  group_name: str,
  message_count: int,
  agy_subject: str,
  agy_error: str,
  model_results: list[ModelComparisonResult],
) -> str:
  """Format agy and Ollama extracted subjects as one WhatsApp comparison message."""
  label = "message" if message_count == 1 else "messages"
  lines = [
    "*Subject extraction comparison*",
    f"Group: {group_name} ({message_count} {label})",
    "",
  ]
  if agy_subject:
    lines.append(f"• *agy*: {agy_subject}")
  else:
    reason = _truncate_error(agy_error or "empty subject")
    lines.append(f"• *agy*: (failed: {reason})")

  for result in model_results:
    if result.subject:
      lines.append(f"• *{result.model}*: {result.subject} ({result.elapsed_seconds:.1f}s)")
    else:
      reason = _truncate_error(result.error or "empty subject")
      lines.append(f"• *{result.model}*: (failed: {reason})")
  return "\n".join(lines)


async def run_subject_comparison(
  ctx: ActionContext,
  group_name: str,
  message_count: int,
  agy_subject: str,
  agy_error: str,
  prompt: str,
  images: list[str],
) -> None:
  """Run configured Ollama models sequentially and post the comparison to WhatsApp."""
  ollama_url = ctx.defaults.ollama_url
  group_jid = ctx.defaults.subject_comparison_group_jid
  account = ctx.defaults.subject_comparison_whatsapp_account or "primary"
  models = ctx.defaults.subject_comparison_ollama_models
  if not ollama_url or not group_jid or not models:
    return

  model_results: list[ModelComparisonResult] = []
  for model in models:
    try:
      subject, elapsed_seconds = await extract_subject_with_ollama(
        ollama_url, model, prompt, images
      )
      model_results.append(
        ModelComparisonResult(model=model, subject=subject, elapsed_seconds=elapsed_seconds)
      )
    except OllamaSubjectError as error:
      ctx.log.warning(
        "[Subject Comparison] Ollama model %s failed for group %s: %s",
        model,
        group_name,
        error,
      )
      model_results.append(ModelComparisonResult(model=model, error=str(error)))

  report = format_comparison_report(
    group_name, message_count, agy_subject, agy_error, model_results
  )
  try:
    await ctx.whatsapp.send_text(account, group_jid, report)
  except Exception as error:
    ctx.log.warning(
      "[Subject Comparison] Failed to send comparison report to %s: %s", group_jid, error
    )
