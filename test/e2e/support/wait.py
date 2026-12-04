"""Bounded polling: every wait in the suite has a deadline and says what it waited for."""

from __future__ import annotations

import time
from collections.abc import Callable


class WaitTimeout(AssertionError):
    pass


def until[T](
    probe: Callable[[], T | None],
    *,
    timeout: float,
    what: str,
    interval: float = 0.25,
) -> T:
    """Call `probe` until it returns something truthy; return that value.

    Raises WaitTimeout naming `what` and the last value seen when `timeout` elapses.
    """
    deadline = time.monotonic() + timeout
    last: T | None = None
    while True:
        last = probe()
        if last:
            return last
        if time.monotonic() >= deadline:
            raise WaitTimeout(f"timed out after {timeout:.0f}s waiting for {what}; last: {last!r}")
        time.sleep(interval)


def holds(
    probe: Callable[[], bool],
    *,
    duration: float,
    what: str,
    interval: float = 0.25,
) -> None:
    """Assert `probe` stays true for `duration` seconds (a negative wait: nothing may change)."""
    deadline = time.monotonic() + duration
    while time.monotonic() < deadline:
        assert probe(), f"{what} stopped holding"
        time.sleep(interval)
    assert probe(), f"{what} stopped holding"
