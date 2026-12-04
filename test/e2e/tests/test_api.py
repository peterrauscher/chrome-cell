"""Health endpoints and authentication, as seen from outside the stack."""

from __future__ import annotations

import httpx
import pytest
from playwright.sync_api import Playwright
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

from support.gateway import Gateway
from support.stack import Stack

COOKIE = "chrome_cell_token"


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
    """Requests without a valid token get 401; only /desktop/ accepts the cookie"""
    url = path.format(cell=gw.idle_cells()[0])
    attempts: list[dict[str, str]] = [
        {},
        {"Authorization": "Bearer wrong-token"},
        {"Cookie": f"{COOKIE}=wrong-token"},
    ]
    if not url.startswith("/desktop/"):
        attempts.append({"Cookie": f"{COOKIE}={gw.token}"})
    with httpx.Client(base_url=stack.gateway_url, timeout=10) as anonymous:
        for headers in attempts:
            response = anonymous.request(method, url, headers=headers)
            assert response.status_code == 401, (headers, response.text)
            assert response.json()["error"]["code"] == "unauthorized"
    assert gw.sessions() == [], "a rejected acquire must not lease a cell"


def test_websocket_auth(gw: Gateway, playwright: Playwright) -> None:
    """WebSockets reject missing tokens before the upgrade and accept ?token="""
    for headers in ({}, {"Cookie": f"{COOKIE}={gw.token}"}):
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
    """?token= on a desktop URL trades the token for a /desktop/ cookie and a clean redirect"""
    cell = gw.acquire()["cell"]  # desktops are served only for leased cells
    base = f"/desktop/{cell}/"
    with httpx.Client(base_url=stack.gateway_url, timeout=30) as browser:
        entry = browser.get(base, params={"token": gw.token})
        assert entry.status_code == 303, entry.text
        assert httpx.URL(entry.headers["Location"]).path == base
        assert "token" not in entry.headers["Location"]
        assert entry.headers["Referrer-Policy"] == "no-referrer"
        cookie = entry.headers["Set-Cookie"]
        assert cookie.startswith(f"{COOKIE}={gw.token};")
        for attribute in ("HttpOnly", "Path=/desktop/", "SameSite=Lax"):
            assert attribute in cookie, cookie

        # The jar now holds the cookie: the desktop and its sub-resources load without a token.
        assert browser.get(base).status_code == 200
        assert browser.get(base + "vnc/index.html").status_code == 200
        browser.cookies.clear()
        assert browser.get(base + "vnc/index.html").status_code == 401

    ws_url = f"{gw.ws_url}{base}websockify"
    with_cookie = {"Cookie": f"{COOKIE}={gw.token}"}
    with connect(
        ws_url,
        additional_headers={**with_cookie, "Origin": stack.gateway_url},
        subprotocols=["binary"],
    ) as desktop:
        assert desktop.recv(timeout=30)[:4] == b"RFB "

    # The cookie alone must not let another site's page open the desktop socket.
    for headers in (
        {**with_cookie, "Origin": "http://evil.example"},
        {"Origin": stack.gateway_url},
    ):
        with pytest.raises(InvalidStatus) as refused:
            connect(ws_url, additional_headers=headers, subprotocols=["binary"])
        assert refused.value.response.status_code in (401, 403), headers
