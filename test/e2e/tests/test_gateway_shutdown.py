"""A gateway that shuts down closes every socket, also one that was still upgrading.

Runs a private cell and gateway next to the compose stack, because the scenario stops its gateway.
"""

from __future__ import annotations

import subprocess
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus
from websockets.frames import CloseCode
from websockets.sync.client import connect

from support.stack import IMAGES, ComposeStack, Stack
from support.wait import holds, until

pytestmark = pytest.mark.compose

PORT = 38210  # inside the compose e2e range 38200-38299
# How long after SIGTERM a socket may stay open: the gateway gives each close 2 s.
CLOSE_BOUND = 10


@dataclass(frozen=True)
class LoneStack:
    """One cell and one gateway on a network of their own."""

    prefix: str
    url: str

    @property
    def cell(self) -> str:
        return f"{self.prefix}-cell"

    @property
    def gateway(self) -> str:
        return f"{self.prefix}-gateway"


def _docker(*args: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, check=False
    )
    assert result.returncode == 0, f"docker {' '.join(args)}: {result.stderr}"
    return result


@pytest.fixture
def lone(stack: Stack) -> Iterator[LoneStack]:
    assert isinstance(stack, ComposeStack)
    lone = LoneStack(f"{stack.project}-shutdown-{uuid.uuid4().hex[:6]}", f"http://127.0.0.1:{PORT}")
    network = lone.prefix
    try:
        _docker("network", "create", network)
        _docker(
            "run", "--detach", "--name", lone.cell, "--network", network,
            "--network-alias", "cell", "--shm-size", "1g",
            "--env", "SUBFOLDER=/desktop/cell/", f"{IMAGES['cell']}:{stack.tag}",
        )  # fmt: skip
        _docker(
            "run", "--detach", "--name", lone.gateway, "--network", network,
            "--publish", f"127.0.0.1:{PORT}:8080", "--env", "CELLS=cell",
            f"{IMAGES['gateway']}:{stack.tag}",
        )  # fmt: skip
        # A cold cell boots in a few seconds; a loaded machine gets far more.
        until(lambda: _idle(lone.url), timeout=120, what="the lone cell to be idle")
        yield lone
    finally:
        subprocess.run(["docker", "rm", "--force", lone.gateway, lone.cell],
                       capture_output=True, check=False)  # fmt: skip
        subprocess.run(["docker", "network", "rm", network], capture_output=True, check=False)


def _idle(url: str) -> bool:
    try:
        cells = httpx.get(f"{url}/v1/cells", timeout=5).json()["cells"]
    except httpx.HTTPError:
        return False
    return [c["state"] for c in cells] == ["idle"]


@dataclass
class Dial:
    """One CDP socket opened in the background, and how it ended."""

    url: str
    opened_at: float | None = None
    ended_at: float | None = None
    close_frame: Any = None
    refused: Exception | None = None
    thread: threading.Thread = field(init=False)

    def __post_init__(self) -> None:
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        try:
            ws = connect(self.url, open_timeout=60)
        except (OSError, InvalidHandshake) as error:  # a refused upgrade is a fine outcome
            self.refused = error
            return
        with ws:
            self.opened_at = time.monotonic()
            try:
                while True:
                    ws.recv(timeout=90)
            except ConnectionClosed as closed:
                self.close_frame = closed.rcvd
            finally:
                self.ended_at = time.monotonic()


def test_shutdown_closes_late_sockets(lone: LoneStack) -> None:
    """A CDP socket that finishes its upgrade while the gateway shuts down is refused or closed
    with a close frame, never left open"""
    session = httpx.post(f"{lone.url}/v1/sessions", json={}, timeout=30).json()
    # A paused cell holds the gateway's handler in its upstream connect, before the socket is
    # registered with the gateway.
    _docker("pause", lone.cell)
    try:
        dial = Dial(session["cdpUrl"])
        holds(dial.thread.is_alive, duration=1, what="the dial waiting on the paused cell")
        _docker("kill", "--signal", "TERM", lone.gateway)
        terminated_at = time.monotonic()
        # The gateway handles SIGTERM at once: it stops listening and closes the sockets it has
        # registered. The probe through the published port cannot tell (Docker's port proxy
        # keeps accepting), so give it a second, well inside the gateway's 10 s upstream
        # handshake bound, while the dial must still be pending.
        holds(dial.thread.is_alive, duration=1, what="the dial during shutdown")
    finally:
        _docker("unpause", lone.cell)
    dial.thread.join(120)
    assert not dial.thread.is_alive()
    if dial.refused is not None:
        # Refused before the upgrade: the gateway must say it is shutting down.
        assert isinstance(dial.refused, InvalidStatus), dial.refused
        assert dial.refused.response.status_code == 503, dial.refused
        return
    assert dial.ended_at is not None
    lingered = dial.ended_at - terminated_at
    assert dial.close_frame is not None, f"no close frame; the socket died {lingered:.0f}s later"
    assert dial.close_frame.code == CloseCode.GOING_AWAY, dial.close_frame
    assert lingered <= CLOSE_BOUND, f"the socket stayed open {lingered:.0f}s after SIGTERM"
