"""Static bearer-token auth: header, `?token=`, or cookie."""

from __future__ import annotations

import hmac
from collections.abc import Awaitable, Callable
from http.cookies import SimpleCookie

from aiohttp import web
from aiohttp.typedefs import Handler, Middleware
from multidict import CIMultiDict
from yarl import URL

from ..errors import GatewayError, Unauthorized
from .views import PublicBase

PrepareHook = Callable[[web.Request, web.StreamResponse], Awaitable[None]]

TOKEN_COOKIE = "chrome_cell_token"  # noqa: S105 - a name, not a secret
TOKEN_QUERY = "token"  # noqa: S105
_OPEN_PATHS = frozenset({"/", "/healthz", "/readyz", "/metrics"})
_SET_COOKIE = web.RequestKey("set_token_cookie", bool)


def is_open_path(path: str) -> bool:
    return path in _OPEN_PATHS or path.startswith("/static/")


def auth_middleware(token: str) -> Middleware:
    expected = token.encode()

    def matches(candidate: str | None) -> bool:
        # compare_digest's time does not depend on where the inputs differ.
        return candidate is not None and hmac.compare_digest(candidate.encode(), expected)

    @web.middleware
    async def middleware(request: web.Request, handler: Handler) -> web.StreamResponse:
        if is_open_path(request.path):
            return await handler(request)
        header = request.headers.get("Authorization", "")
        scheme, _, credential = header.partition(" ")
        bearer = credential.strip() if scheme.lower() == "bearer" else None
        via_header = matches(bearer)
        via_cookie = matches(request.cookies.get(TOKEN_COOKIE))
        via_query = matches(request.query.get(TOKEN_QUERY))
        if not (via_header or via_cookie or via_query):
            raise Unauthorized("missing or invalid token")
        if via_query and not via_cookie:
            # Lets the desktop iframe's sub-resources and sockets authenticate.
            request[_SET_COOKIE] = True
        return await handler(request)

    return middleware


def token_cookie_hook(public_url: URL | None) -> PrepareHook:
    async def hook(request: web.Request, response: web.StreamResponse) -> None:
        """on_response_prepare runs for WebSocket upgrades too, unlike a middleware.

        aiohttp renders `response.set_cookie` before this hook, so it writes the header itself.
        """
        if not request.get(_SET_COOKIE):
            return
        try:
            secure = PublicBase.for_request(request, public_url).secure
        except GatewayError:
            secure = False
        jar: SimpleCookie = SimpleCookie()
        jar[TOKEN_COOKIE] = request.query[TOKEN_QUERY]
        cookie = jar[TOKEN_COOKIE]
        cookie["path"] = "/"
        cookie["httponly"] = True
        cookie["samesite"] = "None" if secure else "Lax"
        if secure:
            cookie["secure"] = True
        response.headers.add("Set-Cookie", cookie.OutputString())

    return hook


def strip_credentials(headers: CIMultiDict[str], token: str | None) -> None:
    """Remove the gateway token from headers bound for a cell."""
    if token is None:
        return
    auth = headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        headers.popall("Authorization")
    cookies = headers.getall("Cookie", [])
    if cookies:
        headers.popall("Cookie")
        kept = [
            part.strip()
            for value in cookies
            for part in value.split(";")
            if part.strip() and part.split("=", 1)[0].strip() != TOKEN_COOKIE
        ]
        if kept:
            headers["Cookie"] = "; ".join(kept)
