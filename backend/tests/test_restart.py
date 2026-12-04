"""After a server restart: returning participants of interrupted or finished sessions are not re-seated."""
import asyncio
from datetime import datetime, timezone

import pytest
from conftest import make_cfg

from app import db as db_module
from app.db import DB, NullDB, hash_token
from app.lobby import Manager


class RecordingDB(NullDB):
    """Accepts writes and remembers every update."""

    def __init__(self):
        super().__init__()
        self.updates: list[tuple] = []

    def update(self, collection, query, update, upsert=False):
        """Record the update instead of queueing it."""
        self.updates.append((collection, query, update))


class StubLookupDB(NullDB):
    """`ended_session_status` returns a fixed answer and counts its calls."""

    def __init__(self, answer):
        super().__init__()
        self.answer = answer
        self.calls = 0

    async def ended_session_status(self, token, owner_dead=False):
        """Pretend to look the token up."""
        self.calls += 1
        return self.answer


class FakeSessionDocDB(DB):
    """A DB whose token -> session lookup returns `doc` (or raises it, if it is an exception)."""

    def __init__(self, doc, delay=0.0):
        super().__init__(uri="mongodb://unused")
        self.db = object()   # "connected"
        self.doc = doc
        self.delay = delay

    async def _session_of_token(self, token):
        """Return the canned session doc after `delay` seconds."""
        await asyncio.sleep(self.delay)
        if isinstance(self.doc, Exception):
            raise self.doc
        return self.doc


def test_hash_token_is_stable_and_not_the_token():
    """Same token -> same hash; the stored value never equals the token itself."""
    assert hash_token("abc") == hash_token("abc") != "abc"
    assert hash_token("abc") != hash_token("abd")


async def test_taking_a_seat_stores_only_the_token_hash():
    """The participant doc gets the token's hash, never the raw token."""
    db = RecordingDB()
    m = Manager(make_cfg("3h", min_wait=[10, 10]), db)
    _, seat, token = m.join(None)
    sets = [u for c, q, u in db.updates if c == "participants" and q == {"_id": seat.id} and "$set" in u]
    assert {"$set": {"token_hash": hash_token(token)}} in sets
    assert token not in repr(db.updates)
    m.shutdown()


async def test_known_or_missing_token_never_queries_the_db():
    """A token this process knows (or no token) is decided in memory."""
    db = StubLookupDB("interrupted")
    m = Manager(make_cfg("3h", min_wait=[10, 10]), db)
    _, _, token = m.join(None)
    assert await m.ended_reason(token) is None
    assert await m.ended_reason(None) is None
    assert db.calls == 0
    m.shutdown()


@pytest.mark.parametrize("answer", ["interrupted", "finished", None])
async def test_unknown_token_asks_the_db(answer):
    """A token from before a restart is looked up; the DB's answer is passed through."""
    db = StubLookupDB(answer)
    m = Manager(make_cfg("3h", min_wait=[10, 10]), db)
    assert await m.ended_reason("token-from-before-restart") == answer
    assert db.calls == 1
    m.shutdown()


@pytest.mark.parametrize("doc, expected", [
    ({"status": "finished"}, "finished"),
    ({"status": "interrupted", "interrupted_in": "running"}, "interrupted"),
    ({"status": "interrupted", "interrupted_in": "waiting"}, None),   # only waited: may join a new session
    ({"status": "running"}, None),     # seat was released and re-taken in this process
    (None, None),                      # unknown token
    (RuntimeError("db down"), None),   # lookup failure -> treat as a new arrival
])
async def test_ended_session_status_mapping(doc, expected):
    """Only a session that was running when interrupted, or one that finished, blocks a rejoin."""
    assert await FakeSessionDocDB(doc).ended_session_status("t") == expected


@pytest.mark.parametrize("doc, expected", [
    ({"status": "running"}, "interrupted"),   # dead worker, survivor has not marked it yet
    ({"status": "waiting"}, None),            # only waited: join a new session
    ({"status": "finished"}, "finished"),
])
async def test_dead_owner_running_session_counts_as_interrupted(doc, expected):
    """With the owner known to be dead, "running" in the DB can only be a session nobody runs any more."""
    assert await FakeSessionDocDB(doc).ended_session_status("t", owner_dead=True) == expected


async def test_slow_lookup_falls_back_to_new_arrival(monkeypatch):
    """A DB slower than LOOKUP_TIMEOUT does not hold up the participant."""
    monkeypatch.setattr(db_module, "LOOKUP_TIMEOUT", 0.01)
    slow = FakeSessionDocDB({"status": "finished"}, delay=0.5)
    assert await slow.ended_session_status("t") is None


class CapturingCollection:
    """A Mongo collection that records `update_many` and `create_index` calls."""

    def __init__(self):
        self.updates: list[tuple] = []

    async def create_index(self, *args, **kwargs):
        """Accept the index."""

    async def update_many(self, query, update):
        """Record the call; report 2 modified docs."""
        self.updates.append((query, update))
        return type("Result", (), {"modified_count": 2})()


async def test_survivor_sweep_is_limited_to_sessions_created_before_the_death():
    """A survivor marking a dead worker's sessions passes a cutoff and records itself as detector."""
    db = DB(uri="mongodb://unused")
    sessions = CapturingCollection()
    db.db = {"sessions": sessions, "participants": CapturingCollection()}
    cutoff = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert await db.mark_interrupted("w2", detected_by="w1", before=cutoff) == 2
    query, update = sessions.updates[0]
    assert query["created_at"] == {"$lt": cutoff}
    assert {"worker": "w2"} in query["$or"]
    assert update[0]["$set"]["interrupted_detected_by"] == "w1"
    await db.mark_interrupted("w2")                       # own startup sweep: no cutoff, self as detector
    query, update = sessions.updates[1]
    assert "created_at" not in query and update[0]["$set"]["interrupted_detected_by"] == "w2"


async def test_without_a_db_nothing_is_marked_or_blocked():
    """Before connect() (or in tests) the sweep is a no-op and every token counts as new."""
    db = NullDB()
    assert await db.mark_interrupted("w1") == 0
    assert await db.ended_session_status("t") is None
