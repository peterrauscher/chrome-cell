"""Compose network isolation: a compromised cell cannot reach its neighbour."""

from __future__ import annotations

import subprocess

import pytest

from support.gateway import Gateway
from support.stack import ComposeStack, Stack

pytestmark = pytest.mark.compose


@pytest.fixture
def compose(stack: Stack) -> ComposeStack:
    assert isinstance(stack, ComposeStack)
    return stack


def _curl(compose: ComposeStack, service: str, url: str) -> subprocess.CompletedProcess[str]:
    """HTTP status of `url` as seen from inside `service` ("000" when unreachable)."""
    return compose.compose(
        "exec", "-T", service,
        "curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "5", url,
    )  # fmt: skip


def test_cells_cannot_reach_each_other(compose: ComposeStack, gw: Gateway) -> None:
    """Each cell shares a network only with the gateway, never with another cell"""
    for source, target in (("cell-0", "cell-1"), ("cell-1", "cell-0")):
        for port in (9223, 3000):
            result = _curl(compose, source, f"http://{target}:{port}/")
            assert result.returncode != 0, f"{source} reached {target}:{port}"
            assert result.stdout.strip() in ("", "000")
