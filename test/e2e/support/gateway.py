"""A thin client for the gateway's REST API, as an agent harness would write it."""

from __future__ import annotations

import json
import threading
import time
from http.cookies import SimpleCookie
from typing import Any

import httpx

from .wait import until

Json = dict[str, Any]

# The cookie a browser carries in a desktop or DevTools zone: a per-session ticket.
TICKET_COOKIE = "chrome_cell_ticket"

# How long a call keeps retrying through a gateway restart. Covers a replica's lame duck (5 s)
# plus a replacement pod starting and turning ready on a slow CI runner.
RESTART_RETRY_SECONDS = 30
_IDEMPOTENT = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})


def is_shutting_down(status: int, body: bytes) -> bool:
    """Whether a response is the gateway's "this replica is going away, retry" answer."""
    if status != 503:
        return False
    try:
        return json.loads(body)["error"]["code"] == "shutting_down"
    except (ValueError, KeyError, TypeError):
        return False


class RestartTolerantTransport(httpx.BaseTransport):
    """The gateway's client contract for restarts, and nothing more.

    Retried on a fresh connection until RESTART_RETRY_SECONDS run out:
    - 503 `shutting_down`: the replica refused the request before doing anything;
    - a refused connection: nothing was sent (no ready replica behind the Service yet);
    - a connection dropped mid-call, for idempotent methods only.
    Everything else is the caller's result, including 503 `no_capacity` and read timeouts: a
    request that gets no answer is a product hang, never retried.
    """

    def __init__(self) -> None:
        self._inner = httpx.HTTPTransport()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        give_up = time.monotonic() + RESTART_RETRY_SECONDS
        while True:
            try:
                response = self._inner.handle_request(request)
            except httpx.ConnectError:
                if time.monotonic() >= give_up:
                    raise
            except (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError):
                if request.method not in _IDEMPOTENT or time.monotonic() >= give_up:
                    raise
            else:
                if response.status_code != 503:
                    return response
                raw = b"".join(response.iter_raw())
                response.close()
                answer = httpx.Response(503, headers=response.headers, content=raw)
                decoded = httpx.Response(503, headers=response.headers, content=raw).read()
                if not is_shutting_down(503, decoded) or time.monotonic() >= give_up:
                    return answer
            time.sleep(0.2)

    def close(self) -> None:
        self._inner.close()


class Gateway:
    """REST client bound to one gateway URL, token and pool.

    Every session it creates is remembered, so a test's leftovers can be released afterwards.
    Calls follow the gateway's restart contract (RestartTolerantTransport).
    """

    def __init__(self, url: str, token: str, pool: str) -> None:
        self.url = url.rstrip("/")
        self.ws_url = "ws" + self.url.removeprefix("http")
        self.token = token
        self.pool = pool
        self.auth = {"Authorization": f"Bearer {token}"}
        self.http = httpx.Client(
            base_url=self.url,
            headers=self.auth,
            timeout=30,
            transport=RestartTolerantTransport(),
        )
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


class Poller:
    """GETs one path in a background thread for as long as the `with` block runs, each call on
    a new connection and without any retry, and counts every outcome: the status (plus the
    error code of a 4xx/5xx), or the exception's name. A read timeout is a hang."""

    def __init__(self, gw: Gateway, path: str, interval: float = 0.2, timeout: float = 10):
        self._gw, self._path, self._interval, self._timeout = gw, path, interval, timeout
        self.outcomes: dict[str, int] = {}
        self.slowest = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self) -> Poller:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        self._thread.join(self._timeout + 30)

    def _run(self) -> None:
        with httpx.Client(
            base_url=self._gw.url,
            headers=self._gw.auth,
            timeout=self._timeout,
            limits=httpx.Limits(max_keepalive_connections=0),
        ) as http:
            while not self._stop.wait(self._interval):
                began = time.monotonic()
                try:
                    outcome = _outcome(http.get(self._path))
                except httpx.HTTPError as error:
                    outcome = type(error).__name__
                self.slowest = max(self.slowest, time.monotonic() - began)
                self.outcomes[outcome] = self.outcomes.get(outcome, 0) + 1


def _outcome(response: httpx.Response) -> str:
    if response.status_code < 400:
        return str(response.status_code)
    try:
        return f"{response.status_code} {response.json()['error']['code']}"
    except (ValueError, KeyError, TypeError):
        return str(response.status_code)
