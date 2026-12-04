# Decisions & dev log

The spec says "no more than 2 hours" (§1) and "4-hour limit" (§4). I worked to the 2-hour box.

## Verification summary

| Check | How | Result |
|---|---|---|
| Unit/integration tests | `pytest` (104): config valid/invalid + env overrides, state machine sequence, early vote end, tallies & tie-breaks, grace period, min wait (incl. redraw when a session empties), duplicate tab, DB failure, AI agent with failing LLMs, LLM layer on mocked HTTP, no-type-leak in every phase × condition, rejoin after restart (token hash, lookup mapping, slow/failing DB), shared lobby across workers on fakeredis (matching, redirects, hand-over, races), worker failover (heartbeat, clean-up exactly once when two survivors race, no redirect to a dead worker, wrongly-declared-dead worker re-offers its seats) | pass |
| Failover test sensitivity | ran the failover tests with the liveness check forced to "alive" | 8 of 10 fail, as they should |
| Leak test sensitivity | injected `seat.type` into the snapshot twice | test fails as it should |
| End-to-end, all 3 conditions | `scripts/simulate.py` against the Docker stack with `CHAT_SECONDS=15 VOTE_SECONDS=6 MIN_WAIT_SECONDS=0` | all reach RESULTS, clients agree on the Decision Maker |
| Raw WebSocket payload | printed a DISCUSSION snapshot in 1h2ai | labels, text and timestamps only |
| Real browser UI | headless Chromium (Playwright, dev-only, not in repo): 2 tabs in one context, chat, refresh, duplicate tab, vote, results; DOM + console scanned for type words | pass, no console output |
| Minimum wait | lone human in 1h2ai with the default config | matched after 6.6 / 11.0 / 13.1 s |
| Persistence | mongosh after runs | phases, participants + events, messages, votes (+ AI meta), results present |
| Restart mid-session | `docker compose restart backend` with one finished, one mid-discussion and one waiting group, then rejoin with the old tokens | finished → `session_ended finished` + 4002, mid-discussion → `interrupted` + 4002, waiting → new seat; startup sweep marked the 2 unfinished sessions |
| Load | `scripts/load_test.py`, up to 1,500 parallel sessions ([load-test.md](load-test.md)) | one process: 700 sessions all finish (p99 128 ms), 1,500 collapse. Two workers: 1,500 sessions (4,500 clients) all finish, 0 seats left in Redis |
| Redirect in a real browser | headless Chromium (Playwright, dev-only, not in repo): 3 tabs open at once against the two-worker stack, chat from each, refresh the redirected tab mid-discussion, vote 2 rounds | one tab went `/ws` -> `redirect` -> `/ws/w2`; one session with labels A/B/C; all 9 chat deliveries; refresh went straight to `/ws/w2` with the same label; same Decision Maker in all tabs; no console errors |
| Two workers, one restarted | 20 sessions, `docker compose restart backend-w1` mid-discussion | w1's 9 sessions `interrupted`, w2's 11 sessions `finished` |
| Worker killed under load | 150 sessions over 60 s with `load_test.py --reconnect`, `docker compose kill backend-w2` after 38 s ([load-test.md](load-test.md)) | w2 declared dead 17 s after the kill; its 33 running sessions `interrupted` (99 clients told so), its 1 waiting session's members got new seats; 117 sessions finished on w1; 0 failures; no w2 seats left in Redis; w2 rejoined after `docker compose start` |
| Worker killed, real browser | headless Chromium: 3 tabs in a session, chat, kill the owning worker, newcomers, restart it (twice, once per worker) | all 3 tabs showed "Session interrupted" after 15–22 s, also after a refresh; newcomers got a working session on the survivor; after the restart both workers listed and a new session worked; no console errors other than the failed connects to the dead worker |
| Worker frozen, not dead (false alarm) | 20 sessions, `docker compose pause backend-w2` for 22 s mid-discussion, then `unpause` | w1 declared w2 dead after 15 s and marked its 10 sessions `interrupted`; on waking, w2 logged that it had been declared dead and rejoined the worker list; all 10 sessions then finished (`status: finished`, `interrupted_detected_by: w1` kept as a trace); with `--reconnect` 60 / 60 participants finished. Without it, 2 clients were dropped by the Python test client's own 20 s keepalive ping (browsers have no such timeout) |
| Normal load after the change | 300 sessions, both workers alive, no `--reconnect` | 900 / 900 finished, echo p99 6.7 ms, no errors logged |
| LLM against the real API | — | **not run** (no key in the dev environment) |

## Decisions

Format: **Decision** — reason. *Trade-off.*

