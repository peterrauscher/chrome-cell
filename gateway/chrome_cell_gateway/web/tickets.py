"""Per-session tickets: the only credential a browser carries as a cookie.

Pages served from a cell (the KasmVNC desktop, Chrome's DevTools frontend) are untrusted
content on the gateway's origin, so their cookie must not be the gateway token. A ticket is
bound to one session and one zone (a cell's desktop, or a session's DevTools), and expires.
Every replica derives the same signing key from GATEWAY_TOKEN, so none needs shared state.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

TICKET_COOKIE = "chrome_cell_ticket"
TICKET_SECONDS = 12 * 3600
_KEY_CONTEXT = b"chrome-cell gateway ticket key v1"


class Zone(StrEnum):
    DESKTOP = "desktop"
    DEVTOOLS = "devtools"


@dataclass(frozen=True, slots=True)
class Ticket:
    zone: Zone
    session: str
    cell: str
    expires: int


class Tickets:
    def __init__(self, token: str, clock: Callable[[], float] = time.time) -> None:
        self._key = hmac.new(token.encode(), _KEY_CONTEXT, hashlib.sha256).digest()
        self._clock = clock

    def issue(self, zone: Zone, session: str, cell: str) -> str:
        expires = int(self._clock()) + TICKET_SECONDS
        payload = _b64(json.dumps([zone.value, session, cell, expires], separators=(",", ":")))
        return f"{payload}.{_b64(self._sign(payload))}"

    def verify(self, raw: str) -> Ticket | None:
        """The ticket if it is ours, intact and unexpired; None otherwise."""
        payload, dot, signature = raw.partition(".")
        if not dot:
            return None
        try:
            given = _unb64(signature)
        except ValueError:
            return None
        if not hmac.compare_digest(given, self._sign(payload)):
            return None
        try:
            zone, session, cell, expires = json.loads(_unb64(payload))
            ticket = Ticket(Zone(zone), str(session), str(cell), int(expires))
        except (ValueError, TypeError):
            return None
        return ticket if ticket.expires > self._clock() else None

    def _sign(self, payload: str) -> bytes:
        return hmac.new(self._key, payload.encode(), hashlib.sha256).digest()


def _b64(data: str | bytes) -> str:
    raw = data.encode() if isinstance(data, str) else data
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, TypeError) as exc:
        raise ValueError("not base64url") from exc
