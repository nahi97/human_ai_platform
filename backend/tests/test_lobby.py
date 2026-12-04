"""Waiting room and connections: seat routing, reconnects, grace period, minimum wait, duplicate tabs."""
import asyncio

from conftest import FakeWS, make_cfg

from app.db import NullDB
from app.lobby import Manager
from app.protocol import CLOSE_REPLACED
from app.session import Phase


async def connect(m, token=None):
    """Join (or rejoin with `token`) and attach a fake socket. Returns (session, seat, token, ws)."""
    session, seat, new = m.join(token)
    ws = FakeWS()
    await m.attach(session, seat, ws)
    return session, seat, new or token, ws


async def test_humans_fill_oldest_session_then_new_one():
    """The first 3 humans share a session; the 4th opens a new one."""
    m = Manager(make_cfg("3h", min_wait=[10, 10]), NullDB())
    s1 = [await connect(m) for _ in range(3)]
    assert {x[0] for x in s1} == {s1[0][0]}          # all in the same session
    s4 = await connect(m)
    assert s4[0] is not s1[0][0]                      # 4th human -> new session
    m.shutdown()


async def test_reconnect_with_token_keeps_seat():
    """Reconnecting with the same token (page refresh) returns the same seat and no new token."""
    m = Manager(make_cfg("3h", min_wait=[10, 10]), NullDB())
    sess, seat, tok, ws = await connect(m)
    m.detach(sess, seat, ws)
    sess2, seat2, tok2, _ = await connect(m, tok)
    assert (sess2, seat2, tok2) == (sess, seat, tok)
    m.shutdown()


async def test_grace_period_frees_seat_for_next_arrival():
    """A disconnected waiting human keeps the seat during the grace period, then the next arrival gets it."""
    m = Manager(make_cfg("3h", min_wait=[10, 10], waiting_grace=0.05), NullDB())
    sess, seat, tok, ws = await connect(m)
    await connect(m)
    m.detach(sess, seat, ws)
    await asyncio.sleep(0.02)
    assert seat.token == tok                          # still held during grace
    await asyncio.sleep(0.08)
    assert seat.token is None and tok not in m.by_token
    newcomer = await connect(m)
    assert newcomer[0] is sess and newcomer[1] is seat   # freed seat refilled
    # the old token now gets a fresh seat in the same oldest session
    back = await connect(m, tok)
    assert back[0] is sess and back[2] != tok
    m.shutdown()


async def test_reconnect_within_grace_cancels_release():
    """Coming back before the grace period ends keeps the seat for good."""
    m = Manager(make_cfg("3h", min_wait=[10, 10], waiting_grace=0.05), NullDB())
    sess, seat, tok, ws = await connect(m)
    m.detach(sess, seat, ws)
    await connect(m, tok)
    await asyncio.sleep(0.1)
    assert seat.token == tok
    m.shutdown()


async def test_minimum_wait_delays_start():
    """A full session (here a lone human in 1h2ai) still waits out the minimum wait before starting."""
    m = Manager(make_cfg("1h2ai", min_wait=[0.15, 0.15]), NullDB())
    sess, *_ = await connect(m)
    await asyncio.sleep(0.05)
    assert sess.phase == Phase.WAITING                # lone human not matched instantly
    await asyncio.sleep(0.2)
    assert sess.phase != Phase.WAITING
    m.shutdown()


async def test_min_wait_is_redrawn_when_session_empties():
    """If a waiting session empties, the next arrival gets a fresh minimum wait, not an instant start."""
    m = Manager(make_cfg("1h2ai", min_wait=[0.15, 0.15], waiting_grace=0.01), NullDB())
    sess, seat, _, ws = await connect(m)
    m.detach(sess, seat, ws)
    await asyncio.sleep(0.25)                        # grace + old min wait both elapsed
    assert sess.phase == Phase.WAITING and sess.min_wait_until is None
    sess2, *_ = await connect(m)
    assert sess2 is sess
    await asyncio.sleep(0.05)
    assert sess.phase == Phase.WAITING                # fresh minimum wait applies
    await asyncio.sleep(0.2)
    assert sess.phase != Phase.WAITING
    m.shutdown()


