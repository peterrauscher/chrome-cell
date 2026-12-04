"""HTTP and WebSocket reverse proxy to a cell (desktop, DevTools frontend).

Request headers are rebuilt at this boundary: hop-by-hop headers, credentials (`Authorization`,
every cookie, the token query), `Origin`, `Referer` and any client-supplied forwarding
headers never reach a cell. No cookie is a cell's own, since responses cannot set one. The
gateway sets `Host` and the `X-Forwarded-*` headers itself. Content a cell serves cannot
register a service worker on the gateway's origin: worker script requests are refused, and
`Service-Worker-Allowed` never reaches the browser.
Bodies pass through as received: the server does not decompress requests (see app.py), so
`Content-Encoding` and `Content-Length` still describe the bytes forwarded.
"""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlencode

import aiohttp
from aiohttp import WSMsgType, web
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from ..cdp import forwardable_close_code
from ..cdp.discovery import HEARTBEAT_SECONDS
from ..closing import close_within
from ..errors import Forbidden, UpstreamUnavailable
from ..models import Cell
from .auth import TOKEN_QUERY
from .views import PublicBase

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
_NOT_FORWARDED = _HOP_BY_HOP | {
    "host",
    "origin",
    "referer",
    "authorization",
    "cookie",
    "forwarded",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-real-ip",
    # aiohttp negotiates these itself when it opens the upstream WebSocket.
    "sec-websocket-key",
    "sec-websocket-version",
    "sec-websocket-extensions",
    "sec-websocket-protocol",
}
# Content a cell serves must not set cookies on, or widen a worker's scope over, the
# gateway's origin.
_NOT_RETURNED = _HOP_BY_HOP | {"set-cookie", "service-worker-allowed"}
# No total: responses may stream for long. A cell silent for a minute (headers included) is gone.
_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=60)
_HANDSHAKE_SECONDS = 10


def upstream_url(origin: str, request: web.Request, raw_path: str) -> URL:
    """`origin` + `raw_path` (still percent-encoded) + the query minus the token."""
    query = request.rel_url.raw_query_string
    if TOKEN_QUERY in request.query:
        query = urlencode([(k, v) for k, v in request.query.items() if k != TOKEN_QUERY])
    return URL(f"{origin}{raw_path}{'?' if query else ''}{query}", encoded=True)


def upstream_headers(request: web.Request, base: PublicBase, host: str) -> CIMultiDict[str]:
    named = {
        token.strip().lower()
        for value in request.headers.getall("Connection", ())
        for token in value.split(",")
    }
    headers = CIMultiDict(
        (k, v)
        for k, v in request.headers.items()
        if k.lower() not in _NOT_FORWARDED and k.lower() not in named
    )
    headers["Host"] = host
    headers["X-Forwarded-For"] = request.remote or ""
    headers["X-Forwarded-Proto"] = base.http.scheme
    headers["X-Forwarded-Host"] = base.http.authority
    return headers


def _response_headers(headers: CIMultiDictProxy[str]) -> CIMultiDict[str]:
    named = {
        token.strip().lower()
        for value in headers.getall("Connection", ())
        for token in value.split(",")
    }
    return CIMultiDict(
        (k, v)
        for k, v in headers.items()
        if k.lower() not in _NOT_RETURNED and k.lower() not in named
    )


async def proxy_http(
    request: web.Request, http: aiohttp.ClientSession, url: URL, headers: CIMultiDict[str]
) -> web.StreamResponse:
    """Forward `request` and stream the answer back."""
    if request.headers.get("Service-Worker", "").lower() == "script":
        # A worker installed from a cell's page would outlive the lease on this origin.
        raise Forbidden("cell content may not register service workers")
    try:
        upstream = await http.request(
            request.method,
            url,
            headers=headers,
            data=request.content if request.body_exists else None,
            allow_redirects=False,
            auto_decompress=False,
            skip_auto_headers=("Accept-Encoding", "User-Agent", "Content-Type"),
            timeout=_HTTP_TIMEOUT,
        )
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise UpstreamUnavailable(f"{url.host}: {type(exc).__name__}") from exc
    async with upstream:
        response = web.StreamResponse(status=upstream.status, reason=upstream.reason)
        response.headers.extend(_response_headers(upstream.headers))
        await response.prepare(request)
        try:
            async for chunk in upstream.content.iter_any():
                await response.write(chunk)
        except (aiohttp.ClientError, TimeoutError) as exc:
            # Too late for an error status: cut the connection so the client sees truncation.
            log.info("upstream stream broke", extra={"fields": {"error": repr(exc)}})
            if request.transport is not None:
                request.transport.close()
            return response
        await response.write_eof()
        return response


async def connect_websocket(
    request: web.Request, http: aiohttp.ClientSession, url: URL, headers: CIMultiDict[str]
) -> aiohttp.ClientWebSocketResponse:
    """The upstream half of a WebSocket proxy: bounded handshake, pings afterwards."""
    protocols = [
        p.strip()
        for value in request.headers.getall("Sec-WebSocket-Protocol", ())
        for p in value.split(",")
        if p.strip()
    ]
    try:
        async with asyncio.timeout(_HANDSHAKE_SECONDS):
            return await http.ws_connect(
                url.with_scheme("wss" if url.scheme == "https" else "ws"),
                headers=headers,
                protocols=protocols,
                max_msg_size=0,
                heartbeat=HEARTBEAT_SECONDS,
                decode_text=False,
                timeout=aiohttp.ClientWSTimeout(ws_close=5),
            )
    except aiohttp.WSServerHandshakeError as exc:
        raise UpstreamUnavailable(f"{url.host} refused the WebSocket: {exc.status}") from exc
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise UpstreamUnavailable(f"{url.host}: {type(exc).__name__}") from exc


class WebSocketRelay:
    """A SessionSocket relaying frames verbatim both ways, close codes included."""

    def __init__(self, client: web.WebSocketResponse, upstream: aiohttp.ClientWebSocketResponse):
        self._client = client
        self._upstream = upstream
        self._client_code: int | None = None
        self._client_message = b""
        self._upstream_code: int | None = None
        self._stop = asyncio.Event()
        self._finished = asyncio.Event()

    def session_changed(self, cell: Cell) -> None:
        pass

    async def close(self, code: int, message: str) -> None:
        self._request_close(code, message)
        await self._finished.wait()

    def _request_close(self, code: int, message: str) -> None:
        if self._client_code is None:
            self._client_code = code
            self._client_message = message.encode()
        self._stop.set()

    async def run(self) -> None:
        pumps = [
            asyncio.create_task(self._client_to_upstream()),
            asyncio.create_task(self._upstream_to_client()),
            asyncio.create_task(self._stop.wait()),
        ]
        try:
            await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        finally:
            try:
                for task in pumps:
                    task.cancel()
                await asyncio.gather(*pumps, return_exceptions=True)
                await close_within(self._upstream, code=self._upstream_code or 1000)
                await close_within(
                    self._client, code=self._client_code or 1000, message=self._client_message
                )
            finally:
                self._finished.set()

    async def _client_to_upstream(self) -> None:
        async for msg in self._client:
            if msg.type in (WSMsgType.TEXT, WSMsgType.BINARY):
                await self._upstream.send_frame(msg.data, msg.type)
        self._upstream_code = forwardable_close_code(self._client.close_code)

    async def _upstream_to_client(self) -> None:
        async for msg in self._upstream:
            if msg.type in (WSMsgType.TEXT, WSMsgType.BINARY):
                await self._client.send_frame(msg.data, msg.type)
        code = forwardable_close_code(self._upstream.close_code)
        self._request_close(code or 1011, "upstream closed")
