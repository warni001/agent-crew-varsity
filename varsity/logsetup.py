"""Live container-log setup: INFO to stdout, flushed per line.

No entrypoint configured logging before this, so the root default
(WARNING) swallowed every INFO line the code emitted and live runs
were silent in ``az containerapp job logs show --follow`` (Dec 15,
2026 attempts 5-6). PYTHONUNBUFFERED=1 is already in the image;
the handler stream is stdout so lines land in container logs.
"""

from __future__ import annotations

import logging
import sys

_HANDLER_NAME = "varsity-stdout"


def configure_logging() -> None:
    """Idempotent: INFO+ to stdout; chatty SDK loggers at WARNING."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not any(handler.name == _HANDLER_NAME for handler in root.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler.name = _HANDLER_NAME
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)s %(name)s %(message)s"
            )
        )
        root.addHandler(handler)
    # Azure SDKs log every request at INFO; that drowns stage lines
    # and can carry URLs. Warnings/errors still surface.
    for name in ("azure", "httpx", "httpcore", "openai"):
        logging.getLogger(name).setLevel(logging.WARNING)
