"""Load test: many fake participants in many parallel sessions, measuring how fast the server answers.

Usage (start the stack with short phases so sessions finish quickly):
  CONDITION=3h CHAT_SECONDS=20 VOTE_SECONDS=5 MIN_WAIT_SECONDS=0 docker compose up -d --build
  python scripts/load_test.py --condition 3h --sessions 50 [--url ws://localhost:3000/ws]

--condition must match the server's (the client cannot ask for it without leaking it); it sets how
many fake humans make up one session. Each fake human chats every --chat-interval seconds during
DISCUSSION and votes in every VOTING phase, until RESULTS.

Measured, in milliseconds on this machine's clock (send and receive happen here, so no clock skew):
  join    open the socket and send hello -> first snapshot arrives (including a redirect hop)
  echo    send a chat line -> own next snapshot contains it
  fanout  send a chat line -> another member of the same session sees it
  vote    send a vote -> first snapshot that reflects it (or shows the phase has moved on)
plus snapshot sizes (snapshots are full state, so they grow with the chat) and every failure.

The load generator and the server share this machine's CPU, so treat the numbers as an upper bound
on latency; for clean numbers, run the script on another machine. Watch the server with `docker stats`.
Requires: pip install websockets
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field

import websockets

HUMANS = {"3h": 3, "2h1ai": 2, "1h2ai": 1}


@dataclass
class Stats:  # pylint: disable=too-many-instance-attributes  # one list per metric, plain data
    """Everything the fake clients record, shared by all of them (one asyncio thread, so no locks)."""

    join: list[float] = field(default_factory=list)
    echo: list[float] = field(default_factory=list)
    fanout: list[float] = field(default_factory=list)
    vote: list[float] = field(default_factory=list)
    sizes: list[int] = field(default_factory=list)
    server_errors: Counter = field(default_factory=Counter)
    failures: list[str] = field(default_factory=list)
    finished: int = 0
    redirects: int = 0
    sent_at: dict[str, tuple[float, str]] = field(default_factory=dict)   # chat text -> (send time, sender)


def now_ms() -> float:
    """Monotonic clock in milliseconds (only differences are used)."""
    return time.perf_counter() * 1000


class FakeHuman:  # pylint: disable=too-few-public-methods,too-many-instance-attributes  # per-client state
    """One simulated participant: joins, chats on a timer, votes once per round, stops at RESULTS."""

    def __init__(self, name: str, args: argparse.Namespace, stats: Stats):
        self.name = name
        self.args = args
        self.stats = stats
        self.seen_ids: set[str] = set()
        self.voted: set[int] = set()
        self.vote_pending: tuple[float, int, str] | None = None   # (send time, round, target)
        self.next_chat = 0.0
        self.chat_no = 0
        self.stage = "waiting for its ramp-up slot"   # where it got stuck, for the failure report
        self.joined = False

    async def run(self, start_delay: float) -> None:
        """Wait for its slot in the ramp-up, then play one session; failures are recorded, not raised."""
        await asyncio.sleep(start_delay)
        try:
            await asyncio.wait_for(self._play(), timeout=self.args.timeout)
            self.stats.finished += 1
        except asyncio.TimeoutError:
            self.stats.failures.append(f"{self.name}: no RESULTS within {self.args.timeout}s ({self.stage})")
        except Exception as e:  # pylint: disable=broad-exception-caught  # count every failure kind, keep going
            self.stats.failures.append(f"{self.name}: {type(e).__name__} while {self.stage}: {e}")

    async def _play(self) -> None:
        """Connect, following redirects to the worker that holds the seat (like the browser does)."""
        t0 = now_ms()
        url, token = self.args.url, None
        for _ in range(4):
            hop = await self._connection(url, token, t0)
            if hop is None:
                return
            token, worker = hop
            self.stats.redirects += 1
            url = f"{self.args.url.rstrip('/')}/{worker}"
        raise RuntimeError("redirected too often")

    async def _connection(self, url: str, token: str | None, t0: float) -> tuple[str | None, str] | None:
        """One socket: wait for the next snapshot or chat tick, whichever comes first.

        Returns None at RESULTS, or (token, worker) when the server redirects this client.
        """
        self.stage = "connecting"
        async with websockets.connect(url, max_size=None) as ws:
            self.stage = "waiting for the first snapshot"
            await ws.send(json.dumps({"type": "hello", "token": token}))
            phase = ""
            while True:
                wait = None
                if phase == "DISCUSSION":
                    wait = max(0.0, self.next_chat - time.monotonic())
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=wait)
                except asyncio.TimeoutError:
                    await self._chat(ws)
                    continue
                msg = json.loads(raw)
                if msg["type"] == "welcome":
                    token = msg["token"]
                elif msg["type"] == "redirect":
                    return token, msg["worker"]
                elif msg["type"] == "error":
                    self.stats.server_errors[msg.get("code", "?")] += 1
                if msg["type"] != "snapshot":
                    continue
                if not self.joined:
                    self.stats.join.append(now_ms() - t0)
                    self.joined = True
                self.stats.sizes.append(len(raw))
                phase = msg["phase"]
                self.stage = f"in phase {phase}"
                if await self._on_snapshot(ws, msg):
                    return None

    async def _chat(self, ws) -> None:
        """Send one uniquely numbered chat line and schedule the next one."""
        self.chat_no += 1
        text = f"line {self.chat_no} from {self.name} {uuid.uuid4().hex[:6]}"
        self.stats.sent_at[text] = (now_ms(), self.name)
        await ws.send(json.dumps({"type": "chat", "text": text}))
        self.next_chat = time.monotonic() + self.args.chat_interval * random.uniform(0.7, 1.3)

    async def _on_snapshot(self, ws, snap: dict) -> bool:
        """Record latencies this snapshot proves, vote if it is time; True once RESULTS is reached."""
        t = now_ms()
        for m in snap["messages"]:
            if m["id"] in self.seen_ids:
                continue
            self.seen_ids.add(m["id"])
            sent = self.stats.sent_at.get(m["text"])
            if sent:
                (self.stats.echo if sent[1] == self.name else self.stats.fanout).append(t - sent[0])

        phase, rnd = snap["phase"], snap["round"]
        if self.vote_pending:
            sent_t, v_round, target = self.vote_pending
            if snap["my_vote"] == target or phase != "VOTING" or rnd != v_round:
                self.stats.vote.append(t - sent_t)
                self.vote_pending = None

        if phase == "DISCUSSION" and self.next_chat == 0.0:
            self.next_chat = time.monotonic() + random.uniform(0, self.args.chat_interval)
        elif phase == "VOTING" and rnd not in self.voted:
            self.voted.add(rnd)
            self.next_chat = 0.0                     # the next DISCUSSION starts a new chat schedule
            await asyncio.sleep(random.uniform(0.1, 1.0))
            target = random.choice(snap["players"])
            self.vote_pending = (now_ms(), rnd, target)
            await ws.send(json.dumps({"type": "vote", "target": target}))
        return phase == "RESULTS"


def pct(values: list[float], p: float) -> float:
    """Nearest-rank percentile of `values` (p in 0..100)."""
    s = sorted(values)
    return s[min(len(s) - 1, max(0, round(p / 100 * len(s)) - 1))]


def report(stats: Stats, clients: int, sessions: int, wall: float) -> None:
    """Print the latency table, snapshot sizes and failures."""
    print(f"\nclients {clients} ({sessions} sessions), finished {stats.finished}, "
          f"failed {len(stats.failures)}, wall time {wall:.1f} s")
    print(f"{'':8}{'n':>7}{'p50':>9}{'p95':>9}{'p99':>9}{'max':>9}   (ms)")
    for name in ("join", "echo", "fanout", "vote"):
        v = getattr(stats, name)
        if v:
            print(f"{name:8}{len(v):>7}" + "".join(f"{x:>9.1f}" for x in
                                                   (pct(v, 50), pct(v, 95), pct(v, 99), max(v))))
        else:
            print(f"{name:8}{0:>7}   (no samples)")
    if stats.sizes:
        print(f"snapshots received {len(stats.sizes)} ({len(stats.sizes) / wall:.0f}/s), "
              f"size mean {sum(stats.sizes) / len(stats.sizes) / 1024:.1f} KB, max {max(stats.sizes) / 1024:.1f} KB")
    if stats.redirects:
        print(f"redirects to another worker: {stats.redirects} (join time includes the extra hop)")
    if stats.server_errors:
        print(f"server error messages: {dict(stats.server_errors)}")
    for f in stats.failures[:10]:
        print(f"  FAIL {f}")
    if len(stats.failures) > 10:
        print(f"  ... and {len(stats.failures) - 10} more")


async def main() -> int:
    """Start all fake humans, wait for them, print the report; exit code 1 if any client failed."""
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--condition", choices=HUMANS, required=True, help="must match the server's condition")
    ap.add_argument("--sessions", type=int, default=10, help="parallel sessions to fill")
    ap.add_argument("--url", default="ws://localhost:3000/ws")
    ap.add_argument("--chat-interval", type=float, default=3.0, help="mean seconds between a client's chat lines")
    ap.add_argument("--ramp", type=float, default=5.0, help="seconds over which clients connect")
    ap.add_argument("--timeout", type=float, default=300, help="seconds a client may take to reach RESULTS")
    args = ap.parse_args()

    clients = args.sessions * HUMANS[args.condition]
    stats = Stats()
    print(f"{clients} fake humans ({args.sessions} sessions, condition {args.condition}) -> {args.url}, "
          f"ramp-up {args.ramp}s, a chat line every ~{args.chat_interval}s each")
    t0 = time.monotonic()
    humans = [FakeHuman(f"h{i + 1}", args, stats) for i in range(clients)]
    await asyncio.gather(*(h.run(args.ramp * i / clients) for i, h in enumerate(humans)))
    report(stats, clients, args.sessions, time.monotonic() - t0)
    return 1 if stats.failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
