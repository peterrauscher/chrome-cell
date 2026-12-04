"""The KasmVNC desktop, reverse-proxied under /desktop/<cell>/ while the cell is leased."""

from __future__ import annotations

from websockets.sync.client import connect

from support.gateway import Gateway
from support.stack import Stack


def test_desktop_page_and_socket(stack: Stack, gw: Gateway) -> None:
    """A leased cell's desktop serves the KasmVNC page and a VNC WebSocket that speaks RFB"""
    session = gw.acquire()
    cell = session["cell"]
    assert session["desktopUrl"] == f"{gw.url}/desktop/{cell}/"
    redirect = gw.get(f"/desktop/{cell}", follow_redirects=False)
    assert redirect.status_code == 308
    assert redirect.headers["Location"].endswith(f"/desktop/{cell}/")

    page = gw.get(f"/desktop/{cell}/")
    assert page.status_code == 200
    assert f"path=desktop/{cell}/websockify" in page.text
    assert gw.get(f"/desktop/{cell}/vnc/index.html").status_code == 200

    # A browser always sends an Origin; the gateway gives KasmVNC its own either way.
    with connect(
        f"{gw.ws_url}/desktop/{cell}/websockify",
        additional_headers={**gw.auth, "Origin": stack.gateway_url},
        subprotocols=["binary"],
    ) as vnc:
        assert vnc.recv(timeout=30)[:4] == b"RFB "


def test_desktop_requires_a_lease(gw: Gateway) -> None:
    """Desktops of idle cells are not served; unknown cells are not found"""
    idle = gw.idle_cells()[0]
    refused = gw.get(f"/desktop/{idle}/")
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "cell_not_leased"
    missing = gw.get("/desktop/no-such-cell/")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "cell_not_found"
