"""WhatsAppService: retries, and the wrong-thread safety net (plan §4.4)."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from fakes import FakeBackend, RecordingAlerts
from waypost.api import WrongThreadError
from waypost.whatsapp.account import AccountClient
from waypost.whatsapp.accounts import AccountRegistry
from waypost.whatsapp.backend import SendResult, WhatsAppSendError
from waypost.whatsapp.sender import WhatsAppService

GROUP = "120363@g.us"


async def make_service(backend: FakeBackend | None = None) -> tuple[WhatsAppService, FakeBackend]:
  backend = backend or FakeBackend(connected=True)
  accounts = AccountRegistry()
  account = AccountClient("Primary", backend)
  account.attach(backend.listener)
  accounts.register("Primary", account)
  return WhatsAppService(accounts, asyncio.get_running_loop(), retry_delay=timedelta(0)), backend


async def test_send_on_the_loop_works():
  service, backend = await make_service()
  await service.send_text(None, GROUP, "hello")
  assert backend.sent == [(GROUP, "hello")]


async def test_send_uses_the_named_account_case_insensitively():
  service, backend = await make_service()
  await service.send_text("PRIMARY", GROUP, "hi")
  assert backend.sent == [(GROUP, "hi")]


async def test_unknown_account_fails():
  service, _ = await make_service()
  with pytest.raises(WhatsAppSendError, match="not found"):
    await service.send_text("nobody", GROUP, "hi")


async def test_send_from_a_worker_thread_raises_wrong_thread_error():
  service, backend = await make_service()

  def send_from_thread() -> None:
    service.send_text(None, GROUP, "nope")  # not even awaited: must fail at call time

  with pytest.raises(WrongThreadError, match="section 4.4"):
    await asyncio.to_thread(send_from_thread)
  assert backend.sent == []


async def test_send_text_from_thread_delivers():
  service, backend = await make_service()
  await asyncio.to_thread(
    service.send_text_from_thread, None, GROUP, "from thread", timedelta(seconds=5)
  )
  assert backend.sent == [(GROUP, "from thread")]


async def test_send_text_from_thread_on_the_loop_raises():
  service, _ = await make_service()
  with pytest.raises(WrongThreadError, match="deadlock"):
    service.send_text_from_thread(None, GROUP, "x")


async def test_retries_then_succeeds():
  service, backend = await make_service(FakeBackend(connected=True, send_errors=["boom", "boom"]))
  await service.send_text(None, GROUP, "eventually")
  assert backend.sent == [(GROUP, "eventually")]


async def test_gives_up_after_three_attempts():
  service, backend = await make_service(
    FakeBackend(connected=True, send_errors=["e1", "e2", "e3", "e4"])
  )
  with pytest.raises(WhatsAppSendError, match="after 3 attempts: e3"):
    await service.send_text(None, GROUP, "never")
  assert backend.sent == []


async def test_reconnects_before_sending_when_disconnected():
  service, backend = await make_service(FakeBackend(connected=False))
  await service.send_text(None, GROUP, "after reconnect")
  assert backend.connect_calls == 1
  assert backend.sent == [(GROUP, "after reconnect")]


async def test_fails_when_the_account_cannot_connect():
  backend = FakeBackend(connected=False, connect_error=OSError("offline"))
  service, _ = await make_service(backend)
  with pytest.raises(WhatsAppSendError, match="not connected"):
    await service.send_text(None, GROUP, "x")


async def test_wrong_thread_errors_are_also_reported_as_alerts():
  service, _ = await make_service()
  alerts = RecordingAlerts()
  service._alerts = alerts  # pyright: ignore[reportPrivateUsage]

  with pytest.raises(WrongThreadError):
    await asyncio.to_thread(service.send_text, None, GROUP, "x")
  with pytest.raises(WrongThreadError):
    service.send_text_from_thread(None, GROUP, "x")

  assert [(r[0], r[1], r[2]) for r in alerts.reports] == [
    ("error", "WrongThread", "send_text"),
    ("error", "WrongThread", "send_text_from_thread"),
  ]


async def test_send_text_from_thread_cancels_future_on_timeout():
  backend = FakeBackend(connected=True)
  cancelled_event = asyncio.Event()

  async def slow_send_text(target_jid: str, message_text: str) -> SendResult:
    try:
      await asyncio.sleep(10)
    except asyncio.CancelledError:
      cancelled_event.set()
      raise
    return SendResult()

  backend.send_text = slow_send_text  # pyright: ignore[reportAttributeAccessIssue]
  service, _ = await make_service(backend)

  with pytest.raises(TimeoutError):
    await asyncio.to_thread(
      service.send_text_from_thread, None, GROUP, "slow", timedelta(seconds=0.05)
    )

  await asyncio.wait_for(cancelled_event.wait(), timeout=1.0)
  assert cancelled_event.is_set()


async def test_mark_read_accepts_single_or_multiple_ids_and_skips_empty():
  service, backend = await make_service()
  recorded_sent: list[tuple[object, ...]] = []

  async def on_sent(*args: object) -> None:
    recorded_sent.append(args)

  service._on_sent = on_sent  # pyright: ignore[reportPrivateUsage]
  timestamp = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)

  await service.mark_read(None, GROUP, "msg-1", "111@s.whatsapp.net", timestamp=timestamp)
  await service.mark_read(None, GROUP, ["msg-2", " ", "msg-3"], "111@s.whatsapp.net")
  await service.mark_read(None, GROUP, ["", "  "], "111@s.whatsapp.net")

  assert backend.read_receipts == [
    (GROUP, ("msg-1",), "111@s.whatsapp.net", timestamp),
    (GROUP, ("msg-2", "msg-3"), "111@s.whatsapp.net", None),
  ]
  assert recorded_sent == []


async def test_mark_read_and_mark_chat_read_retry_and_enforce_loop_thread():
  service, backend = await make_service(FakeBackend(connected=True, send_errors=["transient"]))
  await service.mark_read(None, GROUP, "msg-1", "111@s.whatsapp.net")
  assert backend.read_receipts == [(GROUP, ("msg-1",), "111@s.whatsapp.net", None)]

  backend.send_errors.append("transient-chat")
  timestamp = datetime(2026, 3, 1, 13, 0, tzinfo=UTC)
  await service.mark_chat_read(
    None,
    GROUP,
    last_message_timestamp=timestamp,
    last_message_id="msg-9",
    last_message_sender_jid="111@s.whatsapp.net",
  )
  assert backend.read_chats == [(GROUP, timestamp, "msg-9", "111@s.whatsapp.net", False)]

  with pytest.raises(WrongThreadError, match="mark_read"):
    await asyncio.to_thread(service.mark_read, None, GROUP, "msg-2", "111@s.whatsapp.net")
  with pytest.raises(WrongThreadError, match="mark_chat_read"):
    await asyncio.to_thread(service.mark_chat_read, None, GROUP)


@pytest.mark.parametrize(
  ("method_name", "arguments"),
  [
    ("send_text", (None, GROUP, "hi")),
    ("send_image", (None, GROUP, b"img")),
    ("send_video", (None, GROUP, b"vid")),
    ("send_audio", (None, GROUP, b"aud")),
    ("send_document", (None, GROUP, b"doc")),
    ("send_reaction", (None, GROUP, "msg-1", "111@s.whatsapp.net", "👍")),
    ("mark_read", (None, GROUP, "msg-1", "111@s.whatsapp.net")),
    ("mark_chat_read", (None, GROUP)),
  ],
)
async def test_all_loop_bound_methods_fail_synchronously_off_loop_and_alert(
  method_name: str, arguments: tuple[object, ...]
):
  service, _ = await make_service()
  alerts = RecordingAlerts()
  service._alerts = alerts  # pyright: ignore[reportPrivateUsage]
  method = getattr(service, method_name)

  with pytest.raises(WrongThreadError, match=method_name):
    await asyncio.to_thread(method, *arguments)

  assert [(level, source, context) for level, source, context, _ in alerts.reports] == [
    ("error", "WrongThread", method_name)
  ]


async def test_media_sends_record_sent_text_and_reactions_do_not():
  service, backend = await make_service()
  recorded_sent: list[tuple[object, ...]] = []

  async def on_sent(account: object, jid: str, text: str, result: SendResult) -> None:
    recorded_sent.append((account, jid, text, result.message_id))

  service._on_sent = on_sent  # pyright: ignore[reportPrivateUsage]

  await service.send_image(None, GROUP, b"img")
  await service.send_video(None, GROUP, b"vid", caption="clip")
  await service.send_audio(None, GROUP, b"aud", ptt=True)
  await service.send_document(None, GROUP, b"doc", file_name="notes.pdf")
  await service.send_reaction(None, GROUP, "msg-1", "111@s.whatsapp.net", "✅")

  assert backend.sent == [
    (GROUP, "[image]"),
    (GROUP, "clip"),
    (GROUP, "[voice]"),
    (GROUP, "notes.pdf"),
    (GROUP, "[reaction:msg-1:111@s.whatsapp.net:✅]"),
  ]
  assert [(jid, text) for _, jid, text, _ in recorded_sent] == [
    (GROUP, "[image]"),
    (GROUP, "clip"),
    (GROUP, "[voice]"),
    (GROUP, "notes.pdf"),
  ]
