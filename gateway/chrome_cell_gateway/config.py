"""Gateway settings, read from the environment once at startup."""

from __future__ import annotations

import ipaddress
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from yarl import URL

from .models import MAX_TTL_SECONDS
from .store.selector import LabelSelector

SERVICE_ACCOUNT_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")

# Docker resolves container names, which may contain underscores, so allow them too.
_HOSTNAME = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9_.-]*[A-Za-z0-9])?$")
_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


class ConfigError(ValueError):
    """A setting is missing or malformed. The message names the variable."""


@dataclass(frozen=True, slots=True)
class KubernetesSettings:
    api_url: URL
    ca_file: Path
    token_file: Path
    namespace: str
    selector: LabelSelector


@dataclass(frozen=True, slots=True)
class Settings:
    listen_host: str
    listen_port: int
    token: str | None
    public_url: URL | None
    # Static mode when set; Kubernetes mode otherwise.
    cells: tuple[str, ...] | None
    kubernetes: KubernetesSettings | None
    cell_cdp_port: int
    cell_vnc_port: int
    default_ttl_seconds: int
    max_wait_seconds: int
    connect_wait_seconds: int
    log_level: int

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] = os.environ,
        service_account_dir: Path = SERVICE_ACCOUNT_DIR,
    ) -> Settings:
        cells = _cells(env)
        max_wait = _int(env, "MAX_WAIT_SECONDS", 300, minimum=0)
        connect_wait = _int(env, "CONNECT_WAIT_SECONDS", 30, minimum=0)
        if connect_wait > max_wait:
            raise ConfigError(
                f"CONNECT_WAIT_SECONDS ({connect_wait}) must not exceed "
                f"MAX_WAIT_SECONDS ({max_wait})"
            )
        return cls(
            listen_host=_str(env, "LISTEN_HOST") or "0.0.0.0",
            listen_port=_int(env, "LISTEN_PORT", 8080, minimum=1, maximum=65535),
            token=_token(env),
            public_url=_public_url(env),
            cells=cells,
            kubernetes=None if cells else _kubernetes(env, service_account_dir),
            cell_cdp_port=_int(env, "CELL_CDP_PORT", 9223, minimum=1, maximum=65535),
            cell_vnc_port=_int(env, "CELL_VNC_PORT", 3000, minimum=1, maximum=65535),
            default_ttl_seconds=_int(
                env, "DEFAULT_TTL_SECONDS", 300, minimum=0, maximum=MAX_TTL_SECONDS
            ),
            max_wait_seconds=max_wait,
            connect_wait_seconds=connect_wait,
            log_level=_log_level(env),
        )


def _str(env: Mapping[str, str], name: str) -> str | None:
    # Compose files commonly pass `VAR=${VAR:-}`, so an empty value means unset.
    value = env.get(name, "").strip()
    return value or None


def _token(env: Mapping[str, str]) -> str | None:
    # Unlike other settings, set-but-empty is an error: a Secret that lost its value must not
    # silently turn authentication off.
    if "GATEWAY_TOKEN" not in env:
        return None
    token = env["GATEWAY_TOKEN"].strip()
    if not token:
        raise ConfigError("GATEWAY_TOKEN is set but empty; unset it to run without auth")
    return token


def _int(
    env: Mapping[str, str],
    name: str,
    default: int,
    *,
    minimum: int,
    maximum: int | None = None,
) -> int:
    raw = _str(env, name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from None
    if value < minimum or (maximum is not None and value > maximum):
        bound = f">= {minimum}" if maximum is None else f"in [{minimum}, {maximum}]"
        raise ConfigError(f"{name} must be {bound}, got {value}")
    return value


def _cells(env: Mapping[str, str]) -> tuple[str, ...] | None:
    raw = _str(env, "CELLS")
    if raw is None:
        return None
    names = tuple(part.strip() for part in raw.split(","))
    for name in names:
        if not name:
            raise ConfigError(f"CELLS contains an empty entry: {raw!r}")
        if not _HOSTNAME.match(name):
            raise ConfigError(f"CELLS entry {name!r} is not a hostname")
    if len(set(names)) != len(names):
        raise ConfigError(f"CELLS contains duplicates: {raw!r}")
    return names


def _public_url(env: Mapping[str, str]) -> URL | None:
    raw = _str(env, "PUBLIC_URL")
    if raw is None:
        return None
    url = URL(raw.rstrip("/"))
    if url.scheme not in ("http", "https") or not url.host:
        raise ConfigError(f"PUBLIC_URL must be an absolute http(s) URL, got {raw!r}")
    if url.query_string or url.fragment:
        raise ConfigError(f"PUBLIC_URL must not carry a query or fragment, got {raw!r}")
    return url


def _log_level(env: Mapping[str, str]) -> int:
    raw = (_str(env, "LOG_LEVEL") or "INFO").upper()
    if raw not in _LOG_LEVELS:
        raise ConfigError(f"LOG_LEVEL must be one of {', '.join(_LOG_LEVELS)}, got {raw!r}")
    return logging.getLevelNamesMapping()[raw]


def _kubernetes(env: Mapping[str, str], sa_dir: Path) -> KubernetesSettings:
    host = _str(env, "KUBERNETES_SERVICE_HOST")
    port = _str(env, "KUBERNETES_SERVICE_PORT") or "443"
    if host is None:
        raise ConfigError(
            "CELLS is unset, so the gateway runs in Kubernetes mode, but "
            "KUBERNETES_SERVICE_HOST is not set (not running in a pod?)"
        )
    if _is_ipv6(host):
        host = f"[{host}]"
    token_file = sa_dir / "token"
    ca_file = sa_dir / "ca.crt"
    for path in (token_file, ca_file):
        if not path.is_file():
            raise ConfigError(f"Kubernetes mode needs the service-account file {path}")
    namespace = _str(env, "POD_NAMESPACE")
    if namespace is None:
        ns_file = sa_dir / "namespace"
        try:
            namespace = ns_file.read_text().strip()
        except OSError as exc:
            raise ConfigError(
                f"POD_NAMESPACE is unset and {ns_file} is unreadable: {exc}"
            ) from None
        if not namespace:
            raise ConfigError(f"POD_NAMESPACE is unset and {ns_file} is empty")
    return KubernetesSettings(
        api_url=URL(f"https://{host}:{port}"),
        ca_file=ca_file,
        token_file=token_file,
        namespace=namespace,
        selector=_selector(env),
    )


def _selector(env: Mapping[str, str]) -> LabelSelector:
    raw = _str(env, "CELL_SELECTOR") or "app.kubernetes.io/name=chrome-cell"
    try:
        return LabelSelector.parse(raw)
    except ValueError as exc:
        raise ConfigError(f"CELL_SELECTOR: {exc}") from None


def _is_ipv6(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).version == 6
    except ValueError:
        return False
