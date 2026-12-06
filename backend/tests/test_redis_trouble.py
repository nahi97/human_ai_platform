"""Redis trouble (fakeredis): no automatic retries, the seat audit, arrivals despite a failed write, and no
dead-worker verdicts right after Redis was unreachable or lost its keys.

Each test reproduces something seen when Redis was frozen or crashed during a load test
(see docs/decisions.md). The audit is called directly, twice, because it only repairs what looked
wrong at two audits in a row; the reaper would do the same every 10 s.
"""
import asyncio

from conftest import hello, make_lobby, make_worker, server_list
from test_failover import MarkingDB

from app import lobby as lobby_module
from app.shared import connect


def seats_of(session, worker="w1"):
    """The Redis entries of a waiting 3-human session whose first seat is taken: seats 1 and 2."""
    return [f"{worker}|{session.id}|1", f"{worker}|{session.id}|2"]


async def audit(m):
    """One seat audit, as the reaper runs it every 10 s."""
    await m._audit_seats()   # pylint: disable=protected-access  # the reaper's step, run directly


async def audit_twice(m):
    """Two audits in a row: what looked wrong at both gets repaired."""
    await audit(m)
    await audit(m)


def test_client_never_retries_by_itself():
    """A retried command could run twice once Redis answers again (e.g. take two seats)."""
    client = connect("redis://redis:6379/0")
    options = client.connection_pool.connection_kwargs
    assert options["retry"]._retries == 0   # pylint: disable=protected-access  # no public getter
    assert options["socket_timeout"] == options["socket_connect_timeout"] == 5


async def test_a_worker_judges_only_after_beating_steadily_itself(server):
    """w2 is listed but its key is gone. w1 has only just (re)started beating: no verdict yet. Once w1
    has beaten without a gap for the required time, w2's silence counts."""
    w1, w2 = make_lobby(server, "w1"), make_lobby(server, "w2")
    await w2.heartbeat(5)
    await w2.r.delete("worker:w2:alive")
    await w1.heartbeat(5)
    assert await w1.clear_dead_workers(steady=0.2) == []
    await asyncio.sleep(0.25)
    await w1.heartbeat(5)                                 # a later beat keeps the start of the run
    assert await w1.clear_dead_workers(steady=0.2) == ["w2"]


async def test_a_gap_in_the_beats_starts_a_new_run(server):
    """After its key expired (this worker stalled, or Redis was down or restarted), the wait starts over."""
    w1, w2 = make_lobby(server, "w1"), make_lobby(server, "w2")
    await w2.heartbeat(5)
    await w2.r.delete("worker:w2:alive")
    await w1.heartbeat(0.1)
    await asyncio.sleep(0.15)                             # w1's own key expires: a gap
    await w1.heartbeat(5)
    assert await w1.clear_dead_workers(steady=0.1) == []


async def test_audit_offers_a_lost_seat_again(server):
    """A seat taken off the list by a call whose reply never arrived comes back, but only once it was
    missing at two audits in a row (the first audit may catch a normal hand-over)."""
    w1 = make_worker(server, "w1", min_wait=[10, 10])
    a = await hello(w1)
    lost, kept = seats_of(a.session)
    await w1.shared.r.lrem("lobby:open", 0, lost)
    await audit(w1)
    assert await server_list(w1.shared) == [kept]
    await audit(w1)
    assert await server_list(w1.shared) == [lost, kept]   # at the front: its session is older
    w1.shutdown()


async def test_audit_does_not_offer_a_seat_in_the_middle_of_a_hand_over(server):
    """Another worker took the seat off the list and an audit runs before it reserved the seat: missing
    at that one audit only. Offering it then would let a second participant take the same seat."""
    w1 = make_worker(server, "w1", min_wait=[10, 10])
    other = make_lobby(server, "w2")
    a = await hello(w1)
    seat, kept = seats_of(a.session)
    await other.r.lrem("lobby:open", 0, seat)             # taken by the other worker...
    await audit(w1)
    await other.reserve(("w1", a.session.id, "1"), "some-token-hash")   # ...and reserved a moment later
    await audit(w1)
    assert await server_list(w1.shared) == [kept]
    w1.shutdown()


async def test_audit_leaves_reserved_seats_alone(server):
    """A seat reserved for a participant on their way here is not free in Redis, and that is right."""
    w1 = make_worker(server, "w1", min_wait=[10, 10])
    other = make_lobby(server, "w2")
    a = await hello(w1)
    seat, kept = seats_of(a.session)
    await other.r.lrem("lobby:open", 0, seat)
    await other.reserve(("w1", a.session.id, "1"), "some-token-hash")
    await audit_twice(w1)
    assert await server_list(w1.shared) == [kept]
    w1.shutdown()


async def test_audit_removes_stale_and_duplicate_entries(server):
    """After Redis reloaded an old snapshot: seats of sessions that are gone, and seats listed twice."""
    w1 = make_worker(server, "w1", min_wait=[10, 10])
    a = await hello(w1)
    first, second = seats_of(a.session)
    await w1.shared.r.rpush("lobby:open", "w1|gone|1", first, "w2|other-worker|1")
    await audit_twice(w1)
    assert await server_list(w1.shared) == [first, second, "w2|other-worker|1"]   # another worker's: not ours to judge
    w1.shutdown()


