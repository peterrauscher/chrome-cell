"""Releases and shutdowns must finish whatever the peers do (or stop doing)."""

from __future__ import annotations

import asyncio
import base64
import os
import struct
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from chrome_cell_gateway.app import create_app
from chrome_cell_gateway.config import Settings
from chrome_cell_gateway.sessions import AcquireRequest, ReleaseReason
from chrome_cell_gateway.store import (
    KubeApi,
    KubernetesCellStore,
    StaticCellStore,
    StaticEndpoints,
)
from chrome_cell_gateway.store.kubernetes import Backoff
from chrome_cell_gateway.store.selector import LabelSelector
from chrome_cell_gateway.web.state import GATEWAY

from .conftest import SETTINGS, eventually, replica
from .fake_cell import FakeCell
from .fake_kube import FakeKube, Fault


@asynccontextmanager
async def kube_gateway(kube: FakeKube, cell: FakeCell) -> AsyncIterator[TestClient]:
    """A gateway in Kubernetes mode whose pods are all served by `cell`."""
    port = cell.server.port
    assert port is not None

    def store_factory(_: Settings, http: aiohttp.ClientSession) -> KubernetesCellStore:
        api = KubeApi(aiohttp.ClientSession(), kube.url, kube.namespace, token=None)
        selector = LabelSelector.parse("app.kubernetes.io/name=chrome-cell")
        return KubernetesCellStore(
            api, selector, cdp_port=port, vnc_port=port, backoff=Backoff(0.01, 0.05)
        )

    app = create_app(replace(SETTINGS, cells=None), store_factory=store_factory)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        await eventually(lambda: app[GATEWAY].store.synced)
        yield client
    finally:
        await client.close()


class FrozenPeer:
    """A WebSocket client that sends one text frame and then never reads again."""

    def __init__(self) -> None:
        self._writer: asyncio.StreamWriter | None = None

    async def open(self, host: str, port: int, path: str, first: str) -> None:
        reader, writer = await asyncio.open_connection(host, port)
        key = base64.b64encode(os.urandom(16)).decode()
        writer.write(
            f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n".encode()
        )
        status = await reader.readline()
        assert b" 101 " in status, status
        payload = first.encode()
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        writer.write(struct.pack("!BB", 0x81, 0x80 | len(payload)) + mask + masked)
        await writer.drain()
        self._writer = writer  # from here on, nothing reads `reader`

    def close(self) -> None:
        if self._writer is not None:
            self._writer.transport.abort()


@pytest.mark.parametrize(
    ("path", "first"),
    [
        ("/v1/sessions/{sid}/cdp", '{"id":1,"method":"Fake.flood"}'),
        ("/desktop/pool-0/websockify", "flood"),
    ],
)
async def test_a_peer_that_stops_reading_cannot_stall_the_release(
    kube: FakeKube, path: str, first: str
) -> None:
    cell = FakeCell()
    await cell.start()
    kube.add_pod("pool-0", pod_ip="::1")
    peer = FrozenPeer()
    try:
        async with kube_gateway(kube, cell) as client:
            created = await client.post("/v1/sessions", json={"ttlSeconds": 0})
            sid = (await created.json())["id"]
            await peer.open(client.host, client.port, path.format(sid=sid), first)
            await asyncio.sleep(1.0)  # the cell streams; the peer's buffers fill up
            async with asyncio.timeout(10):
                released = await client.delete(f"/v1/sessions/{sid}")
            assert released.status == 204
            assert kube.count("DELETE") == 1 and kube.terminating("pool-0")
    finally:
        peer.close()
        await cell.close()


