from __future__ import annotations

from chrome_cell_gateway.models import POOL_LABEL
from chrome_cell_gateway.sessions import AcquireRequest, SocketKind

from .conftest import RecordingSocket, eventually, replica
from .fake_kube import FakeKube


async def test_watch_recovers_from_410_gone_by_relisting(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    kube.add_pod("pool-1")
    async with replica(kube) as a:
        await eventually(kube.watch_open.is_set)
        kube.hold_watches()
        # Changes the replica cannot see before its watch's history is gone.
        kube.set_ready("pool-0", False)
        kube.finalize("pool-1")
        kube.add_pod("pool-2")
        lists_before = kube.count("LIST")
        await kube.expire_history()
        kube.release_watches()

        await eventually(lambda: {c.name for c in a.store.cells()} == {"pool-0", "pool-2"})
        cell = a.store.get("pool-0")
        assert cell is not None and not cell.ready
        assert kube.count("LIST") > lists_before

        # And it keeps watching from the relisted version.
        kube.set_ready("pool-2", False)
        await eventually(lambda: (c := a.store.get("pool-2")) is not None and not c.ready)


async def test_broken_watch_resumes_from_the_last_applied_event(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    async with replica(kube) as a:
        await eventually(kube.watch_open.is_set)
        kube.set_ready("pool-0", False)
        await eventually(lambda: (c := a.store.get("pool-0")) is not None and not c.ready)
        applied = kube.version
        watches = kube.count("WATCH")
        kube.drop_watches()
        await eventually(lambda: kube.count("WATCH") > watches)
        resumed_from = [n for m, n, _ in kube.requests if m == "WATCH"][-1]
        assert resumed_from == str(applied)
        assert kube.count("LIST") == 1


async def test_a_pod_leaving_the_selector_disappears_and_closes_its_sockets(
    kube: FakeKube,
) -> None:
    kube.add_pod("pool-0")
    async with replica(kube) as a:
        cell = await a.sessions.acquire(AcquireRequest())
        socket = RecordingSocket()
        a.sessions.attach(socket, cell, kind=SocketKind.DESKTOP)
        kube.mutate("pool-0", {"metadata": {"labels": {"app.kubernetes.io/name": "other"}}})
        await eventually(lambda: a.store.get("pool-0") is None)
        await eventually(lambda: socket.closed is not None)
        kube.mutate("pool-0", {"metadata": {"labels": {"app.kubernetes.io/name": "chrome-cell"}}})
        await eventually(lambda: a.store.get("pool-0") is not None)
        assert a.store.get("pool-0").pool == kube.pods["pool-0"]["metadata"]["labels"][POOL_LABEL]
