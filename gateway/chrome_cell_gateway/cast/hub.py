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
from ..closing import close_within
from ..errors import GatewayError
from ..models import Cell, LockOwner
from .input import InvalidInput, key_params, mouse_params

log = logging.getLogger(__name__)

SessionRenderer = Callable[[Cell], dict[str, Any]]

_SCREENCAST = {"format": "jpeg", "quality": 60, "maxWidth": 1920, "maxHeight": 1080}
# Control messages a viewer may have pending before it counts as not keeping up.
_MAX_PENDING_CONTROLS = 32
CLOSE_TOO_SLOW = 1013
CLOSE_BROWSER_GONE = 1011


class CastViewer:
    """One dashboard socket.

    Frames and session updates overwrite their pending predecessor, so a slow viewer skips
    them instead of buffering. Other control messages queue, boundedly: a viewer that lets
    too many pile up is closed. Nothing is written before `start()`, after the upgrade.
    """

    def __init__(self, ws: web.WebSocketResponse, render: SessionRenderer) -> None:
        self.ws = ws
        self._render = render
        self._controls: deque[str] = deque()
        self._session: str | None = None
        self._frame: str | None = None
        self._overflow = False
        self._wake = asyncio.Event()
        self._writer: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._writer = asyncio.create_task(self._write(), name="cast-viewer-write")

    def send(self, message: dict[str, Any]) -> None:
        if len(self._controls) >= _MAX_PENDING_CONTROLS:
            self._overflow = True
        else:
            self._controls.append(json.dumps(message))
        self._wake.set()

    def send_hello(self, cell: Cell) -> None:
        self.send({"type": "hello", "session": self._render(cell)})

    def send_session(self, cell: Cell) -> None:
        self._session = json.dumps({"type": "session", "session": self._render(cell)})
        self._wake.set()

    def send_error(self, code: str, message: str) -> None:
        self.send({"type": "error", "error": {"code": code, "message": message}})

    def offer_frame(self, frame: str) -> None:
        self._frame = frame
        self._wake.set()

    async def close(self, code: int, message: str) -> None:
        if self._writer is not None and self._writer is not asyncio.current_task():
            self._writer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._writer
        if self.ws.prepared:
            await close_within(self.ws, code=code, message=message.encode())

    async def _write(self) -> None:
        try:
            while True:
                await self._wake.wait()
                self._wake.clear()
                if self._overflow:
                    await close_within(self.ws, code=CLOSE_TOO_SLOW, message=b"viewer too slow")
                    return
                while self._controls:
                    await self.ws.send_str(self._controls.popleft())
                if self._session is not None:
                    message, self._session = self._session, None
                    await self.ws.send_str(message)
                if self._frame is not None:
                    frame, self._frame = self._frame, None
                    await self.ws.send_str(frame)
        except (ConnectionError, aiohttp.ClientError) as exc:
            log.debug("cast viewer write failed: %r", exc)


class CastHub:
    """A SessionSocket owning one browser-level CDP connection for the screencast.

    It shows the most recently created page; when that one closes it falls back to the first
    page of /json/list. If the browser connection ends, the hub closes itself and its viewers,
    which reconnect to a fresh hub.
    """

    def __init__(
        self,
        session_id: str,
        cell: Cell,
        http: aiohttp.ClientSession,
        on_closed: Callable[[CastHub], None],
    ) -> None:
        self.session_id = session_id
        self.cell = cell
        self.closed = False
        self._http = http
        self._on_closed = on_closed
        self._cdp: CdpConnection | None = None
        self._viewers: set[CastViewer] = set()
        self._target: str | None = None
        self._page_session: str | None = None
        self._want: str | None = None
        # setDiscoverTargets replays every existing page as "created"; their order says
        # nothing about which one is in front, so the first pick comes from /json/list.
        self._discovered = False
        self._wake = asyncio.Event()
        self._tasks: set[asyncio.Task[None]] = set()
        self._follower: asyncio.Task[None] | None = None
        self._closing: asyncio.Task[None] | None = None

    async def open(self) -> None:
        """Connect to the browser. On failure or cancellation nothing stays open."""
        try:
            self._cdp = await CdpConnection.connect(
                self._http, self.cell, self._on_event, self._on_cdp_closed
            )
            self._follower = asyncio.create_task(self._follow(), name="cast-follow")
            await self._cdp.send("Target.setDiscoverTargets", {"discover": True})
        except BaseException:
            await self.close(CLOSE_BROWSER_GONE, "browser unavailable")
            raise
        self._discovered = True
        self._follow_target(None)

    @property
    def viewers(self) -> set[CastViewer]:
        return self._viewers

    def add(self, viewer: CastViewer) -> None:
        self._viewers.add(viewer)
        viewer.send_hello(self.cell)

    def session_changed(self, cell: Cell) -> None:
        self.cell = cell
        for viewer in self._viewers:
            viewer.send_session(cell)

    async def close(self, code: int, message: str) -> None:
        """Idempotent; every caller returns once the hub and its viewers are closed."""
        if self._closing is None:
            self._closing = asyncio.ensure_future(self._close(code, message))
        await asyncio.shield(self._closing)

    async def _close(self, code: int, message: str) -> None:
        self.closed = True
        tasks = [t for t in (self._follower, *self._tasks) if t is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._cdp is not None:
            await self._cdp.close()
        await asyncio.gather(
            *(viewer.close(code, message) for viewer in self._viewers), return_exceptions=True
        )
        self._on_closed(self)

    async def dispatch(self, message: dict[str, Any]) -> None:
        """Apply one input message; ignored unless a human holds the lock."""
        lease = self.cell.session
        page = self._page_session
        if lease is None or lease.lock is not LockOwner.HUMAN or page is None:
            return
        kind = message.get("kind")
        if kind == "mouse":
            method, params = "Input.dispatchMouseEvent", mouse_params(message)
        elif kind == "key":
            method, params = "Input.dispatchKeyEvent", key_params(message)
        else:
            raise InvalidInput(f"unknown input kind {kind!r}")
        if self._cdp is None:
            return
        with contextlib.suppress(CdpError):  # the page may be navigating or gone
            await self._cdp.send(method, params, session_id=page)

    def _on_cdp_closed(self) -> None:
        if self._closing is None:
            log.info("cast lost its browser connection", extra={"fields": self._fields()})
            self._closing = asyncio.ensure_future(
                self._close(CLOSE_BROWSER_GONE, "browser connection lost")
            )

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
            except (CdpError, GatewayError, KeyError, TypeError) as exc:
                log.info(
                    "screencast could not follow page",
                    extra={"fields": {**self._fields(), "error": str(exc)}},
                )

    async def _most_recent_page(self) -> str | None:
        targets = await fetch_json(self._http, self.cell, "/json/list")
        return next((t["id"] for t in targets if t.get("type") == "page"), None)

    async def _switch(self, target: str) -> None:
        if self._cdp is None:
            return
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

    async def _ack(self, session: str | None, frame: int) -> None:
        if self._cdp is None:
            return
        with contextlib.suppress(CdpError):
            await self._cdp.send(
                "Page.screencastFrameAck", {"sessionId": frame}, session_id=session
            )

    def _fields(self) -> dict[str, str]:
        return {"session": self.session_id, "cell": self.cell.name}

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
