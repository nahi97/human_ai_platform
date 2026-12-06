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
                           If it is gone, that worker is treated as dead. Its value: since when (Redis
                           clock, ms) the worker has been beating without a gap.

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
Only a worker that has itself been beating without a gap for a full timeout may declare another one dead:
after Redis was unreachable or restarted from an older snapshot, every alive key may have lapsed at
once, and the other workers need one timeout to beat again.

Redis trouble: a command that timed out may still run once Redis answers again, so the client never
retries on its own (`connect`); a retried "take a seat" could take a second one. Redis is only an index
of the workers' free seats; each worker's memory is the truth, and the worker regularly makes Redis
match it (`own_seats`, lobby.Manager's seat audit). That repairs seats lost to a reply that never
arrived, and the stale state of a Redis that restarted from an old snapshot. An arrival that takes a seat
of a worker whose heartbeat is missing does not use it but puts it back (PUT_BACK): right after Redis
returns, every alive key has lapsed until the next beat, and those workers are most likely alive.
"""
from __future__ import annotations

import time
from collections import Counter
from typing import Optional

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

OPEN = "lobby:open"
RESERVATION_TTL = 30.0      # seconds a client has to reconnect to the seat's worker
TOKEN_TTL = 24 * 3600       # seconds a token -> worker entry is kept
REDIS_TIMEOUT = 5.0         # seconds to connect, and to wait for one answer


def connect(url: str) -> Redis:
    """A Redis client that fails fast and never retries by itself.

    redis-py retries a failed command up to 10 times by default. After a timeout the first attempt may
    still run once Redis answers again, so a retried "take a seat" can remove two seats and lose one (seen
    when Redis froze during a load test). Callers handle errors instead: an arrival gets "try again later",
    the heartbeat and the reaper try again on their next round.
    """
    return Redis.from_url(url, decode_responses=True, socket_timeout=REDIS_TIMEOUT,
                          socket_connect_timeout=REDIS_TIMEOUT, retry=Retry(NoBackoff(), 0))


# KEYS[1] = lobby:open, ARGV = seats of the caller's new session. Returns a seat, or nil after queueing.
TAKE_OR_QUEUE = """
local seat = redis.call('LPOP', KEYS[1])
if seat then return seat end
if #ARGV > 0 then redis.call('RPUSH', KEYS[1], unpack(ARGV)) end
return false
"""

WORKERS = "workers"

# KEYS = workers, lobby:open; ARGV = a worker id, then seats of that worker, oldest first. Puts the seats back
# at the front, unless the worker is no longer listed (declared dead: its seats must stay gone). One script,
# so it cannot interleave with CLEAR_IF_DEAD. Returns 1 if the seats were put back.
PUT_BACK = """
if redis.call('SISMEMBER', KEYS[1], ARGV[1]) == 0 then return 0 end
for i = #ARGV, 2, -1 do redis.call('LPUSH', KEYS[2], ARGV[i]) end
return 1
"""

# Redis's own clock in milliseconds. One clock for every worker, so no clocks are compared between machines.
NOW_MS = "local t = redis.call('TIME') local now = t[1] * 1000 + math.floor(t[2] / 1000)\n"

# KEYS = this worker's alive key, workers; ARGV = timeout in ms, worker id. The key keeps the time the
# current run of beats started; after a gap (key expired) a new run starts now. Returns 1 if the worker
# was NOT listed in `workers`, else 0.
HEARTBEAT = NOW_MS + """
local since = redis.call('GET', KEYS[1]) or string.format('%.0f', now)
redis.call('SET', KEYS[1], since, 'PX', ARGV[1])
return redis.call('SADD', KEYS[2], ARGV[2])
"""

# KEYS = workers, lobby:open, the worker's alive key, its pending set, the CALLER's alive key;
# ARGV = worker id, its seat prefix, ms the caller must have been beating without a gap. Returns 1 if this
# call declared the worker dead and removed its seats, else 0 (alive, done already, or the caller itself
# has not been beating steadily for long enough: see clear_dead_workers).
CLEAR_IF_DEAD = NOW_MS + """
local mine = redis.call('GET', KEYS[5])
if not mine or now - tonumber(mine) < tonumber(ARGV[3]) then return 0 end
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
        self._heartbeat = redis.register_script(HEARTBEAT)
        self._put_back = redis.register_script(PUT_BACK)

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

    async def own_seats(self) -> tuple[Counter[tuple[str, str]], set[tuple[str, str]]]:
        """This worker's seats as Redis lists them, as (session_id, index): the free ones with how often each
        is listed (normally once), and the ones reserved for a participant on their way here."""
        listed: Counter[tuple[str, str]] = Counter()
        for entry in await self.r.lrange(OPEN, 0, -1):
            worker, session_id, index = _parse(entry)
            if worker == self.worker:
                listed[(session_id, index)] += 1
        reserved = {_parse(e)[1:] for e in await self.r.zrange(_pending(self.worker), 0, -1)}
        return listed, reserved

    async def remove_seat(self, session_id: str, index: str, keep: int = 0) -> None:
        """Take this worker's seat out of the free list, leaving `keep` copies (the oldest one first)."""
        entry = _entry(self.worker, session_id, index)
        if keep == 0:
            await self.r.lrem(OPEN, 0, entry)
            return
        copies = len(await self.r.lpos(OPEN, entry, count=0))
        if copies > keep:
            await self.r.lrem(OPEN, keep - copies, entry)   # negative count: remove from the back (newest)

    async def put_back(self, seats: list[tuple[str, str, str]]) -> None:
        """Return taken seats (worker, session_id, index), oldest first, to the front of the free list,
        except those of workers no longer listed in `workers`."""
        by_worker: dict[str, list[str]] = {}
        for worker, session_id, index in seats:
            by_worker.setdefault(worker, []).append(_entry(worker, session_id, index))
        for worker, entries in by_worker.items():
            await self._put_back(keys=[WORKERS, OPEN], args=[worker, *entries])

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
        One script, so once the alive key is written CLEAR_IF_DEAD can no longer remove this worker.
        """
        args = [int(timeout * 1000), self.worker]
        return await self._heartbeat(keys=[_alive(self.worker), WORKERS], args=args) == 1

    async def is_alive(self, worker: str) -> bool:
        """True while `worker`'s heartbeat has not expired."""
        return await self.r.exists(_alive(worker)) == 1

    async def clear_dead_workers(self, steady: float) -> list[str]:
        """Find listed workers whose heartbeat expired and remove their seats. Returns the workers THIS
        call declared dead; the caller must mark their sessions interrupted (nobody else will).

        No verdict unless this worker has itself been beating without a gap for `steady` seconds (the
        worker timeout). If its own beats stopped too, the cause may be on this side or in Redis (it was
        unreachable, or restarted from an older snapshot and every alive key lapsed at once): the others
        get one timeout to beat again before their silence counts.
        """
        cleared = []
        for worker in await self.r.smembers(WORKERS):
            if worker == self.worker or await self.is_alive(worker):
                continue
            keys = [WORKERS, OPEN, _alive(worker), _pending(worker), _alive(self.worker)]
            args = [worker, f"{worker}|", int(steady * 1000)]
            if await self._clear_if_dead(keys=keys, args=args) == 1:
                cleared.append(worker)
        return cleared
