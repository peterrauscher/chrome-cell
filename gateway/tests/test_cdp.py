"""CDP proxying through the HTTP app in static mode, against a fake cell."""

from __future__ import annotations

import asyncio
import json

from aiohttp import WSMsgType

from chrome_cell_gateway.cdp import PauseBuffer, PauseOverflow
from chrome_cell_gateway.web.state import PauseLimits

from .conftest import static_gateway
from .fake_cell import FakeCell


def _frame(n: int, padding: str = "") -> str:
    return json.dumps({"id": n, "method": "Runtime.evaluate", "params": {"expression": padding}})


async def test_playwright_style_discovery_returns_rewritten_urls(fake_cell: FakeCell) -> None:
    async with static_gateway({"cell-0": fake_cell}) as client:
        created = await client.post("/v1/sessions", json={"holder": "pw"})
        assert created.status == 201
        session = await created.json()
        sid = session["id"]
        host = f"{client.host}:{client.port}"

        # connect_over_cdp("http://host/v1/sessions/<id>") requests <path>/json/version/.
        version = await client.get(f"/v1/sessions/{sid}/json/version/")
        assert version.status == 200
        body = await version.json()
        assert body["webSocketDebuggerUrl"] == f"ws://{host}/v1/sessions/{sid}/cdp"
        assert body["webSocketDebuggerUrl"] == session["cdpUrl"]

        targets = await (await client.get(f"/v1/sessions/{sid}/json")).json()
        page = fake_cell.pages[0].id
        socket = f"{host}/v1/sessions/{sid}/devtools/page/{page}"
        assert targets[0]["webSocketDebuggerUrl"] == f"ws://{socket}"
        # Chrome answered with an appspot URL; the frontend is served by the gateway instead.
        assert targets[0]["devtoolsFrontendUrl"] == (
            f"http://{host}/v1/sessions/{sid}/devtools/inspector.html?ws={socket}"
        )

        async with client.ws_connect(f"/v1/sessions/{sid}/cdp") as ws:
            await ws.send_str(_frame(1))
            reply = json.loads((await ws.receive(timeout=2)).data)
            assert reply == {"id": 1, "result": {}}
        async with client.ws_connect(f"/v1/sessions/{sid}/devtools/page/{page}") as ws:
            await ws.send_str(_frame(2))
            assert json.loads((await ws.receive(timeout=2)).data)["id"] == 2


async def test_human_lock_holds_agent_frames_in_order_until_unlock(fake_cell: FakeCell) -> None:
    async with static_gateway({"cell-0": fake_cell}) as client:
        sid = (await (await client.post("/v1/sessions", json={})).json())["id"]
        async with client.ws_connect(f"/v1/sessions/{sid}/cdp") as ws:
            await ws.send_str(_frame(0))
            await fake_cell.wait_for_frames(1)

            locked = await client.put(f"/v1/sessions/{sid}/lock", json={"holder": "alice"})
            assert (await locked.json())["lock"] == "human"
            for n in range(1, 6):
                await ws.send_str(_frame(n, "é" * n))
            await asyncio.sleep(0.2)
            assert len(fake_cell.agent_frames()) == 1

            unlocked = await client.delete(f"/v1/sessions/{sid}/lock")
            assert (await unlocked.json())["lock"] == "agent"
            frames = await fake_cell.wait_for_frames(6)
            assert [json.loads(f)["id"] for f in frames] == list(range(6))
            assert json.loads(frames[3])["params"]["expression"] == "ééé"
            ids = []
            while len(ids) < 6:
                ids.append(json.loads((await ws.receive(timeout=2)).data)["id"])
            assert ids == list(range(6))


async def test_browser_frames_keep_flowing_under_human_lock(fake_cell: FakeCell) -> None:
    async with static_gateway({"cell-0": fake_cell}) as client:
        sid = (await (await client.post("/v1/sessions", json={"lock": "human"})).json())["id"]
        async with client.ws_connect(f"/v1/sessions/{sid}/cdp") as ws:
            await ws.send_str(_frame(1))
            event = {"method": "Target.targetCreated", "params": {"targetInfo": {}}}
            await fake_cell.broadcast(event)
            assert json.loads((await ws.receive(timeout=2)).data) == event
            assert fake_cell.agent_frames() == []


async def test_pause_buffer_frame_overflow_closes_agent_with_1013(fake_cell: FakeCell) -> None:
    limits = PauseLimits(max_frames=3, max_bytes=1 << 20)
    async with static_gateway({"cell-0": fake_cell}, pause_limits=limits) as client:
        sid = (await (await client.post("/v1/sessions", json={})).json())["id"]
        async with client.ws_connect(f"/v1/sessions/{sid}/cdp") as ws:
            await client.put(f"/v1/sessions/{sid}/lock")
            for n in range(4):
                await ws.send_str(_frame(n))
            msg = await ws.receive(timeout=2)
            assert msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED)
            assert ws.close_code == 1013
        assert fake_cell.agent_frames() == []


async def test_pause_buffer_counts_encoded_bytes_including_the_first_frame() -> None:
    buffer = PauseBuffer(max_frames=100, max_bytes=10)
    buffer.set_paused(True)
    try:
        # Six characters, twelve bytes: over budget although it is the first frame.
        await buffer.put((WSMsgType.TEXT, "éééééé".encode()))
        raise AssertionError("expected an overflow")
    except PauseOverflow:
        pass
    await buffer.put((WSMsgType.TEXT, b"12345"))
    try:
        await buffer.put((WSMsgType.TEXT, b"123456"))
        raise AssertionError("expected an overflow")
    except PauseOverflow:
        pass
    # Unpaused, size does not matter.
    buffer.set_paused(False)
    await buffer.put((WSMsgType.TEXT, b"x" * 1000))
    assert await buffer.get() == (WSMsgType.TEXT, b"12345")


async def test_release_closes_the_agent_socket_and_restarts_the_browser(
    fake_cell: FakeCell,
) -> None:
    async with static_gateway({"cell-0": fake_cell}) as client:
        sid = (await (await client.post("/v1/sessions", json={})).json())["id"]
        old_browser = fake_cell.browser_id
        async with client.ws_connect(f"/v1/sessions/{sid}/cdp") as ws:
            deleted = await client.delete(f"/v1/sessions/{sid}")
            assert deleted.status == 204
            msg = await ws.receive(timeout=2)
            assert msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED)
        async with asyncio.timeout(3):
            while (await (await client.get("/v1/cells")).json())["cells"][0]["state"] != "idle":
                await asyncio.sleep(0.02)
        assert fake_cell.browser_id != old_browser


async def test_connect_leases_for_the_socket_lifetime(fake_cell: FakeCell) -> None:
    async with static_gateway({"cell-0": fake_cell}) as client:
        root = await (await client.get("/json/version/", params={"pool": "default"})).json()
        assert root["webSocketDebuggerUrl"] == (
            f"ws://{client.host}:{client.port}/v1/connect?pool=default"
        )
        async with client.ws_connect("/v1/connect") as ws:
            sessions = (await (await client.get("/v1/sessions")).json())["sessions"]
            assert len(sessions) == 1
            busy = await client.get("/v1/connect?wait=0", headers={"Upgrade": "websocket"})
            assert busy.status == 503
            assert (await busy.json())["error"]["code"] == "no_capacity"
            await ws.send_str(_frame(7))
            assert json.loads((await ws.receive(timeout=2)).data)["id"] == 7
        async with asyncio.timeout(3):
            while (await (await client.get("/v1/sessions")).json())["sessions"]:
                await asyncio.sleep(0.02)
