"""The cell store: a local view of every cell plus conditional writes to the source of truth.

Reads from the local view may lag; `fetch` reads the source of truth. Writes are
compare-and-swap against the version of the `Cell` the caller decided on, so a stale view can
cost a retry but never a double lease.

The local view only moves forward. Observations of a cell (watch events, list results, direct
reads, write responses) are ordered by resourceVersion per cell name, across pod incarnations,
and deletions leave a tombstone version, so a late event about an old pod can never overwrite or
evict what a newer observation installed.
"""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterable

from ..models import Cell, IPAddress, Lease, version_number

log = logging.getLogger(__name__)

# Called with (previous, current); either side is None when the cell appears or disappears.
CellListener = Callable[[Cell | None, Cell | None], None]
SocketCloser = Callable[[], Awaitable[None]]


class Conflict(Exception):
    """The cell changed since the caller read it. Re-read and re-decide."""


class CellGone(Exception):
    """The cell no longer exists."""


class CellStore(ABC):
    def __init__(self) -> None:
        self._cells: dict[str, Cell] = {}
        # Highest version observed per name, kept after deletion as a tombstone.
        self._seen: dict[str, int] = {}
        self._listeners: list[CellListener] = []
        self._generation = 0
        self._waiters: set[asyncio.Future[None]] = set()
        self._synced = asyncio.Event()

    @abstractmethod
    async def start(self) -> None: ...

    @abstractmethod
    async def stop(self) -> None: ...

    @abstractmethod
    async def fetch(self, name: str) -> Cell | None:
        """Read one cell from the source of truth, refreshing the local view."""

    @abstractmethod
    async def update_lease(self, cell: Cell, lease: Lease) -> Cell:
        """Write the lease if `cell` is still current. Raises Conflict or CellGone."""

    @abstractmethod
    async def end_lease(self, cell: Cell, close_sockets: SocketCloser) -> None:
        """End the lease `cell` holds, if `cell` is still current. Raises Conflict or CellGone.

        Each store orders the steps so that no socket of the ending session can reach the
        browser of the cell's next session: it calls `close_sockets` at the right point.
        """

    @abstractmethod
    def peer_addresses(self) -> frozenset[IPAddress]:
        """The addresses cells connect from, as parse_ip returns them: the gateway refuses
        requests from them. Complete once `synced` is true; before that, nothing is trusted."""

    @property
    def synced(self) -> bool:
        return self._synced.is_set()

    def cells(self) -> Iterable[Cell]:
        return self._cells.values()

    def get(self, name: str) -> Cell | None:
        return self._cells.get(name)

    def pools(self) -> set[str]:
        return {cell.pool for cell in self._cells.values()}

    @property
    def generation(self) -> int:
        """Increments on every change; pair with `wait_for_change` to avoid lost wakeups."""
        return self._generation

    def subscribe(self, listener: CellListener) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    async def wait_for_change(self, generation: int, timeout: float) -> None:
        """Return once the store has moved past `generation`, or after `timeout` seconds."""
        if self._generation != generation or timeout <= 0:
            return
        waiter = asyncio.get_running_loop().create_future()
        self._waiters.add(waiter)
        try:
            async with asyncio.timeout(timeout):
                await waiter
        except TimeoutError:
            pass
        finally:
            self._waiters.discard(waiter)

    def wake_waiters(self) -> None:
        """Return every pending `wait_for_change` now, as if something had changed."""
        for waiter in self._waiters:
            if not waiter.done():
                waiter.set_result(None)
        self._waiters.clear()

    def _advance(self, name: str, version: str) -> bool:
        """Record an observation; False if it is not newer than what was already seen."""
        number = version_number(version)
        if number is None:
            return True  # an API server without numeric versions: trust arrival order
        seen = self._seen.get(name)
        if seen is not None and number <= seen:
            return False
        self._seen[name] = number
        return True

    def _put(self, cell: Cell) -> None:
        """Merge an observation of a cell into the local view, if it is the newest."""
        if not self._advance(cell.name, cell.version):
            return
        old = self._cells.get(cell.name)
        self._cells[cell.name] = cell
        if old != cell:
            self._emit(old, cell)

    def _remove(self, name: str, version: str) -> None:
        """Apply a deletion observed at `version`, if nothing newer was seen for the name."""
        if not self._advance(name, version):
            return
        old = self._cells.pop(name, None)
        if old is not None:
            self._emit(old, None)

    def _replace_all(self, cells: Iterable[Cell], version: str) -> None:
        """Merge a full listing taken at collection `version` (after a relist)."""
        listed = {cell.name: cell for cell in cells}
        for cell in listed.values():
            self._put(cell)
        list_version = version_number(version)
        for name in [n for n in self._cells if n not in listed]:
            seen = self._seen.get(name)
            # Absent from the list: deleted at or before the list, unless observed after it.
            if list_version is None or seen is None or seen <= list_version:
                self._seen.pop(name, None)
                self._remove(name, version)
        self._synced.set()

    def _emit(self, old: Cell | None, new: Cell | None) -> None:
        self._generation += 1
        self.wake_waiters()
        for listener in tuple(self._listeners):
            try:
                listener(old, new)
            except Exception:
                log.exception("cell listener failed")
