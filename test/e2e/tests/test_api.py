"""Health endpoints, authentication and zone tickets, as seen from outside and inside the stack."""

from __future__ import annotations

import json

import httpx
import pytest
from playwright.sync_api import Playwright
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

from support.gateway import TICKET_COOKIE, Gateway, trade_token_for_ticket
from support.stack import Stack
from support.wait import holds, until

# The cookie name the gateway used before tickets; it must open nothing either.
OLD_COOKIE = "chrome_cell_token"


def test_health_ready_metrics(stack: Stack, gw: Gateway) -> None:
    """Health, readiness and metrics answer without a token"""
    with httpx.Client(base_url=stack.gateway_url, timeout=10) as anonymous:
        health = anonymous.get("/healthz")
        assert health.status_code == 200
        assert health.json() == {"ok": True}
        assert anonymous.get("/readyz").status_code == 200
        metrics = anonymous.get("/metrics")
        assert metrics.status_code == 200
        assert "chrome_cell_cells{" in metrics.text
        assert "chrome_cell_acquire_seconds_bucket" in metrics.text
        # The dashboard is public too; it asks for the token itself.
        assert anonymous.get("/").status_code == 200


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/cells"),
        ("GET", "/v1/sessions"),
        ("POST", "/v1/sessions"),
        ("GET", "/json/version"),
        ("GET", "/v1/connect/json/version"),
        ("GET", "/desktop/{cell}/"),
    ],
)
def test_unauthenticated_requests_are_rejected(
    stack: Stack, gw: Gateway, method: str, path: str
) -> None:
    """Requests without the token get 401, and the token never works as a cookie"""
    url = path.format(cell=gw.idle_cells()[0])
    attempts: list[dict[str, str]] = [
        {},
        {"Authorization": "Bearer wrong-token"},
        {"Cookie": f"{TICKET_COOKIE}=not-a-ticket"},
        {"Cookie": f"{TICKET_COOKIE}={gw.token}"},
        {"Cookie": f"{OLD_COOKIE}={gw.token}"},
    ]
    with httpx.Client(base_url=stack.gateway_url, timeout=10) as anonymous:
        for headers in attempts:
            response = anonymous.request(method, url, headers=headers)
            assert response.status_code == 401, (headers, response.text)
            assert response.json()["error"]["code"] == "unauthorized"
    assert gw.sessions() == [], "a rejected acquire must not lease a cell"


def test_websocket_auth(gw: Gateway, playwright: Playwright) -> None:
    """WebSockets reject missing tokens before the upgrade and accept ?token="""
    for headers in ({}, {"Cookie": f"{TICKET_COOKIE}={gw.token}"}):
        with pytest.raises(InvalidStatus) as rejected:
            connect(f"{gw.ws_url}/v1/connect?pool={gw.pool}", additional_headers=headers)
        assert rejected.value.response.status_code == 401
    assert gw.sessions() == []

    browser = playwright.chromium.connect_over_cdp(
        f"{gw.ws_url}/v1/connect?pool={gw.pool}&holder=query-token&token={gw.token}"
    )
    try:
        page = browser.contexts[0].new_page()
        assert page.evaluate("6 * 7") == 42
        (session,) = gw.sessions()
        assert session["holder"] == "query-token"
        # Returned URLs never carry the token.
        assert gw.token not in str(session)
    finally:
        browser.close()
    gw.wait_released(session["id"], timeout=30)


def test_desktop_cookie_flow(stack: Stack, gw: Gateway) -> None:
    """?token= on a desktop URL trades the token for a ticket cookie for that cell's desktop"""
    cell = gw.acquire()["cell"]  # desktops are served only for leased cells
    base = f"/desktop/{cell}/"
    with httpx.Client(base_url=stack.gateway_url, timeout=30) as browser:
        entry = browser.get(base, params={"token": gw.token})
        assert entry.status_code == 303, entry.text
        assert httpx.URL(entry.headers["Location"]).path == base
        assert "token" not in entry.headers["Location"]
        assert entry.headers["Referrer-Policy"] == "no-referrer"
        cookie = entry.headers["Set-Cookie"]
        assert cookie.startswith(f"{TICKET_COOKIE}="), cookie
        assert gw.token not in cookie, "the cookie is a ticket, never the gateway token"
        attributes = {a.strip() for a in cookie.split(";")[1:]}
        assert {"HttpOnly", f"Path={base}", "SameSite=Lax"} <= attributes, cookie
        ticket = browser.cookies[TICKET_COOKIE]

        # The jar now holds the ticket: the desktop and its sub-resources load without a token.
        assert browser.get(base).status_code == 200
        assert browser.get(base + "vnc/index.html").status_code == 200
        browser.cookies.clear()
        assert browser.get(base + "vnc/index.html").status_code == 401

    ws_url = f"{gw.ws_url}{base}websockify"
    with_ticket = {"Cookie": f"{TICKET_COOKIE}={ticket}"}
    with connect(
        ws_url,
        additional_headers={**with_ticket, "Origin": stack.gateway_url},
        subprotocols=["binary"],
    ) as desktop:
        assert desktop.recv(timeout=30)[:4] == b"RFB "

    # The ticket alone must not let another site's page open the desktop socket.
    for headers in (
        {**with_ticket, "Origin": "http://evil.example"},
        {**with_ticket},
        {"Origin": stack.gateway_url},
    ):
        with pytest.raises(InvalidStatus) as refused:
            connect(ws_url, additional_headers=headers, subprotocols=["binary"])
        assert refused.value.response.status_code in (401, 403), headers


