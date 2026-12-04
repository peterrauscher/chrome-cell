"""Static mode: a fixed list of cells, leases held in memory by this single gateway.

The store is authoritative, so it fences a released cell itself: the lease goes away and the
cell turns unready in one step, the session's sockets close, the browser is told to exit, and
only a new browser process (a different /devtools/browser/<id>) makes the cell idle again. A
gateway that starts up recycles every cell the same way, since it cannot know what a previous
process left in the browsers.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace

import aiohttp

from ..cdp.client import close_browser
from ..cdp.discovery import browser_path, fetch_json
from ..errors import GatewayError
from ..models import STATIC_POOL, Cell, IPAddress, Lease, Profile, parse_ip
from .base import CellGone, CellStore, Conflict, SocketCloser

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class StaticEndpoints:
    cdp_address: str
    vnc_address: str


@dataclass(slots=True)
class _Recycle:
    """A cell waiting for a new browser; `stale` is the process that must go (None: not seen
    yet since the fence)."""

    stale: str | None
    closed_at: float = float("-inf")


class StaticCellStore(CellStore):
    def __init__(
        self,
        cells: Mapping[str, StaticEndpoints],
        http: aiohttp.ClientSession,
        *,
        probe_interval: float = 5.0,
        probe_timeout: float = 2.0,
        recycle_poll: float = 0.25,
        recycle_timeout: float = 30.0,
    ) -> None:
        super().__init__()
        self._endpoints = dict(cells)
        self._http = http
        self._probe_interval = probe_interval
        self._probe_timeout = probe_timeout
        self._recycle_poll = recycle_poll
        self._recycle_timeout = recycle_timeout
        self._recycling: dict[str, _Recycle] = {}
        # Cell hostnames resolve to the addresses cells connect from; re-resolved each round.
        self._resolved: dict[str, frozenset[IPAddress]] = {}
        self._peers: frozenset[IPAddress] = frozenset()
        self._tasks: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        for name, endpoints in self._endpoints.items():
            self._recycling[name] = _Recycle(stale=None)
            self._put(
                Cell(
                    name=name,
                    pool=STATIC_POOL,
                    cdp_address=endpoints.cdp_address,
                    vnc_address=endpoints.vnc_address,
                    ready=False,
                    terminating=False,
                    stopped=False,
                    # Static cells restart their browser on release (see the module docstring).
                    profile=Profile.EPHEMERAL,
                    leased=False,
                    lease=None,
                    uid=name,
                    version="1",
                )
            )
            self._spawn(self._recycle(name, _nothing_open))
        self._spawn(self._probe_forever())

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def fetch(self, name: str) -> Cell | None:
        return self._cells.get(name)

    async def update_lease(self, cell: Cell, lease: Lease) -> Cell:
        current = self._current(cell)
        updated = replace(current, lease=lease, leased=True, version=_next(current.version))
        self._put(updated)
        return updated

    async def end_lease(self, cell: Cell, close_sockets: SocketCloser) -> None:
        current = self._current(cell)
        # The fence: from here on the session is gone and the cell cannot be leased.
        # The process to replace is whichever answers first after this point: the session's
        # own browser, or one that replaced it meanwhile. Only a process started after
        # that one is closed counts as clean.
        self._recycling[cell.name] = _Recycle(stale=None)
        self._put(
            replace(current, lease=None, leased=False, ready=False, version=_next(current.version))
        )
        self._spawn(self._recycle(cell.name, close_sockets))

    def _current(self, cell: Cell) -> Cell:
        current = self._cells.get(cell.name)
        if current is None:
            raise CellGone(cell.name)
        if current.version != cell.version:
            raise Conflict(cell.name)
        return current

    def _spawn(self, coro: object) -> None:
        task = asyncio.ensure_future(coro)  # type: ignore[arg-type]
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _recycle(self, name: str, close_sockets: SocketCloser) -> None:
        """Release path: close the session's sockets, restart the browser, wait for it."""
        await close_sockets()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._recycle_timeout
        while name in self._recycling and loop.time() < deadline:
            await self._check_safely(name)
            await asyncio.sleep(self._recycle_poll)
        if name in self._recycling:
            log.warning(
                "browser did not come back; the cell stays unready until it does",
                extra={"fields": {"cell": name}},
            )

    def peer_addresses(self) -> frozenset[IPAddress]:
        return self._peers

    async def _probe_forever(self) -> None:
        hosts = {
            address.rsplit(":", 1)[0].strip("[]")
            for endpoints in self._endpoints.values()
            for address in (endpoints.cdp_address, endpoints.vnc_address)
        }
        while True:
            await self._resolve(hosts)
            await asyncio.gather(*(self._check_safely(name) for name in self._endpoints))
            # Synced means the peer guard knows every cell's address: until each host has
            # resolved once, any client could be a cell.
            if len(self._resolved) == len(hosts):
                self._synced.set()
            await asyncio.sleep(self._probe_interval)

    async def _resolve(self, hosts: set[str]) -> None:
        loop = asyncio.get_running_loop()
        for host in hosts:
            try:
                infos = await loop.getaddrinfo(host, None)
            except OSError as exc:
                log.warning(
                    "cannot resolve cell", extra={"fields": {"host": host, "error": str(exc)}}
                )
                continue  # keep what it resolved to before
            self._resolved[host] = frozenset(
                address for info in infos if (address := parse_ip(str(info[4][0]))) is not None
            )
        self._peers = frozenset().union(*self._resolved.values())

    async def _check_safely(self, name: str) -> None:
        # A failed check must not end the prober or a recycle; the next round retries.
        try:
            await self._check(name)
        except Exception:
            log.exception("cell check failed", extra={"fields": {"cell": name}})

    async def _check(self, name: str) -> None:
        """Probe one cell and advance its recycle, if any."""
        cell = self._cells[name]
        before = self._recycling.get(name)
        browser = await self._probe(cell)
        recycle = self._recycling.get(name)
        if recycle is not before:
            # A fence (or a finished recycle) happened while probing: the answer may come
            # from a process that is not the one the fence is about. Decide next round.
            return
        if recycle is None:
            self._set_ready(name, browser is not None)
            return
        if browser is None:
            return
        if recycle.stale is None:
            recycle.stale = browser  # first sight after the fence: this process must go
        if browser != recycle.stale:
            del self._recycling[name]
            log.info("browser restarted, cell is clean", extra={"fields": {"cell": name}})
            self._set_ready(name, True)
            return
        loop = asyncio.get_running_loop()
        if loop.time() - recycle.closed_at >= self._probe_interval:
            recycle.closed_at = loop.time()
            try:
                await close_browser(self._http, cell)
            except (GatewayError, TimeoutError) as exc:
                log.info(
                    "Browser.close failed", extra={"fields": {"cell": name, "error": str(exc)}}
                )

    async def _probe(self, cell: Cell) -> str | None:
        """The browser process answering /json/version, or None when it does not answer."""
        try:
            async with asyncio.timeout(self._probe_timeout):
                return browser_path(await fetch_json(self._http, cell, "/json/version"))
        except (GatewayError, TimeoutError):
            return None

    def _set_ready(self, name: str, ready: bool) -> None:
        current = self._cells[name]
        if current.ready != ready:
            log.info("cell readiness changed", extra={"fields": {"cell": name, "ready": ready}})
            self._put(replace(current, ready=ready, version=_next(current.version)))


def _next(version: str) -> str:
    return str(int(version) + 1)


async def _nothing_open() -> None:
    """At startup no socket can be open to any cell yet."""
