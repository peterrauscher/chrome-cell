"""Leasing cells: explicit sessions, acquire-on-connect, isolation, capacity and lifetime."""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from playwright.sync_api import Playwright
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from support.cast import next_message, open_cast, take_control
from support.cdp import Cdp
from support.gateway import TICKET_COOKIE, Gateway, trade_token_for_ticket
from support.kube import uids
from support.pages import marker_page, read_state, store_state
from support.stack import K8sStack, Stack
from support.wait import holds, until

Json = dict[str, Any]


@pytest.mark.parametrize("endpoint", ["ws", "http"])
def test_acquire_and_screenshot(
    stack: Stack, gw: Gateway, playwright: Playwright, screenshots: Path, endpoint: str
) -> None:
    """POST /v1/sessions, attach Playwright over CDP, render and screenshot a page"""
    session = gw.acquire(holder=f"screenshot-{endpoint}")
    assert session["pool"] == gw.pool
    assert session["lock"] == "agent"
    assert session["cdpUrl"] == f"{gw.ws_url}/v1/sessions/{session['id']}/cdp"
    url = session["cdpUrl"] if endpoint == "ws" else f"{gw.url}/v1/sessions/{session['id']}"

    browser = playwright.chromium.connect_over_cdp(url, headers=gw.auth)
    try:
        page = browser.contexts[0].new_page()
        page.goto(marker_page(f"e2e {endpoint}"))
        assert page.inner_text("#marker") == f"e2e {endpoint}"
        shot = page.screenshot(path=screenshots / f"acquire-{endpoint}.png")
        assert shot[:8] == b"\x89PNG\r\n\x1a\n"
        assert len(shot) > 5_000, "a rendered gradient page is not a near-empty PNG"
    finally:
        browser.close()
    gw.release(session["id"])
    assert gw.session(session["id"]) is None


@pytest.mark.parametrize("endpoint", ["v1-connect", "root-json-version"])
def test_acquire_on_connect(
    stack: Stack, gw: Gateway, playwright: Playwright, idle_timeout: float, endpoint: str
) -> None:
    """Acquire-on-connect leases a cell for the socket's lifetime and frees it on disconnect"""
    before = uids(stack.kube.pods(gw.pool)) if isinstance(stack, K8sStack) else {}
    # The root form cannot choose a pool; the main pool sorts first, so it gets the lease.
    url = f"{gw.ws_url}/v1/connect?pool={gw.pool}" if endpoint == "v1-connect" else gw.url
    browser = playwright.chromium.connect_over_cdp(url, headers=gw.auth)
    try:
        (session,) = gw.sessions()
        page = browser.contexts[0].new_page()
        page.goto(marker_page("connect"))
        assert page.title() == "connect"
    finally:
        browser.close()
    gw.wait_released(session["id"], timeout=30)
    gw.wait_idle(stack.pool_size, idle_timeout)
    if isinstance(stack, K8sStack):
        # The released cell's pod is gone for good; the pool refills with new pods, possibly
        # under other ordinals.
        released_uid = before[session["cell"]]
        assert released_uid not in uids(stack.kube.live_pods(gw.pool)).values()


def test_sessions_never_share_a_cell(gw: Gateway) -> None:
    """Concurrent sessions get distinct cells and cannot see each other's tabs"""
    first, second = gw.acquire(), gw.acquire()
    assert first["cell"] != second["cell"]
    assert first["id"] != second["id"]
    with Cdp(first["cdpUrl"], gw.auth) as cdp:
        target = cdp.call("Target.createTarget", {"url": marker_page("only-in-first")})["targetId"]

        def targets(session: Json) -> set[str]:
            listing = gw.get(f"/v1/sessions/{session['id']}/json/list")
            listing.raise_for_status()
            return {t["id"] for t in listing.json()}

        assert target in targets(first)
        assert target not in targets(second)


def test_capacity_exhaustion_and_wait(
    stack: Stack, gw: Gateway, idle_timeout: float, measure
) -> None:
    """A full pool answers 503 no_capacity; a waiting acquire gets the freed cell"""
    held = [gw.acquire() for _ in range(stack.pool_size)]
    assert len({s["cell"] for s in held}) == stack.pool_size

    rejected = gw.try_acquire()
    assert rejected.status_code == 503
    assert rejected.json()["error"]["code"] == "no_capacity"
    assert rejected.headers["Retry-After"] == "2"

    result: dict[str, Any] = {}

    def wait_for_cell() -> None:
        result["response"] = gw.try_acquire(wait=idle_timeout, holder="waiter")
        result["at"] = time.monotonic()

    waiter = threading.Thread(target=wait_for_cell)
    waiter.start()
    # The waiter must actually be waiting, not failing fast.
    holds(waiter.is_alive, duration=1.5, what="the waiting acquire")
    released_at = time.monotonic()
    gw.release(held[0]["id"])
    waiter.join(idle_timeout + 30)
    assert not waiter.is_alive()
    response: httpx.Response = result["response"]
    assert response.status_code == 201, response.text
    if stack.target == "compose":
        # A static cell comes back under its name; a Kubernetes replacement may get another.
        assert response.json()["cell"] == held[0]["cell"]
    latency = result["at"] - released_at
    measure("wait_handoff_seconds", latency, "s")
    if stack.target == "compose":
        # The freed cell comes back once its browser has restarted, within a few seconds.
        assert latency < 10


