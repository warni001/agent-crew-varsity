"""Correlation ids on log lines (issue #326).

Every line emitted while handling an admission is stamped
admission=<id> by the logsetup handler filter, fed by a
ContextVar; lines outside any admission stamp admission=-.
One admission's full trace — task app, sandbox, settlement —
is then a single query instead of a join across formats.
"""

from __future__ import annotations

import io
import logging
import sys

import pytest

from varsity.logsetup import admission_log_context, configure_logging


def _capture(monkeypatch: pytest.MonkeyPatch) -> io.StringIO:
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stream)
    root = logging.getLogger()
    # Rebind: configure_logging keeps an existing handler, whose
    # stream is the old stdout; drop it so it re-adds on ours.
    for handler in list(root.handlers):
        if handler.name == "varsity-stdout":
            root.removeHandler(handler)
    configure_logging()
    return stream


def test_lines_inside_context_carry_the_admission_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = _capture(monkeypatch)
    log = logging.getLogger("varsity.correlation.inside")
    with admission_log_context("adm-9"):
        log.info("inside the run")
    lines = stream.getvalue().splitlines()
    inside = next(line for line in lines if "inside the run" in line)
    assert "admission=adm-9" in inside


def test_lines_outside_context_stamp_dash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = _capture(monkeypatch)
    log = logging.getLogger("varsity.correlation.outside")
    log.info("no admission here")
    line = next(
        line for line in stream.getvalue().splitlines() if "no admission" in line
    )
    assert "admission=-" in line


def test_nested_contexts_restore_the_outer_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = _capture(monkeypatch)
    log = logging.getLogger("varsity.correlation.nested")
    with admission_log_context("adm-outer"):
        with admission_log_context("adm-inner"):
            log.info("inner line")
        log.info("outer line")
    lines = stream.getvalue().splitlines()
    inner = next(line for line in lines if "inner line" in line)
    outer = next(line for line in lines if "outer line" in line)
    assert "admission=adm-inner" in inner
    assert "admission=adm-outer" in outer
