"""Tests verifying that test safeguards actively block unauthorized gog and calendar calls."""

import asyncio
import subprocess

import pytest


async def test_guard_blocks_asyncio_exec_for_gog_binary():
  with pytest.raises(RuntimeError, match="Invocation of real 'gog' binary is forbidden"):
    await asyncio.create_subprocess_exec("gog", "version")


async def test_guard_blocks_asyncio_exec_for_full_path_gog_binary():
  with pytest.raises(RuntimeError, match="Invocation of real 'gog' binary is forbidden"):
    await asyncio.create_subprocess_exec("/opt/homebrew/bin/gog", "version")


async def test_guard_blocks_asyncio_exec_for_calendar_command():
  with pytest.raises(RuntimeError, match="Subprocess execution with 'calendar' is forbidden"):
    await asyncio.create_subprocess_exec("some-tool", "calendar", "events")


def test_guard_blocks_subprocess_popen_for_gog_binary():
  with pytest.raises(RuntimeError, match="Invocation of real 'gog' binary is forbidden"):
    subprocess.Popen(["gog", "version"])


def test_guard_blocks_subprocess_popen_for_calendar_command():
  with pytest.raises(RuntimeError, match="Subprocess execution with 'calendar' is forbidden"):
    subprocess.Popen(["some-tool", "calendar", "events"])
