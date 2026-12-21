"""Ports the email dispatch tests of handler_test.go (`TestDetermine*EmailSubject*`,
`TestHandleMessage_*` threading, burst and fallback cases) to the `email` action."""

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import pytest
from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message

from fakes import FakeBackend, FakeClock, FakeContext, RecordingAlerts
from waypost.actions.email import EmailAction
from waypost.actions.email.config import EmailConfig
from waypost.api import (
  Action,
  AgyError,
  AgyResult,
  Defaults,
  GmailSendResult,
  IncomingMessage,
  MediaAttachment,
  MediaType,
  RuleInfo,
)
from waypost.config import Rule
from waypost.routing import MessageRouter
from waypost.storage import SqliteStorage
from waypost.tasks import TaskTracker
from waypost.whatsapp.backend import RawMessage
from waypost.whatsapp.contacts import ContactResolver

CHAT = "111@g.us"
OTHER_CHAT = "222@g.us"
SENDER = "972501234567@s.whatsapp.net"
TARGET = "group@example.com"


@pytest.fixture
async def ctx(tmp_path: Path) -> AsyncIterator[FakeContext]:
  storage = SqliteStorage(tmp_path / "app.db")
  yield FakeContext(storage=storage, defaults=Defaults(idle_window=timedelta(minutes=15)))
  storage.close()


def make_action(**options: object) -> EmailAction:
  config = EmailConfig.model_validate({"target": TARGET, **options})
  return EmailAction(config, RuleInfo(CHAT, 1))


def message(
  text: str,
  message_id: str = "MSG1",
  *,
  chat: str = CHAT,
  media: MediaAttachment | None = None,
  download_error: str | None = None,
  quoted: str | None = None,
  ctx: FakeContext | None = None,
) -> IncomingMessage:
  clock = ctx.now if ctx is not None else FakeClock()
  return IncomingMessage(
    id=message_id, chat_jid=chat, group_name="Class Group", sender_jid=SENDER,
    sender_name="Sarah", sender_phone="972501234567", timestamp=clock(), text=text,
    media=media, download_error=download_error, quoted_message_id=quoted,
  )  # fmt: skip


def gog_calls(ctx: FakeContext, name: str) -> list[tuple[object, ...]]:
  return [arguments for called, arguments in ctx.gog.calls if called == name]


# --- subjects ------------------------------------------------------------------------------


async def test_subject_fallback_when_agy_disabled(ctx: FakeContext):
  subject = await make_action().determine_subject(ctx, "Class Group", [message("Trip tomorrow")])
  assert subject == "[Class Group]: Trip tomorrow"
  assert ctx.agy.prompts == []


async def test_subject_agy_success(ctx: FakeContext):
  ctx.agy.responses = [AgyResult('Subject: "Trip details"', "c1")]
  subject = await make_action(agy_subject=True).determine_subject(
    ctx, "Class Group", [message("Long text about the trip")]
  )
  assert subject == "[Class Group]: Trip details"
  assert ctx.agy.runs == [("Subject Extraction", "Class Group", 240, "medium")]


async def test_subject_agy_success_no_prefix(ctx: FakeContext):
  ctx.agy.responses = [AgyResult("Trip details", "c1")]
  subject = await make_action(agy_subject=True, no_prefix=True).determine_subject(
    ctx, "Class Group", [message("Long text")]
  )
  assert subject == "Trip details"


@pytest.mark.parametrize("no_prefix", [False, True])
async def test_subject_agy_failure_falls_back_and_warns(ctx: FakeContext, no_prefix: bool):
  ctx.agy.responses = [AgyError("agy exploded")]
  subject = await make_action(agy_subject=True, no_prefix=no_prefix).determine_subject(
    ctx, "Class Group", [message("Trip tomorrow. Bring water.")]
  )
  assert subject == ("Trip tomorrow." if no_prefix else "[Class Group]: Trip tomorrow.")
  assert ctx.alerts.reports == [
    (
      "warning",
      "Antigravity",
      "Class Group",
      "agy subject extraction failed: agy exploded. Falling back to default subject.",
    )
  ]


async def test_subject_agy_empty_reply_falls_back(ctx: FakeContext):
  ctx.agy.responses = [AgyResult('  "" ', "c1")]
  subject = await make_action(agy_subject=True).determine_subject(
    ctx, "Class Group", [message("Hello")]
  )
  assert subject == "[Class Group]: Hello"
  assert "agy returned empty subject" in ctx.alerts.reports[0][3]


async def test_subject_long_agy_error_is_truncated_in_the_alert(ctx: FakeContext):
  ctx.agy.responses = [AgyError("x" * 600)]
  await make_action(agy_subject=True).determine_subject(ctx, "G", [message("Hello")])
  assert "x" * 500 + "..." in ctx.alerts.reports[0][3]
  assert "x" * 501 not in ctx.alerts.reports[0][3]


