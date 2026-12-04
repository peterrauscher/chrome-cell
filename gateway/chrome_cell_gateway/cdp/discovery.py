"""Chrome's DevTools HTTP endpoints, and rewriting their URLs to point at the gateway."""

from __future__ import annotations

from typing import Any

import aiohttp
from yarl import URL

from ..errors import UpstreamUnavailable
from ..models import Cell

# Chrome rejects DevTools HTTP and WebSocket requests whose Host is not an IP or localhost.
UPSTREAM_HEADERS = {"Host": "localhost"}
_TIMEOUT = aiohttp.ClientTimeout(total=10, sock_connect=5)


async def fetch_json(http: aiohttp.ClientSession, cell: Cell, path: str) -> Any:
    if not cell.cdp_address:
        raise UpstreamUnavailable(f"cell {cell.name} has no address yet")
    url = f"http://{cell.cdp_address}{path}"
    try:
        async with http.get(url, headers=UPSTREAM_HEADERS, timeout=_TIMEOUT) as resp:
            if resp.status != 200:
                raise UpstreamUnavailable(f"cell {cell.name} answered {path} with {resp.status}")
            return await resp.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
        raise UpstreamUnavailable(f"cell {cell.name} {path}: {type(exc).__name__}") from exc


async def browser_ws_url(http: aiohttp.ClientSession, cell: Cell) -> str:
    """The browser-level DevTools WebSocket of the cell, reachable from the gateway."""
    version = await fetch_json(http, cell, "/json/version")
    try:
        path = URL(version["webSocketDebuggerUrl"]).path
    except (KeyError, TypeError) as exc:
        raise UpstreamUnavailable(f"cell {cell.name} /json/version lacks a debugger URL") from exc
    return upstream_ws_url(cell, path)


def upstream_ws_url(cell: Cell, path: str) -> str:
    return f"ws://{cell.cdp_address}{path}"


async def connect_ws(http: aiohttp.ClientSession, url: str) -> aiohttp.ClientWebSocketResponse:
    try:
        return await http.ws_connect(
            url,
            headers=UPSTREAM_HEADERS,
            max_msg_size=0,
            timeout=aiohttp.ClientWSTimeout(ws_close=5),
        )
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise UpstreamUnavailable(f"CDP WebSocket {url}: {type(exc).__name__}") from exc


def rewrite_discovery(data: Any, session_ws: URL, session_http: URL) -> Any:
    """Point every DevTools URL in a /json response at the session's gateway endpoints.

    `session_ws`/`session_http` are the session's base, e.g. `ws://gw/v1/sessions/<id>`.
    """
    if isinstance(data, list):
        return [rewrite_discovery(item, session_ws, session_http) for item in data]
    if not isinstance(data, dict):
        return data
    out = dict(data)
    ws = out.get("webSocketDebuggerUrl")
    if isinstance(ws, str):
        out["webSocketDebuggerUrl"] = str(gateway_ws_url(ws, session_ws))
    frontend = out.get("devtoolsFrontendUrl")
    if isinstance(frontend, str):
        out["devtoolsFrontendUrl"] = _rewrite_frontend(frontend, session_ws, session_http)
    return out


def gateway_ws_url(chrome_url: str, session_ws: URL) -> URL:
    path = URL(chrome_url).path
    if path.startswith("/devtools/browser/"):
        return session_ws / "cdp"
    return session_ws.with_path(session_ws.path + path)


def _rewrite_frontend(frontend: str, session_ws: URL, session_http: URL) -> str:
    # The frontend takes its socket as `ws=host/path` (or `wss=`), without a scheme.
    url = URL(frontend)
    target = url.query.get("ws") or url.query.get("wss")
    if target is None:
        return frontend
    gateway = gateway_ws_url(f"ws://{target}", session_ws)
    key = "wss" if session_ws.scheme == "wss" else "ws"
    location = f"{gateway.authority}{gateway.path}"
    query = {k: v for k, v in url.query.items() if k not in ("ws", "wss")}
    query[key] = location
    if url.is_absolute():
        return str(url.with_query(query))
    # Chrome's bundled frontend (/devtools/inspector.html) is served through the gateway.
    return str(session_http.with_path(session_http.path + url.path).with_query(query))
