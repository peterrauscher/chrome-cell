"""Relays one agent's CDP WebSocket to the cell, holding agent frames while a human drives."""

from __future__ import annotations

import asyncio
import logging
from collections import deque

import aiohttp
from aiohttp import WSMsgType, web

from ..models import Cell, LockOwner

log = logging.getLogger(__name__)

Frame = str | bytes

# 1013 "Try Again Later": the agent sent more than we hold while the human has control.
CLOSE_BUFFER_FULL = 1013
_RESERVED_CLOSE_CODES = {1005, 1006, 1015}


class PauseOverflow(Exception):
    pass


class PauseBuffer:
    """FIFO between the agent reader and the browser writer.

    Unpaused it is a short queue that applies backpressure. Paused it holds frames up to its
    limits; one more raises PauseOverflow. A single frame always fits, whatever its size.
    """

    def __init__(self, max_frames: int, max_bytes: int) -> None:
        self._max_frames = max_frames
        self._max_bytes = max_bytes
        self._frames: deque[Frame] = deque()
        self._bytes = 0
        self._paused = False
        # Both events only mean "state changed, re-check"; each side waits on its own.
        self._readable = asyncio.Event()
        self._writable = asyncio.Event()

    def set_paused(self, paused: bool) -> None:
        self._paused = paused
        self._readable.set()
        self._writable.set()

    async def put(self, frame: Frame) -> None:
        while not self._paused and not self._fits(frame):
            self._writable.clear()
            await self._writable.wait()
        if not self._fits(frame):
            raise PauseOverflow
        self._frames.append(frame)
        self._bytes += len(frame)
        self._readable.set()

    async def get(self) -> Frame:
        while self._paused or not self._frames:
            self._readable.clear()
            await self._readable.wait()
        frame = self._frames.popleft()
        self._bytes -= len(frame)
        self._writable.set()
        return frame

    def _fits(self, frame: Frame) -> bool:
        return not self._frames or (
            len(self._frames) < self._max_frames and self._bytes + len(frame) <= self._max_bytes
        )


class CdpProxy:
    """A SessionSocket: the session service pauses it on human lock and closes it on release."""

    def __init__(
        self,
        agent: web.WebSocketResponse,
        upstream: aiohttp.ClientWebSocketResponse,
        buffer: PauseBuffer,
    ) -> None:
        self._agent = agent
        self._upstream = upstream
        self._buffer = buffer
        self._close_code: int | None = None
        self._close_message = b""
        self._stop = asyncio.Event()

    @property
    def close_code(self) -> int | None:
        """The code the gateway closed the agent with; None when the agent hung up first."""
        return self._close_code

    def session_changed(self, cell: Cell) -> None:
        session = cell.session
        self._buffer.set_paused(session is not None and session.lock is LockOwner.HUMAN)

    async def close(self, code: int, message: str) -> None:
        if self._close_code is None:
            self._close_code = code
            self._close_message = message.encode()
        self._stop.set()

    async def run(self) -> None:
        pumps = [
            asyncio.create_task(self._agent_to_buffer(), name="cdp-agent-read"),
            asyncio.create_task(self._buffer_to_browser(), name="cdp-browser-write"),
            asyncio.create_task(self._browser_to_agent(), name="cdp-browser-read"),
            asyncio.create_task(self._stop.wait(), name="cdp-stop"),
        ]
        try:
            await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for pump in pumps:
                pump.cancel()
            for result in await asyncio.gather(*pumps, return_exceptions=True):
                if isinstance(result, Exception):
                    log.debug("CDP pump ended: %r", result)
            await self._upstream.close()
            await self._agent.close(code=self._close_code or 1000, message=self._close_message)

    async def _agent_to_buffer(self) -> None:
        async for msg in self._agent:
            if msg.type not in (WSMsgType.TEXT, WSMsgType.BINARY):
                continue
            try:
                await self._buffer.put(msg.data)
            except PauseOverflow:
                await self.close(
                    CLOSE_BUFFER_FULL, "agent buffer full while a human holds the lock"
                )
                return

    async def _buffer_to_browser(self) -> None:
        while True:
            frame = await self._buffer.get()
            if isinstance(frame, str):
                await self._upstream.send_str(frame)
            else:
                await self._upstream.send_bytes(frame)

    async def _browser_to_agent(self) -> None:
        async for msg in self._upstream:
            if msg.type is WSMsgType.TEXT:
                await self._agent.send_str(msg.data)
            elif msg.type is WSMsgType.BINARY:
                await self._agent.send_bytes(msg.data)
        code = self._upstream.close_code
        if code is not None and code not in _RESERVED_CLOSE_CODES:
            await self.close(code, "browser closed the connection")
        else:
            await self.close(1011, "browser connection lost")
