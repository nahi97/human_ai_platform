"""Server-authoritative session state machine.

WAITING -> STARTING -> [DISCUSSION -> VOTING -> ROUND_RESULT] x rounds -> RESULTS
(ROUND_RESULT is skipped after the final round.)

All timers run here (asyncio). Participant *types* live only in this module and
the DB; clients only ever see labels (see protocol.py).
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Callable, Optional, Protocol

from .config import Config, Persona
from .db import DB
from .voting import LABELS, decide, tally

log = logging.getLogger("session")

MAX_MESSAGE_LEN = 300


class Phase(str, Enum):
    WAITING = "WAITING"
    STARTING = "STARTING"
    DISCUSSION = "DISCUSSION"
    VOTING = "VOTING"
    ROUND_RESULT = "ROUND_RESULT"
    RESULTS = "RESULTS"


def now_dt() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(eq=False)
class Seat:
    type: str                      # "human" | "ai" -- NEVER sent to clients
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    token: Optional[str] = None    # humans: bearer token kept in the tab's sessionStorage
    label: Optional[str] = None    # "A" | "B" | "C", assigned at start
    persona: Optional[Persona] = None
    connected: bool = False
    grace_task: Optional[asyncio.Task] = None

    @property
    def is_ai(self) -> bool:
        return self.type == "ai"


class Agent(Protocol):
    async def discuss(self, round_no: int) -> None: ...
    async def vote(self, round_no: int) -> None: ...


AgentFactory = Callable[["Session", Seat], Agent]


class Session:
    def __init__(
        self,
        cfg: Config,
        db: DB,
        notify: Callable[["Session"], None],
        agent_factory: Optional[AgentFactory] = None,
        rng: Optional[random.Random] = None,
    ):
        self.id = uuid.uuid4().hex
        self.cfg = cfg
        self.db = db
        self.notify = notify
        self.rng = rng or random.Random()
        self.agent_factory = agent_factory
        self.created_at = time.time()

        self.phase = Phase.WAITING
        self.round = 0
        self.deadline: Optional[float] = None
        self.seats: list[Seat] = [Seat(type=t) for t in cfg.participant_types]
        personas = list(cfg.ai.personas)
        self.rng.shuffle(personas)
        for i, seat in enumerate(s for s in self.seats if s.is_ai):
            seat.persona = personas[i % len(personas)]

        self.messages: list[dict] = []
        self.votes: dict[int, dict[str, dict]] = {}  # round -> voter label -> vote record
        self.tallies: list[dict[str, int]] = []
        self.result: Optional[dict] = None

        # waiting room
        self.first_arrival: Optional[float] = None
        self.min_wait_until: Optional[float] = None
        self._start_check: Optional[asyncio.Task] = None

        self._driver: Optional[asyncio.Task] = None
        self._phase_tasks: list[asyncio.Task] = []
        self._all_voted = asyncio.Event()
        self.new_message = asyncio.Condition()  # AI agents wait on this
        self.agents: dict[str, Agent] = {}

        self.db.insert("sessions", {
            "_id": self.id,
            "condition": cfg.active_condition,
            "participant_types": cfg.participant_types,
            "config": cfg.model_dump(mode="json"),
            "created_at": now_dt(),
            "status": "waiting",
            "phases": [],
        })
        for seat in self.seats:
            self.db.insert("participants", {
                "_id": seat.id, "session_id": self.id, "type": seat.type,
                "persona": seat.persona.name if seat.persona else None,
                "created_at": now_dt(), "events": [],
            })

    # ------------------------------------------------------------------ helpers
    @property
    def human_seats(self) -> list[Seat]:
        return [s for s in self.seats if not s.is_ai]

    def free_human_seat(self) -> Optional[Seat]:
        return next((s for s in self.human_seats if s.token is None), None)

    def seat_by_label(self, label: str) -> Optional[Seat]:
        return next((s for s in self.seats if s.label == label), None)

    def log_seat_event(self, seat: Seat, event: str) -> None:
        self.db.update("participants", {"_id": seat.id},
                       {"$push": {"events": {"event": event, "phase": self.phase.value, "at": now_dt()}}})

    # ------------------------------------------------------------- waiting room
    def occupy(self, seat: Seat, token: str) -> None:
        """A human takes a free seat (only while WAITING)."""
        assert self.phase == Phase.WAITING and seat.token is None
        seat.token = token
        now = time.time()
        if self.first_arrival is None:
            self.first_arrival = now
            lo, hi = self.cfg.durations.min_wait
            self.min_wait_until = now + self.rng.uniform(lo, hi)
        self.log_seat_event(seat, "seat_taken")
        self.maybe_start()

    def release(self, seat: Seat) -> None:
        """Free a waiting human's seat (grace period expired)."""
        if self.phase != Phase.WAITING:
            return
        seat.token = None
        seat.connected = False
        self.log_seat_event(seat, "seat_released")
        if all(s.token is None for s in self.human_seats):
            # Empty again: the next arrival draws a fresh minimum wait, so a lone
            # human is never matched instantly.
            self.first_arrival = None
            self.min_wait_until = None
            if self._start_check:
                self._start_check.cancel()
                self._start_check = None

    def maybe_start(self) -> None:
        if self.phase != Phase.WAITING or self.free_human_seat() is not None:
            return
        delay = (self.min_wait_until or 0) - time.time()
        if delay <= 0:
            self.start()
        elif self._start_check is None or self._start_check.done():
            self._start_check = asyncio.create_task(self._start_after(delay))

    async def _start_after(self, delay: float) -> None:
        await asyncio.sleep(delay)
        self._start_check = None
        self.maybe_start()  # re-check: a seat may have been freed meanwhile

    # ------------------------------------------------------------------ running
    def start(self) -> None:
        labels = list(LABELS)
        self.rng.shuffle(labels)
        for seat, label in zip(self.seats, labels):
            seat.label = label
            self.db.update("participants", {"_id": seat.id}, {"$set": {"label": label}})
            if seat.grace_task:
                seat.grace_task.cancel()
                seat.grace_task = None
        if self.agent_factory:
            self.agents = {s.label: self.agent_factory(self, s) for s in self.seats if s.is_ai}
        self.db.update("sessions", {"_id": self.id}, {"$set": {"status": "running", "started_at": now_dt()}})
        log.info("session %s starting (%s)", self.id[:8], self.cfg.active_condition)
        self._driver = asyncio.create_task(self._run())

    async def _run(self) -> None:
        d = self.cfg.durations
        try:
            await self._enter(Phase.STARTING, d.starting)
            for r in range(1, self.cfg.rounds + 1):
                self.round = r
                self.votes[r] = {}
                self._all_voted.clear()
                await self._enter(Phase.DISCUSSION, d.chat, agent_job="discuss")
                await self._enter(Phase.VOTING, d.vote, agent_job="vote", early=self._all_voted)
                self.tallies.append(tally({k: v["target"] for k, v in self.votes[r].items()}))
                if r < self.cfg.rounds:
                    await self._enter(Phase.ROUND_RESULT, d.round_result)
            self._finish()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("session %s driver crashed", self.id)

    async def _enter(self, phase: Phase, seconds: float, agent_job: Optional[str] = None,
                     early: Optional[asyncio.Event] = None) -> None:
        self.phase = phase
        self.deadline = time.time() + seconds
        self.db.update("sessions", {"_id": self.id},
                       {"$push": {"phases": {"phase": phase.value, "round": self.round, "at": now_dt()}}})
        if agent_job:
            for agent in self.agents.values():
                coro = agent.discuss(self.round) if agent_job == "discuss" else agent.vote(self.round)
                self._phase_tasks.append(asyncio.create_task(self._guard(coro)))
        self.notify(self)
        try:
            if early is not None:
                try:
                    await asyncio.wait_for(early.wait(), timeout=seconds)
                except asyncio.TimeoutError:
                    pass
            else:
                await asyncio.sleep(seconds)
        finally:
            for t in self._phase_tasks:
                t.cancel()
            self._phase_tasks.clear()

    async def _guard(self, coro) -> None:
        """An agent failure must never break the session."""
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("AI agent task failed in session %s", self.id[:8])

    def _finish(self) -> None:
        self.result = decide(self.tallies, seed=self.id)
        self.phase = Phase.RESULTS
        self.deadline = None
        log.info("session %s result: %s", self.id[:8], self.result)
        self.db.update("sessions", {"_id": self.id}, {"$set": {
            "status": "finished", "finished_at": now_dt(),
            "results": {"tallies": self.tallies, **self.result},
        }, "$push": {"phases": {"phase": Phase.RESULTS.value, "round": self.round, "at": now_dt()}}})
        self.notify(self)

    # ------------------------------------------------------------------ actions
    def post_message(self, seat: Seat, text: str, meta: Optional[dict] = None) -> Optional[dict]:
        text = (text or "").strip()
        if self.phase != Phase.DISCUSSION or not text or seat.label is None:
            return None
        text = text[:MAX_MESSAGE_LEN]
        msg = {"id": uuid.uuid4().hex[:12], "round": self.round, "from": seat.label,
               "text": text, "ts": time.time()}
        self.messages.append(msg)
        self.db.insert("messages", {
            "session_id": self.id, "round": self.round, "participant_id": seat.id,
            "label": seat.label, "type": seat.type, "text": text, "ts": now_dt(),
            **({"ai_meta": meta} if meta else {}),
        })
        self.notify(self)
        asyncio.create_task(self._wake_agents())
        return msg

    async def _wake_agents(self) -> None:
        async with self.new_message:
            self.new_message.notify_all()

    def cast_vote(self, seat: Seat, target: str, meta: Optional[dict] = None) -> bool:
        if self.phase != Phase.VOTING or seat.label is None or target not in LABELS:
            return False
        round_votes = self.votes[self.round]
        if seat.label in round_votes:
            return False  # votes are final
        round_votes[seat.label] = {"target": target, "ts": time.time()}
        self.db.insert("votes", {
            "session_id": self.id, "round": self.round, "participant_id": seat.id,
            "voter": seat.label, "voter_type": seat.type, "target": target, "ts": now_dt(),
            **({"ai_meta": meta} if meta else {}),
        })
        if len(round_votes) == len(self.seats):
            self._all_voted.set()
        self.notify(self)
        return True

    def stop(self) -> None:
        for t in (self._driver, self._start_check, *self._phase_tasks):
            if t:
                t.cancel()
        for s in self.seats:
            if s.grace_task:
                s.grace_task.cancel()
