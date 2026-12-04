from __future__ import annotations

from typing import Any

import pytest
from aiohttp import WSServerHandshakeError

from .conftest import static_gateway
from .fake_cell import FakeCell

TOKEN = "s3cret-token"
BEARER = {"Authorization": f"Bearer {TOKEN}"}


@pytest.mark.parametrize(
    ("kwargs", "status"),
    [
        ({}, 401),
        ({"headers": BEARER}, 200),
        ({"headers": {"Authorization": "Bearer wrong"}}, 401),
        ({"headers": {"Authorization": f"Basic {TOKEN}"}}, 401),
        ({"params": {"token": TOKEN}}, 200),
        ({"params": {"token": TOKEN[:-1]}}, 401),
        # The cookie only counts under /desktop/.
        ({"cookies": {"chrome_cell_token": TOKEN}}, 401),
    ],
)
async def test_api_token_sources(fake_cell: FakeCell, kwargs: dict[str, Any], status: int) -> None:
    async with static_gateway({"cell-0": fake_cell}, token=TOKEN) as client:
        cookies = kwargs.pop("cookies", None)
        if cookies:
            client.session.cookie_jar.update_cookies(cookies)
        response = await client.get("/v1/cells", **kwargs)
        assert response.status == status
        assert response.headers["Referrer-Policy"] == "no-referrer"
        if status == 401:
            assert (await response.json())["error"]["code"] == "unauthorized"


async def test_open_paths_need_no_token(fake_cell: FakeCell) -> None:
    async with static_gateway({"cell-0": fake_cell}, token=TOKEN) as client:
        for path in ("/healthz", "/readyz", "/metrics", "/"):
            assert (await client.get(path)).status == 200, path
        created = await client.post("/v1/sessions", headers=BEARER)
        assert TOKEN not in await created.text()


async def test_desktop_query_token_is_traded_for_a_scoped_cookie(fake_cell: FakeCell) -> None:
    async with static_gateway({"cell-0": fake_cell}, token=TOKEN) as client:
        redirect = await client.get(
            "/desktop/cell-0/index.html",
            params={"token": TOKEN, "autoconnect": "1"},
            allow_redirects=False,
        )
        assert redirect.status == 303
        assert redirect.headers["Location"].endswith("/desktop/cell-0/index.html?autoconnect=1")
        cookie = redirect.headers["Set-Cookie"]
        assert f"chrome_cell_token={TOKEN}" in cookie
        assert "Path=/desktop/" in cookie and "HttpOnly" in cookie and "SameSite=Lax" in cookie
        assert fake_cell.desktop_requests == []

        followed = await client.get("/desktop/cell-0/index.html?autoconnect=1")
        assert followed.status == 200
        assert (await followed.json())["query"] == "autoconnect=1"

        secure = await client.get(
            "/desktop/cell-0/",
            params={"token": TOKEN},
            headers={"X-Forwarded-Proto": "https"},
            allow_redirects=False,
        )
        assert "Secure" in secure.headers["Set-Cookie"]
        assert "SameSite=None" in secure.headers["Set-Cookie"]


async def test_cookie_websocket_needs_the_gateway_origin(fake_cell: FakeCell) -> None:
    async with static_gateway({"cell-0": fake_cell}, token=TOKEN) as client:
        client.session.cookie_jar.update_cookies({"chrome_cell_token": TOKEN})
        own = f"http://{client.host}:{client.port}"
        for origin in ("https://evil.example", None):
            headers = {"Origin": origin} if origin else {}
            with pytest.raises(WSServerHandshakeError) as refused:
                await client.ws_connect("/desktop/cell-0/websockify", headers=headers)
            assert refused.value.status == 401
        async with client.ws_connect("/desktop/cell-0/websockify", origin=own) as ws:
            await ws.send_str("hi")
            assert (await ws.receive(timeout=2)).data == "hi"
        # Cookie-only unsafe requests need it too.
        posted = await client.post("/desktop/cell-0/upload", headers={"Origin": "https://evil"})
        assert posted.status == 401


async def test_cell_never_sees_credentials_or_client_forwarding_headers(
    fake_cell: FakeCell,
) -> None:
    async with static_gateway({"cell-0": fake_cell}, token=TOKEN) as client:
        await client.post(
            f"/desktop/cell-0/app.js?token={TOKEN}&v=2",
            headers={
                **BEARER,
                "Cookie": f"chrome_cell_token={TOKEN}; theme=dark",
                "Origin": "https://evil.example",
                "Referer": f"http://gw/desktop/cell-0/?token={TOKEN}",
                "X-Forwarded-For": "6.6.6.6",
                "X-Real-IP": "6.6.6.6",
            },
        )
        [seen] = fake_cell.desktop_requests
        headers = seen.headers
        assert "Authorization" not in headers and "Origin" not in headers
        assert "Referer" not in headers
        assert headers["Cookie"] == "theme=dark"
        assert headers["X-Forwarded-For"] == "127.0.0.1"
        assert "X-Real-IP" not in headers
        assert headers["X-Forwarded-Host"] == f"{client.host}:{client.port}"
        assert headers["Host"] == f"{client.host}:{client.port}"
        assert seen.query_string == "v=2"


async def test_cell_cookies_are_not_shared_between_clients(fake_cell: FakeCell) -> None:
    async with static_gateway({"cell-0": fake_cell}) as client:
        first = await client.get("/desktop/cell-0/", headers={"X-Viewer": "a"})
        assert "kasm=viewer-a" in first.headers["Set-Cookie"]
        client.session.cookie_jar.clear()
        await client.get("/desktop/cell-0/", headers={"X-Viewer": "b"})
        assert "Cookie" not in fake_cell.desktop_requests[-1].headers


async def test_websocket_accepts_query_token(fake_cell: FakeCell) -> None:
    async with static_gateway({"cell-0": fake_cell}, token=TOKEN) as client:
        rejected = await client.get("/v1/connect", headers={"Upgrade": "websocket"})
        assert rejected.status == 401
        async with client.ws_connect(f"/v1/connect?token={TOKEN}") as ws:
            await ws.send_str('{"id":1,"method":"Browser.getVersion"}')
            assert (await ws.receive(timeout=2)).json()["id"] == 1