async def test_audit_keeps_seats_of_a_session_being_created(server):
    """Seats are queued in Redis a moment before their session exists here: not stale."""
    w1 = make_worker(server, "w1", min_wait=[10, 10])
    w1._creating["new"] = asyncio.Event()   # pylint: disable=protected-access  # as _new_arrival does
    await w1.shared.r.rpush("lobby:open", "w1|new|1")
    await audit_twice(w1)
    assert await server_list(w1.shared) == ["w1|new|1"]
    w1.shutdown()


async def test_arrival_gets_its_seat_when_the_owner_note_fails(server):
    """Redis fails after the seat was taken in memory: the participant still gets it (with a token).
    Failing the arrival would leave the seat held by a token nobody has, and the session could not fill."""
    w1 = make_worker(server, "w1", min_wait=[10, 10])

    async def redis_down(*_args):
        raise ConnectionError("Redis went away")

    w1.shared.set_owner = redis_down
    a = await hello(w1)
    assert a.session is not None and a.new_token
    assert w1.by_token[a.new_token] == (a.session, a.seat)
    w1.shutdown()


async def test_no_verdict_right_after_the_alive_keys_lapsed(server, monkeypatch):
    """Redis restarted from an old snapshot: `workers` still lists w2, but every alive key is gone. w1 must
    give w2 one timeout to beat again before calling it dead."""
    monkeypatch.setattr(lobby_module, "REAP_EVERY", 0.01)
    db = MarkingDB()
    w1 = make_worker(server, "w1", db=db, worker_timeout=0.3)
    w2 = make_lobby(server, "w2")
    beating = asyncio.Event()
    beating.set()

    async def beat_like_a_worker():
        while True:
            await beating.wait()
            await w2.heartbeat(0.3)
            await asyncio.sleep(0.05)

    task = asyncio.create_task(beat_like_a_worker())
    await asyncio.sleep(0.4)                              # both steady; w1 may judge by now
    beating.clear()
    await w1.shared.r.delete("worker:w1:alive", "worker:w2:alive")   # the restart
    await asyncio.sleep(0.15)                             # w2 has not beaten again yet
    beating.set()
    await asyncio.sleep(0.4)
    assert not db.marked
    assert await w2.r.smembers("workers") == {"w1", "w2"}
    task.cancel()
    w1.shutdown()


async def test_seats_of_a_worker_whose_key_lapsed_are_put_back(server):
    """Right after Redis came back, w2's key is missing until its next beat. An arrival at w1 skips w2's
    seats (no redirect to a worker that may be dead) but puts them back at the front, oldest first."""
    w1 = make_worker(server, "w1", min_wait=[10, 10])
    w2 = make_worker(server, "w2", min_wait=[10, 10])
    await asyncio.sleep(0.01)
    old = await hello(w2)
    await w2.shared.r.delete("worker:w2:alive")
    a = await w1.arrive(None)
    assert a.redirect is None and a.session in w1.sessions
    assert await server_list(w1.shared) == seats_of(old.session, "w2") + seats_of(a.session)
    w1.shutdown()
    w2.shutdown()


async def test_seats_of_a_worker_declared_dead_are_not_put_back(server):
    """Declared dead between taking and putting back: its seats must stay gone."""
    w1 = make_lobby(server, "w1")
    await w1.heartbeat(5)
    await w1.put_back([("w2", "s", "1"), ("w1", "t", "2")])
    assert await server_list(w1) == ["w1|t|2"]


async def test_a_failed_heartbeat_is_retried_soon(server, monkeypatch):
    """When Redis comes back, a worker must beat again quickly: until then the others skip its seats."""
    monkeypatch.setattr(lobby_module, "RETRY_BEAT", 0.05)
    w1 = make_worker(server, "w1", worker_timeout=5)          # normally a beat every 1 s
    beats = []
    beat = w1.shared.heartbeat

    async def fails_first(timeout):
        beats.append(asyncio.get_running_loop().time())
        if len(beats) == 1:
            raise ConnectionError("Redis went away")
        return await beat(timeout)

    w1.shared.heartbeat = fails_first
    await asyncio.sleep(1.2)                                  # the beat already sleeping when patched
    await asyncio.sleep(0.2)
    assert len(beats) >= 2 and beats[1] - beats[0] < 0.5
    w1.shutdown()


async def test_seats_are_audited_at_once_when_redis_is_back(server, monkeypatch):
    """Redis restarted from an older snapshot that lacks a waiting seat. The first beat that works again
    puts it back right away; the participants who waited to retry are about to arrive all at once."""
    monkeypatch.setattr(lobby_module, "RETRY_BEAT", 0.05)
    w1 = make_worker(server, "w1", min_wait=[10, 10], worker_timeout=0.25)   # beats every 0.05 s
    a = await hello(w1)
    lost, kept = seats_of(a.session)
    beat = w1.shared.heartbeat
    down = True

    async def redis_down_then_back(timeout):
        if down:
            raise ConnectionError("Redis went away")
        return await beat(timeout)

    w1.shared.heartbeat = redis_down_then_back
    await asyncio.sleep(0.1)
    await w1.shared.r.lrem("lobby:open", 0, lost)          # the older snapshot lacks it
    down = False
    await asyncio.sleep(0.2)
    assert await server_list(w1.shared) == [lost, kept]
    w1.shutdown()
