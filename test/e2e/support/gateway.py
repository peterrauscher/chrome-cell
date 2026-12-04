"""A thin client for the gateway's REST API, as an agent harness would write it."""

from __future__ import annotations

import threading
from http.cookies import SimpleCookie
from typing import Any

import httpx

from .wait import until

Json = dict[str, Any]

# The cookie a browser carries in a desktop or DevTools zone: a per-session ticket.
TICKET_COOKIE = "chrome_cell_ticket"


class Gateway:
    """REST client bound to one gateway URL, token and pool.

    Every session it creates is remembered, so a test's leftovers can be released afterwards.
    """

    def __init__(self, url: str, token: str, pool: str) -> None:
        self.url = url.rstrip("/")
        self.ws_url = "ws" + self.url.removeprefix("http")
        self.token = token
        self.pool = pool
        self.auth = {"Authorization": f"Bearer {token}"}
        self.http = httpx.Client(base_url=self.url, headers=self.auth, timeout=30)
        self._created: set[str] = set()
        self._lock = threading.Lock()

    def close(self) -> None:
        self.http.close()

    def get(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.http.get(path, **kwargs)

    def try_acquire(self, timeout: float = 30, **body: Any) -> httpx.Response:
        """POST /v1/sessions; `pool` defaults to this client's pool (`pool=None` sends an
        unscoped acquire), `holder` to "e2e"."""
        body.setdefault("holder", "e2e")
        if "cell" not in body:
            body.setdefault("pool", self.pool)
        if body.get("pool", "") is None:
            del body["pool"]
        wait = float(body.get("wait", 0))
        response = self.http.post("/v1/sessions", json=body, timeout=timeout + wait)
        if response.status_code == 201:
            with self._lock:
                self._created.add(response.json()["id"])
        return response

    def acquire(self, **body: Any) -> Json:
        response = self.try_acquire(**body)
        assert response.status_code == 201, (
            f"acquire failed: {response.status_code} {response.text}"
        )
        return response.json()

    def session(self, session_id: str) -> Json | None:
        response = self.http.get(f"/v1/sessions/{session_id}")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    def sessions(self) -> list[Json]:
        response = self.http.get("/v1/sessions")
        response.raise_for_status()
        return [s for s in response.json()["sessions"] if s["pool"] == self.pool]

    def release(self, session_id: str) -> None:
        response = self.http.delete(f"/v1/sessions/{session_id}")
        assert response.status_code == 204, (
            f"release failed: {response.status_code} {response.text}"
        )

    def lock(self, session_id: str, holder: str = "e2e-human") -> Json:
        response = self.http.put(f"/v1/sessions/{session_id}/lock", json={"holder": holder})
        response.raise_for_status()
        return response.json()

    def unlock(self, session_id: str) -> Json:
        response = self.http.delete(f"/v1/sessions/{session_id}/lock")
        response.raise_for_status()
        return response.json()

    def cells(self) -> list[Json]:
        response = self.http.get("/v1/cells")
        response.raise_for_status()
        return [c for c in response.json()["cells"] if c["pool"] == self.pool]

    def cell(self, name: str) -> Json:
        response = self.http.get(f"/v1/cells/{name}")
        response.raise_for_status()
        return response.json()

    def cell_state(self, name: str) -> str | None:
        """The cell's state, or None while it does not exist (e.g. between pod deletion and
        recreation)."""
        response = self.http.get(f"/v1/cells/{name}")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()["state"]

    def idle_cells(self) -> list[str]:
        return [c["name"] for c in self.cells() if c["state"] == "idle"]

    def wait_idle(self, count: int, timeout: float) -> list[str]:
        """Wait until the pool has at least `count` idle cells; return their names."""

        def enough() -> list[str] | None:
            idle = self.idle_cells()
            return idle if len(idle) >= count else None

        return until(enough, timeout=timeout, what=f"{count} idle cells in pool {self.pool}")

    def wait_released(self, session_id: str, timeout: float) -> None:
        until(
            lambda: self.session(session_id) is None,
            timeout=timeout,
            what=f"session {session_id} to end",
        )

    def release_created(self, via: Gateway | None = None) -> None:
        """Release every session this client created that still exists, optionally through
        another client (when this one's gateway is gone)."""
        with self._lock:
            created, self._created = self._created, set()
        http = (via or self).http
        for session_id in created:
            response = http.delete(f"/v1/sessions/{session_id}")
            assert response.status_code in (204, 404), response.text


def trade_token_for_ticket(gw: Gateway, url: str) -> tuple[str, httpx.Response]:
    """Open a zone page (a desktop or DevTools URL) with `?token=`, as the dashboard's new tab
    does; return the ticket the gateway set and its 303 answer."""
    entry = httpx.URL(gw.url).join(url).copy_add_param("token", gw.token)
    response = httpx.get(entry, timeout=30)
    assert response.status_code == 303, response.text
    cookie = SimpleCookie(response.headers["Set-Cookie"])
    return cookie[TICKET_COOKIE].value, response
