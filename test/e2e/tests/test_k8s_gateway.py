"""The gateway is stateless: any replica serves any session, and losing one loses nothing."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass

import pytest
from websockets.frames import CloseCode

from support.cdp import Cdp, connect_through_restart
from support.gateway import Gateway, Poller
from support.kube import lease, name
from support.pages import marker_page
from support.stack import K8sStack
from support.wait import until

pytestmark = pytest.mark.k8s

POOL, SIZE = "basic", 2
# Host ports for per-replica port-forwards, inside the e2e range 38300-38399.
FORWARD_PORTS = (38310, 38311)


@dataclass(frozen=True)
class Replica:
    pod: str
    gateway: Gateway


@pytest.fixture
def replicas(
    k8s: K8sStack, gateway_for: Callable[[str], Gateway]
) -> Iterator[tuple[Replica, Replica]]:
    """One client per gateway replica, each pinned to its pod through a port-forward."""
    kube = k8s.kube
    # Rollout status returns once both replicas are ready; a deleted one may still terminate.
    kube.run("rollout", "status", "deployment/chrome-cell-gateway", "--timeout=180s")

    def two_ready() -> list | None:
        pods = kube.gateway_pods()
        return pods if len(pods) == 2 else None

    pods = until(two_ready, timeout=60, what="two ready gateway pods")
    kube.settle(POOL, SIZE, timeout=180)
    service = gateway_for(POOL)
    with (
        kube.port_forward(name(pods[0]), FORWARD_PORTS[0]) as first,
        kube.port_forward(name(pods[1]), FORWARD_PORTS[1]) as second,
    ):
        pinned = (
            Replica(name(pods[0]), Gateway(first, k8s.token, POOL)),
            Replica(name(pods[1]), Gateway(second, k8s.token, POOL)),
        )
        try:
            yield pinned
        finally:
            # Through the Service: a pinned replica may be the one a scenario deleted.
            for replica in pinned:
                replica.gateway.release_created(via=service)
                replica.gateway.close()


def test_sessions_resolve_on_any_replica(
    gw: Gateway, replicas: tuple[Replica, Replica], idle_timeout: float
) -> None:
    """A session created on one replica is immediately readable and connectable on the other"""
    a, b = (r.gateway for r in replicas)
    for creator, reader in ((a, b), (b, a), (a, b)):
        session = creator.acquire(wait=idle_timeout)
        seen = reader.session(session["id"])
        assert seen is not None, f"the other replica does not know {session['id']} yet"
        assert seen["cell"] == session["cell"]
        with Cdp(f"{reader.ws_url}/v1/sessions/{session['id']}/cdp", reader.auth) as cdp:
            assert "product" in cdp.call("Browser.getVersion")
        reader.release(session["id"])
        assert creator.session(session["id"]) is None

    # And through the load-balanced Service, as clients normally see it.
    for _ in range(6):
        session = gw.acquire(wait=idle_timeout)
        assert gw.session(session["id"]) is not None
        with Cdp(session["cdpUrl"], gw.auth) as cdp:
            assert "product" in cdp.call("Browser.getVersion")
        gw.release(session["id"])


def test_lock_across_replicas(replicas: tuple[Replica, Replica], measure) -> None:
    """A human lock set through one replica pauses the CDP socket held by the other"""
    holder, controller = (r.gateway for r in replicas)
    session = holder.acquire()
    with Cdp(f"{holder.ws_url}/v1/sessions/{session['id']}/cdp", holder.auth) as cdp:
        page = cdp.open_page(marker_page("cross-replica"))
        assert cdp.evaluate(page, "document.title") == "cross-replica"
        assert controller.lock(session["id"])["lock"] == "human"
        held, delay = cdp.until_paused(page, timeout=15)
        measure("cross_replica_lock_to_pause_seconds", delay, "s")
        assert controller.unlock(session["id"])["lock"] == "agent"
        assert cdp.reply(held, timeout=15)["result"]["value"] == 1


def test_gateway_pod_loss_keeps_session(
    k8s: K8sStack, gw: Gateway, replicas: tuple[Replica, Replica], measure
) -> None:
    """Deleting the gateway pod that carries a CDP socket keeps the session, closes the socket
    with 1001, and never hangs or fails a REST call except with 503 shutting_down"""
    kube = k8s.kube
    victim = replicas[0]
    session = victim.gateway.acquire(ttlSeconds=0)
    cell_before = kube.pod(session["cell"])
    assert cell_before is not None
    with Poller(gw, f"/v1/sessions/{session['id']}") as poller:
        cdp = Cdp(f"{victim.gateway.ws_url}/v1/sessions/{session['id']}/cdp", victim.gateway.auth)
        try:
            target = cdp.call("Target.createTarget", {"url": marker_page("survives")})
            kube.run("delete", "pod", victim.pod, "--wait=false")
            # The victim serves a 5 s lame duck, then closes its sockets with 1001.
            assert cdp.until_closed(timeout=60) == CloseCode.GOING_AWAY
        finally:
            cdp.close()

        current = gw.session(session["id"])
        assert current is not None
        assert current["cell"] == session["cell"]
        cell_after = kube.pod(session["cell"])
        assert cell_after is not None
        assert cell_after["metadata"]["uid"] == cell_before["metadata"]["uid"]
        assert lease(cell_after)["id"] == session["id"]
        with connect_through_restart(
            f"{gw.ws_url}/v1/sessions/{session['id']}/cdp", gw.auth
        ) as again:
            assert target["targetId"] in {p["targetId"] for p in again.pages()}
        # Keep polling until the victim is gone and its replacement serves.
        until(
            lambda: kube.pod(victim.pod) is None and len(kube.gateway_pods()) == 2,
            timeout=120,
            what=f"{victim.pod} to be replaced",
            interval=1,
        )
    measure("gateway_loss_rest_slowest_seconds", poller.slowest, "s", **poller.outcomes,
            note="REST polls on new connections across a gateway pod replacement")  # fmt: skip
    assert set(poller.outcomes) <= {"200", "503 shutting_down"}, poller.outcomes
    assert poller.outcomes.get("200", 0) >= 10, poller.outcomes
    gw.release(session["id"])
    kube.run("rollout", "status", "deployment/chrome-cell-gateway", "--timeout=180s")
