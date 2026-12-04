from __future__ import annotations

import json
from typing import Any

from aiohttp import ClientWebSocketResponse, WSMsgType

from .conftest import eventually, static_gateway
from .fake_cell import FakeCell


async def _next(ws: ClientWebSocketResponse, kind: str) -> dict[str, Any]:
    while True:
        message = json.loads((await ws.receive(timeout=2)).data)
        if message["type"] == kind:
            return message


async def test_cast_streams_frames_and_applies_input_only_under_human_lock(
    fake_cell: FakeCell,
) -> None:
    async with static_gateway({"cell-0": fake_cell}) as client:
        sid = (await (await client.post("/v1/sessions", json={})).json())["id"]
        async with client.ws_connect(f"/v1/sessions/{sid}/cast") as ws:
            hello = await _next(ws, "hello")
            assert hello["session"]["id"] == sid and hello["session"]["lock"] == "agent"
            frame = await _next(ws, "frame")
            assert frame["data"] and frame["metadata"]["deviceWidth"] == 1280

            click = {"type": "input", "kind": "mouse", "event": "mousePressed", "x": 5, "y": 6}
            click |= {"button": "left"}
            await ws.send_json(click)
            await ws.send_json({"type": "lock", "holder": "alice"})
            update = await _next(ws, "session")
            assert update["session"]["lock"] == "human"
            assert update["session"]["lockHolder"] == "alice"
            await ws.send_json(click)

            cast_conn = next(
                c for c in fake_cell.connections if "Page.startScreencast" in c.methods()
            )

            def dispatched() -> list[dict[str, Any]]:
                return [
                    json.loads(f)
                    for f in cast_conn.frames
                    if json.loads(f)["method"] == "Input.dispatchMouseEvent"
                ]

            await eventually(lambda: len(dispatched()) >= 1)
            [event] = dispatched()
            assert event["params"]["clickCount"] == 1
            assert event["sessionId"]

            await ws.send_json({"type": "bogus"})
            error = await _next(ws, "error")
            assert error["error"]["code"] == "invalid_request"


async def test_cast_viewers_are_closed_when_the_browser_connection_dies(
    fake_cell: FakeCell,
) -> None:
    async with static_gateway({"cell-0": fake_cell}) as client:
        sid = (await (await client.post("/v1/sessions", json={})).json())["id"]
        async with client.ws_connect(f"/v1/sessions/{sid}/cast") as ws:
            await _next(ws, "frame")
            await fake_cell.crash()
            while (await ws.receive(timeout=2)).type is WSMsgType.TEXT:
                pass
            assert ws.close_code == 1011
        # A new viewer gets a fresh hub on a live connection.
        async with client.ws_connect(f"/v1/sessions/{sid}/cast") as ws:
            await _next(ws, "frame")
