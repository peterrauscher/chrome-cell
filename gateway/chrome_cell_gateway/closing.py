"""Closing a WebSocket must never hang a release or a shutdown.

A peer that stopped reading keeps aiohttp's close waiting on a full send buffer, and a send
that was cancelled mid-drain makes every later wait on that socket fail with CancelledError.
So every close here is bounded, and a socket that does not close in time has its transport
aborted.
"""

from __future__ import annotations

import asyncio
import logging
import socket

import aiohttp
from aiohttp import web

log = logging.getLogger(__name__)

CLOSE_SECONDS = 2.0


async def close_within(
    ws: web.WebSocketResponse | aiohttp.ClientWebSocketResponse,
    *,
    code: int = 1000,
    message: bytes = b"",
) -> None:
    """Close `ws` politely if that takes at most CLOSE_SECONDS, else cut its connection."""
    try:
        async with asyncio.timeout(CLOSE_SECONDS):
            await ws.close(code=code, message=message)
        return
    except TimeoutError:
        pass
    except asyncio.CancelledError:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise  # we are being cancelled ourselves, not seeing the socket's leftover state
    except (aiohttp.ClientError, ConnectionError, RuntimeError) as exc:
        log.debug("closing a WebSocket failed: %r", exc)
    # aiohttp exposes the transport only through extra info; shutting the socket down makes
    # the event loop drop the connection and its unsent buffer.
    sock = ws.get_extra_info("socket")
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError as exc:
            log.debug("cutting a WebSocket failed: %r", exc)
