"""kubectl against the e2e cluster's own kubeconfig, plus readers for the cell contract."""

from __future__ import annotations

import json
import socket
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

from .wait import until

Json = dict[str, Any]

PREFIX = "chrome-cell.peterrauscher.dev/"
LEASE = PREFIX + "lease"
LEASED_LABEL = PREFIX + "leased"
TEMPLATE_HASH = PREFIX + "template-hash"
CELL_SELECTOR = "app.kubernetes.io/name=chrome-cell"
GATEWAY_SELECTOR = "app.kubernetes.io/name=chrome-cell-gateway"
OPERATOR_SELECTOR = "app.kubernetes.io/name=chrome-cell-operator"


class Kube:
    def __init__(self, kubeconfig: str, namespace: str) -> None:
        self.kubeconfig = kubeconfig
        self.namespace = namespace

    def command(self, *args: str) -> list[str]:
        return ["kubectl", "--kubeconfig", self.kubeconfig, "-n", self.namespace, *args]

    def run(
        self, *args: str, stdin: str | None = None, timeout: float = 120, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            self.command(*args),
            input=stdin,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if check and result.returncode != 0:
            raise RuntimeError(f"kubectl {' '.join(args)} failed: {result.stderr.strip()}")
        return result

    def json(self, *args: str) -> Json:
        return json.loads(self.run(*args, "-o", "json").stdout)

    def pool(self, name: str) -> Json:
        return self.json("get", "browserpool", name)

    def pods(self, pool: str) -> list[Json]:
        """Every pod of the pool, terminating ones included, by ordinal."""
        selector = f"{CELL_SELECTOR},app.kubernetes.io/instance={pool}"
        return sorted(self.json("get", "pods", "-l", selector)["items"], key=ordinal)

    def live_pods(self, pool: str) -> list[Json]:
        return [p for p in self.pods(pool) if not terminating(p)]

    def pod(self, name: str) -> Json | None:
        result = self.run("get", "pod", name, "-o", "json", check=False)
        return json.loads(result.stdout) if result.returncode == 0 else None

    def gateway_pods(self) -> list[Json]:
        pods = self.json("get", "pods", "-l", GATEWAY_SELECTOR)["items"]
        return [p for p in pods if is_ready(p) and not terminating(p)]

    def apply(self, manifest: str) -> None:
        self.run("apply", "-f", "-", stdin=manifest)

    def merge_patch(self, kind: str, name: str, patch: Json) -> None:
        self.run("patch", kind, name, "--type=merge", "-p", json.dumps(patch))

    def evict(self, pod: str) -> subprocess.CompletedProcess[str]:
        """POST an Eviction for `pod`, as `kubectl drain` does; the result is not checked."""
        eviction = {
            "apiVersion": "policy/v1",
            "kind": "Eviction",
            "metadata": {"name": pod, "namespace": self.namespace},
        }
        return self.run(
            "create",
            "--raw",
            f"/api/v1/namespaces/{self.namespace}/pods/{pod}/eviction",
            "-f",
            "-",
            stdin=json.dumps(eviction),
            check=False,
        )

    def settle(self, pool: str, size: int, timeout: float) -> list[Json]:
        """Wait until the pool is exactly `size` ready, idle cells, its status agreeing."""

        def settled() -> list[Json] | None:
            pods = self.pods(pool)
            current = self.pool(pool)
            counts = observed_counts(pods)
            done = (
                len(pods) == size
                and counts["idleReplicas"] == size
                and current["status"].get("desiredReplicas") == size
                and status_counts(current) == counts
                and condition_true(current, "Ready")
            )
            return pods if done else None

        return until(settled, timeout=timeout, what=f"pool {pool} to settle at {size} idle cells")

    @contextmanager
    def port_forward(self, pod: str, local_port: int, remote_port: int = 8080) -> Iterator[str]:
        """Forward localhost:`local_port` to one pod, bypassing the Service; yields its URL."""
        process = subprocess.Popen(
            self.command("port-forward", f"pod/{pod}", f"{local_port}:{remote_port}"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            until(
                lambda: process.poll() is None and _accepts(local_port),
                timeout=30,
                what=f"port-forward to {pod} on {local_port}",
            )
            yield f"http://localhost:{local_port}"
        finally:
            process.terminate()
            process.wait(timeout=10)


def _accepts(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def ordinal(pod: Json) -> int:
    return int(pod["metadata"]["name"].rsplit("-", 1)[1])


def name(obj: Json) -> str:
    return obj["metadata"]["name"]


def annotations(obj: Json) -> dict[str, str]:
    return obj["metadata"].get("annotations") or {}


def labels(obj: Json) -> dict[str, str]:
    return obj["metadata"].get("labels") or {}


def lease(pod: Json) -> Json | None:
    raw = annotations(pod).get(LEASE)
    return json.loads(raw) if raw else None


def terminating(pod: Json) -> bool:
    return "deletionTimestamp" in pod["metadata"]


def is_ready(pod: Json) -> bool:
    return any(
        c["type"] == "Ready" and c["status"] == "True"
        for c in pod.get("status", {}).get("conditions", [])
    )


def condition(obj: Json, kind: str) -> Json | None:
    for c in obj.get("status", {}).get("conditions", []):
        if c["type"] == kind:
            return c
    return None


def condition_true(obj: Json, kind: str) -> bool:
    c = condition(obj, kind)
    return c is not None and c["status"] == "True"


def uids(pods: list[Json]) -> dict[str, str]:
    return {name(p): p["metadata"]["uid"] for p in pods}


def status_counts(pool: Json) -> dict[str, int]:
    status = pool.get("status", {})
    return {
        key: status[key]
        for key in ("replicas", "readyReplicas", "idleReplicas", "leasedReplicas")
        if key in status
    }


def observed_counts(pods: list[Json]) -> dict[str, int]:
    """The pool's counts derived from its pods, per the contract: terminating pods do not count."""
    live = [p for p in pods if not terminating(p)]
    ready = [p for p in live if is_ready(p)]
    return {
        "replicas": len(live),
        "readyReplicas": len(ready),
        "idleReplicas": sum(1 for p in ready if lease(p) is None),
        "leasedReplicas": sum(1 for p in live if lease(p) is not None),
    }


def boot_seconds(pod: Json) -> float:
    """Seconds from the pod's creation until it turned Ready (1 s resolution)."""
    ready = condition(pod, "Ready")
    assert ready is not None and ready["status"] == "True", f"{name(pod)} is not Ready"
    created = datetime.fromisoformat(pod["metadata"]["creationTimestamp"])
    return (datetime.fromisoformat(ready["lastTransitionTime"]) - created).total_seconds()
