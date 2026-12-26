"""Nothing goes missing without a word: backlog, opening message, recap and talk_room_history."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
from test_adapter import ROOM_TYPE_GROUP, _make_adapter, _run, _talk_message  # noqa: E402
import tools as ct  # noqa: E402
import user.adapter as ua  # noqa: E402

ROOM, THREAD = "team1234", "500"
ME = {"mention-user1": {"type": "user", "id": "hermes-bot", "name": "Ann"}}


def _room(root="Moderator: Topic", history=()):
    a = _make_adapter(room_modes=f"{ROOM}=mention", allowed_users="owner,Moderator,Bea,Cal",
                      agent_users="Bea,Cal")
    a._room_meta[ROOM] = {"type": ROOM_TYPE_GROUP, "displayName": "Team"}
    a._threads_enabled = True
    info = {"title": "T", "root": root, "actor": {"id": "Moderator", "type": "users"}, "closed": False}

    async def thread_info(*_a, **_k):
        return info

    async def thread_history(*_a, **_k):
        return list(history)
    a._thread_info, a._thread_history = thread_info, thread_history
    return a


def _say(a, mid, who, text, params=None, at=1000, thread=THREAD):
    m = _talk_message(mid, who, text, params=params)
    m["timestamp"] = at
    if thread:
        m.update(isThread=True, threadId=int(thread), threadTitle="T")
    _run(a._on_message(ROOM, m))


def _call(a, mid, **k):
    _say(a, mid, "Moderator", "{mention-user1} your turn", ME, **k)
    return a.handled_events[-1].text


def test_a_heavy_round_arrives_whole():
    a = _room()
    posts = [f"{who} " + "x" * 7000 + f" LAST QUESTION {i}?" for i, who in enumerate(("Bea", "Cal", "owner"))]
    for i, p in enumerate(posts):
        _say(a, 501 + i, p.split()[0], p)
    text = _call(a, 510)
    assert all(p in text for p in posts) and "NOT shown" not in text


def test_what_does_not_fit_is_counted_and_reset():
    a = _room()
    for i in range(6):
        _say(a, 501 + i, "Bea", f"post{i} " + "x" * 9000)
    text = _call(a, 510)
    assert "[3 earlier message(s) since your last reply did not fit and are NOT shown" in text
    assert "thread_id 500" in text and "post2 " not in text and "post3 " in text and "post5 " in text
    _say(a, 511, "Cal", "short")
    assert "NOT shown" not in _call(a, 512)


def test_message_count_cap_is_counted_too():
    a = _room()
    for i in range(45):
        _say(a, 501 + i, "Bea", f"n{i}.")
    assert "[5 earlier message(s)" in _call(a, 600)


def test_counts_do_not_mix_between_thread_and_main():
    a = _room()
    for i in range(6):
        _say(a, 501 + i, "Bea", "x" * 9000)
    _say(a, 520, "Bea", "main line", thread=None)
    assert "NOT shown" not in _call(a, 521, thread=None)
    assert "NOT shown" in _call(a, 522)


def test_one_huge_message_is_never_thrown_away():
    a = _room()
    _say(a, 501, "Bea", "y" * ua.CONTEXT_MAX_CHARS + "END")
    assert "END" in _call(a, 510)


def test_long_opening_message_is_whole():
    root = "Moderator: " + "t" * 5000 + " THE END"
    text = _call(_room(root=root), 510)
    assert root in text and "cut here" not in text


@pytest.mark.parametrize("body,partial", [("short", False), ("z" * 700, True)])
def test_recap_says_when_it_is_shortened(body, partial):
    line = ua._clip(body, ua.THREAD_RESUME_LINE_CHARS)
    text = _call(_room(history=[(1000.0, f"- Bea: {line}")]), 510, at=1000 + 7 * 3600)
    assert "Thread so far" in text and ("shortened" in text) == partial and ("100 more characters" in text) == partial


# ---- talk_room_history
def _history(monkeypatch, data):
    monkeypatch.setattr(ct, "_this_room", lambda: (ROOM, None))

    def request(method, path, params=None, json_body=None):
        before = params.get("lastKnownMessageId") or 10 ** 9
        page = sorted((m for m in data if m["id"] < before), key=lambda m: -m["id"])[:params["limit"]]
        return (200, page) if page else (304, None)
    monkeypatch.setattr(ct, "_request", request)

    def pages(**args):
        out = []
        while True:
            r = json.loads(ct.talk_room_history(args))
            assert "error" not in r, r
            out.append(r)
            if "older_before_id" not in r:
                return out
            args["before_id"] = r["older_before_id"]
    return pages


def _msg(i, text, system=""):
    return {"id": i, "actorDisplayName": "A", "message": text, "messageType": "system" if system else "comment",
            "systemMessage": system, "timestamp": i}


def test_history_is_whole_and_paging_misses_nothing(monkeypatch):
    data = [_msg(i, "w" * (300 * (i % 40)) + f" END{i}") for i in range(1, 121)]
    pages = _history(monkeypatch, data)(limit=100)
    got = [m["text"] for p in reversed(pages) for m in p["messages"]]
    assert got == [d["message"].strip() for d in data]
    assert pages[0]["left_out"] > 0 and "before_id" in pages[0]["note"]
    assert all(sum(len(m["text"]) for m in p["messages"]) <= ct.HISTORY_MAX_CHARS for p in pages)


def test_history_one_message_over_the_budget_is_whole(monkeypatch):
    big = "b" * (ct.HISTORY_MAX_CHARS + 5)
    pages = _history(monkeypatch, [_msg(1, "first"), _msg(2, big)])()
    assert [m["text"] for p in pages for m in p["messages"]] == [big, "first"]


def test_history_pages_past_a_block_of_reactions(monkeypatch):
    data = [_msg(1, "real")] + [_msg(i, "👍", system="reaction") for i in range(2, 60)]
    pages = _history(monkeypatch, data)(limit=20)
    assert [m["text"] for p in pages for m in p["messages"]] == ["real"]
