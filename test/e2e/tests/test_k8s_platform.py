"""Kubernetes install, pod security, network policy in both directions, disruption budget and
failure reporting."""

from __future__ import annotations

import json
import statistics
import textwrap
from collections.abc import Callable

import httpx
import pytest

from support.gateway import Gateway
from support.kube import (
    CELL_SELECTOR,
    LEASED_LABEL,
    Kube,
    boot_seconds,
    condition,
    condition_true,
    is_ready,
    labels,
    name,
    terminating,
    uids,
)
from support.stack import K8sStack
from support.wait import until

pytestmark = pytest.mark.k8s

# Pools from test/e2e/k8s/pools.yaml and the size each rests at.
RESTING = {"basic": 2, "elastic": 1, "persistent": 1}
# Bound for a pool to settle; a recycled cell on a busy laptop can take most of a minute.
SETTLE = 240
BUDGET = "chrome-cell-leased-cells"
SANDBOXED = "sandboxed"
# A public HTTPS address that needs no DNS outside the cluster.
PUBLIC_URL = "https://1.1.1.1/cdn-cgi/trace"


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
    """Evictions of leased cells are refused with 429, also beyond an autoscaled pool's
    spec.replicas; an idle cell can be evicted"""
    kube = k8s.kube
    elastic = gateway_for("elastic")
    kube.settle("elastic", RESTING["elastic"], timeout=SETTLE)
    (idle, _) = kube.settle("basic", RESTING["basic"], timeout=SETTLE)
    sessions = [elastic.acquire(wait=SETTLE) for _ in range(3)]
    # Autoscaling ignores spec.replicas (default 1): the budget must not count against it.
    assert kube.pool("elastic")["spec"].get("replicas", 1) < len(sessions)
    leased = {s["cell"]: kube.pod(s["cell"]) for s in sessions}
    for pod in leased.values():
        assert pod is not None and is_ready(pod)
        assert labels(pod)[LEASED_LABEL] == "true"

    def budget_counts_them() -> bool:
        status = kube.json("get", "pdb", BUDGET).get("status", {})
        return status.get("currentHealthy", 0) >= len(sessions)

    until(budget_counts_them, timeout=60, what="the budget to count the leased cells")
    allowed = kube.run("get", "pdb", BUDGET, "-o", "jsonpath={.status.disruptionsAllowed}")
    assert allowed.stdout == "0"

    for cell, pod in leased.items():
        refused = kube.evict(cell)
        assert refused.returncode != 0, f"evicting leased {cell} went through"
        assert "TooManyRequests" in refused.stderr, refused.stderr  # HTTP 429
        still = kube.pod(cell)
        assert still is not None and not terminating(still), f"{cell} is being deleted"
        assert still["metadata"]["uid"] == pod["metadata"]["uid"]
    assert all(elastic.session(s["id"]) is not None for s in sessions)

    evicted = kube.evict(name(idle))
    assert evicted.returncode == 0, evicted.stderr
    until(
        lambda: (
            (p := kube.pod(name(idle))) is None or p["metadata"]["uid"] != idle["metadata"]["uid"]
        ),
        timeout=60,
        what=f"evicted {name(idle)} to go",
    )
    for session in sessions:
        elastic.release(session["id"])
    kube.settle("elastic", RESTING["elastic"], timeout=SETTLE)
    kube.settle("basic", RESTING["basic"], timeout=SETTLE)


def test_cell_egress_is_public_only(k8s: K8sStack) -> None:
    """A page in a cell resolves names but reaches neither the gateway, the Kubernetes API,
    cloud metadata nor another cell"""
    source, other = k8s.kube.settle("basic", RESTING["basic"], timeout=SETTLE)
    cell = name(source)
    # The probe itself works: the cell's own browser answers on loopback.
    assert k8s.curl_from_cell(cell, "http://127.0.0.1:9223/json/version").status == "200"
    for host in (
        f"chrome-cell-gateway.{k8s.kube.namespace}.svc.cluster.local",
        "kubernetes.default.svc.cluster.local",
    ):
        resolved = k8s.exec_in_cell(cell, "getent", "hosts", host)
        assert resolved.returncode == 0 and resolved.stdout.strip(), (host, resolved.stderr)
    blocked = {
        "gateway Service": f"{k8s.gateway_url_from_cells()}/healthz",
        "Kubernetes API": "https://kubernetes.default.svc/version",
        "metadata endpoint": "http://169.254.169.254/latest/meta-data/",
        "other cell's CDP": f"http://{other['status']['podIP']}:9223/json/version",
    }
    for what, url in blocked.items():
        seen = k8s.curl_from_cell(cell, url)
        assert not seen.answered, f"{cell} reached the {what}: {seen}"


def test_cell_reaches_public_internet(k8s: K8sStack) -> None:
    """A page in a cell reaches public HTTPS addresses (skipped when the host is offline)"""
    try:
        httpx.get(PUBLIC_URL, timeout=10)
    except httpx.HTTPError as offline:
        pytest.skip(f"the host cannot reach {PUBLIC_URL} either: {offline}")
    (source, _) = k8s.kube.settle("basic", RESTING["basic"], timeout=SETTLE)
    seen = k8s.curl_from_cell(name(source), PUBLIC_URL, max_time=20)
    assert seen.status == "200", seen


def test_failed_create_is_visible(k8s: K8sStack) -> None:
    """A pool whose cells Pod Security rejects reports Ready=False CreateFailed, and the other
    pools are undisturbed"""
    kube = k8s.kube
    before = {pool: uids(kube.settle(pool, size, timeout=SETTLE)) for pool, size in RESTING.items()}
    kube.apply(json.dumps(_sandboxed_pool()))
    try:

        def create_failed() -> dict | None:
            ready = condition(kube.pool(SANDBOXED), "Ready")
            failed = ready and ready["status"] == "False" and ready["reason"] == "CreateFailed"
            return ready if failed else None

        ready = until(create_failed, timeout=120, what=f"{SANDBOXED} to report CreateFailed")
        assert "PodSecurity" in ready["message"], ready
        assert kube.pods(SANDBOXED) == []
        for pool, size in RESTING.items():
            assert uids(kube.settle(pool, size, timeout=60)) == before[pool], pool
    finally:
        kube.run("delete", "browserpool", SANDBOXED, "--ignore-not-found", "--wait=true")


def _sandboxed_pool() -> dict:
    """A pool asking for Chrome's sandbox, which needs a seccomp profile baseline forbids."""
    return {
        "apiVersion": "chrome-cell.peterrauscher.dev/v1alpha1",
        "kind": "BrowserPool",
        "metadata": {"name": SANDBOXED},
        "spec": {
            "replicas": 1,
            "cell": {
                "image": "ghcr.io/peterrauscher/chrome-cell:dev",
                "chromeSandbox": True,
                "resources": {"requests": {"cpu": "100m", "memory": "384Mi"}},
            },
        },
    }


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
