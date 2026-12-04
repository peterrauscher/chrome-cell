"""Kubernetes mode: cells are pods; the lease lives in a pod annotation.

A reflector (list, then watch from the list's resourceVersion) keeps the local view current.
Lease writes are JSON merge patches carrying the observed resourceVersion; a release deletes the
pod with uid and resourceVersion preconditions. The API server therefore rejects any write
decided on stale data with 409, whichever gateway replica made it, and a released pod's death
cuts every socket any replica still holds to it.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import random
from typing import Any

from ..models import (
    LEASE_ANNOTATION,
    LEASED_LABEL,
    POOL_LABEL,
    PROFILE_LABEL,
    Cell,
    IPAddress,
    Lease,
    Profile,
    cell_of_session,
    parse_ip,
)
from .base import CellStore, SocketCloser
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
        # Full jitter keeps N gateway replicas from retrying in lockstep.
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
        # Where a watch resumes; advanced as each event is applied, None means relist.
        self._cursor: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._peers: tuple[int, frozenset[IPAddress]] = (-1, frozenset())

    async def start(self) -> None:
        self._task = asyncio.create_task(self._reflect(), name="pod-reflector")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        await self._api.close()

    def peer_addresses(self) -> frozenset[IPAddress]:
        generation, peers = self._peers
        if generation != self.generation:
            peers = frozenset().union(*(cell.addresses for cell in self._cells.values()))
            self._peers = (self.generation, peers)
        return peers

    async def fetch(self, name: str) -> Cell | None:
        pod = await self._api.get_pod(name)
        if pod is None or not self._selector.matches(pod["metadata"].get("labels") or {}):
            return None
        cell = self._to_cell(pod)
        self._put(cell)
        return cell

    async def update_lease(self, cell: Cell, lease: Lease) -> Cell:
        patch = {
            "metadata": {
                "resourceVersion": cell.version,
                "labels": {LEASED_LABEL: "true"},
                "annotations": {LEASE_ANNOTATION: lease.to_annotation()},
            }
        }
        updated = self._to_cell(await self._api.patch_pod(cell.name, patch))
        self._put(updated)
        return updated

    async def end_lease(self, cell: Cell, close_sockets: SocketCloser) -> None:
        # Local sockets first; the pod's death then fences every other replica's sockets.
        # The operator creates a fresh pod, which gets the profile back from its PVC if any.
        await close_sockets()
        result = await self._api.delete_pod(cell.name, cell.uid, cell.version)
        if result.get("kind") == "Pod":
            self._put(self._to_cell(result))

    async def _reflect(self) -> None:
        while True:
            try:
                if self._cursor is None:
                    await self._relist()
                await self._watch()
            except asyncio.CancelledError:
                raise
            except ResourceExpired:
                log.info("pod watch expired, relisting")
                self._cursor = None
            except Exception as exc:
                log.warning(
                    "pod reflector failed, retrying",
                    extra={"fields": {"error": f"{type(exc).__name__}: {exc}"}},
                )
                await self._backoff.sleep()

    async def _relist(self) -> None:
        pods, version = await self._api.list_pods(self._selector)
        self._replace_all(map(self._to_cell, pods), version)
        self._cursor = version
        self._backoff.reset()
        log.info("pods listed", extra={"fields": {"cells": len(pods), "resourceVersion": version}})

    async def _watch(self) -> None:
        """Apply events until the server ends the watch, advancing the cursor as they apply."""
        if self._cursor is None:
            return
        timeout = random.randint(*self._watch_timeout)  # noqa: S311
        events = 0
        async for event in self._api.watch_pods(self._selector, self._cursor, timeout):
            kind = event.get("type")
            pod = event["object"]
            meta = pod["metadata"]
            if kind in ("ADDED", "MODIFIED"):
                self._put(self._to_cell(pod))
            elif kind == "DELETED":
                # Also sent when a pod stops matching the selector.
                self._remove(meta["name"], meta["resourceVersion"])
            # BOOKMARK only advances the cursor.
            self._cursor = meta["resourceVersion"]
            events += 1
        if events:
            self._backoff.reset()
        else:
            # Guards against a proxy that ends every watch at once.
            await self._backoff.sleep()

    def _to_cell(self, pod: dict[str, Any]) -> Cell:
        meta = pod["metadata"]
        annotations = meta.get("annotations") or {}
        labels = meta.get("labels") or {}
        status = pod.get("status") or {}
        name = meta["name"]
        ip = status.get("podIP") or ""
        host = f"[{ip}]" if ip and ipaddress.ip_address(ip).version == 6 else ip
        raw_lease = annotations.get(LEASE_ANNOTATION)
        # Dual-stack pods list every address in podIPs; podIP is the first of them.
        listed = [entry.get("ip") or "" for entry in status.get("podIPs") or ()]
        addresses = frozenset(
            address for text in (*listed, ip) if text and (address := parse_ip(text)) is not None
        )
        return Cell(
            name=name,
            pool=labels.get(POOL_LABEL, ""),
            cdp_address=f"{host}:{self._cdp_port}" if host else "",
            vnc_address=f"{host}:{self._vnc_port}" if host else "",
            ready=bool(ip) and status.get("phase") == "Running" and _condition_true(status),
            terminating=meta.get("deletionTimestamp") is not None,
            stopped=status.get("phase") in ("Failed", "Succeeded"),
            profile=_profile(labels.get(PROFILE_LABEL), pod.get("spec") or {}),
            leased=raw_lease is not None,
            lease=None if raw_lease is None else _parse_lease(name, raw_lease),
            uid=meta["uid"],
            version=meta["resourceVersion"],
            addresses=addresses,
        )


def _profile(label: str | None, spec: dict[str, Any]) -> Profile:
    """Ephemeral must be proven: the label says so and the pod mounts no claim.

    A mounted PersistentVolumeClaim is where a profile lives, whatever the label says. A missing
    or unknown label counts as persistent, so an unscoped acquire never lands on someone's
    logins by mistake (an older pod, a removed label).
    """
    claims = any("persistentVolumeClaim" in volume for volume in spec.get("volumes") or ())
    if label == Profile.EPHEMERAL and not claims:
        return Profile.EPHEMERAL
    return Profile.PERSISTENT


def _condition_true(status: dict[str, Any]) -> bool:
    return any(
        c.get("type") == "Ready" and c.get("status") == "True"
        for c in status.get("conditions") or ()
    )


def _parse_lease(cell: str, raw: str) -> Lease | None:
    """None for an annotation this gateway cannot use; the reaper releases the cell."""
    try:
        lease = Lease.from_annotation(raw)
    except ValueError:
        return None
    return lease if cell_of_session(lease.id) == cell else None
