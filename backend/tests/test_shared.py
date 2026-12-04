"""Several workers sharing one waiting room in Redis (fakeredis): matching, redirects, hand-over, cleanup."""
import asyncio

import fakeredis
import pytest
from conftest import FakeWS, make_cfg

from app import lobby as lobby_module
from app import shared as shared_module
from app.db import NullDB, hash_token
from app.lobby import Manager
from app.session import Phase
from app.shared import OPEN, SharedLobby


@pytest.fixture(name="server")
def fixture_server():
    """One fake Redis server that all workers in a test talk to."""
    return fakeredis.FakeServer()


def make_lobby(server, worker):
    """A worker's SharedLobby on its own connection to the shared fake server.

    fakeredis answers without ever yielding, so concurrent workers would never interleave. Real Redis
    is a network round trip, so every command here first lets other tasks run; races can show up.
    """
    client = fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
    send = client.execute_command

    async def network_like(*args, **options):
        await asyncio.sleep(0)
        return await send(*args, **options)

    client.execute_command = network_like
    return SharedLobby(client, worker)


def make_worker(server, worker, condition="3h", **durations):
    """A Manager for `worker` using the shared waiting room, with background work started."""
    m = Manager(make_cfg(condition, **durations), NullDB(), shared=make_lobby(server, worker))
    m.start()
    return m


async def hello(m, token=None):
    """Send a `hello` to worker `m`; if it seats the participant, attach a fake socket."""
    arrival = await m.arrive(token)
    if arrival.session:
        await m.attach(arrival.session, arrival.seat, FakeWS())
    return arrival


async def join_via(entry_worker, workers, token=None):
    """Like a browser: hello at `entry_worker`, follow one redirect. Returns (arrival, token, worker)."""
    a = await hello(entry_worker, token)
    token = a.new_token or token
    if a.redirect:
        target = workers[a.redirect]
        a = await hello(target, token)
        return a, token, target
    return a, token, entry_worker


# ------------------------------------------------------------------ SharedLobby itself
async def take(lob):
    """Take the oldest free seat without queueing a new session."""
    return await lob.take_or_queue("unused", [])


async def test_seats_come_out_oldest_first(server):
    """New sessions queue at the back; a seat freed again jumps to the front."""
    lob = make_lobby(server, "w1")
    await lob.offer_seats("s1", ["1", "2"])
    await lob.offer_seats("s2", ["1"])
    await lob.offer_seats("s0", ["2"], front=True)
    assert [await take(lob) for _ in range(5)] == [
        ("w1", "s0", "2"), ("w1", "s1", "1"), ("w1", "s1", "2"), ("w1", "s2", "1"), None]


async def test_take_or_queue_is_one_step(server):
    """Finding no seat and queueing the new session's seats happen together, so the next worker
    sees those seats instead of also finding an empty lobby (the race that split groups)."""
    w1, w2 = make_lobby(server, "w1"), make_lobby(server, "w2")
    assert await w1.take_or_queue("s1", ["1", "2"]) is None        # empty: s1's seats queued
    assert await w2.take_or_queue("s2", ["1", "2"]) == ("w1", "s1", "1")
    assert await server_list(w1) == ["w1|s1|2"]                     # s2 was never queued


async def test_reservation_is_claimed_only_on_its_worker(server):
    """The seat's own worker claims it once; another worker cannot consume it."""
    w1, w2 = make_lobby(server, "w1"), make_lobby(server, "w2")
    await w2.reserve(("w1", "s1", "a"), "h")
    assert await w2.reserved_worker("h") == "w1" and await w2.owner_of("h") == "w1"
    assert await w2.claim("h") is None                 # wrong worker: untouched
    assert await w1.claim("h") == ("s1", "a")
    assert await w1.claim("h") is None                 # only once


async def test_expired_reservation_cannot_be_claimed(server, monkeypatch):
    """The reaper takes back a reservation past its deadline; a late claim then fails."""
    monkeypatch.setattr(shared_module, "RESERVATION_TTL", -1)
    w1 = make_lobby(server, "w1")
    await w1.reserve(("w1", "s1", "a"), "h")
    assert await w1.expired() == [("s1", "a")]
    assert await w1.claim("h") is None


