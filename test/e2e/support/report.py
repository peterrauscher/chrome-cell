"""Pytest plugin that turns a run into artifacts: report.json, summary.md and failure logs."""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest

from .stack import REPO, K8sStack, Stack

Json = dict[str, Any]


@dataclass
class Scenario:
    id: str
    title: str
    outcome: str = "passed"
    duration: float = 0.0
    message: str = ""


@dataclass
class Reporter:
    stack: Stack
    started: datetime = field(default_factory=lambda: datetime.now(UTC))
    scenarios: dict[str, Scenario] = field(default_factory=dict)
    measurements: dict[str, Json] = field(default_factory=dict)
    _clock: float = field(default_factory=time.monotonic)

    def measure(self, name: str, value: float, unit: str, **detail: Any) -> None:
        self.measurements[name] = {"value": round(value, 3), "unit": unit, **detail}

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, items: list[pytest.Item]) -> None:
        # Runs after the target filter, so only this target's scenarios are reported.
        for item in items:
            assert isinstance(item, pytest.Function)
            title = (item.function.__doc__ or item.name).strip().splitlines()[0]
            if hasattr(item, "callspec"):
                title += f" [{item.callspec.id}]"
            self.scenarios[item.nodeid] = Scenario(item.nodeid, title)

    def pytest_runtest_setup(self, item: pytest.Item) -> None:
        item.stash[_STARTED] = datetime.now(UTC)

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(self, item: pytest.Item, call: pytest.CallInfo[None]):
        report = yield
        if report.failed:
            # The stack's logs for exactly this scenario's window, next to its failure.
            dest = self.stack.artifacts / "logs" / "failures" / _slug(item.nodeid)
            self.stack.dump_logs(dest, since=item.stash[_STARTED])
        return report

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        scenario = self.scenarios[report.nodeid]
        scenario.duration += report.duration
        if report.failed:
            scenario.outcome = "failed" if report.when == "call" else "error"
            scenario.message = scenario.message or _first_line(report.longreprtext)
        elif report.skipped and scenario.outcome == "passed":
            scenario.outcome = "skipped"
            scenario.message = _first_line(str(report.longrepr[-1]))  # (file, line, reason)

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        if session.config.option.collectonly:
            return
        finished = datetime.now(UTC)
        scenarios = list(self.scenarios.values())
        counts: dict[str, int] = {}
        for scenario in scenarios:
            counts[scenario.outcome] = counts.get(scenario.outcome, 0) + 1
        report: Json = {
            "target": self.stack.target,
            "gatewayUrl": self.stack.gateway_url,
            "startedAt": self.started.isoformat(),
            "finishedAt": finished.isoformat(),
            "setupSeconds": self.stack.setup_seconds,
            "durationSeconds": round(time.monotonic() - self._clock, 1),
            "git": _git(),
            "images": self.stack.images(),
            "chrome": self.stack.chrome_versions(),
            "counts": counts,
            "scenarios": [
                {
                    "id": s.id,
                    "title": s.title,
                    "outcome": s.outcome,
                    "durationSeconds": round(s.duration, 2),
                    **({"message": s.message} if s.message else {}),
                }
                for s in scenarios
            ],
            "measurements": self.measurements,
        }
        if isinstance(self.stack, K8sStack):
            report["podImages"] = self.stack.pod_images()
        out = self.stack.artifacts
        out.mkdir(parents=True, exist_ok=True)
        (out / "report.json").write_text(json.dumps(report, indent=2) + "\n")
        (out / "summary.md").write_text(_summary(report))


_STARTED = pytest.StashKey[datetime]()


def _first_line(text: str) -> str:
    lines = [line for line in text.strip().splitlines() if line.startswith("E ")]
    return (lines[0][2:].strip() if lines else text.strip().splitlines()[-1])[:300]


def _slug(nodeid: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in nodeid.split("::", 1)[-1])


def _git() -> Json:
    def git(*args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(REPO), *args], capture_output=True, text=True, check=False
        )
        return result.stdout.strip()

    return {
        "commit": git("rev-parse", "HEAD"),
        "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
        "dirty": bool(git("status", "--porcelain", "--untracked-files=no")),
    }


def _summary(report: Json) -> str:
    counts = ", ".join(f"{n} {outcome}" for outcome, n in sorted(report["counts"].items()))
    git = report["git"]
    lines = [
        f"# chrome-cell e2e: {report['target']}",
        "",
        f"- Result: {counts}",
        f"- Commit: `{git['commit'][:12]}` on `{git['branch']}`"
        + (" (uncommitted changes)" if git["dirty"] else ""),
        f"- Started: {report['startedAt']}; stack setup took {report['setupSeconds']} s,"
        f" tests {report['durationSeconds']} s",
        f"- Gateway: {report['gatewayUrl']}",
        "",
        "| Scenario | Outcome | Duration |",
        "| --- | --- | ---: |",
    ]
    for s in report["scenarios"]:
        name = s["title"].replace("|", "\\|")
        outcome = s["outcome"] if s["outcome"] == "passed" else f"**{s['outcome']}**"
        lines.append(f"| {name} | {outcome} | {s['durationSeconds']:.1f} s |")
    failed = [s for s in report["scenarios"] if "message" in s]
    if failed:
        lines += ["", "## Failures and skips", ""]
        lines += [f"- `{s['id']}`: {s['message']}" for s in failed]
    if report["measurements"]:
        lines += ["", "## Measurements", "", "| Metric | Value | Detail |", "| --- | ---: | --- |"]
        for name, m in report["measurements"].items():
            detail = ", ".join(f"{k}={v}" for k, v in m.items() if k not in ("value", "unit"))
            lines.append(f"| {name} | {m['value']} {m['unit']} | {detail} |")
    lines += ["", "## Versions", "", "| Component | Version |", "| --- | --- |"]
    lines += [f"| {cell} | {browser} |" for cell, browser in report["chrome"].items()]
    for ref, image in report["images"].items():
        lines.append(f"| `{ref}` | `{image.get('id', image.get('error', ''))}` |")
    return "\n".join(lines) + "\n"