def test_unknown_pool_has_no_capacity(gw: Gateway) -> None:
    """A pool without cells is not an error, just no capacity once the wait runs out"""
    began = time.monotonic()
    response = gw.try_acquire(pool="no-such-pool", wait=1)
    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "no_capacity"
    assert time.monotonic() - began >= 0.9, "the request waited before giving up"
    unknown_cell = gw.try_acquire(cell="no-such-cell")
    assert unknown_cell.status_code == 404
    assert unknown_cell.json()["error"]["code"] == "cell_not_found"


def test_cells_api(gw: Gateway) -> None:
    """Cells report idle/leased state and profile kind, and carry their session while leased"""
    session = gw.acquire(holder="cells-api", metadata={"run": "e2e"})
    cell = gw.cell(session["cell"])
    assert set(cell) == {"name", "pool", "profile", "state", "ready", "session"}
    assert (cell["state"], cell["ready"]) == ("leased", True)
    assert cell["profile"] == "ephemeral"
    assert cell["session"]["id"] == session["id"]
    assert cell["session"]["metadata"] == {"run": "e2e"}
    others = [c for c in gw.cells() if c["name"] != session["cell"]]
    assert others
    # Other cells are free; a recycled Kubernetes cell may still be terminating (unready).
    assert all(c["state"] != "leased" and c["session"] is None for c in others)
    assert any(c["state"] == "idle" for c in others)
    assert gw.get("/v1/cells/no-such-cell").json()["error"]["code"] == "cell_not_found"


def test_devtools_frontend(stack: Stack, gw: Gateway) -> None:
    """devtoolsFrontendUrl points at the gateway, which serves DevTools behind a ticket that
    opens only that session's DevTools"""
    session, other = gw.acquire(), gw.acquire()
    with Cdp(session["cdpUrl"], gw.auth) as cdp:
        target = cdp.call("Target.createTarget", {"url": marker_page("inspect-me")})["targetId"]
        listing = gw.get(f"/v1/sessions/{session['id']}/json/list").json()
    (entry,) = [t for t in listing if t["id"] == target]
    prefix = f"/v1/sessions/{session['id']}/"
    assert entry["webSocketDebuggerUrl"].startswith(gw.ws_url + prefix)
    frontend = httpx.URL(entry["devtoolsFrontendUrl"])
    assert str(frontend).startswith(gw.url + prefix + "devtools/"), frontend
    page = gw.get(str(frontend))
    assert page.status_code == 200
    assert "text/html" in page.headers["Content-Type"]

    # A browser tab opened with ?token= trades it for a ticket scoped to this session's DevTools.
    ticket, entry_page = trade_token_for_ticket(gw, str(frontend))
    location = entry_page.url.join(entry_page.headers["Location"])
    assert location.path == frontend.path
    assert "token" not in location.params
    cookie = entry_page.headers["Set-Cookie"]
    assert cookie.startswith(f"{TICKET_COOKIE}="), cookie
    assert f"Path={prefix}devtools/" in cookie
    assert gw.token not in cookie
    with httpx.Client(base_url=stack.gateway_url, timeout=30) as browser:
        with_ticket = {"Cookie": f"{TICKET_COOKIE}={ticket}"}
        assert browser.get(location, headers=with_ticket).status_code == 200
        # The ticket opens nothing outside that zone.
        for path in (
            prefix.rstrip("/"),
            f"{prefix}json/list",
            f"/v1/sessions/{other['id']}/devtools/{frontend.path.rsplit('/', 1)[1]}",
            f"/desktop/{session['cell']}/",
            "/v1/sessions",
        ):
            assert browser.get(path, headers=with_ticket).status_code == 401, path


# Renewal scenarios lease for a few seconds. An unrenewed lease ends within its TTL plus one
# reaper period (5 s); the rest is slack for a loaded machine. A renewed one must outlive five
# TTLs, far past any unrenewed expiry.
TTL = 3
EXPIRY_DEADLINE = 20
RENEWED_FOR = 5 * TTL


@contextmanager
def _attached(gw: Gateway, session: Json, attachment: str) -> Iterator[None]:
    """Keep one kind of socket attached to the session while the block runs."""
    if attachment == "nothing":
        yield
    elif attachment == "agent-cdp":
        with Cdp(session["cdpUrl"], gw.auth) as cdp:
            assert "product" in cdp.call("Browser.getVersion")
            yield
    else:
        with open_cast(gw, session["id"]) as cast:
            next_message(cast, "hello")
            if attachment == "human-lock-cast":
                take_control(cast)
            yield


