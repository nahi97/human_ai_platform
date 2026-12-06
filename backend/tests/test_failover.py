"""A worker that dies for good (fakeredis): heartbeats, clean-up by a survivor, no redirects to the dead."""
import asyncio

from conftest import hello, join_via, make_cfg, make_lobby, make_worker, server_list

from app import lobby as lobby_module
from app.db import NullDB
from app.lobby import Manager


class MarkingDB(NullDB):
    """Records `mark_interrupted` calls; `ended_session_status` gives a fixed answer and records
    whether the caller said the owner is dead."""

    def __init__(self, ended=None):
        super().__init__()
        self.marked: list[tuple] = []
        self.ended = ended
        self.asked_owner_dead: list[bool] = []

    async def mark_interrupted(self, worker, detected_by=None, before=None):
        """Remember who was marked, by whom."""
        self.marked.append((worker, detected_by, before))
        return 1

    async def ended_session_status(self, token, owner_dead=False):
        """Pretend the token's session is in this state."""
        self.asked_owner_dead.append(owner_dead)
        return self.ended


async def kill(m):
    """Stop worker `m` like a crash: its tasks stop and its heartbeat key is gone (expired)."""
    m.shutdown()
    await m.shared.r.delete(f"worker:{m.worker}:alive")


# ------------------------------------------------------------------ SharedLobby
async def test_first_heartbeat_registers_later_ones_do_not(server):
    """The first beat adds the worker to the list; later beats find it there."""
    w1 = make_lobby(server, "w1")
    assert await w1.heartbeat(5) is True
    assert await w1.heartbeat(5) is False
    assert await w1.is_alive("w1") and not await w1.is_alive("w2")


async def test_heartbeat_expires(server):
    """Without new beats, a worker stops counting as alive after its timeout."""
    w1 = make_lobby(server, "w1")
    await w1.heartbeat(0.05)
    await asyncio.sleep(0.1)
    assert not await w1.is_alive("w1")


async def test_dead_worker_is_cleared_exactly_once(server):
    """Two survivors notice the same dead worker at once: exactly one of them cleans up (and so
    marks its sessions); its seats and reservations are gone, the survivors' seats stay."""
    w1, w2, w3 = (make_lobby(server, w) for w in ("w1", "w2", "w3"))
    for w in (w1, w2, w3):
        await w.heartbeat(5)
    await w2.offer_seats("s2", ["1", "2"])
    await w1.offer_seats("s1", ["1"])
    await w3.reserve(("w2", "s2", "0"), "h")
    await w2.r.delete("worker:w2:alive")                 # w2 stops beating; its key expires
    # steady=0: the survivors may judge at once (the wait after their own start is tested elsewhere)
    results = await asyncio.gather(w1.clear_dead_workers(0), w3.clear_dead_workers(0))
    assert sorted(results) == [[], ["w2"]]
    assert await server_list(w1) == ["w1|s1|1"]
    assert await w1.r.exists("lobby:pending:w2") == 0
    assert await w1.r.smembers("workers") == {"w1", "w3"}


async def test_live_worker_is_never_cleared(server):
    """A worker whose heartbeat has not expired keeps its seats."""
    w1, w2 = make_lobby(server, "w1"), make_lobby(server, "w2")
    await w1.heartbeat(5)
    await w2.heartbeat(5)
    await w2.offer_seats("s2", ["1"])
    assert await w1.clear_dead_workers(0) == []
    assert await server_list(w1) == ["w2|s2|1"]