async def test_reset_removes_only_own_leftovers(server):
    """A restarting worker drops its stale seats and reservations, not those of other workers."""
    w1, w2 = make_lobby(server, "w1"), make_lobby(server, "w2")
    await w1.offer_seats("s1", ["a"])
    await w2.offer_seats("s2", ["b"])
    await w2.reserve(("w1", "s1", "c"), "h")
    await w1.reset_worker()
    assert await server_list(w1) == ["w2|s2|b"]
    assert await w1.expired() == []


async def server_list(lob):
    """Everything in the shared open-seat list."""
    return await lob.r.lrange(OPEN, 0, -1)


# ------------------------------------------------------------------ two workers
async def test_simultaneous_arrivals_form_one_group(server):
    """Humans arriving at the same moment on different workers still end up in one session."""
    workers = {"w1": make_worker(server, "w1"), "w2": make_worker(server, "w2"), "w3": make_worker(server, "w3")}
    entry = [workers["w1"], workers["w2"], workers["w3"]] * 2
    results = await asyncio.gather(*(join_via(e, workers) for e in entry))   # 6 humans = 2 groups of 3
    sessions = {a.session for a, _, _ in results}
    assert len(sessions) == 2
    assert all(sum(a.session is s for a, _, _ in results) == 3 for s in sessions)
    for m in workers.values():
        m.shutdown()


async def test_arrivals_at_different_workers_share_one_session(server):
    """Three humans arriving at alternating workers end up together on the worker that owns the session."""
    workers = {"w1": make_worker(server, "w1"), "w2": make_worker(server, "w2")}
    first, _, _ = await join_via(workers["w1"], workers)
    second, _, at2 = await join_via(workers["w2"], workers)
    third, _, at3 = await join_via(workers["w2"], workers)
    assert at2 is workers["w1"] and at3 is workers["w1"]
    assert first.session is second.session is third.session
    assert len({first.seat.id, second.seat.id, third.seat.id}) == 3
    await asyncio.sleep(0.05)
    assert first.session.phase != Phase.WAITING        # full -> started
    assert not workers["w2"].sessions                  # nothing ran on w2
    for m in workers.values():
        m.shutdown()


async def test_claim_waits_for_a_session_still_being_created(server):
    """A client sent to w1 for a seat of a session w1 has queued but not yet created (its Redis reply
    still in flight) waits for it instead of losing the seat (found by the two-worker load test)."""
    workers = {"w1": make_worker(server, "w1", min_wait=[10, 10]), "w2": make_worker(server, "w2")}
    w1 = workers["w1"]
    reply_in_flight = asyncio.Event()
    original = w1.shared.take_or_queue

    async def slow_reply(*args):
        result = await original(*args)
        if result is None:                       # seats queued in Redis, session not created yet
            await reply_in_flight.wait()
        return result

    w1.shared.take_or_queue = slow_reply
    creator = asyncio.create_task(w1.arrive(None))
    await asyncio.sleep(0.01)
    other = asyncio.create_task(join_via(workers["w2"], workers))   # takes the queued seat, sent to w1
    await asyncio.sleep(0.01)
    reply_in_flight.set()
    first, (second, _, _) = await creator, await other
    assert second.session is first.session
    for m in workers.values():
        m.shutdown()


async def test_same_worker_waits_for_its_own_session_being_created(server):
    """Same race on ONE worker: a second arrival there takes a queued seat of the session the first
    arrival is still creating. It must wait for it, not discard the seat (found by the load test)."""
    w1 = make_worker(server, "w1", min_wait=[10, 10])
    reply_in_flight = asyncio.Event()
    original = w1.shared.take_or_queue
    calls = 0

    async def slow_first_reply(*args):
        nonlocal calls
        calls += 1
        result = await original(*args)
        if calls == 1:                           # the first arrival's seats are queued, no session yet
            await reply_in_flight.wait()
        return result

    w1.shared.take_or_queue = slow_first_reply
    creator = asyncio.create_task(w1.arrive(None))
    await asyncio.sleep(0.01)
    other = asyncio.create_task(w1.arrive(None))
    await asyncio.sleep(0.01)
    reply_in_flight.set()
    first, second = await creator, await other
    assert second.session is first.session
    assert len(w1.sessions) == 1
    w1.shutdown()


