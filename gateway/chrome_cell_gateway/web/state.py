"""The services every handler reaches through `request.app[GATEWAY]`."""

from __future__ import annotations

import weakref
from dataclasses import dataclass, field

import aiohttp
from aiohttp import web

from ..cast import CastService
from ..config import Settings
from ..metrics import Metrics
from ..sessions import SessionService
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

    def base(self, request: web.Request) -> PublicBase:
        return PublicBase.for_request(request, self.settings.public_url)

    def track(self, ws: web.WebSocketResponse) -> web.WebSocketResponse:
        """Register a client WebSocket so shutdown can close it."""
        self.websockets.add(ws)
        return ws


GATEWAY = web.AppKey("gateway", Gateway)