async def test_video_only_batch_skips_agy(ctx: FakeContext):
  video = MediaAttachment("", MediaType.VIDEO, "video/mp4")
  subject = await make_action(agy_subject=True).determine_subject(
    ctx, "Class Group", [message("", media=video)]
  )
  assert ctx.agy.prompts == []
  assert subject == "[Class Group]: Attached Video"


async def test_batch_subject_uses_caption_with_image(ctx: FakeContext, tmp_path: Path):
  image = MediaAttachment(str(tmp_path / "a.jpg"), MediaType.IMAGE, "image/jpeg")
  batch = [message("", "M1", media=image), message("Field trip photos", "M2")]
  subject = await make_action().determine_subject(ctx, "Class Group", batch)
  assert subject == "[Class Group]: Field trip photos"


async def test_burst_subject_uses_longest_substantive_text(ctx: FakeContext):
  batch = [message("ok", "M1"), message("The real announcement is here", "M2"), message("thx")]
  subject = await make_action(prefix="Custom").determine_subject(ctx, "Class Group", batch)
  assert subject == "[Custom]: The real announcement is here"


# --- sending and threading -----------------------------------------------------------------


async def test_new_thread_is_sent_with_account_and_bcc(ctx: FakeContext):
  action = make_action(bcc="copy@example.com", google_account="me@example.com")
  await action.handle(ctx, [message("Hello there")])
  [send] = gog_calls(ctx, "gmail_send")
  account, to, subject, html_body, attachments, bcc = send
  assert (account, to, subject, attachments, bcc) == (
    "me@example.com",
    TARGET,
    "[Class Group]: Hello there",
    (),
    "copy@example.com",
  )
  assert "Hello there" in str(html_body)


async def test_burst_bundling_sends_one_email(ctx: FakeContext):
  await make_action().handle(ctx, [message("one", "M1"), message("two", "M2")])
  [send] = gog_calls(ctx, "gmail_send")
  html_body = str(send[3])
  assert "one" in html_body and "two" in html_body
  assert "<hr" in html_body


async def test_thread_continuation_by_idle_window(ctx: FakeContext):
  action = make_action()
  await action.handle(ctx, [message("Initial topic", "M1")])
  ctx.now.advance(timedelta(minutes=5))
  ctx.gog.send_result = GmailSendResult("reply-id", "fake-thread-id")
  await action.handle(ctx, [message("Follow-up", "M2", ctx=ctx)])
  [reply] = gog_calls(ctx, "gmail_reply")
  assert reply[1] == "fake-message-id"  # parent message id
  assert len(gog_calls(ctx, "gmail_send")) == 1

  # A third message replies to the newest message in the thread.
  ctx.now.advance(timedelta(minutes=5))
  await action.handle(ctx, [message("More", "M3", ctx=ctx)])
  assert gog_calls(ctx, "gmail_reply")[1][1] == "reply-id"


async def test_thread_idle_window_expired_starts_new_thread(ctx: FakeContext):
  action = make_action()
  await action.handle(ctx, [message("Initial topic", "M1")])
  ctx.now.advance(timedelta(minutes=16))
  await action.handle(ctx, [message("Much later", "M2", ctx=ctx)])
  assert len(gog_calls(ctx, "gmail_send")) == 2
  assert gog_calls(ctx, "gmail_reply") == []


async def test_thread_revival_by_quote_after_idle_expiration(ctx: FakeContext):
  action = make_action()
  await action.handle(ctx, [message("Initial topic", "M1")])
  ctx.now.advance(timedelta(hours=3))
  await action.handle(ctx, [message("Replying to the old one", "M2", quoted="M1", ctx=ctx)])
  [reply] = gog_calls(ctx, "gmail_reply")
  assert reply[1] == "fake-message-id"


async def test_persistence_across_restarts(tmp_path: Path):
  first_storage = SqliteStorage(tmp_path / "app.db")
  first = FakeContext(storage=first_storage)
  await make_action().handle(first, [message("Initial", "M1")])
  first_storage.close()

  second_storage = SqliteStorage(tmp_path / "app.db")
  second = FakeContext(storage=second_storage)
  second.now.advance(timedelta(days=1))
  await make_action().handle(second, [message("Quoted later", "M2", quoted="M1", ctx=second)])
  second_storage.close()
  assert len(gog_calls(second, "gmail_reply")) == 1


async def test_chat_isolation(ctx: FakeContext):
  action = make_action()
  await action.handle(ctx, [message("In chat one", "M1")])
  await action.handle(ctx, [message("In chat two", "M2", chat=OTHER_CHAT)])
  assert len(gog_calls(ctx, "gmail_send")) == 2
  assert gog_calls(ctx, "gmail_reply") == []