async def test_new_session_on_the_worker_that_finds_the_lobby_empty(server):
    """With no free seats anywhere, the arrival's own worker creates and owns the session."""
    workers = {"w1": make_worker(server, "w1"), "w2": make_worker(server, "w2")}
    a, _, at = await join_via(workers["w2"], workers)
    assert at is workers["w2"] and a.session in workers["w2"].sessions
    for m in workers.values():
        m.shutdown()


async def test_reconnect_at_the_wrong_worker_is_redirected(server):
    """A known participant landing on another worker is sent back to the owner and keeps the seat."""
    workers = {"w1": make_worker(server, "w1", min_wait=[10, 10]), "w2": make_worker(server, "w2")}
    a, token, _ = await join_via(workers["w1"], workers)
    wrong = await workers["w2"].arrive(token)
    assert wrong.redirect == "w1" and wrong.new_token is None
    back = await workers["w1"].arrive(token)
    assert (back.session, back.seat) == (a.session, a.seat)
    for m in workers.values():
        m.shutdown()


async def test_unclaimed_seat_goes_back_to_the_lobby(server, monkeypatch):
    """A client that never follows its redirect loses the reservation; the seat is offered again."""
    monkeypatch.setattr(shared_module, "RESERVATION_TTL", 0.05)
    monkeypatch.setattr(lobby_module, "REAP_EVERY", 0.02)
    workers = {"w1": make_worker(server, "w1", min_wait=[10, 10]),
               "w2": make_worker(server, "w2", min_wait=[10, 10])}
    owner, _, _ = await join_via(workers["w1"], workers)
    ghost = await workers["w2"].arrive(None)            # gets a redirect, never reconnects
    assert ghost.redirect == "w1"
    await asyncio.sleep(0.15)                           # reservation expires, reaper returns the seat
    late = await workers["w1"].arrive(ghost.new_token)  # too late: treated as a new arrival
    assert late.session is owner.session and late.new_token and late.new_token != ghost.new_token
    for m in workers.values():
        m.shutdown()


async def test_released_waiting_seat_is_offered_first(server):
    """A waiting human who leaves frees the seat at the front of the shared queue."""
    workers = {"w1": make_worker(server, "w1", min_wait=[10, 10], waiting_grace=0.02)}
    w1 = workers["w1"]
    a = await hello(w1)
    b = await hello(w1)
    w1.detach(b.session, b.seat, w1.sockets[b.seat.id])
    await asyncio.sleep(0.08)                           # grace period over
    assert b.seat.token is None
    assert (await server_list(w1.shared))[0] == f"w1|{a.session.id}|{a.session.seats.index(b.seat)}"
    w1.shutdown()


async def test_stale_own_seat_is_skipped(server):
    """A queued seat whose session this worker already dropped is skipped, not handed out."""
    w1 = make_worker(server, "w1", min_wait=[10, 10])
    a = await hello(w1)
    w1.forget(a.session)                                # its other two seats stay queued in Redis
    b = await hello(w1)
    assert b.session is not a.session and b.session in w1.sessions
    w1.shutdown()


async def test_only_human_seats_are_offered(server):
    """In 1h2ai the single human seat is taken at once, so nothing is queued."""
    w1 = make_worker(server, "w1", condition="1h2ai")
    await hello(w1)
    assert await server_list(w1.shared) == []
    w1.shutdown()


async def test_token_owner_is_stored_as_hash(server):
    """Redis only ever sees token hashes."""
    workers = {"w1": make_worker(server, "w1", min_wait=[10, 10]), "w2": make_worker(server, "w2")}
    await join_via(workers["w1"], workers)
    _, token, _ = await join_via(workers["w2"], workers)
    keys = await workers["w1"].shared.r.keys("*")
    assert f"token:{hash_token(token)}" in keys
    assert not any(token in k for k in keys)
    for m in workers.values():
        m.shutdown()
