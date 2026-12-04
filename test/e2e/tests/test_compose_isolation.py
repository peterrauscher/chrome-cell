"""Compose quickstart hardening: isolated cell networks, a loopback-only port, and no silent
open gateway."""

from __future__ import annotations

import subprocess
import uuid

import pytest

from support.gateway import Gateway
from support.stack import IMAGES, ComposeStack, Stack

pytestmark = pytest.mark.compose


@pytest.fixture
def compose(stack: Stack) -> ComposeStack:
    assert isinstance(stack, ComposeStack)
    return stack


def test_cells_cannot_reach_each_other(compose: ComposeStack, gw: Gateway) -> None:
    """Each cell shares a network only with the gateway, never with another cell"""
    for source, target in (("cell-0", "cell-1"), ("cell-1", "cell-0")):
        for port in (9223, 3000):
            seen = compose.curl_from_cell(source, f"http://{target}:{port}/")
            assert not seen.answered, f"{source} reached {target}:{port}: {seen}"


def test_gateway_port_is_loopback_only(compose: ComposeStack) -> None:
    """The gateway's published port binds 127.0.0.1 unless GATEWAY_BIND says otherwise"""
    published = compose.compose("port", "gateway", "8080")
    assert published.returncode == 0, published.stderr
    bindings = published.stdout.split()
    assert bindings, "the gateway publishes its port"
    assert all(b.startswith("127.0.0.1:") for b in bindings), bindings


def test_empty_token_is_a_startup_error(compose: ComposeStack) -> None:
    """A gateway started with GATEWAY_TOKEN set but empty exits non-zero and names the variable"""
    container = f"{compose.project}-empty-token-{uuid.uuid4().hex[:8]}"
    image = f"{IMAGES['gateway']}:{compose.tag}"
    try:
        # The gateway checks its settings before it serves anything, so it exits at once; the
        # timeout only guards against a gateway that would start serving instead.
        result = subprocess.run(
            ["docker", "run", "--name", container, "--env", "GATEWAY_TOKEN=",
             "--env", "CELLS=cell-0", image],
            capture_output=True, text=True, timeout=60, check=False,
        )  # fmt: skip
    finally:
        subprocess.run(["docker", "rm", "--force", container], capture_output=True, check=False)
    assert result.returncode != 0, "the gateway started with an empty token"
    assert "GATEWAY_TOKEN" in result.stdout + result.stderr, result
