"""Errors that reach API clients, each with its HTTP status and stable `code`."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import ClassVar


class GatewayError(Exception):
    status = 500
    code = "internal"
    headers: ClassVar[Mapping[str, str]] = MappingProxyType({})
    # Answer with `Connection: close`, so the client reconnects (maybe elsewhere).
    close_connection: ClassVar[bool] = False

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class InvalidRequest(GatewayError):
    status = 400
    code = "invalid_request"


class Unauthorized(GatewayError):
    status = 401
    code = "unauthorized"
    headers = MappingProxyType({"WWW-Authenticate": "Bearer"})


class Forbidden(GatewayError):
    status = 403
    code = "forbidden"


class SessionNotFound(GatewayError):
    status = 404
    code = "session_not_found"


class CellNotFound(GatewayError):
    status = 404
    code = "cell_not_found"


class CellBusy(GatewayError):
    status = 409
    code = "cell_busy"


class CellNotLeased(GatewayError):
    """The desktop belongs to a session; an idle cell must be acquired first."""

    status = 409
    code = "cell_not_leased"


class UpstreamUnavailable(GatewayError):
    """The cell's CDP or desktop endpoint did not answer."""

    status = 502
    code = "upstream_unavailable"


class NoCapacity(GatewayError):
    status = 503
    code = "no_capacity"
    headers = MappingProxyType({"Retry-After": "2"})


class NotReady(GatewayError):
    """The cell store has not completed its first sync."""

    status = 503
    code = "not_ready"
    headers = MappingProxyType({"Retry-After": "1"})


class ShuttingDown(GatewayError):
    """This replica is going away; another one serves the retry."""

    status = 503
    code = "shutting_down"
    headers = MappingProxyType({"Retry-After": "1"})
    close_connection = True


class StoreUnavailable(GatewayError):
    """The Kubernetes API failed, or kept rejecting a write with conflicts."""

    status = 503
    code = "store_unavailable"
    headers = MappingProxyType({"Retry-After": "1"})
