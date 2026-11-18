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

## Dev log

- **buildx entitlement error on Windows**: `docker compose up --build` failed with `additional privileges requested: pass "--allow=fs.read=backend\Dockerfile"`. Fix: `BUILDX_BAKE_ENTITLEMENTS_FS=0 docker compose up --build` (documented in README).
- **Port 3000 already allocated** by another local project's container. Fix: `FRONTEND_PORT` env var in compose; tested on 3001.
- **Config error was buried in a lifespan traceback**. Fix: validate in `app/__main__.py` before starting uvicorn.