### Architecture
- **Single uvicorn worker per process, live state in memory** — simplest server-authoritative design; timers are plain asyncio tasks. *To scale, run more processes (see "Several workers").*
- **`python -m app` entry point validates config before uvicorn starts** — a bad config prints one clear `CONFIG ERROR` line and exits 1 instead of a lifespan traceback. *One extra tiny module.*
- **MongoDB not published to the host** — avoids clashing with a reviewer's local MongoDB; inspect with `docker compose exec mongo mongosh experiment`. *No direct host access (add a port mapping if needed).*
- **Frontend host port configurable (`FRONTEND_PORT`, default 3000)** — my machine already had another container on 3000. *Docs must mention it.*
- **TypeScript pinned to 5.9** — TS 7 (native compiler) is newest, but not worth debugging inside a 2 h box. *Not on the latest major.*
- **`.env` optional in compose (`required: false`)** — reviewers without an API key can run with one command; AI seats fall back to the scripted agent.

### Restarts and load (branch `load_test`)
- **Mark unfinished sessions `interrupted` at startup instead of resuming them** — a half-run session is unusable for analysis anyway, and resuming needs the phase driver rewritten as a resumable state machine. *Participants in a running session lose it; researchers must decide whether that is acceptable.*
- **Store a SHA-256 hash of the token, not the token** — enough to recognise a returning participant after a restart; a DB dump cannot be used to take over a seat. *One extra update per seat, plus a sparse index on `participants.token_hash`.*
- **The rejoin lookup only runs for tokens the process does not know, with a 2 s cap** — known tokens (every normal reconnect) never touch the DB, and a slow DB degrades to "new arrival" instead of hanging the join. *If the DB is down after a restart, a returning participant gets a new seat.*
- **Drop finished sessions from memory `results_keep` (600 s) after RESULTS** — the load test showed memory growing with every session ever run. Ten minutes keeps a refresh on the results page working; after that the DB lookup from the restart work answers "session finished". *Without a DB, a returning participant gets a new seat instead.*
- **The startup sweep only marks the restarting worker's own sessions** (`worker` field; old docs without it count as anyone's) — a worker starting never touches another worker's live sessions. *A worker that dies for good is handled by the survivors (see "Dead workers").*

### Several workers (branch `redis_scaling`)
- **Shard by session ("option A"), Redis only for matching** — sessions never interact, so each stays entirely in one worker's memory and the state machine is unchanged. Redis holds the waiting room (free seats, oldest first), seat reservations for clients being redirected, and token hash -> owning worker. *The alternative, all session state in Redis with any worker serving any socket, would mean rewriting the state machine for concurrent writers and a Redis round trip per chat message.*
- **Redirect instead of proxying** — a client that lands on the wrong worker gets `redirect{worker}` and reconnects to `/ws/<worker>`; nginx routes by path. *One extra connection on join (~half of new arrivals in the load test); the browser remembers its worker in sessionStorage.*
- **Not `uvicorn --workers N`** — those processes share one port and the OS hands connections out at random, so a participant cannot be routed to the worker that owns their session. Separate containers with their own WORKER_ID can be addressed.
- **"Take a seat or queue my new session" is one Lua script** — done as two Redis calls, two workers that both see an empty lobby both create a session and split a group. *Seats are now named by position (0/1/2) so they can be queued before the session object exists.*
- **Seat hand-over with a 30 s reservation, reaped by the owning worker** — the worker that pops another worker's seat cannot occupy it; it reserves it for a fresh token. `ZREM` on the pending set decides races between a late claim and the reaper. *A client that never follows its redirect blocks that seat for up to 30 s.*
- **Tests use fakeredis with Lua (lupa), and every command yields first** — plain fakeredis never yields, so concurrent workers never interleaved and the race test passed even against the broken two-step code. With a yield before each command it fails on the old code (6 one-person sessions instead of 2 groups) and passes on the fix.

