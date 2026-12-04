"""The stack under test: where the gateway is, and how to read logs and versions behind it.

The run scripts describe the stack through E2E_* environment variables.
"""

from __future__ import annotations

import json
import os
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .kube import (
    CELL_SELECTOR,
    GATEWAY_SELECTOR,
    OPERATOR_SELECTOR,
    Kube,
    is_ready,
    terminating,
)
from .wait import WaitTimeout, until

Json = dict[str, Any]

REPO = Path(__file__).resolve().parents[3]
IMAGES = {
    "cell": "ghcr.io/peterrauscher/chrome-cell",
    "gateway": "ghcr.io/peterrauscher/chrome-cell-gateway",
    "operator": "ghcr.io/peterrauscher/chrome-cell-operator",
}


Completed = subprocess.CompletedProcess[str]


def _run(args: list[str], timeout: float = 60) -> Completed:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)


def _write(path: Path, result: Completed) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(result.stdout + (f"\n--- stderr ---\n{result.stderr}" if result.stderr else ""))


@dataclass(frozen=True)
class Fetched:
    """What a curl from inside a cell saw. `status` is "000" when nothing answered."""

    status: str
    body: str
    error: str

    @property
    def answered(self) -> bool:
        return self.status != "000"


def _chrome_versions(stack: Stack, cells: list[str]) -> dict[str, str]:
    """Browser version reported by each of `cells`, "unknown" for one that stays silent.

    The last release of the run may still be restarting a static cell's browser (about 1.3 s).
    """

    def version(cell: str) -> str | None:
        result = stack.exec_in_cell(cell, "curl", "-fsS", "http://127.0.0.1:9223/json/version")
        return json.loads(result.stdout)["Browser"] if result.returncode == 0 else None

    versions = {}
    for cell in cells:
        try:
            versions[cell] = until(lambda c=cell: version(c), timeout=30, what=f"{cell} to answer")
        except WaitTimeout:
            versions[cell] = "unknown"
    return versions


@dataclass(frozen=True)
class Stack(ABC):
    target: str
    gateway_url: str
    token: str
    pool: str
    pool_size: int
    artifacts: Path
    tag: str
    # Bring-up time of the stack before the suite started, as measured by the run script.
    setup_seconds: float | None

    @abstractmethod
    def components(self) -> tuple[str, ...]:
        """Which of IMAGES this stack runs."""

    @abstractmethod
    def dump_logs(self, dest: Path, since: datetime | None = None) -> None:
        """Write every component's logs (since `since`, if given) under `dest`."""

    @abstractmethod
    def chrome_versions(self) -> dict[str, str]:
        """Browser version reported by each running cell."""

    @abstractmethod
    def gateway_url_from_cells(self) -> str:
        """The gateway's URL as a cell would address it on the stack's own network."""

    @abstractmethod
    def exec_in_cell(self, cell: str, *argv: str, timeout: float = 60) -> Completed:
        """Run `argv` inside the browser container of `cell` (a cell name, as the API uses)."""

    def curl_from_cell(self, cell: str, url: str, *options: str, max_time: int = 5) -> Fetched:
        """GET `url` with curl from inside `cell`, as a page in that cell's browser could.

        TLS is not verified: these probes ask whether anything answers, not who.
        """
        result = self.exec_in_cell(
            cell,
            "curl", "-sS", "-k", "--max-time", str(max_time), "-w", "\n%{http_code}",
            *options, url,
            timeout=max_time + 60,
        )  # fmt: skip
        body, _, status = result.stdout.rpartition("\n")
        return Fetched(status=status.strip() or "000", body=body, error=result.stderr.strip())

    def images(self) -> dict[str, Json]:
        """Identity of the local images the stack runs, as Docker knows them."""
        found: dict[str, Json] = {}
        for component in self.components():
            ref = f"{IMAGES[component]}:{self.tag}"
            result = _run(["docker", "image", "inspect", ref])
            if result.returncode != 0:
                found[ref] = {"error": result.stderr.strip()}
                continue
            image = json.loads(result.stdout)[0]
            found[ref] = {
                "id": image["Id"],
                "repoDigests": image.get("RepoDigests") or [],
                "created": image.get("Created"),
            }
        return found


