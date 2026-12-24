"""A write of a worker and its sign-off at the same moment, on two PostgreSQL connections.

When a worker has left the run, another one gets its lease at once. That is
safe only if none of its writes can still come: a write that is under way
commits before the sign-off, and one that comes during it is refused.

The writes are those of ``_WRITES``. Eviction by maintenance and the takeover
of a finished run for an export use the same lock and are not raced here.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import count
from typing import Any

import pytest
from sqlalchemy import Engine, event, select
from sqlalchemy.engine import Connection
from tests.fixtures.landscape import expire_leader_seat, make_factory
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.landscape.test_claim_writes_after_lost_authority import _contents, _refusals
from tests.unit.core.landscape.test_leases_of_departed_workers import _WRITES, _enqueue, _Writer, _writer

from elspeth.contracts.coordination import CoordinationToken, mint_worker_id
from elspeth.contracts.enums import RunStatus, TerminalPath
from elspeth.contracts.errors import RunMembershipLostError
from elspeth.contracts.row_data import CallDataState
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import run_workers_table, token_outcomes_table, token_work_items_table

pytestmark = [pytest.mark.testcontainer, pytest.mark.timeout(120)]

_JOINED = ("a joined worker signs off", "the end of the run signs a joined worker off")
_LEADER = ("a leader gives its seat back", "another leader takes the seat")
# A sign-off changes these itself, and a refusal is recorded in the last one.
_COORDINATION = {"runs", "run_workers", "run_coordination", "run_coordination_events"}
_NUMBER = count()
# A call is recorded first, and its payloads are attached in a transaction of their own.
_TRANSACTIONS = {"call": 2}

_both_sides = pytest.mark.parametrize("sign_off", [*_JOINED, *_LEADER])
_every_write = pytest.mark.parametrize("write", _WRITES)


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@dataclass(frozen=True)
class _Race:
    """The worker writes through one database handle, its sign-off goes through another, the test looks through a third."""

    writer: _Writer
    writing: Engine
    leaving: Engine
    observer: LandscapeDB
    other: RecorderFactory
    pool: ThreadPoolExecutor

    def take_seat(self) -> CoordinationToken:
        run_id = self.writer.setup.run_id
        return self.other.run_coordination.acquire_run_leadership(
            run_id=run_id, worker_id=mint_worker_id(run_id), window_seconds=60.0, entry_point="resume"
        )

    def sign_off(self, how: str) -> CoordinationToken | None:
        """Let the worker leave; return the seat if a leader holds it afterwards."""
        seat = self.writer.setup.coordination_token
        match how:
            case "a joined worker signs off":
                self.other.run_coordination.depart_worker(member_token=self.writer.member)
                return seat
            case "the end of the run signs a joined worker off":
                self.other.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=seat)
                self.other.run_coordination.release_seat(token=seat)
                return None
            case "a leader gives its seat back":
                self.other.run_coordination.release_seat(token=seat)
                return None
            case "another leader takes the seat":
                return self.take_seat()
        raise AssertionError(how)

    def status(self) -> str:
        workers = run_workers_table.c
        with self.observer.read_only_connection() as conn:
            return str(conn.execute(select(workers.status).where(workers.worker_id == self.writer.member.worker_id)).scalar_one())

    def lease_owners(self) -> set[str | None]:
        items = token_work_items_table.c
        with self.observer.read_only_connection() as conn:
            return set(conn.execute(select(items.lease_owner).where(items.run_id == self.writer.setup.run_id)).scalars())

    def written(self) -> dict[str, list[str]]:
        return {name: rows for name, rows in _contents(self.observer).items() if name not in _COORDINATION}

    def outcomes(self) -> list[tuple[str, str | None, str, bool]]:
        outcomes = token_outcomes_table.c
        columns = (outcomes.token_id, outcomes.outcome, outcomes.path, outcomes.completed)
        with self.observer.read_only_connection() as conn:
            return [tuple(row) for row in conn.execute(select(*columns).where(outcomes.run_id == self.writer.setup.run_id))]

    def start_and_block(self, call: Callable[[], Any], engine: Engine, *, behind: int) -> Future[Any]:
        """Start ``call`` and return when PostgreSQL reports that its transaction waits for the backend ``behind``."""
        backends: list[int] = []

        def note(conn: Connection, *_rest: object) -> None:
            backends.append(_backend(conn))

        event.listen(engine, "before_cursor_execute", note)
        try:
            started = self.pool.submit(call)
            until = time.monotonic() + 30
            while time.monotonic() < until:
                assert not started.done(), f"it did not wait: {started}"
                if backends:
                    with self.observer.engine.connect() as conn:
                        query = "SELECT %s = ANY(pg_blocking_pids(%s))"
                        if conn.exec_driver_sql(query, (behind, backends[-1])).scalar_one():
                            return started
                time.sleep(0.01)
            raise AssertionError("PostgreSQL reported no wait")
        finally:
            event.remove(engine, "before_cursor_execute", note)


def _backend(conn: Connection) -> int:
    return int(conn.connection.driver_connection.info.backend_pid)


@contextmanager
def _race(url: str, how: str, write: str) -> Iterator[_Race]:
    databases = [LandscapeDB.from_url(url) for _ in range(3)]
    writing, leaving, observer = databases
    try:
        writer = _writer(leader=how in _LEADER, db=writing, worker_id=f"peer-{next(_NUMBER)}")
        if write == "take a row":
            assert _enqueue(writer)
        if how == "another leader takes the seat":
            expire_leader_seat(writing, writer.setup.run_id)
        with ThreadPoolExecutor(max_workers=1) as pool:
            yield _Race(writer, writing.engine, leaving.engine, observer, make_factory(leaving), pool)
    finally:
        for database in databases:
            database.close()


@contextmanager
def _before_each_commit(engine: Engine, act: Callable[[int, list[str]], None]) -> Iterator[None]:
    """Before a transaction that wrote commits, call ``act`` with its backend and its writing statements."""
    statements: list[str] = []

    def begin(_conn: Connection) -> None:
        statements.clear()

    def note(_conn: Connection, _cursor: Any, statement: str, *_rest: object) -> None:
        if statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "WITH")):
            statements.append(" ".join(statement.split()))

    def commit(conn: Connection) -> None:
        if statements:
            act(_backend(conn), list(statements))

    listeners: list[tuple[str, Callable[..., None]]] = [("begin", begin), ("before_cursor_execute", note), ("commit", commit)]
    for name, listener in listeners:
        event.listen(engine, name, listener)
    try:
        yield
    finally:
        for name, listener in listeners:
            event.remove(engine, name, listener)


@_both_sides
@_every_write
def test_a_write_under_way_commits_before_the_sign_off(postgres_url: str, write: str, sign_off: str) -> None:
    with _race(postgres_url, sign_off, write) as race:
        before, refusals, waiting = race.written(), _refusals(race.observer), []
        transactions: list[list[str]] = []

        def at_commit(backend: int, statements: list[str]) -> None:
            transactions.append(statements)
            if len(transactions) == _TRANSACTIONS.get(write, 1):
                waiting.append(race.start_and_block(lambda: race.sign_off(sign_off), race.leaving, behind=backend))
                # Everyone else still sees a worker of the run, so nobody can take its lease.
                assert race.status() == "active"

        with _before_each_commit(race.writing, at_commit):
            _WRITES[write](race.writer)
        assert len(transactions) == _TRANSACTIONS.get(write, 1), transactions
        [leaving] = waiting
        leaving.result(timeout=30)

        assert race.status() in ("departed", "evicted")
        assert _refusals(race.observer) == refusals
        if write != "call index":  # It reserves the number in memory and stores nothing.
            assert race.written() != before


@_both_sides
def test_a_sign_off_between_a_call_and_its_payloads_refuses_the_payloads(postgres_url: str, sign_off: str) -> None:
    """The call stays on record with its hashes, and says that its payloads were not stored."""
    with _race(postgres_url, sign_off, "call") as race:
        refusals, waiting = _refusals(race.observer), []
        execution, state_id = race.other.execution, race.writer.state_id

        def at_commit(backend: int, _statements: list[str]) -> None:
            if not waiting:
                waiting.append(race.start_and_block(lambda: race.sign_off(sign_off), race.leaving, behind=backend))

        def let_it_leave(_conn: Connection) -> None:
            if waiting:
                waiting[0].result(timeout=30)

        event.listen(race.writing, "begin", let_it_leave)
        try:
            with _before_each_commit(race.writing, at_commit), pytest.raises(RunMembershipLostError, match="record_call_payload_refs"):
                _WRITES["call"](race.writer)
        finally:
            event.remove(race.writing, "begin", let_it_leave)

        assert race.status() in ("departed", "evicted")
        assert _refusals(race.observer) == refusals + 1
        [call] = race.other.query.get_calls(state_id)
        assert call.request_hash and call.response_hash
        assert (call.request_ref, call.response_ref) == (None, None)
        assert execution.get_call_request_data(call.call_id).state is CallDataState.HASH_ONLY
        assert execution.get_call_response_data(call.call_id).state is CallDataState.HASH_ONLY


@_both_sides
@_every_write
def test_a_write_that_comes_during_the_sign_off_is_refused(postgres_url: str, write: str, sign_off: str) -> None:
    with _race(postgres_url, sign_off, write) as race:
        before, refusals, waiting = race.written(), _refusals(race.observer), []

        def at_commit(backend: int, statements: list[str]) -> None:
            if not waiting and any(statement.startswith("UPDATE run_workers") for statement in statements):
                waiting.append(race.start_and_block(lambda: _WRITES[write](race.writer), race.writing, behind=backend))

        with _before_each_commit(race.leaving, at_commit):
            seat = race.sign_off(sign_off)
        [writing] = waiting
        with pytest.raises(RunMembershipLostError):
            writing.result(timeout=30)

        assert race.status() in ("departed", "evicted")
        after, claimed = race.written(), race.writer.claim.token_id
        if sign_off == "the end of the run signs a joined worker off":
            # It closes the account of the row that nobody finished.
            assert race.outcomes() == [(claimed, None, TerminalPath.ABANDONED.value, False)]
            after["token_outcomes"] = before["token_outcomes"]
        assert after == before
        assert _refusals(race.observer) > refusals

        # Another worker gets the lease, and the former holder still cannot write.
        seat = race.take_seat() if seat is None else seat
        assert race.other.scheduler.recover_expired_leases(coordination_token=seat) == 1
        assert race.writer.member.worker_id not in race.lease_owners()
        given = race.written()
        with pytest.raises(RunMembershipLostError):
            _WRITES[write](race.writer)
        assert race.written() == given
