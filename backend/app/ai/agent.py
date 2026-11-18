"""AI participant. Posts through the same Session.post_message / cast_vote path as humans,
with human-like timing: reaction delay (LLM latency counts towards it) + typing delay.

Guards: per-round message cap, min gap between own messages, staggered start for the
2nd AI seat, no AI-to-AI ping-pong, no repeated lines, LLM failures -> scripted/heuristic.
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Optional

from ..session import Phase, Seat, Session
from ..voting import LABELS
from .dedupe import is_duplicate
from .llm import LLM
from .scripted import Scripted

log = logging.getLogger("agent")

MIN_LLM_BUDGET = 1.0   # below this, don't bother calling the LLM
TYPING_RESERVE = 3.0   # chat LLM budget leaves this much phase time for "typing"
END_MARGIN = 1.0       # never finish typing in the last second of a phase
IDLE_TICK = (6, 10)    # re-check the chat this often when nothing happens
LONG_SILENCE = 20      # after this much silence the ping-pong guard relaxes


class AIAgent:  # pylint: disable=too-many-instance-attributes  # session refs + pacing state, all needed
    """Controls one AI seat: decides when to speak, what to say and whom to vote for.

    Args:
        session: the session this seat belongs to.
        seat: the AI seat (its label is set when the session starts).
        llm: LLM backend, or None to use only the scripted agent.
        index: 0 or 1 among the session's AI seats; seat 1 starts and reacts later (stagger).
        rng: random source (injectable for tests).
    """

    def __init__(self, session: Session, seat: Seat, llm: Optional[LLM], index: int,
                 rng: Optional[random.Random] = None):
        self.s = session
        self.seat = seat
        self.llm = llm
        self.index = index            # 0 or 1 among AI seats (for staggering)
        self.rng = rng or random.Random()
        self.p = session.cfg.ai.pacing
        self.scripted = Scripted(seat.label, self.rng)
        self.last_sent = 0.0

    # ---------------------------------------------------------------- helpers
    @property
    def me(self) -> str:
        """This seat's label."""
        return self.seat.label

    def remaining(self) -> float:
        """Seconds left in the current phase."""
        return (self.s.deadline or 0) - time.time()

    def is_ai_label(self, label: str) -> bool:
        """True if `label` belongs to an AI seat (server-side only, used by the ping-pong guard)."""
        seat = self.s.seat_by_label(label)
        return bool(seat and seat.is_ai)

    def others(self) -> list[str]:
        """The other two labels."""
        return [l for l in LABELS if l != self.me]

    def should_consider(self, sent: int) -> bool:  # pylint: disable=too-many-return-statements  # guard chain
        """Whether to think about speaking now, given `sent` messages so far this round.

        No if: the per-round cap is reached, the min gap since our last message hasn't passed,
        we spoke last, or the last two lines were both from AI seats (wait for a human or a long
        silence). Only AI seat 0 may open an empty chat.
        """
        msgs = self.s.messages
        if sent >= self.p.max_msgs_per_round:
            return False
        if time.time() - self.last_sent < self.p.min_gap:
            return False
        if not msgs:
            return self.index == 0   # only one AI seat may open an empty chat
        last = msgs[-1]
        silence = time.time() - last["ts"]
        if last["from"] == self.me:
            return False   # wait for someone else
        # Anti ping-pong: two AI messages in a row -> wait for a human (or a long silence).
        if len(msgs) >= 2 and self.is_ai_label(msgs[-1]["from"]) and self.is_ai_label(msgs[-2]["from"]):
            return silence >= LONG_SILENCE
        return True

    async def guarded_llm(self, coro, budget: float):
        """Defense in depth: whatever the LLM layer does, return within budget and never raise."""
        try:
            return await asyncio.wait_for(coro, timeout=budget + 0.25)
        except asyncio.TimeoutError:
            return None, {"outcome": "agent_timeout", "latency_ms": int(budget * 1000)}
        except Exception as e:  # pylint: disable=broad-exception-caught  # any LLM failure -> fallback
            log.exception("LLM layer raised")
            return None, {"outcome": f"agent_error:{type(e).__name__}"}

    async def wait_for_activity(self, seen: int, timeout: float) -> None:
        """Wait until a new message arrives (the chat had `seen` messages) or `timeout` passes."""
        if len(self.s.messages) != seen:
            return
        try:
            async with self.s.new_message:
                await asyncio.wait_for(self.s.new_message.wait(), timeout=max(0.05, timeout))
        except asyncio.TimeoutError:
            pass

    # ------------------------------------------------------------- discussion
    async def discuss(self, round_no: int) -> None:
        """Chat loop for one DISCUSSION phase: wait a human-like start delay, then react to new
        messages or idle ticks until the phase ends (the session cancels this task)."""
        start_delay = self.rng.uniform(*self.p.first_msg)
        if self.index > 0:
            start_delay += self.rng.uniform(*self.p.stagger)
        await asyncio.sleep(min(start_delay, max(0.0, self.remaining() - END_MARGIN)))

        sent = 0
        while self.s.phase == Phase.DISCUSSION and self.s.round == round_no:
            if self.should_consider(sent):
                if await self.try_speak(round_no, sent):
                    sent += 1
            seen = len(self.s.messages)
            await self.wait_for_activity(seen, min(self.rng.uniform(*IDLE_TICK), self.remaining()))
            if self.remaining() <= END_MARGIN:
                return

    # pylint: disable-next=too-many-return-statements  # each early exit is a distinct "don't post" case
    async def try_speak(self, round_no: int, sent: int) -> bool:
        """Compose one message and post it after a reaction + typing delay. Returns True if posted.

        Order: LLM (within its time budget) -> scripted line if the LLM failed or repeated the chat
        -> silence if the scripted line would repeat too. The LLM may also choose to stay quiet.
        """
        t0 = time.time()
        reaction = self.rng.uniform(*self.p.reaction)
        if self.index > 0:  # 2nd AI seat reacts a bit later so the two don't answer in lockstep
            reaction += self.rng.uniform(*self.p.stagger) / 2
        snapshot = list(self.s.messages)
        text: Optional[str] = None
        meta: dict = {"source": "scripted"}

        budget = min(self.s.cfg.ai.llm_timeout_cap, self.remaining() - END_MARGIN - TYPING_RESERVE)
        if self.llm is not None and budget >= MIN_LLM_BUDGET:
            decision, call = await self.guarded_llm(self.llm.chat(
                self.me, self.seat.persona.style if self.seat.persona else "", snapshot, round_no,
                self.s.cfg.rounds, self.remaining(), sent, budget), budget)
            meta = {"source": "llm", **call}
            if decision is not None:
                if not decision.speak or not decision.message.strip():
                    log.info("agent %s chose to stay quiet", self.me)
                    return False
                text = decision.message.strip()
            else:
                meta["source"] = "scripted_fallback"

        transcript = [m["text"] for m in self.s.messages]
        if text is not None and is_duplicate(text, transcript):
            meta["dedupe"] = "llm_line_replaced"
            meta["source"] = "scripted_fallback"
            text = None
        if text is None:
            text = self.scripted.message(snapshot, self.others())
            if is_duplicate(text, transcript):
                log.info("agent %s: scripted line would repeat chat, staying quiet", self.me)
                return False

        # Human-like timing: reaction (LLM latency already counts) + typing.
        elapsed = time.time() - t0
        typing = len(text) / self.rng.uniform(*self.p.typing_cps)
        delay = max(0.0, reaction - elapsed) + typing
        if delay > self.remaining() - END_MARGIN:
            return False  # wouldn't finish typing in time, like a person cut off by the timer
        await asyncio.sleep(delay)
        if self.s.phase != Phase.DISCUSSION or self.s.round != round_no:
            return False
        if is_duplicate(text, [m["text"] for m in self.s.messages]):
            return False  # someone said it while we were "typing"
        meta["typing_s"] = round(typing, 1)
        if self.s.post_message(self.seat, text, meta=meta):
            self.last_sent = time.time()
            return True
        return False

    # ------------------------------------------------------------------- vote
    async def vote(self, round_no: int) -> None:
        """Pick a target (LLM, else heuristic) and cast it at a random moment inside the vote window."""
        start = time.time()
        total = self.remaining()
        lo, hi = self.p.vote_window
        target_at = start + total * self.rng.uniform(lo, hi)
        msgs = list(self.s.messages)

        choice, reason, meta = None, None, {"source": "heuristic"}
        budget = min(self.s.cfg.ai.llm_timeout_cap, self.remaining() - END_MARGIN)
        if self.llm is not None and budget >= MIN_LLM_BUDGET:
            decision, call = await self.guarded_llm(self.llm.vote(
                self.me, self.seat.persona.style if self.seat.persona else "", msgs, round_no,
                self.s.cfg.rounds, budget), budget)
            meta = {"source": "llm", **call}
            if decision is not None and decision.vote in LABELS:
                choice, reason = decision.vote, decision.reason[:300]
            else:
                meta["source"] = "heuristic_fallback"
        if choice is None:
            choice, reason = self.scripted.vote(msgs, list(LABELS))

        wait = target_at - time.time()
        if wait > 0:
            await asyncio.sleep(wait)
        meta["reason"] = reason
        self.s.cast_vote(self.seat, choice, meta=meta)


def make_agent_factory(llm: Optional[LLM]):
    """Return the `AgentFactory` the session calls for each AI seat at start (shares one LLM client)."""
    def factory(session: Session, seat: Seat) -> AIAgent:
        """Create the agent for `seat`; its index among the AI seats decides the stagger."""
        ai_seats = [s for s in session.seats if s.is_ai]
        return AIAgent(session, seat, llm, index=ai_seats.index(seat))
    return factory
