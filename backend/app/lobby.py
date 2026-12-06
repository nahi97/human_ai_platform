"""Lobby & connection manager: seat assignment, reconnects, duplicate tabs, broadcasts.

Single process (no Redis): `join` matches arrivals in memory. Several workers (Redis): `arrive` takes
seats from the shared waiting room in shared.py and may send a client to the worker that owns its seat.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from fastapi import WebSocket

from .config import Config
from .db import DB, hash_token
from .protocol import CLOSE_REPLACED, build_snapshot
from .session import AgentFactory, Phase, Seat, Session
from .shared import SharedLobby

log = logging.getLogger("lobby")

REAP_EVERY = 2.0   # seconds between checks for reservations nobody claimed
AUDIT_EVERY = 5    # reaper rounds between seat audits (every 10 s)
RETRY_BEAT = 0.5   # seconds before the next heartbeat after a failed one


@dataclass
class Arrival:
    """Outcome of a `hello`: a seat on this worker, a redirect to another worker, or "session ended"."""

    session: Optional[Session] = None
    seat: Optional[Seat] = None
    new_token: Optional[str] = None   # send as `welcome` (with a redirect too: the client keeps it)
    redirect: Optional[str] = None    # worker id the client must reconnect to
    ended: Optional[str] = None       # "interrupted" | "finished"


class Manager:  # pylint: disable=too-many-instance-attributes  # registries + broadcast state, all needed
    """Owns this worker's sessions: routes arrivals to seats, tracks each seat's socket and pushes snapshots."""

    def __init__(self, cfg: Config, db: DB, agent_factory: Optional[AgentFactory] = None,
                 shared: Optional[SharedLobby] = None, worker: str = "w1"):
        self.cfg = cfg
        self.db = db
        self.agent_factory = agent_factory
        self.shared = shared                                 # None: single process, matching in memory
        self.worker = shared.worker if shared else worker
        self.sessions: list[Session] = []                    # creation order = oldest first
        self.by_token: dict[str, tuple[Session, Seat]] = {}
        self.sockets: dict[str, WebSocket] = {}              # seat.id -> current socket
        self._flush: dict[str, asyncio.Task] = {}
        self._dirty: set[str] = set()
        self._forget: dict[str, asyncio.Task] = {}          # session.id -> removal pending after RESULTS
        self._reaper: Optional[asyncio.Task] = None
        self._heart: Optional[asyncio.Task] = None
        # Sessions whose seats are already queued in Redis but that do not exist here yet: the Redis
        # reply is still in flight. A client claiming one of those seats waits for the event.
        self._creating: dict[str, asyncio.Event] = {}
        # Seats that looked wrong at the last audit: ("missing" | "stale" | "extra", (session_id, index)).
        self._suspects: set[tuple[str, tuple[str, str]]] = set()

    def start(self) -> None:
        """Start background work. With Redis: the heartbeat, and the reaper that returns unclaimed seats,
        cleans up after dead workers and audits this worker's seats in Redis. Separate tasks, so a slow
        cleanup never delays a heartbeat."""
        if self.shared:
            self._heart = asyncio.create_task(self._heartbeat())
            self._reaper = asyncio.create_task(self._reap())

    # ------------------------------------------------------------ seat routing
    def join(self, token: Optional[str]) -> tuple[Session, Seat, Optional[str]]:
        """Single-process matching. Returns (session, seat, new_token); new_token is None on a reconnect."""
        if token and token in self.by_token:
            session, seat = self.by_token[token]
            return session, seat, None
        # New arrival (or a token from before a server restart): oldest waiting
        # session with a free human seat, else a fresh session.
        session = next((s for s in self.sessions
                        if s.phase == Phase.WAITING and s.free_human_seat() is not None), None)
        if session is None:
            session = self._new_session()
        seat = session.free_human_seat()
        new_token = secrets.token_urlsafe(18)
        self._seat(session, seat, new_token)
        return session, seat, new_token

    async def arrive(self, token: Optional[str]) -> Arrival:
        """Decide where a `hello` goes. May raise if Redis is unreachable (the caller closes the socket)."""
        if token and token in self.by_token:
            session, seat = self.by_token[token]
            return Arrival(session, seat)
        if self.shared is None:
            if reason := await self.ended_reason(token):
                return Arrival(ended=reason)
            session, seat, new_token = self.join(token)
            return Arrival(session, seat, new_token)
        if token and (known := await self._returning(token)):
            return known
        return await self._new_arrival()

    async def _returning(self, token: str) -> Optional[Arrival]:
        """Shared mode, a token this worker does not hold: claim its reserved seat here, redirect it to
        the worker that has it, or report its ended session. None: treat it as a new arrival."""
        h = hash_token(token)
        claimed = await self.shared.claim(h)
        if claimed and (found := await self._ready_free_seat(*claimed)):
            self._seat(*found, token)
            return Arrival(*found)
        owner_dead = False
        if not claimed:
            elsewhere = await self.shared.reserved_worker(h) or await self.shared.owner_of(h)
            if elsewhere and elsewhere != self.worker:
                if await self.shared.is_alive(elsewhere):
                    return Arrival(redirect=elsewhere)
                # Owner dead: its session is gone. The DB tells "interrupted" (it was running) from
                # "only waiting" (join a new session).
                owner_dead = True
        if reason := await self.ended_reason(token, owner_dead):
            return Arrival(ended=reason)
        return None

    async def _new_arrival(self) -> Arrival:
        """Shared matching: the oldest free seat on any worker, else a new session on this worker."""
        skipped: list[tuple[str, str, str]] = []
        try:
            return await self._match(skipped)
        finally:
            if skipped:
                await self._put_back(skipped)

    async def _put_back(self, seats: list[tuple[str, str, str]]) -> None:
        """Return seats an arrival skipped because their worker's heartbeat was missing, to the front.

        That worker may be alive after all: right after Redis came back (or restarted from an older
        snapshot) every alive key has lapsed until the next beat. Dropping its seats would leave its
        waiting sessions unable to fill. Seats of a worker declared dead meanwhile stay dropped (shared).
        """
        try:
            await self.shared.put_back(seats)
        except Exception as e:  # pylint: disable=broad-exception-caught  # the owner's seat audit repairs it
            log.warning("could not put back %d skipped seat(s): %s", len(seats), e)

    async def _match(self, skipped: list[tuple[str, str, str]]) -> Arrival:
        """`_new_arrival`'s work. Seats of workers whose heartbeat is missing are added to `skipped`."""
        token = secrets.token_urlsafe(18)
        h = hash_token(token)
        # The would-be new session's id and human seats, so Redis can queue them in the same step
        # that finds no free seat (see shared.TAKE_OR_QUEUE). The first human seat is ours.
        new_id = uuid.uuid4().hex
        humans = [str(i) for i, t in enumerate(self.cfg.participant_types) if t == "human"]
        self._creating[new_id] = asyncio.Event()
        try:
            while (seat_ref := await self.shared.take_or_queue(new_id, humans[1:])) is not None:
                worker, session_id, index = seat_ref
                if worker != self.worker:
                    if not await self.shared.is_alive(worker):
                        skipped.append(seat_ref)    # dead, or its key only lapsed: see _put_back
                        continue
                    await self.shared.reserve(seat_ref, h)
                    return Arrival(new_token=token, redirect=worker)
                if found := await self._ready_free_seat(session_id, index):
                    self._seat(*found, token)
                    await self._remember_owner(h)
                    return Arrival(*found, new_token=token)
                # one of our own seats that is no longer free (session gone or started): skip it
            # Its other seats are queued already and may be claimed any moment: create it now.
            session = self._new_session(new_id)
            seat = session.seats[int(humans[0])]
            self._seat(session, seat, token)
        finally:
            self._creating.pop(new_id).set()    # wake claims waiting for this session (or give up)
        await self._remember_owner(h)
        return Arrival(session, seat, token)

    async def _remember_owner(self, token_hash: str) -> None:
        """Note in Redis that this worker holds the participant's seat, if Redis lets us.

        The seat is already taken in memory. Failing the arrival now would leave it taken by a token
        the participant never receives, so the session could never fill. The note only helps a
        reconnect that lands on another worker; the browser normally comes straight back here.
        """
        try:
            await self.shared.set_owner(token_hash, self.worker)
        except Exception as e:  # pylint: disable=broad-exception-caught  # optional hint, see docstring
            log.warning("could not note the owner of a new participant: %s", e)

    def _new_session(self, session_id: Optional[str] = None) -> Session:
        """Create a waiting session owned by this worker."""
        session = Session(self.cfg, self.db, self.notify, self.agent_factory,
                          worker=self.worker, session_id=session_id)
        self.sessions.append(session)
        log.info("new session %s", session.id[:8])
        return session

    def _seat(self, session: Session, seat: Seat, token: str) -> None:
        """Give `seat` to the participant holding `token` (may start the session)."""
        self.by_token[token] = (session, seat)
        session.occupy(seat, token)

    async def _ready_free_seat(self, session_id: str, index: str) -> Optional[tuple[Session, Seat]]:
        """`_free_seat`, but first wait if that session is still being created on this worker: its seats
        are queued in Redis a moment before the session object exists (see `_new_arrival`)."""
        if creating := self._creating.get(session_id):
            await creating.wait()
        return self._free_seat(session_id, index)

    def _free_seat(self, session_id: str, index: str) -> Optional[tuple[Session, Seat]]:
        """This worker's seat `index` (position in the session), if it can still be taken: its session
        is waiting, it is a human seat and nobody holds it."""
        session = next((s for s in self.sessions if s.id == session_id), None)
        if session is None or session.phase != Phase.WAITING:
            return None
        seat = session.seats[int(index)]
        return (session, seat) if not seat.is_ai and seat.token is None else None

    async def _reap(self) -> None:
        """Every REAP_EVERY seconds: put back seats whose client never reconnected to claim them, and
        clean up after workers whose heartbeat expired. Every AUDIT_EVERY rounds: audit this worker's seats."""
        rounds = 0
        while True:
            await asyncio.sleep(REAP_EVERY)
            rounds += 1
            try:
                for session_id, index in await self.shared.expired():
                    if self._free_seat(session_id, index):
                        await self.shared.offer_seats(session_id, [index], front=True)
                for dead in await self.shared.clear_dead_workers(steady=self.cfg.durations.worker_timeout):
                    await self._mark_dead(dead)
                if rounds % AUDIT_EVERY == 0:
                    await self._audit_seats()
            except Exception as e:  # pylint: disable=broad-exception-caught  # retry on the next tick
                log.warning("reaper failed: %s", e)

    async def _audit_seats(self, at_once: bool = False) -> None:
        """Make Redis list exactly the free seats of this worker's waiting sessions; memory is the truth.

        Repairs what a failed Redis call or a Redis restart left behind: a seat taken off the list by a call
        whose reply never arrived (lost: its session could never fill), entries of sessions that no longer
        wait or were never created, and seats listed twice. A seat is only touched if it looked wrong at the
        previous audit too: during a normal hand-over a seat is briefly in neither place.

        `at_once`: offer missing seats at the first sighting. Used when Redis is back after an outage:
        the outage broke any hand-over anyway, and the participants who waited to retry are about to
        arrive all at once. A seat offered twice is still safe: this worker refuses a taken seat.
        """
        listed, reserved = await self.shared.own_seats()
        expected = {(s.id, str(i)) for s in self.sessions if s.phase == Phase.WAITING
                    for i, seat in enumerate(s.seats) if not seat.is_ai and seat.token is None}
        found = {("missing", seat) for seat in expected - listed.keys() - reserved}
        for seat, copies in listed.items():
            if seat[0] in self._creating:
                continue    # queued in Redis a moment before the session exists here (see _new_arrival)
            if seat not in expected:
                found.add(("stale", seat))
            elif copies > 1:
                found.add(("extra", seat))
        repair = found & self._suspects
        if at_once:
            repair |= {item for item in found if item[0] == "missing"}
        self._suspects = found - repair
        for kind, (session_id, index) in sorted(repair):
            if kind == "missing":
                await self.shared.offer_seats(session_id, [index], front=True)
            else:
                await self.shared.remove_seat(session_id, index, keep=1 if kind == "extra" else 0)
        if repair:
            counts = {k: sum(1 for kind, _ in repair if kind == k) for k in ("missing", "stale", "extra")}
            log.warning("seat audit: offered %(missing)d lost seat(s) again, removed %(stale)d stale and "
                        "%(extra)d duplicate entries", counts)

    async def _mark_dead(self, dead: str) -> None:
        """`dead`'s heartbeat expired and this worker removed its seats: flag its unfinished sessions.

        Only sessions created before now: if `dead` restarts this very moment, its new ones are live.
        """
        n = await self.db.mark_interrupted(dead, detected_by=self.worker, before=datetime.now(timezone.utc))
        log.error("worker %s stopped sending heartbeats: removed its seats, marked %d unfinished "
                  "session(s) interrupted", dead, n)

    async def _heartbeat(self) -> None:
        """Tell the other workers this one is alive, several times per timeout (a missed beat is fine).

        After a failed beat, try again soon (RETRY_BEAT): when Redis comes back, every alive key has
        lapsed, and until a worker beats again the others take it for dead and skip its seats. The first
        beat that works again also audits this worker's seats at once (a Redis that restarted from an
        older snapshot lacks the newest ones).
        """
        timeout = self.cfg.durations.worker_timeout
        registered = False    # the first successful beat adds this worker to the list: nothing to repair
        failing = False
        while True:
            pause = timeout / 5
            try:
                missing = await self.shared.heartbeat(timeout)
                if missing and registered:
                    await self._rejoin()
                elif failing:
                    await self._audit_seats(at_once=True)
                registered = True
                failing = False
            except Exception as e:  # pylint: disable=broad-exception-caught  # retry soon
                log.warning("heartbeat failed: %s", e)
                failing = True
                pause = min(pause, RETRY_BEAT)
            await asyncio.sleep(pause)

    async def _rejoin(self) -> None:
        """This worker was missing from the worker list: another worker declared it dead (it stalled
        longer than the timeout) and removed its seats, or Redis lost its data. Offer the free seats of
        our waiting sessions again. Running sessions carry on; MongoDB already calls them interrupted
        until they finish (then "finished" overwrites it; `interrupted_detected_by` remains as a trace).
        """
        log.error("this worker (%s) was missing from the worker list (declared dead by another worker, "
                  "or Redis lost its data); offering its waiting seats again", self.worker)
        for s in self.sessions:
            if s.phase == Phase.WAITING:
                free = [str(i) for i, seat in enumerate(s.seats) if not seat.is_ai and seat.token is None]
                await self.shared.offer_seats(s.id, free, front=True)

    async def ended_reason(self, token: Optional[str], owner_dead: bool = False) -> Optional[str]:
        """For a token this process does not know: "interrupted"/"finished" if its session (from before a
        restart, or of a dead worker) cannot be rejoined, else None (new arrival). Known tokens never
        touch the DB. `owner_dead`: see DB.ended_session_status."""
        if not token or token in self.by_token:
            return None
        return await self.db.ended_session_status(token, owner_dead)

    # ----------------------------------------------------------- connections
    async def attach(self, session: Session, seat: Seat, ws: WebSocket) -> None:
        """Bind a socket to a seat and send it the current snapshot.

        Cancels a pending grace period. If the seat already had a socket (duplicated tab),
        the old one is closed with CLOSE_REPLACED.
        """
        old = self.sockets.get(seat.id)
        self.sockets[seat.id] = ws
        seat.connected = True
        if seat.grace_task:
            seat.grace_task.cancel()
            seat.grace_task = None
        if old is not None and old is not ws:
            # Same participant opened in another tab: newest connection wins.
            try:
                await old.close(code=CLOSE_REPLACED)
            except Exception:  # pylint: disable=broad-exception-caught  # old socket may already be gone
                pass
            session.log_seat_event(seat, "replaced_by_new_tab")
        else:
            session.log_seat_event(seat, "connected")
        await self.send_snapshot(session, seat)

    def detach(self, session: Session, seat: Seat, ws: WebSocket) -> None:
        """Handle a closed socket. While WAITING the seat is kept for the grace period, then freed."""
        if self.sockets.get(seat.id) is not ws:
            return  # an older, replaced socket closing: ignore
        del self.sockets[seat.id]
        seat.connected = False
        session.log_seat_event(seat, "disconnected")
        if session.phase == Phase.WAITING:
            seat.grace_task = asyncio.create_task(self._grace(session, seat))

    async def _grace(self, session: Session, seat: Seat) -> None:
        """Free the seat (and forget its token) if nobody reconnected before the session started."""
        await asyncio.sleep(self.cfg.durations.waiting_grace)
        seat.grace_task = None
        if seat.connected or session.phase != Phase.WAITING:
            return
        if seat.token:
            self.by_token.pop(seat.token, None)
        session.release(seat)
        log.info("released seat in session %s after grace period", session.id[:8])
        if self.shared and seat.token is None:
            try:
                await self.shared.offer_seats(session.id, [str(session.seats.index(seat))], front=True)
            except Exception as e:  # pylint: disable=broad-exception-caught  # seat stays unreachable, logged
                log.error("could not return seat to the shared lobby: %s", e)

    # ------------------------------------------------------------- broadcast
    def notify(self, session: Session) -> None:
        """Called by sessions after every state change; coalesces into one flush.

        Once a session reaches RESULTS, its removal from memory is scheduled (see `_forget_later`).
        """
        self._dirty.add(session.id)
        task = self._flush.get(session.id)
        if task is None or task.done():
            self._flush[session.id] = asyncio.create_task(self._flush_session(session))
        if session.phase == Phase.RESULTS and session.id not in self._forget:
            self._forget[session.id] = asyncio.create_task(self._forget_later(session))

    async def _forget_later(self, session: Session) -> None:
        """Wait `results_keep` seconds after RESULTS (a refresh still shows the results), then forget."""
        await asyncio.sleep(self.cfg.durations.results_keep)
        self.forget(session)

    def forget(self, session: Session) -> None:
        """Drop a finished session from memory so a long-running server does not grow with every session.

        Its data is already in MongoDB. A participant who comes back later is an unknown token, so
        `ended_reason` finds the finished session in the DB and the client shows "session finished".
        A socket still open on the results page keeps working; its later `detach` is a no-op.
        """
        session.stop()
        if session in self.sessions:
            self.sessions.remove(session)
        for seat in session.seats:
            if seat.token:
                self.by_token.pop(seat.token, None)
            self.sockets.pop(seat.id, None)
        self._flush.pop(session.id, None)
        self._dirty.discard(session.id)
        self._forget.pop(session.id, None)
        log.info("session %s removed from memory (%d in memory)", session.id[:8], len(self.sessions))

    async def _flush_session(self, session: Session) -> None:
        """Send a snapshot to every human seat; repeat while new changes arrived during the send."""
        while session.id in self._dirty:
            self._dirty.discard(session.id)
            await asyncio.gather(*(self.send_snapshot(session, s) for s in session.human_seats))

    async def send_snapshot(self, session: Session, seat: Seat) -> None:
        """Send this seat its snapshot, if it has a socket. Send errors are ignored (the client reconnects)."""
        ws = self.sockets.get(seat.id)
        if ws is None:
            return
        try:
            await ws.send_json(build_snapshot(session, seat))
        except Exception as e:  # pylint: disable=broad-exception-caught  # a dead socket must not affect others
            log.debug("send failed: %s", e)

    def shutdown(self) -> None:
        """Stop every session's tasks and pending removals (server shutdown)."""
        for s in self.sessions:
            s.stop()
        for t in self._forget.values():
            t.cancel()
        for t in (self._reaper, self._heart):
            if t:
                t.cancel()