async def test_a_client_that_gives_up_waiting_leaves_no_session(fake_cell: FakeCell) -> None:
    """Through the production runner, not TestServer: the app sets handler cancellation."""
    settings = replace(SETTINGS, cells=("cell-0",))

    def store_factory(_: Settings, http: aiohttp.ClientSession) -> StaticCellStore:
        endpoints = StaticEndpoints(fake_cell.address, fake_cell.address)
        return StaticCellStore({"cell-0": endpoints}, http, probe_interval=0.05, recycle_poll=0.01)

    app = create_app(settings, store_factory=store_factory)
    runner = web.AppRunner(app)  # handler_cancellation defaults to False, as in run_app
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    base = f"http://127.0.0.1:{runner.addresses[0][1]}"
    store = app[GATEWAY].store
    try:
        await eventually(lambda: all(c.idle for c in store.cells()))
        async with aiohttp.ClientSession() as http:
            first = (await (await http.post(f"{base}/v1/sessions", json={})).json())["id"]
            with pytest.raises(TimeoutError):
                await http.post(
                    f"{base}/v1/sessions",
                    json={"wait": 10, "ttlSeconds": 0},
                    timeout=aiohttp.ClientTimeout(total=0.3),
                )
            assert (await http.delete(f"{base}/v1/sessions/{first}")).status == 204
            await eventually(lambda: all(c.idle for c in store.cells()), timeout=5)
            await asyncio.sleep(0.5)
            sessions = (await (await http.get(f"{base}/v1/sessions")).json())["sessions"]
            assert sessions == []
    finally:
        await runner.cleanup()


class SkewedClock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now


async def test_an_owner_release_never_inherits_a_reaper_verdict(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    lagging, current = SkewedClock(), SkewedClock()
    async with replica(kube, clock=lagging) as a, replica(kube, clock=current) as b:
        cell = await a.sessions.acquire(AcquireRequest(ttl_seconds=60))
        assert cell.lease is not None
        sid = cell.lease.id
        await eventually(lambda: (c := b.store.get("pool-0")) is not None and c.leased)
        kube.hold_watches()  # a's cache lags
        lagging.now += timedelta(seconds=120)
        current.now += timedelta(seconds=120)
        await b.sessions.keepalive(sid)  # renewed elsewhere
        gate = asyncio.Event()
        kube.faults.append(Fault("GET", "hold", gate=gate))  # the reaper's read is slow
        [reaping] = a.sessions.reap()
        await asyncio.sleep(0.05)
        release = asyncio.create_task(a.sessions.release(sid, ReleaseReason.API))
        await asyncio.sleep(0.05)
        gate.set()
        assert await reaping is False  # not expired after all
        await release  # the owner's release is its own, and it lands
        assert kube.terminating("pool-0")


@pytest.mark.parametrize("afterwards", ["terminating", "gone", "replaced"])
async def test_a_delete_whose_answer_was_lost_counts_as_released(
    kube: FakeKube, afterwards: str
) -> None:
    """Whatever the retry's read finds of the deleted pod, the release succeeded."""
    kube.add_pod("pool-0")
    after = {"terminating": None, "gone": kube.finalize, "replaced": kube.recreate}[afterwards]
    async with replica(kube) as a:
        cell = await a.sessions.acquire(AcquireRequest())
        assert cell.lease is not None
        kube.faults.append(Fault("DELETE", "500", commit=True, after_delete=after))
        await a.sessions.release(cell.lease.id, ReleaseReason.API)
        if afterwards == "terminating":
            assert kube.terminating("pool-0")
        elif afterwards == "gone":
            assert "pool-0" not in kube.pods
        else:  # the replacement is untouched
            assert kube.lease_of("pool-0") is None and not kube.terminating("pool-0")


async def test_shutdown_is_not_held_up_by_a_peer_that_stops_reading(kube: FakeKube) -> None:
    cell = FakeCell()
    await cell.start()
    kube.add_pod("pool-0", pod_ip="::1")
    peer = FrozenPeer()
    try:
        async with kube_gateway(kube, cell) as client:
            sid = (await (await client.post("/v1/sessions", json={})).json())["id"]
            await peer.open(
                client.host,
                client.port,
                f"/v1/sessions/{sid}/cdp",
                '{"id":1,"method":"Fake.flood"}',
            )
            await asyncio.sleep(1.0)
            async with asyncio.timeout(10):
                await client.server.runner.shutdown()
    finally:
        peer.close()
        await cell.close()
