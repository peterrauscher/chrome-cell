"""Validation of client input into service requests."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import aiohttp
from aiohttp import web
from aiohttp.http_exceptions import HttpProcessingError

from ..config import Settings
from ..errors import InvalidRequest
from ..models import MAX_TTL_SECONDS, LockOwner
from ..sessions import AcquireRequest

_ACQUIRE_FIELDS = frozenset({"pool", "cell", "ttlSeconds", "wait", "holder", "lock", "metadata"})
_CONNECT_FIELDS = frozenset({"pool", "cell", "holder", "wait"})
_MAX_TEXT = 253
# Leases live in a pod annotation; all annotations together must stay under 256 KiB.
_MAX_METADATA_BYTES = 16 * 1024


async def json_body(request: web.Request) -> dict[str, Any]:
    """The request body as a JSON object; an empty body is `{}`."""
    if not request.body_exists:
        return {}
    if request.headers.get("Content-Encoding", "identity").lower() != "identity":
        # The server leaves request bodies compressed so the desktop proxy can pass them on.
        raise InvalidRequest("compressed request bodies are not supported")
    try:
        raw = await request.read()
    except (ConnectionError, aiohttp.ClientPayloadError, HttpProcessingError) as exc:
        raise InvalidRequest(f"could not read the body: {type(exc).__name__}") from None
    try:
        body = json.loads(raw)
    except ValueError:
        raise InvalidRequest("body is not valid JSON") from None
    if not isinstance(body, dict):
        raise InvalidRequest("body must be a JSON object")
    return body


def acquire_from_body(body: Mapping[str, Any], settings: Settings) -> AcquireRequest:
    _reject_unknown(body, _ACQUIRE_FIELDS)
    ttl = body.get("ttlSeconds", settings.default_ttl_seconds)
    if not _is_int(ttl) or not 0 <= ttl <= MAX_TTL_SECONDS:
        raise InvalidRequest(f"ttlSeconds must be an integer in [0, {MAX_TTL_SECONDS}]")
    lock = body.get("lock", LockOwner.AGENT.value)
    if lock not in (LockOwner.AGENT.value, LockOwner.HUMAN.value):
        raise InvalidRequest('lock must be "agent" or "human"')
    return AcquireRequest(
        pool=_optional_text(body, "pool"),
        cell=_optional_text(body, "cell"),
        ttl_seconds=ttl,
        wait_seconds=_wait(body.get("wait", 0), settings),
        holder=_optional_text(body, "holder") or "",
        lock=LockOwner(lock),
        metadata=_metadata(body.get("metadata")),
    )


def acquire_from_query(query: Mapping[str, str], settings: Settings) -> AcquireRequest:
    """`/v1/connect?pool=&cell=&holder=&wait=`; the lease lives as long as the socket."""
    fields = {k: v for k, v in query.items() if k != "token"}
    _reject_unknown(fields, _CONNECT_FIELDS)
    raw_wait = fields.get("wait")
    try:
        wait = settings.connect_wait_seconds if raw_wait is None else float(raw_wait)
    except ValueError:
        raise InvalidRequest("wait must be a number of seconds") from None
    return AcquireRequest(
        pool=_optional_text(fields, "pool"),
        cell=_optional_text(fields, "cell"),
        ttl_seconds=settings.default_ttl_seconds,
        wait_seconds=_wait(wait, settings),
        holder=_optional_text(fields, "holder") or "",
    )


def lock_holder(body: Mapping[str, Any]) -> str:
    _reject_unknown(body, frozenset({"holder"}))
    return _optional_text(body, "holder") or ""


def _reject_unknown(fields: Mapping[str, Any], allowed: frozenset[str]) -> None:
    unknown = sorted(set(fields) - allowed)
    if unknown:
        raise InvalidRequest(f"unknown field(s): {', '.join(unknown)}")


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _wait(value: object, settings: Settings) -> float:
    if not isinstance(value, int | float) or isinstance(value, bool) or not value >= 0:
        raise InvalidRequest("wait must be a non-negative number of seconds")
    return float(min(value, settings.max_wait_seconds))


def _optional_text(fields: Mapping[str, Any], name: str) -> str | None:
    value = fields.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > _MAX_TEXT:
        raise InvalidRequest(f"{name} must be a non-empty string of at most {_MAX_TEXT} chars")
    return value


def _metadata(value: object) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        raise InvalidRequest("metadata must be an object of string values")
    if len(json.dumps(value)) > _MAX_METADATA_BYTES:
        raise InvalidRequest(f"metadata must serialize to at most {_MAX_METADATA_BYTES} bytes")
    return value
