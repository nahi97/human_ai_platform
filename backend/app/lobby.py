"""Lobby & connection manager: seat assignment, reconnects, duplicate tabs, broadcasts."""
from __future__ import annotations

import asyncio
import logging
import secrets
from typing import Optional

from fastapi import WebSocket

from .config import Config
from .db import DB
from .protocol import CLOSE_REPLACED, build_snapshot
from .session import AgentFactory, Phase, Seat, Session

log = logging.getLogger("lobby")


class Manager:  # pylint: disable=too-many-instance-attributes  # registries + broadcast state, all needed
    """Owns all sessions: routes arrivals to seats, tracks each seat's socket and pushes snapshots."""

    def __init__(self, cfg: Config, db: DB, agent_factory: Optional[AgentFactory] = None):
        self.cfg = cfg
        self.db = db
        self.agent_factory = agent_factory
        self.sessions: list[Session] = []                    # creation order = oldest first
        self.by_token: dict[str, tuple[Session, Seat]] = {}
        self.sockets: dict[str, WebSocket] = {}              # seat.id -> current socket
        self._flush: dict[str, asyncio.Task] = {}
        self._dirty: set[str] = set()
        self._forget: dict[str, asyncio.Task] = {}          # session.id -> removal pending after RESULTS

    # ------------------------------------------------------------ seat routing
    def join(self, token: Optional[str]) -> tuple[Session, Seat, Optional[str]]:
        """Returns (session, seat, new_token). new_token is None on a reconnect."""
        if token and token in self.by_token:
            session, seat = self.by_token[token]
            return session, seat, None
        # New arrival (or a token from before a server restart): oldest waiting
        # session with a free human seat, else a fresh session.
        session = next((s for s in self.sessions
                        if s.phase == Phase.WAITING and s.free_human_seat() is not None), None)
        if session is None:
            session = Session(self.cfg, self.db, self.notify, self.agent_factory)
            self.sessions.append(session)
            log.info("new session %s", session.id[:8])
        seat = session.free_human_seat()
        new_token = secrets.token_urlsafe(18)
        self.by_token[new_token] = (session, seat)
        session.occupy(seat, new_token)
        return session, seat, new_token

    async def ended_reason(self, token: Optional[str]) -> Optional[str]:
        """For a token this process does not know: "interrupted"/"finished" if its session (from before a
        restart) cannot be rejoined, else None (new arrival). Known tokens never touch the DB."""
        if not token or token in self.by_token:
            return None
        return await self.db.ended_session_status(token)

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
