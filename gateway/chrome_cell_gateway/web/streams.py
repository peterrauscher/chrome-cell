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
from ..closing import close_within
from ..errors import (
    CellNotFound,
    CellNotLeased,
    InvalidRequest,
    SessionNotFound,
    Unauthorized,
    UpstreamUnavailable,
)
from ..models import Cell
from ..sessions import ReleaseReason, SessionSocket, SocketKind
from . import parsing, reverse_proxy
from .auth import TICKET, is_websocket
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


async def session_cdp(request: web.Request) -> web.StreamResponse:
    gateway = _gateway(request)
    cell = await gateway.sessions.authorize(request.match_info["id"])
    return await _proxy_cdp(request, gateway, cell, await browser_ws_url(gateway.http, cell))


async def session_devtools(request: web.Request) -> web.StreamResponse:
    """Target-level DevTools sockets, plus Chrome's bundled DevTools frontend over HTTP."""
    gateway = _gateway(request)
    session_id = request.match_info["id"]
    raw = request.rel_url.raw_path
    path = raw[raw.index("/devtools/") :]
    if is_websocket(request):
        cell = await gateway.sessions.authorize(session_id)
        return await _proxy_cdp(request, gateway, cell, upstream_ws_url(cell, path))
    cell = await _cell_for_http(request, gateway, session_id)
    url = reverse_proxy.upstream_url(f"http://{cell.cdp_address}", request, path)
    headers = reverse_proxy.upstream_headers(request, gateway.base(request), "localhost")
    return await reverse_proxy.proxy_http(request, gateway.http, url, headers)


async def session_discovery(request: web.Request) -> web.Response:
    gateway = _gateway(request)
    session_id = request.match_info["id"]
    suffix = request.match_info["suffix"].rstrip("/")
    # The target list shows the browser's pages, so it is never served from a stale cache.
    cell = await gateway.sessions.authorize(session_id)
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
    if not is_websocket(request):
        raise InvalidRequest("/v1/connect is a WebSocket endpoint")
    acquire = parsing.acquire_from_query(request.query, gateway.settings)
    cell = await gateway.sessions.acquire(acquire)
    lease = cell.lease
    if lease is None:
        raise UpstreamUnavailable(f"cell {cell.name} lost its lease")
    try:
        return await _proxy_cdp(request, gateway, cell, await browser_ws_url(gateway.http, cell))
    finally:
        # Retried in the background until the lease is gone, whatever happens to this handler.
        gateway.sessions.release_later(lease.id, ReleaseReason.DISCONNECT)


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
    if not is_websocket(request):
        raise InvalidRequest("cast is a WebSocket endpoint")
    base = gateway.base(request)
    return await gateway.casts.serve(
        request,
        web.WebSocketResponse(heartbeat=30),
        request.match_info["id"],
        lambda cell: session_json(cell, base),
        gateway.accept,
    )


async def desktop_slash(request: web.Request) -> web.StreamResponse:
    """KasmVNC lives under the slash. The auth middleware has already traded a `?token=` on a
    page load; anything else keeps its query."""
    base = _gateway(request).base(request)
    prefix = base.http.path.rstrip("/")  # PUBLIC_URL may mount the gateway under a path
    location = base.http.with_path(prefix + request.path + "/").with_query(request.query)
    raise web.HTTPPermanentRedirect(location)


