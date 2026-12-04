from __future__ import annotations

from dataclasses import replace
from http.cookies import SimpleCookie
from typing import Any

import aiohttp
import pytest
from aiohttp import WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer

from chrome_cell_gateway.app import create_app
from chrome_cell_gateway.config import Settings
from chrome_cell_gateway.store import StaticCellStore, StaticEndpoints
from chrome_cell_gateway.web.tickets import TICKET_SECONDS, Tickets, Zone

from .conftest import SETTINGS, static_gateway
from .fake_cell import FRONTEND_HTML, FakeCell

TOKEN = "s3cret-token"
BEARER = {"Authorization": f"Bearer {TOKEN}"}


async def _lease(client: TestClient, cell: str | None = None) -> str:
    """The desktop and DevTools are only served while their cell is leased."""
    created = await client.post("/v1/sessions", json={"cell": cell} if cell else {}, headers=BEARER)
    assert created.status == 201
    return (await created.json())["id"]


async def _ticket(client: TestClient, path: str) -> tuple[str, str]:
    """Trade ?token= on a zone page for a ticket: (cookie value, cookie path)."""
    redirect = await client.get(path, params={"token": TOKEN}, allow_redirects=False)
    assert redirect.status == 303, await redirect.text()
    morsel = next(iter(SimpleCookie(redirect.headers["Set-Cookie"]).values()))
    assert morsel.key == "chrome_cell_ticket"
    assert morsel["httponly"]
    return morsel.value, morsel["path"]


def _cookie(ticket: str) -> dict[str, str]:
    return {"Cookie": f"chrome_cell_ticket={ticket}"}


@pytest.mark.parametrize(
    ("kwargs", "status"),
    [
        ({}, 401),
        ({"headers": BEARER}, 200),
        ({"headers": {"Authorization": "Bearer wrong"}}, 401),
        ({"headers": {"Authorization": f"Basic {TOKEN}"}}, 401),
        ({"params": {"token": TOKEN}}, 200),
        ({"params": {"token": TOKEN[:-1]}}, 401),
        ({"headers": {"Cookie": f"chrome_cell_token={TOKEN}"}}, 401),
    ],
)
async def test_api_token_sources(fake_cell: FakeCell, kwargs: dict[str, Any], status: int) -> None:
    async with static_gateway({"cell-0": fake_cell}, token=TOKEN) as client:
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


async def test_desktop_token_is_traded_for_a_cell_scoped_ticket() -> None:
    a, b = FakeCell(), FakeCell()
    await a.start()
    await b.start()
    try:
        async with static_gateway({"cell-0": a, "cell-1": b}, token=TOKEN) as client:
            await _lease(client, "cell-0")
            await _lease(client, "cell-1")
            redirect = await client.get(
                "/desktop/cell-0/index.html",
                params={"token": TOKEN, "autoconnect": "1"},
                allow_redirects=False,
            )
            assert redirect.headers["Location"].endswith("/desktop/cell-0/index.html?autoconnect=1")
            assert a.desktop_requests == []
            ticket, path = await _ticket(client, "/desktop/cell-0/")
            assert path == "/desktop/cell-0/"
            assert TOKEN not in ticket

            assert (await client.get("/desktop/cell-0/x", headers=_cookie(ticket))).status == 200
            # Content served by cell-0 cannot use its ticket anywhere else.
            assert (await client.get("/desktop/cell-1/x", headers=_cookie(ticket))).status == 401
            assert (await client.get("/v1/sessions", headers=_cookie(ticket))).status == 401

            secure = await client.get(
                "/desktop/cell-0/",
                params={"token": TOKEN},
                headers={"X-Forwarded-Proto": "https"},
                allow_redirects=False,
            )
            assert "Secure" in secure.headers["Set-Cookie"]
            assert "SameSite=None" in secure.headers["Set-Cookie"]
    finally:
        await a.close()
        await b.close()


async def test_a_ticket_dies_with_its_session(fake_cell: FakeCell) -> None:
    async with static_gateway({"cell-0": fake_cell}, token=TOKEN) as client:
        sid = await _lease(client)
        ticket, _ = await _ticket(client, "/desktop/cell-0/")
        assert (await client.get("/desktop/cell-0/", headers=_cookie(ticket))).status == 200
        assert (await client.delete(f"/v1/sessions/{sid}", headers=BEARER)).status == 204
        assert (await client.get("/desktop/cell-0/", headers=_cookie(ticket))).status == 401


