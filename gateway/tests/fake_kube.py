"""An in-process Kubernetes API for pods: list, watch, get, merge-patch, delete.

It keeps the semantics the gateway relies on: a global resourceVersion, 409 on a stale
`metadata.resourceVersion` in a patch, uid/resourceVersion delete preconditions, graceful
deletion (deletionTimestamp first, removal on `finalize`), 410 for watches that start before
the compacted history, and selector-filtered watches that report a pod leaving the selector as
DELETED and re-entering it as ADDED. Faults can be injected per request.
"""

from __future__ import annotations

import asyncio
import copy
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestServer
from yarl import URL

from chrome_cell_gateway.models import LEASE_ANNOTATION, POOL_LABEL, PROFILE_LABEL

CELL_LABELS = {"app.kubernetes.io/name": "chrome-cell"}


def merge_patch(target: Any, patch: Any) -> Any:
    """RFC 7386."""
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    result = dict(target) if isinstance(target, dict) else {}
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = merge_patch(result.get(key), value)
    return result


def _status(code: int, reason: str, message: str) -> web.Response:
    body = {"kind": "Status", "apiVersion": "v1", "status": "Failure", "code": code}
    body |= {"reason": reason, "message": message}
    return web.json_response(body, status=code)


@dataclass
class Fault:
    """What happens to the next matching request.

    `commit`: apply the write before failing. `mode`: "500" answers 500, "truncate" sends half
    a body and drops the connection, "hold" waits for `gate` before answering normally.
    `after_delete`: runs with the pod name once a DELETE committed, before the answer.
    """

    method: str
    mode: str
    commit: bool = True
    gate: asyncio.Event | None = None
    after_delete: Callable[[str], Any] | None = None


