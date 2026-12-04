"""Human handoff: the lock pauses the agent, the cast streams the page and carries human input."""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any

from websockets.sync.client import ClientConnection, connect

from support.cdp import Cdp
from support.gateway import Gateway
from support.pages import INPUT_PAGE, marker_page
from support.wait import holds, until

Json = dict[str, Any]


def test_human_lock_pauses_agent(gw: Gateway, measure) -> None:
    """A human lock holds the agent's in-flight CDP call; unlocking completes it"""
    session = gw.acquire()
    with Cdp(session["cdpUrl"], gw.auth) as cdp:
        page = cdp.open_page(marker_page("lock"))
        assert cdp.evaluate(page, "1 + 1") == 2

        locked = gw.lock(session["id"], holder="e2e-human")
        assert (locked["lock"], locked["lockHolder"]) == ("human", "e2e-human")
        held, delay = cdp.until_paused(page, timeout=15)
        measure("lock_to_pause_seconds", delay, "s")
        call = cdp.send("Runtime.evaluate", {"expression": "document.title"}, page)

        def still_held() -> bool:
            try:
                cdp.reply(call, timeout=0.2)
            except TimeoutError:
                return True
            return False

        holds(still_held, duration=2, what="the paused CDP call")

        assert gw.unlock(session["id"])["lock"] == "agent"
        # Held frames are flushed in order once the agent has the lock back.
        assert cdp.reply(held, timeout=15)["result"]["value"] == 1
        assert cdp.reply(call, timeout=15)["result"]["value"] == "lock"


def test_cast_frames_and_human_input(gw: Gateway, screenshots: Path) -> None:
    """The cast streams JPEG frames, and its input reaches the page only under a human lock"""
    session = gw.acquire()
    with Cdp(session["cdpUrl"], gw.auth) as cdp:
        page = cdp.open_page(INPUT_PAGE)
        cast_url = f"{gw.ws_url}/v1/sessions/{session['id']}/cast"
        with connect(cast_url, additional_headers=gw.auth, max_size=None) as cast:
            hello = _next(cast, "hello")
            assert hello["session"]["id"] == session["id"]
            frame = base64.b64decode(_next(cast, "frame")["data"])
            assert frame[:2] == b"\xff\xd8", "frames are JPEG"
            (screenshots / "cast-frame.jpg").write_bytes(frame)

            click = _click(100, 100)
            for message in click:
                cast.send(json.dumps(message))
            holds(
                lambda: cdp.evaluate(page, "document.title") == "ready",
                duration=2,
                what="the page ignoring input while the agent holds the lock",
            )

            cast.send(json.dumps({"type": "lock", "holder": "e2e-human"}))
            assert _next(cast, "session")["session"]["lock"] == "human"
            for message in click:
                cast.send(json.dumps(message))
            # The cast handles messages in order, so the click lands before the unlock.
            cast.send(json.dumps({"type": "unlock"}))
            assert _next(cast, "session")["session"]["lock"] == "agent"
        until(
            lambda: cdp.evaluate(page, "document.title") == "clicked",
            timeout=15,
            what="the human click to reach the page",
        )


def _click(x: int, y: int) -> list[Json]:
    base = {"type": "input", "kind": "mouse", "x": x, "y": y, "button": "left", "clickCount": 1}
    return [{**base, "event": "mousePressed"}, {**base, "event": "mouseReleased"}]


def _next(cast: ClientConnection, kind: str, timeout: float = 30) -> Json:
    """The next cast message of type `kind`, skipping others (frames arrive continuously)."""
    deadline = time.monotonic() + timeout
    while True:
        # recv raises TimeoutError once the deadline has passed.
        message = json.loads(cast.recv(timeout=max(0.0, deadline - time.monotonic())))
        assert message["type"] != "error", message
        if message["type"] == kind:
            return message
