"""`python -m chrome_cell_gateway`: read the environment, then serve until SIGTERM."""

from __future__ import annotations

import asyncio
import sys

from . import logs, server
from .app import create_app
from .config import ConfigError, Settings


def main() -> None:
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        print(f"chrome-cell-gateway: invalid configuration: {exc}", file=sys.stderr)
        sys.exit(2)
    logs.configure(settings.log_level)
    # Only a Service needs time to stop routing here; a single static gateway has no peer.
    lame_duck = server.LAME_DUCK_SECONDS if settings.kubernetes is not None else 0.0
    asyncio.run(
        server.serve(
            create_app(settings), settings.listen_host, settings.listen_port, lame_duck=lame_duck
        )
    )


if __name__ == "__main__":
    main()