def test_tampered_foreign_and_expired_tickets_are_refused() -> None:
    now = [1_000_000.0]
    tickets = Tickets(TOKEN, clock=lambda: now[0])
    ticket = tickets.issue(Zone.DESKTOP, "cell-0.AAAAAAAAAAAAAAAAAAAAAA", "cell-0")
    assert tickets.verify(ticket) is not None
    payload, _, signature = ticket.partition(".")
    other = Tickets(TOKEN, clock=lambda: now[0]).issue(
        Zone.DESKTOP, "x.AAAAAAAAAAAAAAAAAAAAAA", "x"
    )
    assert tickets.verify(f"{other.partition('.')[0]}.{signature}") is None
    assert tickets.verify(f"{payload}.{signature[:-2]}AA") is None
    assert tickets.verify("garbage") is None
    assert Tickets("another-token", clock=lambda: now[0]).verify(ticket) is None
    now[0] += TICKET_SECONDS
    assert tickets.verify(ticket) is None


async def test_ticket_websocket_needs_the_gateway_origin(fake_cell: FakeCell) -> None:
    async with static_gateway({"cell-0": fake_cell}, token=TOKEN) as client:
        await _lease(client)
        ticket, _ = await _ticket(client, "/desktop/cell-0/")
        own = f"http://{client.host}:{client.port}"
        for origin in ("https://evil.example", None):
            headers = {**_cookie(ticket), **({"Origin": origin} if origin else {})}
            with pytest.raises(WSServerHandshakeError) as refused:
                await client.ws_connect("/desktop/cell-0/websockify", headers=headers)
            assert refused.value.status == 401
        async with client.ws_connect(
            "/desktop/cell-0/websockify", headers=_cookie(ticket), origin=own
        ) as ws:
            await ws.send_str("hi")
            assert (await ws.receive(timeout=2)).data == "hi"
        posted = await client.post(
            "/desktop/cell-0/upload", headers={**_cookie(ticket), "Origin": "https://evil"}
        )
        assert posted.status == 401


async def test_devtools_ticket_works_only_in_its_own_zone(fake_cell: FakeCell) -> None:
    async with static_gateway({"cell-0": fake_cell}, token=TOKEN) as client:
        sid = await _lease(client)
        zone = f"/v1/sessions/{sid}/devtools/"
        page = fake_cell.pages[0].id
        socket = f"{client.host}:{client.port}{zone}page/{page}"
        redirect = await client.get(
            f"{zone}inspector.html", params={"ws": socket, "token": TOKEN}, allow_redirects=False
        )
        assert redirect.status == 303
        assert redirect.headers["Location"].endswith(f"{zone}inspector.html?ws={socket}")
        ticket, path = await _ticket(client, f"{zone}inspector.html")
        assert path == zone

        own = f"http://{client.host}:{client.port}"
        frontend = await client.get(f"{zone}inspector.html", headers=_cookie(ticket))
        assert frontend.status == 200
        assert await frontend.text() == FRONTEND_HTML
        async with client.ws_connect(
            f"{zone}page/{page}", headers=_cookie(ticket), origin=own
        ) as ws:
            await ws.send_str('{"id":3,"method":"Runtime.enable"}')
            assert (await ws.receive(timeout=2)).json()["id"] == 3
        with pytest.raises(WSServerHandshakeError) as foreign:
            await client.ws_connect(
                f"{zone}page/{page}", headers=_cookie(ticket), origin="https://evil.example"
            )
        assert foreign.value.status == 401
        for path in (f"/v1/sessions/{sid}/cdp", "/v1/cells", f"/v1/sessions/{sid}/json/list"):
            assert (await client.get(path, headers=_cookie(ticket))).status == 401, path
        # A devtools ticket is not a desktop ticket for the same session.
        assert (await client.get("/desktop/cell-0/", headers=_cookie(ticket))).status == 401


async def test_without_a_token_there_is_no_auth_and_no_ticket(fake_cell: FakeCell) -> None:
    async with static_gateway({"cell-0": fake_cell}) as client:
        await _lease(client)
        response = await client.get("/desktop/cell-0/", params={"token": "x"})
        assert response.status == 200
        assert "Set-Cookie" not in response.headers


