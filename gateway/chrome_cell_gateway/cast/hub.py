"""Live screencast of a session's browser, shared by every dashboard viewer on this gateway."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import deque
from collections.abc import Callable
from typing import Any

import aiohttp
from aiohttp import web

from ..cdp import CdpConnection, CdpError, fetch_json
from ..errors import GatewayError
from ..models import Cell, LockOwner
from .input import InvalidInput, key_params, mouse_params

log = logging.getLogger(__name__)

SessionRenderer = Callable[[Cell], dict[str, Any]]

_SCREENCAST = {"format": "jpeg", "quality": 60, "maxWidth": 1920, "maxHeight": 1080}


class CastViewer:
    """One dashboard socket. Control messages queue; frames overwrite, so a slow viewer skips
    frames instead of buffering them. Messages queue until `start()` after the upgrade."""

    def __init__(self, ws: web.WebSocketResponse, render: SessionRenderer) -> None:
        self.ws = ws
        self._render = render
        self._controls: deque[str] = deque()
        self._frame: str | None = None
        self._wake = asyncio.Event()
        self._writer: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._writer = asyncio.create_task(self._write(), name="cast-viewer-write")

    def send(self, message: dict[str, Any]) -> None:
        self._controls.append(json.dumps(message))
        self._wake.set()

    def send_session(self, kind: str, cell: Cell) -> None:
        self.send({"type": kind, "session": self._render(cell)})

    def send_error(self, code: str, message: str) -> None:
        self.send({"type": "error", "error": {"code": code, "message": message}})

    def offer_frame(self, frame: str) -> None:
        self._frame = frame
        self._wake.set()

    async def close(self, code: int, message: str) -> None:
        if self._writer is not None:
            self._writer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._writer
        if self.ws.prepared:
            await self.ws.close(code=code, message=message.encode())

    async def _write(self) -> None:
        try:
            while True:
                await self._wake.wait()
                self._wake.clear()
                while self._controls:
                    await self.ws.send_str(self._controls.popleft())
                if self._frame is not None:
                    frame, self._frame = self._frame, None
                    await self.ws.send_str(frame)
        except (ConnectionError, aiohttp.ClientError) as exc:
            log.debug("cast viewer write failed: %r", exc)


class CastHub:
    """A SessionSocket owning one browser-level CDP connection for the screencast.

    It follows the page a human would look at: the most recently opened page, and when that
    one closes, the first page of /json/list (Chrome orders it by last activation).
    """

    def __init__(
        self, session_id: str, cell: Cell, http: aiohttp.ClientSession, cdp: CdpConnection
    ) -> None:
        self.session_id = session_id
        self.cell = cell
        self._http = http
        self._cdp = cdp
        self._viewers: set[CastViewer] = set()
        self._target: str | None = None
        self._page_session: str | None = None
        self._want: str | None = None
        self._wake = asyncio.Event()
        self._tasks: set[asyncio.Task[None]] = set()
        self._follower = asyncio.create_task(self._follow(), name="cast-follow")
        self.closed = False
        # setDiscoverTargets replays every existing page as "created"; their order says
        # nothing about which one is in front, so the first pick comes from /json/list.
        self._discovered = False

    @classmethod
    async def open(cls, session_id: str, cell: Cell, http: aiohttp.ClientSession) -> CastHub:
        hub: CastHub | None = None

        def on_event(method: str, params: dict[str, Any], session: str | None) -> None:
            if hub is not None:
                hub._on_event(method, params, session)

        cdp = await CdpConnection.connect(http, cell, on_event)
        hub = cls(session_id, cell, http, cdp)
        try:
            await cdp.send("Target.setDiscoverTargets", {"discover": True})
        except CdpError:
            await hub.close(1011, "browser unavailable")
            raise
        hub._discovered = True
        hub._follow_target(None)
        return hub

    @property
    def viewers(self) -> set[CastViewer]:
        return self._viewers

    def add(self, viewer: CastViewer) -> None:
        self._viewers.add(viewer)
        viewer.send_session("hello", self.cell)

    def session_changed(self, cell: Cell) -> None:
        self.cell = cell
        for viewer in self._viewers:
            viewer.send_session("session", cell)

    async def close(self, code: int, message: str) -> None:
        if self.closed:
            return
        self.closed = True
        self._follower.cancel()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(self._follower, *self._tasks, return_exceptions=True)
        await self._cdp.close()
        await asyncio.gather(*(viewer.close(code, message) for viewer in self._viewers))

    async def dispatch(self, message: dict[str, Any]) -> None:
        """Apply one input message; ignored unless a human holds the lock."""
        lease = self.cell.session
        if lease is None or lease.lock is not LockOwner.HUMAN or self._page_session is None:
            return
        kind = message.get("kind")
        if kind == "mouse":
            method, params = "Input.dispatchMouseEvent", mouse_params(message)
        elif kind == "key":
            method, params = "Input.dispatchKeyEvent", key_params(message)
        else:
            raise InvalidInput(f"unknown input kind {kind!r}")
        with contextlib.suppress(CdpError):  # the page may be navigating or gone
            await self._cdp.send(method, params, session_id=self._page_session)

    def _on_event(self, method: str, params: dict[str, Any], session: str | None) -> None:
        match method:
            case "Page.screencastFrame" if session == self._page_session:
                frame = json.dumps(
                    {"type": "frame", "data": params["data"], "metadata": params.get("metadata")}
                )
                for viewer in self._viewers:
                    viewer.offer_frame(frame)
                self._spawn(self._ack(session, params["sessionId"]))
            case "Target.targetCreated" if (
                self._discovered and params["targetInfo"]["type"] == "page"
            ):
                self._follow_target(params["targetInfo"]["targetId"])
            case "Target.targetDestroyed" if params["targetId"] == self._target:
                self._follow_target(None)
            case "Target.detachedFromTarget" if params.get("sessionId") == self._page_session:
                self._target = self._page_session = None
                self._follow_target(None)

    def _follow_target(self, target: str | None) -> None:
        self._want = target
        self._wake.set()

    async def _follow(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            target = self._want
            try:
                if target is None:
                    target = await self._most_recent_page()
                if target is not None and target != self._target:
                    await self._switch(target)
            except (CdpError, GatewayError) as exc:
                log.info(
                    "screencast could not follow page",
                    extra={"fields": {"session": self.session_id, "error": str(exc)}},
                )

    async def _most_recent_page(self) -> str | None:
        targets = await fetch_json(self._http, self.cell, "/json/list")
        return next((t["id"] for t in targets if t.get("type") == "page"), None)

    async def _switch(self, target: str) -> None:
        old = self._page_session
        self._target, self._page_session = target, None
        if old is not None:
            with contextlib.suppress(CdpError):
                await self._cdp.send("Target.detachFromTarget", {"sessionId": old})
        attached = await self._cdp.send(
            "Target.attachToTarget", {"targetId": target, "flatten": True}
        )
        session = attached["sessionId"]
        self._page_session = session
        await self._cdp.send("Page.enable", session_id=session)
        await self._cdp.send("Page.startScreencast", _SCREENCAST, session_id=session)
        log.debug("screencast following %s", target, extra={"fields": {"session": self.session_id}})

    async def _ack(self, session: str | None, frame: int) -> None:
        with contextlib.suppress(CdpError):
            await self._cdp.send(
                "Page.screencastFrameAck", {"sessionId": frame}, session_id=session
            )

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
