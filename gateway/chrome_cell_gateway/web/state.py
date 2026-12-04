"""The services every handler reaches through `request.app[GATEWAY]`."""

from __future__ import annotations

import asyncio
import weakref
from dataclasses import dataclass, field

import aiohttp
from aiohttp import web
from aiohttp.typedefs import Handler

from ..cast import CastService
from ..closing import close_within
from ..config import Settings
from ..errors import ShuttingDown
from ..metrics import Metrics
from ..sessions import CLOSE_GOING_AWAY, SessionService
from ..store import CellStore
from .views import PublicBase


@dataclass(frozen=True, slots=True)
class PauseLimits:
    """How much an agent may send while a human holds the lock before it is cut off."""

    max_frames: int = 10_000
    max_bytes: int = 64 * 1024 * 1024


@dataclass(slots=True)
class Gateway:
    settings: Settings
    metrics: Metrics
    pause_limits: PauseLimits
    http: aiohttp.ClientSession
    store: CellStore
    sessions: SessionService
    casts: CastService
    websockets: weakref.WeakSet[web.WebSocketResponse] = field(default_factory=weakref.WeakSet)
    # Draining: /readyz fails so load balancers route elsewhere; everything else still works.
    draining: bool = False
    shutting_down: bool = False

    def base(self, request: web.Request) -> PublicBase:
        return PublicBase.for_request(request, self.settings.public_url)

    async def accept(self, request: web.Request, ws: web.WebSocketResponse) -> bool:
        """Upgrade a client WebSocket, the one way every handler does it.

        A handler may spend seconds before upgrading (authoritative read, upstream connect),
        so shutdown can begin meanwhile. Before the upgrade that raises ShuttingDown; during
        it, the socket is closed with 1001 at once and this returns False. Otherwise the socket
        is registered, and `shut_down` closes it.
        """
        if self.shutting_down:
            raise ShuttingDown("the gateway is shutting down")
        await ws.prepare(request)
        if self.shutting_down:
            # shut_down has already closed every registered socket and cannot see this one.
            await close_within(ws, code=CLOSE_GOING_AWAY, message=_GOING_AWAY)
            return False
        # No await between the check and the registration: shut_down sees it or we saw it.
        self.websockets.add(ws)
        return True

    def drain(self) -> None:
        self.draining = True

    async def shut_down(self) -> None:
        """Answer every new request with 503, end waiting acquires, close every socket.

        Runs before aiohttp stops listening and waits for handlers, so nothing in flight can
        stall shutdown. Calling it again is harmless.
        """
        self.draining = self.shutting_down = True
        self.sessions.refuse_acquires()
        await asyncio.gather(
            *(
                close_within(ws, code=CLOSE_GOING_AWAY, message=_GOING_AWAY)
                for ws in list(self.websockets)
            ),
            return_exceptions=True,
        )


_GOING_AWAY = b"gateway shutting down"
GATEWAY = web.AppKey("gateway", Gateway)


@web.middleware
async def refuse_when_shutting_down(request: web.Request, handler: Handler) -> web.StreamResponse:
    """Once shutdown began, answer at once with 503 and `Connection: close`: the client retries
    on a new connection, which reaches another replica. Liveness stays truthful."""
    if request.path != "/healthz" and request.app[GATEWAY].shutting_down:
        raise ShuttingDown("the gateway is shutting down; retry")
    return await handler(request)
