"""Independent lock holders and probes for settlement retries."""

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from typing import Any, get_args

import pytest
from sqlalchemy import Connection, select

from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_namespaces_table
from elspeth.core.payload_ledger import arbitration
from elspeth.core.payload_ledger.store import LedgerStore
from tests.fixtures.payload_files import ledger_store


class _Recorder:
    def __init__(self) -> None:
        self.added: list[dict[str, str]] = []

    def add(self, amount: int, attributes: dict[str, str]) -> None:
        # Nothing but the two closed sets may reach telemetry.
        assert amount == 1
        assert set(attributes) == {"phase", "reason"}
        assert attributes["phase"] in get_args(arbitration.Phase.__value__) and attributes["reason"] in get_args(
            arbitration._Reason.__value__
        )
        self.added.append(dict(attributes))


class Counts:
    """Stand-ins for the three counters. Each keeps every increment and its attributes."""

    def __init__(self) -> None:
        self.waits, self.retries, self.exhausted = _Recorder(), _Recorder(), _Recorder()

    @staticmethod
    def of(recorder: _Recorder, **attributes: str) -> int:
        return sum(1 for item in recorder.added if all(item[key] == value for key, value in attributes.items()))

    def nothing(self) -> bool:
        return not (self.waits.added or self.retries.added or self.exhausted.added)


def record_counts(monkeypatch: pytest.MonkeyPatch) -> Counts:
    recorded = Counts()
    monkeypatch.setattr(arbitration, "_PHASE_WAITS", recorded.waits)
    monkeypatch.setattr(arbitration, "_PHASE_RETRIES", recorded.retries)
    monkeypatch.setattr(arbitration, "_PHASE_EXHAUSTED", recorded.exhausted)
    return recorded


def shipped_store(db: LandscapeDB, root: Path) -> tuple[LedgerStore, RunPayloadPolicy]:
    policy = RunPayloadPolicy.for_storage(shared=False)
    return ledger_store(db, root, policy=policy), policy


@contextmanager
def hold_database(db: LandscapeDB, release: Event) -> Iterator[None]:
    """Another writer keeps the lock a writer needs: the namespace row, and on SQLite the whole database."""
    holding = Event()

    def hold() -> None:
        with db.write_connection() as blocker:
            blocker.execute(select(payload_namespaces_table).with_for_update()).all()
            holding.set()
            assert release.wait(60)

    with ThreadPoolExecutor(max_workers=1) as pool:
        holder = pool.submit(hold)
        try:
            assert holding.wait(20)
            yield
        finally:
            release.set()
            holder.result()


def first_call_fails(original: Callable[..., Any], failure: Callable[[Connection], None]) -> tuple[Callable[..., Any], list[Connection]]:
    """Do the real work on the phase's connection, then fail the first call before its COMMIT."""
    seen: list[Connection] = []

    def run(conn: Connection, *args: Any, **kwargs: Any) -> Any:
        result = original(conn, *args, **kwargs)
        seen.append(conn)
        if len(seen) == 1:
            failure(conn)
        return result

    return run, seen
