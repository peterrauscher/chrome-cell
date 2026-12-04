"""An in-process stand-in for a cell's CDP port (9223).

Like Chrome it rejects a Host that is neither an IP nor localhost, answers /json/version and
/json/list, and serves browser- and page-level WebSockets that record every frame. Target and
Page commands get plausible answers; everything else is acknowledged with an empty result.
"""

from __future__ import annotations

import asyncio
import ipaddress
import itertools
import json
import uuid
from dataclasses import dataclass, field
from typing import Any

from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestServer


@dataclass
class Page:
    id: str
    url: str = "about:blank"


@dataclass
class Connection:
    path: str
    frames: list[str] = field(default_factory=list)

    def methods(self) -> list[str]:
        return [json.loads(frame).get("method", "") for frame in self.frames]


def _host_ok(request: web.Request) -> bool:
    host = request.headers.get("Host", "").rsplit(":", 1)[0].strip("[]")
    if host == "localhost":
        return True
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


class FakeCell:
    def __init__(self) -> None:
        self.browser_id = str(uuid.uuid4())
        self.pages: list[Page] = [Page(str(uuid.uuid4()))]
        self.connections: list[Connection] = []
        self.received = asyncio.Condition()
        self._sessions = itertools.count(1)
        self._sockets: set[web.WebSocketResponse] = set()
        self.app = web.Application()
        self.app.router.add_get("/json/version", self._version)
        self.app.router.add_get("/json/list", self._list)
        self.app.router.add_get("/json", self._list)
        self.app.router.add_get("/devtools/{kind}/{id}", self._socket)
        self.server = TestServer(self.app)

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.server.port}"

    async def start(self) -> None:
        await self.server.start_server()

    async def close(self) -> None:
        await self.server.close()

    def agent_frames(self) -> list[str]:
        """Frames from every connection except the gateway's own (cast, reset)."""
        return [frame for conn in self.connections for frame in conn.frames]

    async def wait_for_frames(self, count: int, timeout: float = 2.0) -> list[str]:
        async with asyncio.timeout(timeout), self.received:
            await self.received.wait_for(lambda: len(self.agent_frames()) >= count)
        return self.agent_frames()

    async def broadcast(self, event: dict[str, Any]) -> None:
        """Send a browser-originated event on every open DevTools socket."""
        for ws in list(self._sockets):
            await ws.send_str(json.dumps(event))

    async def _version(self, request: web.Request) -> web.Response:
        if not _host_ok(request):
            return web.Response(status=500, text="Host header is specified and is not an IP")
        return web.json_response(
            {
                "Browser": "Chrome/140.0.0.0",
                "Protocol-Version": "1.3",
                "webSocketDebuggerUrl": f"ws://localhost/devtools/browser/{self.browser_id}",
            }
        )

    async def _list(self, request: web.Request) -> web.Response:
        if not _host_ok(request):
            return web.Response(status=500, text="Host header is specified and is not an IP")
        return web.json_response([self._target_json(page) for page in reversed(self.pages)])

    def _target_json(self, page: Page) -> dict[str, Any]:
        return {
            "id": page.id,
            "type": "page",
            "url": page.url,
            "title": page.url,
            "webSocketDebuggerUrl": f"ws://localhost/devtools/page/{page.id}",
            "devtoolsFrontendUrl": f"/devtools/inspector.html?ws=localhost/devtools/page/{page.id}",
        }

    async def _socket(self, request: web.Request) -> web.StreamResponse:
        if not _host_ok(request):
            return web.Response(status=500, text="Host header is specified and is not an IP")
        ws = web.WebSocketResponse(max_msg_size=0)
        await ws.prepare(request)
        conn = Connection(request.path)
        self.connections.append(conn)
        self._sockets.add(ws)
        try:
            async for msg in ws:
                if msg.type is not WSMsgType.TEXT:
                    continue
                async with self.received:
                    conn.frames.append(msg.data)
                    self.received.notify_all()
                await self._answer(ws, json.loads(msg.data))
        finally:
            self._sockets.discard(ws)
        return ws

    async def _answer(self, ws: web.WebSocketResponse, message: dict[str, Any]) -> None:
        method = message.get("method", "")
        params = message.get("params") or {}
        session = message.get("sessionId")
        result: dict[str, Any] = {}
        before: list[dict[str, Any]] = []
        after: list[dict[str, Any]] = []
        if method == "Target.getTargets":
            result = {"targetInfos": [self._info(page) for page in self.pages]}
        elif method == "Target.createTarget":
            page = Page(str(uuid.uuid4()), params.get("url", "about:blank"))
            self.pages.append(page)
            result = {"targetId": page.id}
        elif method == "Target.closeTarget":
            self.pages = [p for p in self.pages if p.id != params["targetId"]]
            result = {"success": True}
        elif method == "Target.setDiscoverTargets":
            before = [
                {"method": "Target.targetCreated", "params": {"targetInfo": self._info(page)}}
                for page in self.pages
            ]
        elif method == "Target.attachToTarget":
            result = {"sessionId": f"S{next(self._sessions)}"}
        elif method == "Page.startScreencast":
            metadata = {"deviceWidth": 1280, "deviceHeight": 720, "offsetTop": 0}
            frame = {"data": "anBlZw==", "metadata": metadata, "sessionId": 1}
            after = [{"method": "Page.screencastFrame", "params": frame, "sessionId": session}]
        for event in before:
            await ws.send_str(json.dumps(event))
        if "id" in message:
            reply: dict[str, Any] = {"id": message["id"], "result": result}
            if session is not None:
                reply["sessionId"] = session
            await ws.send_str(json.dumps(reply))
        for event in after:
            await ws.send_str(json.dumps(event))

    @staticmethod
    def _info(page: Page) -> dict[str, Any]:
        return {"targetId": page.id, "type": "page", "url": page.url, "attached": False}
