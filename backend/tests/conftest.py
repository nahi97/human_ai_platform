"""Shared test helpers: a config factory with tiny durations, a fake WebSocket, the repo's config path,
and several workers on one fake Redis server (fakeredis)."""
import asyncio
from pathlib import Path

import fakeredis
import pytest

from app.config import Config  # importable via `pythonpath = .` in pytest.ini
from app.db import NullDB
from app.lobby import Manager
from app.shared import OPEN, SharedLobby

REPO_CONFIG = Path(__file__).resolve().parents[2] / "config.yml"


def make_cfg(condition="3h", **durations) -> Config:
    """Valid config for `condition` with near-zero durations; keyword args override single durations."""
    d = {"starting": 0.01, "chat": 0.05, "vote": 0.05, "round_result": 0.01,
         "waiting_grace": 0.05, "min_wait": [0, 0]}
    d.update(durations)
    return Config.model_validate({
        "active_condition": condition,
        "conditions": {"3h": ["human"] * 3, "2h1ai": ["human", "human", "ai"], "1h2ai": ["human", "ai", "ai"]},
        "rounds": 2,
        "durations": d,
        "feedback": "tally",
        # Persona texts contain spaces, so they can never appear by chance inside a random token
        # (the leak test searches every payload for them).
        "ai": {"personas": [{"name": "test persona one", "style": "style one"},
                            {"name": "test persona two", "style": "style two"}]},
    })


class FakeWS:
    """Stand-in for a FastAPI WebSocket: records what is sent and the close code."""

    def __init__(self):
        self.sent: list[dict] = []
        self.closed_with: int | None = None

    async def send_json(self, data):
        """Record `data`; fail like a real socket once closed."""
        if self.closed_with is not None:
            raise RuntimeError("closed")
        self.sent.append(data)

    async def close(self, code=1000):
        """Remember the close code."""
        self.closed_with = code


@pytest.fixture
def cfg():
    """Default test config (3 humans, tiny durations)."""
    return make_cfg()


# ------------------------------------------------------------------ several workers, one fake Redis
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


def make_worker(server, worker, condition="3h", db=None, **durations):
    """A Manager for `worker` using the shared waiting room, with background work started."""
    m = Manager(make_cfg(condition, **durations), db or NullDB(), shared=make_lobby(server, worker))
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


async def server_list(lob):
    """Everything in the shared open-seat list."""
    return await lob.r.lrange(OPEN, 0, -1)
