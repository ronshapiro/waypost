"""Golden tests for `waypost.alerts` and the agy token report.

Ports the formatting parts of `alert_batcher_test.go` and `handler_test.go`; fixtures come from
`golden_alerts_test.go` and `golden_handler_test.go`.
"""

from datetime import datetime, timedelta

import pytest

from golden_support import load, names
from waypost.alerts import (
  AlertEvent,
  format_alert_email,
  format_alert_whatsapp,
  format_reconnection_alert,
)
from waypost.services.agy_output import AgyOutput, AgyUsage, format_token_report

ALERTS = load("alerts")
RECONNECTION = load("reconnection_alerts")
TOKEN_REPORTS = load("token_reports")


@pytest.mark.parametrize("case", ALERTS, ids=names(ALERTS))
def test_alert_formatting_golden(case):
  events = [
    AlertEvent(
      datetime.fromisoformat(e["timestamp"]), e["level"], e["source"], e["context"], e["message"]
    )
    for e in case["input"] or []
  ]
  subject, body = format_alert_email(events)
  assert subject == case["output"]["email_subject"]
  assert body == case["output"]["email_body"]
  assert format_alert_whatsapp(events) == case["output"]["whatsapp"]


@pytest.mark.parametrize("case", RECONNECTION, ids=names(RECONNECTION))
def test_reconnection_alert_golden(case):
  inp = case["input"]
  subject, message = format_reconnection_alert(
    inp["account"], timedelta(seconds=inp["seconds"]), inp["error"] or None
  )
  assert subject == case["output"]["subject"]
  assert message == case["output"]["message"]


@pytest.mark.parametrize("case", TOKEN_REPORTS, ids=names(TOKEN_REPORTS))
def test_token_report_golden(case):
  inp = case["input"]
  raw = inp["output"]
  output = None
  if raw is not None:
    output = AgyOutput(
      conversation_id=raw["conversation_id"],
      status=raw["status"],
      response=raw["response"],
      duration_seconds=raw["duration_seconds"],
      num_turns=raw["num_turns"],
      usage=AgyUsage(**raw["usage"]),
    )
  assert (
    format_token_report(inp["task"], inp["group"], output, inp["run_error"] or None)
    == case["output"]
  )
