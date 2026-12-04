"""CDP, discovery, acquire-on-connect, cast and desktop: the streaming half of the API."""

from __future__ import annotations

import logging

from aiohttp import web

from ..cdp import (
    CdpProxy,
    PauseBuffer,
    browser_ws_url,
    connect_ws,
    fetch_json,
    rewrite_discovery,
    upstream_ws_url,
)
from ..errors import (
    CellNotFound,
    GatewayError,
    InvalidRequest,
    SessionNotFound,
    UpstreamUnavailable,
)
from ..models import Cell
from ..sessions import ReleaseReason
from . import parsing, reverse_proxy
from .state import GATEWAY, Gateway
from .views import session_json

log = logging.getLogger(__name__)

# What `connect_over_cdp("http://gateway")` style clients read from /json/version.
_PROTOCOL_VERSION = "1.3"


def setup(app: web.Application) -> None:
    r = app.router
    r.add_get("/v1/sessions/{id}/cdp", session_cdp)
    # Playwright asks for `<endpoint>/json/version/`; Chrome serves /json and /json/list alike.
    r.add_get(r"/v1/sessions/{id}/json{suffix:(?:/version|/list)?/?}", session_discovery)
    r.add_route("*", "/v1/sessions/{id}/devtools/{path:.*}", session_devtools)
    r.add_get("/v1/sessions/{id}/cast", cast)
    r.add_get("/v1/connect", connect)
    r.add_get(r"/v1/connect/json/version{slash:/?}", connect_discovery)
    r.add_get(r"/json/version{slash:/?}", connect_discovery)
    r.add_route("*", "/desktop/{cell}", desktop_slash)
    r.add_route("*", "/desktop/{cell}/{rest:.*}", desktop)


def _gateway(request: web.Request) -> Gateway:
    return request.app[GATEWAY]


def _is_websocket(request: web.Request) -> bool:
    return request.headers.get("Upgrade", "").lower() == "websocket"


async def session_cdp(request: web.Request) -> web.StreamResponse:
    gateway = _gateway(request)
    session_id = request.match_info["id"]
    cell = await gateway.sessions.resolve(session_id)
    return await _proxy_cdp(
        request, gateway, session_id, cell, await browser_ws_url(gateway.http, cell)
    )


async def session_devtools(request: web.Request) -> web.StreamResponse:
    """Page-level DevTools sockets, plus Chrome's bundled DevTools frontend over HTTP."""
    gateway = _gateway(request)
    session_id = request.match_info["id"]
    cell = await gateway.sessions.resolve(session_id)
    raw = request.rel_url.raw_path
    path = raw[raw.index("/devtools/") :]
    if _is_websocket(request):
        return await _proxy_cdp(request, gateway, session_id, cell, upstream_ws_url(cell, path))
    return await reverse_proxy.proxy(
        request,
        gateway.http,
        f"http://{cell.cdp_address}",
        path,
        token=gateway.settings.token,
        track=gateway.track,
        override_headers={"Host": "localhost"},
    )


async def session_discovery(request: web.Request) -> web.Response:
    gateway = _gateway(request)
    session_id = request.match_info["id"]
    suffix = request.match_info["suffix"].rstrip("/")
    cell = await gateway.sessions.resolve(session_id)
    data = await fetch_json(
        gateway.http, cell, "/json/version" if suffix == "/version" else "/json/list"
    )
    base = gateway.base(request)
    rewritten = rewrite_discovery(
        data,
        base.ws_path("v1", "sessions", session_id),
        base.http_path("v1", "sessions", session_id),
    )
    return web.json_response(rewritten)


async def connect(request: web.Request) -> web.StreamResponse:
    """Lease a cell for exactly as long as this CDP socket stays open."""
    gateway = _gateway(request)
    if not _is_websocket(request):
        raise InvalidRequest("/v1/connect is a WebSocket endpoint")
    acquire = parsing.acquire_from_query(request.query, gateway.settings)
    cell = await gateway.sessions.acquire(acquire)
    lease = cell.lease
    if lease is None:
        raise UpstreamUnavailable(f"cell {cell.name} lost its lease")
    try:
        upstream = await browser_ws_url(gateway.http, cell)
        return await _proxy_cdp(request, gateway, lease.id, cell, upstream)
    finally:
        try:
            await gateway.sessions.release(lease.id, ReleaseReason.DISCONNECT)
        except SessionNotFound:
            pass  # released through the API, expired, or the pod went away
        except GatewayError as exc:
            log.warning(
                "release after disconnect failed",
                extra={"fields": {"session": lease.id, "cell": cell.name, "error": exc.message}},
            )


async def connect_discovery(request: web.Request) -> web.Response:
    base = _gateway(request).base(request)
    query = [(k, v) for k, v in request.query.items() if k != "token"]
    return web.json_response(
        {
            "Browser": "chrome-cell",
            "Protocol-Version": _PROTOCOL_VERSION,
            "webSocketDebuggerUrl": str(base.ws_path("v1", "connect").with_query(query)),
        }
    )


async def cast(request: web.Request) -> web.StreamResponse:
    gateway = _gateway(request)
    if not _is_websocket(request):
        raise InvalidRequest("cast is a WebSocket endpoint")
    base = gateway.base(request)
    ws = gateway.track(web.WebSocketResponse(heartbeat=30))
    return await gateway.casts.serve(
        request, ws, request.match_info["id"], lambda cell: session_json(cell, base)
    )


async def desktop_slash(request: web.Request) -> web.StreamResponse:
    location = request.rel_url.with_path(request.rel_url.path + "/")
    raise web.HTTPPermanentRedirect(location)


async def desktop(request: web.Request) -> web.StreamResponse:
    """KasmVNC serves under SUBFOLDER=/desktop/<cell>/, so the path passes through as is."""
    gateway = _gateway(request)
    name = request.match_info["cell"]
    cell = gateway.store.get(name)
    if cell is None:
        raise CellNotFound(f"no cell {name}")
    if not cell.vnc_address:
        raise UpstreamUnavailable(f"cell {name} has no address yet")
    return await reverse_proxy.proxy(
        request,
        gateway.http,
        f"http://{cell.vnc_address}",
        request.rel_url.raw_path,
        token=gateway.settings.token,
        track=gateway.track,
    )


async def _proxy_cdp(
    request: web.Request, gateway: Gateway, session_id: str, cell: Cell, upstream_url: str
) -> web.WebSocketResponse:
    if not _is_websocket(request):
        raise InvalidRequest("CDP endpoints are WebSockets")
    upstream = await connect_ws(gateway.http, upstream_url)
    fields = {"session": session_id, "cell": cell.name}
    try:
        agent = gateway.track(web.WebSocketResponse(max_msg_size=0, heartbeat=30))
        await agent.prepare(request)
        limits = gateway.pause_limits
        proxy = CdpProxy(agent, upstream, PauseBuffer(limits.max_frames, limits.max_bytes))
        try:
            gateway.sessions.attach(proxy, cell, session_id)
        except SessionNotFound:
            await agent.close(code=1000, message=b"session ended")
            return agent
        gateway.metrics.cdp_connections.inc()
        log.info("cdp attached", extra={"fields": fields})
        try:
            await proxy.run()
        finally:
            gateway.sessions.detach(proxy, session_id)
            gateway.metrics.cdp_connections.dec()
            log.info("cdp detached", extra={"fields": {**fields, "closeCode": proxy.close_code}})
        return agent
    finally:
        await upstream.close()
