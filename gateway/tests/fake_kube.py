"""An in-process Kubernetes API for pods: list, watch, get, merge-patch, delete.

It keeps the semantics the gateway relies on: a global resourceVersion, 409 on a stale
`metadata.resourceVersion` in a patch, uid/resourceVersion delete preconditions, graceful
deletion (deletionTimestamp first, removal on `finalize`), and 410 for watches that start
before the compacted history.
"""

from __future__ import annotations

import asyncio
import copy
import json
import uuid
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestServer
from yarl import URL

from chrome_cell_gateway.models import ON_RELEASE_ANNOTATION, POOL_LABEL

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


class FakeKube:
    def __init__(self, namespace: str = "cells") -> None:
        self.namespace = namespace
        self.pods: dict[str, dict[str, Any]] = {}
        self.version = 100
        self.history: list[tuple[int, str, dict[str, Any]]] = []
        self.compacted = 0
        self.requests: list[tuple[str, str, Any]] = []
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
        on_release: str = "retain",
        annotations: dict[str, str] | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        pod = {
            "kind": "Pod",
            "apiVersion": "v1",
            "metadata": {
                "name": name,
                "namespace": self.namespace,
                "uid": str(uuid.uuid4()),
                "labels": {**CELL_LABELS, POOL_LABEL: pool, **(labels or {})},
                "annotations": {ON_RELEASE_ANNOTATION: on_release, **(annotations or {})},
            },
            "status": {
                "phase": "Running",
                "podIP": "127.0.0.1",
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

    def lease_of(self, name: str) -> str | None:
        return (
            self.pods[name]["metadata"]
            .get("annotations", {})
            .get("chrome-cell.peterrauscher.dev/lease")
        )

    def hold_watches(self) -> None:
        """Watches stay open but deliver nothing: a lagging replica."""
        self._delivering.clear()

    def release_watches(self) -> None:
        self._delivering.set()
        asyncio.get_running_loop().create_task(self._notify())

    async def expire_history(self) -> None:
        """Forget all history and drop every watch; resuming from an old version gets 410."""
        self.compacted = self.version
        for task in list(self._watchers):
            task.cancel()

    def count(self, method: str, kind: str = "") -> int:
        return sum(1 for m, k, _ in self.requests if m == method and k.startswith(kind))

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

    async def _list_or_watch(self, request: web.Request) -> web.StreamResponse:
        selector = request.query.get("labelSelector", "")
        if request.query.get("watch") in ("1", "true"):
            return await self._watch(request, selector)
        self.requests.append(("LIST", "", selector))
        items = [copy.deepcopy(p) for p in self.pods.values() if self._selected(p, selector)]
        return web.json_response(
            {
                "kind": "PodList",
                "metadata": {"resourceVersion": str(self.version)},
                "items": items,
            }
        )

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
        timeout = float(request.query.get("timeoutSeconds", "60"))
        try:
            async with asyncio.timeout(timeout):
                while True:
                    await self._delivering.wait()
                    for version, kind, pod in self.history:
                        if version > since and self._selected(pod, selector):
                            line = json.dumps({"type": kind, "object": pod}) + "\n"
                            await response.write(line.encode())
                        since = max(since, version)
                    async with self._changed:
                        if self.version == since or not self._delivering.is_set():
                            await self._changed.wait()
        except TimeoutError:
            pass
        finally:
            self._watchers.discard(task)
        return response

    async def _get(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        self.requests.append(("GET", name, None))
        pod = self.pods.get(name)
        if pod is None:
            return _status(404, "NotFound", f'pods "{name}" not found')
        return web.json_response(pod)

    async def _patch(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        if request.content_type != "application/merge-patch+json":
            return _status(415, "UnsupportedMediaType", request.content_type)
        patch = await request.json()
        self.requests.append(("PATCH", name, patch))
        pod = self.pods.get(name)
        if pod is None:
            return _status(404, "NotFound", f'pods "{name}" not found')
        expected = patch.get("metadata", {}).get("resourceVersion")
        if expected is not None and expected != pod["metadata"]["resourceVersion"]:
            return _status(409, "Conflict", "the object has been modified")
        updated = merge_patch(pod, patch)
        return web.json_response(self._commit("MODIFIED", updated))

    async def _delete(self, request: web.Request) -> web.Response:
        name = request.match_info["name"]
        options = await request.json() if request.body_exists else {}
        self.requests.append(("DELETE", name, options))
        pod = self.pods.get(name)
        if pod is None:
            return _status(404, "NotFound", f'pods "{name}" not found')
        preconditions = options.get("preconditions") or {}
        meta = pod["metadata"]
        if preconditions.get("uid") not in (None, meta["uid"]):
            return _status(409, "Conflict", "Precondition failed: UID")
        if preconditions.get("resourceVersion") not in (None, meta["resourceVersion"]):
            return _status(409, "Conflict", "Precondition failed: ResourceVersion")
        if "deletionTimestamp" not in meta:
            pod = merge_patch(pod, {"metadata": {"deletionTimestamp": "2026-01-01T00:00:00Z"}})
            pod = self._commit("MODIFIED", pod)
        return web.json_response(pod)
