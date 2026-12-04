"""A small CDP client for the gateway's own use: soft reset and the screencast."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
from collections.abc import Callable
from typing import Any, Self

import aiohttp

from ..models import Cell
from .discovery import browser_ws_url, connect_ws

log = logging.getLogger(__name__)

# (method, params, flattened sessionId or None)
EventHandler = Callable[[str, dict[str, Any], str | None], None]


class CdpError(Exception):
    """A command failed, or the connection closed before it answered."""


class CdpConnection:
    def __init__(self, ws: aiohttp.ClientWebSocketResponse, on_event: EventHandler | None) -> None:
        self._ws = ws
        self._on_event = on_event
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._reader = asyncio.create_task(self._read(), name="cdp-client-read")

    @classmethod
    async def connect(
        cls, http: aiohttp.ClientSession, cell: Cell, on_event: EventHandler | None = None
    ) -> Self:
        ws = await connect_ws(http, await browser_ws_url(http, cell))
        return cls(ws, on_event)

    @property
    def closed(self) -> bool:
        return self._reader.done()

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        if self.closed:
            raise CdpError("connection closed")
        message_id = next(self._ids)
        message: dict[str, Any] = {"id": message_id, "method": method, "params": params or {}}
        if session_id is not None:
            message["sessionId"] = session_id
        reply = asyncio.get_running_loop().create_future()
        self._pending[message_id] = reply
        try:
            await self._ws.send_str(json.dumps(message))
            async with asyncio.timeout(timeout):
                return await reply
        except (aiohttp.ClientError, ConnectionError, TimeoutError) as exc:
            raise CdpError(f"{method}: {type(exc).__name__}") from exc
        finally:
            self._pending.pop(message_id, None)

    async def close(self) -> None:
        await self._ws.close()
        self._reader.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._reader

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    async def _read(self) -> None:
        try:
            async for msg in self._ws:
                if msg.type is not aiohttp.WSMsgType.TEXT:
                    continue
                data = json.loads(msg.data)
                if "id" in data:
                    reply = self._pending.get(data["id"])
                    if reply is None or reply.done():
                        continue
                    if "error" in data:
                        reply.set_exception(CdpError(data["error"].get("message", "error")))
                    else:
                        reply.set_result(data.get("result") or {})
                elif self._on_event is not None:
                    try:
                        self._on_event(
                            data.get("method", ""), data.get("params") or {}, data.get("sessionId")
                        )
                    except Exception:
                        log.exception("CDP event handler failed")
        finally:
            for reply in self._pending.values():
                if not reply.done():
                    reply.set_exception(CdpError("connection closed"))


async def soft_reset(http: aiohttp.ClientSession, cell: Cell, timeout: float = 10.0) -> None:
    """Leave the browser with a single blank tab for the next session (retain policy)."""
    async with asyncio.timeout(timeout), await CdpConnection.connect(http, cell) as cdp:
        targets = (await cdp.send("Target.getTargets"))["targetInfos"]
        blank = await cdp.send("Target.createTarget", {"url": "about:blank"})
        for target in targets:
            if target["type"] == "page" and target["targetId"] != blank["targetId"]:
                with contextlib.suppress(CdpError):  # the page may close on its own meanwhile
                    await cdp.send("Target.closeTarget", {"targetId": target["targetId"]})
