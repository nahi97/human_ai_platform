# Multi-Participant Human-AI Experiment Platform

Three participants (Player A/B/C) chat in real time for 2 rounds and vote on who should be the
**Decision Maker**. Some seats can be AI agents. Participants never learn which seats are human
(blind condition). Stack: React + Vite + TypeScript, FastAPI, MongoDB, Redis, Docker Compose.
Two backend workers share the load; Redis matches participants across them.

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
.venv/Scripts/python -m pytest -q                        # 104 tests: config, state machine, voting, lobby, AI agent, LLM layer, no-type-leak, restart, shared lobby + worker failover (fakeredis)
.venv/Scripts/python -m pylint app tests ../scripts/simulate.py ../scripts/load_test.py   # lint (config: pyproject.toml)
# end-to-end against the running stack (start it with short durations first):
CONDITION=1h2ai CHAT_SECONDS=15 VOTE_SECONDS=6 MIN_WAIT_SECONDS=0 docker compose up -d
.venv/Scripts/python ../scripts/simulate.py --condition 1h2ai
```

Load test (many parallel sessions, latency percentiles): see [docs/load-test.md](docs/load-test.md).

## How it works

```
WAITING → STARTING → [DISCUSSION → VOTING → ROUND_RESULT] × rounds → RESULTS   (no ROUND_RESULT after the last round)
```

- **Server-authoritative.** One asyncio "driver" per session runs the phases and all timers.
  Clients get a full **snapshot** after every change (phase, round, deadline, transcript, own vote,
  tallies, result), so reconnecting just means receiving the current snapshot. Deadlines are epoch
  timestamps sent with `server_now`, and the client corrects for clock skew.
- **Several workers** ([backend/app/shared.py](backend/app/shared.py)). Each session lives entirely
  on one backend worker (timers, chat, votes, AI agents). Redis only holds the shared waiting room:
  free seats, oldest first, plus which worker owns each participant. A new participant connects to
  `/ws` (nginx picks any worker). If the free seat is on another worker, the server sends
  `redirect{worker}` and the browser reconnects to `/ws/<worker>`, which nginx routes to that worker.
  "Take the oldest seat, or else queue my new session's seats" is one Lua script, so two workers
  can never both create a session for the same group. More workers: add a `backend-wN` service in
  `docker-compose.yml` and a line in `frontend/nginx.conf`'s upstream. Without `REDIS_URL`, a
  backend runs alone and matches in memory.
- **A worker that dies.** Every worker writes a heartbeat key to Redis every 3 s that expires after
  `durations.worker_timeout` (15 s). Each worker checks the others every 2 s. For a worker whose
  heartbeat expired, one Lua script removes it from the worker list and drops its free seats; only
  the worker whose script did that marks the dead worker's unfinished sessions `interrupted` in
  MongoDB (`interrupted_detected_by` names it). Nobody is redirected to a dead worker. Its
  participants see "Session interrupted" (or get a new seat if their session was still waiting):
  the browser drops a stored worker it cannot reach and asks `/ws`. A worker that was only stalled,
  not dead, notices on its next heartbeat and offers its waiting seats again.
- **WebSocket protocol** ([backend/app/protocol.py](backend/app/protocol.py)): client sends
  `hello{token}`, `chat{text}`, `vote{target}`. Server sends `welcome{token}`, `snapshot`, `error`.
  Close code `4001` means "opened in another tab". Close code `4002` (after `session_ended{reason}`)
  means the token's session, from before a server restart, cannot be rejoined. Close code `4003`
  (after `redirect{worker}`) means "reconnect to that worker now".
- **Blind condition.** Snapshots are built from a field whitelist and contain labels only. There is
  no participant type, persona, seat count, typing indicator or presence indicator. A test serializes
  every snapshot in every phase of every condition and fails on any type information.
- **Waiting room.** Arrivals fill the oldest session that has a free human seat. A disconnected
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
- **Restarts.** Live state is in memory, so a restart ends running sessions. On startup a worker
  marks every unfinished session **of its own** (`worker` field) `status: "interrupted"` (`interrupted_in` keeps whether it was
  `waiting` or `running`). Participant docs store a SHA-256 hash of the token, so a participant who
  comes back after the restart sees "session interrupted" or "session finished" instead of being
  put into a new session. Someone who was only waiting gets a new seat.
- **Memory cleanup.** A finished session stays in memory for `durations.results_keep` (600 s), so
  a refresh still shows the results. Then it is dropped; a participant who comes back later sees
  "session finished" (looked up in MongoDB).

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
- `restart: unless-stopped` for the workers, so a crashed worker comes back on its own.
- A data export script (CSV per collection) and a minimal researcher dashboard.
- Frontend tests (Playwright) in CI, plus a CI workflow running pytest and simulate.py for all conditions.

## Repo map

```
config.yml                 experiment configuration (mounted into the backend)
backend/app/               config.py, session.py (state machine), lobby.py (seats, sockets),
                           shared.py (Redis waiting room), protocol.py (snapshots), voting.py, db.py,
                           ai/ (agent, llm, scripted, dedupe)
backend/tests/             pytest suite
frontend/src/              App.tsx (screens), ws.ts (connection, token, countdown)
scripts/simulate.py        headless end-to-end check over WebSocket
scripts/load_test.py       load test: many parallel sessions, latency percentiles
docs/decisions.md          decisions + dev log
docs/load-test.md          load test how-to and results
ai_logs/                   AI tool usage
```
