"""The cell store: a local view of every cell plus conditional writes to the source of truth.

Reads come from the local view and may lag. Writes are compare-and-swap against the version
of the `Cell` the caller decided on, so a stale view can cost a retry but never a double lease.
"""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable

from ..models import Cell, Lease

log = logging.getLogger(__name__)

# Called with (previous, current); either side is None when the cell appears or disappears.
CellListener = Callable[[Cell | None, Cell | None], None]


class Conflict(Exception):
    """The cell changed since the caller read it. Re-read and re-decide."""


class CellGone(Exception):
    """The cell no longer exists."""


class CellStore(ABC):
    def __init__(self) -> None:
        self._cells: dict[str, Cell] = {}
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
    async def update_lease(self, cell: Cell, lease: Lease | None) -> Cell:
        """Set or clear the lease if `cell` is still current. Raises Conflict or CellGone."""

    @abstractmethod
    async def end_lease(self, cell: Cell) -> None:
        """Apply the cell's on-release policy if `cell` is still current.

        Raises Conflict or CellGone.
        """

    @property
    def synced(self) -> bool:
        return self._synced.is_set()

    def cells(self) -> Iterable[Cell]:
        return self._cells.values()

    def get(self, name: str) -> Cell | None:
        return self._cells.get(name)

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

    def _put(self, cell: Cell) -> None:
        """Merge a newer copy of a cell into the local view."""
        old = self._cells.get(cell.name)
        if old is not None and (old == cell or cell.is_older_than(old)):
            return
        self._cells[cell.name] = cell
        self._emit(old, cell)

    def _remove(self, name: str, uid: str) -> None:
        old = self._cells.get(name)
        if old is None or old.uid != uid:
            return
        del self._cells[name]
        self._emit(old, None)

    def _replace_all(self, cells: dict[str, Cell]) -> None:
        """Swap in a full listing (after a relist), emitting only real differences."""
        old_cells = self._cells
        for name, old in old_cells.items():
            listed = cells.get(name)
            if listed is not None and listed.is_older_than(old):
                # A write-through landed after the list was served.
                cells[name] = old
        self._cells = cells
        for name, old in old_cells.items():
            if name not in cells:
                self._emit(old, None)
        for name, cell in cells.items():
            old = old_cells.get(name)
            if old != cell:
                self._emit(old, cell)
        self._synced.set()

    def _emit(self, old: Cell | None, new: Cell | None) -> None:
        self._generation += 1
        for waiter in self._waiters:
            if not waiter.done():
                waiter.set_result(None)
        self._waiters.clear()
        for listener in tuple(self._listeners):
            try:
                listener(old, new)
            except Exception:
                log.exception("cell listener failed")
