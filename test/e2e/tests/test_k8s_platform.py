"""Kubernetes install, pod security, network policy and disruption budget."""

from __future__ import annotations

import json
import statistics
import textwrap
from collections.abc import Callable

import pytest

from support.gateway import Gateway
from support.kube import (
    CELL_SELECTOR,
    LEASED_LABEL,
    Kube,
    boot_seconds,
    condition_true,
    labels,
    name,
    terminating,
)
from support.stack import K8sStack
from support.wait import until

pytestmark = pytest.mark.k8s

# Pools from test/e2e/k8s/pools.yaml and the size each rests at.
RESTING = {"basic": 2, "elastic": 1, "persistent": 1}


def test_install_converges(k8s: K8sStack, measure) -> None:
    """The operator, two gateway replicas and every pool come up Ready, with no StatefulSets"""
    kube = k8s.kube
    operator = kube.json("get", "deployment", "chrome-cell-controller-manager")
    assert operator["status"].get("availableReplicas") == 1
    gateway = kube.json("get", "deployment", "chrome-cell-gateway")
    assert gateway["spec"]["replicas"] == 2
    assert gateway["status"].get("readyReplicas") == 2

    pools = kube.json("get", "browserpools")["items"]
    assert {name(p) for p in pools} == set(RESTING)
    for pool, size in RESTING.items():
        pods = kube.settle(pool, size, timeout=180)
        for pod in pods:
            (owner,) = pod["metadata"]["ownerReferences"]
            assert (owner["kind"], owner["name"]) == ("BrowserPool", pool)
    assert all(condition_true(p, "Ready") for p in kube.json("get", "browserpools")["items"])
    # The operator owns cell pods directly.
    assert kube.json("get", "statefulsets")["items"] == []

    claim = kube.json("get", "pvc", "config-persistent-0")
    assert claim["status"]["phase"] == "Bound"

    (budget,) = kube.json("get", "poddisruptionbudgets")["items"]
    assert budget["spec"]["selector"]["matchLabels"][LEASED_LABEL] == "true"

    cells = kube.json("get", "pods", "-l", CELL_SELECTOR)["items"]
    boots = [boot_seconds(p) for p in cells]
    measure("cell_boot_at_install_p50", statistics.median(boots), "s", samples=len(boots))
    measure("cell_boot_at_install_max", max(boots), "s", samples=len(boots))


def test_cell_pod_security(k8s: K8sStack) -> None:
    """Cells run with seccomp RuntimeDefault and no privilege escalation in a baseline namespace"""
    kube = k8s.kube
    namespace = kube.json("get", "namespace", kube.namespace)
    assert labels(namespace)["pod-security.kubernetes.io/enforce"] == "baseline"
    pods = kube.json("get", "pods", "-l", "app.kubernetes.io/name=chrome-cell")["items"]
    assert pods
    for pod in pods:
        assert pod["spec"]["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
        (chrome,) = [c for c in pod["spec"]["containers"] if c["name"] == "chrome"]
        security = chrome["securityContext"]
        assert security["allowPrivilegeEscalation"] is False
        assert not security.get("privileged", False)

    privileged = _probe_pod("e2e-privileged", "true", labels={})
    privileged["spec"]["containers"][0]["securityContext"] = {"privileged": True}
    rejected = kube.run(
        "apply", "--dry-run=server", "-f", "-", stdin=json.dumps(privileged), check=False
    )
    assert rejected.returncode != 0
    assert "violates PodSecurity" in rejected.stderr


def test_network_policy(k8s: K8sStack) -> None:
    """Only gateway pods and pods labeled chrome-cell.access/cdp reach a cell's CDP and VNC ports"""
    kube = k8s.kube
    cell = kube.settle("basic", RESTING["basic"], timeout=180)[0]
    ip = cell["status"]["podIP"]
    # The allowed probe retries because a new pod's address reaches the policy a moment after
    # it starts; the denied probe must fail every attempt.
    allowed = _run_probe(kube, "e2e-probe-allowed", ip, attempts=20, allowed=True)
    assert allowed == {"9223": "open", "3000": "open"}
    denied = _run_probe(kube, "e2e-probe-denied", ip, attempts=3, allowed=False)
    assert denied == {"9223": "closed", "3000": "closed"}


def test_leased_cells_resist_eviction(k8s: K8sStack, gateway_for: Callable[[str], Gateway]) -> None:
    """The disruption budget refuses evicting a leased cell and allows evicting an idle one"""
    kube = k8s.kube
    gw = gateway_for("basic")
    kube.settle("basic", RESTING["basic"], timeout=180)
    session = gw.acquire()
    leased = kube.pod(session["cell"])
    assert leased is not None
    assert labels(leased)[LEASED_LABEL] == "true"

    refused = kube.evict(session["cell"])
    assert refused.returncode != 0
    assert "disruption budget" in refused.stderr or "429" in refused.stderr, refused.stderr
    still = kube.pod(session["cell"])
    assert still is not None and not terminating(still)
    assert still["metadata"]["uid"] == leased["metadata"]["uid"]
    assert gw.session(session["id"]) is not None

    (idle,) = [p for p in kube.live_pods("basic") if name(p) != session["cell"]]
    allowed = kube.evict(name(idle))
    assert allowed.returncode == 0, allowed.stderr
    until(
        lambda: (
            (p := kube.pod(name(idle))) is None or p["metadata"]["uid"] != idle["metadata"]["uid"]
        ),
        timeout=60,
        what=f"evicted {name(idle)} to go",
    )
    gw.release(session["id"])
    kube.settle("basic", RESTING["basic"], timeout=180)


def _probe_pod(pod_name: str, script: str, labels: dict[str, str]) -> dict:
    # The gateway image is already in the cluster and has Python.
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": pod_name, "labels": {"app.kubernetes.io/part-of": "e2e", **labels}},
        "spec": {
            "restartPolicy": "Never",
            "containers": [
                {
                    "name": "probe",
                    "image": "ghcr.io/peterrauscher/chrome-cell-gateway:dev",
                    "imagePullPolicy": "IfNotPresent",
                    "command": ["python", "-c", script],
                }
            ],
        },
    }


_PROBE = textwrap.dedent(
    """
    import json, socket, sys, time
    ip, attempts, want_open = sys.argv[1], int(sys.argv[2]), sys.argv[3] == "1"
    result = {}
    for port in (9223, 3000):
        state = "closed"
        for _ in range(attempts):
            try:
                socket.create_connection((ip, port), timeout=3).close()
                state = "open"
                break
            except OSError:
                if not want_open:
                    continue
                time.sleep(2)
        result[str(port)] = state
    print(json.dumps(result))
    """
)


def _run_probe(kube: Kube, pod_name: str, ip: str, attempts: int, allowed: bool) -> dict:
    extra = {"chrome-cell.access/cdp": "true"} if allowed else {}
    pod = _probe_pod(pod_name, _PROBE, extra)
    pod["spec"]["containers"][0]["args"] = [ip, str(attempts), "1" if allowed else "0"]
    kube.run("delete", "pod", pod_name, "--ignore-not-found", "--wait=true")
    kube.apply(json.dumps(pod))
    try:
        until(
            lambda: (
                kube.json("get", "pod", pod_name)["status"].get("phase") in ("Succeeded", "Failed")
            ),
            timeout=180,
            what=f"probe pod {pod_name} to finish",
            interval=1,
        )
        return json.loads(kube.run("logs", pod_name).stdout.strip().splitlines()[-1])
    finally:
        kube.run("delete", "pod", pod_name, "--ignore-not-found", "--wait=false")
