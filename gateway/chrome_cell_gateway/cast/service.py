"""Serves cast WebSockets: one shared CastHub per session, one CastViewer per socket."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import aiohttp
from aiohttp import WSMsgType, web

from ..errors import GatewayError, InvalidRequest
from ..sessions import SessionService
from .hub import CastHub, CastViewer, SessionRenderer
from .input import InvalidInput

log = logging.getLogger(__name__)


class CastService:
    def __init__(self, sessions: SessionService, http: aiohttp.ClientSession) -> None:
        self._sessions = sessions
        self._http = http
        self._hubs: dict[str, asyncio.Task[CastHub]] = {}

    async def serve(
        self,
        request: web.Request,
        ws: web.WebSocketResponse,
        session_id: str,
        render: SessionRenderer,
    ) -> web.WebSocketResponse:
        """Upgrade `ws` and serve it until it closes.

        Raises GatewayError before the upgrade when the session or its browser is missing.
        """
        hub = await self._hub(session_id)
        viewer = CastViewer(ws, render)
        # Registered before the upgrade so the hub cannot close as viewer-less meanwhile.
        hub.add(viewer)
        try:
            await ws.prepare(request)
            if hub.closed:
                await ws.close(code=1000, message=b"session ended")
                return ws
            viewer.start()
            async for msg in ws:
                if msg.type is not WSMsgType.TEXT:
                    continue
                try:
                    await self._handle(hub, viewer, msg.data)
                except GatewayError as exc:
                    viewer.send_error(exc.code, exc.message)
        finally:
            hub.viewers.discard(viewer)
            await viewer.close(1000, "")
            if not hub.viewers:
                await self._close_hub(hub, 1000, "")
        return ws

    async def _hub(self, session_id: str) -> CastHub:
        while True:
            task = self._hubs.get(session_id)
            if task is None:
                task = asyncio.create_task(self._open(session_id))
                self._hubs[session_id] = task
                task.add_done_callback(lambda t: self._forget_failed(session_id, t))
            hub = await asyncio.shield(task)
            if not hub.closed:
                return hub
            # Closed between lookup and use; the done callback or _close_hub forgot it.
            if self._hubs.get(session_id) is task:
                del self._hubs[session_id]

    async def _open(self, session_id: str) -> CastHub:
        cell = await self._sessions.resolve(session_id)
        hub = await CastHub.open(session_id, cell, self._http)
        try:
            self._sessions.attach(hub, cell, session_id)
        except GatewayError:
            await hub.close(1000, "session ended")
            raise
        return hub

    def _forget_failed(self, session_id: str, task: asyncio.Task[CastHub]) -> None:
        if (task.cancelled() or task.exception()) and self._hubs.get(session_id) is task:
            del self._hubs[session_id]

    async def _close_hub(self, hub: CastHub, code: int, message: str) -> None:
        task = self._hubs.get(hub.session_id)
        if task is not None and task.done() and not task.exception() and task.result() is hub:
            del self._hubs[hub.session_id]
        self._sessions.detach(hub, hub.session_id)
        await hub.close(code, message)

    async def _handle(self, hub: CastHub, viewer: CastViewer, raw: str) -> None:
        try:
            message: Any = json.loads(raw)
        except json.JSONDecodeError:
            raise InvalidRequest("cast messages are JSON objects") from None
        if not isinstance(message, dict):
            raise InvalidRequest("cast messages are JSON objects")
        kind = message.get("type")
        if kind == "lock":
            holder = message.get("holder") or ""
            if not isinstance(holder, str):
                raise InvalidRequest("holder must be a string")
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