@dataclass(frozen=True)
class ComposeStack(Stack):
    project: str
    compose_file: Path

    def compose(self, *args: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
        return _run(
            ["docker", "compose", "-p", self.project, "-f", str(self.compose_file), *args],
            timeout,
        )

    def services(self) -> list[str]:
        return self.compose("config", "--services").stdout.split()

    def cell_services(self) -> list[str]:
        return [s for s in self.services() if s.startswith("cell-")]

    def components(self) -> tuple[str, ...]:
        return ("cell", "gateway")

    def dump_logs(self, dest: Path, since: datetime | None = None) -> None:
        window = ["--since", since.isoformat()] if since else []
        for service in self.services():
            result = self.compose("logs", "--no-color", "--timestamps", *window, service)
            _write(dest / f"{service}.log", result)
        _write(dest / "ps.txt", self.compose("ps", "--all"))

    def chrome_versions(self) -> dict[str, str]:
        return _chrome_versions(self, self.cell_services())

    def gateway_url_from_cells(self) -> str:
        return "http://gateway:8080"

    def exec_in_cell(self, cell: str, *argv: str, timeout: float = 60) -> Completed:
        # Static cells are named after their compose services.
        return self.compose("exec", "-T", cell, *argv, timeout=timeout)


@dataclass(frozen=True)
class K8sStack(Stack):
    kube: Kube

    def components(self) -> tuple[str, ...]:
        return ("cell", "gateway", "operator")

    def _pods(self, selector: str | None = None) -> list[Json]:
        """Pods for the artifacts; none when the cluster cannot answer, so reports still get
        written for a run that broke the cluster."""
        result = self.kube.run(
            "get", "pods", *(["-l", selector] if selector else []), "-o", "json", check=False
        )
        return json.loads(result.stdout)["items"] if result.returncode == 0 else []

    def dump_logs(self, dest: Path, since: datetime | None = None) -> None:
        window = [f"--since-time={since.isoformat()}"] if since else []
        for prefix, selector in (
            ("gateway", GATEWAY_SELECTOR),
            ("operator", OPERATOR_SELECTOR),
            ("cell", CELL_SELECTOR),
        ):
            for pod in self._pods(selector):
                name = pod["metadata"]["name"]
                result = self.kube.run(
                    "logs", name, "--all-containers", "--timestamps", *window, check=False
                )
                _write(dest / f"{prefix}-{name}.log", result)
        _write(
            dest / "events.txt",
            self.kube.run(
                "get", "events", "-A", "--sort-by=.lastTimestamp", "-o", "wide", check=False
            ),
        )
        _write(
            dest / "resources.yaml",
            self.kube.run(
                "get",
                "browserpools,deployments,pods,services,pvc,poddisruptionbudgets,networkpolicies",
                "-o",
                "yaml",
                check=False,
            ),
        )

    def chrome_versions(self) -> dict[str, str]:
        # Cells still booting or terminating after the last recycle have no browser to ask.
        ready = [p for p in self._pods(CELL_SELECTOR) if is_ready(p) and not terminating(p)]
        return _chrome_versions(self, [p["metadata"]["name"] for p in ready])

    def gateway_url_from_cells(self) -> str:
        return f"http://chrome-cell-gateway.{self.kube.namespace}.svc:8080"

    def exec_in_cell(self, cell: str, *argv: str, timeout: float = 60) -> Completed:
        return self.kube.run("exec", cell, "-c", "chrome", "--", *argv, timeout=timeout,
                             check=False)  # fmt: skip

    def pod_images(self) -> dict[str, str]:
        """Image digest each running container resolved to inside the cluster."""
        found = {}
        for pod in self._pods():
            for status in pod.get("status", {}).get("containerStatuses", []):
                found[status["image"]] = status.get("imageID", "")
        return found


def from_env() -> Stack:
    env = os.environ
    common: Json = {
        "target": env["E2E_TARGET"],
        "gateway_url": env["E2E_GATEWAY_URL"],
        "token": env["E2E_TOKEN"],
        "pool": env["E2E_POOL"],
        "pool_size": int(env["E2E_POOL_SIZE"]),
        "artifacts": Path(env["E2E_ARTIFACTS"]),
        "tag": env.get("TAG", "dev"),
        "setup_seconds": float(env["E2E_SETUP_SECONDS"]) if "E2E_SETUP_SECONDS" in env else None,
    }
    if common["target"] == "compose":
        return ComposeStack(
            **common,
            project=env["E2E_COMPOSE_PROJECT"],
            compose_file=REPO / "docker-compose.yml",
        )
    if common["target"] == "k8s":
        return K8sStack(**common, kube=Kube(env["E2E_KUBECONFIG"], env["E2E_NAMESPACE"]))
    raise ValueError(f"unknown E2E_TARGET {common['target']!r}")
