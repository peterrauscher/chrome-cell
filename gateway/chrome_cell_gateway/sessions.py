"""Session lifecycle on top of the cell store.

A session is the lease on one cell. Every decision is re-validated by a compare-and-swap write,
so any number of gateway replicas can run this service against the same cells.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

from .errors import (
    CellBusy,
    CellNotFound,
    GatewayError,
    NoCapacity,
    NotReady,
    PoolNotFound,
    SessionNotFound,
    StoreUnavailable,
)
from .metrics import Metrics
from .models import Cell, Lease, LockOwner, OnRelease, cell_of_session
from .store import CellGone, CellStore, Conflict

log = logging.getLogger(__name__)

Clock = Callable[[], datetime]
BrowserReset = Callable[[Cell], Awaitable[None]]

# Conflicts come from concurrent writers or pod status updates; a handful of retries absorbs
# both. Running out means something keeps rewriting the pod and the caller should back off.
_MAX_CONFLICTS = 8
CLOSE_SESSION_ENDED = 1000
CLOSE_GOING_AWAY = 1001


def utcnow() -> datetime:
    return datetime.now(UTC)


class ReleaseReason(StrEnum):
    API = "api"
    EXPIRED = "expired"
    DISCONNECT = "disconnect"


class SessionSocket(Protocol):
    """A WebSocket (or group of them) serving one session on this gateway."""

    def session_changed(self, cell: Cell) -> None:
        """Called with the cell whenever its session changes, and once on attach."""

    async def close(self, code: int, message: str) -> None: ...


@dataclass(frozen=True, slots=True)
class AcquireRequest:
    pool: str | None = None
    cell: str | None = None
    ttl_seconds: int = 300
    wait_seconds: float = 0.0
    holder: str = ""
    lock: LockOwner = LockOwner.AGENT
    metadata: Mapping[str, str] | None = None


@dataclass(slots=True)
class _Attachment:
    session_id: str
    cell: Cell
    sockets: set[SessionSocket]
    renewer: asyncio.Task[None] | None = None


class SessionService:
    def __init__(
        self,
        store: CellStore,
        metrics: Metrics,
        reset_browser: BrowserReset,
        *,
        clock: Clock = utcnow,
        reap_interval: float = 5.0,
    ) -> None:
        self._store = store
        self._metrics = metrics
        self._reset_browser = reset_browser
        self._clock = clock
        self._reap_interval = reap_interval
        # Keyed by cell name: a cell has at most one live session.
        self._attachments: dict[str, _Attachment] = {}
        self._releases: dict[str, asyncio.Task[bool]] = {}
        self._background: set[asyncio.Task[object]] = set()
        self._reaper: asyncio.Task[None] | None = None
        self._unsubscribe: Callable[[], None] | None = None

    async def start(self) -> None:
        self._unsubscribe = self._store.subscribe(self._on_cell_change)
        self._reaper = asyncio.create_task(self._reap_forever(), name="lease-reaper")

    async def stop(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
        tasks: list[asyncio.Task[object]] = []
        if self._reaper is not None:
            self._reaper.cancel()
            tasks.append(self._reaper)
        for attachment in list(self._attachments.values()):
            self._end_attachment(attachment, CLOSE_GOING_AWAY, "gateway shutting down")
        tasks.extend(self._background)
        await asyncio.gather(*tasks, return_exceptions=True)

    # Queries

    def sessions(self) -> list[Cell]:
        return sorted(
            (cell for cell in self._store.cells() if cell.session is not None),
            key=lambda cell: cell.sort_key,
        )

    async def resolve(self, session_id: str) -> Cell:
        """The cell holding `session_id`, read through to the source of truth on a miss.

        A session created on another replica may not have reached this replica's watch yet;
        the id names its cell, so one GET settles it.
        """
        name = cell_of_session(session_id)
        if name is None:
            raise SessionNotFound(f"no session {session_id}")
        cell = self._store.get(name)
        if cell is not None and cell.holds(session_id):
            return cell
        cell = await self._store.fetch(name)
        if cell is None or not cell.holds(session_id):
            raise SessionNotFound(f"no session {session_id}")
        return cell

    # Commands

    async def acquire(self, request: AcquireRequest) -> Cell:
        loop = asyncio.get_running_loop()
        started = loop.time()
        result = "ok"
        pool = request.pool or ""
        try:
            cell = await self._acquire(request, deadline=started + request.wait_seconds)
            pool = cell.pool
            return cell
        except GatewayError as exc:
            result = exc.code
            raise
        finally:
            self._metrics.acquired.labels(pool, result).inc()
            self._metrics.acquire_seconds.observe(loop.time() - started)

    async def keepalive(self, session_id: str) -> Cell:
        return await self._update(session_id, lambda lease: lease.renewed(self._clock()))

    async def lock(self, session_id: str, holder: str) -> Cell:
        return await self._update(session_id, lambda lease: lease.locked_by_human(holder))

    async def unlock(self, session_id: str) -> Cell:
        return await self._update(session_id, Lease.unlocked)

    async def release(self, session_id: str, reason: ReleaseReason) -> None:
        """End the session. Raises SessionNotFound when it already ended.

        A release already running on this gateway is joined rather than repeated: closing a
        /v1/connect socket during an API release re-enters here.
        """
        task = self._releases.get(session_id)
        joined = task is not None
        if task is None:
            cell = await self.resolve(session_id)
            task = self._releases.get(session_id)
            joined = task is not None
            if task is None:
                task = asyncio.create_task(
                    self._end(cell, lambda c: c.holds(session_id), reason), name="release"
                )
                self._releases[session_id] = task
                self._track(task)
                task.add_done_callback(lambda _: self._releases.pop(session_id, None))
        # Shielded: the release completes even if the requesting client goes away.
        ended = await asyncio.shield(task)
        if not ended and not joined:
            raise SessionNotFound(f"no session {session_id}")

    # Sockets

    def attach(self, socket: SessionSocket, cell: Cell, session_id: str) -> Cell:
        """Register a socket for the session that `cell` was resolved to hold.

        Returns the newest known cell. Raises SessionNotFound if the session ended meanwhile.
        """
        current = self._store.get(cell.name)
        if current is not None and not current.is_older_than(cell):
            cell = current
        if not cell.holds(session_id):
            raise SessionNotFound(f"no session {session_id}")
        attachment = self._attachments.get(cell.name)
        if attachment is not None and attachment.session_id != session_id:
            self._end_attachment(attachment, CLOSE_SESSION_ENDED, "session ended")
            attachment = None
        if attachment is None:
            attachment = _Attachment(session_id, cell, set())
            self._attachments[cell.name] = attachment
            if cell.lease is not None and cell.lease.ttl_seconds:
                attachment.renewer = asyncio.create_task(
                    self._renew_forever(attachment), name="lease-renewer"
                )
        attachment.sockets.add(socket)
        socket.session_changed(attachment.cell)
        return attachment.cell

    def detach(self, socket: SessionSocket, session_id: str) -> None:
        name = cell_of_session(session_id)
        attachment = self._attachments.get(name) if name else None
        if attachment is None or attachment.session_id != session_id:
            return
        attachment.sockets.discard(socket)
        if not attachment.sockets:
            self._drop_attachment(attachment)

    def attached(self, session_id: str) -> bool:
        name = cell_of_session(session_id)
        attachment = self._attachments.get(name) if name else None
        return attachment is not None and attachment.session_id == session_id

    # Internals

    async def _acquire(self, request: AcquireRequest, *, deadline: float) -> Cell:
        if not self._store.synced:
            raise NotReady("cell store has not synced yet")
        self._check_target(request)
        loop = asyncio.get_running_loop()
        while True:
            generation = self._store.generation
            cell = await self._claim_first(request)
            if cell is not None:
                return cell
            remaining = deadline - loop.time()
            if remaining <= 0:
                if request.cell is not None:
                    raise CellBusy(f"cell {request.cell} is not idle")
                where = f" in pool {request.pool}" if request.pool else ""
                raise NoCapacity(f"no idle cell{where}")
            await self._store.wait_for_change(generation, remaining)

    def _check_target(self, request: AcquireRequest) -> None:
        if request.cell is not None:
            cell = self._store.get(request.cell)
            if cell is None or (request.pool is not None and cell.pool != request.pool):
                raise CellNotFound(f"no cell {request.cell}")
        elif request.pool is not None and not any(
            cell.pool == request.pool for cell in self._store.cells()
        ):
            raise PoolNotFound(f"no pool {request.pool}")

    def _candidates(self, request: AcquireRequest) -> list[Cell]:
        if request.cell is not None:
            cell = self._store.get(request.cell)
            return [cell] if cell is not None and cell.idle else []
        return sorted(
            (
                cell
                for cell in self._store.cells()
                if cell.idle and (request.pool is None or cell.pool == request.pool)
            ),
            key=lambda cell: cell.sort_key,
        )

    async def _claim_first(self, request: AcquireRequest) -> Cell | None:
        """Lease the lowest idle candidate; on conflict re-read it, then move on."""
        for candidate in self._candidates(request):
            cell: Cell | None = candidate
            for _ in range(_MAX_CONFLICTS):
                if cell is None or not cell.idle:
                    break
                lease = Lease.new(
                    cell.name,
                    holder=request.holder,
                    lock=request.lock,
                    ttl_seconds=request.ttl_seconds,
                    metadata=request.metadata or {},
                    now=self._clock(),
                )
                try:
                    claimed = await self._store.update_lease(cell, lease)
                except Conflict:
                    cell = await self._store.fetch(cell.name)
                    continue
                except CellGone:
                    break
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
        return None

    async def _update(self, session_id: str, change: Callable[[Lease], Lease]) -> Cell:
        cell = await self.resolve(session_id)
        for _ in range(_MAX_CONFLICTS):
            current = cell.session
            if current is None:
                raise SessionNotFound(f"no session {session_id}")
            lease = change(current)
            if lease == current:
                return cell
            try:
                return await self._store.update_lease(cell, lease)
            except Conflict:
                fresh = await self._store.fetch(cell.name)
            except CellGone:
                fresh = None
            if fresh is None or not fresh.holds(session_id):
                raise SessionNotFound(f"no session {session_id}")
            cell = fresh
        raise StoreUnavailable(f"cell {cell.name} kept changing; retry")

    async def _end(
        self, cell: Cell, still_ours: Callable[[Cell], bool], reason: ReleaseReason
    ) -> bool:
        """Close local sockets, then apply the on-release policy while the lease is still ours.

        Returns False when someone else ended the session first.
        """
        session_id = cell.lease.id if cell.lease is not None else None
        fields = {"session": session_id, "cell": cell.name, "reason": reason.value}
        attachment = self._attachments.get(cell.name)
        if attachment is not None and attachment.session_id == session_id:
            self._end_attachment(attachment, CLOSE_SESSION_ENDED, f"session released ({reason})")
        if cell.on_release is OnRelease.RETAIN:
            # Before the lease goes: once it is gone the next session may already own the tabs.
            try:
                await self._reset_browser(cell)
            except Exception as exc:
                log.warning("soft reset failed", extra={"fields": {**fields, "error": repr(exc)}})
        for _ in range(_MAX_CONFLICTS):
            try:
                await self._store.end_lease(cell)
            except Conflict:
                fresh = await self._store.fetch(cell.name)
            except CellGone:
                return False
            else:
                self._metrics.released.labels(cell.pool, reason.value).inc()
                log.info(
                    "session released",
                    extra={"fields": {**fields, "onRelease": cell.on_release.value}},
                )
                return True
            if fresh is None or fresh.terminating or not still_ours(fresh):
                return False
            cell = fresh
        raise StoreUnavailable(f"cell {cell.name} kept changing; retry")

    def _on_cell_change(self, old: Cell | None, new: Cell | None) -> None:
        name = new.name if new is not None else old.name if old is not None else ""
        attachment = self._attachments.get(name)
        if attachment is None:
            return
        if new is None or not new.holds(attachment.session_id):
            self._end_attachment(attachment, CLOSE_SESSION_ENDED, "session ended")
            return
        previous, attachment.cell = attachment.cell, new
        if previous.lease != new.lease:
            for socket in tuple(attachment.sockets):
                socket.session_changed(new)

    def _end_attachment(self, attachment: _Attachment, code: int, message: str) -> None:
        self._drop_attachment(attachment)
        for socket in attachment.sockets:
            self._spawn(socket.close(code, message))
        attachment.sockets.clear()

    def _drop_attachment(self, attachment: _Attachment) -> None:
        if self._attachments.get(attachment.cell.name) is attachment:
            del self._attachments[attachment.cell.name]
        if attachment.renewer is not None:
            attachment.renewer.cancel()
            self._track(attachment.renewer)

    def _spawn(self, coro: Coroutine[object, object, None]) -> None:
        self._track(asyncio.create_task(coro))

    def _track(self, task: asyncio.Task[Any]) -> None:
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _renew_forever(self, attachment: _Attachment) -> None:
        """Keep the lease alive while sockets are attached: renew once a third of ttl passed."""
        while True:
            lease = attachment.cell.lease
            if lease is None or lease.expires_at is None:
                return
            due = (lease.expires_at - self._clock()).total_seconds() - lease.ttl_seconds * 2 / 3
            await asyncio.sleep(max(due, 0.0))
            try:
                attachment.cell = await self.keepalive(attachment.session_id)
            except SessionNotFound:
                self._end_attachment(attachment, CLOSE_SESSION_ENDED, "session ended")
                return
            except GatewayError as exc:
                log.warning(
                    "lease renewal failed, retrying",
                    extra={
                        "fields": {
                            "session": attachment.session_id,
                            "cell": attachment.cell.name,
                            "error": exc.message,
                        }
                    },
                )
                await asyncio.sleep(1.0)

    async def _reap_forever(self) -> None:
        while True:
            await asyncio.sleep(self._reap_interval)
            await self.reap()

    async def reap(self) -> None:
        """Release every expired or unreadable lease not kept alive by this gateway."""
        now = self._clock()
        for cell in self._reapable(now, self._store.cells()):
            lease_id = cell.lease.id if cell.lease is not None else None

            def still_expired(c: Cell, lease_id: str | None = lease_id) -> bool:
                if not c.leased:
                    return False
                if c.lease is None:
                    return lease_id is None
                return c.lease.id == lease_id and c.lease.expired(self._clock())

            try:
                await self._end(cell, still_expired, ReleaseReason.EXPIRED)
            except GatewayError as exc:
                log.warning(
                    "reaping failed",
                    extra={
                        "fields": {"cell": cell.name, "session": lease_id, "error": exc.message}
                    },
                )

    def _reapable(self, now: datetime, cells: Iterable[Cell]) -> list[Cell]:
        found = []
        for cell in cells:
            if not cell.leased or cell.terminating:
                continue
            if cell.lease is None:
                found.append(cell)  # unreadable annotation: nobody can use or renew it
            elif cell.lease.expired(now) and not self.attached(cell.lease.id):
                found.append(cell)
        return found
