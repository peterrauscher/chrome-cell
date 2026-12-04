"""Fixtures shared by every scenario. The run scripts describe the stack in E2E_* variables."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from playwright.sync_api import Playwright, sync_playwright

from support.gateway import Gateway
from support.report import Reporter
from support.stack import K8sStack, Stack, from_env

TARGETS = ("compose", "k8s")
# Generous bounds for a cell to come (back) to idle: in Kubernetes a released ephemeral cell is
# deleted and recreated, which on a busy laptop can take most of a minute.
IDLE_TIMEOUT = {"compose": 30, "k8s": 180}


def pytest_configure(config: pytest.Config) -> None:
    for target in TARGETS:
        config.addinivalue_line("markers", f"{target}: scenario only applies to the {target} stack")
    stack = from_env()
    reporter = Reporter(stack)
    config.stash[_STACK] = stack
    config.stash[_REPORTER] = reporter
    config.pluginmanager.register(reporter, "chrome-cell-report")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Deselect scenarios marked for the other target, so they do not show up at all."""
    target = config.stash[_STACK].target
    keep, drop = [], []
    for item in items:
        only = {m.name for m in item.iter_markers() if m.name in TARGETS}
        (drop if only and target not in only else keep).append(item)
    if drop:
        config.hook.pytest_deselected(items=drop)
        items[:] = keep


_STACK = pytest.StashKey[Stack]()
_REPORTER = pytest.StashKey[Reporter]()


@pytest.fixture(scope="session")
def stack(pytestconfig: pytest.Config) -> Stack:
    return pytestconfig.stash[_STACK]


@pytest.fixture(scope="session")
def k8s(stack: Stack) -> K8sStack:
    assert isinstance(stack, K8sStack)
    return stack


@pytest.fixture(scope="session")
def idle_timeout(stack: Stack) -> float:
    return IDLE_TIMEOUT[stack.target]


@pytest.fixture
def measure(pytestconfig: pytest.Config) -> Callable[..., None]:
    """Record a number for the report: measure(name, value, unit, **detail)."""
    return pytestconfig.stash[_REPORTER].measure


@pytest.fixture
def gateway_for(stack: Stack) -> Iterator[Callable[[str], Gateway]]:
    """Clients for any pool; sessions they create are released when the scenario ends."""
    clients: list[Gateway] = []

    def make(pool: str) -> Gateway:
        client = Gateway(stack.gateway_url, stack.token, pool)
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.release_created()
        client.close()


@pytest.fixture
def gw(stack: Stack, gateway_for: Callable[[str], Gateway], idle_timeout: float) -> Gateway:
    """A client for the main pool, which starts every scenario fully idle and unleased."""
    client = gateway_for(stack.pool)
    for session in client.sessions():
        client.release(session["id"])
    client.wait_idle(stack.pool_size, idle_timeout)
    return client


@pytest.fixture(scope="session")
def playwright() -> Iterator[Playwright]:
    # Only the client library is used: it attaches over CDP, no browser is downloaded.
    with sync_playwright() as p:
        yield p


@pytest.fixture(scope="session")
def screenshots(stack: Stack) -> Path:
    path = stack.artifacts / "screenshots"
    path.mkdir(parents=True, exist_ok=True)
    return path
