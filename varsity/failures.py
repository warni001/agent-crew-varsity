"""Redacted per-stage failure records (issue #12).

One JSON log line per failure: stage, error type, redacted and
truncated message, admission id when known. No traceback -- a
traceback can carry request bodies, SAS URLs, and tokens into Log
Analytics, and the journal/outcome already carries the durable
record. This is the cheap observability step before any OTel /
tail-sampling work (deferred: new dependency plus an owner-set
sampling number).
"""

from __future__ import annotations

import json
import logging
import re

_LOG = logging.getLogger("varsity.failures")

# A name carrying a secret marker as a component: AZURE_CLIENT_SECRET,
# GITHUB_TOKEN, --api-key, "client_secret". Components are split on
# -/_ so MONKEY= and keyboard= stay untouched.
_MARKER = (
    r"(?:sig|secret|password|passwd|token|api[-_]?key|access[-_]?key"
    r"|private[-_]?key|credential|authorization|connection[-_]?string)"
)
_NAME = rf"(?:[A-Za-z0-9]+[-_])*{_MARKER}(?:[-_][A-Za-z0-9]+)*"
_VALUE = r"(?:\"[^\"]*\"|'[^']*'|[^\s&\"',;]+)"

# Order matters: structured secrets first, then opaque blobs.
_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----", re.DOTALL), "[redacted-pem]"),
    (re.compile(r"(?i)\bBearer\s+\S+"), "Bearer [redacted]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{8,}"), "[redacted-token]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{8,}"), "[redacted-token]"),
    # Env/assignment form: AZURE_CLIENT_SECRET=x, token='x y'
    (re.compile(rf"(?i)\b({_NAME})\s*=\s*{_VALUE}"), r"\1=[redacted]"),
    # CLI form: --password x, --token=x, --api-key "x y"
    (re.compile(rf"(?i)(--{_NAME})(?:=|\s+){_VALUE}"), r"\1 [redacted]"),
    # JSON form: "client_secret": "x"
    (re.compile(rf"(?i)\"({_NAME})\"\s*:\s*\"[^\"]*\""), r'"\1": "[redacted]"'),
    # Long hex / base64-ish blobs (HMACs, SAS signatures, keys).
    (re.compile(r"\b[0-9a-fA-F]{32,}\b"), "[redacted-hex]"),
    (re.compile(r"\b[A-Za-z0-9+/]{40,}={0,2}\b"), "[redacted-blob]"),
)

_MAX_MESSAGE = 500


def redact(text: str, *, max_message: int | None = _MAX_MESSAGE) -> str:
    """Strip secret-shaped substrings; truncate unless told not to.

    Reviewer findings pass ``max_message=None``: the full text is
    the diagnostic record, redaction still applies.
    """
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text if max_message is None else text[:max_message]


def log_failure(
    stage: str, exc: BaseException, *, admission_id: str | None = None
) -> None:
    """Emit one redacted JSON failure record for ``stage``."""
    record: dict[str, str] = {
        "event": "stage_failure",
        "stage": stage,
        "error_type": type(exc).__name__,
        "error": redact(str(exc)),
    }
    if admission_id is not None:
        record["admission_id"] = admission_id
    _LOG.warning("%s", json.dumps(record, sort_keys=True))


def log_infrastructure_churn(
    stage: str, reason: str, *, admission_id: str | None = None
) -> None:
    """Record infrastructure termination separately from task failure."""
    record: dict[str, str] = {
        "event": "infrastructure_churn",
        "stage": stage,
        "reason": redact(reason),
    }
    if admission_id is not None:
        record["admission_id"] = admission_id
    _LOG.warning("%s", json.dumps(record, sort_keys=True))
