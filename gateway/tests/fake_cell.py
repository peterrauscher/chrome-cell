"""An in-process stand-in for a cell: Chrome's DevTools port and the KasmVNC desktop.

Like Chrome it rejects a Host that is neither an IP nor localhost and any WebSocket handshake
carrying `Origin` (the image does not pass --remote-allow-origins). It answers /json/version
and /json/list, serves browser- and page-level WebSockets that record every frame, and on
`Browser.close` drops every socket and comes back as a new browser process (a new id, one blank
page, no cookies) once `restart_gate` is open. The desktop part records the headers of every
request and offers an echoing WebSocket.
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

FRONTEND_HTML = "<title>DevTools (fake cell frontend)</title>"
APPSPOT = "https://chrome-devtools-frontend.appspot.com/serve_rev/@abc/inspector.html"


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
    def __init__(self, host: str = "::1") -> None:
        # Not the test client's 127.0.0.1: the gateway refuses requests from cell addresses.
        self.host = host
        self.browser_id = str(uuid.uuid4())
        self.pages: list[Page] = [Page(str(uuid.uuid4()))]
        self.cookies: set[str] = set()
        self.connections: list[Connection] = []
        self.received = asyncio.Condition()
        self.closes = 0
        self.up = True
        # Open: a closed browser comes back at once. Clear it to keep the browser down.
        self.restart_gate = asyncio.Event()
        self.restart_gate.set()
        # Clear it to hold DevTools WebSocket handshakes, as a paused cell does.
        self.handshake_gate = asyncio.Event()
        self.handshake_gate.set()
        self.handshakes_held = 0
        self.desktop_requests: list[web.Request] = []
        self._sessions = itertools.count(1)
        self._sockets: set[web.WebSocketResponse] = set()
        self._restart: asyncio.Task[None] | None = None
        self._floods: set[asyncio.Task[None]] = set()
        self.app = web.Application()
        self.app.router.add_get("/json/version", self._version)
        self.app.router.add_get("/json/list", self._list)
        self.app.router.add_get("/json", self._list)
        self.app.router.add_get("/devtools/inspector.html", self._frontend)
        self.app.router.add_get("/devtools/{kind}/{id}", self._socket)
        self.app.router.add_route("*", "/desktop/{rest:.*}", self._desktop)
        self.server = TestServer(self.app, host=host)

    @property
    def address(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{host}:{self.server.port}"

    async def start(self) -> None:
        await self.server.start_server()

    async def close(self) -> None:
        for task in (self._restart, *self._floods):
            if task is not None:
                task.cancel()
        await self.server.close()

    def agent_frames(self) -> list[str]:
        """Frames on every DevTools connection but the gateway's own restart requests."""
        return [
            frame
            for conn in self.connections
            if "Browser.close" not in conn.methods()
            for frame in conn.frames
        ]

    async def wait_for_frames(self, count: int, timeout: float = 2.0) -> list[str]:
        async with asyncio.timeout(timeout), self.received:
            await self.received.wait_for(lambda: len(self.agent_frames()) >= count)
        return self.agent_frames()

    async def broadcast(self, event: dict[str, Any]) -> None:
        """Send a browser-originated event on every open DevTools socket."""
        for ws in list(self._sockets):
            await ws.send_str(json.dumps(event))

    async def crash(self) -> None:
        """Drop every DevTools socket, as a dying browser does."""
        for ws in list(self._sockets):
            await ws.close()

    async def _version(self, request: web.Request) -> web.Response:
        if not self.up:
            return web.Response(status=502, text="browser is starting")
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
        if not self.up:
            return web.Response(status=502, text="browser is starting")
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
            "devtoolsFrontendUrl": f"{APPSPOT}?ws=localhost/devtools/page/{page.id}",
        }

    async def _socket(self, request: web.Request) -> web.StreamResponse:
        if not self.up or not _host_ok(request):
            return web.Response(status=500, text="Host header is specified and is not an IP")
        if "Origin" in request.headers:
            return web.Response(status=403, text="Rejected an incoming WebSocket connection")
        if not self.handshake_gate.is_set():
            self.handshakes_held += 1
            await self.handshake_gate.wait()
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
        if method == "Browser.close":
            self._begin_restart()
            return
        if method == "Fake.flood":
            self._flood(ws)
        if method == "Target.getTargets":
            result = {"targetInfos": [self._info(page) for page in self.pages]}
        elif method == "Target.createTarget":
            page = Page(str(uuid.uuid4()), params.get("url", "about:blank"))
            self.pages.append(page)
            result = {"targetId": page.id}
        elif method == "Target.closeTarget":
            self.pages = [p for p in self.pages if p.id != params["targetId"]]
            result = {"success": True}
        elif method == "Network.setCookie":
            self.cookies.add(params["name"])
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

    def _flood(self, ws: web.WebSocketResponse) -> None:
        """Stream big events to `ws` until it closes, as a busy page does."""

        async def flood() -> None:
            event = json.dumps({"method": "Network.dataReceived", "params": {"x": "y" * 60_000}})
            try:
                while not ws.closed:
                    await ws.send_str(event)
            except (ConnectionError, RuntimeError):
                pass

        self._floods.add(asyncio.get_running_loop().create_task(flood()))

    def _begin_restart(self) -> None:
        self.closes += 1
        self.up = False
        self._restart = asyncio.get_running_loop().create_task(self._come_back())

    async def _come_back(self) -> None:
        await self.crash()
        await self.restart_gate.wait()
        self.browser_id = str(uuid.uuid4())
        self.pages = [Page(str(uuid.uuid4()))]
        self.cookies = set()
        self.up = True

    async def _frontend(self, request: web.Request) -> web.StreamResponse:
        response = web.Response(text=FRONTEND_HTML, content_type="text/html")
        response.headers["Service-Worker-Allowed"] = "/"
        return response

    async def _desktop(self, request: web.Request) -> web.StreamResponse:
        self.desktop_requests.append(request)
        if request.headers.get("Upgrade", "").lower() == "websocket":
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                if msg.type is WSMsgType.TEXT and msg.data == "flood":
                    self._flood(ws)
                elif msg.type is WSMsgType.TEXT:
                    await ws.send_str(msg.data)
            return ws
        response = web.json_response({"path": request.path, "query": request.query_string})
        response.set_cookie("kasm", "viewer-" + request.headers.get("X-Viewer", "?"))
        response.headers["Service-Worker-Allowed"] = "/"
        return response

    @staticmethod
    def _info(page: Page) -> dict[str, Any]:
        return {"targetId": page.id, "type": "page", "url": page.url, "attached": False}
