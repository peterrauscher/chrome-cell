"""Allocation, lease lifecycle and multi-replica behavior against the fake Kubernetes API."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from chrome_cell_gateway.errors import CellBusy, NoCapacity, SessionNotFound
from chrome_cell_gateway.models import DRAINING_ANNOTATION, LEASE_ANNOTATION
from chrome_cell_gateway.sessions import AcquireRequest, ReleaseReason

from .conftest import eventually, replica
from .fake_kube import FakeKube


async def test_replicas_racing_never_double_lease_and_fill_lowest_first(kube: FakeKube) -> None:
    for ordinal in range(12):
        kube.add_pod(f"pool-{ordinal}")
    async with replica(kube) as a, replica(kube) as b:
        attempts = [
            (a if i % 2 else b).sessions.acquire(AcquireRequest(holder=f"agent-{i}"))
            for i in range(16)
        ]
        results = await asyncio.gather(*attempts, return_exceptions=True)

    cells = [r.name for r in results if not isinstance(r, BaseException)]
    failures = [r for r in results if isinstance(r, BaseException)]
    assert sorted(cells) == sorted(f"pool-{i}" for i in range(12))
    assert len(failures) == 4
    assert all(isinstance(f, NoCapacity) for f in failures)
    # Every pod carries exactly the lease its winner was handed.
    for result in results:
        if not isinstance(result, BaseException):
            assert result.lease is not None
            assert json.loads(kube.lease_of(result.name) or "{}")["id"] == result.lease.id


async def test_concurrent_acquires_take_the_lowest_ordinals(kube: FakeKube) -> None:
    for ordinal in (10, 2, 0, 1, 11, 3):
        kube.add_pod(f"pool-{ordinal}")
    async with replica(kube) as a, replica(kube) as b:
        results = await asyncio.gather(*(r.sessions.acquire(AcquireRequest()) for r in (a, b, a)))
        later = await b.sessions.acquire(AcquireRequest())
    assert sorted(cell.name for cell in results) == ["pool-0", "pool-1", "pool-2"]
    assert later.name == "pool-3"


async def test_draining_unready_and_terminating_cells_are_never_leased(kube: FakeKube) -> None:
    kube.add_pod("pool-0", annotations={DRAINING_ANNOTATION: "true"})
    kube.add_pod("pool-1", ready=False)
    kube.add_pod("pool-2")
    kube.add_pod("pool-3")
    kube.mutate("pool-2", {"metadata": {"deletionTimestamp": "2026-01-01T00:00:00Z"}})
    async with replica(kube) as a:
        cell = await a.sessions.acquire(AcquireRequest())
        assert cell.name == "pool-3"
        with pytest.raises(NoCapacity):
            await a.sessions.acquire(AcquireRequest())
        with pytest.raises(CellBusy):
            await a.sessions.acquire(AcquireRequest(cell="pool-0"))
    assert all(kube.lease_of(name) is None for name in ("pool-0", "pool-1", "pool-2"))


async def test_wait_wakes_when_a_cell_frees_up_on_another_replica(kube: FakeKube) -> None:
    kube.add_pod("pool-0", on_release="retain")
    async with replica(kube) as a, replica(kube) as b:
        held = await a.sessions.acquire(AcquireRequest())
        assert held.lease is not None
        loop = asyncio.get_running_loop()
        started = loop.time()
        waiter = asyncio.create_task(b.sessions.acquire(AcquireRequest(wait_seconds=10)))
        await asyncio.sleep(0.3)
        assert not waiter.done()
        await a.sessions.release(held.lease.id, ReleaseReason.API)
        cell = await waiter
        assert cell.name == "pool-0"
        assert loop.time() - started < 2


async def test_wait_times_out_with_no_capacity(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    async with replica(kube) as a:
        await a.sessions.acquire(AcquireRequest())
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(NoCapacity):
            await a.sessions.acquire(AcquireRequest(wait_seconds=0.3))
        assert loop.time() - started >= 0.3


async def test_session_resolves_on_a_replica_whose_watch_lags(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    async with replica(kube) as a, replica(kube) as b:
        kube.hold_watches()
        cell = await a.sessions.acquire(AcquireRequest(holder="agent"))
        assert cell.lease is not None
        stale = b.store.get("pool-0")
        assert stale is not None and stale.lease is None
        resolved = await b.sessions.resolve(cell.lease.id)
        assert resolved.lease == cell.lease
        # The strongly consistent read also refreshed b's view.
        refreshed = b.store.get("pool-0")
        assert refreshed is not None and refreshed.lease == cell.lease
        with pytest.raises(SessionNotFound):
            await b.sessions.resolve("pool-0.not-the-nonce")


async def test_release_retain_resets_browser_then_clears_lease(kube: FakeKube) -> None:
    kube.add_pod("pool-0", on_release="retain")
    async with replica(kube) as a:
        cell = await a.sessions.acquire(AcquireRequest())
        assert cell.lease is not None
        await a.sessions.release(cell.lease.id, ReleaseReason.API)
        assert kube.lease_of("pool-0") is None
        assert "pool-0" in kube.pods
        assert a.resets == [("pool-0", cell.lease.to_annotation())]
        with pytest.raises(SessionNotFound):
            await a.sessions.release(cell.lease.id, ReleaseReason.API)


async def test_release_delete_deletes_the_pod_with_preconditions(kube: FakeKube) -> None:
    pod = kube.add_pod("pool-0", on_release="delete")
    async with replica(kube) as a, replica(kube) as b:
        cell = await a.sessions.acquire(AcquireRequest())
        assert cell.lease is not None
        await a.sessions.release(cell.lease.id, ReleaseReason.API)
        deletes = [body for method, _, body in kube.requests if method == "DELETE"]
        assert deletes[0]["preconditions"]["uid"] == pod["metadata"]["uid"]
        assert a.resets == []
        # The terminating pod keeps its lease annotation but no longer holds a session.
        assert kube.lease_of("pool-0") is not None
        await eventually(lambda: (c := b.store.get("pool-0")) is not None and c.terminating)
        with pytest.raises(SessionNotFound):
            await b.sessions.resolve(cell.lease.id)
        with pytest.raises(NoCapacity):
            await b.sessions.acquire(AcquireRequest())
        # The StatefulSet replaces it with a fresh pod of the same name.
        kube.finalize("pool-0")
        kube.add_pod("pool-0", on_release="delete")
        await eventually(lambda: (c := b.store.get("pool-0")) is not None and c.idle)
        assert (await b.sessions.acquire(AcquireRequest())).name == "pool-0"


async def test_delete_precondition_stops_a_stale_release(kube: FakeKube) -> None:
    kube.add_pod("pool-0", on_release="delete")
    async with replica(kube) as a:
        cell = await a.sessions.acquire(AcquireRequest())
        assert cell.lease is not None
        # The pod was replaced (new uid) behind the gateway's back.
        kube.hold_watches()
        kube.finalize("pool-0")
        kube.add_pod("pool-0", on_release="delete")
        with pytest.raises(SessionNotFound):
            await a.sessions.release(cell.lease.id, ReleaseReason.API)
        assert "deletionTimestamp" not in kube.pods["pool-0"]["metadata"]


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now


class NullSocket:
    def __init__(self) -> None:
        self.closed: tuple[int, str] | None = None

    def session_changed(self, cell: object) -> None:
        pass

    async def close(self, code: int, message: str) -> None:
        self.closed = (code, message)


async def test_reaper_releases_only_expired_unattached_leases(kube: FakeKube) -> None:
    for ordinal in range(4):
        kube.add_pod(f"pool-{ordinal}")
    clock = FakeClock()
    async with replica(kube, clock=clock) as a:
        short = await a.sessions.acquire(AcquireRequest(ttl_seconds=10))
        attached = await a.sessions.acquire(AcquireRequest(ttl_seconds=10))
        long = await a.sessions.acquire(AcquireRequest(ttl_seconds=600))
        forever = await a.sessions.acquire(AcquireRequest(ttl_seconds=0))
        assert attached.lease is not None
        socket = NullSocket()
        a.sessions.attach(socket, attached, attached.lease.id)

        clock.now += timedelta(seconds=60)
        await a.sessions.reap()

        assert kube.lease_of(short.name) is None
        for kept in (attached, long, forever):
            assert kube.lease_of(kept.name) is not None
        assert socket.closed is None
        a.sessions.detach(socket, attached.lease.id)

        await a.sessions.reap()
        assert kube.lease_of(attached.name) is None


async def test_reaper_clears_unreadable_leases(kube: FakeKube) -> None:
    kube.add_pod("pool-0", annotations={LEASE_ANNOTATION: "{not json"})
    async with replica(kube) as a:
        cell = a.store.get("pool-0")
        assert cell is not None and cell.leased and cell.lease is None
        await a.sessions.reap()
        assert kube.lease_of("pool-0") is None


async def test_attached_socket_renews_its_lease(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    async with replica(kube) as a:
        cell = await a.sessions.acquire(AcquireRequest(ttl_seconds=3))
        assert cell.lease is not None and cell.lease.expires_at is not None
        socket = NullSocket()
        a.sessions.attach(socket, cell, cell.lease.id)
        first_expiry = cell.lease.expires_at

        def renewed() -> bool:
            current = a.store.get("pool-0")
            lease = current.lease if current else None
            return (
                lease is not None
                and lease.expires_at is not None
                and lease.expires_at > first_expiry
            )

        await eventually(renewed, timeout=3)
        a.sessions.detach(socket, cell.lease.id)


async def test_lease_removal_elsewhere_closes_local_sockets(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    async with replica(kube) as a, replica(kube) as b:
        cell = await a.sessions.acquire(AcquireRequest())
        assert cell.lease is not None
        socket = NullSocket()
        a.sessions.attach(socket, cell, cell.lease.id)
        await b.sessions.release(cell.lease.id, ReleaseReason.API)
        await eventually(lambda: socket.closed is not None)
        assert b.resets and b.resets[0][0] == "pool-0"
