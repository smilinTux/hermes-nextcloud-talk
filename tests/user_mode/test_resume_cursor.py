"""Read cursors survive a restart: messages posted while the gateway was down are
handled when it comes back, instead of being skipped by the newest-message baseline."""

import asyncio
import json
import secrets
import time

from unittest.mock import AsyncMock, MagicMock

import user.cursorstate as cursorstate
from gateway.config import PlatformConfig
from user.adapter import (
    DEFAULT_RESUME_MAX_AGE,
    RESUME_MAX_AGE_ENV,
    NextcloudTalkUserAdapter,
)


def _make_adapter(**extra):
    # A throwaway credential generated per run: these tests never reach a server,
    # and no password-like literal ends up in the source.
    return NextcloudTalkUserAdapter(PlatformConfig(extra={
        "server_url": "https://cloud.example.com",
        "username": "hermes-bot",
        "app_password": secrets.token_hex(8),
        **extra,
    }))


def _run_poll(adapter, token, polls):
    """Run ``_poll_room`` until ``polls`` (cursor -> next cursor) are used up.

    Returns the cursors ``_long_poll_once`` was called with and how often the
    newest-message baseline was read.
    """
    seen = []
    baseline = AsyncMock(return_value=500)

    async def long_poll_once(tok, last_given):
        seen.append(last_given)
        if last_given not in polls:
            adapter._running = False
            return last_given
        return polls[last_given]

    adapter._baseline_last_given = baseline
    adapter._long_poll_once = long_poll_once
    adapter._running = True
    asyncio.run(adapter._poll_room(token))
    return seen, baseline.await_count


def test_first_start_uses_baseline_and_saves_cursor():
    adapter = _make_adapter()
    seen, baselines = _run_poll(adapter, "room1", {500: 503})
    assert baselines == 1
    assert seen[0] == 500
    saved = cursorstate.load(adapter._cursor_state_path())
    assert saved["room1"][0] == 503


def test_restart_resumes_from_saved_cursor_not_newest_message():
    first = _make_adapter()
    _run_poll(first, "room1", {500: 503})

    # "Restart": a fresh adapter; meanwhile the room moved on to 510.
    second = _make_adapter()
    seen, baselines = _run_poll(second, "room1", {503: 510})
    assert baselines == 0                  # newest-message baseline not used
    assert seen[0] == 503                  # messages 504..510 are fetched
    assert cursorstate.load(second._cursor_state_path())["room1"][0] == 510


def test_stale_cursor_falls_back_to_baseline():
    adapter = _make_adapter()
    path = adapter._cursor_state_path()
    old = time.time() - DEFAULT_RESUME_MAX_AGE - 60
    cursorstate.save(path, {"room1": (42, old + 1)})
    # save() keeps entries younger than KEEP_SECONDS; rewrite the age directly
    data = json.loads(path.read_text())
    data["rooms"]["room1"]["at"] = old
    path.write_text(json.dumps(data))

    seen, baselines = _run_poll(_make_adapter(), "room1", {})
    assert baselines == 1
    assert seen[0] == 500


def test_resume_can_be_turned_off(monkeypatch):
    monkeypatch.setenv(RESUME_MAX_AGE_ENV, "0")
    first = _make_adapter()
    _run_poll(first, "room1", {500: 503})
    assert not first._cursor_state_path().exists()

    seen, baselines = _run_poll(_make_adapter(), "room1", {})
    assert baselines == 1 and seen[0] == 500


def test_unreadable_state_file_never_blocks_start():
    adapter = _make_adapter()
    path = adapter._cursor_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json")
    seen, baselines = _run_poll(adapter, "room1", {})
    assert baselines == 1 and seen[0] == 500


def test_join_catchup_still_wins_over_saved_cursor():
    """A room joined while running keeps the existing catch-up path."""
    first = _make_adapter()
    _run_poll(first, "room1", {500: 503})

    adapter = _make_adapter()
    adapter._catchup_cursor = AsyncMock(return_value=777)
    adapter._baseline_last_given = AsyncMock(return_value=999)
    seen = []

    async def long_poll_once(tok, last_given):
        seen.append(last_given)
        adapter._running = False
        return last_given

    adapter._long_poll_once = long_poll_once
    adapter._running = True
    asyncio.run(adapter._poll_room("room1", catchup_since=123.0))
    assert seen == [777]


def test_cursor_file_is_per_account():
    a = cursorstate.state_path("https://cloud.example.com", "hermes-bot")
    b = cursorstate.state_path("https://cloud.example.com/", "Hermes-Bot")
    c = cursorstate.state_path("https://cloud.example.com", "other")
    assert a == b and a != c
