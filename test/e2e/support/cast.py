"""The cast WebSocket: a session's live screencast, its lock messages and human input."""

from __future__ import annotations

import json
import time
from typing import Any

from websockets.sync.client import ClientConnection, connect

from .gateway import Gateway

Json = dict[str, Any]


def open_cast(gw: Gateway, session_id: str) -> ClientConnection:
    """Connect to the session's cast as the dashboard does; use as a context manager."""
    url = f"{gw.ws_url}/v1/sessions/{session_id}/cast"
    return connect(url, additional_headers=gw.auth, max_size=None)


def next_message(cast: ClientConnection, kind: str, timeout: float = 30) -> Json:
    """The next cast message of type `kind`, skipping others (frames arrive continuously)."""
    deadline = time.monotonic() + timeout
    while True:
        # recv raises TimeoutError once the deadline has passed.
        message = json.loads(cast.recv(timeout=max(0.0, deadline - time.monotonic())))
        assert message["type"] != "error", message
        if message["type"] == kind:
            return message


def take_control(cast: ClientConnection, holder: str = "e2e-human") -> None:
    """Take the human lock through the cast and wait until the cast confirms it."""
    cast.send(json.dumps({"type": "lock", "holder": holder}))
    assert next_message(cast, "session")["session"]["lock"] == "human"


def hand_back(cast: ClientConnection) -> None:
    """Return the lock to the agent through the cast and wait until the cast confirms it."""
    cast.send(json.dumps({"type": "unlock"}))
    assert next_message(cast, "session")["session"]["lock"] == "agent"
