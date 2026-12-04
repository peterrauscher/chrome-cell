"""Allocation, lease lifecycle and multi-replica behavior against the fake Kubernetes API."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from chrome_cell_gateway import sessions as sessions_module
from chrome_cell_gateway.errors import CellBusy, NoCapacity, SessionNotFound, StoreUnavailable
from chrome_cell_gateway.models import LEASE_ANNOTATION, LEASED_LABEL, POOL_LABEL, parse_ip
from chrome_cell_gateway.sessions import AcquireRequest, ReleaseReason, SocketKind

from .conftest import RecordingSocket, eventually, replica
from .fake_kube import FakeKube, Fault


async def test_replicas_racing_never_double_lease_and_fill_lowest_first(kube: FakeKube) -> None:
    for ordinal in range(12):
        kube.add_pod(f"pool-{ordinal}")
    async with replica(kube) as a, replica(kube) as b:
        attempts = [
            (a if i % 2 else b).sessions.acquire(AcquireRequest(holder=f"agent-{i}"))
            for i in range(16)
        ]
        results = await asyncio.gather(*attempts, return_exceptions=True)

    won = [r for r in results if not isinstance(r, BaseException)]
    failures = [r for r in results if isinstance(r, BaseException)]
    assert sorted(cell.name for cell in won) == sorted(f"pool-{i}" for i in range(12))
    assert len(failures) == 4
    assert all(isinstance(f, NoCapacity) for f in failures)
    for cell in won:
        assert cell.lease is not None
        assert kube.lease_id(cell.name) == cell.lease.id
        assert kube.pods[cell.name]["metadata"]["labels"][LEASED_LABEL] == "true"


async def test_concurrent_acquires_take_the_lowest_ordinals(kube: FakeKube) -> None:
    for ordinal in (10, 2, 0, 1, 11, 3):
        kube.add_pod(f"pool-{ordinal}")
    async with replica(kube) as a, replica(kube) as b:
        results = await asyncio.gather(*(r.sessions.acquire(AcquireRequest()) for r in (a, b, a)))
        later = await b.sessions.acquire(AcquireRequest())
    assert sorted(cell.name for cell in results) == ["pool-0", "pool-1", "pool-2"]
    assert later.name == "pool-3"


async def test_unready_and_terminating_cells_are_never_leased(kube: FakeKube) -> None:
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
            await a.sessions.acquire(AcquireRequest(cell="pool-2"))
    assert kube.lease_of("pool-1") is None and kube.lease_of("pool-2") is None


async def test_unknown_pool_waits_then_reports_no_capacity(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    async with replica(kube) as a:
        waiter = asyncio.create_task(
            a.sessions.acquire(AcquireRequest(pool="later", wait_seconds=5))
        )
        await asyncio.sleep(0.1)
        kube.add_pod("later-0", pool="later")
        assert (await waiter).name == "later-0"
        with pytest.raises(NoCapacity):
            await a.sessions.acquire(AcquireRequest(pool="nope"))


async def test_wait_wakes_when_a_cell_frees_up_on_another_replica(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    async with replica(kube) as a, replica(kube) as b:
        held = await a.sessions.acquire(AcquireRequest())
        assert held.lease is not None
        loop = asyncio.get_running_loop()
        started = loop.time()
        waiter = asyncio.create_task(b.sessions.acquire(AcquireRequest(wait_seconds=10)))
        await asyncio.sleep(0.3)
        assert not waiter.done()
        await a.sessions.release(held.lease.id, ReleaseReason.API)
        assert kube.terminating("pool-0")
        await asyncio.sleep(0.1)
        assert not waiter.done()
        kube.recreate("pool-0")
        cell = await waiter
        assert cell.name == "pool-0" and cell.uid != held.uid
        assert loop.time() - started < 3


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
        refreshed = b.store.get("pool-0")
        assert refreshed is not None and refreshed.lease == cell.lease
        with pytest.raises(SessionNotFound):
            await b.sessions.resolve("pool-0.AAAAAAAAAAAAAAAAAAAAAA")


async def test_malformed_session_ids_never_reach_the_api(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    async with replica(kube) as a:
        gets = kube.count("GET")
        for bad in ("../secrets/x.AAAAAAAAAAAAAAAAAAAAAA", "pool-0", "pool-0.short", "Pool_0.x"):
            with pytest.raises(SessionNotFound):
                await a.sessions.authorize(bad)
        # Well-formed for the parser, but not a pod name: rejected before any request.
        with pytest.raises(SessionNotFound):
            await a.sessions.authorize("Not_A_Label.AAAAAAAAAAAAAAAAAAAAAA")
        assert kube.count("GET") == gets


async def test_release_deletes_the_pod_with_preconditions(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    async with replica(kube) as a, replica(kube) as b:
        cell = await a.sessions.acquire(AcquireRequest())
        assert cell.lease is not None
        await a.sessions.release(cell.lease.id, ReleaseReason.API)
        [(_, _, options)] = [r for r in kube.requests if r[0] == "DELETE"]
        assert options["preconditions"] == {
            "uid": cell.uid,
            "resourceVersion": cell.version,
        }
        # The terminating pod keeps its annotation but no longer holds a session.
        assert kube.lease_of("pool-0") is not None
        await eventually(lambda: (c := b.store.get("pool-0")) is not None and c.terminating)
        with pytest.raises(SessionNotFound):
            await b.sessions.resolve(cell.lease.id)
        with pytest.raises(SessionNotFound):
            await a.sessions.release(cell.lease.id, ReleaseReason.API)


async def test_stale_release_on_another_replica_cannot_touch_the_next_session(
    kube: FakeKube,
) -> None:
    kube.add_pod("pool-0")
    async with replica(kube) as a, replica(kube) as b:
        first = await a.sessions.acquire(AcquireRequest())
        assert first.lease is not None
        await eventually(lambda: (c := b.store.get("pool-0")) is not None and c.leased)
        kube.hold_watches()  # b keeps believing the first session holds the cell
        await a.sessions.release(first.lease.id, ReleaseReason.API)
        kube.recreate("pool-0")
        # Watches are held for both replicas; a direct read shows a the new pod.
        await a.store.fetch("pool-0")
        second = await a.sessions.acquire(AcquireRequest())
        assert second.lease is not None
        deletes = kube.count("DELETE")

        with pytest.raises(SessionNotFound):
            await b.sessions.release(first.lease.id, ReleaseReason.API)
        assert kube.count("DELETE") == deletes
        assert kube.lease_id("pool-0") == second.lease.id
        assert not kube.terminating("pool-0")


async def test_attach_is_refused_when_the_cache_still_shows_an_ended_session(
    kube: FakeKube,
) -> None:
    kube.add_pod("pool-0")
    async with replica(kube) as a, replica(kube) as b:
        first = await a.sessions.acquire(AcquireRequest())
        assert first.lease is not None
        await eventually(lambda: (c := b.store.get("pool-0")) is not None and c.leased)
        kube.hold_watches()
        await a.sessions.release(first.lease.id, ReleaseReason.API)
        kube.recreate("pool-0")
        cached = b.store.get("pool-0")
        assert cached is not None and cached.holds(first.lease.id)

        with pytest.raises(SessionNotFound):
            await b.sessions.authorize(first.lease.id)
        # Attaching with the stale cached cell fails too: the authoritative read moved it on.
        with pytest.raises(SessionNotFound):
            b.sessions.attach(RecordingSocket(), cached, kind=SocketKind.AGENT)


async def test_old_incarnation_events_do_not_evict_a_new_session(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    async with replica(kube) as a, replica(kube) as b:
        first = await a.sessions.acquire(AcquireRequest())
        assert first.lease is not None
        await eventually(lambda: (c := b.store.get("pool-0")) is not None and c.leased)
        kube.hold_watches()
        await a.sessions.release(first.lease.id, ReleaseReason.API)
        kube.recreate("pool-0")
        # Watches are held for both replicas; a direct read shows a the new pod.
        await a.store.fetch("pool-0")
        second = await a.sessions.acquire(AcquireRequest())
        assert second.lease is not None

        # b resolves the new session by a direct read and attaches a socket to it...
        cell = await b.sessions.authorize(second.lease.id)
        socket = RecordingSocket()
        b.sessions.attach(socket, cell, kind=SocketKind.DESKTOP)
        # ...then its watch replays the old pod's last events and deletion.
        kube.release_watches()
        await asyncio.sleep(0.3)
        assert socket.closed is None
        current = b.store.get("pool-0")
        assert current is not None and current.holds(second.lease.id)


async def test_claim_whose_response_is_lost_is_recovered(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    kube.add_pod("pool-1")
    async with replica(kube) as a:
        kube.faults.append(Fault("PATCH", "500", commit=True))
        cell = await a.sessions.acquire(AcquireRequest(holder="agent"))
        assert cell.name == "pool-0"
        assert cell.lease is not None and kube.lease_id("pool-0") == cell.lease.id
        assert kube.lease_of("pool-1") is None


async def test_claim_abandoned_by_its_caller_is_released(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    async with replica(kube) as a:
        gate = asyncio.Event()
        kube.faults.append(Fault("PATCH", "hold", commit=True, gate=gate))
        acquire = asyncio.create_task(a.sessions.acquire(AcquireRequest()))
        await eventually(lambda: kube.lease_of("pool-0") is not None)
        acquire.cancel()
        with pytest.raises(asyncio.CancelledError):
            await acquire
        gate.set()
        await eventually(lambda: kube.terminating("pool-0"))


async def test_pool_is_rechecked_after_a_claim_conflict(kube: FakeKube) -> None:
    kube.add_pod("a-0", pool="a")

    def move_to_pool_b(name: str) -> None:
        kube.before_patch = None
        kube.mutate(name, {"metadata": {"labels": {POOL_LABEL: "b"}}})

    async with replica(kube) as a:
        kube.before_patch = move_to_pool_b
        with pytest.raises(NoCapacity):
            await a.sessions.acquire(AcquireRequest(pool="a"))
        assert kube.lease_of("a-0") is None


async def test_unlock_is_not_acknowledged_from_a_stale_cache(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    async with replica(kube) as a, replica(kube) as b:
        cell = await a.sessions.acquire(AcquireRequest())
        assert cell.lease is not None
        await eventually(lambda: (c := b.store.get("pool-0")) is not None and c.leased)
        kube.hold_watches()
        await a.sessions.lock(cell.lease.id, "alice")
        unlocked = await b.sessions.unlock(cell.lease.id)
        assert unlocked.lease is not None and unlocked.lease.lock == "agent"
        assert '"lock":"agent"' in (kube.lease_of("pool-0") or "")


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now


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
        socket = RecordingSocket()
        a.sessions.attach(socket, attached, kind=SocketKind.AGENT)

        clock.now += timedelta(seconds=60)
        await asyncio.gather(*a.sessions.reap())

        assert kube.terminating(short.name)
        for kept in (attached, long, forever):
            assert not kube.terminating(kept.name)
        assert socket.closed is None
        a.sessions.detach(socket, attached.name)

        # Its renewer may have pushed the expiry while attached; let that lapse too.
        clock.now += timedelta(seconds=60)
        await asyncio.gather(*a.sessions.reap())
        assert kube.terminating(attached.name)


async def test_reaper_releases_unreadable_leases(kube: FakeKube) -> None:
    kube.add_pod("pool-0", annotations={LEASE_ANNOTATION: "{not json"})
    async with replica(kube) as a:
        cell = a.store.get("pool-0")
        assert cell is not None and cell.leased and cell.lease is None
        await asyncio.gather(*a.sessions.reap())
        assert kube.terminating("pool-0")


async def test_reaper_releases_a_leased_pod_that_stopped_for_good(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    async with replica(kube) as a:
        cell = await a.sessions.acquire(AcquireRequest(ttl_seconds=0))
        socket = RecordingSocket()
        a.sessions.attach(socket, cell, kind=SocketKind.AGENT)
        kube.mutate("pool-0", {"status": {"phase": "Failed", "reason": "Evicted"}})
        await eventually(lambda: (c := a.store.get("pool-0")) is not None and c.stopped)
        await asyncio.gather(*a.sessions.reap())
        assert kube.terminating("pool-0")
        assert socket.closed is not None


async def test_reaper_survives_a_truncated_api_response(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    clock = FakeClock()
    async with replica(kube, clock=clock, reap_interval=0.05) as a:
        await a.sessions.acquire(AcquireRequest(ttl_seconds=10))
        kube.faults += [Fault("GET", "truncate"), Fault("DELETE", "truncate", commit=False)]
        clock.now += timedelta(seconds=60)
        await eventually(lambda: kube.terminating("pool-0"), timeout=5)
        assert not kube.faults


async def test_attached_socket_renews_its_lease(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    async with replica(kube) as a:
        cell = await a.sessions.acquire(AcquireRequest(ttl_seconds=3))
        assert cell.lease is not None and cell.lease.expires_at is not None
        socket = RecordingSocket()
        a.sessions.attach(socket, cell, kind=SocketKind.AGENT)
        first_expiry = cell.lease.expires_at

        def renewed() -> bool:
            current = a.store.get("pool-0")
            lease = current.lease if current else None
            return (
                lease is not None
                and lease.expires_at is not None
                and (lease.expires_at > first_expiry)
            )

        await eventually(renewed, timeout=3)
        a.sessions.detach(socket, cell.name)


async def test_watching_through_a_cast_keeps_nothing_alive_but_a_driving_human_does(
    kube: FakeKube,
) -> None:
    kube.add_pod("pool-0")
    kube.add_pod("pool-1")
    clock = FakeClock()
    async with replica(kube, clock=clock) as a:
        watched = await a.sessions.acquire(AcquireRequest(ttl_seconds=10))
        driven = await a.sessions.acquire(AcquireRequest(ttl_seconds=10))
        assert driven.lease is not None
        await a.sessions.lock(driven.lease.id, "alice")
        driven = await a.sessions.authorize(driven.lease.id)
        a.sessions.attach(RecordingSocket(), watched, kind=SocketKind.CAST)
        a.sessions.attach(RecordingSocket(), driven, kind=SocketKind.CAST)

        clock.now += timedelta(seconds=60)
        await asyncio.gather(*a.sessions.reap())
        assert kube.terminating(watched.name)
        assert not kube.terminating(driven.name)
        # The human's renewer pushes the expiry past the jump.
        await eventually(lambda: '"lockHolder":"alice"' in (kube.lease_of(driven.name) or ""))
        await eventually(
            lambda: (
                (c := a.store.get(driven.name)) is not None
                and c.lease is not None
                and c.lease.expires_at is not None
                and c.lease.expires_at > clock.now
            )
        )


async def test_lease_removal_elsewhere_closes_local_sockets(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    async with replica(kube) as a, replica(kube) as b:
        cell = await a.sessions.acquire(AcquireRequest())
        assert cell.lease is not None
        session_socket, desktop_socket = RecordingSocket(), RecordingSocket()
        a.sessions.attach(session_socket, cell, kind=SocketKind.AGENT)
        a.sessions.attach(desktop_socket, cell, kind=SocketKind.DESKTOP)
        await b.sessions.release(cell.lease.id, ReleaseReason.API)
        await eventually(lambda: session_socket.closed is not None)
        await eventually(lambda: desktop_socket.closed is not None)


async def test_failed_disconnect_release_is_retried(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    async with replica(kube) as a:
        cell = await a.sessions.acquire(AcquireRequest(ttl_seconds=0))
        assert cell.lease is not None
        kube.faults += [Fault("DELETE", "500", commit=False), Fault("DELETE", "500", commit=False)]
        a.sessions.release_later(cell.lease.id, ReleaseReason.DISCONNECT)
        await eventually(lambda: kube.terminating("pool-0"), timeout=5)
        assert kube.count("DELETE") == 3


async def test_unscoped_acquires_take_only_proven_ephemeral_cells(kube: FakeKube) -> None:
    kube.add_pod("logins-0", pool="logins", profile="persistent")
    kube.add_pod("old-0", pool="old", profile=None)  # from before the label existed
    kube.add_pod("mislabeled-0", pool="mislabeled", claim="profile-mislabeled-0")
    kube.add_pod("pool-5")
    async with replica(kube) as a:
        first = await a.sessions.acquire(AcquireRequest())
        assert first.name == "pool-5"
        with pytest.raises(NoCapacity, match="persistent pools must be requested by name"):
            await a.sessions.acquire(AcquireRequest())
        for pool in ("logins", "old", "mislabeled"):
            named = await a.sessions.acquire(AcquireRequest(pool=pool))
            assert named.name == f"{pool}-0" and named.profile == "persistent"


async def test_shutdown_drains_a_claim_abandoned_mid_write(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    async with replica(kube) as a:
        gate = asyncio.Event()
        kube.faults.append(Fault("PATCH", "hold", commit=True, gate=gate))
        acquire = asyncio.create_task(a.sessions.acquire(AcquireRequest(ttl_seconds=0)))
        await eventually(lambda: kube.lease_of("pool-0") is not None)
        acquire.cancel()
        with pytest.raises(asyncio.CancelledError):
            await acquire
        # Shutdown begins while the write's answer is still out: no client has the id, and
        # with ttl 0 no reaper would ever end it.
        stopping = asyncio.create_task(a.sessions.stop(grace=5))
        await asyncio.sleep(0.1)
        assert not stopping.done()
        gate.set()
        await stopping
        assert kube.terminating("pool-0")


async def test_a_release_whose_first_read_is_slow_still_finishes(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    async with replica(kube, release_wait=0.2) as a:
        cell = await a.sessions.acquire(AcquireRequest(ttl_seconds=0))
        assert cell.lease is not None
        gate = asyncio.Event()
        kube.faults.append(Fault("GET", "hold", gate=gate))
        with pytest.raises(StoreUnavailable, match="continues"):
            await a.sessions.release(cell.lease.id, ReleaseReason.API)
        gate.set()
        await eventually(lambda: kube.terminating("pool-0"))


async def test_ticket_confirmation_shares_one_read_and_outruns_a_stale_cache(
    kube: FakeKube, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sessions_module, "_CONFIRM_SECONDS", 0.2)
    kube.add_pod("pool-0")
    async with replica(kube) as a, replica(kube) as b:
        cell = await a.sessions.acquire(AcquireRequest(ttl_seconds=0))
        assert cell.lease is not None
        sid = cell.lease.id
        await eventually(lambda: (c := b.store.get("pool-0")) is not None and c.holds(sid))
        kube.hold_watches()  # b's view lags from here on
        reads = kube.count("GET")
        await asyncio.gather(*(b.sessions.confirm(sid) for _ in range(50)))
        assert kube.count("GET") == reads + 1  # a page load's worth of files, one read
        await a.sessions.release(sid, ReleaseReason.API)
        stale = b.store.get("pool-0")
        assert stale is not None and stale.holds(sid)
        await asyncio.sleep(0.25)
        with pytest.raises(SessionNotFound):
            await b.sessions.confirm(sid)


async def test_every_pod_address_is_a_cell_peer(kube: FakeKube) -> None:
    kube.add_pod("pool-0", pod_ip="10.1.0.5", pod_ips=("fd00::5",))
    async with replica(kube) as a:
        peers = a.store.peer_addresses()
        # A dual-stack socket reports IPv4 peers as IPv4-mapped IPv6.
        assert parse_ip("::ffff:10.1.0.5") in peers
        assert parse_ip("fd00::5") in peers
