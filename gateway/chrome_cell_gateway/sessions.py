"""Session lifecycle on top of the cell store.

A session is the lease on one cell. Every decision is re-validated by a compare-and-swap write
against an authoritative read, so any number of gateway replicas can run this service against
the same cells.

Sockets this replica holds to a cell (CDP, cast, desktop) are registered under the cell's owner,
(pod uid, session id). They are opened only after an authoritative read, and closed the moment
the owner changes, whichever replica or cause changed it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

from .closing import CLOSE_SECONDS
from .errors import (
    CellBusy,
    CellNotFound,
    GatewayError,
    NoCapacity,
    NotReady,
    SessionNotFound,
    ShuttingDown,
    StoreUnavailable,
)
from .metrics import Metrics
from .models import Cell, Lease, LockOwner, Profile, cell_of_session
from .store import CellGone, CellStore, Conflict
from .store.kubernetes import Backoff

log = logging.getLogger(__name__)

Clock = Callable[[], datetime]
Owner = tuple[str, str | None]
CellPredicate = Callable[[Cell], bool]

# Conflicts come from concurrent writers or pod status updates; a handful of retries absorbs
# both. Running out means something keeps rewriting the pod and the caller should back off.
_MAX_CONFLICTS = 8
# A claim whose outcome is unknown is checked again after these delays (seconds).
_SETTLE_DELAYS = (0.0, 2.0, 10.0, 30.0)
# Long enough for every bounded close (closing.CLOSE_SECONDS per side) to finish.
_CLOSE_WAIT_SECONDS = 3 * CLOSE_SECONDS
# A DevTools frontend loads hundreds of files at once, each confirmed against the source of
# truth: one read answers every confirmation of the same session for this long.
_CONFIRM_SECONDS = 2.0
CLOSE_SESSION_ENDED = 1000
CLOSE_GOING_AWAY = 1001
UNKNOWN_POOL = "unknown"


def utcnow() -> datetime:
    return datetime.now(UTC)


class ReleaseReason(StrEnum):
    API = "api"
    EXPIRED = "expired"
    DISCONNECT = "disconnect"


class SessionSocket(Protocol):
    """A WebSocket (or group of them) this gateway holds open to one cell."""

    def session_changed(self, cell: Cell) -> None:
        """Called with the cell whenever its session changes, and once on attach."""

    async def close(self, code: int, message: str) -> None:
        """Close and return once the socket no longer reaches the cell."""


@dataclass(frozen=True, slots=True)
class AcquireRequest:
    pool: str | None = None
    cell: str | None = None
    ttl_seconds: int = 300
    wait_seconds: float = 0.0
    holder: str = ""
    lock: LockOwner = LockOwner.AGENT
    metadata: Mapping[str, str] | None = None

    @property
    def scoped(self) -> bool:
        return self.pool is not None or self.cell is not None

    def matches(self, cell: Cell) -> bool:
        """Persistent profiles (someone's logins) are only reached by naming pool or cell."""
        if not self.scoped:
            return cell.profile is Profile.EPHEMERAL
        return (self.pool is None or cell.pool == self.pool) and (
            self.cell is None or cell.name == self.cell
        )


class SocketKind(StrEnum):
    AGENT = "agent"  # CDP and devtools sockets
    CAST = "cast"
    DESKTOP = "desktop"


@dataclass(frozen=True, slots=True)
class _Target:
    """What one release task ends.

    The key carries its purpose: a release by the session's owner never joins a reaper task
    for the same lease, whose condition (expired, stopped) may not hold.
    """

    key: tuple[str, str]
    name: str
    holds: CellPredicate
    lease_id: str | None  # None for an unreadable lease annotation
    reason: ReleaseReason

    @classmethod
    def ownership(cls, session_id: str, name: str, reason: ReleaseReason) -> _Target:
        return cls(
            key=("owner", session_id),
            name=name,
            holds=_holds(session_id),
            lease_id=session_id,
            reason=reason,
        )

    def landed(self, cell: Cell | None, uid: str) -> bool:
        """After a DELETE of pod `uid` whose answer was lost, the fresh read `cell` shows it
        went through: that pod is gone (or replaced), or terminating with this lease on it."""
        if cell is None or cell.uid != uid:
            return True
        if not cell.terminating:
            return False
        if self.lease_id is None:
            return cell.leased and cell.lease is None
        return cell.lease is not None and cell.lease.id == self.lease_id


@dataclass(slots=True)
class _Sockets:
    """What this replica holds open to one cell under one owner."""

    owner: Owner
    cell: Cell
    sockets: dict[SessionSocket, SocketKind] = field(default_factory=dict)
    renewer: asyncio.Task[None] | None = None

    @property
    def keeps_alive(self) -> bool:
        """An agent is connected, or a human drives through a cast. Watching never counts."""
        kinds = set(self.sockets.values())
        if SocketKind.AGENT in kinds:
            return True
        lease = self.cell.session
        return SocketKind.CAST in kinds and lease is not None and lease.lock is LockOwner.HUMAN


class SessionService:
    def __init__(
        self,
        store: CellStore,
        metrics: Metrics,
        *,
        clock: Clock = utcnow,
        reap_interval: float = 5.0,
        release_wait: float = 10.0,
    ) -> None:
        self._store = store
        self._metrics = metrics
        self._clock = clock
        self._reap_interval = reap_interval
        self._release_wait = release_wait
        self._sockets: dict[str, _Sockets] = {}
        # Close calls in flight, per (cell, owner), so a release can wait for them.
        self._closing: dict[tuple[str, Owner], set[asyncio.Task[None]]] = {}
        self._releases: dict[tuple[str, str], asyncio.Task[bool]] = {}
        # Claims nobody will use, being ended: shutdown waits for them like for releases.
        self._abandons: set[asyncio.Task[None]] = set()
        self._confirmed: dict[str, tuple[float, asyncio.Task[Cell]]] = {}
        self._background: set[asyncio.Task[Any]] = set()
        self._reaper: asyncio.Task[None] | None = None
        self._refusing = False
        self._unsubscribe: Callable[[], None] | None = None

    async def start(self) -> None:
        self._unsubscribe = self._store.subscribe(self._on_cell_change)
        self._reaper = asyncio.create_task(self._reap_forever(), name="lease-reaper")

    async def stop(self, grace: float = 5.0) -> None:
        """Close every socket, give releases and abandoned claims `grace` seconds in all (the
        releases those claims start included), cancel the rest."""
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        if self._reaper is not None:
            self._reaper.cancel()
        for entry in list(self._sockets.values()):
            self._revoke(entry, CLOSE_GOING_AWAY, "gateway shutting down")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + grace
        while (pending := {*self._releases.values(), *self._abandons}) and (
            remaining := deadline - loop.time()
        ) > 0:
            await asyncio.wait(pending, timeout=remaining)
        closing = self._all_closing()
        for task in self._background:
            if task not in closing:
                task.cancel()
        await asyncio.gather(
            *(t for t in (self._reaper, *self._background) if t is not None),
            return_exceptions=True,
        )

    # Queries

    def sessions(self) -> list[Cell]:
        return sorted(
            (cell for cell in self._store.cells() if cell.session is not None),
            key=lambda cell: cell.sort_key,
        )

    async def resolve(self, session_id: str) -> Cell:
        """The cell holding `session_id`, for reads. Reads through on a cache miss."""
        name = _cell_name(session_id)
        cell = self._store.get(name)
        if cell is not None and cell.holds(session_id):
            return cell
        return await self.authorize(session_id)

    async def authorize(self, session_id: str) -> Cell:
        """The cell holding `session_id`, confirmed by the source of truth, not the cache."""
        cell = await self._store.fetch(_cell_name(session_id))
        if cell is None or not cell.holds(session_id):
            raise SessionNotFound(f"no session {session_id}")
        return cell

    async def confirm(self, session_id: str) -> Cell:
        """`authorize`, with one read shared by every call within _CONFIRM_SECONDS of it.

        For requests that carry a session's ticket: a stale cache must not let them through,
        but a page load must not cost a read per file either.
        """
        now = asyncio.get_running_loop().time()
        entry = self._confirmed.get(session_id)
        if entry is None or now - entry[0] > _CONFIRM_SECONDS:
            self._confirmed = {
                sid: kept
                for sid, kept in self._confirmed.items()
                if now - kept[0] <= _CONFIRM_SECONDS
            }
            read = asyncio.create_task(self.authorize(session_id))
            # Shared by callers that may all go away; nobody must be left with its error.
            read.add_done_callback(lambda t: t.cancelled() or t.exception())
            entry = (now, read)
            self._confirmed[session_id] = entry
        return await asyncio.shield(entry[1])

    # Commands

    async def acquire(self, request: AcquireRequest) -> Cell:
        loop = asyncio.get_running_loop()
        started = loop.time()
        result = "ok"
        pool = self._pool_label(request.pool)
        try:
            cell = await self._acquire(request, deadline=started + request.wait_seconds)
            pool = cell.pool
            return cell
        except GatewayError as exc:
            result = exc.code
            raise
        except asyncio.CancelledError:
            result = "cancelled"
            raise
        except BaseException:
            result = "error"
            raise
        finally:
            self._metrics.acquired.labels(pool, result).inc()
            self._metrics.acquire_seconds.observe(loop.time() - started)

    def refuse_acquires(self) -> None:
        """From now on acquires fail with ShuttingDown, waiting ones included."""
        self._refusing = True
        self._store.wake_waiters()

    async def keepalive(self, session_id: str) -> Cell:
        return await self._update(session_id, lambda lease: lease.renewed(self._clock()))

    async def lock(self, session_id: str, holder: str) -> Cell:
        return await self._update(session_id, lambda lease: lease.locked_by_human(holder))

    async def unlock(self, session_id: str) -> Cell:
        return await self._update(session_id, Lease.unlocked)

    async def release(self, session_id: str, reason: ReleaseReason) -> None:
        """End the session. Raises SessionNotFound when it already ended.

        The release starts at once and reads the cell itself. One that cannot finish within
        `release_wait` keeps going in the background and the caller gets StoreUnavailable.
        """
        task = self._start_release(_Target.ownership(session_id, _cell_name(session_id), reason))
        try:
            async with asyncio.timeout(self._release_wait):
                ended = await asyncio.shield(task)
        except TimeoutError:
            raise StoreUnavailable("release still in progress; it continues") from None
        if not ended:
            raise SessionNotFound(f"no session {session_id}")

    def release_later(self, session_id: str, reason: ReleaseReason) -> None:
        """End a session this gateway owned, retrying in the background until it is gone."""
        self._start_release(_Target.ownership(session_id, _cell_name(session_id), reason))

    # Sockets

    def attach(self, socket: SessionSocket, cell: Cell, *, kind: SocketKind) -> Cell:
        """Register a socket opened to `cell`, as read from the source of truth.

        Raises SessionNotFound when the cell has changed owner since that read.
        """
        current = self._store.get(cell.name)
        owner = cell.owner
        if current is None or owner is None or current.owner != owner:
            raise SessionNotFound(f"cell {cell.name} changed hands")
        entry = self._sockets.get(cell.name)
        if entry is not None and entry.owner != owner:
            self._revoke(entry, CLOSE_SESSION_ENDED, "session ended")
            entry = None
        if entry is None:
            entry = _Sockets(owner, current)
            self._sockets[cell.name] = entry
        entry.sockets[socket] = kind
        self._update_renewer(entry)
        socket.session_changed(entry.cell)
        return entry.cell

    def detach(self, socket: SessionSocket, cell_name: str) -> None:
        entry = self._sockets.get(cell_name)
        if entry is None or entry.sockets.pop(socket, None) is None:
            return
        self._update_renewer(entry)
        if not entry.sockets:
            del self._sockets[cell_name]

    def attached(self, session_id: str) -> bool:
        """Whether this gateway keeps the session alive (and so the reaper leaves it)."""
        entry = self._sockets.get(cell_of_session(session_id) or "")
        return entry is not None and entry.owner[1] == session_id and entry.keeps_alive

    async def close_cell(self, name: str, owner: Owner | None) -> None:
        """Close this replica's sockets to `name` held under `owner`, and wait until closed."""
        if owner is None:
            return
        entry = self._sockets.get(name)
        if entry is not None and entry.owner == owner:
            self._revoke(entry, CLOSE_SESSION_ENDED, "session released")
        tasks = self._closing.get((name, owner))
        if tasks:
            # Every close is bounded on its own; this bound only guards against a socket type
            # that is not. Kubernetes fences what is left by deleting the pod anyway.
            await asyncio.wait(tasks, timeout=_CLOSE_WAIT_SECONDS)

    # Acquire internals

    async def _acquire(self, request: AcquireRequest, *, deadline: float) -> Cell:
        if not self._store.synced:
            raise NotReady("cell store has not synced yet")
        if request.cell is not None and self._store.get(request.cell) is None:
            raise CellNotFound(f"no cell {request.cell}")
        loop = asyncio.get_running_loop()
        while True:
            if self._refusing:
                raise ShuttingDown("the gateway is shutting down; retry elsewhere")
            generation = self._store.generation
            cell = await self._claim_first(request)
            if cell is not None:
                return cell
            remaining = deadline - loop.time()
            if remaining <= 0:
                if request.cell is not None:
                    raise CellBusy(f"cell {request.cell} is not idle")
                where = f" in pool {request.pool}" if request.pool else ""
                hint = ""
                if not request.scoped and any(
                    c.idle and c.profile is Profile.PERSISTENT for c in self._store.cells()
                ):
                    hint = "; idle cells with persistent profiles exist, but persistent pools "
                    hint += "must be requested by name"
                raise NoCapacity(f"no idle cell{where}{hint}")
            if self._refusing:  # refused while the claim was in flight: its wake-up is gone
                raise ShuttingDown("the gateway is shutting down; retry elsewhere")
            await self._store.wait_for_change(generation, remaining)

    def _pool_label(self, pool: str | None) -> str:
        # Label values come only from pools the store knows, never from raw request input.
        if pool is None:
            return ""
        return pool if pool in self._store.pools() else UNKNOWN_POOL

    async def _claim_first(self, request: AcquireRequest) -> Cell | None:
        """Lease the lowest idle candidate; on conflict re-read it and re-check, else move on."""
        candidates = sorted(
            (c for c in self._store.cells() if c.idle and request.matches(c)),
            key=lambda c: c.sort_key,
        )
        for candidate in candidates:
            cell: Cell | None = candidate
            for _ in range(_MAX_CONFLICTS):
                if cell is None or not cell.idle or not request.matches(cell):
                    break
                try:
                    return await self._claim(request, cell)
                except Conflict:
                    cell = await self._store.fetch(cell.name)
                except CellGone:
                    break
        return None

    async def _claim(self, request: AcquireRequest, cell: Cell) -> Cell:
        """Write a new lease on `cell`. Raises Conflict/CellGone when the write lost.

        The nonce exists before the write, so a write whose outcome is unknown (an error
        after sending, or the caller going away) is settled against the source of truth:
        the session is returned, or released, never left behind.
        """
        lease = Lease.new(
            cell.name,
            holder=request.holder,
            lock=request.lock,
            ttl_seconds=request.ttl_seconds,
            metadata=request.metadata or {},
            now=self._clock(),
        )
        write = asyncio.ensure_future(self._store.update_lease(cell, lease))
        try:
            try:
                claimed = await asyncio.shield(write)
            except (Conflict, CellGone, asyncio.CancelledError):
                raise
            except Exception as exc:
                claimed = await self._settle(write, cell, lease, exc)
        except asyncio.CancelledError:
            self._start_abandon(write, lease.id)
            raise
        log.info(
            "session acquired",
            extra={
                "fields": {
                    "session": lease.id,
                    "cell": claimed.name,
                    "pool": claimed.pool,
                    "holder": lease.holder,
                    "ttlSeconds": lease.ttl_seconds,
                }
            },
        )
        return claimed

    async def _settle(
        self, write: asyncio.Future[Cell], cell: Cell, lease: Lease, error: Exception
    ) -> Cell:
        log.warning(
            "claim outcome unknown, checking",
            extra={"fields": {"session": lease.id, "cell": cell.name, "error": repr(error)}},
        )
        try:
            fresh = await self._store.fetch(cell.name)
        except Exception:
            self._start_abandon(write, lease.id)
            raise StoreUnavailable(f"claim on {cell.name} has an unknown outcome") from error
        if fresh is not None and fresh.holds(lease.id):
            return fresh
        if fresh is not None and fresh.uid == cell.uid and fresh.version == cell.version:
            # Unchanged: the write may still land. Make sure it does not stay if it does.
            self._start_abandon(write, lease.id)
        raise Conflict(cell.name)

    def _start_abandon(self, write: asyncio.Future[Cell], lease_id: str) -> None:
        # Registered before the write settles, so shutdown drains it even then.
        task = asyncio.create_task(self._abandon(write, lease_id))
        self._abandons.add(task)
        task.add_done_callback(self._abandons.discard)
        self._track(task)

    async def _abandon(self, write: asyncio.Future[Cell], lease_id: str) -> None:
        """Release a claim nobody will use, should it exist now or appear a little later."""
        await asyncio.wait([write])
        for delay in _SETTLE_DELAYS:
            await asyncio.sleep(delay)
            target = _Target.ownership(lease_id, _cell_name(lease_id), ReleaseReason.DISCONNECT)
            if await self._start_release(target):
                return
            if not write.cancelled() and write.exception() is None:
                return  # it landed, and someone else has ended it since

    # Mutation internals

    async def _update(self, session_id: str, change: Callable[[Lease], Lease]) -> Cell:
        cell = await self.authorize(session_id)
        for _ in range(_MAX_CONFLICTS):
            current = cell.session
            if current is None:
                raise SessionNotFound(f"no session {session_id}")
            lease = change(current)
            if lease == current:
                return cell  # an authoritative read, so equality is the truth
            try:
                return await self._store.update_lease(cell, lease)
            except Conflict:
                cell = await self.authorize(session_id)
            except CellGone:
                raise SessionNotFound(f"no session {session_id}") from None
        raise StoreUnavailable(f"cell {cell.name} kept changing; retry")

    # Release internals

    def _start_release(self, target: _Target) -> asyncio.Task[bool]:
        """One task per target key at a time; a second caller joins the running one."""
        task = self._releases.get(target.key)
        if task is None:
            task = asyncio.create_task(self._release_until_done(target))
            self._releases[target.key] = task
            self._track(task)
            task.add_done_callback(lambda _: self._releases.pop(target.key, None))
        return task

    async def _release_until_done(self, target: _Target) -> bool:
        """Retry until the release lands or the lease is observed gone. True if we ended it."""
        backoff = Backoff()
        deleting: Cell | None = None  # the confirmed pod a DELETE may have been sent for
        while True:
            try:
                cell = await self._store.fetch(target.name)
                if deleting is not None and target.landed(cell, deleting.uid):
                    # The DELETE went through but its answer was lost.
                    self._released(deleting, target)
                    return True
                if cell is None or not target.holds(cell):
                    return False
                deleting = cell
                return await self._end(cell, target)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning(
                    "release failed, retrying",
                    extra={"fields": {"cell": target.name, "key": target.key, "error": repr(exc)}},
                )
                await backoff.sleep()

    async def _end(self, cell: Cell, target: _Target) -> bool:
        """End the lease on the observed `cell`; False when someone else ended it first."""
        for _ in range(_MAX_CONFLICTS):
            owner = cell.owner

            async def close_sockets(name: str = cell.name, owner: Owner | None = owner) -> None:
                await self.close_cell(name, owner)

            try:
                await self._store.end_lease(cell, close_sockets)
            except Conflict:
                fresh = await self._store.fetch(cell.name)
                if fresh is None or not target.holds(fresh):
                    return False
                cell = fresh
                continue
            except CellGone:
                return False
            self._released(cell, target)
            return True
        raise StoreUnavailable(f"cell {cell.name} kept changing")

    def _released(self, cell: Cell, target: _Target) -> None:
        self._metrics.released.labels(cell.pool, target.reason.value).inc()
        log.info(
            "session released",
            extra={
                "fields": {
                    "session": target.lease_id,
                    "cell": cell.name,
                    "reason": target.reason.value,
                }
            },
        )

    # Reaper

    async def _reap_forever(self) -> None:
        while True:
            await asyncio.sleep(self._reap_interval)
            try:
                self.reap()
            except Exception:
                log.exception("reaper pass failed")

    def reap(self) -> list[asyncio.Task[bool]]:
        """Start releasing every lease nobody can use any more: expired and not kept alive by
        this gateway, unreadable, or on a pod whose containers have stopped for good."""
        now = self._clock()
        tasks = []
        for cell in self._reapable(now, self._store.cells()):
            if cell.lease is None:
                target = _Target(
                    key=("reap", f"{cell.name}/{cell.uid}"),
                    name=cell.name,
                    holds=_unreadable(cell.uid),
                    lease_id=None,
                    reason=ReleaseReason.EXPIRED,
                )
            else:
                target = _Target(
                    key=("reap", cell.lease.id),
                    name=cell.name,
                    holds=self._dead(cell.lease.id),
                    lease_id=cell.lease.id,
                    reason=ReleaseReason.EXPIRED,
                )
            tasks.append(self._start_release(target))
        return tasks

    def _reapable(self, now: datetime, cells: Iterable[Cell]) -> list[Cell]:
        found = []
        for cell in cells:
            if not cell.leased or cell.terminating:
                continue
            if cell.lease is None:
                found.append(cell)  # unreadable annotation: nobody can use or renew it
            elif cell.stopped:
                found.append(cell)  # e.g. evicted under node pressure; the operator leaves it
            elif cell.lease.expired(now) and not self.attached(cell.lease.id):
                found.append(cell)
        return found

    def _dead(self, lease_id: str) -> CellPredicate:
        def check(cell: Cell) -> bool:
            session = cell.session
            return (
                session is not None
                and session.id == lease_id
                and (cell.stopped or session.expired(self._clock()))
            )

        return check

    # Socket internals

    def _on_cell_change(self, old: Cell | None, new: Cell | None) -> None:
        ended = old.session if old is not None else None
        if ended is not None and (new is None or not new.holds(ended.id)):
            self._confirmed.pop(ended.id, None)
        name = new.name if new is not None else old.name if old is not None else ""
        entry = self._sockets.get(name)
        if entry is None:
            return
        if new is None or new.owner != entry.owner:
            self._revoke(entry, CLOSE_SESSION_ENDED, "session ended")
            return
        previous, entry.cell = entry.cell, new
        if previous.lease != new.lease:
            self._update_renewer(entry)
            for socket in tuple(entry.sockets):
                socket.session_changed(new)

    def _revoke(self, entry: _Sockets, code: int, message: str) -> None:
        name = entry.cell.name
        if self._sockets.get(name) is entry:
            del self._sockets[name]
        if entry.renewer is not None:
            entry.renewer.cancel()
            self._track(entry.renewer)
            entry.renewer = None
        closing = self._closing.setdefault((name, entry.owner), set())
        for socket in entry.sockets:
            task = asyncio.create_task(socket.close(code, message))
            closing.add(task)
            self._track(task)
            task.add_done_callback(lambda t, key=(name, entry.owner): self._closed(key, t))
        entry.sockets.clear()
        if not closing:
            del self._closing[(name, entry.owner)]

    def _closed(self, key: tuple[str, Owner], task: asyncio.Task[None]) -> None:
        tasks = self._closing.get(key)
        if tasks is not None:
            tasks.discard(task)
            if not tasks:
                del self._closing[key]

    def _all_closing(self) -> set[asyncio.Task[None]]:
        return {task for tasks in self._closing.values() for task in tasks}

    def _update_renewer(self, entry: _Sockets) -> None:
        lease = entry.cell.session
        wanted = entry.keeps_alive and lease is not None and lease.ttl_seconds > 0
        if wanted and entry.renewer is None:
            entry.renewer = asyncio.create_task(self._renew_forever(entry), name="renewer")
        elif not wanted and entry.renewer is not None:
            entry.renewer.cancel()
            self._track(entry.renewer)
            entry.renewer = None

    async def _renew_forever(self, entry: _Sockets) -> None:
        """Renew the lease each third of its ttl for as long as the entry keeps it alive."""
        session_id = entry.owner[1]
        if session_id is None:
            return
        while True:
            lease = entry.cell.lease
            if lease is None or lease.expires_at is None:
                return
            due = (lease.expires_at - self._clock()).total_seconds() - lease.ttl_seconds * 2 / 3
            await asyncio.sleep(max(due, 0.0))
            try:
                renewed = await self.keepalive(session_id)
                if renewed.owner == entry.owner:
                    entry.cell = renewed
            except SessionNotFound:
                self._revoke(entry, CLOSE_SESSION_ENDED, "session ended")
                return
            except Exception as exc:
                log.warning(
                    "lease renewal failed, retrying",
                    extra={"fields": {"session": session_id, "error": repr(exc)}},
                )
                await asyncio.sleep(1.0)

    def _track(self, task: asyncio.Task[Any]) -> None:
        self._background.add(task)
        task.add_done_callback(self._background.discard)


def _cell_name(session_id: str) -> str:
    name = cell_of_session(session_id)
    if name is None:
        raise SessionNotFound(f"no session {session_id}")
    return name


def _holds(session_id: str) -> CellPredicate:
    return lambda cell: cell.holds(session_id)


def _unreadable(uid: str) -> CellPredicate:
    return lambda cell: (
        cell.uid == uid and cell.leased and cell.lease is None and not cell.terminating
    )