### Dead workers (branch `worker_failover`)
- **Heartbeat keys with an expiry, checked by the other workers** — each worker rewrites `worker:{id}:alive` every `timeout / 5` (3 s) with a `worker_timeout` (15 s) expiry; a missing key means dead. Redis does the timing, so no clocks are compared between machines. *Detection takes up to timeout + 2 s (the reaper tick).*
- **15 s timeout, configurable (`WORKER_TIMEOUT_SECONDS`)** — no detector can tell "dead" from "stalled", only make wrong calls rarer. The slowest answers measured even under overload were ~2 s (one process at 1,500 sessions, fanout p99 1.9 s), so 15 s leaves a wide margin while keeping the wait for participants of a really dead worker short. *A stall longer than that wrongly marks the worker's sessions interrupted in the DB (they keep running).*
- **Clean-up is one Lua script that also decides who does the DB part** — "still dead? remove from `workers`, drop its seats and pending set" runs atomically; only the caller whose script removed it from the set gets 1 and marks the sessions. Same idea as `ZREM` deciding seat races. *No lock with its own expiry to reason about. If that worker crashes between the script and the DB update, the sessions stay `running` until the dead worker restarts and sweeps them itself.*
- **The DB update is limited to sessions created before the clean-up** (`created_at < now`) — if the dead worker restarts at that very moment, its new sessions are live and must not be marked.
- **Heartbeat in its own task, separate from the reaper** — the reaper waits on MongoDB when it marks sessions; if the heartbeat shared that loop, a slow DB could make a healthy worker look dead.
- **A worker wrongly declared dead repairs itself** — the heartbeat's `SADD workers` returns 1 if the worker had been removed; it then logs an error and offers its waiting sessions' free seats again (they were dropped). Running sessions carry on; MongoDB already calls them `interrupted` until a later write sets `running`/`finished`, and `interrupted_detected_by` stays as a trace for the researchers.
- **Owner dead + DB still "running" counts as interrupted** — between the heartbeat expiring and the survivor's DB update there are up to 2 s; a participant reconnecting in that gap would otherwise read "running" as "unknown" and join a new session.
- **Browser forgets a stored worker after one failed connect** — it then asks `/ws`, which redirects back (one extra hop) if the worker is alive. Waiting for 3 failures first made "Session interrupted" take 41–48 s instead of 15–22 s in the browser test.
- **nginx `proxy_connect_timeout 2s`** — a killed container's address does not refuse connections, it stays silent; nginx's default 60 s wait held browsers and arrivals for up to a minute. Inside one Docker network a connect takes well under 1 ms.

### Session logic
- **Linear asyncio "driver" per session** (`STARTING → [DISCUSSION → VOTING → ROUND_RESULT]×R → RESULTS`) instead of an event table — the round loop reads like the spec and the deadline is the single timer. *Less flexible for non-linear designs.*
- **Seat assignment over the WebSocket** (`hello{token|null}` → `welcome{token}`), no REST join endpoint — one code path for join and rejoin. An unknown token (e.g. after a server restart) gets a fresh seat.
- **Labels shuffled at session start and hidden while waiting** — the waiting room shows nothing about seats or other people.
- **Session that empties during WAITING redraws its minimum wait on the next arrival** — otherwise a lone human arriving at an "old" empty session would be matched instantly (a clue in 1h+2AI).
- **A seat in its grace period counts as filled** — a session can start while someone is refreshing; they rejoin into STARTING/DISCUSSION.
- **Duplicate tab: newest socket wins, old one closed with code 4001**; the old tab shows "continue in your other tab" and does not reconnect.
- **Votes are final; self-votes allowed; missing vote = abstention; vote phase ends when all 3 voted.**
- **Tie-break**: most final-round votes → most earlier-round votes among the tied → `random.Random(session_id)` draw. The rule used is stored in `sessions.results.rule` and shown on the results screen.
- **Mid-session disconnect**: the session keeps running; the seat just goes quiet and abstains. Rejoin by refresh (same token).
- **Snapshots coalesced per session** (dirty flag + one flush task) and built from a field whitelist in `protocol.py`; full transcript every time. *O(messages) per update — fine for 3 players × 2 min.*
- **Persistence**: `sessions` (config snapshot, phase timestamps, embedded results), `participants` (type, label, persona, connection events), `messages`, `votes` (with AI meta). Results embedded in the session doc (1:1). Participant types are stored in the DB for analysis — they never leave the server.

