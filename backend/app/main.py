"""FastAPI entry point. Single uvicorn worker: live session state is in-process memory."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from .config import load_config
from .db import DB

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg = load_config()  # already validated by `python -m app`; raises ConfigError otherwise
    db = DB()
    await db.connect()
    app.state.cfg = cfg
    app.state.db = db
    log.info("config loaded: condition=%s types=%s rounds=%d", cfg.active_condition, cfg.participant_types, cfg.rounds)
    yield
    await db.close()


app = FastAPI(lifespan=lifespan)


@app.get("/api/health")
async def health():
    return {"status": "ok", "db": await app.state.db.ping()}