# ------------------------------------------------------------------ Managers
async def test_survivor_marks_the_dead_workers_sessions(server, monkeypatch):
    """When w2 stops beating, w1 removes w2's seats and flags w2's sessions in the DB (only once)."""
    monkeypatch.setattr(lobby_module, "REAP_EVERY", 0.02)
    db = MarkingDB()
    w1 = make_worker(server, "w1", db=db, worker_timeout=0.3)
    w2 = make_worker(server, "w2", worker_timeout=0.3, min_wait=[10, 10])
    await asyncio.sleep(0.01)
    await hello(w2)                                       # w2 has a waiting session, seats queued
    await kill(w2)
    await asyncio.sleep(0.6)                              # w1 judges others once it has beaten for 0.3 s
    assert [(w, by) for w, by, _ in db.marked] == [("w2", "w1")]
    assert db.marked[0][2] is not None                    # only sessions created before the death
    assert await server_list(w1.shared) == []
    w1.shutdown()


async def test_arrival_skips_seats_of_a_dead_worker(server):
    """Before the clean-up has run, a seat of a dead worker is dropped, not redirected to."""
    workers = {"w1": make_worker(server, "w1", min_wait=[10, 10]),
               "w2": make_worker(server, "w2", min_wait=[10, 10])}
    await asyncio.sleep(0.01)
    await hello(workers["w2"])
    await kill(workers["w2"])
    a = await workers["w1"].arrive(None)
    assert a.redirect is None and a.session in workers["w1"].sessions
    workers["w1"].shutdown()


async def test_participant_of_a_dead_worker_is_told_interrupted(server):
    """A participant whose worker died is not redirected back to it; the DB answer is used instead."""
    db = MarkingDB(ended="interrupted")
    w1 = make_worker(server, "w1", db=db)
    w2 = make_worker(server, "w2", min_wait=[10, 10])
    await asyncio.sleep(0.01)
    _, token, at = await join_via(w2, {"w1": w1, "w2": w2})
    assert at is w2
    assert (await w1.arrive(token)).redirect == "w2"      # alive: sent back to its worker
    await kill(w2)
    assert (await w1.arrive(token)).ended == "interrupted"
    assert db.asked_owner_dead == [True]                  # "running" in the DB must count as interrupted
    w1.shutdown()


async def test_participant_of_a_dead_worker_that_only_waited_gets_a_new_seat(server):
    """Their session never started, so they simply join a new one."""
    w1 = make_worker(server, "w1", min_wait=[10, 10])
    w2 = make_worker(server, "w2", min_wait=[10, 10])
    await asyncio.sleep(0.01)
    _, token, _ = await join_via(w2, {"w1": w1, "w2": w2})
    await kill(w2)
    a = await w1.arrive(token)
    assert a.session in w1.sessions and a.new_token and a.new_token != token
    w1.shutdown()


async def test_worker_wrongly_declared_dead_offers_its_seats_again(server):
    """A worker that only stalled finds itself removed on its next beat and re-offers its waiting seats."""
    w1 = make_worker(server, "w1", min_wait=[10, 10], worker_timeout=0.1)   # beats every 0.02 s
    other = make_lobby(server, "w2")
    await other.heartbeat(5)                              # a judging worker is beating itself
    await asyncio.sleep(0.01)
    a = await hello(w1)
    resume = asyncio.Event()
    beat = w1.shared.heartbeat

    async def stalled_beat(timeout):
        await resume.wait()
        return await beat(timeout)

    w1.shared.heartbeat = stalled_beat                    # the next beat hangs: a stalled worker
    await asyncio.sleep(0.15)                             # longer than the timeout
    assert await other.clear_dead_workers(0) == ["w1"]
    assert await server_list(other) == []
    resume.set()                                          # it wakes up again
    await asyncio.sleep(0.05)
    assert sorted(await server_list(other)) == [f"w1|{a.session.id}|1", f"w1|{a.session.id}|2"]
    assert await other.r.smembers("workers") == {"w1", "w2"}   # w1 listed again
    w1.shutdown()


async def test_without_redis_there_is_no_heartbeat():
    """Single process: start() runs no background Redis work."""
    m = Manager(make_cfg("3h"), NullDB())
    m.start()
    assert m._heart is None and m._reaper is None   # pylint: disable=protected-access  # checking internals
    m.shutdown()
