"""Kubernetes mode: cells are pods; the lease lives in a pod annotation.

A reflector (list, then watch from the list's resourceVersion) keeps the local view current.
Writes are JSON merge patches carrying the observed resourceVersion, so the API server rejects
any write decided on stale data with 409, whichever gateway replica made it.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import random
from typing import Any

from ..models import (
    DRAINING_ANNOTATION,
    LEASE_ANNOTATION,
    ON_RELEASE_ANNOTATION,
    POOL_LABEL,
    Cell,
    Lease,
    OnRelease,
    cell_of_session,
)
from .base import CellStore
from .kube_api import KubeApi, ResourceExpired
from .selector import LabelSelector

log = logging.getLogger(__name__)


class Backoff:
    def __init__(self, initial: float = 0.5, maximum: float = 30.0) -> None:
        self._initial = initial
        self._maximum = maximum
        self._next = initial

    def reset(self) -> None:
        self._next = self._initial

    async def sleep(self) -> None:
        # Full jitter keeps N gateway replicas from reconnecting in lockstep.
        await asyncio.sleep(random.uniform(0, self._next))  # noqa: S311
        self._next = min(self._next * 2, self._maximum)


class KubernetesCellStore(CellStore):
    def __init__(
        self,
        api: KubeApi,
        selector: LabelSelector,
        *,
        cdp_port: int,
        vnc_port: int,
        watch_timeout: tuple[int, int] = (240, 360),
        backoff: Backoff | None = None,
    ) -> None:
        super().__init__()
        self._api = api
        self._selector = selector
        self._cdp_port = cdp_port
        self._vnc_port = vnc_port
        self._watch_timeout = watch_timeout
        self._backoff = backoff or Backoff()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._reflect(), name="pod-reflector")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        await self._api.close()

    async def fetch(self, name: str) -> Cell | None:
        pod = await self._api.get_pod(name)
        if pod is None or not self._selector.matches(pod["metadata"].get("labels") or {}):
            return None
        cell = self._to_cell(pod)
        self._put(cell)
        return cell

    async def update_lease(self, cell: Cell, lease: Lease | None) -> Cell:
        patch = {
            "metadata": {
                "resourceVersion": cell.version,
                "annotations": {LEASE_ANNOTATION: lease.to_annotation() if lease else None},
            }
        }
        updated = self._to_cell(await self._api.patch_pod(cell.name, patch))
        self._put(updated)
        return updated

    async def end_lease(self, cell: Cell) -> None:
        if cell.on_release is OnRelease.RETAIN:
            await self.update_lease(cell, None)
            return
        # The StatefulSet recreates the pod with a clean profile. The lease annotation stays
        # on the terminating pod, which keeps the operator from counting it as idle.
        result = await self._api.delete_pod(cell.name, cell.uid, cell.version)
        if result.get("kind") == "Pod":
            self._put(self._to_cell(result))

    async def _reflect(self) -> None:
        version: str | None = None
        while True:
            try:
                if version is None:
                    version = await self._relist()
                version = await self._watch(version)
            except asyncio.CancelledError:
                raise
            except ResourceExpired:
                log.info("pod watch expired, relisting")
                version = None
            except Exception as exc:
                log.warning(
                    "pod reflector failed, retrying",
                    extra={"fields": {"error": f"{type(exc).__name__}: {exc}"}},
                )
                await self._backoff.sleep()

    async def _relist(self) -> str:
        pods, version = await self._api.list_pods(self._selector)
        self._replace_all({cell.name: cell for cell in map(self._to_cell, pods)})
        self._backoff.reset()
        log.info("pods listed", extra={"fields": {"cells": len(pods), "resourceVersion": version}})
        return version

    async def _watch(self, version: str) -> str:
        """Apply events until the server ends the watch; return the version to resume from."""
        timeout = random.randint(*self._watch_timeout)  # noqa: S311
        events = 0
        async for event in self._api.watch_pods(self._selector, version, timeout):
            events += 1
            kind = event.get("type")
            pod = event["object"]
            version = pod["metadata"]["resourceVersion"]
            if kind in ("ADDED", "MODIFIED"):
                self._put(self._to_cell(pod))
            elif kind == "DELETED":
                self._remove(pod["metadata"]["name"], pod["metadata"]["uid"])
            # BOOKMARK only advances the version.
        if events:
            self._backoff.reset()
        else:
            # Guards against a proxy that ends every watch at once.
            await self._backoff.sleep()
        return version

    def _to_cell(self, pod: dict[str, Any]) -> Cell:
        meta = pod["metadata"]
        annotations = meta.get("annotations") or {}
        status = pod.get("status") or {}
        name = meta["name"]
        ip = status.get("podIP") or ""
        host = f"[{ip}]" if ip and ipaddress.ip_address(ip).version == 6 else ip
        raw_lease = annotations.get(LEASE_ANNOTATION)
        try:
            on_release = OnRelease(annotations.get(ON_RELEASE_ANNOTATION, OnRelease.RETAIN))
        except ValueError:
            on_release = OnRelease.RETAIN
        return Cell(
            name=name,
            pool=(meta.get("labels") or {}).get(POOL_LABEL, ""),
            cdp_address=f"{host}:{self._cdp_port}" if host else "",
            vnc_address=f"{host}:{self._vnc_port}" if host else "",
            ready=bool(ip) and status.get("phase") == "Running" and _condition_true(status),
            terminating=meta.get("deletionTimestamp") is not None,
            draining=annotations.get(DRAINING_ANNOTATION) == "true",
            on_release=on_release,
            leased=raw_lease is not None,
            lease=None if raw_lease is None else _parse_lease(name, raw_lease),
            uid=meta["uid"],
            version=meta["resourceVersion"],
        )


def _condition_true(status: dict[str, Any]) -> bool:
    return any(
        c.get("type") == "Ready" and c.get("status") == "True"
        for c in status.get("conditions") or ()
    )


def _parse_lease(cell: str, raw: str) -> Lease | None:
    """None for an annotation this gateway cannot use; the reaper clears it."""
    try:
        lease = Lease.from_annotation(raw)
    except ValueError:
        return None
    return lease if cell_of_session(lease.id) == cell else None
