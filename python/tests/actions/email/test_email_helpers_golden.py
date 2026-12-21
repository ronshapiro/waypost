"""Golden tests for the email action's pure helpers.

Ports the subject/render parts of `handler_test.go`; fixtures come from `golden_handler_test.go`.
"""

import pytest

from golden_support import load, localize, names, to_incoming
from waypost.actions.email.render import render_bundle_to_html
from waypost.actions.email.subject import (
  build_agy_batch_subject_prompt,
  build_combined_batch_text,
  build_email_subject,
  clean_subject_line,
  extract_first_sentence,
  format_messages_for_subject_prompt,
  select_primary_message_for_subject,
)
from waypost.api import MediaType

SUBJECTS = load("email_subjects")
MESSAGES = load("messages")


@pytest.mark.parametrize("case", SUBJECTS, ids=names(SUBJECTS))
def test_subject_golden(case):
  inp, want = case["input"], case["output"]
  kind = case["name"].rsplit("_", 1)[0]
  if kind == "first_sentence":
    assert extract_first_sentence(inp) == want
  elif kind == "build_subject":
    media_type = MediaType(inp["media_type"]) if inp["media_type"] else None
    options = {}
    if inp["has_action"]:
      options = {"no_prefix": inp["no_prefix"], "prefix": inp["prefix"]}
    # Without an action the Go code uses the group name as prefix and never skips it.
    assert (
      build_email_subject(inp["group"], inp["text"], media_type, inp["file_name"], **options)
      == want
    )
  else:
    assert kind == "clean_subject"
    assert clean_subject_line(inp) == want


@pytest.mark.parametrize("case", MESSAGES, ids=names(MESSAGES))
def test_message_helpers_golden(case):
  messages = [to_incoming(m) for m in case["input"]]
  want = case["output"]

  for msg, expected in zip(messages, want["per_message"], strict=True):
    assert msg.sender_display() == expected["sender_display"]
    assert msg.sender_with_contact_info() == expected["sender_with_contact_info"]
    assert msg.phone_digits() == expected["phone_digits"]
    assert msg.display_body_text() == expected["display_body_text"]

  primary = select_primary_message_for_subject(messages)
  assert primary is not None and primary.id == want["primary_id"]
  assert build_combined_batch_text(messages) == want["combined_text"]
  assert format_messages_for_subject_prompt(messages) == localize(want["subject_prompt_body"])
  assert build_agy_batch_subject_prompt("כיתה ב2 / Class", messages) == localize(
    want["agy_subject_prompt"]
  )

  bundle, attachments = render_bundle_to_html(messages)
  assert bundle == localize(want["bundle_html"])
  assert attachments == [localize(a) for a in want["bundle_attachments"] or []]
