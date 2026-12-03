"""Session state machine: phase order, rounds, chat and vote rules, failure isolation."""
import asyncio

from conftest import make_cfg

from app.db import DB, NullDB
from app.session import Phase, Session


def new_session(cfg, phases=None):
    """Session on a NullDB; if `phases` is given, each new (phase, round) is appended to it."""
    def notify(s):
        """Record a phase change (notify is also called for other updates)."""
        if phases is not None and (not phases or phases[-1] != (s.phase, s.round)):
            phases.append((s.phase, s.round))
    return Session(cfg, NullDB(), notify)


def fill(session):
    """Put a human in every human seat."""
    for i, seat in enumerate(session.human_seats):
        session.occupy(seat, f"tok{i}")


async def wait_for_phase(session, phase, timeout=2.0):
    """Wait until the session reaches `phase`; fail after `timeout` seconds."""
    async def poll():
        """Check the phase every 2 ms."""
        while session.phase != phase:
            await asyncio.sleep(0.002)
    await asyncio.wait_for(poll(), timeout)


async def test_full_state_machine_sequence():
    """Phases run in the specified order, with no ROUND_RESULT after the final round."""
    phases = []
    s = new_session(make_cfg(), phases)
    assert s.phase == Phase.WAITING
    fill(s)
    await wait_for_phase(s, Phase.RESULTS)
    assert phases == [
        (Phase.STARTING, 0),
        (Phase.DISCUSSION, 1), (Phase.VOTING, 1), (Phase.ROUND_RESULT, 1),
        (Phase.DISCUSSION, 2), (Phase.VOTING, 2),   # no ROUND_RESULT after the final round
        (Phase.RESULTS, 2),
    ]
    assert len(s.tallies) == 2 and s.result is not None
    assert sorted(seat.label for seat in s.seats) == ["A", "B", "C"]


async def test_rounds_from_config():
    """The number of rounds comes from the config."""
    cfg = make_cfg()
    cfg.rounds = 3
    phases = []
    s = new_session(cfg, phases)
    fill(s)
    await wait_for_phase(s, Phase.RESULTS)
    assert [p for p, _ in phases].count(Phase.VOTING) == 3
    assert [p for p, _ in phases].count(Phase.ROUND_RESULT) == 2


async def test_chat_and_vote_rules_and_early_vote_end():
    """Chat only in DISCUSSION (trimmed, capped); votes only in VOTING, final, self-votes allowed;
    the vote phase ends as soon as all 3 have voted."""
    s = new_session(make_cfg(chat=0.2, vote=5))
    fill(s)
    await wait_for_phase(s, Phase.DISCUSSION)
    a, b, c = s.seats
    assert s.cast_vote(a, "B") is False            # not in VOTING
    assert s.post_message(a, "  hi there  ")["text"] == "hi there"
    assert s.post_message(a, "   ") is None        # empty
    assert len(s.post_message(b, "x" * 999)["text"]) == 300

    await wait_for_phase(s, Phase.VOTING)
    assert s.post_message(a, "late") is None       # chat closed
    assert s.cast_vote(a, "Z") is False            # invalid target
    assert s.cast_vote(a, a.label) is True         # self-vote allowed
    assert s.cast_vote(a, b.label) is False        # votes are final
    s.cast_vote(b, a.label)
    t0 = asyncio.get_running_loop().time()
    s.cast_vote(c, a.label)                        # all 3 voted -> phase ends early
    await wait_for_phase(s, Phase.ROUND_RESULT, timeout=1)
    assert asyncio.get_running_loop().time() - t0 < 1
    assert s.tallies[0][a.label] == 3


async def test_missing_votes_are_abstentions():
    """Nobody votes: tallies are all zero and the result falls back to the random draw."""
    s = new_session(make_cfg())
    fill(s)
    await wait_for_phase(s, Phase.RESULTS)
    assert s.tallies == [{"A": 0, "B": 0, "C": 0}] * 2
    assert s.result["rule"] == "random_draw"


async def test_failing_db_never_stops_a_session():
    """Every DB write fails, yet the session runs to RESULTS and each write was attempted."""
    # pylint: disable=protected-access  # the test wires DB internals to a broken collection
    class BrokenColl:
        """A MongoDB collection whose writes always fail."""

        async def insert_one(self, *_a):
            """Fail like an unreachable server."""
            raise ConnectionError("mongo down")

        async def update_one(self, *_a, **_k):
            """Fail like an unreachable server."""
            raise ConnectionError("mongo down")

    db = DB()
    db.db = {"sessions": BrokenColl(), "participants": BrokenColl(), "messages": BrokenColl(), "votes": BrokenColl()}
    db._queue = asyncio.Queue()
    db._writer = asyncio.create_task(db._drain())
    s = Session(make_cfg(), db, lambda _s: None)
    fill(s)
    await wait_for_phase(s, Phase.DISCUSSION)
    s.post_message(s.seats[0], "hello")
    await wait_for_phase(s, Phase.RESULTS)
    await asyncio.wait_for(db._queue.join(), 1)    # every write was attempted and failed
    db._writer.cancel()


async def test_ai_seats_get_personas_and_failing_agent_does_not_break_session():
    """AI seats get a persona, and agents that crash don't stop the session."""
    class Boom:
        """An agent that crashes in every phase."""

        async def discuss(self, _r):
            """Crash during the discussion."""
            raise RuntimeError("llm down")

        async def vote(self, _r):
            """Crash during the vote."""
            raise RuntimeError("llm down")

    s = Session(make_cfg("1h2ai"), NullDB(), lambda _s: None, agent_factory=lambda sess, seat: Boom())
    assert all(seat.persona for seat in s.seats if seat.is_ai)
    s.occupy(s.human_seats[0], "t")
    await wait_for_phase(s, Phase.RESULTS)
    assert len(s.agents) == 2
