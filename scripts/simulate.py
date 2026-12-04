"""Headless end-to-end check: fake human clients over WebSocket play one full session.

Usage (stack started with short durations, e.g.
  CONDITION=1h2ai CHAT_SECONDS=8 VOTE_SECONDS=5 MIN_WAIT_SECONDS=0 docker compose up -d):

  python scripts/simulate.py --condition 1h2ai [--url ws://localhost:3000/ws]

The client cannot ask the server how many humans a session needs (that would leak
the condition), so --condition tells the script how many fake humans to start.
Asserts: every client reaches RESULTS, all agree on the Decision Maker, and no raw
payload mentions participant types.
Requires: pip install websockets
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time

import websockets

HUMANS = {"3h": 3, "2h1ai": 2, "1h2ai": 1}
LINES = ["hi all, who wants to be decision maker?", "I could do it, I'm pretty organised",
         "what do you think {o}?", "I'd vote for {o} honestly", "fine by me", "ok let's go with {o}"]
LEAK_WORDS = ['"human"', '"ai"', "persona", "is_ai", "bot"]


async def client(name: str, url: str, timeout: float, raw_log: list[str]) -> dict:
    """One fake human: join (following redirects to another worker), chat and vote once per round,
    return the RESULTS snapshot. Every raw payload received is appended to `raw_log` for the leak check.
    """
    token = None
    target = url
    for _ in range(4):
        hop = await play(name, target, token, timeout, raw_log)
        if isinstance(hop, dict):
            return hop
        token, worker = hop
        target = f"{url.rstrip('/')}/{worker}"
    raise RuntimeError(f"{name} was redirected too often")


async def play(name: str, url: str, token, timeout: float, raw_log: list[str]):
    """One socket: the RESULTS snapshot, or (token, worker) if the server redirects this client."""
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "hello", "token": token}))
        done: set[tuple[str, int]] = set()
        deadline = time.time() + timeout
        while time.time() < deadline:
            raw = await asyncio.wait_for(ws.recv(), timeout=deadline - time.time())
            raw_log.append(raw)
            msg = json.loads(raw)
            token = msg.get("token", token)          # a `welcome` carries the token
            if msg["type"] == "redirect":
                return token, msg["worker"]
            if msg["type"] != "snapshot":
                continue
            if msg["phase"] == "RESULTS":
                print(f"[{name}] I am Player {msg['you']}; result: {msg['result']}; tallies: "
                      f"{[t['counts'] for t in msg['tallies']]}; messages seen: {len(msg['messages'])}")
                return msg
            await act(ws, msg, done)
        raise TimeoutError(f"{name} did not reach RESULTS within {timeout}s")


async def act(ws, snap: dict, done: set[tuple[str, int]]) -> None:
    """Chat once in each DISCUSSION round and vote once in each VOTING round (`done` remembers)."""
    phase, rnd = snap["phase"], snap["round"]
    if phase not in ("DISCUSSION", "VOTING") or (phase, rnd) in done:
        return
    done.add((phase, rnd))
    if phase == "DISCUSSION":
        others = [p for p in snap["players"] if p != snap["you"]]
        await asyncio.sleep(random.uniform(0.2, 1.0))
        line = random.choice(LINES).format(o=random.choice(others))
        await ws.send(json.dumps({"type": "chat", "text": line}))
    else:
        await asyncio.sleep(random.uniform(0.1, 0.5))
        await ws.send(json.dumps({"type": "vote", "target": random.choice(snap["players"])}))


async def main() -> int:
    """Run the fake humans for one session and assert on the outcome; returns the exit code."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--condition", choices=HUMANS, required=True)
    ap.add_argument("--url", default="ws://localhost:3000/ws")
    ap.add_argument("--timeout", type=float, default=180)
    args = ap.parse_args()

    raw_log: list[str] = []
    n = HUMANS[args.condition]
    print(f"starting {n} fake human(s) for condition {args.condition} -> {args.url}")
    results = await asyncio.gather(*(client(f"human{i + 1}", args.url, args.timeout, raw_log) for i in range(n)))

    dms = {r["result"]["decision_maker"] for r in results}
    assert len(dms) == 1, f"clients disagree on Decision Maker: {dms}"
    assert len({r["you"] for r in results}) == n, "two clients got the same label"
    leaks = [w for w in LEAK_WORDS for raw in raw_log if w in raw.lower()]
    assert not leaks, f"possible type leak in payloads: {set(leaks)}"
    print(f"OK: {n} client(s) reached RESULTS, Decision Maker = Player {dms.pop()}, "
          f"{len(raw_log)} payloads checked for leaks")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