@pytest.mark.parametrize(
    ("attachment", "renews"),
    [
        ("nothing", False),
        ("watching-cast", False),
        ("human-lock-cast", True),
        ("agent-cdp", True),
    ],
)
def test_renewal_rule(
    stack: Stack, gw: Gateway, idle_timeout: float, attachment: str, renews: bool
) -> None:
    """Only an agent socket, or a cast under a human lock, renews a lease; watching never does"""
    session = gw.acquire(ttlSeconds=TTL)
    assert (session["ttlSeconds"], session["lock"]) == (TTL, "agent")
    assert session["expiresAt"] is not None
    began = time.monotonic()
    with _attached(gw, session, attachment):
        if renews:
            holds(
                lambda: gw.session(session["id"]) is not None,
                duration=RENEWED_FOR,
                what=f"the session with {attachment} attached",
            )
            renewed = gw.session(session["id"])
            assert renewed is not None
            assert renewed["expiresAt"] > session["expiresAt"]
        else:
            gw.wait_released(session["id"], timeout=EXPIRY_DEADLINE)
            assert time.monotonic() - began >= TTL - 1, "the lease ended before its TTL"
    # Once the renewing socket is gone, the lease runs out like any other.
    gw.wait_released(session["id"], timeout=EXPIRY_DEADLINE)
    gw.wait_idle(stack.pool_size, idle_timeout)


def test_abandoned_wait_leaves_no_orphan(stack: Stack, gw: Gateway, idle_timeout: float) -> None:
    """A client that gives up while waiting for a cell leaves no session behind when one frees"""
    held = [gw.acquire() for _ in range(stack.pool_size)]
    with _raw_acquire(gw, {"pool": gw.pool, "wait": 120, "holder": "gave-up"}) as waiting:
        # The pool is full, so the gateway holds the request open.
        holds(lambda: _unanswered(waiting), duration=2, what="the waiting acquire")
    # The client has hung up. Freeing a cell must not hand it to the abandoned request.
    gw.release(held[0]["id"])
    gw.wait_idle(1, idle_timeout)
    still_held = {s["id"] for s in held[1:]}
    holds(
        lambda: {s["id"] for s in gw.sessions()} == still_held and len(gw.idle_cells()) >= 1,
        duration=5,
        what="the freed cell staying idle with no session for the abandoned request",
    )


@contextmanager
def _raw_acquire(gw: Gateway, body: Json) -> Iterator[socket.socket]:
    """POST /v1/sessions on a bare socket the caller can drop mid-request (closed on exit)."""
    url = httpx.URL(gw.url)
    payload = json.dumps(body).encode()
    head = (
        f"POST /v1/sessions HTTP/1.1\r\nHost: {url.host}:{url.port}\r\n"
        f"Authorization: Bearer {gw.token}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(payload)}\r\n\r\n"
    )
    with socket.create_connection((url.host, url.port), timeout=10) as sock:
        sock.sendall(head.encode() + payload)
        yield sock


def _unanswered(sock: socket.socket) -> bool:
    """True while the server has neither answered nor closed the connection."""
    sock.settimeout(0.2)
    try:
        sock.recv(1, socket.MSG_PEEK)
    except TimeoutError:
        return True
    return False


@pytest.mark.compose
def test_release_restarts_the_browser(
    stack: Stack, gw: Gateway, playwright: Playwright, idle_timeout: float, measure
) -> None:
    """Releasing a static cell restarts its browser: no tabs, cookies or storage carry over"""
    session = gw.acquire()
    cell = session["cell"]
    desktop_url = f"{gw.ws_url}/desktop/{cell}/websockify"
    origin = {"Origin": stack.gateway_url}
    with connect(
        desktop_url, additional_headers={**gw.auth, **origin}, subprotocols=["binary"]
    ) as desktop:
        browser = playwright.chromium.connect_over_cdp(session["cdpUrl"], headers=gw.auth)
        try:
            context = browser.contexts[0]
            store_state(context.new_page(), "from-first-session")
            for n in range(2):
                context.new_page().goto(marker_page(f"leftover-{n}"))
            assert desktop.recv(timeout=30)[:4] == b"RFB "
            released = time.monotonic()
            gw.release(session["id"])
            # Release closes every socket of the cell, the desktop's included.
            with pytest.raises(ConnectionClosed):
                while True:
                    desktop.recv(timeout=30)
        finally:
            browser.close()

    until(lambda: gw.cell_state(cell) == "idle", timeout=idle_timeout, what=f"{cell} to idle")
    measure("release_to_idle_seconds", time.monotonic() - released, "s",
            note="static cell: release until the restarted browser is leasable")  # fmt: skip
    again = gw.acquire(cell=cell, wait=idle_timeout)
    listing = gw.get(f"/v1/sessions/{again['id']}/json/list").json()
    assert [t["url"] for t in listing if t["type"] == "page"] == ["about:blank"], listing
    browser = playwright.chromium.connect_over_cdp(again["cdpUrl"], headers=gw.auth)
    try:
        assert read_state(browser.contexts[0].new_page()) == {"cookie": None, "storage": None}
    finally:
        browser.close()
