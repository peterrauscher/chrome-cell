from __future__ import annotations

import pytest

from .conftest import static_gateway
from .fake_cell import FakeCell

TOKEN = "s3cret-token"


@pytest.mark.parametrize(
    ("kwargs", "status"),
    [
        ({}, 401),
        ({"headers": {"Authorization": f"Bearer {TOKEN}"}}, 200),
        ({"headers": {"Authorization": "Bearer wrong"}}, 401),
        ({"headers": {"Authorization": f"Basic {TOKEN}"}}, 401),
        ({"params": {"token": TOKEN}}, 200),
        ({"params": {"token": TOKEN[:-1]}}, 401),
        ({"cookies": {"chrome_cell_token": TOKEN}}, 200),
        ({"cookies": {"chrome_cell_token": TOKEN + "x"}}, 401),
    ],
)
async def test_token_sources(fake_cell: FakeCell, kwargs: dict, status: int) -> None:
    async with static_gateway({"cell-0": fake_cell}, token=TOKEN) as client:
        client.session.cookie_jar.clear()
        cookies = kwargs.pop("cookies", None)
        if cookies:
            client.session.cookie_jar.update_cookies(cookies)
        response = await client.get("/v1/cells", **kwargs)
        assert response.status == status
        if status == 401:
            assert (await response.json())["error"]["code"] == "unauthorized"


async def test_query_token_sets_cookie_and_open_paths_need_none(fake_cell: FakeCell) -> None:
    async with static_gateway({"cell-0": fake_cell}, token=TOKEN) as client:
        for path in ("/healthz", "/readyz", "/metrics", "/", "/static/index.html"):
            assert (await client.get(path)).status == 200, path
        response = await client.get("/v1/sessions", params={"token": TOKEN})
        cookie = response.headers["Set-Cookie"]
        assert f"chrome_cell_token={TOKEN}" in cookie
        assert "HttpOnly" in cookie and "SameSite=Lax" in cookie
        # A client already holding the cookie is not sent it again.
        again = await client.get("/v1/sessions", params={"token": TOKEN})
        assert "Set-Cookie" not in again.headers
        client.session.cookie_jar.clear()
        secure = await client.get(
            "/v1/sessions", params={"token": TOKEN}, headers={"X-Forwarded-Proto": "https"}
        )
        assert "Secure" in secure.headers["Set-Cookie"]
        assert "SameSite=None" in secure.headers["Set-Cookie"]
        # Returned URLs never carry the token.
        created = await client.post("/v1/sessions", headers={"Authorization": f"Bearer {TOKEN}"})
        assert TOKEN not in await created.text()


async def test_websocket_accepts_query_token(fake_cell: FakeCell) -> None:
    async with static_gateway({"cell-0": fake_cell}, token=TOKEN) as client:
        rejected = await client.get("/v1/connect", headers={"Upgrade": "websocket"})
        assert rejected.status == 401
        async with client.ws_connect(f"/v1/connect?token={TOKEN}") as ws:
            await ws.send_str('{"id":1,"method":"Browser.getVersion"}')
            assert (await ws.receive(timeout=2)).json()["id"] == 1
