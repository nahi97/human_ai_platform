"""MongoDB persistence.

Writes go through ONE ordered queue drained by a single background task:
- ordering is preserved (an update never overtakes the insert that creates the doc),
- callers never await the DB, and a failed write is logged, never raised,
  so a DB problem cannot stop a running session.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from pymongo import AsyncMongoClient

log = logging.getLogger("db")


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
