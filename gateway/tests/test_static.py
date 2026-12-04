"""Static-mode release: fence, close sockets, restart the browser, only then idle."""

from __future__ import annotations

import asyncio

from aiohttp import WSMsgType

from .conftest import static_gateway
from .fake_cell import FakeCell


async def _states(client) -> list[str]:  # type: ignore[no-untyped-def]
    return [c["state"] for c in (await (await client.get("/v1/cells")).json())["cells"]]


async def test_release_never_yields_an_idle_cell_before_a_new_browser_answers(
    fake_cell: FakeCell,
) -> None:
    async with static_gateway({"cell-0": fake_cell}) as client:
        sid = (await (await client.post("/v1/sessions", json={})).json())["id"]
        fake_cell.pages.append(type(fake_cell.pages[0])("left-over"))
        old_browser = fake_cell.browser_id
        closes = fake_cell.closes
        fake_cell.restart_gate.clear()  # the browser goes down and stays down

        assert (await client.delete(f"/v1/sessions/{sid}")).status == 204
        assert await _states(client) == ["unready"]
        failed = await client.post("/v1/sessions", json={})
        assert failed.status == 503
        await asyncio.sleep(0.5)
        assert fake_cell.closes == closes + 1
        assert await _states(client) == ["unready"]

        fake_cell.restart_gate.set()
        async with asyncio.timeout(3):
            while await _states(client) != ["idle"]:
                await asyncio.sleep(0.02)
        assert fake_cell.browser_id != old_browser
        assert len(fake_cell.pages) == 1


async def test_a_browser_that_ignores_close_is_closed_again(fake_cell: FakeCell) -> None:
    async with static_gateway({"cell-0": fake_cell}) as client:
        sid = (await (await client.post("/v1/sessions", json={})).json())["id"]
        closes = fake_cell.closes
        # Browser.close reaches a browser that keeps running: same process answers again.
        fake_cell.restart_gate.clear()
        assert (await client.delete(f"/v1/sessions/{sid}")).status == 204
        await asyncio.sleep(0.1)
        fake_cell.up = True  # the old process answers again, unchanged
        await asyncio.sleep(0.3)
        assert await _states(client) == ["unready"]
        assert fake_cell.closes >= closes + 2
        fake_cell.restart_gate.set()
        async with asyncio.timeout(3):
            while await _states(client) != ["idle"]:
                await asyncio.sleep(0.02)


async def test_desktop_socket_opened_during_a_session_closes_on_release(
    fake_cell: FakeCell,
) -> None:
    async with static_gateway({"cell-0": fake_cell}) as client:
        sid = (await (await client.post("/v1/sessions", json={})).json())["id"]
        async with client.ws_connect("/desktop/cell-0/websockify") as ws:
            await ws.send_str("ping")
            assert (await ws.receive(timeout=2)).data == "ping"
            assert (await client.delete(f"/v1/sessions/{sid}")).status == 204
            msg = await ws.receive(timeout=2)
            assert msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED)
