from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

from chrome_cell_gateway.app import create_app
from chrome_cell_gateway.config import Settings
from chrome_cell_gateway.metrics import Metrics
from chrome_cell_gateway.models import Cell
from chrome_cell_gateway.sessions import Clock, SessionService, utcnow
from chrome_cell_gateway.store import KubeApi, KubernetesCellStore, StaticCellStore, StaticEndpoints
from chrome_cell_gateway.store.kubernetes import Backoff
from chrome_cell_gateway.store.selector import LabelSelector
from chrome_cell_gateway.web.state import GATEWAY, PauseLimits

from .fake_cell import FakeCell
from .fake_kube import FakeKube

SETTINGS = Settings(
    listen_host="127.0.0.1",
    listen_port=8080,
    token=None,
    public_url=None,
    cells=("cell-0",),
    kubernetes=None,
    cell_cdp_port=9223,
    cell_vnc_port=3000,
    default_ttl_seconds=300,
    max_wait_seconds=300,
    connect_wait_seconds=30,
    log_level=20,
)


async def eventually(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


@pytest.fixture
async def kube() -> AsyncIterator[FakeKube]:
    fake = FakeKube()
    await fake.start()
    yield fake
    await fake.close()


@pytest.fixture
async def fake_cell() -> AsyncIterator[FakeCell]:
    cell = FakeCell()
    await cell.start()
    yield cell
    await cell.close()


@dataclass
class Replica:
    store: KubernetesCellStore
    sessions: SessionService


class RecordingSocket:
    """A SessionSocket that only records what happens to it."""

    def __init__(self) -> None:
        self.closed: tuple[int, str] | None = None
        self.seen: list[Cell] = []

    def session_changed(self, cell: Cell) -> None:
        self.seen.append(cell)

    async def close(self, code: int, message: str) -> None:
        self.closed = (code, message)


@asynccontextmanager
async def replica(
    kube: FakeKube,
    *,
    clock: Clock = utcnow,
    reap_interval: float = 3600.0,
    release_wait: float = 10.0,
) -> AsyncIterator[Replica]:
    """One gateway replica's store and session service against the fake API."""
    api = KubeApi(aiohttp.ClientSession(), kube.url, kube.namespace, token=None)
    store = KubernetesCellStore(
        api,
        LabelSelector.parse("app.kubernetes.io/name=chrome-cell"),
        cdp_port=9223,
        vnc_port=3000,
        backoff=Backoff(0.01, 0.05),
    )
    sessions = SessionService(
        store, Metrics(), clock=clock, reap_interval=reap_interval, release_wait=release_wait
    )
    await store.start()
    await eventually(lambda: store.synced)
    await sessions.start()
    try:
        yield Replica(store, sessions)
    finally:
        await sessions.stop(grace=0)
        await store.stop()


@asynccontextmanager
async def static_gateway(
    cells: dict[str, FakeCell],
    *,
    token: str | None = None,
    pause_limits: PauseLimits | None = None,
) -> AsyncIterator[TestClient]:
    settings = replace(SETTINGS, cells=tuple(cells), token=token)

    def store_factory(_: Settings, http: aiohttp.ClientSession) -> StaticCellStore:
        endpoints = {
            name: StaticEndpoints(cdp_address=cell.address, vnc_address=cell.address)
            for name, cell in cells.items()
        }
        return StaticCellStore(endpoints, http, probe_interval=0.05, recycle_poll=0.01)

    app = create_app(settings, store_factory=store_factory, pause_limits=pause_limits)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        store = app[GATEWAY].store
        # Startup recycles every browser before its cell becomes idle.
        await eventually(lambda: all(cell.idle for cell in store.cells()))
        yield client
    finally:
        await client.close()