class FakeKube:
    def __init__(self, namespace: str = "cells") -> None:
        self.namespace = namespace
        self.pods: dict[str, dict[str, Any]] = {}
        self.version = 100
        self.history: list[tuple[int, str, dict[str, Any]]] = []
        self.compacted = 0
        self.requests: list[tuple[str, str, Any]] = []
        self.faults: list[Fault] = []
        # Runs before a PATCH is applied: lets a test change the pod "concurrently".
        self.before_patch: Callable[[str], None] | None = None
        self.watch_open = asyncio.Event()
        self._watchers: set[asyncio.Task[Any]] = set()
        self._changed = asyncio.Condition()
        self._delivering = asyncio.Event()
        self._delivering.set()
        base = f"/api/v1/namespaces/{namespace}/pods"
        self.app = web.Application()
        self.app.router.add_get(base, self._list_or_watch)
        self.app.router.add_get(base + "/{name}", self._get)
        self.app.router.add_patch(base + "/{name}", self._patch)
        self.app.router.add_delete(base + "/{name}", self._delete)
        self.server = TestServer(self.app)

    @property
    def url(self) -> URL:
        return URL(str(self.server.make_url("/")))

    async def start(self) -> None:
        await self.server.start_server()

    async def close(self) -> None:
        await self.server.close()

    # Test controls

    def add_pod(
        self,
        name: str,
        *,
        pool: str = "pool",
        ready: bool = True,
        annotations: dict[str, str] | None = None,
        labels: dict[str, str] | None = None,
        pod_ip: str = "127.0.0.1",
        pod_ips: tuple[str, ...] = (),
        profile: str | None = "ephemeral",
        claim: str | None = None,
    ) -> dict[str, Any]:
        """A cell pod, as the operator makes them: profile label, and a PVC if `claim`."""
        profile_label = {} if profile is None else {PROFILE_LABEL: profile}
        volumes = [{"name": "profile", "persistentVolumeClaim": {"claimName": claim}}]
        pod = {
            "kind": "Pod",
            "apiVersion": "v1",
            "metadata": {
                "name": name,
                "namespace": self.namespace,
                "uid": str(uuid.uuid4()),
                "labels": {**CELL_LABELS, POOL_LABEL: pool, **profile_label, **(labels or {})},
                "annotations": dict(annotations or {}),
            },
            "spec": {"volumes": volumes if claim else []},
            "status": {
                "phase": "Running",
                "podIP": pod_ip,
                "podIPs": [{"ip": ip} for ip in (pod_ip, *pod_ips)],
                "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
            },
        }
        self._commit("ADDED", pod)
        return pod

    def mutate(self, name: str, patch: dict[str, Any]) -> None:
        """A write by someone else (kubelet, operator)."""
        self._commit("MODIFIED", merge_patch(self.pods[name], patch))

    def set_ready(self, name: str, ready: bool) -> None:
        condition = {"type": "Ready", "status": "True" if ready else "False"}
        self.mutate(name, {"status": {"conditions": [condition]}})

    def finalize(self, name: str) -> None:
        pod = self.pods.pop(name)
        self.version += 1
        pod = merge_patch(pod, {"metadata": {"resourceVersion": str(self.version)}})
        self._record("DELETED", pod)

    def recreate(self, name: str, **kwargs: Any) -> dict[str, Any]:
        """What the operator does after a release deleted the pod."""
        self.finalize(name)
        return self.add_pod(name, **kwargs)

    def lease_of(self, name: str) -> str | None:
        return self.pods[name]["metadata"].get("annotations", {}).get(LEASE_ANNOTATION)

    def lease_id(self, name: str) -> str | None:
        raw = self.lease_of(name)
        return json.loads(raw)["id"] if raw else None

    def terminating(self, name: str) -> bool:
        return "deletionTimestamp" in self.pods[name]["metadata"]

    def hold_watches(self) -> None:
        """Watches stay open but deliver nothing: a lagging replica."""
        self._delivering.clear()

    def release_watches(self) -> None:
        self._delivering.set()
        asyncio.get_running_loop().create_task(self._notify())

    def drop_watches(self) -> None:
        """Cut every watch connection; history stays, so clients can resume."""
        for task in list(self._watchers):
            task.cancel()

    async def expire_history(self) -> None:
        """Forget all history and drop every watch; resuming from an old version gets 410."""
        self.compacted = self.version
        self.drop_watches()

    def count(self, method: str, name: str = "") -> int:
        return sum(1 for m, n, _ in self.requests if m == method and n.startswith(name))

    # Internals

    def _commit(self, kind: str, pod: dict[str, Any]) -> dict[str, Any]:
        self.version += 1
        pod["metadata"]["resourceVersion"] = str(self.version)
        self.pods[pod["metadata"]["name"]] = pod
        self._record(kind, pod)
        return pod

    def _record(self, kind: str, pod: dict[str, Any]) -> None:
        self.history.append((self.version, kind, copy.deepcopy(pod)))
        asyncio.get_running_loop().create_task(self._notify())

    async def _notify(self) -> None:
        async with self._changed:
            self._changed.notify_all()

    @staticmethod
    def _selected(pod: dict[str, Any], selector: str) -> bool:
        labels = pod["metadata"].get("labels", {})
        return all(
            labels.get(k) == v for k, _, v in (term.partition("=") for term in selector.split(","))
        )

    def _members_at(self, version: int, selector: str) -> set[str]:
        members: set[str] = set()
        for v, kind, pod in self.history:
            if v > version:
                break
            name = pod["metadata"]["name"]
            if kind != "DELETED" and self._selected(pod, selector):
                members.add(name)
            else:
                members.discard(name)
        return members

    def _take_fault(self, method: str) -> Fault | None:
        for fault in self.faults:
            if fault.method == method:
                self.faults.remove(fault)
                return fault
        return None

    async def _answer(
        self, request: web.Request, fault: Fault | None, body: dict[str, Any]
    ) -> web.StreamResponse:
        if fault is None:
            return web.json_response(body)
        if fault.mode == "500":
            return _status(500, "InternalError", "etcd timed out")
        if fault.mode == "hold":
            assert fault.gate is not None
            await fault.gate.wait()
            return web.json_response(body)
        raw = json.dumps(body).encode()
        response = web.StreamResponse()
        response.content_type = "application/json"
        response.content_length = len(raw)
        await response.prepare(request)
        await response.write(raw[: len(raw) // 2])
        assert request.transport is not None
        request.transport.close()
        return response

    async def _list_or_watch(self, request: web.Request) -> web.StreamResponse:
        selector = request.query.get("labelSelector", "")
        if request.query.get("watch") in ("1", "true"):
            return await self._watch(request, selector)
        self.requests.append(("LIST", "", selector))
        items = [copy.deepcopy(p) for p in self.pods.values() if self._selected(p, selector)]
        body = {"kind": "PodList", "metadata": {"resourceVersion": str(self.version)}}
        return web.json_response(body | {"items": items})

    async def _watch(self, request: web.Request, selector: str) -> web.StreamResponse:
        since = int(request.query["resourceVersion"])
        self.requests.append(("WATCH", str(since), selector))
        response = web.StreamResponse()
        response.content_type = "application/json"
        await response.prepare(request)
        if since < self.compacted:
            error = {"kind": "Status", "code": 410, "reason": "Expired", "message": "too old"}
            await response.write(json.dumps({"type": "ERROR", "object": error}).encode() + b"\n")
            return response
        task = asyncio.current_task()
        assert task is not None
        self._watchers.add(task)
        self.watch_open.set()
        members = self._members_at(since, selector)
        timeout = float(request.query.get("timeoutSeconds", "60"))
        try:
            async with asyncio.timeout(timeout):
                while True:
                    await self._delivering.wait()
                    for version, kind, pod in self.history:
                        if version <= since:
                            continue
                        since = version
                        event = self._membership_event(kind, pod, selector, members)
                        if event is not None:
                            line = json.dumps({"type": event, "object": pod}) + "\n"
                            await response.write(line.encode())
                    async with self._changed:
                        if self.version == since or not self._delivering.is_set():
                            await self._changed.wait()
        except TimeoutError:
            pass
        finally:
            self._watchers.discard(task)
        return response

    def _membership_event(
        self, kind: str, pod: dict[str, Any], selector: str, members: set[str]
    ) -> str | None:
        """What a selector-filtered watch reports for one object change."""
        name = pod["metadata"]["name"]
        was = name in members
        now = kind != "DELETED" and self._selected(pod, selector)
        if now:
            members.add(name)
        else:
            members.discard(name)
        if was and now:
            return "ADDED" if kind == "ADDED" else "MODIFIED"
        if now:
            return "ADDED"
        return "DELETED" if was else None

    async def _get(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        self.requests.append(("GET", name, None))
        fault = self._take_fault("GET")
        pod = self.pods.get(name)
        if pod is None:
            return _status(404, "NotFound", f'pods "{name}" not found')
        return await self._answer(request, fault, copy.deepcopy(pod))

    async def _patch(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        if request.content_type != "application/merge-patch+json":
            return _status(415, "UnsupportedMediaType", request.content_type)
        patch = await request.json()
        self.requests.append(("PATCH", name, patch))
        if self.before_patch is not None:
            self.before_patch(name)
        fault = self._take_fault("PATCH")
        pod = self.pods.get(name)
        if pod is None:
            return _status(404, "NotFound", f'pods "{name}" not found')
        expected = patch.get("metadata", {}).get("resourceVersion")
        if expected is not None and expected != pod["metadata"]["resourceVersion"]:
            return _status(409, "Conflict", "the object has been modified")
        if fault is not None and not fault.commit:
            return await self._answer(request, fault, {})
        updated = self._commit("MODIFIED", merge_patch(pod, patch))
        return await self._answer(request, fault, copy.deepcopy(updated))

    async def _delete(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        options = await request.json() if request.body_exists else {}
        self.requests.append(("DELETE", name, options))
        fault = self._take_fault("DELETE")
        pod = self.pods.get(name)
        if pod is None:
            return _status(404, "NotFound", f'pods "{name}" not found')
        preconditions = options.get("preconditions") or {}
        meta = pod["metadata"]
        if preconditions.get("uid") not in (None, meta["uid"]):
            return _status(409, "Conflict", "Precondition failed: UID")
        if preconditions.get("resourceVersion") not in (None, meta["resourceVersion"]):
            return _status(409, "Conflict", "Precondition failed: ResourceVersion")
        if fault is not None and not fault.commit:
            return await self._answer(request, fault, {})
        if "deletionTimestamp" not in meta:
            pod = merge_patch(pod, {"metadata": {"deletionTimestamp": "2026-01-01T00:00:00Z"}})
            pod = self._commit("MODIFIED", pod)
        if fault is not None and fault.after_delete is not None:
            fault.after_delete(name)
        return await self._answer(request, fault, copy.deepcopy(pod))
