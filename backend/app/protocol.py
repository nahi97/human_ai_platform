"""WebSocket protocol. Snapshots are built from an explicit whitelist of fields:
nothing about participant *type* (human/AI), personas or seat counts is included.

Client -> server:  {"type":"hello","token":str|null} | {"type":"chat","text":str} | {"type":"vote","target":"A"|"B"|"C"}
Server -> client:  {"type":"welcome","token":str} | {"type":"snapshot",...} | {"type":"error","code":str,"message":str}
                   | {"type":"session_ended","reason":"interrupted"|"finished"}
Close code 4001: this seat was opened in another tab (the old tab must not reconnect).
Close code 4002: the token belongs to a session from before a server restart that cannot be rejoined
                 (it was interrupted mid-run, or it had finished); the client must not reconnect.
"""
from __future__ import annotations

import time
from typing import Optional

from .session import Phase, Seat, Session
from .voting import LABELS

CLOSE_REPLACED = 4001
CLOSE_SESSION_ENDED = 4002


def session_ended(reason: str) -> dict:
    """Told to a participant whose session (from before a server restart) cannot be rejoined."""
    return {"type": "session_ended", "reason": reason}


def waiting_snapshot() -> dict:
    """Shown while WAITING: deliberately no seat count, no label, no deadline."""
    return {
        "type": "snapshot", "server_now": time.time(), "phase": Phase.WAITING.value,
        "round": 0, "total_rounds": 0, "deadline": None, "you": None, "players": [],
        "messages": [], "chat_open": False, "my_vote": None, "tallies": [], "result": None,
    }


def build_snapshot(session: Session, seat: Seat) -> dict:
    """Everything one participant may see right now. Labels only: no types, personas or seat counts."""
    if session.phase == Phase.WAITING:
        return waiting_snapshot()

    show_tallies = session.phase == Phase.RESULTS or session.cfg.feedback == "tally"
    my_vote: Optional[str] = None
    if session.phase == Phase.VOTING:
        rec = session.votes.get(session.round, {}).get(seat.label)
        my_vote = rec["target"] if rec else None

    return {
        "type": "snapshot",
        "server_now": time.time(),
        "phase": session.phase.value,
        "round": session.round,
        "total_rounds": session.cfg.rounds,
        "deadline": session.deadline,
        "you": seat.label,
        "players": list(LABELS),
        "messages": [{"id": m["id"], "round": m["round"], "from": m["from"], "text": m["text"], "ts": m["ts"]}
                     for m in session.messages],
        "chat_open": session.phase == Phase.DISCUSSION,
        "my_vote": my_vote,
        "tallies": [{"round": i + 1, "counts": dict(t)} for i, t in enumerate(session.tallies)]
        if show_tallies else [],
        "result": dict(session.result) if session.result else None,
    }
