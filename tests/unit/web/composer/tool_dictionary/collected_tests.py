"""A pytest plugin that tells which tests a collection found, and which marks let one of them pass without a proof."""

from __future__ import annotations

import json

import pytest

LINE = "collected: "
MARKS = frozenset({"skip", "skipif", "xfail"})


def pytest_collection_finish(session: pytest.Session) -> None:
    rows = [{"id": item.nodeid, "marks": sorted({mark.name for mark in item.iter_markers()} & MARKS)} for item in session.items]
    # The terminal's own writer, because pytest captures what a plugin prints.
    session.config.get_terminal_writer().line(f"\n{LINE}{json.dumps(rows)}")