async def test_seat_freed_during_min_wait_blocks_start_until_refilled():
    """A seat freed during the minimum wait stops the start until someone takes it."""
    m = Manager(make_cfg("3h", min_wait=[0.1, 0.1], waiting_grace=0.01), NullDB())
    conns = [await connect(m) for _ in range(3)]
    sess, seat, _, ws = conns[0]
    m.detach(sess, seat, ws)
    await asyncio.sleep(0.15)
    assert sess.phase == Phase.WAITING and sess.free_human_seat() is seat
    await connect(m)
    await asyncio.sleep(0.01)
    assert sess.phase != Phase.WAITING
    m.shutdown()


async def test_duplicate_tab_replaces_old_socket():
    """A second socket with the same token takes over; the old one is closed with CLOSE_REPLACED."""
    m = Manager(make_cfg("3h", min_wait=[10, 10]), NullDB())
    sess, seat, tok, old_ws = await connect(m)
    _, _, _, new_ws = await connect(m, tok)
    assert old_ws.closed_with == CLOSE_REPLACED
    assert m.sockets[seat.id] is new_ws
    m.detach(sess, seat, old_ws)                      # old socket's handler exits
    assert m.sockets[seat.id] is new_ws and seat.connected
    m.shutdown()


async def play_to_results(m):
    """Fill one 3-human session and wait until it reaches RESULTS (no chat, no votes)."""
    joined = [await connect(m) for _ in range(3)]
    session = joined[0][0]
    for _ in range(200):
        if session.phase == Phase.RESULTS:
            break
        await asyncio.sleep(0.01)
    assert session.phase == Phase.RESULTS
    return session, joined


async def test_finished_session_is_kept_then_forgotten():
    """A refresh during `results_keep` still shows the session; afterwards it is gone from memory."""
    m = Manager(make_cfg("3h", results_keep=0.15), NullDB())
    session, joined = await play_to_results(m)
    _, seat, tok, _ = joined[0]
    again = await connect(m, tok)                          # refresh on the results page
    assert again[0] is session and again[1] is seat
    await asyncio.sleep(0.3)
    assert session not in m.sessions
    assert all(t not in m.by_token for _, _, t, _ in joined)
    assert all(s.id not in m.sockets for s in session.seats)
    assert session.id not in m._flush and session.id not in m._forget   # pylint: disable=protected-access  # check nothing is left behind
    m.shutdown()


async def test_socket_closing_after_forget_is_harmless():
    """A results page still open when its session is forgotten can close without errors."""
    m = Manager(make_cfg("3h", results_keep=0.01), NullDB())
    session, joined = await play_to_results(m)
    await asyncio.sleep(0.05)
    assert session not in m.sessions
    for sess, seat, _, ws in joined:
        m.detach(sess, seat, ws)                           # no KeyError, nothing re-added
    assert not m.sockets
    m.shutdown()


async def test_forgotten_token_is_a_new_arrival_without_db():
    """Without a DB to say "finished", a token of a forgotten session simply gets a new seat."""
    m = Manager(make_cfg("3h", results_keep=0.01), NullDB())
    session, joined = await play_to_results(m)
    await asyncio.sleep(0.05)
    assert await m.ended_reason(joined[0][2]) is None
    back = await connect(m, joined[0][2])
    assert back[0] is not session and back[2] != joined[0][2]
    m.shutdown()


async def test_shutdown_cancels_pending_removals():
    """Server shutdown does not leave removal timers running."""
    m = Manager(make_cfg("3h", results_keep=60), NullDB())
    await play_to_results(m)
    pending = list(m._forget.values())                    # pylint: disable=protected-access  # inspect the timers
    assert pending
    m.shutdown()
    await asyncio.sleep(0)
    assert all(t.cancelled() or t.done() for t in pending)
