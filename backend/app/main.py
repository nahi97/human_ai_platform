"""FastAPI entry point. Single uvicorn worker: live session state is in-process memory."""
from __future__ import annotations

import asyncio
import logging
import os
import re
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from redis.asyncio import Redis

from .ai.agent import make_agent_factory
from .ai.llm import LLM
from .config import load_config
from .db import DB
from .lobby import Manager
from .protocol import CLOSE_REDIRECT, CLOSE_SESSION_ENDED, redirect, session_ended
from .session import Seat, Session
from .shared import SharedLobby

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")


def build_agent_factory(cfg):
    """Agent factory for AI seats: LLM-backed when provider is anthropic and a key is set, else scripted only."""
    llm = None
    if cfg.ai.provider == "anthropic":
        if os.environ.get("ANTHROPIC_API_KEY"):
            llm = LLM(cfg.ai.model, cfg.ai.effort)
            log.info("AI agents: LLM (%s, effort=%s), scripted fallback", cfg.ai.model, cfg.ai.effort)
        else:
            log.warning("AI agents: ANTHROPIC_API_KEY not set -> scripted agent")
    else:
        log.info("AI agents: scripted (provider=scripted)")
    return make_agent_factory(llm)


@asynccontextmanager
async def lifespan(application: FastAPI):
    """Startup: load config, connect the DB, create the session manager. Shutdown: stop sessions, flush the DB."""
    cfg = load_config()  # already validated by `python -m app`; raises ConfigError otherwise
    worker = os.environ.get("WORKER_ID", "w1")
    if not re.fullmatch(r"w[0-9]+", worker):
        raise RuntimeError(f"WORKER_ID must look like w1, w2, ... (nginx routes /ws/<id>), got {worker!r}")
    db = DB()
    await db.connect()
    # Sessions this worker left unfinished last run can never finish: flag them for the researchers.
    if n := await db.mark_interrupted(worker):
        log.warning("marked %d unfinished session(s) from before this start as interrupted", n)
    shared = await connect_shared(worker)
    manager = Manager(cfg, db, build_agent_factory(cfg), shared=shared, worker=worker)
    manager.start()
    application.state.cfg = cfg
    application.state.db = db
    application.state.manager = manager
    log.info("config loaded: condition=%s types=%s rounds=%d", cfg.active_condition, cfg.participant_types, cfg.rounds)
    yield
    manager.shutdown()
    await db.close()
    if shared:
        await shared.r.aclose()


async def connect_shared(worker: str) -> Optional[SharedLobby]:
    """With REDIS_URL set: the shared waiting room, cleared of this worker's stale seats. Else None."""
    url = os.environ.get("REDIS_URL")
    if not url:
        log.info("worker %s: single process, waiting room in memory", worker)
        return None
    shared = SharedLobby(Redis.from_url(url, decode_responses=True), worker)
    try:
        await shared.reset_worker()
    except Exception as e:  # pylint: disable=broad-exception-caught  # start anyway; arrivals retry later
        log.error("Redis not reachable at startup: %s", e)
    log.info("worker %s: shared waiting room in Redis", worker)
    return shared


app = FastAPI(lifespan=lifespan)


@app.get("/api/health")
async def health():
    """Liveness check; `db` is false if MongoDB does not answer (the app keeps running without it)."""
    return {"status": "ok", "db": await app.state.db.ping()}


async def send_error(ws: WebSocket, code: str, message: str) -> None:
    """Send a protocol `error` message to one client."""
    await ws.send_json({"type": "error", "code": code, "message": message})


async def handle_message(session: Session, seat: Seat, ws: WebSocket, msg: object) -> None:
    """Apply one client message (`chat` or `vote`) to the session; reply with an error if it is rejected."""
    if not isinstance(msg, dict):
        return
    kind = msg.get("type")
    if kind == "chat" and isinstance(msg.get("text"), str):
        if session.post_message(seat, msg["text"]) is None:
            await send_error(ws, "chat_closed", "Chat is not open right now.")
    elif kind == "vote" and isinstance(msg.get("target"), str):
        if not session.cast_vote(seat, msg["target"]):
            await send_error(ws, "vote_rejected", "Vote not accepted.")
    else:
        await send_error(ws, "bad_message", "Unknown message.")


@app.websocket("/ws")
@app.websocket("/ws/{worker}")   # nginx sends /ws/<id> to that worker; the id itself is not needed here
async def ws_endpoint(ws: WebSocket):
    """One socket per participant: `hello` -> seat (new, rejoined, or elsewhere) -> snapshots out, chat/vote in."""
    manager: Manager = ws.app.state.manager
    await ws.accept()
    try:
        hello = await asyncio.wait_for(ws.receive_json(), timeout=10)
    except Exception:  # pylint: disable=broad-exception-caught  # timeout, bad JSON or disconnect: reject
        await ws.close(code=1008)
        return
    if not isinstance(hello, dict) or hello.get("type") != "hello":
        await ws.close(code=1008)
        return
    token = hello.get("token") if isinstance(hello.get("token"), str) else None

    try:
        arrival = await manager.arrive(token)
    except Exception as e:  # pylint: disable=broad-exception-caught  # e.g. Redis down: client retries later
        log.error("could not place a participant: %s", e)
        await ws.close(code=1013)   # "try again later"
        return
    if arrival.ended:
        await ws.send_json(session_ended(arrival.ended))
        await ws.close(code=CLOSE_SESSION_ENDED)
        return
    if arrival.new_token:
        await ws.send_json({"type": "welcome", "token": arrival.new_token})
    if arrival.redirect:
        await ws.send_json(redirect(arrival.redirect))
        await ws.close(code=CLOSE_REDIRECT)
        return
    session, seat = arrival.session, arrival.seat
    await manager.attach(session, seat, ws)
    try:
        while True:
            await handle_message(session, seat, ws, await ws.receive_json())
    except WebSocketDisconnect:
        pass
    except Exception as e:  # pylint: disable=broad-exception-caught  # any socket error ends this connection only
        log.info("socket error: %s", e)
    finally:
        manager.detach(session, seat, ws)
