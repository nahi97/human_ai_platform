# Multi-Participant Human-AI Experiment Platform

Three participants (Player A/B/C) chat in real time for 2 rounds and vote on who should be the
**Decision Maker**. Some seats can be AI agents. Participants never learn which seats are human
(blind condition). Stack: React + Vite + TypeScript, FastAPI, MongoDB, Redis, Docker Compose.
Two backend workers share the load and take over from each other when one dies; together they run
about 700 sessions at the same time comfortably (see [Scaling and failures](#scaling-and-failures)).

## Run (one command)

```bash
docker compose up --build
```

Open **http://localhost:3000**.

- **Windows:** if the build fails with `additional privileges requested: --allow=fs.read…` (a buildx
  entitlement check), run `BUILDX_BAKE_ENTITLEMENTS_FS=0 docker compose up --build` instead.
  In PowerShell: `$env:BUILDX_BAKE_ENTITLEMENTS_FS=0; docker compose up --build`.
- **Port 3000 taken?** Set `FRONTEND_PORT=3001` (or any free port).
- **LLM agent (optional):** `cp .env.example .env` and set `ANTHROPIC_API_KEY`. Without a key, AI
  seats use a scripted agent, so the app always runs.
- **Restarts on its own:** a container that crashes comes back within seconds
  (`restart: unless-stopped`). Containers still running when Docker Desktop quits also start again
  when it opens. `docker compose stop` (or `down`) stops them for good.

## Switch conditions

Conditions are presets in [config.yml](config.yml): `3h` (3 humans), `2h1ai`, `1h2ai`.

- Edit `active_condition` in `config.yml`, then `docker compose restart backend-w1 backend-w2`. The file is
  mounted into the container, so no rebuild is needed.
- Or override per run: `CONDITION=1h2ai docker compose up`.

Fast test runs: `CHAT_SECONDS`, `VOTE_SECONDS`, `MIN_WAIT_SECONDS`, `RESULTS_KEEP_SECONDS` and
`WORKER_TIMEOUT_SECONDS` override durations, e.g.
`CONDITION=3h CHAT_SECONDS=15 VOTE_SECONDS=6 MIN_WAIT_SECONDS=0 docker compose up`.
An invalid config stops the backend with a one-line `CONFIG ERROR` that names the field.

## Test as 3 humans in one browser

Set `active_condition: 3h` (or `CONDITION=3h`) and open http://localhost:3000 in **three tabs**.
Each tab keeps its own participant token in `sessionStorage`, so each tab is one participant.
Refreshing a tab rejoins the same seat. Duplicating a tab copies the token: the newest tab takes over
and the old one shows "Opened in another tab". For `2h1ai` use two tabs, for `1h2ai` one.
Every session waits a random 6–15 s minimum in the waiting room, in every condition, so a lone
human is never matched instantly. Use `MIN_WAIT_SECONDS=0` to skip it while testing.

Inspect data: `docker compose exec mongo mongosh experiment`, then e.g. `db.sessions.find()`,
`db.messages.find()`, `db.votes.find()`, `db.participants.find()`.

## Tests

```bash
cd backend && python -m venv .venv && .venv/Scripts/pip install -r requirements-dev.txt   # (bin/ on macOS/Linux)
.venv/Scripts/python -m pytest -q                        # 118 tests: config, state machine, voting, lobby, AI agent, LLM layer, no-type-leak, restart, shared lobby + worker failover + Redis trouble (fakeredis)
.venv/Scripts/python -m pylint app tests ../scripts/simulate.py ../scripts/load_test.py   # lint (config: pyproject.toml)
# end-to-end against the running stack (start it with short durations first):
CONDITION=1h2ai CHAT_SECONDS=15 VOTE_SECONDS=6 MIN_WAIT_SECONDS=0 docker compose up -d
.venv/Scripts/python ../scripts/simulate.py --condition 1h2ai
```

Load test (many parallel sessions, latency percentiles): see [docs/load-test.md](docs/load-test.md).

**On GitHub (CI).** Every push runs [.github/workflows/ci.yml](.github/workflows/ci.yml) on GitHub's
servers: the unit tests and lint, then the whole stack in Docker with one `simulate.py` session per
condition (three jobs in parallel). The result is the tick or cross next to each commit; the Actions
tab shows the output and, when a job fails, the server logs. You can also start it by hand there
(CI → Run workflow).

## How it works

```
WAITING → STARTING → [DISCUSSION → VOTING → ROUND_RESULT] × rounds → RESULTS   (no ROUND_RESULT after the last round)
```

- **Server-authoritative.** One asyncio "driver" per session runs the phases and all timers.
  Clients get a full **snapshot** after every change (phase, round, deadline, transcript, own vote,
  tallies, result), so reconnecting just means receiving the current snapshot. Deadlines are epoch
  timestamps sent with `server_now`, and the client corrects for clock skew.
- **WebSocket protocol** ([backend/app/protocol.py](backend/app/protocol.py)): client sends
  `hello{token}`, `chat{text}`, `vote{target}`. Server sends `welcome{token}`, `snapshot`, `error`.
  Close code `4001` means "opened in another tab". Close code `4002` (after `session_ended{reason}`)
  means the token's session cannot be rejoined (it finished, or its worker restarted or died).
  Close code `4003` (after `redirect{worker}`) means "reconnect to that worker now".
- **Blind condition.** Snapshots are built from a field whitelist and contain labels only. There is
  no participant type, persona, seat count, typing indicator or presence indicator. A test serializes
  every snapshot in every phase of every condition and fails on any type information.
- **Waiting room.** Arrivals fill the oldest session that has a free human seat, on any worker (see
  [Scaling and failures](#scaling-and-failures)). A disconnected
  waiting human keeps their seat for a 5 s grace period, after which the next arrival can take it.
  Labels are shuffled per session.
- **Voting.** One vote per round, final once cast. Self-votes are allowed and a missing vote counts
  as an abstention. The phase ends early once all 3 have voted. Between rounds everyone sees the
  anonymous tally (`feedback: tally`; `none` hides it). The Decision Maker is the final-round winner.
  Ties go to most earlier-round votes among the tied players, then a random draw seeded with the
  session id. The rule that decided is shown and stored.
- **AI agent** ([backend/app/ai/](backend/app/ai/)): `claude-haiku-5-5` at effort `medium` with
  structured JSON output (speak + message, vote + reason). It posts through the same code path as
  humans, with a reaction delay plus a typing delay. Each AI seat gets its own persona, sends at most
  3 messages per round with a minimum gap, and the second AI seat is staggered. Two AI lines in a row
  make the AIs wait for a human. Repeated lines are blocked, and the AI votes at a random moment in
  the vote window. Every LLM call has a time budget that fits the remaining phase time. A timeout,
  error, refusal or invalid output falls back immediately to a scripted line or heuristic vote.
- **Persistence.** Writes to MongoDB (`sessions`, `participants`, `messages`, `votes`, with
  timestamps; results are embedded in the session) go through one ordered async queue. A failed
  write is logged and never stops a session.
- **Memory cleanup.** A finished session stays in memory for `durations.results_keep` (600 s), so
  a refresh still shows the results. Then it is dropped; a participant who comes back later sees
  "session finished" (looked up in MongoDB).

## Scaling and failures

### The picture

```
                 /ws      -> any worker (round robin)
 browser ──► nginx
                 /ws/w2   -> exactly worker w2
                    │                    │
              ┌─────▼──────┐       ┌─────▼──────┐
              │ backend-w1 │       │ backend-w2 │   each runs ITS OWN sessions in memory:
              │ sessions…  │       │ sessions…  │   timers, chat, votes, AI agents
              └──┬──────┬──┘       └──┬──────┬──┘
                 │      └─── Redis ───┘      │      shared: waiting room, which worker owns
                 │                           │      which participant, heartbeats
                 └──────── MongoDB ──────────┘      permanent record: sessions, messages, votes
```

A session never talks to another session, so each one lives entirely on **one** worker and the
workers share nothing about a running session. Chat and votes therefore never touch Redis; Redis
is only needed to put participants together and to notice a dead worker
([backend/app/shared.py](backend/app/shared.py)).

### How a participant gets a seat

1. The browser connects to `/ws`; nginx hands the connection to any worker.
2. That worker asks Redis for the **oldest free seat on any worker**. If there is none, it creates a
   new session itself and offers its other seats. Both happen in one Lua script, so two workers can
   never both open a session for the same group of arrivals.
3. If the seat is on this worker, the participant is seated. If it is on another worker, the seat is
   reserved for them (30 s) and the server replies `redirect{worker: "w2"}`. The browser remembers
   `w2` and reconnects to `/ws/w2`, which nginx sends straight to w2, which claims the reservation.
4. From then on everything for that session happens on w2. A refresh goes straight to `/ws/w2`.

About half of new participants need this one extra hop; it adds a few milliseconds.

### What happens when…

| Event | Participants see | MongoDB says |
|---|---|---|
| Refresh or a short network drop | the same seat again, with the current state | nothing changes |
| Same participant opens a second tab | new tab takes over, old one shows "Opened in another tab" | `replaced_by_new_tab` event |
| A worker restarts (`docker compose restart backend-w1`) | its running sessions: "Session interrupted"; waiting: a new seat; finished: "Session finished" | on startup the worker marks its own unfinished sessions `interrupted` |
| A worker crashes | Docker starts it again (`restart: unless-stopped`), serving again within about 5 s; then the same as a restart | the same as a restart; the other worker never declares it dead, since it is back before the 15 s timeout |
| A worker crashes and stays down (or is stopped with `docker compose kill`) | the same, about 15 s later; new arrivals go to the other worker | the surviving worker marks the dead worker's sessions `interrupted` (`interrupted_detected_by`) |
| A worker freezes for over 15 s, then recovers | sessions carry on | marked `interrupted` while frozen (a false alarm), later `finished`; `interrupted_detected_by` stays as a trace |
| Redis freezes or crashes (tested: frozen 8 s and 30 s, crashed for 20 s) | running sessions carry on; new arrivals see the waiting room a little longer (the browser retries) and are placed once Redis is back | nothing changes; no worker is wrongly declared dead |
| MongoDB is down | sessions carry on | writes during the outage are lost (each failure is logged) |

How the pieces work:

- **Recognising returning participants.** Participant docs store a SHA-256 hash of the token (never
  the token), so a worker that does not know a token can look up what happened to its session.
- **Detecting a dead worker.** Every worker writes a heartbeat key to Redis every 3 s that expires
  after `durations.worker_timeout` (15 s, `WORKER_TIMEOUT_SECONDS`); every 2 s each worker checks the
  others. For a worker whose key expired, one Lua script removes it from the worker list and drops
  its free seats; only the worker whose script did that marks its sessions in MongoDB, so the
  clean-up happens exactly once. Nobody is redirected to a dead worker.
- **The browser** forgets a stored worker it cannot reach and asks `/ws` again; a live worker then
  either sends it back (worker alive) or tells it "Session interrupted" (worker declared dead).
- **Wrong alarms.** A timeout cannot tell "dead" from "frozen for longer than the timeout". A frozen
  worker that wakes up notices it was declared dead and offers its waiting seats again.
- **When Redis is gone.** Redis is only an index of the free seats; each worker's memory is the
  truth about its own sessions. Every 10 s (and as soon as Redis is back) each worker checks that
  Redis lists exactly its free seats and repairs the difference. That matters because a command that
  timed out may still run later, and a Redis that restarts reloads an older snapshot. A worker also
  waits until it has been beating steadily for 15 s before declaring another worker dead: right
  after Redis comes back, everyone's heartbeat has lapsed at once.

### How much load

Measured with [scripts/load_test.py](scripts/load_test.py): fake participants in condition `3h`
(the most traffic), each sending a chat line every ~3 s, which is far more than real people do.
Full results: [docs/load-test.md](docs/load-test.md).

| Sessions at the same time | Participants | All finished? | Chat delay, 99th percentile | CPU per worker |
|---:|---:|---|---:|---:|
| 300 | 900 | yes | 7 ms | low |
| 700 | 2,100 | yes | 30–50 ms | ~65 % |
| 1,500 | 4,500 | yes | ~350 ms | ~90 % (the limit) |

- **Comfortable: about 700 sessions. Limit: about 1,500.** One worker alone collapsed at 1,500.
- **To survive losing a worker, plan for about 700**: that is what one worker must carry alone
  until the other is back. Each additional worker adds roughly another 700 (not measured beyond two).
- **Real participants** chat far less than the test, so real capacity is probably several times
  higher. Typical online experiments run a few dozen groups at once.
- **AI conditions** are limited by the LLM API (rate limits, response time), not by these numbers.
  That has not been measured (no API key in development).
- A worker killed during a 150-session run: the other worker declared it dead after 17 s, its
  sessions were marked `interrupted`, everyone else finished, 0 failures.

### Adding a worker

1. In `docker-compose.yml`, copy the `backend-w2` block as `backend-w3` with `WORKER_ID: w3`.
2. In `frontend/nginx.conf`, add `server backend-w3:8000;` to the `upstream` block (`/ws/w3` is
   routed automatically).
3. `docker compose up -d --build` (the nginx config is built into the frontend image).

Without `REDIS_URL`, a backend runs alone and matches participants in memory.

## Key decisions & trade-offs

Full list with reasons, plus the dev log: [docs/decisions.md](docs/decisions.md).

- **Sessions live in one worker's memory; Redis only for matching.** Sessions never interact, so
  sharding them over workers needs no shared session state, no pub/sub and no locks on timers.
  Redis holds only what workers must agree on (the waiting room and who owns which participant).
  *A worker that dies takes its running sessions with it; they are marked `interrupted` about 15 s
  later and the other workers carry on (see Known limitations).*
- **Full snapshots instead of diffs.** Reconnects are trivial and there's no client-side state
  merging. Each update costs O(transcript), which is fine for 3 people and 2 minutes of chat.
- **No auth, admin UI or export endpoints.** Researchers query MongoDB directly.
- **Fixed minimum wait in every condition.** It removes a timing clue, at the cost of ≥6 s waiting
  even when 3 humans arrive together.

## Known limitations

- The LLM path is tested against the real `anthropic` SDK with a mocked HTTP transport, but in
  development it was **not** run against the live API (no key available). Latency numbers are not
  measured yet: run with a key and `docker compose logs backend-w1 backend-w2 | grep "llm call"`.
- A restart ends running sessions: they are marked `interrupted`, not resumed.
- Each worker uses one CPU core. Two workers saturate at about 1,500 parallel sessions, about twice
  one process ([docs/load-test.md](docs/load-test.md)).
- While **Redis** is down, nobody new can be placed: arrivals wait (tested up to 30 s). Arrivals in
  the first seconds after it is back can start a new session instead of filling an older one; the
  older one then fills with the next arrivals. Redis has no persistence beyond its periodic snapshot.
- A dead worker is detected by a timeout, and a timeout cannot tell "dead" from "stalled for longer
  than 15 s". A stalled worker is wrongly declared dead: its sessions are marked `interrupted` in the
  DB although they keep running (a session that then finishes is set to `finished`;
  `interrupted_detected_by` stays as a trace). Raise `WORKER_TIMEOUT_SECONDS` if that happens; the
  cost is a longer wait for participants of a worker that really died.
- Participants who arrive in the ~15 s between a worker's death and its detection can be sent to it;
  they reconnect until it is declared dead (the failover load test: join p99 2 s, max 18 s).
- A human who leaves mid-session is not replaced. Their seat goes silent and abstains.
- Concealment depends on how human-like the AI's messages and timing are. That is not validated
  with real participants.

## With more time

- Measure LLM latency and tune pacing and the time cap from real data, then pilot with real
  participants to check whether people can spot the AI.
- Resume (instead of only marking) sessions after a restart or a worker's death.
- A data export script (CSV per collection) and a minimal researcher dashboard.
- Browser tests (Playwright) and a short failover test in CI.

## Repo map

```
config.yml                 experiment configuration (mounted into the backend)
backend/app/               config.py, session.py (state machine), lobby.py (seats, sockets),
                           shared.py (Redis waiting room), protocol.py (snapshots), voting.py, db.py,
                           ai/ (agent, llm, scripted, dedupe)
backend/tests/             pytest suite
frontend/src/              App.tsx (screens), ws.ts (connection, token, worker, countdown)
frontend/nginx.conf        routes /ws to any worker and /ws/<worker> to that worker
scripts/simulate.py        headless end-to-end check over WebSocket
scripts/load_test.py       load test: many parallel sessions, latency percentiles
docs/decisions.md          decisions + dev log
docs/load-test.md          load test how-to and results
.github/workflows/ci.yml   CI: tests, lint, end-to-end per condition on every push
ai_logs/                   AI tool usage
```
