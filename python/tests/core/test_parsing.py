"""Tests for shared parsing helpers in `waypost.parsing`."""

from __future__ import annotations

from datetime import time, timedelta

import pytest

from waypost.parsing import (
  extract_doc_id,
  parse_clock_time,
  parse_duration,
  parse_hh_mm,
  parse_time_range,
)


@pytest.mark.parametrize(
  ("raw_value", "expected"),
  [
    ("5s", timedelta(seconds=5)),
    ("1h30m", timedelta(hours=1, minutes=30)),
    ("7d", timedelta(days=7)),
    (timedelta(minutes=2), timedelta(minutes=2)),
  ],
)
def test_parse_duration(raw_value: object, expected: timedelta) -> None:
  assert parse_duration(raw_value) == expected


@pytest.mark.parametrize("raw_value", ["", "5", "abc", 42])
def test_parse_duration_invalid(raw_value: object) -> None:
  with pytest.raises(ValueError):
    parse_duration(raw_value)


@pytest.mark.parametrize(
  ("text", "expected"),
  [
    ("00:00", time(0, 0)),
    ("0:05", time(0, 5)),
    ("9:30", time(9, 30)),
    ("11:30", time(11, 30)),
    (" 23:59 ", time(23, 59)),
  ],
)
def test_parse_hh_mm_and_clock_time(text: str, expected: time) -> None:
  assert parse_hh_mm(text) == expected
  assert parse_clock_time(text) == expected


@pytest.mark.parametrize(
  "text",
  ["", "   ", "24:00", "11:60", "11:5", "009:00", "1130", "aa:bb", "11:30:00", "١٢:٣٠"],
)
def test_parse_hh_mm_and_clock_time_invalid(text: str) -> None:
  assert parse_hh_mm(text) is None
  with pytest.raises(ValueError):
    parse_clock_time(text, field_name="schedule_time")


def test_parse_clock_time_error_messages() -> None:
  with pytest.raises(ValueError, match="missing schedule_time"):
    parse_clock_time("   ", field_name="schedule_time")
  with pytest.raises(ValueError, match="invalid morning_time '25:00': expected HH:MM format"):
    parse_clock_time("25:00", field_name="morning_time")


@pytest.mark.parametrize(
  ("raw_value", "expected"),
  [
    ("13:00-13:45", (time(13, 0), time(13, 45))),
    (" 9:05 - 10:30 ", (time(9, 5), time(10, 30))),
    ("00:00-23:59", (time(0, 0), time(23, 59))),
  ],
)
def test_parse_time_range(raw_value: str, expected: tuple[time, time]) -> None:
  assert parse_time_range(raw_value) == expected


@pytest.mark.parametrize(
  "raw_value",
  [
    "",
    "13:00",
    "13:00-13:30-14:00",
    "-13:00",
    "13:00-",
    "13:00-24:00",
    "13:60-14:00",
    "13:0-14:00",
    "aa:bb-cc:dd",
    "13:00-13:00",
    "14:00-13:00",
  ],
)
def test_parse_time_range_invalid(raw_value: str) -> None:
  with pytest.raises(ValueError):
    parse_time_range(raw_value)


def test_parse_time_range_allow_equal() -> None:
  assert parse_time_range("08:00-08:00", field_name="poll_window", allow_equal=True) == (
    time(8, 0),
    time(8, 0),
  )
  with pytest.raises(
    ValueError, match="invalid poll_window '14:00-13:00': start time must not be after end time"
  ):
    parse_time_range("14:00-13:00", field_name="poll_window", allow_equal=True)


@pytest.mark.parametrize(
  ("raw_value", "expected"),
  [
    ("1abcDEF_-99", "1abcDEF_-99"),
    ("  1abcDEF_-99  ", "1abcDEF_-99"),
    ("https://docs.google.com/document/d/1abcDEF_-99/edit?tab=t.0", "1abcDEF_-99"),
    ("https://docs.google.com/document/d/1abcDEF_-99", "1abcDEF_-99"),
  ],
)
def test_extract_doc_id(raw_value: str, expected: str) -> None:
  assert extract_doc_id(raw_value) == expected
