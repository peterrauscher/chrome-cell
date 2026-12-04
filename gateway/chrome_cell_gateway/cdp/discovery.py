"""Chrome's DevTools HTTP endpoints, and rewriting their URLs to point at the gateway."""

from __future__ import annotations

import asyncio
from typing import Any

import aiohttp
from yarl import URL

from ..errors import UpstreamUnavailable
from ..models import Cell

# Chrome rejects DevTools HTTP and WebSocket requests whose Host is not an IP or localhost.
UPSTREAM_HEADERS = {"Host": "localhost"}
_TIMEOUT = aiohttp.ClientTimeout(total=10, sock_connect=5)
_HANDSHAKE_SECONDS = 10
# Pings every 30 s; a peer that misses the pong for half of that is treated as gone.
HEARTBEAT_SECONDS = 30.0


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
    return upstream_ws_url(cell, browser_path(await fetch_json(http, cell, "/json/version")))


def browser_path(version: Any) -> str:
    """`/devtools/browser/<id>` from a /json/version body; the id is new per browser process."""
    try:
        return URL(version["webSocketDebuggerUrl"]).path
    except (KeyError, TypeError, ValueError) as exc:
        raise UpstreamUnavailable("/json/version lacks a debugger URL") from exc


def upstream_ws_url(cell: Cell, path: str) -> str:
    return f"ws://{cell.cdp_address}{path}"


async def connect_ws(
    http: aiohttp.ClientSession, url: str, *, raw_text: bool = False
) -> aiohttp.ClientWebSocketResponse:
    """Open a DevTools WebSocket: bounded handshake, then pings to catch a dead peer.

    `raw_text` keeps text frames as bytes for relaying them unchanged.
    """
    try:
        async with asyncio.timeout(_HANDSHAKE_SECONDS):
            return await http.ws_connect(
                url,
                headers=UPSTREAM_HEADERS,
                max_msg_size=0,
                heartbeat=HEARTBEAT_SECONDS,
                decode_text=not raw_text,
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
    if isinstance(frontend, str) and isinstance(ws, str):
        out["devtoolsFrontendUrl"] = _rewrite_frontend(frontend, ws, session_ws, session_http)
    return out


def gateway_ws_url(chrome_url: str, session_ws: URL) -> URL:
    path = URL(chrome_url).path
    if path.startswith("/devtools/browser/"):
        return session_ws / "cdp"
    return session_ws.with_path(session_ws.path + path)


def _rewrite_frontend(frontend: str, target_ws: str, session_ws: URL, session_http: URL) -> str:
    """The cell's bundled DevTools frontend, served through the gateway, for one target.

    Chrome may answer with a relative /devtools/ path or an appspot URL; either way the
    frontend file keeps its name and talks to the target through the gateway.
    """
    name = URL(frontend).path.rsplit("/", 1)[-1]
    if not name.endswith(".html"):
        name = "inspector.html"
    socket = gateway_ws_url(target_ws, session_ws)
    key = "wss" if session_ws.scheme == "wss" else "ws"
    page = session_http.with_path(f"{session_http.path}/devtools/{name}")
    return str(page.with_query({key: f"{socket.authority}{socket.path}"}))
