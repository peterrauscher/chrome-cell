"""Public URLs and the JSON shapes of cells and sessions."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from aiohttp import web
from yarl import URL

from ..errors import InvalidRequest
from ..models import Cell

_HOST = re.compile(r"^(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(:\d{1,5})?$")


@dataclass(frozen=True, slots=True)
class PublicBase:
    """Where clients reach this gateway, e.g. http://gw:8080 and ws://gw:8080."""

    http: URL
    ws: URL

    @classmethod
    def for_request(cls, request: web.Request, configured: URL | None) -> PublicBase:
        """PUBLIC_URL if set, else the forwarded or direct scheme and host of the request."""
        if configured is not None:
            http = configured
        else:
            proto = _first(request.headers.get("X-Forwarded-Proto")) or request.scheme
            host = _first(request.headers.get("X-Forwarded-Host")) or request.host
            if proto not in ("http", "https") or not _HOST.match(host):
                raise InvalidRequest("cannot derive a public URL from the request headers")
            http = URL(f"{proto}://{host}")
        ws = http.with_scheme("wss" if http.scheme == "https" else "ws")
        return cls(http=http, ws=ws)

    @property
    def secure(self) -> bool:
        return self.http.scheme == "https"

    @property
    def origin(self) -> str:
        """The gateway's own origin, as browsers send it in `Origin`."""
        return str(self.http.origin())

    def http_path(self, *segments: str) -> URL:
        return _join(self.http, segments)

    def ws_path(self, *segments: str) -> URL:
        return _join(self.ws, segments)


def _join(base: URL, segments: tuple[str, ...]) -> URL:
    url = base
    for segment in segments:
        url = url / segment
    return url


def _first(value: str | None) -> str:
    return value.split(",")[0].strip() if value else ""


def session_json(cell: Cell, base: PublicBase) -> dict[str, Any]:
    lease = cell.lease
    if lease is None:
        raise ValueError(f"cell {cell.name} holds no session")
    body = lease.to_json()
    return {
        "id": lease.id,
        "cell": cell.name,
        "pool": cell.pool,
        **{k: v for k, v in body.items() if k != "id"},
        "cdpUrl": str(base.ws_path("v1", "sessions", lease.id, "cdp")),
        "liveUrl": str(base.http_path("").with_query(session=lease.id)),
        "desktopUrl": str(base.http_path("desktop", cell.name, "")),
    }


def cell_json(cell: Cell, base: PublicBase) -> dict[str, Any]:
    return {
        "name": cell.name,
        "pool": cell.pool,
        "state": cell.state.value,
        "ready": cell.ready,
        "profile": cell.profile.value,
        "session": session_json(cell, base) if cell.session is not None else None,
    }
