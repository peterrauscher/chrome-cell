"""Serves cast WebSockets: one shared CastHub per session, one CastViewer per socket."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import aiohttp
from aiohttp import WSMsgType, web

from ..closing import close_within
from ..errors import GatewayError, InvalidRequest
from ..sessions import SessionService, SocketKind
from .hub import CastHub, CastViewer, SessionRenderer
from .input import InvalidInput

log = logging.getLogger(__name__)

# Upgrades a client socket; False when it was closed at once because the gateway is stopping.
Upgrade = Callable[[web.Request, web.WebSocketResponse], Awaitable[bool]]


@dataclass
class _Join:
    """Serializes hub creation per session; removed when nobody is joining."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


class CastService:
    def __init__(self, sessions: SessionService, http: aiohttp.ClientSession) -> None:
        self._sessions = sessions
        self._http = http
        self._hubs: dict[str, CastHub] = {}
        self._joins: dict[str, _Join] = {}

    async def serve(
        self,
        request: web.Request,
        ws: web.WebSocketResponse,
        session_id: str,
        render: SessionRenderer,
        accept: Upgrade,
    ) -> web.WebSocketResponse:
        """Upgrade `ws` and serve it until it closes.

        Raises GatewayError before the upgrade when the session or its browser is missing.
        """
        viewer = CastViewer(ws, render)
        # Joined before the upgrade, so the hub cannot close as viewer-less meanwhile.
        hub = await self._join(session_id, viewer)
        try:
            if not await accept(request, ws):
                return ws
            if hub.closed:
                await close_within(ws, message=b"session ended")
                return ws
            viewer.start()
            async for msg in ws:
                if msg.type is not WSMsgType.TEXT:
                    continue
                try:
                    await self._handle(hub, msg.data)
                except GatewayError as exc:
                    viewer.send_error(exc.code, exc.message)
        finally:
            hub.viewers.discard(viewer)
            await viewer.close(1000, "")
            if not hub.viewers:
                await hub.close(1000, "")
        return ws

    async def _join(self, session_id: str, viewer: CastViewer) -> CastHub:
        join = self._joins.setdefault(session_id, _Join())
        join.users += 1
        try:
            async with join.lock:
                hub = self._hubs.get(session_id)
                if hub is None or hub.closed:
                    hub = await self._open(session_id)
                    self._hubs[session_id] = hub
                hub.add(viewer)
                return hub
        finally:
            join.users -= 1
            if not join.users:
                del self._joins[session_id]

    async def _open(self, session_id: str) -> CastHub:
        """A connected hub attached to the session; nothing stays open if this fails."""
        cell = await self._sessions.authorize(session_id)
        hub = CastHub(session_id, cell, self._http, self._hub_closed)
        await hub.open()
        try:
            self._sessions.attach(hub, cell, kind=SocketKind.CAST)
        except BaseException:
            await hub.close(1000, "session ended")
            raise
        return hub

    def _hub_closed(self, hub: CastHub) -> None:
        if self._hubs.get(hub.session_id) is hub:
            del self._hubs[hub.session_id]
        self._sessions.detach(hub, hub.cell.name)

    async def _handle(self, hub: CastHub, raw: str) -> None:
        try:
            message: Any = json.loads(raw)
        except json.JSONDecodeError:
            raise InvalidRequest("cast messages are JSON objects") from None
        if not isinstance(message, dict):
            raise InvalidRequest("cast messages are JSON objects")
        kind = message.get("type")
        if kind == "lock":
            holder = message.get("holder") or ""
            if not isinstance(holder, str) or len(holder) > 253:
                raise InvalidRequest("holder must be a string of at most 253 characters")
            await self._sessions.lock(hub.session_id, holder)
        elif kind == "unlock":
            await self._sessions.unlock(hub.session_id)
        elif kind == "input":
            try:
                await hub.dispatch(message)
            except InvalidInput as exc:
                raise InvalidRequest(str(exc)) from None
        else:
            raise InvalidRequest(f"unknown message type {kind!r}")
