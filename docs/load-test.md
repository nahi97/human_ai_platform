# Load test

`scripts/load_test.py` starts many fake participants over WebSocket and measures how fast the server
answers. Each fake human joins, sends a chat line about every 3 s during DISCUSSION, votes in every
VOTING phase, and stops at RESULTS.

## How to run

```bash
# short phases so a session takes about a minute; 3 humans per session = the most socket traffic
CONDITION=3h CHAT_SECONDS=20 VOTE_SECONDS=5 MIN_WAIT_SECONDS=0 docker compose up -d --build

# from the host (fine up to ~500 participants on Docker Desktop for Windows, see below)
backend/.venv/Scripts/python scripts/load_test.py --condition 3h --sessions 50

# from inside the Docker network (no host port forwarding in the way)
docker run --rm --network human_ai_platform_default -v "$PWD/scripts:/s:ro" python:3.13-slim \
  sh -c "pip install -q websockets==17.4 && python /s/load_test.py --condition 3h --sessions 300 --url ws://frontend/ws"
```

Failover test: add `--reconnect` (clients then reconnect like the browser and count "session
interrupted" as an outcome) and run `docker compose kill backend-w2` while the test runs.

Watch the server meanwhile with `docker stats`. The load generator shares the machine's CPU with
the server, so the numbers are an upper bound on latency.

What it measures, in milliseconds:

| Metric | From | To |
|---|---|---|
| join | opening the socket and sending `hello` | the first snapshot |
| echo | sending a chat line | the sender's own next snapshot containing it |
| fanout | sending a chat line | another member of the same session seeing it |
| vote | sending a vote | the first snapshot that reflects it |

## Results (2026-12-03)

Machine: Windows 11, Docker Desktop, 12 logical CPUs. Stack as in `docker-compose.yml`,
condition `3h`, 2 rounds, chat 20 s, vote 5 s. Every participant chats about every 3 s, which is
far more than a real participant would.

| Sessions | Participants | Finished | fanout p50 / p95 / p99 (ms) | join p99 (ms) | Backend CPU (peak) | Run from |
|---:|---:|---:|---|---:|---:|---|
| 10 | 30 | 30 | 2.5 / 3.7 / 4.8 | 92 | – | host |
| 50 | 150 | 150 | 2.9 / 5.5 / 8.4 | 95 | 18 % | host |
| 150 | 450 | 450 | 3.1 / 7.0 / 14.0 | 66 | 55 % | host |
| 300 | 900 | **507** | 3.3 / 7.6 / 12.9 | 46 | 69 % | host |
| 300 | 900 | 900 | 2.0 / 4.9 / 10.2 | 105 | – | Docker network |
| 700 | 2,100 | 2,100 | 4.7 / 62 / 128 | 663 | **100 %** | Docker network |
| 1,500 | 4,500 | **3,618** | 392 / 1,619 / 1,924 | 6,670 | **100 %** | Docker network |

Snapshots averaged 2.3 KB (max 4.7 KB).

## What this shows

1. **The app is far from its limit for real experiments.** 700 parallel sessions (2,100 people)
   all finished, with chat lines arriving in under 130 ms for 99 % of messages. A real study runs a
   handful of sessions at a time.
2. **The real limit is one CPU core.** The backend is a single Python process, and Python runs
   one thread at a time, so it tops out at 100 % of one core (`docker stats` shows 100 %, not
   1200 %). Past that point, everything slows down together: chat lines take seconds, some
   arrive after the phase ended (`chat_closed` errors), and new participants time out while
   connecting. Spreading sessions over more processes (sharding by session, then Redis for the
   shared lobby) is what removes this limit.
3. **Memory was never given back (fixed, see below).** After all runs the idle backend still used
   ~490 MB, because finished sessions stayed in `Manager.sessions` and `Manager.by_token` forever.
   A long-running server grew with every session it had ever run.
4. **Windows test-setup limit, not an app limit.** From the Windows host, exactly 508 participants
   connected and the rest never reached nginx. From inside the Docker network, the same 900 all
   finished. So the cap is in the path from the Windows host into Docker, most likely Docker
   Desktop's port forwarding.
   Run big tests from inside the Docker network (or from another machine).
5. **Snapshots stay small.** Sending the full state on every change costs about 2–5 KB per update
   for a 2-round session, so full snapshots are not a problem at this size.

## After the memory fix (2026-12-04)

Finished sessions are now dropped from memory `results_keep` seconds after RESULTS. Check: backend
started with `RESULTS_KEEP_SECONDS=5`, then three identical runs of 500 sessions (1,500
participants) from inside the Docker network.

| | Backend memory | Sessions in memory afterwards (log) | fanout p95 (ms) |
|---|---:|---:|---:|
| start | 90 MB | – | – |
| after run 1 | 223 MB | 0 | 8.7 |
| after run 2 | 265 MB | 0 | 412 |
| after run 3 | 265 MB | 0 | 8.0 |

Memory now levels off instead of growing with every run. It does not drop back to 90 MB because
Python keeps freed memory for reuse instead of returning it to the operating system, so the
number shows the busiest moment, not what is currently used. All 1,500 participants finished in every run.
Run 2's latency spike did not repeat in run 3; its cause is unknown.

## Two workers (branch `redis_scaling`, 2026-12-04)

Two backend workers with Redis matching participants across them. Same settings as above
(condition `3h`, chat 20 s, vote 5 s). The load comes from **four** generator containers on the Docker
network, because two generators were themselves at ~99 % CPU and distorted the numbers.

| Sessions | Participants | Finished | echo p50 / p95 / p99 (ms) | Backend CPU (average while busy) |
|---:|---:|---:|---|---|
| 700, one process (earlier) | 2,100 | 2,100 | fanout 4.7 / 62 / 128 | 91 % |
| 700, two workers | 2,100 | 2,100 | 2.2 / 7.4 / 25 | 63 % + 68 % |
| 1,500, one process (earlier) | 4,500 | 3,618 | fanout 392 / 1,619 / 1,924 | 100 % |
| 1,500, two workers | 4,500 | **4,500** | 14 / 310 / 610 | 90 % + 91 % |

About half of new participants were redirected once (their seat was on the other worker); the extra
hop is included in the join time. After the 1,500-session run, Redis held 0 free seats, so no seat was
lost. Two workers saturate at about 1,500 sessions, about twice one process. Each further worker
should add roughly the same again until nginx, Redis or MongoDB become the limit; that is not measured.

Echo (sender sees their own line) is reported here instead of fanout: with several generators, most
groups mix participants from different generators, and a generator can only time lines its own
participants sent.

## A worker killed mid-run (branch `worker_failover`, 2026-12-04)

150 sessions (450 participants) joining over 60 s, `--reconnect`, one generator. After 38 s, while
participants were still arriving, `docker compose kill backend-w2` (SIGKILL, like a crash). Worker
timeout 15 s.

| | Result |
|---|---|
| w2 declared dead | 17 s after the kill (w1's log: "removed its seats, marked 34 unfinished session(s) interrupted") |
| w2's sessions | 33 running → `interrupted`, their 99 participants got "session interrupted"; 1 waiting → its members got new seats on w1 |
| Everyone else | 117 sessions finished on w1 (351 participants), 0 failures |
| Latency | echo p99 7.4 ms; join p50 6.6 ms, p95 61 ms, p99 2.0 s, max 18 s (arrivals sent to w2 before it was declared dead) |
| Redis afterwards | `workers = {w1}`, 0 seats and no pending set of w2 |
| w2 restarted | listed again within seconds; its startup sweep found nothing left to mark |

The first run of this test, before nginx got a 2 s connect timeout, had join p95 = 23 s: nginx waited
up to 60 s on the dead container's address before trying w1 (see the dev log in
[decisions.md](decisions.md)).

A normal run afterwards (300 sessions, both workers alive, no `--reconnect`): 900 / 900 finished,
echo p99 6.7 ms, so heartbeats and the extra checks cost nothing visible.

### Capacity re-measured with failover (2026-12-04)

The 700- and 1,500-session runs from "Two workers" above, repeated with the failover code (same
settings, four generators, workers restarted before each run). Echo is the range over the four
generators.

| Sessions | Finished | echo p50 / p95 / p99 (ms) | Backend CPU (average while busy) | Before failover |
|---:|---:|---|---|---|
| 700, run 1 | 2,100 / 2,100 | 2.4 / 16–17 / 43–50 | 66 % + 68 % | 2.2 / 7.4 / 25, 63 % + 68 % |
| 700, run 2 | 2,100 / 2,100 | 2.5 / 9–10 / 30–33 | 67 % + 65 % | |
| 1,500 | 4,500 / 4,500 | 20 / 274–278 / 337–351 | 90 % + 90 % | 14 / 310 / 610, 90 % + 91 % |

No change in capacity: the two 700 runs differ from each other as much as from the earlier run, and
1,500 came out slightly better than before. At 1,500 both workers ran at ~100 % CPU for long
stretches, and neither was wrongly declared dead (no "declared dead" in the logs, both still
listed); heartbeats run every 3 s against a 15 s timeout. Join at 1,500: p50 0.1–0.2 s, p95
5.4–5.6 s (4,500 participants arriving within 20 s on saturated workers). Redis held 0 free
seats after every run.

## Redis outage (2026-12-06)

60 sessions (180 participants) joining over 40 s with `--reconnect`, condition `3h`, chat 20 s, vote
5 s. After 15 s, while participants were still arriving and the first sessions were chatting, Redis
was either frozen (`docker compose pause redis`, then `unpause`) or crashed (`docker compose kill
redis`, then `start` 20 s later; it reloads its last snapshot from disk).

| Outage | Before the fixes | After the fixes | Join p95 / max after (s) |
|---|---|---|---:|
| frozen 8 s | 177 / 180 finished, 3 stuck | 180 / 180 | 6.4 / 8.4 |
| frozen 30 s | 177 / 180, 3 stuck | 180 / 180 | 32.0 / 32.1 |
| crashed 20 s | 171 / 180, 9 stuck, one worker wrongly declared dead | 180 / 180 (3 runs) | 22.0 / 26.1 |

Chat in running sessions was never affected (echo p99 3.5–5.5 ms in every run): a running session
does not use Redis. Arrivals during the outage got "try again later" and were placed once Redis was
back, so the join time is the outage length. What went wrong before, and the fixes, are in
[decisions.md](decisions.md) ("Redis outages" and the dev log).

A normal 300-session run afterwards (no outage): 900 / 900 finished, echo p99 7.3 ms, no warnings
in the logs.
