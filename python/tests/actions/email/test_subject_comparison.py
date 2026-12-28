"""Tests for shadow-comparing Ollama models against agy for email subject extraction."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path

from aiohttp import web

from fakes import FakeClock, FakeContext
from waypost.actions.email import EmailAction
from waypost.actions.email.config import EmailConfig
from waypost.actions.email.subject import build_agy_batch_subject_prompt
from waypost.actions.email.subject_comparison import (
  ModelComparisonResult,
  extract_subject_with_ollama,
  format_comparison_report,
  read_message_images,
  run_subject_comparison,
)
from waypost.api import (
  AgyResult,
  Defaults,
  IncomingMessage,
  MediaAttachment,
  MediaType,
  RuleInfo,
)
from waypost.config import AppConfig
from waypost.storage import SqliteStorage


def _make_message(text: str = "Trip tomorrow", *, image_path: str = "") -> IncomingMessage:
  media = MediaAttachment(path=image_path, media_type=MediaType.IMAGE) if image_path else None
  return IncomingMessage(
    id="MSG1",
    chat_jid="111@g.us",
    group_name="Class Group",
    sender_jid="972501234567@s.whatsapp.net",
    sender_name="Sarah",
    sender_phone="972501234567",
    timestamp=FakeClock()(),
    text=text,
    media=media,
  )


def test_settings_defaults_include_subject_comparison():
  settings = AppConfig.model_validate(
    {
      "subject_comparison_group_jid": " 120363434420249120@g.us ",
      "subject_comparison_whatsapp_account": " rondo_prepaid ",
      "subject_comparison_ollama_models": ["gemma4:e2b", " ", "qwen3.5:4b"],
    }
  )
  assert settings.defaults.subject_comparison_group_jid == "120363434420249120@g.us"
  assert settings.defaults.subject_comparison_whatsapp_account == "rondo_prepaid"
  assert settings.defaults.subject_comparison_ollama_models == ("gemma4:e2b", "qwen3.5:4b")


def test_prompt_can_omit_local_file_path():
  message = _make_message("See flyer", image_path="/tmp/flyer.jpg")
  agy_prompt = build_agy_batch_subject_prompt("Class Group", [message])
  ollama_prompt = build_agy_batch_subject_prompt("Class Group", [message], include_file_path=False)
  assert "Attachment File Path: /tmp/flyer.jpg" in agy_prompt
  assert "Attachment File Path" not in ollama_prompt
  assert "Attachment: Image" in ollama_prompt


def test_read_message_images(tmp_path: Path):
  image_file = tmp_path / "photo.png"
  raw_bytes = b"fake-png-bytes"
  image_file.write_bytes(raw_bytes)
  encoded = read_message_images(
    [_make_message(image_path=str(image_file)), _make_message(image_path=str(tmp_path / "missing"))]
  )
  assert encoded == [base64.b64encode(raw_bytes).decode("ascii")]


def test_format_comparison_report():
  report = format_comparison_report(
    "Class Group",
    2,
    "Trip reminder",
    "",
    [
      ModelComparisonResult(
        model="gemma4:e2b", subject="School trip tomorrow", elapsed_seconds=1.24
      ),
      ModelComparisonResult(model="qwen3.5:4b", error="timeout"),
    ],
  )
  assert "*Subject extraction comparison*" in report
  assert "Group: Class Group (2 messages)" in report
  assert "• *agy*: Trip reminder" in report
  assert "• *gemma4:e2b*: School trip tomorrow (1.2s)" in report
  assert "• *qwen3.5:4b*: (failed: timeout)" in report


async def test_extract_subject_with_ollama_calls_chat_api():
  seen_payloads: list[dict[str, object]] = []

  async def handle_chat(request: web.Request) -> web.Response:
    seen_payloads.append(await request.json())
    return web.json_response({"message": {"content": 'Subject: "Trip reminder"'}})

  application = web.Application()
  application.router.add_post("/api/chat", handle_chat)
  runner = web.AppRunner(application)
  await runner.setup()
  site = web.TCPSite(runner, "127.0.0.1", 0)
  await site.start()
  try:
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    subject, elapsed = await extract_subject_with_ollama(
      f"http://127.0.0.1:{port}", "gemma4:e2b", "Prompt text", ["abc123"]
    )
  finally:
    await runner.cleanup()

  assert subject == "Trip reminder"
  assert elapsed >= 0.0
  assert len(seen_payloads) == 1
  assert seen_payloads[0]["model"] == "gemma4:e2b"
  messages = seen_payloads[0]["messages"]
  assert isinstance(messages, list)
  assert messages[0]["images"] == ["abc123"]


async def test_run_subject_comparison_posts_report_to_group(tmp_path: Path):
  seen_models: list[str] = []

  async def handle_chat(request: web.Request) -> web.Response:
    payload = await request.json()
    model = payload["model"]
    seen_models.append(model)
    return web.json_response({"message": {"content": f"Subject from {model}"}})

  application = web.Application()
  application.router.add_post("/api/chat", handle_chat)
  runner = web.AppRunner(application)
  await runner.setup()
  site = web.TCPSite(runner, "127.0.0.1", 0)
  await site.start()
  storage = SqliteStorage(tmp_path / "app.db")
  try:
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    context = FakeContext(
      storage=storage,
      defaults=Defaults(
        ollama_url=f"http://127.0.0.1:{port}",
        subject_comparison_group_jid="120363434420249120@g.us",
        subject_comparison_whatsapp_account="rondo_prepaid",
        subject_comparison_ollama_models=("gemma4:e2b", "qwen3.5:4b"),
      ),
    )
    await run_subject_comparison(context, "Class Group", 1, "Agy subject", "", "Prompt", [])
  finally:
    storage.close()
    await runner.cleanup()

  assert seen_models == ["gemma4:e2b", "qwen3.5:4b"]
  assert len(context.whatsapp.sent) == 1
  account, group_jid, report = context.whatsapp.sent[0]
  assert account == "rondo_prepaid"
  assert group_jid == "120363434420249120@g.us"
  assert "• *agy*: Agy subject" in report
  assert "• *gemma4:e2b*: Subject from gemma4:e2b" in report
  assert "• *qwen3.5:4b*: Subject from qwen3.5:4b" in report


async def test_email_action_schedules_comparison_after_agy(tmp_path: Path):
  called = asyncio.Event()

  async def handle_chat(request: web.Request) -> web.Response:
    payload = await request.json()
    called.set()
    return web.json_response({"message": {"content": f"Ollama {payload['model']}"}})

  application = web.Application()
  application.router.add_post("/api/chat", handle_chat)
  runner = web.AppRunner(application)
  await runner.setup()
  site = web.TCPSite(runner, "127.0.0.1", 0)
  await site.start()
  storage = SqliteStorage(tmp_path / "app.db")
  try:
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    context = FakeContext(
      storage=storage,
      defaults=Defaults(
        ollama_url=f"http://127.0.0.1:{port}",
        subject_comparison_group_jid="120363434420249120@g.us",
        subject_comparison_whatsapp_account="rondo_prepaid",
        subject_comparison_ollama_models=("gemma4:e2b",),
      ),
    )
    context.agy.responses = [AgyResult("Agy winner", "c1")]
    action = EmailAction(
      EmailConfig.model_validate({"target": "group@example.com", "agy_subject": True}),
      RuleInfo("111@g.us", 1),
    )
    subject = await action.determine_subject(context, "Class Group", [_make_message()])
    assert subject == "[Class Group]: Agy winner"
    await asyncio.wait_for(called.wait(), timeout=2.0)
    await asyncio.sleep(0.05)
  finally:
    storage.close()
    await runner.cleanup()

  assert len(context.whatsapp.sent) == 1
  assert "Ollama gemma4:e2b" in context.whatsapp.sent[0][2]
