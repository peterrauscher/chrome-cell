"""Health, metrics, cells and sessions: the JSON half of the API."""

from __future__ import annotations

from aiohttp import web
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from ..errors import CellNotFound
from ..sessions import ReleaseReason
from . import parsing
from .state import GATEWAY, Gateway
from .views import cell_json, session_json


def setup(app: web.Application) -> None:
    r = app.router
    r.add_get("/healthz", healthz)
    r.add_get("/readyz", readyz)
    r.add_get("/metrics", metrics)
    r.add_get("/v1/cells", list_cells)
    r.add_get("/v1/cells/{name}", get_cell)
    r.add_post("/v1/sessions", create_session)
    r.add_get("/v1/sessions", list_sessions)
    r.add_get("/v1/sessions/{id}", get_session)
    r.add_delete("/v1/sessions/{id}", delete_session)
    r.add_post("/v1/sessions/{id}/keepalive", keepalive)
    r.add_put("/v1/sessions/{id}/lock", lock)
    r.add_delete("/v1/sessions/{id}/lock", unlock)


def _gateway(request: web.Request) -> Gateway:
    return request.app[GATEWAY]


async def healthz(_: web.Request) -> web.Response:
    return web.json_response({"ok": True})


async def readyz(request: web.Request) -> web.Response:
    gateway = _gateway(request)
    ready = gateway.store.synced and not gateway.draining
    return web.json_response({"ok": ready}, status=200 if ready else 503)


async def metrics(request: web.Request) -> web.Response:
    body = generate_latest(_gateway(request).metrics.registry)
    return web.Response(body=body, headers={"Content-Type": CONTENT_TYPE_LATEST})


async def list_cells(request: web.Request) -> web.Response:
    gateway = _gateway(request)
    base = gateway.base(request)
    cells = sorted(gateway.store.cells(), key=lambda cell: cell.sort_key)
    return web.json_response({"cells": [cell_json(cell, base) for cell in cells]})


async def get_cell(request: web.Request) -> web.Response:
    gateway = _gateway(request)
    name = request.match_info["name"]
    cell = gateway.store.get(name)
    if cell is None:
        raise CellNotFound(f"no cell {name}")
    return web.json_response(cell_json(cell, gateway.base(request)))


async def create_session(request: web.Request) -> web.Response:
    gateway = _gateway(request)
    acquire = parsing.acquire_from_body(await parsing.json_body(request), gateway.settings)
    base = gateway.base(request)
    cell = await gateway.sessions.acquire(acquire)
    if cell.lease is not None and (request.transport is None or request.transport.is_closing()):
        # The client left while the claim was landing: nobody will ever learn this session.
        gateway.sessions.release_later(cell.lease.id, ReleaseReason.DISCONNECT)
    return web.json_response(session_json(cell, base), status=201)


async def list_sessions(request: web.Request) -> web.Response:
    gateway = _gateway(request)
    base = gateway.base(request)
    return web.json_response(
        {"sessions": [session_json(cell, base) for cell in gateway.sessions.sessions()]}
    )


async def get_session(request: web.Request) -> web.Response:
    gateway = _gateway(request)
    cell = await gateway.sessions.resolve(request.match_info["id"])
    return web.json_response(session_json(cell, gateway.base(request)))


async def delete_session(request: web.Request) -> web.Response:
    await _gateway(request).sessions.release(request.match_info["id"], ReleaseReason.API)
    return web.Response(status=204)


async def keepalive(request: web.Request) -> web.Response:
    gateway = _gateway(request)
    cell = await gateway.sessions.keepalive(request.match_info["id"])
    return web.json_response(session_json(cell, gateway.base(request)))


async def lock(request: web.Request) -> web.Response:
    gateway = _gateway(request)
    holder = parsing.lock_holder(await parsing.json_body(request))
    cell = await gateway.sessions.lock(request.match_info["id"], holder)
    return web.json_response(session_json(cell, gateway.base(request)))


async def unlock(request: web.Request) -> web.Response:
    gateway = _gateway(request)
    cell = await gateway.sessions.unlock(request.match_info["id"])
    return web.json_response(session_json(cell, gateway.base(request)))
