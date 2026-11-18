import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Config  # noqa: E402

REPO_CONFIG = Path(__file__).resolve().parents[2] / "config.yml"


def make_cfg(condition="3h", **durations) -> Config:
    d = {"starting": 0.01, "chat": 0.05, "vote": 0.05, "round_result": 0.01,
         "waiting_grace": 0.05, "min_wait": [0, 0]}
    d.update(durations)
    return Config.model_validate({
        "active_condition": condition,
        "conditions": {"3h": ["human"] * 3, "2h1ai": ["human", "human", "ai"], "1h2ai": ["human", "ai", "ai"]},
        "rounds": 2,
        "durations": d,
        "feedback": "tally",
        "ai": {"personas": [{"name": "p1", "style": "s1"}, {"name": "p2", "style": "s2"}]},
    })


class FakeWS:
    def __init__(self):
        self.sent: list[dict] = []
        self.closed_with: int | None = None

    async def send_json(self, data):
        if self.closed_with is not None:
            raise RuntimeError("closed")
        self.sent.append(data)

    async def close(self, code=1000):
        self.closed_with = code


@pytest.fixture
def cfg():
    return make_cfg()
