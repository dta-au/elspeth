from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from time import monotonic, sleep
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, text

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time


@dataclass
class _Clock:
    """The database time and the process time of the payload ledger, moved ahead together."""

    ahead: timedelta = field(default_factory=timedelta)

    def database(self, conn: Connection) -> datetime:
        return read_landscape_decision_time(conn) + self.ahead

    def process(self) -> float:
        return monotonic() + self.ahead.total_seconds()


@contextmanager
def moved_clock() -> Iterator[_Clock]:
    moved = _Clock()
    with ExitStack() as patches:
        for name, module in tuple(sys.modules.items()):
            if name.startswith("elspeth.core.payload_ledger.") or name == "elspeth.contracts.payload_policy":
                if vars(module).get("read_landscape_decision_time") is read_landscape_decision_time:
                    patches.enter_context(patch.object(module, "read_landscape_decision_time", moved.database))
                if vars(module).get("monotonic") is monotonic:
                    patches.enter_context(patch.object(module, "monotonic", moved.process))
        yield moved


@pytest.fixture(name="clock")
def controlled_clock() -> Iterator[_Clock]:
    with moved_clock() as moved:
        yield moved


def _wait_until_blocked(db: LandscapeDB) -> None:
    """Return once a session of this database waits for a row lock on PostgreSQL."""
    until = monotonic() + 20
    blocked = text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'")
    while monotonic() < until:
        with db.engine.connect() as conn:
            if conn.scalar(blocked):
                return
        sleep(0.05)
    pytest.fail("Nobody waits for the lock")