async def desktop(request: web.Request) -> web.StreamResponse:
    """KasmVNC serves under SUBFOLDER=/desktop/<cell>/, so the path passes through as is.

    Only while the cell is leased: whatever a person does on the desktop then belongs to that
    session and goes away with its release.
    """
    gateway = _gateway(request)
    name = request.match_info["cell"]
    websocket = is_websocket(request)
    ticket = request.get(TICKET)
    # A socket outlives the request, so it is bound to the cell's owner as the source of truth
    # reports it, and closed when that owner changes. A ticket is good only while its session
    # holds the cell, which the cache cannot vouch for either.
    if websocket:
        cell = await gateway.store.fetch(name)
    elif ticket is not None:
        try:
            cell = await gateway.sessions.confirm(ticket.session)
        except SessionNotFound:
            raise Unauthorized("the ticket's session no longer holds this cell") from None
    else:
        cell = gateway.store.get(name)
    if cell is None:
        raise CellNotFound(f"no cell {name}")
    if cell.session is None:
        raise CellNotLeased(f"cell {name} has no session; acquire it to use its desktop")
    if ticket is not None and not cell.holds(ticket.session):
        raise Unauthorized("the ticket's session no longer holds this cell")
    if not cell.vnc_address:
        raise UpstreamUnavailable(f"cell {name} has no address yet")
    base = gateway.base(request)
    url = reverse_proxy.upstream_url(
        f"http://{cell.vnc_address}", request, request.rel_url.raw_path
    )
    headers = reverse_proxy.upstream_headers(request, base, base.http.authority)
    if not websocket:
        return await reverse_proxy.proxy_http(request, gateway.http, url, headers)
    # KasmVNC refuses a WebSocket without Origin. The client's never passes through; the
    # cell sees the gateway's own.
    headers["Origin"] = base.origin
    upstream = await reverse_proxy.connect_websocket(request, gateway.http, url, headers)
    try:
        client = web.WebSocketResponse(
            protocols=(upstream.protocol,) if upstream.protocol else (),
            max_msg_size=0,
            heartbeat=30,
            decode_text=False,
        )
        if not await gateway.accept(request, client):
            return client
        relay = reverse_proxy.WebSocketRelay(client, upstream)
        await _serve(gateway, relay, cell, client, kind=SocketKind.DESKTOP)
        return client
    finally:
        await close_within(upstream)


async def _cell_for_http(request: web.Request, gateway: Gateway, session_id: str) -> Cell:
    """The cell serving the DevTools frontend's files, a few hundred per load.

    A ticket is good only while its session holds the cell: confirmed against the source of
    truth (one read per couple of seconds). The gateway token is not bound to a session, so
    the cache is enough to find the cell.
    """
    if request.get(TICKET) is not None:
        return await gateway.sessions.confirm(session_id)
    return await gateway.sessions.resolve(session_id)


async def _proxy_cdp(
    request: web.Request, gateway: Gateway, cell: Cell, upstream_url: str
) -> web.WebSocketResponse:
    """Relay one CDP socket. `cell` must come from an authoritative read."""
    if not is_websocket(request):
        raise InvalidRequest("CDP endpoints are WebSockets")
    upstream = await connect_ws(gateway.http, upstream_url, raw_text=True)
    try:
        agent = web.WebSocketResponse(max_msg_size=0, heartbeat=30, decode_text=False)
        if not await gateway.accept(request, agent):
            return agent
        limits = gateway.pause_limits
        proxy = CdpProxy(agent, upstream, PauseBuffer(limits.max_frames, limits.max_bytes))
        gateway.metrics.cdp_connections.inc()
        try:
            await _serve(gateway, proxy, cell, agent, kind=SocketKind.AGENT)
        finally:
            gateway.metrics.cdp_connections.dec()
        return agent
    finally:
        await close_within(upstream)


async def _serve(
    gateway: Gateway,
    socket: CdpProxy | reverse_proxy.WebSocketRelay,
    cell: Cell,
    client: web.WebSocketResponse,
    *,
    kind: SocketKind,
) -> None:
    """Attach a prepared socket to the cell's owner and run it until either side ends."""
    registered: SessionSocket = socket
    owner = cell.owner
    fields = {"cell": cell.name, "session": owner[1] if owner else None}
    try:
        gateway.sessions.attach(registered, cell, kind=kind)
    except SessionNotFound:
        await close_within(client, message=b"session ended")
        return
    log.info("socket attached", extra={"fields": {**fields, "kind": kind.value}})
    try:
        await socket.run()
    finally:
        gateway.sessions.detach(registered, cell.name)
        log.info("socket detached", extra={"fields": {**fields, "closeCode": client.close_code}})
