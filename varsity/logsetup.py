"""Live container-log setup: configured level to stdout, flushed.

No entrypoint configured logging before this, so the root default
(WARNING) swallowed every INFO line the code emitted and live runs
were silent in ``az containerapp job logs show --follow`` (Dec 15,
2026 attempts 5-6). PYTHONUNBUFFERED=1 is already in the image;
the handler stream is stdout so lines land in container logs.

Levels are deploy config (issue #248): VARSITY_LOG_LEVEL for the
root logger (default INFO) and VARSITY_LOG_LEVEL_SDK for the chatty
SDK loggers (default WARNING), wired to every workload env in
infra/main.bicep. An unrecognised level refuses startup naming the
variable -- a typo must not silently fall back and hide the very
lines the operator asked for.
"""

from __future__ import annotations

import logging
import os
import sys

_HANDLER_NAME = "varsity-stdout"

_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


def _configured_level(variable: str, default: str) -> int:
    raw = os.environ.get(variable)
    if raw is None:
        return _LEVELS[default]
    level = _LEVELS.get(raw.strip().upper())
    if level is None:
        raise ValueError(
            f"{variable}={raw!r} is not a log level; "
            f"expected one of {', '.join(_LEVELS)}"
        )
    return level


def configure_logging() -> None:
    """Idempotent: root at VARSITY_LOG_LEVEL, SDK loggers apart.

    Both levels are validated before any logger is touched, so a
    bad value fails loud with the previous setup intact.
    """
    root_level = _configured_level("VARSITY_LOG_LEVEL", "INFO")
    sdk_level = _configured_level("VARSITY_LOG_LEVEL_SDK", "WARNING")
    root = logging.getLogger()
    root.setLevel(root_level)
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
    # and can carry URLs. Warnings/errors still surface by default.
    for name in ("azure", "httpx", "httpcore", "openai"):
        logging.getLogger(name).setLevel(sdk_level)
