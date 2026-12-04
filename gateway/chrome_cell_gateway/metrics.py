"""Prometheus metrics. Each app gets its own registry so tests can run several gateways."""

from __future__ import annotations

from collections import Counter as Tally
from collections.abc import Iterator

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram
from prometheus_client.core import GaugeMetricFamily, Metric
from prometheus_client.registry import Collector

from .models import CellState
from .store import CellStore


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.acquired = Counter(
            "chrome_cell_sessions_acquired",
            "Acquire attempts by outcome (ok or the error code).",
            ["pool", "result"],
            registry=self.registry,
        )
        self.released = Counter(
            "chrome_cell_sessions_released",
            "Sessions ended by this gateway, by reason (api, expired, disconnect).",
            ["pool", "reason"],
            registry=self.registry,
        )
        self.acquire_seconds = Histogram(
            "chrome_cell_acquire_seconds",
            "Time from acquire request to lease or failure, waiting included.",
            buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300),
            registry=self.registry,
        )
        self.cdp_connections = Gauge(
            "chrome_cell_cdp_connections",
            "Agent CDP WebSockets proxied by this gateway.",
            registry=self.registry,
        )

    def watch_cells(self, store: CellStore) -> None:
        self.registry.register(_CellCollector(store))


class _CellCollector(Collector):
    """Computes `chrome_cell_cells` at scrape time from the store's local view."""

    def __init__(self, store: CellStore) -> None:
        self._store = store

    def collect(self) -> Iterator[Metric]:
        family = GaugeMetricFamily(
            "chrome_cell_cells", "Cells by pool and state.", labels=["pool", "state"]
        )
        tally = Tally((cell.pool, cell.state) for cell in self._store.cells())
        for pool in sorted({pool for pool, _ in tally}):
            for state in CellState:
                family.add_metric([pool, state.value], tally[(pool, state)])
        yield family
