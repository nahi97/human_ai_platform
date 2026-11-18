import asyncio

from app.db import NullDB
from app.lobby import Manager
from app.protocol import CLOSE_REPLACED
from app.session import Phase
from conftest import FakeWS, make_cfg


async def connect(m, token=None):
    session, seat, new = m.join(token)
    ws = FakeWS()
    await m.attach(session, seat, ws)
    return session, seat, new or token, ws


async def test_humans_fill_oldest_session_then_new_one():
    m = Manager(make_cfg("3h", min_wait=[10, 10]), NullDB())
    s1 = [await connect(m) for _ in range(3)]
    assert {x[0] for x in s1} == {s1[0][0]}          # all in the same session
    s4 = await connect(m)
    assert s4[0] is not s1[0][0]                      # 4th human -> new session
    m.shutdown()


async def test_reconnect_with_token_keeps_seat():
    m = Manager(make_cfg("3h", min_wait=[10, 10]), NullDB())
    sess, seat, tok, ws = await connect(m)
    m.detach(sess, seat, ws)
    sess2, seat2, tok2, _ = await connect(m, tok)
    assert (sess2, seat2, tok2) == (sess, seat, tok)
    m.shutdown()


async def test_grace_period_frees_seat_for_next_arrival():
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
    m = Manager(make_cfg("3h", min_wait=[10, 10], waiting_grace=0.05), NullDB())
    sess, seat, tok, ws = await connect(m)
    m.detach(sess, seat, ws)
    await connect(m, tok)
    await asyncio.sleep(0.1)
    assert seat.token == tok
    m.shutdown()


async def test_minimum_wait_delays_start():
    m = Manager(make_cfg("1h2ai", min_wait=[0.15, 0.15]), NullDB())
    sess, *_ = await connect(m)
    await asyncio.sleep(0.05)
    assert sess.phase == Phase.WAITING                # lone human not matched instantly
    await asyncio.sleep(0.2)
    assert sess.phase != Phase.WAITING
    m.shutdown()


async def test_min_wait_is_redrawn_when_session_empties():
    m = Manager(make_cfg("1h2ai", min_wait=[0.15, 0.15], waiting_grace=0.01), NullDB())
    sess, seat, tok, ws = await connect(m)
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
    m = Manager(make_cfg("3h", min_wait=[10, 10]), NullDB())
    sess, seat, tok, old_ws = await connect(m)
    _, _, _, new_ws = await connect(m, tok)
    assert old_ws.closed_with == CLOSE_REPLACED
    assert m.sockets[seat.id] is new_ws
    m.detach(sess, seat, old_ws)                      # old socket's handler exits
    assert m.sockets[seat.id] is new_ws and seat.connected
    m.shutdown()
