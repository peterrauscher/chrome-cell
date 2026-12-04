"""Cells and the leases stored on them, plus their wire formats."""

from __future__ import annotations

import ipaddress
import json
import math
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

LEASE_ANNOTATION = "chrome-cell.peterrauscher.dev/lease"
# Set with the lease so a PodDisruptionBudget can refuse evictions of cells in use.
LEASED_LABEL = "chrome-cell.peterrauscher.dev/leased"
POOL_LABEL = "app.kubernetes.io/instance"
# Set by the operator: whether the cell keeps a profile (logins) across sessions.
PROFILE_LABEL = "chrome-cell.peterrauscher.dev/profile"

STATIC_POOL = "default"
HUMAN_LOCK_HOLDER = "human"
# Far enough for any real session, near enough that the expiry stays a valid datetime.
MAX_TTL_SECONDS = 10 * 365 * 24 * 3600

# secrets.token_urlsafe(16): 22 characters of the URL-safe base64 alphabet.
_NONCE_BYTES = 16
_SESSION_ID = re.compile(
    r"^([A-Za-z0-9](?:[A-Za-z0-9_.-]{0,251}[A-Za-z0-9])?)\.([A-Za-z0-9_-]{22})$"
)
_DNS_LABEL = re.compile(r"^[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?$")

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


def parse_ip(text: str) -> IPAddress | None:
    """`text` as an address in one canonical form, None if it is not one.

    The zone index goes, and IPv4-mapped IPv6 becomes plain IPv4: a dual-stack socket reports
    an IPv4 peer as ::ffff:a.b.c.d, and both spellings must compare equal.
    """
    try:
        address = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


class LockOwner(StrEnum):
    AGENT = "agent"
    HUMAN = "human"


class Profile(StrEnum):
    EPHEMERAL = "ephemeral"
    PERSISTENT = "persistent"


class CellState(StrEnum):
    IDLE = "idle"
    LEASED = "leased"
    UNREADY = "unready"


def format_time(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(raw: str) -> datetime:
    value = datetime.fromisoformat(raw)
    if value.tzinfo is None:
        raise ValueError(f"timestamp without zone: {raw!r}")
    return value.astimezone(UTC)


def _expiry(now: datetime, ttl_seconds: int) -> datetime | None:
    if ttl_seconds == 0:
        return None
    # Timestamps carry whole seconds; round up so a lease never ends before its ttl.
    deadline = now + timedelta(seconds=ttl_seconds)
    return datetime.fromtimestamp(math.ceil(deadline.timestamp()), UTC)


def cell_of_session(session_id: str) -> str | None:
    """The cell named by a well-formed session id `<cell>.<nonce>`, else None."""
    match = _SESSION_ID.match(session_id)
    return match.group(1) if match else None


def is_dns_label(name: str) -> bool:
    """Pod names of cells are RFC 1123 labels; anything else never reaches the API server."""
    return _DNS_LABEL.match(name) is not None


@dataclass(frozen=True, slots=True)
class Lease:
    id: str
    holder: str
    lock: LockOwner
    lock_holder: str
    created_at: datetime
    expires_at: datetime | None
    ttl_seconds: int
    metadata: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def new(
        cls,
        cell: str,
        *,
        holder: str,
        lock: LockOwner,
        ttl_seconds: int,
        metadata: Mapping[str, str],
        now: datetime,
    ) -> Lease:
        return cls(
            id=f"{cell}.{secrets.token_urlsafe(_NONCE_BYTES)}",
            holder=holder,
            lock=lock,
            lock_holder=(holder or HUMAN_LOCK_HOLDER) if lock is LockOwner.HUMAN else "",
            created_at=now.replace(microsecond=0),
            expires_at=_expiry(now, ttl_seconds),
            ttl_seconds=ttl_seconds,
            metadata=metadata,
        )

    def expired(self, now: datetime) -> bool:
        return self.expires_at is not None and self.expires_at <= now

    def renewed(self, now: datetime) -> Lease:
        return replace(self, expires_at=_expiry(now, self.ttl_seconds))

    def locked_by_human(self, holder: str) -> Lease:
        return replace(self, lock=LockOwner.HUMAN, lock_holder=holder or HUMAN_LOCK_HOLDER)

    def unlocked(self) -> Lease:
        return replace(self, lock=LockOwner.AGENT, lock_holder="")

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "holder": self.holder,
            "lock": self.lock.value,
            "lockHolder": self.lock_holder,
            "createdAt": format_time(self.created_at),
            "expiresAt": format_time(self.expires_at) if self.expires_at else None,
            "ttlSeconds": self.ttl_seconds,
            "metadata": dict(self.metadata),
        }

    def to_annotation(self) -> str:
        return json.dumps(self.to_json(), separators=(",", ":"))

    @classmethod
    def from_annotation(cls, raw: str) -> Lease:
        """Raises ValueError for anything this gateway did not write."""
        try:
            data = json.loads(raw)
            expires = data["expiresAt"]
            lease = cls(
                id=_string(data["id"]),
                holder=_string(data.get("holder", "")),
                lock=LockOwner(data.get("lock", LockOwner.AGENT)),
                lock_holder=_string(data.get("lockHolder", "")),
                created_at=parse_time(data["createdAt"]),
                expires_at=None if expires is None else parse_time(expires),
                ttl_seconds=int(data["ttlSeconds"]),
                metadata=_string_map(data.get("metadata", {})),
            )
        except (KeyError, TypeError, AttributeError, json.JSONDecodeError) as exc:
            raise ValueError(f"malformed lease annotation: {exc}") from exc
        if cell_of_session(lease.id) is None:
            raise ValueError(f"malformed lease id {lease.id!r}")
        return lease


