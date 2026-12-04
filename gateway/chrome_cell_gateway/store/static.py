"""Static mode: a fixed list of cells, leases held in memory by this single gateway."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace

import aiohttp

from ..models import STATIC_POOL, Cell, Lease, OnRelease
from .base import CellGone, CellStore, Conflict

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class StaticEndpoints:
    cdp_address: str
    vnc_address: str


class StaticCellStore(CellStore):
    """Readiness comes from probing each cell's `/json/version`, like the Kubernetes probe."""

    def __init__(
        self,
        cells: Mapping[str, StaticEndpoints],
        http: aiohttp.ClientSession,
        *,
        probe_interval: float = 5.0,
        probe_timeout: float = 2.0,
    ) -> None:
        super().__init__()
        self._endpoints = dict(cells)
        self._http = http
        self._probe_interval = probe_interval
        self._probe_timeout = aiohttp.ClientTimeout(total=probe_timeout)
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        for name, endpoints in self._endpoints.items():
            self._put(
                Cell(
                    name=name,
                    pool=STATIC_POOL,
                    cdp_address=endpoints.cdp_address,
                    vnc_address=endpoints.vnc_address,
                    ready=False,
                    terminating=False,
                    draining=False,
                    # Static cells cannot be recreated, so they always keep their profile.
                    on_release=OnRelease.RETAIN,
                    leased=False,
                    lease=None,
                    uid=name,
                    version="1",
                )
            )
        self._task = asyncio.create_task(self._probe_forever(), name="static-cell-probe")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def fetch(self, name: str) -> Cell | None:
        return self._cells.get(name)

    async def update_lease(self, cell: Cell, lease: Lease | None) -> Cell:
        current = self._current(cell)
        updated = replace(
            current, lease=lease, leased=lease is not None, version=_next(current.version)
        )
        self._put(updated)
        return updated

    async def end_lease(self, cell: Cell) -> None:
        await self.update_lease(cell, None)

    def _current(self, cell: Cell) -> Cell:
        current = self._cells.get(cell.name)
        if current is None:
            raise CellGone(cell.name)
        if current.version != cell.version:
            raise Conflict(cell.name)
        return current

    async def _probe_forever(self) -> None:
        while True:
            await asyncio.gather(*(self._probe(name) for name in self._endpoints))
            self._synced.set()
            await asyncio.sleep(self._probe_interval)

    async def _probe(self, name: str) -> None:
        url = f"http://{self._endpoints[name].cdp_address}/json/version"
        try:
            async with self._http.get(
                url, headers={"Host": "localhost"}, timeout=self._probe_timeout
            ) as resp:
                ready = resp.status == 200
        except (aiohttp.ClientError, TimeoutError):
            ready = False
        current = self._cells[name]
        if current.ready != ready:
            log.info("cell readiness changed", extra={"fields": {"cell": name, "ready": ready}})
            self._put(replace(current, ready=ready, version=_next(current.version)))


def _next(version: str) -> str:
    return str(int(version) + 1)
