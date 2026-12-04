"""The handful of Kubernetes pod calls the gateway needs, over plain REST."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiohttp
from yarl import URL

from ..errors import StoreUnavailable
from ..models import is_dns_label
from .base import CellGone, Conflict
from .selector import LabelSelector

log = logging.getLogger(__name__)

_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=15, sock_connect=5)
_MERGE_PATCH = "application/merge-patch+json"


class ResourceExpired(Exception):
    """410 Gone: the requested resourceVersion is too old to watch from. Relist."""


class ApiError(StoreUnavailable):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"kubernetes API returned {status}: {message}")


class TokenSource:
    """Projected service-account tokens rotate on disk; re-read them like client-go does."""

    def __init__(self, path: Path, max_age: float = 60.0) -> None:
        self._path = path
        self._max_age = max_age
        self._token = ""
        self._read_at = float("-inf")

    def token(self) -> str:
        if time.monotonic() - self._read_at > self._max_age:
            self._token = self._path.read_text().strip()
            self._read_at = time.monotonic()
        return self._token

    def invalidate(self) -> None:
        self._read_at = float("-inf")


class KubeApi:
    def __init__(
        self,
        http: aiohttp.ClientSession,
        base_url: URL,
        namespace: str,
        token: TokenSource | None,
    ) -> None:
        self._http = http
        self._pods = base_url / "api/v1/namespaces" / namespace / "pods"
        self._token = token

    async def close(self) -> None:
        """KubeApi owns its client session, which trusts the cluster CA."""
        await self._http.close()

    async def list_pods(self, selector: LabelSelector) -> tuple[list[dict[str, Any]], str]:
        body = await self._json("GET", self._pods, params={"labelSelector": str(selector)})
        return body.get("items") or [], body["metadata"]["resourceVersion"]

    async def get_pod(self, name: str) -> dict[str, Any] | None:
        try:
            return await self._json("GET", self._pod(name))
        except CellGone:
            return None

    async def patch_pod(self, name: str, patch: dict[str, Any]) -> dict[str, Any]:
        """Raises Conflict when `patch` carries a stale metadata.resourceVersion."""
        return await self._json(
            "PATCH",
            self._pod(name),
            data=json.dumps(patch),
            headers={"Content-Type": _MERGE_PATCH},
        )

    async def delete_pod(self, name: str, uid: str, resource_version: str) -> dict[str, Any]:
        """Raises Conflict when the pod is no longer the one the caller decided on."""
        options = {
            "kind": "DeleteOptions",
            "apiVersion": "v1",
            "preconditions": {"uid": uid, "resourceVersion": resource_version},
        }
        return await self._json(
            "DELETE",
            self._pod(name),
            data=json.dumps(options),
            headers={"Content-Type": "application/json"},
        )

    async def watch_pods(
        self, selector: LabelSelector, resource_version: str, timeout_seconds: int
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield watch events until the server ends the watch.

        Raises ResourceExpired when the server reports 410, as a status or an ERROR event.
        """
        params = {
            "watch": "1",
            "labelSelector": str(selector),
            "resourceVersion": resource_version,
            "allowWatchBookmarks": "true",
            "timeoutSeconds": str(timeout_seconds),
        }
        # The server closes the stream after timeoutSeconds; the margin catches dead peers.
        timeout = aiohttp.ClientTimeout(total=timeout_seconds + 30, sock_connect=5)
        async with self._request("GET", self._pods, params=params, timeout=timeout) as resp:
            if resp.status == 410:
                raise ResourceExpired(await resp.text())
            await _raise_for_status(resp)
            async for event in _json_lines(resp.content):
                if event.get("type") == "ERROR":
                    status = event.get("object") or {}
                    if status.get("code") == 410:
                        raise ResourceExpired(status.get("message", ""))
                    raise ApiError(status.get("code", 500), status.get("message", "watch error"))
                yield event

    def _pod(self, name: str) -> URL:
        # A name that is not one DNS label could address another API path once joined.
        if not is_dns_label(name):
            raise CellGone(f"{name!r} is not a valid pod name")
        return self._pods / name

    async def _json(self, method: str, url: URL, **kwargs: Any) -> dict[str, Any]:
        async with self._request(method, url, timeout=_REQUEST_TIMEOUT, **kwargs) as resp:
            await _raise_for_status(resp)
            return await resp.json()

    @asynccontextmanager
    async def _request(
        self, method: str, url: URL, *, headers: dict[str, str] | None = None, **kwargs: Any
    ) -> AsyncIterator[aiohttp.ClientResponse]:
        try:
            resp = await self._send(method, url, headers or {}, kwargs)
            if resp.status == 401 and self._token is not None:
                # The token rotated on disk before our cached copy expired.
                resp.release()
                self._token.invalidate()
                resp = await self._send(method, url, headers or {}, kwargs)
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise ApiError(0, f"{type(exc).__name__}: {exc}") from exc
        except OSError as exc:  # unreadable token file
            raise ApiError(0, str(exc)) from exc
        try:
            yield resp
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            # The body failed after the headers arrived: truncated, timed out or not JSON.
            raise ApiError(resp.status, f"reading the response: {type(exc).__name__}") from exc
        finally:
            resp.release()

    async def _send(
        self, method: str, url: URL, headers: dict[str, str], kwargs: dict[str, Any]
    ) -> aiohttp.ClientResponse:
        if self._token is not None:
            headers = {**headers, "Authorization": f"Bearer {self._token.token()}"}
        return await self._http.request(method, url, headers=headers, **kwargs)


async def _raise_for_status(resp: aiohttp.ClientResponse) -> None:
    if resp.status < 400:
        return
    try:
        message = (await resp.json()).get("message", "")
    except (aiohttp.ContentTypeError, ValueError):
        message = await resp.text()
    if resp.status == 409:
        raise Conflict(message)
    if resp.status == 404:
        raise CellGone(message)
    raise ApiError(resp.status, message)


async def _json_lines(stream: aiohttp.StreamReader) -> AsyncIterator[dict[str, Any]]:
    # StreamReader.readline caps line length; pod objects with managedFields can exceed it.
    buf = bytearray()
    async for chunk in stream.iter_any():
        buf += chunk
        start = 0
        while (end := buf.find(b"\n", start)) >= 0:
            if end > start:
                yield json.loads(buf[start:end])
            start = end + 1
        del buf[:start]
    if buf.strip():
        yield json.loads(buf)
