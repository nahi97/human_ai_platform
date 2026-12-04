"""Shared waiting room in Redis, for running several backend processes ("workers").

Each session lives entirely on ONE worker (its timers, chat, votes, AI agents). Redis only holds
what all workers must agree on:

  lobby:open               list of free human seats, oldest first: "worker|session_id|seat_index"
                           (the seat's position in the session). Taking one is atomic, so two
                           arrivals can never get the same seat.
  lobby:pending:{worker}   sorted set of seats handed to a participant who still has to reconnect
                           to that worker; score = deadline. Expired ones go back to lobby:open.
  lobby:resv:{token_hash}  which pending seat a token was given: "worker|session_id|seat_index".
  token:{token_hash}       which worker owns this participant's session (for reconnects that land
                           on the wrong worker).
  workers                  set of the workers that are taking part.
  worker:{worker}:alive    heartbeat: rewritten every few seconds with an expiry (the worker timeout).
                           If it is gone, that worker is treated as dead.

Taking a seat and creating a session must be ONE step: "take the oldest free seat, or, if there is
none, queue the seats of the session I am about to create". Done as two steps, two workers that both
see an empty list would both create a session and split a group (found in the first Docker run).
A small Lua script makes it one step: Redis runs a script without interleaving other commands.

Seat hand-over: an arrival at worker W may pop a seat that belongs to worker X. W then reserves it
for a fresh token and tells the client to reconnect to X; X claims the reservation. If the client
never arrives, X's reaper puts the seat back. ZREM on the pending set decides who wins a race:
only the caller that actually removed the member owns the seat.

Dead workers: every worker checks the others' heartbeats. For one whose heartbeat expired, CLEAR_IF_DEAD
removes it from `workers` and drops its seats in one step. Only the caller whose script removed it gets
1 and then marks that worker's sessions interrupted in MongoDB, so no separate lock is needed. A worker
cannot tell "dead" from "stalled longer than the timeout": a stalled worker that comes back finds itself
missing from `workers` on its next heartbeat and offers its waiting seats again (see lobby.Manager).
"""
from __future__ import annotations

import time
from typing import Optional

from redis.asyncio import Redis

OPEN = "lobby:open"
RESERVATION_TTL = 30.0      # seconds a client has to reconnect to the seat's worker
TOKEN_TTL = 24 * 3600       # seconds a token -> worker entry is kept

# KEYS[1] = lobby:open, ARGV = seats of the caller's new session. Returns a seat, or nil after queueing.
TAKE_OR_QUEUE = """
local seat = redis.call('LPOP', KEYS[1])
if seat then return seat end
if #ARGV > 0 then redis.call('RPUSH', KEYS[1], unpack(ARGV)) end
return false
"""

WORKERS = "workers"

# KEYS = workers, lobby:open, the worker's alive key, its pending set; ARGV = worker id, its seat prefix.
# Returns 1 if this call declared the worker dead and removed its seats, else 0 (alive, or done already).
CLEAR_IF_DEAD = """
if redis.call('EXISTS', KEYS[3]) == 1 then return 0 end
if redis.call('SREM', KEYS[1], ARGV[1]) == 0 then return 0 end
for _, entry in ipairs(redis.call('LRANGE', KEYS[2], 0, -1)) do
  if string.sub(entry, 1, #ARGV[2]) == ARGV[2] then redis.call('LREM', KEYS[2], 0, entry) end
end
redis.call('DEL', KEYS[4])
return 1
"""


def _pending(worker: str) -> str:
    """Key of a worker's pending-seat set."""
    return f"lobby:pending:{worker}"


def _alive(worker: str) -> str:
    """Key of a worker's heartbeat."""
    return f"worker:{worker}:alive"


def _entry(worker: str, session_id: str, index: str) -> str:
    """One seat as stored in Redis."""
    return f"{worker}|{session_id}|{index}"


def _parse(entry: str) -> tuple[str, str, str]:
    """(worker, session_id, index) from a stored seat."""
    worker, session_id, index = entry.split("|")
    return worker, session_id, index


