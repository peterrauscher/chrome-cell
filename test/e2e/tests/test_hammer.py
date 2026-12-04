"""Many agents racing for few cells."""

from __future__ import annotations

import itertools
import statistics
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx

from support.gateway import Gateway
from support.stack import Stack

# (parallel burst size, churn workers, leases per worker). Every release recycles a cell (a browser
# restart in compose, a new pod in Kubernetes), so Kubernetes churns less.
LOAD = {"compose": (24, 8, 6), "k8s": (16, 4, 3)}
# Nothing promises a waiting acquire the next free cell, so one worker can lose several handoffs
# in a row; give it far more than one recycle time, within the gateway's 300 s cap.
CHURN_WAIT = 240


class Timed:
    """Acquires through `gw`, recording how long each took."""

    def __init__(self, gw: Gateway) -> None:
        self.gw = gw
        self.answered: list[float] = []  # every wait=0 acquire, granted or refused
        self.granted: list[float] = []  # wait=0 acquires that got a cell
        self.to_lease: list[float] = []  # churn: first request until holding a cell
        self.lock = threading.Lock()

    def acquire(self, **body: Any) -> httpx.Response:
        began = time.monotonic()
        response = self.gw.try_acquire(**body)
        elapsed = time.monotonic() - began
        if not body.get("wait"):
            with self.lock:
                self.answered.append(elapsed)
                if response.status_code == 201:
                    self.granted.append(elapsed)
        return response


def test_concurrency_hammer(stack: Stack, gw: Gateway, idle_timeout: float, measure) -> None:
    """Parallel acquires never double-lease, and every concurrent success is a distinct cell"""
    burst, workers, per_worker = LOAD[stack.target]
    timed = Timed(gw)

    _burst(timed, burst, stack.pool_size)
    gw.wait_idle(stack.pool_size, idle_timeout)
    intervals = _churn(timed, workers, per_worker, CHURN_WAIT)

    ids = [i for spans in intervals.values() for _, _, i in spans]
    assert len(ids) == workers * per_worker
    assert len(set(ids)) == len(ids), "lease ids are unique"
    for cell, spans in intervals.items():
        spans.sort()
        for (_, end, first), (begin, _, second) in itertools.pairwise(spans):
            assert begin >= end, f"{cell} was leased to {first} and {second} at the same time"

    detail = {"workers": workers, "cells": stack.pool_size}
    for metric, samples, unit in (
        ("acquire_answer", timed.answered, "ms"),
        ("acquire_granted", timed.granted, "ms"),
        ("churn_time_to_lease", timed.to_lease, "s"),
    ):
        scale = 1000 if unit == "ms" else 1
        p50, p95 = _percentiles(samples)
        measure(f"{metric}_p50", p50 * scale, unit, samples=len(samples), **detail)
        measure(f"{metric}_p95", p95 * scale, unit, samples=len(samples), **detail)


def _burst(timed: Timed, size: int, pool_size: int) -> None:
    """Everyone asks at once: exactly the pool's cells are handed out, once each."""
    start = threading.Barrier(size)

    def ask(_: int) -> httpx.Response:
        start.wait(timeout=30)
        return timed.acquire(holder="burst")

    with ThreadPoolExecutor(size) as pool:
        responses = list(pool.map(ask, range(size)))
    won = [r.json() for r in responses if r.status_code == 201]
    lost = [r for r in responses if r.status_code != 201]
    assert len(won) == pool_size
    assert len({s["cell"] for s in won}) == len(won)
    assert all(r.status_code == 503 and r.json()["error"]["code"] == "no_capacity" for r in lost), [
        r.text for r in lost
    ]
    for session in won:
        timed.gw.release(session["id"])


def _churn(
    timed: Timed, workers: int, per_worker: int, wait: float
) -> dict[str, list[tuple[float, float, str]]]:
    """Workers lease, use and release in a loop; returns each cell's observed lease intervals.

    An observed interval lies inside the server-side lease, so a cell's intervals never overlap
    unless the gateway handed it out twice.
    """
    gw = timed.gw
    intervals: dict[str, list[tuple[float, float, str]]] = defaultdict(list)

    def work(worker: int) -> None:
        holder = f"hammer-{worker}"
        for _ in range(per_worker):
            began = time.monotonic()
            response = timed.acquire(holder=holder)
            if response.status_code != 201:
                assert response.json()["error"]["code"] == "no_capacity", response.text
                # Let the gateway wait for the next free cell instead of spinning.
                response = timed.acquire(holder=holder, wait=wait)
                assert response.status_code == 201, response.text
            session = response.json()
            leased_at = time.monotonic()
            current = gw.session(session["id"])
            assert current is not None
            assert current["cell"] == session["cell"]
            released_at = time.monotonic()
            gw.release(session["id"])
            with timed.lock:
                timed.to_lease.append(leased_at - began)
                intervals[session["cell"]].append((leased_at, released_at, session["id"]))

    with ThreadPoolExecutor(workers) as pool:
        for future in [pool.submit(work, w) for w in range(workers)]:
            future.result()
    return intervals


def _percentiles(samples: list[float]) -> tuple[float, float]:
    if len(samples) < 2:
        return samples[0], samples[0]
    return statistics.median(samples), statistics.quantiles(samples, n=20, method="inclusive")[-1]
