"""A WebSocket still upgrading when shutdown begins must not outlive it."""

from __future__ import annotations

import asyncio

import pytest
from aiohttp import WSMsgType, WSServerHandshakeError, web

from chrome_cell_gateway.web.state import GATEWAY

from .conftest import eventually, static_gateway
from .fake_cell import FakeCell


async def test_a_socket_waiting_on_its_upstream_is_refused_once_shutdown_began(
    fake_cell: FakeCell,
) -> None:
    async with static_gateway({"cell-0": fake_cell}) as client:
        gateway = client.app[GATEWAY]
        fake_cell.handshake_gate.clear()  # the cell stalls the upstream handshake
        connect = asyncio.create_task(client.ws_connect("/v1/connect"))
        await eventually(lambda: fake_cell.handshakes_held == 1)
        assert len(gateway.sessions.sessions()) == 1  # a lease is already held
        await client.app.shutdown()
        fake_cell.handshake_gate.set()
        with pytest.raises(WSServerHandshakeError) as refused:
            async with asyncio.timeout(5):
                await connect
        assert refused.value.status == 503
        # The lease taken for that connection is released, not left to its ttl.
        await eventually(lambda: not gateway.sessions.sessions())


async def test_a_socket_upgraded_while_shutdown_runs_is_closed_at_once(
    fake_cell: FakeCell, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with static_gateway({"cell-0": fake_cell}) as client:
        gateway = client.app[GATEWAY]
        sid = (await (await client.post("/v1/sessions", json={})).json())["id"]
        prepare = web.WebSocketResponse.prepare

        async def shutdown_mid_upgrade(ws: web.WebSocketResponse, request: web.BaseRequest):  # type: ignore[no-untyped-def]
            # Shutdown starts and finishes closing the registered sockets right now, while
            # this upgrade is in flight and not registered yet. (The fake cell runs in this
            # process too; its own upgrades are left alone.)
            if request.app is client.app:
                await gateway.shut_down()
            return await prepare(ws, request)

        monkeypatch.setattr(web.WebSocketResponse, "prepare", shutdown_mid_upgrade)
        for path in (f"/v1/sessions/{sid}/cdp", f"/v1/sessions/{sid}/cast", "/desktop/cell-0/x"):
            gateway.shutting_down = False
            async with asyncio.timeout(5), client.ws_connect(path) as ws:
                msg = await ws.receive()
                assert msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED), path
                assert ws.close_code == 1001, path
