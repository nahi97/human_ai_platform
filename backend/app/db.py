"""MongoDB persistence.

Writes go through ONE ordered queue drained by a single background task:
- ordering is preserved (an update never overtakes the insert that creates the doc),
- callers never await the DB, and a failed write is logged, never raised,
  so a DB problem cannot stop a running session.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from datetime import datetime, timezone
from typing import Any, Optional

from pymongo import AsyncMongoClient

log = logging.getLogger("db")

LOOKUP_TIMEOUT = 2.0  # seconds; a slow or missing DB must not hold up a joining participant


def hash_token(token: str) -> str:
    """SHA-256 of a participant token. Only the hash is stored, so a DB dump cannot take over a seat."""
    return hashlib.sha256(token.encode()).hexdigest()


def _ended_reason(doc: Optional[dict], owner_dead: bool) -> Optional[str]:
    """Map a session doc's status fields to "finished", "interrupted" or None (see ended_session_status)."""
    status = doc.get("status") if doc else None
    if status == "finished":
        return "finished"
    was_running = status == "interrupted" and doc.get("interrupted_in") == "running"
    if was_running or (owner_dead and status == "running"):
        return "interrupted"
    return None


class DB:
    """Fire-and-forget MongoDB writer. Call `connect()` once at startup; before that, writes are dropped."""

    def __init__(self, uri: str | None = None, name: str = "experiment"):
        self.uri = uri or os.environ.get("MONGO_URI", "mongodb://localhost:27017")
        self.name = name
        self.client: AsyncMongoClient | None = None
        self.db: Any = None
        self._queue: asyncio.Queue | None = None
        self._writer: asyncio.Task | None = None

    async def connect(self) -> None:
        """Create the client and start the writer task (the client connects lazily)."""
        self.client = AsyncMongoClient(self.uri, serverSelectionTimeoutMS=3000)
        self.db = self.client[self.name]
        self._queue = asyncio.Queue()
        self._writer = asyncio.create_task(self._drain())

    async def close(self) -> None:
        """Flush pending writes (up to 5 s), then stop the writer and close the client."""
        if self._queue is not None:
            try:
                await asyncio.wait_for(self._queue.join(), timeout=5)
            except asyncio.TimeoutError:
                log.warning("DB queue not drained on shutdown (%d pending)", self._queue.qsize())
        if self._writer:
            self._writer.cancel()
        if self.client is not None:
            await self.client.close()

    async def ping(self) -> bool:
        """True if MongoDB answers; used by the health check."""
        if self.client is None:
            return False
        try:
            await self.client.admin.command("ping")
            return True
        except Exception:  # pylint: disable=broad-exception-caught  # any failure just means "unhealthy"
            return False

    async def mark_interrupted(self, worker: str, detected_by: Optional[str] = None,
                               before: Optional[datetime] = None) -> int:
        """Flag the unfinished sessions of a worker process that is gone; returns how many.

        Called by a worker at startup for its own previous run, and by a surviving worker for a worker
        whose heartbeat expired. Those sessions' timers and live state died with that process, so they
        can never finish. `status` becomes "interrupted" and `interrupted_in` keeps the old status
        ("waiting" or "running"); `interrupted_detected_by` records which worker noticed. Only sessions of
        `worker` (or with no worker recorded, from before workers existed) are touched, so one worker
        never flags another worker's live sessions. `before`: only sessions created before then, so a
        dead worker that restarts at that moment keeps its new sessions. Also creates the `token_hash`
        index used by `ended_session_status`. Returns 0 if MongoDB is unreachable.
        """
        if self.db is None:
            return 0
        query: dict[str, Any] = {"status": {"$in": ["waiting", "running"]},
                                 "$or": [{"worker": worker}, {"worker": None}]}   # None also matches a missing field
        if before is not None:
            query["created_at"] = {"$lt": before}
        try:
            await self.db["participants"].create_index("token_hash", sparse=True)
            res = await self.db["sessions"].update_many(
                query,
                [{"$set": {"interrupted_in": "$status", "status": "interrupted",
                           "interrupted_detected_at": datetime.now(timezone.utc),
                           "interrupted_detected_by": detected_by or worker}}],
            )
            return res.modified_count
        except Exception as e:  # pylint: disable=broad-exception-caught  # the app must keep running without a DB
            log.error("marking unfinished sessions of %s as interrupted failed: %s", worker, e)
            return 0

    async def ended_session_status(self, token: str, owner_dead: bool = False) -> Optional[str]:
        """Why the session behind `token` (one this process does not know) can no longer be joined.

        "interrupted" if it was running when the previous server process stopped, "finished" if it
        completed, else None: unknown token, a session that was only waiting, or the DB is unreachable
        or slower than LOOKUP_TIMEOUT. None means "treat as a new arrival".

        `owner_dead`: the worker that ran it is known to be dead, but the survivor may not have marked
        its sessions yet (a few seconds' gap). A session still "running" then counts as interrupted too.
        """
        if self.db is None:
            return None
        try:
            doc = await asyncio.wait_for(self._session_of_token(token), timeout=LOOKUP_TIMEOUT)
        except Exception as e:  # pylint: disable=broad-exception-caught  # lookup failure: fall back to a new seat
            log.warning("token lookup failed: %s", e)
            return None
        return _ended_reason(doc, owner_dead)

    async def _session_of_token(self, token: str) -> Optional[dict]:
        """The session doc's status fields for the participant holding `token`, or None."""
        p = await self.db["participants"].find_one({"token_hash": hash_token(token)}, {"session_id": 1})
        if p is None:
            return None
        return await self.db["sessions"].find_one({"_id": p["session_id"]}, {"status": 1, "interrupted_in": 1})

    async def _drain(self) -> None:
        """Writer task: apply queued writes one at a time, in order; log failures, never raise."""
        while True:
            op, collection, args = await self._queue.get()
            try:
                coll = self.db[collection]
                if op == "insert":
                    await coll.insert_one(args[0])
                else:
                    await coll.update_one(args[0], args[1], upsert=args[2])
            except Exception as e:  # pylint: disable=broad-exception-caught  # a DB error must not stop a session
                log.error("DB %s on %s failed: %s", op, collection, e)
            finally:
                self._queue.task_done()

    def insert(self, collection: str, doc: dict[str, Any]) -> None:
        """Queue an `insert_one`; returns immediately."""
        if self._queue is not None:
            self._queue.put_nowait(("insert", collection, (doc,)))

    def update(self, collection: str, query: dict, update: dict, upsert: bool = False) -> None:
        """Queue an `update_one`; returns immediately. Runs after every write queued before it."""
        if self._queue is not None:
            self._queue.put_nowait(("update", collection, (query, update, upsert)))


class NullDB(DB):
    """Used in tests: accepts writes, stores nothing."""

    def __init__(self):
        super().__init__(uri="mongodb://unused")
