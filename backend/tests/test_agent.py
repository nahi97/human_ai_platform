"""AI agent: pacing caps, no repeated lines, LLM failure fallbacks, ping-pong guard, scripted agent."""
import asyncio
import time

import pytest
from conftest import make_cfg

from app.ai import agent as agent_mod
from app.ai.agent import make_agent_factory
from app.ai.dedupe import is_duplicate
from app.ai.llm import ChatDecision, VoteDecision
from app.ai.scripted import Scripted
from app.db import NullDB
from app.session import Phase, Session


@pytest.fixture(autouse=True)
def fast_agents(monkeypatch):
    """Shrink the agent's timing constants so a full session runs in about a second."""
    monkeypatch.setattr(agent_mod, "IDLE_TICK", (0.05, 0.1))
    monkeypatch.setattr(agent_mod, "END_MARGIN", 0.1)
    monkeypatch.setattr(agent_mod, "MIN_LLM_BUDGET", 0.05)
    monkeypatch.setattr(agent_mod, "TYPING_RESERVE", 0.1)
    monkeypatch.setattr(agent_mod, "LONG_SILENCE", 0.3)


def fast_cfg(condition="1h2ai", chat=1.5, vote=0.6):
    """Config with short phases and fast AI pacing (still at most 3 messages per round)."""
    cfg = make_cfg(condition, chat=chat, vote=vote)
    p = cfg.ai.pacing
    p.first_msg, p.stagger, p.reaction = (0.0, 0.05), (0.05, 0.1), (0.0, 0.05)
    p.typing_cps, p.min_gap, p.max_msgs_per_round = (500, 800), 0.1, 3
    cfg.ai.llm_timeout_cap = 0.5
    return cfg


async def run_session(cfg, llm=None):
    """Fill the human seats, run the session with real AI agents to RESULTS, and return it."""
    s = Session(cfg, NullDB(), lambda _s: None, agent_factory=make_agent_factory(llm))
    for i, seat in enumerate(s.human_seats):
        s.occupy(seat, f"t{i}")
    await asyncio.wait_for(_until(s, Phase.RESULTS), 20)
    return s


async def _until(s, phase):
    """Poll until the session reaches `phase`."""
    while s.phase != phase:
        await asyncio.sleep(0.01)


def ai_labels(s):
    """Labels of the session's AI seats."""
    return {seat.label for seat in s.seats if seat.is_ai}


async def test_scripted_agents_chat_vote_and_respect_caps():
    """Without an LLM, AI seats still chat (max 3 lines per round) and vote every round."""
    s = await run_session(fast_cfg())
    ai = ai_labels(s)
    ai_msgs = [m for m in s.messages if m["from"] in ai]
    assert ai_msgs, "AI seats should say something"
    for lab in ai:
        for r in (1, 2):
            assert sum(1 for m in ai_msgs if m["from"] == lab and m["round"] == r) <= 3
    for r in (1, 2):
        assert ai <= set(s.votes[r]), "every AI seat votes every round"


async def test_ai_never_repeats_a_long_line():
    """No message in a full session duplicates an earlier one."""
    s = await run_session(fast_cfg())
    texts = [m["text"] for m in s.messages]
    for i, t in enumerate(texts):
        assert not is_duplicate(t, texts[:i])


class TimeoutLLM:
    """Mimics LLM._call: returns (None, meta) when the budget runs out. Budget is the last arg."""

    async def chat(self, *a):
        """Use up the whole budget, then report a timeout."""
        await asyncio.sleep(a[-1])
        return None, {"outcome": "timeout", "latency_ms": int(a[-1] * 1000)}

    async def vote(self, *a):
        """Use up the whole budget, then report a timeout."""
        await asyncio.sleep(a[-1])
        return None, {"outcome": "timeout", "latency_ms": int(a[-1] * 1000)}


class HangingLLM:
    """Ignores its budget entirely (agent-level guard must cut it off)."""

    async def chat(self, *_a):
        """Hang far beyond any budget."""
        await asyncio.sleep(60)

    async def vote(self, *_a):
        """Hang far beyond any budget."""
        await asyncio.sleep(60)