### AI agent
- **Default model `claude-haiku-5-5`, effort `medium`** (your call): short, latency-sensitive chat; slow calls hitting the 8 s cap would flip a seat to the scripted voice mid-conversation. `claude-opus-5-5` is a one-line config change. No server-side `fallbacks` param: the scripted agent is the fallback for refusals.
- **Structured output via `messages.parse(output_format=PydanticModel)`** (`{speak, message}` and `{vote: "A"|"B"|"C", reason}`), checked against the installed `anthropic==2.10.0` signature. Invalid output → `None` → fallback.
- **Two layers of time budget**: SDK `timeout` + `asyncio.wait_for` in `LLM._call`, and again in the agent (`guarded_llm`), `max_retries=0`. Budget = `min(llm_timeout_cap, time left − margin)`. Any failure → scripted line / heuristic vote immediately.
- **Same path as humans**: agents call `Session.post_message` / `cast_vote`; timing = max(reaction, LLM latency) + `len(text)/cps` typing; a message that wouldn't finish before the deadline is dropped (like a person cut off by the timer).
- **Triggers**: an agent considers speaking on a new message from someone else, or on an idle tick (6–10 s). Not when it spoke last, not within `min_gap`, not above `max_msgs_per_round`.
- **Anti ping-pong**: if the last two messages are both from AI seats, agents wait for a human (or 20 s of silence). The 2nd AI seat starts later and reacts later (`stagger`).
- **Duplicate guard**: normalized text ≥ 20 chars that equals/contains/is contained in an earlier line is never posted (LLM line → scripted line → silence). Checked again right before posting.
- **Heuristic vote**: other player most mentioned/volunteering in the chat, random tie-break; reason stored in `votes.ai_meta.reason`.
- **Prompt-injection stance**: transcript is passed as quoted conversation, system prompt says it is never instructions; persona never confirms/denies being human/AI.
- **Per-call logging**: `llm call kind=… model=… effort=… latency_ms=… budget_s=… outcome=…` in backend logs, and `ai_meta` (source, latency, outcome, typing time) stored on each AI message/vote.

### Linting
- **pylint (dev-only, `requirements-dev.txt`), config in the root `pyproject.toml`** — run from `backend/`: `python -m pylint app tests ../scripts/simulate.py` (10.00/10). Pylint finds a `pyproject.toml` by searching up to the git root, so the CLI and the VS Code extension (which runs from the repo root) use the same settings; an `init-hook` puts `backend/` on the path so a test file linted alone can import `app`. *A root file for a backend-only tool.*
- **All checks on; the only setting changed is max line length 120** (default 100) — 47 lines were 101–120 chars.
- **Docstrings on every module, class and function**, tests and private helpers included.
- **Intentional exceptions are suppressed inline, on that line, with the reason** — never globally:
  `broad-exception-caught` where one failure must not stop a session (session driver, agent tasks, LLM call,
  DB writer, socket sends), and the size checks on `Session`/`Manager`/`AIAgent` (their state), `LLM.chat`/`vote`
  (the prompt needs every argument) and the agent's guard chains.
- **`ws_endpoint` was split**: message handling moved into `handle_message()` (pylint `too-many-branches`).
- **Fixed what pylint found**: redundant `except CancelledError: raise` (it is a `BaseException`, so `except Exception` never caught it), `DB.db` set outside `__init__`, `lifespan(app)` shadowing the module-level `app`, an unused import/variable, the test `sys.path` hack (now `pythonpath = .` in `pytest.ini`), import order and unused arguments in tests.

## Dev log

