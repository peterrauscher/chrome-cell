"""Autoscaling, recycling, rollouts and gateway loss never touch a leased cell."""

from __future__ import annotations

import statistics
import threading
import time
import uuid
from collections.abc import Callable

import pytest
from websockets.exceptions import ConnectionClosed, InvalidHandshake

from support.cdp import Cdp
from support.gateway import Gateway
from support.kube import (
    GATEWAY_SELECTOR,
    TEMPLATE_HASH,
    Kube,
    boot_seconds,
    condition,
    condition_true,
    is_ready,
    labels,
    lease,
    name,
    observed_counts,
    status_counts,
    terminating,
    uids,
)
from support.pages import marker_page
from support.stack import K8sStack
from support.wait import until

pytestmark = pytest.mark.k8s

ELASTIC = "elastic"  # autoscaled 0..3, minIdle 1, scale-down delay 5 s
BASIC = "basic"  # fixed at 2
SETTLE = 240


def test_released_cells_are_recycled(
    k8s: K8sStack, gateway_for: Callable[[str], Gateway], measure
) -> None:
    """Every release deletes the cell; the operator refills the pool with a new, leasable cell"""
    kube = k8s.kube
    gw = gateway_for(BASIC)
    kube.settle(BASIC, 2, timeout=SETTLE)
    recycle, boot = [], []
    for _ in range(3):
        session = gw.acquire()
        before = uids(kube.live_pods(BASIC))
        released = time.monotonic()
        gw.release(session["id"])

        def refilled(old: dict[str, str] = before) -> list[dict] | None:
            live = kube.live_pods(BASIC)
            fresh = [p for p in live if p["metadata"]["uid"] not in old.values() and is_ready(p)]
            # Ephemeral pools may bring the replacement up under another ordinal.
            return fresh if len(live) == 2 and len(gw.idle_cells()) == 2 and fresh else None

        (fresh,) = until(refilled, timeout=SETTLE, what=f"{BASIC} to refill with a new cell")
        recycle.append(time.monotonic() - released)
        boot.append(boot_seconds(fresh))
    assert kube.json("get", "statefulsets")["items"] == []
    measure("cell_recycle_seconds_p50", statistics.median(recycle), "s", samples=len(recycle),
            note="release until the recreated cell is idle in the gateway")  # fmt: skip
    measure("cell_boot_seconds_p50", statistics.median(boot), "s", samples=len(boot),
            note="pod creation until Ready")  # fmt: skip