def test_desktop_ticket_is_bound_to_its_session(
    stack: Stack, gw: Gateway, idle_timeout: float
) -> None:
    """A desktop ticket opens only its own cell's desktop, never another cell or the API, and
    stops working when its session ends"""
    mine, other = gw.acquire(), gw.acquire()
    ticket, _ = trade_token_for_ticket(gw, mine["desktopUrl"])
    cookie = {"Cookie": f"{TICKET_COOKIE}={ticket}"}
    own_desktop = f"/desktop/{mine['cell']}/"

    with httpx.Client(base_url=stack.gateway_url, timeout=30) as browser:

        def status(path: str) -> int:
            return browser.get(path, headers=cookie).status_code

        assert status(own_desktop) == 200
        for path in (
            f"/desktop/{other['cell']}/",
            "/v1/cells",
            "/v1/sessions",
            f"/v1/sessions/{mine['id']}",
            f"/v1/sessions/{mine['id']}/json/version",
            f"/v1/sessions/{mine['id']}/devtools/inspector.html",
        ):
            assert status(path) == 401, path
        # Sockets too, even from the gateway's own origin.
        for path in (
            f"/desktop/{other['cell']}/websockify",
            f"/v1/sessions/{mine['id']}/cdp",
            f"/v1/sessions/{mine['id']}/cast",
            f"/v1/connect?pool={gw.pool}",
        ):
            with pytest.raises(InvalidStatus) as refused:
                connect(
                    gw.ws_url + path,
                    additional_headers={**cookie, "Origin": stack.gateway_url},
                    subprotocols=["binary"],
                )
            assert refused.value.response.status_code == 401, path

        gw.release(mine["id"])
        # Replicas learn of the release through their watch, a moment after the DELETE.
        until(lambda: status(own_desktop) == 401, timeout=15, what="the ticket to stop working")
        holds(lambda: status(own_desktop) == 401, duration=2, what="the ended ticket refused")
        if stack.target == "compose":
            # A static cell comes back under its name: the old ticket must not open the
            # desktop of the next session on the same cell.
            again = gw.acquire(cell=mine["cell"], wait=idle_timeout)
            assert status(f"/desktop/{again['cell']}/") == 401
    assert gw.session(other["id"]) is not None, "the other session is untouched"


def test_cells_are_untrusted_clients(stack: Stack, gw: Gateway) -> None:
    """A request from inside a cell never reaches the API, not even with the gateway token"""
    cell = gw.idle_cells()[0]
    base = stack.gateway_url_from_cells()
    bearer = ("-H", f"Authorization: Bearer {gw.token}")
    attempts = {
        "GET /v1/cells": (f"{base}/v1/cells", *bearer),
        "GET /v1/sessions": (f"{base}/v1/sessions", *bearer),
        "POST /v1/sessions": (
            f"{base}/v1/sessions", *bearer, "-X", "POST",
            "-H", "Content-Type: application/json", "-d", "{}",
        ),
        "GET /json/version": (f"{base}/json/version?token={gw.token}",),
        "GET /": (f"{base}/",),
    }  # fmt: skip
    for what, (url, *options) in attempts.items():
        seen = stack.curl_from_cell(cell, url, *options)
        if stack.target == "k8s" and not seen.answered:
            # The cell egress policy normally stops the request before the gateway sees it.
            continue
        assert seen.status == "403", (what, seen)
        assert json.loads(seen.body)["error"]["code"] == "forbidden", (what, seen)
    assert gw.sessions() == [], "a refused acquire must not lease a cell"
    if stack.target == "compose":
        # Liveness stays open, which shows the 403s are the gateway's verdict, not the network's.
        assert stack.curl_from_cell(cell, f"{base}/healthz").status == "200"