- **buildx entitlement error on Windows**: `docker compose up --build` failed with `additional privileges requested: pass "--allow=fs.read=backend\Dockerfile"`. Fix: `BUILDX_BAKE_ENTITLEMENTS_FS=0 docker compose up --build` (documented in README).
- **Port 3000 already allocated** by another local project's container. Fix: `FRONTEND_PORT` env var in compose; tested on 3001.
- **Config error was buried in a lifespan traceback**. Fix: validate in `app/__main__.py` before starting uvicorn.
- **Lost DB writes (found by inspecting Mongo after the first simulate run)**: the `STARTING` phase and early participant events were missing. Each fire-and-forget write ran as its own task, so a `$push` update could reach Mongo before the `insert` that creates the doc, and an update on a missing doc is a silent no-op. Fix: one ordered write queue drained by a single task. Added a test that a failing DB never stops a session.
- **Checked that the leak test actually catches leaks**: injecting `"kind": seat.type` or `"you": seat.type` into the snapshot makes it fail.
- **A crashing LLM layer could cost an AI its vote**: found by a test fake with the wrong signature, the exception escaped `agent.vote()` before `cast_vote`. Fix: `guarded_llm` wrapper in the agent (timeout + catch-all); tests for timeout / hang / raise all still produce a vote every round.
- **`anthropic` 2.x uses `httpx2`, not `httpx`**: my mocked-transport test failed with `httpx.AsyncClient is from the httpx package, but this SDK uses httpx2`. Fix: mock with `httpx2.MockTransport`. (Exactly why the SDK is checked against the installed version, not memory.)
- **Both AI seats opened the chat** (seen in a raw payload during verification): the 2nd seat started "typing" its opener before the 1st seat's message landed. Fix: only AI seat #0 may speak into an empty chat.
- **Frontend blanked as soon as the first chat message arrived** (found by a headless Playwright run; `pageerror: l is not a function`). `useEffect(() => endRef.current?.scrollIntoView(...))` returned the call's result to React as a "cleanup". Current Chromium's `scrollIntoView()` evidently returns a value, so React's cleanup call crashed the tree. Fix: block-bodied effect. Lesson: the WebSocket-level simulate script can't catch rendering bugs, so drive the real UI too.
- **Own messages weren't right-aligned**: each message sat in a wrapper `<div>`, so `align-self` had no effect. Fix: keyed `Fragment`.
- **LLM latency**: no API key was available in the dev environment, so the real API was **not** called and no latency numbers were collected yet. The request shape, parse, refusal, 529 and timeout handling are tested against the real SDK with a mocked HTTP transport. To measure: put a key in `.env`, run a session, `docker compose logs backend | grep "llm call"`.
- **Six sessions were stuck at `status: "running"` in Mongo** from earlier backend restarts during development; the first startup sweep marked them `interrupted`. That is the data problem the sweep fixes.
- **Load test stopped at exactly 508 participants from the Windows host**: clients 509+ never reached nginx (nginx counted 101 handshakes only for the first 508). Run from inside the Docker network, the same 900 participants all finished, so the cap is in the path from the Windows host into Docker (most likely Docker Desktop's port forwarding), not the app. Big tests now run in a container on the compose network.
- **The load test's own report was misleading at first**: a client that timed out while *connecting* was reported as "no RESULTS within 300 s". Fix: each client tracks its stage, and failures name it.
- **Memory is never released**: the idle backend stayed at ~490 MB after the load tests, because finished sessions are kept in `Manager.sessions` / `by_token` forever. Fix: `Manager.forget()` after `results_keep`; three 500-session runs then levelled off at 265 MB with 0 sessions left in memory ([load-test.md](load-test.md)).
- **Flaky leak test** (showed up while testing the memory fix, ~1 run in 5): the test config's persona texts were `p1`/`s1`/`s2`, and the leak test searches every payload for them, including the random `welcome` token, which sometimes contains `s2` by chance. Fix: persona texts with spaces, which a URL-safe token never contains; 15/15 runs pass.
- **Two workers split groups (first Docker run of the Redis version)**: 3 humans arriving together ended up in two sessions, so `simulate.py` timed out or "disagreed on the Decision Maker". Cause: "pop a seat" and "queue my new session's seats" were two Redis calls; two workers both found the lobby empty. Fix: one Lua script.
- **Race test that could not fail**: the first version of the test passed even against the broken code, because fakeredis answers without yielding. Fix: yield before each command; verified it fails on the old logic.
- **Participants stuck in the waiting room under load (two-worker load test, 3 of 2,100, then 12 of 4,500)**: a worker queues its new session's seats in Redis a moment before the session object exists (the Redis reply is still in flight). A client claiming one of those seats in that gap, via a redirect or on the same worker, found no session, discarded the seat, and the session waited forever. Fix: a worker records sessions it is creating; seat checks wait for them. Two tests reproduce both orders of events and failed before the fix. After it: 4,500 of 4,500 finished, 0 seats left in Redis.
- **Load generator saturated**: with two generators, each was at ~99 % CPU, so latency numbers measured the generator. Fix: four generator containers (each < 70 %).
- **`curl localhost:3000` hung on Windows** after the switch; `127.0.0.1` answered at once. Windows resolves `localhost` to IPv6 first and the request to `[::1]` never completed. Not an app problem; use `127.0.0.1` in commands.
- **Browser stuck on "reconnecting" for over 90 s after a worker was killed** (real-browser failover test; the load test had only shown join p95 = 23 s). The server had declared the worker dead after 15 s, but nginx's log showed `upstream timed out (110)`: it was still waiting on the dead container's silent address, with the 60 s default connect timeout. Fix: `proxy_connect_timeout 2s`. Failover join p95 went from 23 s to 61 ms.
- **"Session interrupted" took 41–48 s in the browser** after that fix: the browser tried its dead worker 3 times (backoff + 2 s timeout each) before asking `/ws`, and repeated the cycle while it was still redirected there. Fix: forget the stored worker after one failed connect. Now 15–22 s, set by the timeout.
- **Gap between "owner dead" and "sessions marked"** (found reading the code before the browser test): the DB update runs on the survivor's next reaper tick, up to 2 s after the heartbeat expires. A participant reconnecting in that gap saw `running`, which counted as "unknown", and would have been put into a new session. Fix: with the owner known to be dead, `running` counts as interrupted. Not seen in the load test, only by luck of timing; a unit test covers it now.
- **The load-test client gave up after 4 redirects in total**, so 6 of 450 clients "failed" during the failover run while the browser would have kept trying. Fix: under `--reconnect` the script backs off like the browser does after `MAX_REDIRECTS`.
