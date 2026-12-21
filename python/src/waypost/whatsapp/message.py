"""Extract text, media and quote info from a waE2E message. Port of `pkg/message/message.go`.

Works on the protobuf `Message` that neonize delivers in `MessageEv.Message`. Field names are
the lowerCamel names of the Python protobuf classes, and "is set" checks use `HasField`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import ContextInfo, Message

from waypost.api import MediaType

# Wrapper messages whose `.message` holds the real payload, in the order Go checks them.
_WRAPPERS = (
  "ephemeralMessage",
  "viewOnceMessage",
  "viewOnceMessageV2",
  "viewOnceMessageV2Extension",
  "documentWithCaptionMessage",
  "editedMessage",
  "deviceSentMessage",
  "botForwardedMessage",
  "botInvokeMessage",
  "botTaskMessage",
  "groupMentionedMessage",
)

# Messages that can carry a ContextInfo (the quote), in the order Go checks them.
_CONTEXT_CARRIERS = (
  "extendedTextMessage",
  "imageMessage",
  "videoMessage",
  "audioMessage",
  "documentMessage",
  "ptvMessage",
  "stickerMessage",
  "locationMessage",
  "contactMessage",
)


@dataclass
class ExtractedMessage:
  """What `extract` pulls out of a raw waE2E message.

  Not `api.MessagePreview` or `api.IncomingMessage`: those are the plugin-facing views and may
  not hold protobufs. This is the core-internal step before them, and it still carries the
  undownloaded media proto (`media_msg`), the MIME type and quote info the router needs.
  """

  text: str = ""
  media_msg: Any = None  # the sub-message to hand to `download_any` (re-wrapped by the caller)
  media_kind: str = ""  # the Message field name holding `media_msg`, e.g. "imageMessage"
  media_type: MediaType | None = None
  mime_type: str = ""
  file_name: str = ""
  has_media: bool = False
  quoted_message_id: str = ""
  quoted_sender: str = ""
  quoted_text: str = ""


@dataclass(frozen=True)
class ExtractedReaction:
  """Target message ID and emoji extracted from a `ReactionMessage`."""

  target_message_id: str
  emoji: str


def extract_reaction(raw: Message | None) -> ExtractedReaction | None:
  """Return reaction details when `raw` unwraps to a `ReactionMessage`, else None."""
  message = unwrap(raw)
  if message is None or not message.HasField("reactionMessage"):
    return None
  reaction = message.reactionMessage
  target_id = reaction.key.ID if reaction.HasField("key") else ""
  if not target_id:
    return None
  return ExtractedReaction(target_message_id=target_id, emoji=reaction.text)


def unwrap(msg: Message | None) -> Message | None:
  """Peel ephemeral / view-once / edited / ... envelopes off a message."""
  if msg is None:
    return None
  for wrapper in _WRAPPERS:
    if msg.HasField(wrapper):  # pyright: ignore[reportAttributeAccessIssue]
      inner = getattr(msg, wrapper)
      if inner.HasField("message"):
        return unwrap(inner.message)
  return msg


def extract_context_info(msg: Message | None) -> ContextInfo | None:
  msg = unwrap(msg)
  if msg is None:
    return None
  for carrier in _CONTEXT_CARRIERS:
    if msg.HasField(carrier):  # pyright: ignore[reportAttributeAccessIssue]
      inner = getattr(msg, carrier)
      if inner.HasField("contextInfo"):
        return inner.contextInfo
  return None


def _set_media(res: ExtractedMessage, kind: str, media: Any, media_type: MediaType) -> None:
  res.has_media = True
  res.media_msg = media
  res.media_kind = kind
  res.media_type = media_type
  res.mime_type = media.mimetype


def _document_media_type(mime_type: str) -> MediaType:
  if mime_type.startswith("image/"):
    return MediaType.IMAGE
  if mime_type.startswith("video/"):
    return MediaType.VIDEO
  if mime_type.startswith("audio/"):
    return MediaType.AUDIO
  return MediaType.DOCUMENT


def _quoted_text(quoted: Message) -> str:
  inner = unwrap(quoted)
  if inner is None:
    return ""
  if inner.conversation:
    return inner.conversation
  if inner.HasField("extendedTextMessage") and inner.extendedTextMessage.text:
    return inner.extendedTextMessage.text
  if inner.HasField("imageMessage") and inner.imageMessage.caption:
    return inner.imageMessage.caption
  if inner.HasField("videoMessage") and inner.videoMessage.caption:
    return inner.videoMessage.caption
  if inner.HasField("documentMessage"):
    return inner.documentMessage.caption or inner.documentMessage.title
  return ""


def extract(raw: Message | None) -> ExtractedMessage:
  """Extract text and downloadable media from `MessageEv.Message`."""
  res = ExtractedMessage()
  msg = unwrap(raw)
  if msg is None:
    return res

  if msg.conversation:
    res.text = msg.conversation
  if msg.HasField("extendedTextMessage") and msg.extendedTextMessage.text:
    res.text = msg.extendedTextMessage.text

  if msg.HasField("imageMessage"):
    image = msg.imageMessage
    _set_media(res, "imageMessage", image, MediaType.IMAGE)
    res.mime_type = res.mime_type or "image/jpeg"
    if not res.text and image.caption:
      res.text = image.caption

  # A push-to-talk video (ptv) is treated like a video; a real video wins over it.
  for kind in ("videoMessage", "ptvMessage"):
    if msg.HasField(kind):  # pyright: ignore[reportAttributeAccessIssue]
      video = getattr(msg, kind)
      _set_media(res, kind, video, MediaType.VIDEO)
      res.mime_type = res.mime_type or "video/mp4"
      if not res.text and video.caption:
        res.text = video.caption
      break

  if msg.HasField("audioMessage"):
    audio = msg.audioMessage
    _set_media(res, "audioMessage", audio, MediaType.VOICE if audio.PTT else MediaType.AUDIO)
    res.mime_type = res.mime_type or "audio/ogg"

  if msg.HasField("documentMessage"):
    doc = msg.documentMessage
    _set_media(res, "documentMessage", doc, _document_media_type(doc.mimetype))
    res.file_name = doc.fileName
    if not res.text:
      res.text = doc.caption or doc.title

  if msg.HasField("templateMessage") and msg.templateMessage.HasField("hydratedTemplate"):
    hydrated = msg.templateMessage.hydratedTemplate
    if not res.text and hydrated.hydratedContentText:
      res.text = hydrated.hydratedContentText
    if not res.has_media:
      if hydrated.HasField("imageMessage"):
        _set_media(res, "imageMessage", hydrated.imageMessage, MediaType.IMAGE)
      elif hydrated.HasField("videoMessage"):
        _set_media(res, "videoMessage", hydrated.videoMessage, MediaType.VIDEO)
      elif hydrated.HasField("documentMessage"):
        doc = hydrated.documentMessage
        _set_media(res, "documentMessage", doc, MediaType.DOCUMENT)
        res.file_name = doc.fileName

  context = extract_context_info(msg)
  if context is not None:
    res.quoted_message_id = context.stanzaID
    res.quoted_sender = context.participant
    if context.HasField("quotedMessage"):
      res.quoted_text = _quoted_text(context.quotedMessage)

  return res


def extract_summary(raw: Message | None) -> str:
  """One-line human-readable summary, for logs and the inspector CLI."""
  if raw is None:
    return "[Media/Other Message]"
  extracted = extract(raw)
  media_type = extracted.media_type
  name = extracted.file_name or "File"
  if extracted.text:
    if extracted.has_media:
      if media_type == MediaType.IMAGE:
        return f"[Image: {extracted.text}]"
      if media_type == MediaType.VIDEO:
        return f"[Video: {extracted.text}]"
      if media_type == MediaType.DOCUMENT:
        return f"[Document ({name}): {extracted.text}]"
    return extracted.text
  if extracted.has_media:
    if media_type == MediaType.IMAGE:
      return "[Image]"
    if media_type == MediaType.VIDEO:
      return "[Video]"
    if media_type == MediaType.VOICE:
      return "[Voice Message]"
    if media_type == MediaType.AUDIO:
      return "[Audio Message]"
    if media_type == MediaType.DOCUMENT:
      return f"[Document: {name}]"
  return "[Media/Other Message]"


# (substring tests, extension), checked in order like the Go switch.
_MIME_EXTENSIONS: tuple[tuple[tuple[str, ...], str], ...] = (
  (("jpeg", "jpg"), ".jpg"),
  (("png",), ".png"),
  (("webp",), ".webp"),
  (("gif",), ".gif"),
  (("heic",), ".heic"),
  (("mp4",), ".mp4"),
  (("3gpp", "3gp"), ".3gp"),
  (("quicktime", "mov"), ".mov"),
  (("webm",), ".webm"),
  (("ogg", "opus"), ".ogg"),
  (("mp3", "mpeg"), ".mp3"),
  (("m4a", "aac"), ".m4a"),
  (("wav",), ".wav"),
  (("pdf",), ".pdf"),
  (("wordprocessingml", "docx"), ".docx"),
  (("msword", "doc"), ".doc"),
  (("spreadsheetml", "xlsx"), ".xlsx"),
  (("ms-excel", "xls"), ".xls"),
  (("presentationml", "pptx"), ".pptx"),
  (("ms-powerpoint", "ppt"), ".ppt"),
  (("plain", "text"), ".txt"),
)

_DEFAULT_EXTENSIONS = {
  MediaType.IMAGE: ".jpg",
  MediaType.VIDEO: ".mp4",
  MediaType.AUDIO: ".ogg",
  MediaType.VOICE: ".ogg",
  MediaType.DOCUMENT: ".pdf",
}


def extension(media_type: MediaType | None, mime: str, file_name: str) -> str:
  """File extension (with dot) from the file name, else the MIME type, else the media type."""
  if file_name:
    index = file_name.rfind(".")
    if index != -1 and index < len(file_name) - 1:
      ext = file_name[index:].lower()
      if len(ext.encode()) <= 6 and not any(ch in ext for ch in " /\\"):
        return ext

  mime = mime.strip().lower()
  for needles, ext in _MIME_EXTENSIONS:
    if any(needle in mime for needle in needles):
      return ext
  return _DEFAULT_EXTENSIONS.get(media_type, ".bin") if media_type else ".bin"
