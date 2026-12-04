"""Shared test helpers: a config factory with tiny durations, a fake WebSocket, the repo's config path."""
from pathlib import Path

import pytest

from app.config import Config  # importable via `pythonpath = .` in pytest.ini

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