async def test_reply_failure_falls_back_to_a_new_thread(ctx: FakeContext):
  action = make_action()
  await action.handle(ctx, [message("Initial topic", "M1")])

  ctx.gog.reply_fail_with = "404: Gmail message not found"
  ctx.gog.send_result = GmailSendResult("second-id", "second-thread")
  await action.handle(ctx, [message("Follow-up that should fall back", "M2", ctx=ctx)])

  sends = gog_calls(ctx, "gmail_send")
  assert len(sends) == 2
  assert sends[1][2] == "[Class Group]: Follow-up that should fall back"
  assert ctx.alerts.reports == []

  # The new thread is now the active one.
  ctx.gog.reply_fail_with = None
  await action.handle(ctx, [message("Third", "M3", ctx=ctx)])
  assert gog_calls(ctx, "gmail_reply")[-1][1] == "second-id"


async def test_send_failure_reports_an_error(ctx: FakeContext):
  ctx.gog.fail_with = "gmail down"
  await make_action().handle(ctx, [message("Hello")])
  assert ctx.alerts.reports == [
    ("error", "Email", "Class Group", f"Failed to send email to {TARGET}: gmail down")
  ]


async def test_concurrent_batches_share_one_thread(ctx: FakeContext):
  action = make_action()
  await asyncio.gather(
    action.handle(ctx, [message("first", "M1")]), action.handle(ctx, [message("second", "M2")])
  )
  assert len(gog_calls(ctx, "gmail_send")) == 1
  assert len(gog_calls(ctx, "gmail_reply")) == 1


# --- media ---------------------------------------------------------------------------------


async def test_image_is_inlined_and_document_attached(ctx: FakeContext, tmp_path: Path):
  image_path = tmp_path / "photo.png"
  image_path.write_bytes(b"\x89PNG")
  document_path = tmp_path / "notes.pdf"
  document_path.write_bytes(b"%PDF")
  batch = [
    message("", "M1", media=MediaAttachment(str(image_path), MediaType.IMAGE, "image/png")),
    message(
      "",
      "M2",
      media=MediaAttachment(str(document_path), MediaType.DOCUMENT, "application/pdf", "n.pdf"),
    ),
  ]
  await make_action().handle(ctx, batch)
  [send] = gog_calls(ctx, "gmail_send")
  assert 'src="data:image/png;base64,iVBORw==' in str(send[3])
  assert send[4] == (str(document_path),)
  assert send[2] == "[Class Group]: Attached Document (n.pdf)"


async def test_failed_download_adds_a_notice(ctx: FakeContext):
  voice = MediaAttachment("", MediaType.VOICE, "audio/ogg")
  await make_action().handle(ctx, [message("", media=voice, download_error="timeout")])
  [send] = gog_calls(ctx, "gmail_send")
  assert "included a voice attachment, but it could not be attached" in str(send[3])
  assert "timeout" in str(send[3])
  assert send[4] == ()


async def test_trim_cache_removes_old_threads(ctx: FakeContext):
  action = make_action()
  await action.handle(ctx, [message("Old", "M1")])
  ctx.now.advance(timedelta(days=31))
  assert await action.trim_cache(ctx) == 1
  await action.handle(ctx, [message("Quoted", "M2", quoted="M1", ctx=ctx)])
  assert gog_calls(ctx, "gmail_reply") == []
  assert len(gog_calls(ctx, "gmail_send")) == 2


def test_email_needs_all_media():
  action = make_action()
  assert all(action.needs_media(media_type) for media_type in MediaType)


# --- through the router (TestHandleMessage_MixedBurstWithDocuments) -------------------------


async def test_router_burst_with_image_becomes_one_email_and_temp_files_are_removed(
  ctx: FakeContext,
):
  first, second = make_action(), make_action(target="other@example.com")
  backend = FakeBackend(connected=True, group_names={CHAT: "Class Group"}, media_bytes=b"\x89PNG")
  tracker = TaskTracker()
  router = MessageRouter(
    rules=[Rule(CHAT, RuleInfo(CHAT, 1), list[Action]([first, second]))],
    backend=backend,
    contacts=ContactResolver(backend),
    context_for=lambda action: ctx,
    alerts=RecordingAlerts(),
    tracker=tracker,
    buffer_window=timedelta(seconds=0.03),
    clock=ctx.now,
  )
  image = Message()
  image.imageMessage.mimetype = "image/png"
  for message_id, content in (("IMG", image), ("TXT", Message(conversation="Look at this"))):
    await router.handle_message(
      RawMessage(
        id=message_id,
        chat_jid=CHAT,
        sender_jid=SENDER,
        sender_alt_jid="",
        push_name="Sarah",
        timestamp=ctx.now(),
        is_group=True,
        content=content,
      )  # fmt: skip
    )
  await asyncio.sleep(0.15)
  await tracker.wait(2)

  sends = gog_calls(ctx, "gmail_send")
  assert sorted(str(send[1]) for send in sends) == ["group@example.com", "other@example.com"]
  for send in sends:
    assert send[2] == "[Class Group]: Look at this"
    assert "data:image/png;base64," in str(send[3])
