"""Email subject helpers. Port of `extractFirstSentence`, `buildEmailSubject`,
`cleanSubjectLine`, `selectPrimaryMessageForSubject`, `formatMessagesForSubjectPrompt` and
`buildAgyBatchSubjectPrompt` from `handler.go`."""

from __future__ import annotations

import re

from waypost.api import IncomingMessage, MediaType

_SENTENCE_SEPARATORS = (". ", "! ", "? ")
_MAX_FIRST_SENTENCE = 80
_SUBJECT_TRIM = "*\"'`#_~ "

# Go's `\s` is ASCII-only and `(?i)` is applied to the whole pattern; re.ASCII reproduces both.
_SUBJECT_PREFIX = re.compile(
  r"""^[*#_~ \t\n\f\r"'`]*(?:subject\b|נושא)[*_~ \t\n\f\r"'`]*[:\-–—][*_~ \t\n\f\r"'`]*[ \t\n\f\r]*""",
  re.IGNORECASE | re.ASCII,
)


def extract_first_sentence(text: str) -> str:
  clean = text.strip()
  if not clean:
    return "New Message"

  first_line = clean.split("\n")[0].strip()
  for separator in _SENTENCE_SEPARATORS:
    index = first_line.find(separator)
    if index != -1:
      first_line = first_line[: index + 1]
      break

  first_line = first_line.strip()
  # Go measures bytes first, then truncates by runes.
  if len(first_line.encode()) > _MAX_FIRST_SENTENCE and len(first_line) > _MAX_FIRST_SENTENCE:
    first_line = first_line[:77] + "..."
  return first_line


def build_email_subject(
  group_name: str,
  text: str,
  media_type: MediaType | None,
  file_name: str,
  *,
  no_prefix: bool = False,
  prefix: str = "",
) -> str:
  first_sentence = extract_first_sentence(text)
  if not text.strip():
    if file_name:
      first_sentence = f"Attached Document ({file_name})"
    elif media_type is not None:
      first_sentence = f"Attached {media_type.value.title()}"
  if no_prefix:
    return first_sentence
  chosen_prefix = prefix.strip() or group_name
  return f"[{chosen_prefix}]: {first_sentence}"


def clean_subject_line(raw: str) -> str:
  """Reduce an agy reply to a bare one-line subject (drop "Subject:" labels, quotes, markdown)."""
  text = raw.strip()
  text = text.split("\n")[0].strip()
  text = text.strip(_SUBJECT_TRIM).strip()
  while (match := _SUBJECT_PREFIX.match(text)) is not None:
    text = text[match.end() :].strip()
    text = text.strip(_SUBJECT_TRIM).strip()
  return text


def select_primary_message_for_subject(messages: list[IncomingMessage]) -> IncomingMessage | None:
  """The message whose text best names the batch: longest text (by UTF-8 bytes), else one with
  a file name, else one with media, else the first."""
  if not messages:
    return None
  best: IncomingMessage | None = None
  best_length = 0
  for msg in messages:
    length = len(msg.text.strip().encode())
    if length > best_length:
      best, best_length = msg, length
  if best is not None:
    return best
  for msg in messages:
    if msg.media is not None and msg.media.file_name:
      return msg
  for msg in messages:
    if msg.media is not None:
      return msg
  return messages[0]


def build_combined_batch_text(messages: list[IncomingMessage]) -> str:
  if not messages:
    return ""
  if len(messages) == 1:
    return messages[0].text
  lines: list[str] = []
  for msg in messages:
    sender = msg.sender_display()
    text = msg.text.strip()
    media = msg.media
    if text:
      lines.append(f"{sender}: {text}" if sender not in ("", "Unknown") else text)
    elif media is not None and media.file_name:
      lines.append(f"(Attached: {media.file_name})")
    elif media is not None:
      lines.append(f"(Attached {media.media_type.value})")
  return "\n".join(lines)


def _attachment_lines(msg: IncomingMessage, *, include_file_path: bool = True) -> list[str]:
  """`Attachment:` lines shared by the single- and multi-message prompt formats."""
  media = msg.media
  if media is None:
    return []
  lines: list[str] = []
  label = media.media_type.value.title()
  if media.file_name:
    lines.append(f"Attachment: {label} document ({media.file_name})")
  else:
    lines.append(f"Attachment: {label}")
  if include_file_path and media.path and media.media_type != MediaType.VIDEO:
    lines.append(f"Attachment File Path: {media.path} (use view_file tool to inspect if needed)")
  return lines


def format_messages_for_subject_prompt(
  messages: list[IncomingMessage], *, include_file_path: bool = True
) -> str:
  if len(messages) == 1:
    msg = messages[0]
    media_information = "".join(
      f"\n{line}" for line in _attachment_lines(msg, include_file_path=include_file_path)
    )
    return (
      f"Sender: {msg.sender_with_contact_info()}{media_information}\n"
      f'Message Text:\n"""\n{msg.text.strip()}\n"""'
    )

  out = ["Messages in Batch:\n---"]
  for index, msg in enumerate(messages, start=1):
    out.append(f"\n[Message {index}]\n")
    out.append(f"Sender: {msg.sender_with_contact_info()}\n")
    for line in _attachment_lines(msg, include_file_path=include_file_path):
      out.append(f"{line}\n")
    text = msg.text.strip()
    out.append(f"Text: {text}\n" if text else "Text: (none)\n")
  out.append("\n---")
  return "".join(out)


def build_agy_batch_subject_prompt(
  group_name: str, messages: list[IncomingMessage], *, include_file_path: bool = True
) -> str:
  if not messages:
    return ""
  batch_notice = ""
  if len(messages) > 1:
    batch_notice = (
      "\n- Often an image or document is sent first and then followed immediately by a caption "
      "or explanation in a subsequent message; consider them together as a cohesive update."
    )
  content = format_messages_for_subject_prompt(messages, include_file_path=include_file_path)
  return f"""You are an email subject line generator. Extract a concise, informative subject line for an email forwarding the WhatsApp message below.

Instructions:
1. Summarize the main topic or purpose of the message into a single concise email subject line.{batch_notice}
2. Keep the subject short and informative (ideally 3 to 8 words).
3. Output the subject in the same language as the message (e.g. Hebrew if the message is in Hebrew, English if in English).
4. Do NOT include the group name or any prefix in brackets.
5. Do NOT include quotes, bullet points, markdown, or any introductory phrases like "Subject:".
6. Output ONLY the plain subject text on a single line.

Group Name: {group_name}

{content}"""