def test_elastic_pool_grows_and_shrinks(
    k8s: K8sStack, gateway_for: Callable[[str], Gateway], measure
) -> None:
    """An autoscaled pool grows with demand, shrinks after release, and reports true counts"""
    kube = k8s.kube
    gw = gateway_for(ELASTIC)
    (first,) = kube.settle(ELASTIC, 1, timeout=SETTLE)

    sessions: list[dict] = []
    guard = threading.Lock()

    def lease_one() -> None:
        response = gw.try_acquire(wait=SETTLE, holder="elastic")
        assert response.status_code == 201, response.text
        with guard:
            sessions.append(response.json())

    began = time.monotonic()
    threads = [threading.Thread(target=lease_one) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(SETTLE + 30)
    assert len(sessions) == 3
    measure("scale_up_1_to_3_cells_seconds", time.monotonic() - began, "s",
            note="three concurrent acquires against one warm cell, minIdle 1")  # fmt: skip
    assert len({s["cell"] for s in sessions}) == 3

    def counts_true(desired: int) -> bool:
        pool, pods = kube.pool(ELASTIC), kube.pods(ELASTIC)
        return pool["status"].get("desiredReplicas") == desired and status_counts(
            pool
        ) == observed_counts(pods)

    until(lambda: counts_true(3), timeout=60, what="status to report three leased cells")
    assert status_counts(kube.pool(ELASTIC)) == {
        "replicas": 3,
        "readyReplicas": 3,
        "idleReplicas": 0,
        "leasedReplicas": 3,
    }
    leased_uids = uids(kube.live_pods(ELASTIC))

    for session in sessions:
        gw.release(session["id"])
    pods = kube.settle(ELASTIC, 1, timeout=SETTLE)
    assert not set(uids(pods).values()) & set(leased_uids.values()), "released cells are recycled"
    assert first["metadata"]["uid"] not in uids(pods).values()


def test_leased_cell_survives_operator_and_gateway_churn(
    k8s: K8sStack, gateway_for: Callable[[str], Gateway]
) -> None:
    """A leased cell keeps its pod and a working CDP session through scale-down, a rollout and
    the loss of every gateway pod"""
    kube = k8s.kube
    gw = gateway_for(ELASTIC)
    kube.settle(ELASTIC, 1, timeout=SETTLE)
    sessions = [gw.acquire(wait=SETTLE) for _ in range(3)]
    keep = max(sessions, key=lambda s: ordinal_of(s["cell"]))
    kept_pod = kube.pod(keep["cell"])
    assert kept_pod is not None
    revision = uuid.uuid4().hex[:8]
    cdp = Cdp(keep["cdpUrl"], gw.auth)
    try:
        cdp.open_page(marker_page("held"))

        def intact(step: str) -> None:
            pod = kube.pod(keep["cell"])
            assert pod is not None and not terminating(pod), f"{step}: the leased cell is going"
            assert pod["metadata"]["uid"] == kept_pod["metadata"]["uid"], f"{step}: replaced"
            assert lease(pod)["id"] == keep["id"], f"{step}: the lease changed"
            assert "held" in _titles(cdp), f"{step}: CDP lost the page"

        # Scale-down: two sessions end, so demand drops to the leased cell plus one idle.
        until(lambda: _desired(kube) == 3, timeout=60, what=f"{ELASTIC} to want three cells")
        for session in sessions:
            if session is not keep:
                gw.release(session["id"])

        def shrunk() -> bool:
            intact("scale-down")
            live = kube.live_pods(ELASTIC)
            return _desired(kube) == 2 and len(live) == 2 and all(is_ready(p) for p in live)

        until(shrunk, timeout=SETTLE, what=f"{ELASTIC} to shrink around the leased cell")

        # Rollout: the idle cell moves to the new template; the leased one waits for release.
        kube.merge_patch(
            "browserpool",
            ELASTIC,
            {"spec": {"cell": {"env": [{"name": "E2E_REVISION", "value": revision}]}}},
        )

        def rolled() -> bool:
            intact("rollout")
            others = [p for p in kube.pods(ELASTIC) if name(p) != keep["cell"]]
            up_to_date = condition(kube.pool(ELASTIC), "UpToDate") or {}
            return (
                len(others) == 1
                and _env(others[0]).get("E2E_REVISION") == revision
                and is_ready(others[0])
                and up_to_date.get("reason") == "OutdatedCellsLeased"
            )

        until(rolled, timeout=SETTLE, what="the idle cell to run the new template")
        assert "E2E_REVISION" not in _env(kube.pod(keep["cell"]))

        # Gateway loss: every replica goes, the socket with it; the session does not.
        old = {name(p) for p in kube.gateway_pods()}
        kube.run("delete", "pod", "-l", GATEWAY_SELECTOR, "--wait=false")
        with pytest.raises(ConnectionClosed):
            while True:
                cdp.ws.recv(timeout=60)
        cdp.close()
        cdp = _reconnect_through_gateway_loss(kube, keep["cdpUrl"], gw, old)
        intact("gateway loss")
    finally:
        cdp.close()
    gw.release(keep["id"])
    kube.run("rollout", "status", "deployment/chrome-cell-gateway", "--timeout=180s")
    kube.settle(ELASTIC, 1, timeout=SETTLE)


def test_rollout_spares_leased_cell(k8s: K8sStack, gateway_for: Callable[[str], Gateway]) -> None:
    """A template change replaces idle cells but keeps a leased cell until its release"""
    kube = k8s.kube
    gw = gateway_for(BASIC)
    before = kube.settle(BASIC, 2, timeout=SETTLE)
    old_hash = labels(before[0])[TEMPLATE_HASH]
    session = gw.acquire()
    leased_uid = kube.pod(session["cell"])["metadata"]["uid"]
    (idle,) = [p for p in before if name(p) != session["cell"]]
    revision = uuid.uuid4().hex[:8]

    with Cdp(session["cdpUrl"], gw.auth) as cdp:
        page = cdp.open_page(marker_page("during-rollout"))
        kube.merge_patch(
            "browserpool",
            BASIC,
            {"spec": {"cell": {"env": [{"name": "E2E_REVISION", "value": revision}]}}},
        )

        def idle_replaced() -> bool:
            leased = kube.pod(session["cell"])
            assert leased is not None and leased["metadata"]["uid"] == leased_uid
            # The replacement may come up under another ordinal than the cell it replaces.
            others = [p for p in kube.pods(BASIC) if name(p) != session["cell"]]
            return (
                idle["metadata"]["uid"] not in uids(others).values()
                and len(others) == 1
                and labels(others[0])[TEMPLATE_HASH] != old_hash
                and is_ready(others[0])
                and _env(others[0]).get("E2E_REVISION") == revision
            )

        until(idle_replaced, timeout=SETTLE, what="the idle cell to run the new template")
        pool = kube.pool(BASIC)
        up_to_date = condition(pool, "UpToDate")
        assert up_to_date is not None and up_to_date["status"] == "False", up_to_date
        assert labels(kube.pod(session["cell"]))[TEMPLATE_HASH] == old_hash
        assert cdp.evaluate(page, "document.title") == "during-rollout"
    gw.release(session["id"])

    pods = kube.settle(BASIC, 2, timeout=SETTLE)
    assert all(_env(p).get("E2E_REVISION") == revision for p in pods)
    assert leased_uid not in uids(pods).values()
    until(lambda: condition_true(kube.pool(BASIC), "UpToDate"), timeout=60, what="UpToDate")


def test_minimum_wake_rule(k8s: K8sStack) -> None:
    """The CRD rejects an autoscaled pool that could never wake (minReplicas + minIdle == 0)"""
    rejected = k8s.kube.run(
        "patch", "browserpool", ELASTIC, "--type=merge", "--dry-run=server",
        "-p", '{"spec":{"autoscaling":{"minReplicas":0,"minIdle":0}}}',
        check=False,
    )  # fmt: skip
    assert rejected.returncode != 0
    assert "minIdle" in rejected.stderr or "minReplicas" in rejected.stderr, rejected.stderr


def ordinal_of(cell: str) -> int:
    return int(cell.rsplit("-", 1)[1])


def _desired(kube: Kube) -> int | None:
    return kube.pool(ELASTIC)["status"].get("desiredReplicas")


def _titles(cdp: Cdp) -> set[str]:
    return {page["title"] for page in cdp.pages()}


def _connect(url: str, gw: Gateway) -> Cdp | None:
    """A CDP connection, or None while no gateway replica accepts it yet."""
    try:
        return Cdp(url, gw.auth)
    except (OSError, InvalidHandshake):
        return None


def _env(pod: dict) -> dict[str, str]:
    (chrome,) = [c for c in pod["spec"]["containers"] if c["name"] == "chrome"]
    return {e["name"]: e.get("value", "") for e in chrome.get("env", [])}


def _reconnect_through_gateway_loss(kube: Kube, url: str, gw: Gateway, old: set[str]) -> Cdp:
    """Reconnect at once, as an agent would, and return a connection on a new replica.

    While no replica is ready the Service may still route to a terminating one, which must
    refuse the upgrade or close the socket with a close frame, never leave it hanging.
    """
    cdp = until(lambda: _connect(url, gw), timeout=SETTLE, what="CDP through the Service",
                interval=1)  # fmt: skip

    def replaced() -> bool:
        pods = kube.json("get", "pods", "-l", GATEWAY_SELECTOR)["items"]
        return not old & {name(p) for p in pods} and len(kube.gateway_pods()) == 2

    until(replaced, timeout=SETTLE, what="the gateway to be replaced", interval=1)
    try:
        cdp.pages()
    except ConnectionClosed as closed:
        assert closed.rcvd is not None, "a replica dropped the socket without a close frame"
        cdp.close()
        cdp = until(lambda: _connect(url, gw), timeout=60, what="CDP on a new replica", interval=1)
    return cdp
