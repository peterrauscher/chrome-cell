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

from .kube import CELL_SELECTOR, GATEWAY_SELECTOR, OPERATOR_SELECTOR, Kube

Json = dict[str, Any]

REPO = Path(__file__).resolve().parents[3]
IMAGES = {
    "cell": "ghcr.io/peterrauscher/chrome-cell",
    "gateway": "ghcr.io/peterrauscher/chrome-cell-gateway",
    "operator": "ghcr.io/peterrauscher/chrome-cell-operator",
}


def _run(args: list[str], timeout: float = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)


def _write(path: Path, result: subprocess.CompletedProcess[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(result.stdout + (f"\n--- stderr ---\n{result.stderr}" if result.stderr else ""))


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
        versions = {}
        for service in self.cell_services():
            result = self.compose(
                "exec", "-T", service, "curl", "-fsS", "http://127.0.0.1:9223/json/version"
            )
            versions[service] = (
                json.loads(result.stdout)["Browser"] if result.returncode == 0 else "unknown"
            )
        return versions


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
        versions = {}
        for pod in self._pods(CELL_SELECTOR):
            name = pod["metadata"]["name"]
            result = self.kube.run(
                "exec", name, "-c", "chrome", "--",
                "curl", "-fsS", "http://127.0.0.1:9223/json/version",
                check=False,
            )  # fmt: skip
            versions[name] = (
                json.loads(result.stdout)["Browser"] if result.returncode == 0 else "unknown"
            )
        return versions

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