def _string(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError(f"expected a string, got {type(value).__name__}")
    return value


def _string_map(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        raise TypeError("metadata must be an object")
    return {_string(k): _string(v) for k, v in value.items()}


_DIGITS = re.compile(r"(\d+)")


def _natural_key(name: str) -> tuple[str | int, ...]:
    # "pool-10" sorts after "pool-9": re.split with a group alternates text and digits.
    parts = _DIGITS.split(name)
    return tuple(int(p) if i % 2 else p for i, p in enumerate(parts))


def version_number(version: str) -> int | None:
    # Kubernetes resourceVersions are opaque strings, but every real API server issues etcd
    # revisions, which grow across all objects. Like client-go's mutation cache, the store
    # orders observations by them when they parse.
    try:
        return int(version)
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class Cell:
    name: str
    pool: str
    cdp_address: str
    vnc_address: str
    ready: bool
    terminating: bool
    # The pod reached a terminal phase (Failed/Succeeded): its browser will never come back.
    stopped: bool
    profile: Profile
    # True when the lease annotation exists, even if it failed to parse into `lease`.
    leased: bool
    lease: Lease | None
    uid: str
    version: str
    # Every address the cell's pod has (Kubernetes: status.podIPs), as parse_ip returns them.
    addresses: frozenset[IPAddress] = frozenset()

    @property
    def state(self) -> CellState:
        if self.terminating:
            return CellState.UNREADY
        if self.leased:
            return CellState.LEASED
        return CellState.IDLE if self.ready else CellState.UNREADY

    @property
    def idle(self) -> bool:
        return self.state is CellState.IDLE

    @property
    def session(self) -> Lease | None:
        """The live session. A terminating pod is gone, whatever annotations it carries."""
        return None if self.terminating else self.lease

    def holds(self, session_id: str) -> bool:
        session = self.session
        return session is not None and session.id == session_id

    @property
    def owner(self) -> tuple[str, str | None] | None:
        """Who the cell's browser belongs to right now: (pod uid, session id or None).

        Sockets opened under one owner are closed as soon as the owner changes.
        """
        if self.terminating:
            return None
        if self.lease is not None:
            return (self.uid, self.lease.id)
        return (self.uid, "unreadable lease" if self.leased else None)

    @property
    def sort_key(self) -> tuple[str, tuple[str | int, ...]]:
        return (self.pool, _natural_key(self.name))
