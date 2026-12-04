"""Blind condition: no participant-type information may reach a client."""
import asyncio
import json

import pytest
from conftest import FakeWS, make_cfg

from app.db import NullDB
from app.lobby import Manager
from app.protocol import build_snapshot, redirect, session_ended
from app.session import Phase

ALLOWED_KEYS = {"type", "server_now", "phase", "round", "total_rounds", "deadline", "you", "players",
                "messages", "chat_open", "my_vote", "tallies", "result",
                "id", "from", "text", "ts", "counts", "A", "B", "C",
                "decision_maker", "rule", "tied", "token", "code", "message", "reason", "worker"}
FORBIDDEN_VALUES = {"human", "ai", "AI", "Human", "bot", "agent", "persona"}


def walk(obj, path="$"):
    """Yield (json_path, value) for every leaf; fail on any dict key outside ALLOWED_KEYS."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert k in ALLOWED_KEYS, f"unexpected key {path}.{k}"
            yield from walk(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from walk(v, f"{path}[{i}]")
    else:
        yield path, obj


def assert_clean(payload, personas):
    """Fail if a payload has an unexpected key, a type word as a value, or any persona text."""
    raw = json.dumps(payload)
    for path, value in walk(payload):
        if isinstance(value, str):
            assert value not in FORBIDDEN_VALUES, f"{path} = {value!r}"
    for p in personas:
        assert p not in raw
    assert payload["type"] in {"snapshot", "welcome", "error", "session_ended", "redirect"}


@pytest.mark.parametrize("condition", ["3h", "2h1ai", "1h2ai"])
async def test_no_type_leak_in_any_phase(condition):
    """Every snapshot in every phase, built and actually sent, carries no type or persona info."""
    cfg = make_cfg(condition, chat=0.15, vote=0.15, round_result=0.05, starting=0.05)
    personas = [p.name for p in cfg.ai.personas] + [p.style for p in cfg.ai.personas]
    m = Manager(cfg, NullDB())
    sockets = []
    for _ in range(cfg.n_humans):
        session, seat, token, = m.join(None)
        ws = FakeWS()
        ws.sent.append({"type": "welcome", "token": token})
        await m.attach(session, seat, ws)
        sockets.append(ws)

    seen = set()
    # Exercise all phases, posting chat and votes along the way.
    while session.phase != Phase.RESULTS:
        for seat in session.seats:            # snapshots for AI seats too (worst case)
            assert_clean(build_snapshot(session, seat), personas)
        if session.phase == Phase.DISCUSSION:
            for seat in session.human_seats:
                session.post_message(seat, "I think B should lead")
        if session.phase == Phase.VOTING:
            for seat in session.seats:
                session.cast_vote(seat, "B")
        seen.add(session.phase)
        await asyncio.sleep(0.01)
    seen.add(session.phase)
    assert seen >= {Phase.STARTING, Phase.DISCUSSION, Phase.VOTING, Phase.ROUND_RESULT, Phase.RESULTS}

    await asyncio.sleep(0.05)
    for ws in sockets:                          # everything that actually went over the wire
        assert ws.sent
        for payload in ws.sent:
            assert_clean(payload, personas)
    m.shutdown()


async def test_waiting_snapshot_reveals_no_head_count():
    """The waiting room shows no players, label or deadline, so nobody can count who has arrived."""
    m = Manager(make_cfg("3h", min_wait=[10, 10]), NullDB())
    s, seat, _ = m.join(None)
    m.join(None)
    snap = build_snapshot(s, seat)
    assert not snap["players"] and snap["you"] is None and snap["deadline"] is None
    m.shutdown()


@pytest.mark.parametrize("reason", ["interrupted", "finished"])
def test_session_ended_message_is_clean(reason):
    """The 'cannot rejoin' message carries only its reason."""
    assert_clean(session_ended(reason), personas=[])


def test_redirect_message_is_clean():
    """A redirect names only the worker."""
    assert_clean(redirect("w2"), personas=[])
