"""Serve the app until SIGTERM or SIGINT, then shut down within the pod's grace period.

Timeline after the first signal (Kubernetes mode; static mode skips step 1):
1. Lame duck, LAME_DUCK_SECONDS (5): /readyz answers 503 so Services and ingresses stop
   sending new connections here; everything else is served normally.
2. Gateway.shut_down: every new request gets 503 `shutting_down` with `Connection: close`,
   waiting acquires end the same way, WebSockets close within closing.CLOSE_SECONDS (2).
3. aiohttp stops listening and closes idle keep-alive connections. Handlers still running
   get SHUTDOWN_TIMEOUT (6) seconds, then are cancelled, and aiohttp waits up to as long
   again for them to unwind.
4. Cleanup: running releases get sessions.stop's grace (5), then the store and clients close.
Worst case 5 + 2 + 6 + 6 + 5 = 24 s, inside the Deployment's 30 s termination grace.
A second signal during the lame duck skips the rest of it; later ones are ignored.
"""

from __future__ import annotations

import asyncio
import logging
import signal

from aiohttp import web

from . import logs
from .web.state import GATEWAY, Gateway

log = logging.getLogger(__name__)

LAME_DUCK_SECONDS = 5.0
SHUTDOWN_TIMEOUT = 6.0


async def serve(app: web.Application, host: str, port: int, *, lame_duck: float) -> None:
    loop = asyncio.get_running_loop()
    signals: asyncio.Queue[signal.Signals] = asyncio.Queue()
    # Installed for the whole run: a signal arriving during cleanup is ignored, never fatal.
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, signals.put_nowait, sig)
    runner = web.AppRunner(
        app,
        handle_signals=False,
        access_log=logging.getLogger("chrome_cell_gateway.access"),
        access_log_class=logs.AccessLogger,
        shutdown_timeout=SHUTDOWN_TIMEOUT,
    )
    try:
        await runner.setup()
        try:
            await web.TCPSite(runner, host, port).start()
            log.info("listening", extra={"fields": {"host": host, "port": port}})
            await _until_terminated(app[GATEWAY], signals, lame_duck)
        finally:
            await runner.cleanup()
            log.info("stopped")
    finally:
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(sig)


async def _until_terminated(
    gateway: Gateway, signals: asyncio.Queue[signal.Signals], lame_duck: float
) -> None:
    received = await signals.get()
    gateway.drain()
    log.info(
        "shutting down",
        extra={"fields": {"signal": received.name, "lameDuckSeconds": lame_duck}},
    )
    if lame_duck > 0:
        try:
            async with asyncio.timeout(lame_duck):
                await signals.get()  # a second signal cuts the lame duck short
        except TimeoutError:
            pass
    await gateway.shut_down()
