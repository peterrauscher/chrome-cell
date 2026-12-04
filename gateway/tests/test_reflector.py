from __future__ import annotations

from chrome_cell_gateway.models import DRAINING_ANNOTATION

from .conftest import eventually, replica
from .fake_kube import FakeKube


async def test_watch_recovers_from_410_gone_by_relisting(kube: FakeKube) -> None:
    kube.add_pod("pool-0")
    kube.add_pod("pool-1")
    async with replica(kube) as a:
        await eventually(kube.watch_open.is_set)
        kube.hold_watches()
        # Changes the replica cannot see before its watch's history is gone.
        kube.mutate("pool-0", {"metadata": {"annotations": {DRAINING_ANNOTATION: "true"}}})
        kube.finalize("pool-1")
        kube.add_pod("pool-2")
        lists_before = kube.count("LIST")
        await kube.expire_history()
        kube.release_watches()

        await eventually(lambda: {c.name for c in a.store.cells()} == {"pool-0", "pool-2"})
        cell = a.store.get("pool-0")
        assert cell is not None and cell.draining
        assert kube.count("LIST") > lists_before

        # And it keeps watching from the relisted version.
        kube.set_ready("pool-2", False)
        await eventually(lambda: (c := a.store.get("pool-2")) is not None and not c.ready)
