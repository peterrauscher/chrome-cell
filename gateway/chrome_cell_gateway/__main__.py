"""`python -m chrome_cell_gateway`: read the environment, then serve until SIGTERM."""

from __future__ import annotations

import logging
import sys

from aiohttp import web

from . import logs
from .app import create_app
from .config import ConfigError, Settings

# Kubernetes sends SIGTERM and waits terminationGracePeriodSeconds (30 by default).
_SHUTDOWN_TIMEOUT = 20.0


def main() -> None:
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        print(f"chrome-cell-gateway: invalid configuration: {exc}", file=sys.stderr)
        sys.exit(2)
    logs.configure(settings.log_level)
    web.run_app(
        create_app(settings),
        host=settings.listen_host,
        port=settings.listen_port,
        access_log=logging.getLogger("chrome_cell_gateway.access"),
        access_log_class=logs.AccessLogger,
        shutdown_timeout=_SHUTDOWN_TIMEOUT,
        print=None,
    )


if __name__ == "__main__":
    main()