class RaisingLLM:
    """An LLM layer that crashes (the agent must catch it and fall back)."""

    async def chat(self, *_a):
        """Raise instead of returning a decision."""
        raise RuntimeError("boom")

    async def vote(self, *_a):
        """Raise instead of returning a decision."""
        raise RuntimeError("boom")


@pytest.mark.parametrize("llm", [TimeoutLLM(), HangingLLM(), RaisingLLM()], ids=["timeout", "hang", "raise"])
async def test_llm_failure_falls_back_and_never_costs_a_vote(llm):
    """Timeout, hang or crash: AI seats still talk (scripted) and vote every round (heuristic)."""
    s = await run_session(fast_cfg(chat=2.0, vote=1.0), llm=llm)
    ai = ai_labels(s)
    assert any(m["from"] in ai for m in s.messages), "scripted fallback should still talk"
    for r in (1, 2):
        assert ai <= set(s.votes[r])


class EchoLLM:
    """Returns a line that duplicates the chat, and invalid-but-parsed votes are impossible (Literal)."""

    async def chat(self, _me, _style, messages, *_a, **_k):
        """Repeat the first chat line (or a fixed opener)."""
        text = messages[0]["text"] if messages else "hello everyone, who wants to be the decision maker?"
        return ChatDecision(speak=True, message=text), {"outcome": "ok", "latency_ms": 5}

    async def vote(self, me, *_a, **_k):
        """Always vote for itself."""
        return VoteDecision(vote=me, reason="I volunteered"), {"outcome": "ok", "latency_ms": 5}


async def test_duplicate_llm_line_is_replaced():
    """An LLM line that repeats the chat is replaced (or dropped); a valid LLM vote is used as is."""
    s = await run_session(fast_cfg(), llm=EchoLLM())
    texts = [m["text"] for m in s.messages]
    for i, t in enumerate(texts):
        assert not is_duplicate(t, texts[:i])
    for r in (1, 2):
        for lab in ai_labels(s):
            assert s.votes[r][lab]["target"] == lab   # LLM vote used when valid


async def test_ping_pong_guard():
    """One AI opens an empty chat; after two AI lines in a row both wait for a human; the cap holds."""
    cfg = fast_cfg()
    s = Session(cfg, NullDB(), lambda _s: None, agent_factory=make_agent_factory(None))
    s.occupy(s.human_seats[0], "t")
    await asyncio.wait_for(_until(s, Phase.DISCUSSION), 2)
    a1, a2 = [x for x in s.seats if x.is_ai]
    now = time.time()
    s.messages[:] = [{"id": "1", "round": 1, "from": a1.label, "text": "x", "ts": now},
                     {"id": "2", "round": 1, "from": a2.label, "text": "y", "ts": now}]
    first, second = (s.agents[x.label] for x in sorted((a1, a2), key=lambda x: s.agents[x.label].index))
    saved = list(s.messages)
    s.messages[:] = []
    assert first.should_consider(0) is True and second.should_consider(0) is False  # one opener only
    s.messages[:] = saved
    agent = s.agents[a1.label]
    agent.last_sent = 0
    assert agent.should_consider(0) is False        # two AI lines in a row -> wait for a human
    s.messages.append({"id": "3", "round": 1, "from": s.human_seats[0].label, "text": "z", "ts": now})
    assert agent.should_consider(0) is True
    assert agent.should_consider(3) is False        # per-round cap
    s.stop()


def test_scripted_reacts_to_mentions_and_uses_labels():
    """The scripted agent replies when mentioned, and its heuristic vote picks the volunteer."""
    sc = Scripted("B")
    msg = sc.message([{"from": "A", "text": "I think Player B should do it", "round": 1}], ["A", "C"])
    assert msg
    vote, reason = sc.vote([{"from": "A", "text": "I'd go with C", "round": 1},
                            {"from": "C", "text": "happy to do it", "round": 1}], ["A", "B", "C"])
    assert vote == "C" and reason.startswith("heuristic")


def test_dedupe():
    """Near-identical long lines are duplicates; short lines and different sentences are not."""
    assert is_duplicate("I think Player A should be the decision maker!",
                        ["i think player a should be the decision maker"])
    assert not is_duplicate("ok", ["ok"])                      # short lines may repeat
    assert not is_duplicate("I'd pick Player C because they asked good questions", ["I'd pick Player A"])
