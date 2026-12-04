"""Static bearer-token auth, per-session tickets, and the cell peer guard.

The gateway token is accepted as `Authorization: Bearer` or `?token=` on every route. Two
zones serve pages that load sub-resources and open sockets that cannot carry a header: a
cell's desktop (`/desktop/<cell>/`) and a session's DevTools frontend
(`/v1/sessions/<id>/devtools/`). There, `?token=` on a page is traded for a ticket cookie
scoped to that zone. The ticket is bound to one session: content one cell serves can use it
for nothing but that session's own zone. Because a browser attaches cookies on its own, a
ticket-only WebSocket upgrade or unsafe request must come from the gateway's own origin.
Whether the ticket's session still holds its cell is the handlers' check, against the source
of truth (see SessionService.confirm).
"""

from __future__ import annotations

import hmac
import re
from http.cookies import SimpleCookie

from aiohttp import web
from aiohttp.typedefs import Handler, Middleware
from yarl import URL

from ..errors import Forbidden, NotReady, Unauthorized
from ..models import cell_of_session, parse_ip
from .state import GATEWAY
from .tickets import TICKET_COOKIE, Ticket, Tickets, Zone
from .views import PublicBase

TOKEN_QUERY = "token"  # noqa: S105 - a parameter name, not a secret
TICKET = web.RequestKey("ticket", Ticket)
# `/desktop/<cell>` without the slash belongs to the zone too, so a link to it can trade its
# token; the redirect lands on the canonical `/desktop/<cell>/`.
_ZONES = re.compile(
    r"^(?:/desktop/(?P<cell>[^/]+)(?:/|$)|/v1/sessions/(?P<session>[^/]+)/devtools/)"
)
_HEALTH_PATHS = frozenset({"/healthz", "/readyz"})
_OPEN_PATHS = frozenset({"/", "/healthz", "/readyz", "/metrics"})
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def is_open_path(path: str) -> bool:
    return path in _OPEN_PATHS or path.startswith("/static/")


def is_websocket(request: web.Request) -> bool:
    return request.headers.get("Upgrade", "").lower() == "websocket"


@web.middleware
async def cell_peer_guard(request: web.Request, handler: Handler) -> web.StreamResponse:
    """Refuse requests from cells themselves: a compromised browser must not reach the API.

    Judged on the socket's peer address, never on forwarded headers. Until the store has
    synced, the cells' addresses are not all known, so nothing but the probes is served:
    /healthz to anyone, /readyz (which then reports not ready) to anyone but known cells.
    """
    if request.path in _HEALTH_PATHS:
        if request.path == "/readyz":
            _refuse_cells(request)
        return await handler(request)
    if not request.app[GATEWAY].store.synced:
        raise NotReady("the gateway has not learned its cells yet")
    _refuse_cells(request)
    return await handler(request)


def _refuse_cells(request: web.Request) -> None:
    peer = request.transport.get_extra_info("peername") if request.transport else None
    if peer and parse_ip(peer[0]) in request.app[GATEWAY].store.peer_addresses():
        raise Forbidden("requests from cells are not accepted")


def auth_middleware(token: str, public_url: URL | None) -> Middleware:
    expected = token.encode()
    tickets = Tickets(token)

    def matches(candidate: str | None) -> bool:
        # compare_digest's time does not depend on where the inputs differ.
        return candidate is not None and hmac.compare_digest(candidate.encode(), expected)

    @web.middleware
    async def middleware(request: web.Request, handler: Handler) -> web.StreamResponse:
        if is_open_path(request.path):
            return await handler(request)
        scheme, _, credential = request.headers.get("Authorization", "").partition(" ")
        via_token = (scheme.lower() == "bearer" and matches(credential.strip())) or matches(
            request.query.get(TOKEN_QUERY)
        )
        zone = _ZONES.match(request.path)
        if zone is None:
            if not via_token:
                raise Unauthorized("missing or invalid token")
            return await handler(request)
        base = PublicBase.for_request(request, public_url)
        if via_token:
            if matches(request.query.get(TOKEN_QUERY)) and _is_page_load(request):
                redirect = _ticket_redirect(request, base, tickets, zone)
                if redirect is not None:
                    raise redirect
            return await handler(request)
        ticket = _zone_ticket(request, tickets, zone)
        if ticket is None:
            raise Unauthorized("missing or invalid token")
        unsafe = is_websocket(request) or request.method not in _SAFE_METHODS
        if unsafe and request.headers.get("Origin") != base.origin:
            raise Unauthorized("a cookie-authenticated request must come from the gateway origin")
        request[TICKET] = ticket
        return await handler(request)

    return middleware


def _is_page_load(request: web.Request) -> bool:
    return request.method in ("GET", "HEAD") and not is_websocket(request)


def _zone_ticket(request: web.Request, tickets: Tickets, zone: re.Match[str]) -> Ticket | None:
    """The request's ticket, if it is genuine and issued for this very zone."""
    raw = request.cookies.get(TICKET_COOKIE)
    ticket = tickets.verify(raw) if raw else None
    if ticket is None:
        return None
    if zone["cell"] is not None:
        valid = ticket.zone is Zone.DESKTOP and ticket.cell == zone["cell"]
    else:
        valid = ticket.zone is Zone.DEVTOOLS and ticket.session == zone["session"]
    return ticket if valid else None


def _ticket_redirect(
    request: web.Request, base: PublicBase, tickets: Tickets, zone: re.Match[str]
) -> web.HTTPException | None:
    """Trade `?token=` on a zone page for a ticket scoped to the zone, and drop the token.

    None when there is no session to bind a ticket to; the handler then answers.
    """
    if zone["cell"] is not None:
        cell = request.app[GATEWAY].store.get(zone["cell"])
        session = cell.session if cell is not None else None
        if cell is None or session is None:
            return None
        ticket = tickets.issue(Zone.DESKTOP, session.id, cell.name)
        zone_path = f"/desktop/{cell.name}/"
    else:
        name = cell_of_session(zone["session"])
        if name is None:
            return None
        ticket = tickets.issue(Zone.DEVTOOLS, zone["session"], name)
        zone_path = zone.group(0)
    prefix = base.http.path.rstrip("/")  # PUBLIC_URL may mount the gateway under a path
    query = [(k, v) for k, v in request.query.items() if k != TOKEN_QUERY]
    # A slashless desktop link lands on the zone root, where KasmVNC serves its page.
    path = zone_path if request.path == zone_path.rstrip("/") else request.path
    location = base.http.with_path(prefix + path).with_query(query)
    jar: SimpleCookie = SimpleCookie()
    jar[TICKET_COOKIE] = ticket
    cookie = jar[TICKET_COOKIE]
    cookie["path"] = prefix + zone_path
    cookie["httponly"] = True
    cookie["samesite"] = "None" if base.secure else "Lax"
    if base.secure:
        cookie["secure"] = True
    return web.HTTPSeeOther(location, headers={"Set-Cookie": cookie.OutputString()})


async def no_referrer(_: web.Request, response: web.StreamResponse) -> None:
    """on_response_prepare: pages must not leak URLs (and tokens in them) as Referer."""
    response.headers["Referrer-Policy"] = "no-referrer"
