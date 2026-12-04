"""Verbatim HTTP and WebSocket reverse proxy (desktop and the DevTools frontend)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from urllib.parse import urlencode

import aiohttp
from aiohttp import WSMsgType, web
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from ..errors import UpstreamUnavailable
from .auth import TOKEN_QUERY, strip_credentials

log = logging.getLogger(__name__)

# RFC 9110 §7.6.1, plus the legacy names proxies still meet.
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
# aiohttp negotiates these itself when it opens the upstream WebSocket.
_WS_HANDSHAKE = frozenset(
    {
        "sec-websocket-key",
        "sec-websocket-version",
        "sec-websocket-extensions",
        "sec-websocket-protocol",
    }
)
_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=10)


async def proxy(
    request: web.Request,
    http: aiohttp.ClientSession,
    origin: str,
    raw_path: str,
    *,
    token: str | None,
    track: Callable[[web.WebSocketResponse], object],
    override_headers: Mapping[str, str] | None = None,
) -> web.StreamResponse:
    """Forward `request` to `origin` + `raw_path` (still percent-encoded) and stream back.

    The query string passes through untouched unless it carries the gateway token.
    """
    query = request.rel_url.raw_query_string
    if TOKEN_QUERY in request.query:
        query = urlencode([(k, v) for k, v in request.query.items() if k != TOKEN_QUERY])
    upstream = URL(f"{origin}{raw_path}{'?' if query else ''}{query}", encoded=True)
    headers = _forward_headers(request, token, override_headers)
    if request.headers.get("Upgrade", "").lower() == "websocket":
        return await _proxy_websocket(request, http, upstream, headers, track)
    return await _proxy_http(request, http, upstream, headers)


def _forward_headers(
    request: web.Request, token: str | None, override: Mapping[str, str] | None
) -> CIMultiDict[str]:
    headers = without_hop_by_hop(request.headers)
    strip_credentials(headers, token)
    headers.add("X-Forwarded-For", request.remote or "")
    headers.setdefault("X-Forwarded-Proto", request.scheme)
    headers.setdefault("X-Forwarded-Host", request.host)
    if override:
        headers.update(override)
    return headers


def without_hop_by_hop(headers: CIMultiDictProxy[str]) -> CIMultiDict[str]:
    named = {
        token.strip().lower()
        for value in headers.getall("Connection", ())
        for token in value.split(",")
    }
    return CIMultiDict(
        (k, v)
        for k, v in headers.items()
        if k.lower() not in _HOP_BY_HOP and k.lower() not in named
    )


async def _proxy_http(
    request: web.Request, http: aiohttp.ClientSession, upstream: URL, headers: CIMultiDict[str]
) -> web.StreamResponse:
    try:
        upstream_resp = await http.request(
            request.method,
            upstream,
            headers=headers,
            data=request.content if request.body_exists else None,
            allow_redirects=False,
            auto_decompress=False,
            skip_auto_headers=("Accept-Encoding", "User-Agent", "Content-Type"),
            timeout=_HTTP_TIMEOUT,
        )
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise UpstreamUnavailable(f"{upstream.host}: {type(exc).__name__}") from exc
    async with upstream_resp:
        response = web.StreamResponse(status=upstream_resp.status, reason=upstream_resp.reason)
        response.headers.extend(without_hop_by_hop(upstream_resp.headers))
        await response.prepare(request)
        try:
            async for chunk in upstream_resp.content.iter_any():
                await response.write(chunk)
        except (aiohttp.ClientError, TimeoutError) as exc:
            # Too late for an error status: cut the connection so the client sees truncation.
            log.info("upstream stream broke", extra={"fields": {"error": repr(exc)}})
            if request.transport is not None:
                request.transport.close()
            return response
        await response.write_eof()
        return response


async def _proxy_websocket(
    request: web.Request,
    http: aiohttp.ClientSession,
    upstream: URL,
    headers: CIMultiDict[str],
    track: Callable[[web.WebSocketResponse], object],
) -> web.WebSocketResponse:
    protocols = [
        p.strip()
        for value in request.headers.getall("Sec-WebSocket-Protocol", ())
        for p in value.split(",")
        if p.strip()
    ]
    for name in _WS_HANDSHAKE:
        headers.popall(name, None)
    try:
        upstream_ws = await http.ws_connect(
            upstream.with_scheme("wss" if upstream.scheme == "https" else "ws"),
            headers=headers,
            protocols=protocols,
            max_msg_size=0,
            timeout=aiohttp.ClientWSTimeout(ws_close=5),
        )
    except aiohttp.WSServerHandshakeError as exc:
        raise UpstreamUnavailable(f"{upstream.host} refused the WebSocket: {exc.status}") from exc
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise UpstreamUnavailable(f"{upstream.host}: {type(exc).__name__}") from exc
    async with upstream_ws:
        client_ws = web.WebSocketResponse(
            protocols=(upstream_ws.protocol,) if upstream_ws.protocol else (),
            max_msg_size=0,
            heartbeat=30,
        )
        track(client_ws)
        await client_ws.prepare(request)
        await relay(client_ws, upstream_ws)
        return client_ws


async def relay(client: web.WebSocketResponse, upstream: aiohttp.ClientWebSocketResponse) -> None:
    """Copy frames both ways until either side closes, then close the other."""

    async def pump(
        source: web.WebSocketResponse | aiohttp.ClientWebSocketResponse,
        sink: web.WebSocketResponse | aiohttp.ClientWebSocketResponse,
    ) -> None:
        async for msg in source:
            if msg.type is WSMsgType.TEXT:
                await sink.send_str(msg.data)
            elif msg.type is WSMsgType.BINARY:
                await sink.send_bytes(msg.data)

    pumps = [
        asyncio.create_task(pump(client, upstream)),
        asyncio.create_task(pump(upstream, client)),
    ]
    try:
        await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in pumps:
            task.cancel()
        await asyncio.gather(*pumps, return_exceptions=True)
        await upstream.close()
        await client.close()