async def test_cell_never_sees_credentials_nor_sets_cookies(fake_cell: FakeCell) -> None:
    async with static_gateway({"cell-0": fake_cell}, token=TOKEN) as client:
        await _lease(client)
        ticket, _ = await _ticket(client, "/desktop/cell-0/")
        response = await client.post(
            f"/desktop/cell-0/app.js?token={TOKEN}&v=2",
            headers={
                **BEARER,
                "Cookie": f"chrome_cell_ticket={ticket}; theme=dark",
                "Origin": "https://evil.example",
                "Referer": f"http://gw/desktop/cell-0/?token={TOKEN}",
                "X-Forwarded-For": "6.6.6.6",
                "X-Real-IP": "6.6.6.6",
            },
        )
        assert response.status == 200
        # The fake desktop answers with Set-Cookie; it never reaches the client.
        assert "Set-Cookie" not in response.headers
        seen = fake_cell.desktop_requests[-1]
        headers = seen.headers
        assert "Authorization" not in headers and "Origin" not in headers
        assert "Referer" not in headers and "X-Real-IP" not in headers
        # No cookie is the cell's own: none is forwarded, the ticket and older ones included.
        assert "Cookie" not in headers
        assert headers["X-Forwarded-For"] == "127.0.0.1"
        assert headers["Host"] == f"{client.host}:{client.port}"
        assert seen.query_string == "v=2"


async def test_websocket_accepts_query_token(fake_cell: FakeCell) -> None:
    async with static_gateway({"cell-0": fake_cell}, token=TOKEN) as client:
        rejected = await client.get("/v1/connect", headers={"Upgrade": "websocket"})
        assert rejected.status == 401
        async with client.ws_connect(f"/v1/connect?token={TOKEN}") as ws:
            await ws.send_str('{"id":1,"method":"Browser.getVersion"}')
            assert (await ws.receive(timeout=2)).json()["id"] == 1


async def test_requests_from_a_cell_are_refused() -> None:
    # This cell lives where the test client connects from, as a compromised cell would.
    inside = FakeCell(host="127.0.0.1")
    await inside.start()
    try:
        async with static_gateway({"cell-0": inside}) as client:
            for path in ("/v1/cells", "/readyz", "/desktop/cell-0/", "/"):
                refused = await client.get(path)
                assert refused.status == 403, path
                assert (await refused.json())["error"]["code"] == "forbidden"
            spoofed = await client.get("/v1/cells", headers={"X-Forwarded-For": "10.9.9.9"})
            assert spoofed.status == 403
            assert (await client.get("/healthz")).status == 200
    finally:
        await inside.close()


async def test_cell_content_cannot_install_a_service_worker(fake_cell: FakeCell) -> None:
    async with static_gateway({"cell-0": fake_cell}, token=TOKEN) as client:
        sid = await _lease(client)
        desktop, _ = await _ticket(client, "/desktop/cell-0/")
        devtools, _ = await _ticket(client, f"/v1/sessions/{sid}/devtools/inspector.html")
        zones = (
            ("/desktop/cell-0/sw.js", desktop),
            (f"/v1/sessions/{sid}/devtools/inspector.html", devtools),
        )
        for path, ticket in zones:
            worker = {**_cookie(ticket), "Service-Worker": "script"}
            refused = await client.get(path, headers=worker)
            assert refused.status == 403, path
            assert (await refused.json())["error"]["code"] == "forbidden"
            # Pages still load, without the header that would widen a worker's scope.
            page = await client.get(path, headers=_cookie(ticket))
            assert page.status == 200, path
            assert "Service-Worker-Allowed" not in page.headers
        assert len(fake_cell.desktop_requests) == 1


async def test_a_slashless_desktop_link_trades_its_token(fake_cell: FakeCell) -> None:
    async with static_gateway({"cell-0": fake_cell}, token=TOKEN) as client:
        await _lease(client)
        redirect = await client.get(
            "/desktop/cell-0", params={"token": TOKEN, "resize": "remote"}, allow_redirects=False
        )
        assert redirect.status == 303
        assert redirect.headers["Location"].endswith("/desktop/cell-0/?resize=remote")
        morsel = next(iter(SimpleCookie(redirect.headers["Set-Cookie"]).values()))
        assert morsel["path"] == "/desktop/cell-0/"
        page = await client.session.get(
            redirect.headers["Location"], headers=_cookie(morsel.value), allow_redirects=False
        )
        assert page.status == 200


async def test_nothing_but_health_is_served_before_every_cell_address_is_known() -> None:
    settings = replace(SETTINGS, cells=("cell-0",))

    def store_factory(_: Settings, http: aiohttp.ClientSession) -> StaticCellStore:
        # Does not resolve (yet): any client could be this cell.
        endpoint = "cell-0.invalid:9223"
        return StaticCellStore({"cell-0": StaticEndpoints(endpoint, endpoint)}, http)

    async with TestClient(TestServer(create_app(settings, store_factory=store_factory))) as client:
        for path in ("/v1/cells", "/v1/sessions", "/desktop/cell-0/", "/"):
            refused = await client.get(path)
            assert refused.status == 503, path
            assert (await refused.json())["error"]["code"] == "not_ready"
        assert (await client.get("/healthz")).status == 200
        assert (await client.get("/readyz")).status == 503
