"""`python -m support.collect`: write the stack's logs into the artifacts.

The run scripts call it on every exit, pass or fail, before tearing the stack down.
"""

from __future__ import annotations

from .stack import from_env


def main() -> None:
    stack = from_env()
    stack.dump_logs(stack.artifacts / "logs")


if __name__ == "__main__":
    main()