class SharedLobby:
    """The Redis side of matchmaking for one worker. All methods may raise on Redis errors."""

    def __init__(self, redis: Redis, worker: str):
        self.r = redis
        self.worker = worker
        self._take_or_queue = redis.register_script(TAKE_OR_QUEUE)
        self._clear_if_dead = redis.register_script(CLEAR_IF_DEAD)

    async def reset_worker(self) -> None:
        """Startup: drop this worker's seats left over from its previous run (those sessions are gone)."""
        prefix = f"{self.worker}|"
        for entry in await self.r.lrange(OPEN, 0, -1):
            if entry.startswith(prefix):
                await self.r.lrem(OPEN, 0, entry)
        await self.r.delete(_pending(self.worker))

    async def offer_seats(self, session_id: str, indices: list[str], front: bool = False) -> None:
        """Make this worker's free seats available to every worker.

        New sessions go to the back. A seat freed again (grace period, expired reservation) goes to
        the front, because its session is older and should fill first.
        """
        if not indices:
            return
        entries = [_entry(self.worker, session_id, s) for s in indices]
        if front:
            await self.r.lpush(OPEN, *reversed(entries))
        else:
            await self.r.rpush(OPEN, *entries)

    async def take_or_queue(self, session_id: str, indices: list[str]) -> Optional[tuple[str, str, str]]:
        """One atomic step: the oldest free seat anywhere as (worker, session_id, index); or, if there
        is none, queue `indices` of the new session `session_id` this worker is about to create, and
        return None. The caller must then create that session before its next `await`."""
        entry = await self._take_or_queue(keys=[OPEN], args=[_entry(self.worker, session_id, s) for s in indices])
        return _parse(entry) if entry else None

    async def reserve(self, seat: tuple[str, str, str], token_hash: str) -> None:
        """Hold a popped seat of another worker for the client with `token_hash` until it reconnects there."""
        worker, session_id, index = seat
        entry = _entry(worker, session_id, index)
        await self.r.set(f"lobby:resv:{token_hash}", entry, ex=int(RESERVATION_TTL) + 30)
        await self.r.zadd(_pending(worker), {entry: time.time() + RESERVATION_TTL})
        await self.set_owner(token_hash, worker)

    async def reserved_worker(self, token_hash: str) -> Optional[str]:
        """The worker holding a seat reserved for this token, or None."""
        entry = await self.r.get(f"lobby:resv:{token_hash}")
        return _parse(entry)[0] if entry else None

    async def claim(self, token_hash: str) -> Optional[tuple[str, str]]:
        """Called on the seat's own worker: (session_id, index) if the reservation is still valid.

        Returns None if there is none, it belongs to another worker, or the reaper already took it back.
        """
        entry = await self.r.get(f"lobby:resv:{token_hash}")
        if not entry:
            return None
        worker, session_id, index = _parse(entry)
        if worker != self.worker:
            return None
        await self.r.delete(f"lobby:resv:{token_hash}")
        if await self.r.zrem(_pending(self.worker), entry) != 1:
            return None   # expired and given back to the lobby
        return session_id, index

    async def expired(self) -> list[tuple[str, str]]:
        """Reaper: this worker's reservations past their deadline, removed from the pending set."""
        taken = []
        for entry in await self.r.zrangebyscore(_pending(self.worker), "-inf", time.time()):
            if await self.r.zrem(_pending(self.worker), entry) == 1:
                _, session_id, index = _parse(entry)
                taken.append((session_id, index))
        return taken

    async def set_owner(self, token_hash: str, worker: str) -> None:
        """Remember which worker owns this participant's session."""
        await self.r.set(f"token:{token_hash}", worker, ex=TOKEN_TTL)

    async def owner_of(self, token_hash: str) -> Optional[str]:
        """The worker that owns this participant's session, or None if unknown."""
        return await self.r.get(f"token:{token_hash}")

    # -------------------------------------------------------------- liveness
    async def heartbeat(self, timeout: float) -> bool:
        """Say "this worker is alive" for the next `timeout` seconds and make sure it is listed in `workers`.

        Returns True if it was NOT listed: another worker declared it dead and removed its seats (it
        stalled longer than the timeout), or Redis lost its data. On the very first beat this is normal.
        Order matters: once the alive key is written, CLEAR_IF_DEAD can no longer remove this worker.
        """
        await self.r.set(_alive(self.worker), "1", px=int(timeout * 1000))
        return await self.r.sadd(WORKERS, self.worker) == 1

    async def is_alive(self, worker: str) -> bool:
        """True while `worker`'s heartbeat has not expired."""
        return await self.r.exists(_alive(worker)) == 1

    async def clear_dead_workers(self) -> list[str]:
        """Find listed workers whose heartbeat expired and remove their seats. Returns the workers THIS
        call declared dead; the caller must mark their sessions interrupted (nobody else will)."""
        cleared = []
        for worker in await self.r.smembers(WORKERS):
            if worker == self.worker or await self.is_alive(worker):
                continue
            keys = [WORKERS, OPEN, _alive(worker), _pending(worker)]
            if await self._clear_if_dead(keys=keys, args=[worker, f"{worker}|"]) == 1:
                cleared.append(worker)
        return cleared
