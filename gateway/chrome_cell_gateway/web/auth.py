"""Static bearer-token auth.

`/v1/**` and the root discovery accept the token as `Authorization: Bearer` or `?token=`.
Two cookie zones also accept the `chrome_cell_token` cookie, because pages served there load
sub-resources and open sockets that cannot carry a header: the desktop (`/desktop/`) and a
session's DevTools frontend (`/v1/sessions/<id>/devtools/`). `?token=` on a page in a zone is
traded for a cookie scoped to that zone. Because a browser attaches the cookie on its own, a
cookie-only WebSocket upgrade or unsafe request must come from the gateway's own origin.
"""

from __future__ import annotations

import hmac
import re
from http.cookies import SimpleCookie

from aiohttp import web
from aiohttp.typedefs import Handler, Middleware
from multidict import CIMultiDict
from yarl import URL

from ..errors import Unauthorized
from .views import PublicBase

TOKEN_COOKIE = "chrome_cell_token"  # noqa: S105 - a name, not a secret
TOKEN_QUERY = "token"  # noqa: S105
_COOKIE_ZONE = re.compile(r"^(/desktop/|/v1/sessions/[^/]+/devtools/)")
_OPEN_PATHS = frozenset({"/", "/healthz", "/readyz", "/metrics"})
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def is_open_path(path: str) -> bool:
    return path in _OPEN_PATHS or path.startswith("/static/")


def is_websocket(request: web.Request) -> bool:
    return request.headers.get("Upgrade", "").lower() == "websocket"


def auth_middleware(token: str, public_url: URL | None) -> Middleware:
    expected = token.encode()

    def matches(candidate: str | None) -> bool:
        # compare_digest's time does not depend on where the inputs differ.
        return candidate is not None and hmac.compare_digest(candidate.encode(), expected)

    @web.middleware
    async def middleware(request: web.Request, handler: Handler) -> web.StreamResponse:
        if is_open_path(request.path):
            return await handler(request)
        scheme, _, credential = request.headers.get("Authorization", "").partition(" ")
        via_header = scheme.lower() == "bearer" and matches(credential.strip())
        via_query = matches(request.query.get(TOKEN_QUERY))
        zone = _COOKIE_ZONE.match(request.path)
        if zone is None:
            if not (via_header or via_query):
                raise Unauthorized("missing or invalid token")
            return await handler(request)
        via_cookie = matches(request.cookies.get(TOKEN_COOKIE))
        if not (via_header or via_query or via_cookie):
            raise Unauthorized("missing or invalid token")
        base = PublicBase.for_request(request, public_url)
        if via_query and request.method in ("GET", "HEAD") and not is_websocket(request):
            raise _cookie_redirect(request, base, token, zone.group(1))
        cookie_only = not (via_header or via_query)
        unsafe = is_websocket(request) or request.method not in _SAFE_METHODS
        if cookie_only and unsafe and request.headers.get("Origin") != base.origin:
            raise Unauthorized("a cookie-authenticated request must come from the gateway origin")
        return await handler(request)

    return middleware


def _cookie_redirect(
    request: web.Request, base: PublicBase, token: str, zone: str
) -> web.HTTPException:
    """Trade `?token=` for a cookie scoped to `zone`, and drop the token from the URL."""
    query = [(k, v) for k, v in request.query.items() if k != TOKEN_QUERY]
    prefix = base.http.path.rstrip("/")  # PUBLIC_URL may mount the gateway under a path
    location = base.http.with_path(prefix + request.path).with_query(query)
    jar: SimpleCookie = SimpleCookie()
    jar[TOKEN_COOKIE] = token
    cookie = jar[TOKEN_COOKIE]
    cookie["path"] = prefix + zone
    cookie["httponly"] = True
    cookie["samesite"] = "None" if base.secure else "Lax"
    if base.secure:
        cookie["secure"] = True
    return web.HTTPSeeOther(location, headers={"Set-Cookie": cookie.OutputString()})


async def no_referrer(_: web.Request, response: web.StreamResponse) -> None:
    """on_response_prepare: pages must not leak URLs (and tokens in them) as Referer."""
    response.headers["Referrer-Policy"] = "no-referrer"


def without_token_cookie(headers: CIMultiDict[str]) -> None:
    """Drop the gateway cookie from a `Cookie` header bound for a cell, keep the rest."""
    values = headers.popall("Cookie", [])
    kept = [
        part.strip()
        for value in values
        for part in value.split(";")
        if part.strip() and part.split("=", 1)[0].strip() != TOKEN_COOKIE
    ]
    if kept:
        headers["Cookie"] = "; ".join(kept)
