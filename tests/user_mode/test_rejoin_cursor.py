"""Rejoining a room must never replay its history.

2026-12-23: a hub redeploy answered 404 (every room poll stopped), and the host's
DNS resolver restarted in the same second the rooms were rediscovered. All 20
baseline lookups failed, the cursor fell back to 0, and the agent answered months
of old messages, instructions included.
"""

import asyncio
import time

import httpx
import pytest

import user.adapter as adapter_mod
from user.adapter import _FatalRoomError
from .test_adapter import _make_adapter

CHAT = "/ocs/v2.php/apps/spreed/api/v1/chat/tok1"


class Hub:
    """A one-room Talk server: serves history, can be told to fail."""

    def __init__(self, ids, age=0.0):
        now = time.time()
        self.messages = [{"id": i, "timestamp": now - age, "message": f"m{i}"} for i in ids]
        self.failures = []          # exceptions or status codes for the next requests
        self.future_cursors = []    # lastKnownMessageId of every long poll
        self.on_idle = None

    def __call__(self, request):
        assert request.url.path == CHAT
        if self.failures:
            failure = self.failures.pop(0)
            if isinstance(failure, int):
                return httpx.Response(failure)
            raise failure
        params = request.url.params
        if params["lookIntoFuture"] == "0":
            rows = sorted(self.messages, key=lambda m: -m["id"])[: int(params["limit"])]
        else:
            cursor = int(params["lastKnownMessageId"])
            self.future_cursors.append(cursor)
            rows = [m for m in self.messages if m["id"] > cursor][: int(params["limit"])]
        if not rows:
            if self.on_idle:
                self.on_idle()
            return httpx.Response(304)
        return httpx.Response(200, headers={"X-Chat-Last-Given": str(rows[-1]["id"])},
                              json={"ocs": {"data": rows}})


@pytest.fixture
def rig(monkeypatch):
    slept = []
    real_sleep = asyncio.sleep

    async def fast_sleep(delay, *a):
        slept.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(adapter_mod.asyncio, "sleep", fast_sleep)

    def build(hub):
        adapter = _make_adapter()
        adapter._running = True
        adapter._http_client = httpx.AsyncClient(
            base_url="https://skhub.example", transport=httpx.MockTransport(hub))
        adapter.got = []

        async def on_message(token, message):
            adapter.got.append(message["id"])

        adapter._on_message = on_message

        def stop():
            adapter._running = False

        hub.on_idle = stop
        return adapter

    build.slept = slept
    return build


def _poll(adapter, **kw):
    asyncio.run(asyncio.wait_for(adapter._poll_room("tok1", **kw), 5))


def test_failed_baseline_is_retried_and_never_replays_history(rig):
    hub = Hub(range(1, 301))
    hub.failures = [httpx.ConnectError("[Errno -3] Temporary failure in name resolution"), 502, 503]
    adapter = rig(hub)
    _poll(adapter)
    assert adapter.got == []
    assert hub.future_cursors == [300]
    assert rig.slept == adapter_mod.RECONNECT_BACKOFF[1:4]


def test_rejoin_after_404_resumes_where_the_room_left_off(rig):
    hub = Hub(range(1, 11))
    adapter = rig(hub)
    _poll(adapter)
    assert adapter.got == []

    adapter._running = True
    hub.failures = [404]            # the redeploy: this poll stops for good
    _poll(adapter)
    now = time.time()
    hub.messages += [{"id": i, "timestamp": now, "message": "sent while down"} for i in (11, 12)]
    adapter._running = True
    _poll(adapter)                  # rediscovered: only what was missed
    assert adapter.got == [11, 12]
    assert 0 not in hub.future_cursors


def test_404_during_baseline_stops_the_poll_for_rediscovery(rig):
    hub = Hub(range(1, 11))
    hub.failures = [404]
    adapter = rig(hub)
    _poll(adapter)
    assert adapter._running and hub.future_cursors == [] and adapter.got == []


def test_empty_room_still_starts_from_the_beginning(rig):
    hub = Hub([])
    adapter = rig(hub)
    idle = {"n": 0}

    def on_idle():
        idle["n"] += 1
        if idle["n"] == 2:          # baseline 304, then the first empty poll
            hub.messages.append({"id": 5, "timestamp": time.time(), "message": "first"})
        elif idle["n"] > 2:
            adapter._running = False

    hub.on_idle = on_idle
    _poll(adapter)
    assert adapter.got == [5]


def test_baseline_without_header_uses_newest_id_not_zero(rig):
    adapter = rig(Hub([]))
    adapter._http_client = httpx.AsyncClient(
        base_url="https://skhub.example",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ocs": {"data": [{"id": 42}]}})))
    assert asyncio.run(adapter._baseline_last_given("tok1")) == 42


def test_messages_past_the_age_limit_are_dropped_but_the_cursor_moves_on(rig):
    hub = Hub([1, 2, 3], age=adapter_mod.DEFAULT_MAX_MESSAGE_AGE_HOURS * 3600 + 60)
    hub.messages.append({"id": 4, "timestamp": time.time(), "message": "new"})
    adapter = rig(hub)
    assert asyncio.run(adapter._long_poll_once("tok1", 0)) == 4
    assert adapter.got == [4]


def test_age_limit_can_be_turned_off(rig, monkeypatch):
    monkeypatch.setenv(adapter_mod.MAX_MESSAGE_AGE_ENV, "0")
    hub = Hub([1], age=90 * 86400)
    adapter = rig(hub)
    asyncio.run(adapter._long_poll_once("tok1", 0))
    assert adapter.got == [1]


def test_long_poll_404_is_still_fatal(rig):
    hub = Hub([1])
    hub.failures = [404]
    with pytest.raises(_FatalRoomError):
        asyncio.run(rig(hub)._long_poll_once("tok1", 1))
