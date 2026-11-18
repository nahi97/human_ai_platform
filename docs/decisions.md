# Decisions & dev log

## Decisions

Format: **Decision** — reason. *Trade-off.*

### Architecture
- **Single uvicorn worker, live state in memory** — simplest server-authoritative design; timers are plain asyncio tasks. *Multiple workers/replicas would need shared state (e.g. Redis) and a single timer owner.*
- **`python -m app` entry point validates config before uvicorn starts** — a bad config prints one clear `CONFIG ERROR` line and exits 1 instead of a lifespan traceback. *One extra tiny module.*
- **MongoDB not published to the host** — avoids clashing with a reviewer's local MongoDB; inspect with `docker compose exec mongo mongosh experiment`. *No direct host access (add a port mapping if needed).*
- **Frontend host port configurable (`FRONTEND_PORT`, default 3000)** — my machine already had another container on 3000. *Docs must mention it.*
- **TypeScript pinned to 5.9** — TS 7 (native compiler) is newest, but not worth debugging inside a 2 h box. *Not on the latest major.*
- **`.env` optional in compose (`required: false`)** — reviewers without an API key can run with one command; AI seats fall back to the scripted agent.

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

## Dev log

- **buildx entitlement error on Windows**: `docker compose up --build` failed with `additional privileges requested: pass "--allow=fs.read=backend\Dockerfile"`. Fix: `BUILDX_BAKE_ENTITLEMENTS_FS=0 docker compose up --build` (documented in README).
- **Port 3000 already allocated** by another local project's container. Fix: `FRONTEND_PORT` env var in compose; tested on 3001.
- **Config error was buried in a lifespan traceback**. Fix: validate in `app/__main__.py` before starting uvicorn.
- **Lost DB writes (found by inspecting Mongo after the first simulate run)**: the `STARTING` phase and early participant events were missing. Each fire-and-forget write ran as its own task, so a `$push` update could reach Mongo before the `insert` that creates the doc, and an update on a missing doc is a silent no-op. Fix: one ordered write queue drained by a single task. Added a test that a failing DB never stops a session.
- **Checked that the leak test actually catches leaks**: injecting `"kind": seat.type` or `"you": seat.type` into the snapshot makes it fail.
- **A crashing LLM layer could cost an AI its vote**: found by a test fake with the wrong signature, the exception escaped `agent.vote()` before `cast_vote`. Fix: `guarded_llm` wrapper in the agent (timeout + catch-all); tests for timeout / hang / raise all still produce a vote every round.
- **`anthropic` 2.x uses `httpx2`, not `httpx`**: my mocked-transport test failed with `httpx.AsyncClient is from the httpx package, but this SDK uses httpx2`. Fix: mock with `httpx2.MockTransport`. (Exactly why the SDK is checked against the installed version, not memory.)
- **LLM latency**: no API key was available in the dev environment, so the real API was **not** called and no latency numbers were collected yet. The request shape, parse, refusal, 529 and timeout handling are tested against the real SDK with a mocked HTTP transport. To measure: put a key in `.env`, run a session, `docker compose logs backend | grep "llm call"`.
