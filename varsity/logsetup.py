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

import contextvars
import logging
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager

_HANDLER_NAME = "varsity-stdout"

# Correlation (issue #326): the admission a unit of work belongs
# to, carried in a ContextVar so every line emitted while handling
# it — pipeline, agents, gate, sandbox client — is stamped with
# admission=<id> by the handler filter below, without threading
# the id through every call. Lines outside any admission context
# stamp admission=-.
_ADMISSION_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "varsity_admission_id", default=None
)


def set_admission_id(admission_id: str) -> contextvars.Token[str | None]:
    """Set the log correlation id for the current context."""
    return _ADMISSION_ID.set(admission_id)


@contextmanager
def admission_log_context(admission_id: str) -> Iterator[None]:
    """Stamp every log line in this scope with the admission id."""
    token = set_admission_id(admission_id)
    try:
        yield
    finally:
        _ADMISSION_ID.reset(token)


class _AdmissionStamp(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        setattr(record, "admission_id", _ADMISSION_ID.get() or "-")
        return True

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
    handler = next(
        (h for h in root.handlers if h.name == _HANDLER_NAME), None
    )
    if handler is None:
        handler = logging.StreamHandler(sys.stdout)
        handler.name = _HANDLER_NAME
        root.addHandler(handler)
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s "
            "admission=%(admission_id)s %(message)s"
        )
    )
    if not any(
        isinstance(existing, _AdmissionStamp) for existing in handler.filters
    ):
        handler.addFilter(_AdmissionStamp())
    # Azure SDKs log every request at INFO; that drowns stage lines
    # and can carry URLs. Warnings/errors still surface by default.
    for name in ("azure", "httpx", "httpcore", "openai"):
        logging.getLogger(name).setLevel(sdk_level)
