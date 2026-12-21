"""Render a batch of WhatsApp messages as email HTML. Port of `renderBundleToHTML` and
`renderMessageBlock` in `handler.go`."""

from __future__ import annotations

import base64
from pathlib import Path

from waypost.api import (
  IncomingMessage,
  MediaType,
  escape_html,
  render_markdown_to_html,
)

_IMAGE_STYLE = "max-width: 100%; height: auto; border-radius: 4px;"
_SEPARATOR = '<hr style="border: none; border-top: 1px solid #e0e0e0; margin: 16px 0;" />'


def render_message_block(msg: IncomingMessage) -> tuple[str, str]:
  """HTML for one message and, if the media was not embedded, the path to attach instead."""
  block = render_markdown_to_html(msg.sender_display(), msg.phone_digits(), msg.display_body_text())
  media = msg.media

  image_embedded = False
  if media is not None and media.media_type == MediaType.IMAGE and media.path:
    try:
      encoded = base64.b64encode(Path(media.path).read_bytes()).decode("ascii")
    except OSError:
      encoded = None
    if encoded is not None:
      mime = escape_html(media.mime_type or "image/jpeg")
      image = (
        f'<img src="data:{mime};base64,{encoded}" style="{_IMAGE_STYLE}" alt="Attached Image" />'
      )
      block += f"<br/><br/>{image}" if msg.text.strip() else image
      image_embedded = True

  if media is not None and not media.path:
    kind = media.media_type.value
    if msg.download_error:
      reason = escape_html(msg.download_error)
      block += (
        f"<br/><br/><i>[Note: This message included a {kind} attachment, but it could not be "
        f"attached to this email: {reason}]</i>"
      )
    else:
      block += (
        f"<br/><br/><i>[Note: This message included a {kind} attachment, but the system was "
        "unable to attach it to this email.]</i>"
      )

  attachment = media.path if media is not None and media.path and not image_embedded else ""
  return block, attachment


def render_bundle_to_html(messages: list[IncomingMessage]) -> tuple[str, list[str]]:
  """HTML for the whole batch plus the media paths that must go out as attachments."""
  blocks: list[str] = []
  attachments: list[str] = []
  for msg in messages:
    block, attachment = render_message_block(msg)
    if attachment:
      attachments.append(attachment)
    blocks.append(block)
  return f"\n{_SEPARATOR}\n".join(blocks), attachments
