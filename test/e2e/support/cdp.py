"""A minimal raw CDP client, for checks Playwright hides: in-flight calls, pauses, close codes."""

from __future__ import annotations

import itertools
import json
import time
from contextlib import ExitStack
from typing import Any

from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.frames import CloseCode
from websockets.sync.client import ClientConnection, connect

from .gateway import RESTART_RETRY_SECONDS, is_shutting_down
from .wait import until

Json = dict[str, Any]


def connect_through_restart(url: str, headers: dict[str, str] | None = None) -> Cdp:
    """Connect while gateway replicas may be going away, per the gateway's client contract.

    Retried on a new connection until RESTART_RETRY_SECONDS run out: an upgrade refused with
    503 `shutting_down`, a refused TCP connection (no ready replica behind the Service yet), and
    a socket closed 1001 right after the upgrade. Any other outcome is raised at once.
    """
    give_up = time.monotonic() + RESTART_RETRY_SECONDS
    while True:
        try:
            cdp = Cdp(url, headers)
        except InvalidStatus as refused:
            answer = refused.response
            if not is_shutting_down(answer.status_code, answer.body or b""):
                raise
            if time.monotonic() >= give_up:
                raise
        except ConnectionRefusedError:
            if time.monotonic() >= give_up:
                raise
        else:
            try:
                cdp.call("Browser.getVersion")
            except ConnectionClosed as closed:
                cdp.close()
                going_away = closed.rcvd is not None and closed.rcvd.code == CloseCode.GOING_AWAY
                if not going_away or time.monotonic() >= give_up:
                    raise
            else:
                return cdp
        time.sleep(0.2)


class CdpError(RuntimeError):
    pass


class Cdp:
    """Browser-level CDP over one WebSocket. Calls may be sent first and awaited later."""

    def __init__(self, url: str, headers: dict[str, str] | None = None) -> None:
        self._exits = ExitStack()
        self.ws: ClientConnection = self._exits.enter_context(
            connect(url, additional_headers=headers, max_size=None, open_timeout=60)
        )
        self._ids = itertools.count(1)
        self._replies: dict[int, Json] = {}

    def __enter__(self) -> Cdp:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._exits.close()

    def until_closed(self, timeout: float) -> int | None:
        """Read until the server closes the socket; return its close code (None: no frame).

        TimeoutError if it is still open after `timeout` seconds.
        """
        deadline = time.monotonic() + timeout
        try:
            while True:
                self.ws.recv(timeout=max(0.0, deadline - time.monotonic()))
        except ConnectionClosed as closed:
            return closed.rcvd.code if closed.rcvd is not None else None

    def send(self, method: str, params: Json | None = None, session: str | None = None) -> int:
        call_id = next(self._ids)
        message: Json = {"id": call_id, "method": method, "params": params or {}}
        if session is not None:
            message["sessionId"] = session
        self.ws.send(json.dumps(message))
        return call_id

    def reply(self, call_id: int, timeout: float) -> Json:
        """The result of call `call_id`; TimeoutError if none arrives within `timeout`."""
        deadline = time.monotonic() + timeout
        while call_id not in self._replies:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"no reply to CDP call {call_id} within {timeout}s")
            message = json.loads(self.ws.recv(timeout=remaining))
            if "id" in message:
                self._replies[message["id"]] = message
        message = self._replies.pop(call_id)
        if "error" in message:
            raise CdpError(message["error"])
        return message["result"]

    def call(
        self, method: str, params: Json | None = None, session: str | None = None, timeout=30.0
    ) -> Json:
        return self.reply(self.send(method, params, session), timeout)

    def pages(self) -> list[Json]:
        infos = self.call("Target.getTargets")["targetInfos"]
        return [t for t in infos if t["type"] == "page"]

    def attach(self, target_id: str) -> str:
        return self.call("Target.attachToTarget", {"targetId": target_id, "flatten": True})[
            "sessionId"
        ]

    def open_page(self, url: str) -> str:
        """Open `url` in a new tab, wait until it has loaded, and return a flat CDP session
        attached to it."""
        target = self.call("Target.createTarget", {"url": url})["targetId"]
        session = self.attach(target)
        # The new tab starts on about:blank; the URL commits a moment later.
        loaded = "location.href !== 'about:blank' && document.readyState === 'complete'"
        until(
            lambda: self.evaluate(session, loaded),
            timeout=30,
            what=f"{url[:60]} to load",
        )
        return session

    def evaluate(self, session: str, expression: str, timeout: float = 30) -> Any:
        result = self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            session,
            timeout,
        )
        if "exceptionDetails" in result:
            raise CdpError(result["exceptionDetails"])
        return result["result"].get("value")

    def until_paused(self, session: str, timeout: float) -> tuple[int, float]:
        """Probe with evaluations until one is held back by a human lock.

        A lock set through another gateway replica reaches this socket's replica through the
        lease annotation, so the pause may start a moment after the lock request returns.
        Returns the id of the held call and how long the pause took to start.
        """
        started = time.monotonic()
        while True:
            sent_at = time.monotonic()
            call_id = self.send("Runtime.evaluate", {"expression": "1"}, session)
            try:
                self.reply(call_id, timeout=2)
            except TimeoutError:
                return call_id, sent_at - started
            if time.monotonic() - started > timeout:
                raise AssertionError(f"CDP calls still flowed {timeout}s after the human lock")
