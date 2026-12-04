"""Relays one agent's CDP WebSocket to the cell, holding agent frames while a human drives."""

from __future__ import annotations

import asyncio
import logging
from collections import deque

import aiohttp
from aiohttp import WSMsgType, web

from ..closing import close_within
from ..models import Cell, LockOwner

log = logging.getLogger(__name__)

# Frames travel as (opcode, payload bytes): both sockets run with decode_text=False, so text is
# relayed byte for byte, never decoded and re-encoded.
Frame = tuple[WSMsgType, bytes]

# 1013 "Try Again Later": the agent sent more than we hold while the human has control.
CLOSE_BUFFER_FULL = 1013
CLOSE_INTERNAL = 1011


def forwardable_close_code(code: int | None) -> int | None:
    """A received close code that may be sent on (RFC 6455 §7.4), else None."""
    if code is None or code in (1004, 1005, 1006, 1015):
        return None
    if 1000 <= code <= 1014 or 3000 <= code <= 4999:
        return code
    return None


class PauseOverflow(Exception):
    pass


class PauseBuffer:
    """FIFO between the agent reader and the browser writer.

    Unpaused it passes frames of any size and only bounds how many wait (backpressure).
    Paused it holds at most `max_frames` frames and `max_bytes` payload bytes, the first frame
    included; one more raises PauseOverflow.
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
        while not self._paused and len(self._frames) >= self._max_frames:
            self._writable.clear()
            await self._writable.wait()
        if self._paused and (
            len(self._frames) >= self._max_frames or self._bytes + len(frame[1]) > self._max_bytes
        ):
            raise PauseOverflow
        self._frames.append(frame)
        self._bytes += len(frame[1])
        self._readable.set()

    async def get(self) -> Frame:
        while self._paused or not self._frames:
            self._readable.clear()
            await self._readable.wait()
        frame = self._frames.popleft()
        self._bytes -= len(frame[1])
        self._writable.set()
        return frame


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
        self._agent_code: int | None = None
        self._agent_message = b""
        self._upstream_code: int | None = None
        self._stop = asyncio.Event()
        self._finished = asyncio.Event()

    @property
    def close_code(self) -> int | None:
        """The code the agent was closed with by the gateway; None if the agent hung up."""
        return self._agent_code

    def session_changed(self, cell: Cell) -> None:
        session = cell.session
        self._buffer.set_paused(session is not None and session.lock is LockOwner.HUMAN)

    async def close(self, code: int, message: str) -> None:
        self._request_close(code, message)
        await self._finished.wait()

    def _request_close(self, code: int, message: str) -> None:
        if self._agent_code is None:
            self._agent_code = code
            self._agent_message = message.encode()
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
            try:
                for pump in pumps:
                    pump.cancel()
                for result in await asyncio.gather(*pumps, return_exceptions=True):
                    if isinstance(result, Exception):
                        log.debug("CDP pump ended: %r", result)
                await close_within(self._upstream, code=self._upstream_code or 1000)
                await close_within(
                    self._agent, code=self._agent_code or 1000, message=self._agent_message
                )
            finally:
                self._finished.set()

    async def _agent_to_buffer(self) -> None:
        async for msg in self._agent:
            if msg.type not in (WSMsgType.TEXT, WSMsgType.BINARY):
                continue
            try:
                await self._buffer.put((msg.type, msg.data))
            except PauseOverflow:
                self._request_close(
                    CLOSE_BUFFER_FULL, "agent buffer full while a human holds the lock"
                )
                return
        # The agent hung up: pass its close code on to the browser.
        self._upstream_code = forwardable_close_code(self._agent.close_code)

    async def _buffer_to_browser(self) -> None:
        while True:
            opcode, payload = await self._buffer.get()
            await self._upstream.send_frame(payload, opcode)

    async def _browser_to_agent(self) -> None:
        async for msg in self._upstream:
            if msg.type in (WSMsgType.TEXT, WSMsgType.BINARY):
                await self._agent.send_frame(msg.data, msg.type)
        code = forwardable_close_code(self._upstream.close_code)
        if code is not None:
            self._request_close(code, "browser closed the connection")
        else:
            self._request_close(CLOSE_INTERNAL, "browser connection lost")
