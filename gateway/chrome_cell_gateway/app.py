"""Wires settings, store, services and routes into an aiohttp application."""

from __future__ import annotations

import asyncio
import logging
import ssl
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import aiohttp
from aiohttp import web

from .cast import CastService
from .closing import close_within
from .config import Settings
from .metrics import Metrics
from .sessions import CLOSE_GOING_AWAY, SessionService
from .store import (
    CellStore,
    KubeApi,
    KubernetesCellStore,
    StaticCellStore,
    StaticEndpoints,
    TokenSource,
)
from .web import rest, streams
from .web.auth import auth_middleware, cell_peer_guard, no_referrer
from .web.errors import error_middleware
from .web.state import GATEWAY, Gateway, PauseLimits

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

# Builds the cell store once the app's HTTP client exists. Tests pass their own.
StoreFactory = Callable[[Settings, aiohttp.ClientSession], CellStore]


def default_store(settings: Settings, http: aiohttp.ClientSession) -> CellStore:
    if settings.cells is not None:
        return StaticCellStore(
            {
                name: StaticEndpoints(
                    cdp_address=f"{name}:{settings.cell_cdp_port}",
                    vnc_address=f"{name}:{settings.cell_vnc_port}",
                )
                for name in settings.cells
            },
            http,
        )
    kube = settings.kubernetes
    if kube is None:
        raise ValueError("settings carry neither CELLS nor Kubernetes settings")
    # The API client is the store's own: it trusts the cluster CA, the cell client plain HTTP.
    api = KubeApi(
        aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=kube.ca_file))
        ),
        kube.api_url,
        kube.namespace,
        TokenSource(kube.token_file),
    )
    return KubernetesCellStore(
        api, kube.selector, cdp_port=settings.cell_cdp_port, vnc_port=settings.cell_vnc_port
    )


def create_app(
    settings: Settings,
    *,
    store_factory: StoreFactory = default_store,
    pause_limits: PauseLimits | None = None,
    reap_interval: float = 5.0,
) -> web.Application:
    middlewares = [error_middleware, cell_peer_guard]
    if settings.token is not None:
        middlewares.append(auth_middleware(settings.token, settings.public_url))
    app = web.Application(
        middlewares=middlewares,
        client_max_size=1024 * 1024,
        handler_args={
            # Request bodies stay as sent, so the desktop proxy forwards them verbatim with
            # their Content-Encoding; the JSON API rejects compressed bodies instead.
            "auto_decompress": False,
            # A client that goes away cancels its handler: a waiting acquire must not go on to
            # claim a cell for nobody. Set here, not in run_app, so tests run the same way.
            "handler_cancellation": True,
        },
    )
    app.on_response_prepare.append(no_referrer)

    async def lifecycle(app: web.Application) -> AsyncIterator[None]:
        metrics = Metrics()
        http = aiohttp.ClientSession(
            # No pool limit: every proxied WebSocket holds one upstream connection for its life.
            connector=aiohttp.TCPConnector(limit=0),
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=10),
            # Shared by every client: it must never keep one client's cell cookies for another.
            cookie_jar=aiohttp.DummyCookieJar(),
        )
        store = store_factory(settings, http)
        sessions = SessionService(store, metrics, reap_interval=reap_interval)
        gateway = Gateway(
            settings=settings,
            metrics=metrics,
            pause_limits=pause_limits or PauseLimits(),
            http=http,
            store=store,
            sessions=sessions,
            casts=CastService(sessions, http),
        )
        metrics.watch_cells(store)
        app[GATEWAY] = gateway
        await store.start()
        await sessions.start()
        log.info(
            "gateway started",
            extra={
                "fields": {
                    "mode": "static" if settings.cells is not None else "kubernetes",
                    "auth": settings.token is not None,
                }
            },
        )
        try:
            yield
        finally:
            await sessions.stop()
            await store.stop()
            await http.close()

    async def close_websockets(app: web.Application) -> None:
        # Runs before aiohttp waits for handlers, so open sockets do not stall shutdown.
        gateway = app[GATEWAY]
        await asyncio.gather(
            *(
                close_within(ws, code=CLOSE_GOING_AWAY, message=b"gateway shutting down")
                for ws in list(gateway.websockets)
            ),
            return_exceptions=True,
        )

    app.cleanup_ctx.append(lifecycle)
    app.on_shutdown.append(close_websockets)
    rest.setup(app)
    streams.setup(app)
    app.router.add_get("/", _index)
    app.router.add_static("/static/", STATIC_DIR)
    return app


async def _index(_: web.Request) -> web.FileResponse:
    return web.FileResponse(STATIC_DIR / "index.html")
