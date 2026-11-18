"""MongoDB persistence. Every write is fire-and-log: a DB failure never stops a session."""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from pymongo import AsyncMongoClient

log = logging.getLogger("db")


class DB:
    def __init__(self, uri: str | None = None, name: str = "experiment"):
        self.uri = uri or os.environ.get("MONGO_URI", "mongodb://localhost:27017")
        self.client: AsyncMongoClient | None = None
        self.name = name
        self._tasks: set[asyncio.Task] = set()

    async def connect(self) -> None:
        self.client = AsyncMongoClient(self.uri, serverSelectionTimeoutMS=3000)
        self.db = self.client[self.name]

    async def close(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        if self.client is not None:
            await self.client.close()

    async def ping(self) -> bool:
        if self.client is None:
            return False
        try:
            await self.client.admin.command("ping")
            return True
        except Exception:
            return False

    # -- fire-and-forget helpers ---------------------------------------------
    def _spawn(self, coro, what: str) -> None:
        async def run():
            try:
                await coro
            except Exception as e:  # never propagate
                log.error("DB write failed (%s): %s", what, e)

        t = asyncio.create_task(run())
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    def insert(self, collection: str, doc: dict[str, Any]) -> None:
        if self.client is None:
            return
        self._spawn(self.db[collection].insert_one(doc), f"insert {collection}")

    def update(self, collection: str, query: dict, update: dict, upsert: bool = False) -> None:
        if self.client is None:
            return
        self._spawn(self.db[collection].update_one(query, update, upsert=upsert), f"update {collection}")


class NullDB(DB):
    """Used in tests: accepts writes, stores nothing."""

    def __init__(self):
        super().__init__(uri="mongodb://unused")

    async def connect(self) -> None:
        pass

    def insert(self, collection, doc):
        pass

    def update(self, collection, query, update, upsert=False):
        pass
