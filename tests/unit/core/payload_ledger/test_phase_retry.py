"""A short database stall must not end a payload acquisition.

Each phase of an acquisition is one transaction. A lock wait, time limit or
lost connection before its COMMIT repeats that phase alone, until the
operation budget ends. A failure at COMMIT is never repeated.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, select
from sqlalchemy.exc import DBAPIError, OperationalError

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import PayloadAttemptState, payload_attempts_table, payload_namespaces_table
from elspeth.core.payload_ledger import arbitration
from elspeth.core.payload_ledger import store as module
from elspeth.core.payload_ledger.arbitration import PayloadContentionError, PayloadDeadlineError, retry_phase
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from elspeth.core.payload_ledger.store import LedgerStore
from elspeth.core.retention import purge as retention_purge
from tests.unit.core.payload_ledger.test_store import _DATA, _KEY, _store

PHASES = frozenset({"claim", "seal", "abort", "confirmation"})
REASONS = frozenset({"lock", "deadlock", "serialization", "statement_timeout", "idle_timeout", "disconnect"})


@pytest.fixture(name="ledger_db")
def sqlite_ledger(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as db:
        yield db


class _Recorder:
    def __init__(self) -> None:
        self.added: list[dict[str, str]] = []

    def add(self, amount: int, attributes: dict[str, str]) -> None:
        # Nothing but the two closed sets may reach telemetry.
        assert amount == 1
        assert set(attributes) == {"phase", "reason"}
        assert attributes["phase"] in PHASES and attributes["reason"] in REASONS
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


@pytest.fixture(name="counts")
def recorded_counts(monkeypatch: pytest.MonkeyPatch) -> Counts:
    return record_counts(monkeypatch)


def shipped_store(db: LandscapeDB, root: Path) -> tuple[LedgerStore, RunPayloadPolicy]:
    policy = RunPayloadPolicy.for_storage(shared=False)
    return replace(_store(db, root), limits=policy.limits), policy


def attempt_states(db: LandscapeDB) -> list[str]:
    with db.connection() as conn:
        return list(conn.execute(select(payload_attempts_table.c.state)).scalars())


@contextmanager
def hold_database(db: LandscapeDB, release: Event) -> Iterator[None]:
    """Another writer keeps the lock every claim needs: the namespace row, and on SQLite the whole database."""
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


def contend(conn: Connection) -> None:
    raise PayloadContentionError("injected lock wait")


def retryable_before_commit(db: LandscapeDB) -> OperationalError:
    """A database error that would be repeated, had it arrived before COMMIT."""
    cause: Exception
    if db.engine.dialect.name == "sqlite":
        busy = sqlite3.OperationalError("database is locked")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
        cause = busy
    else:
        cause = ConnectionResetError("reply lost")
    error = OperationalError("COMMIT", None, cause, connection_invalidated=True)
    assert arbitration._transient(error, db) is not None
    return error


class PhaseRetryCases:
    @pytest.mark.parametrize("phase", ["claim", "seal"])
    def test_wait_before_commit_repeats_only_that_phase(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, phase: str) -> None:
        store = _store(ledger_db, tmp_path)
        claim, claims = first_call_fails(module.claim_on, contend if phase == "claim" else lambda conn: None)
        seal, seals = first_call_fails(module.seal_on, contend if phase == "seal" else lambda conn: None)
        with patch.object(module, "claim_on", side_effect=claim), patch.object(module, "seal_on", side_effect=seal):
            sealed = store.acquire(_DATA, deadline=monotonic() + 20)
        repeated, other = (claims, seals) if phase == "claim" else (seals, claims)
        assert len(repeated) == 2 and repeated[0] is not repeated[1]
        assert len(other) == 1
        # The first transaction rolled back whole, so only one attempt exists.
        assert attempt_states(ledger_db) == [PayloadAttemptState.SEALED]
        assert store.read_held(sealed, _KEY) == _DATA
        assert counts.waits.added == counts.retries.added == [{"phase": phase, "reason": "lock"}]
        assert counts.exhausted.added == []

    def test_wait_in_a_confirmation_read_repeats_the_read_and_not_the_commit(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts
    ) -> None:
        store = _store(ledger_db, tmp_path)
        matches, reads = first_call_fails(module.matches_attempt_on, contend)
        with (
            patch.object(module, "matches_attempt_on", side_effect=matches),
            patch.object(module, "claim_on", wraps=module.claim_on) as claim,
            patch.object(module, "seal_on", wraps=module.seal_on) as seal,
        ):
            sealed = store.acquire(_DATA, deadline=monotonic() + 20)
        assert claim.call_count == seal.call_count == 1
        # Two reads confirmed the claim, one the seal.
        assert len(reads) == 3 and reads[0] is not reads[1]
        assert attempt_states(ledger_db) == [PayloadAttemptState.SEALED]
        assert store.read_held(sealed, _KEY) == _DATA
        assert counts.waits.added == counts.retries.added == [{"phase": "confirmation", "reason": "lock"}]
        assert counts.exhausted.added == []

    @pytest.mark.parametrize("committed", [True, False], ids=["reply-lost", "commit-failed"])
    def test_failure_at_commit_is_decided_by_the_confirmation_read_and_never_repeated(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, monkeypatch: pytest.MonkeyPatch, committed: bool
    ) -> None:
        store = _store(ledger_db, tmp_path)
        commit = ledger_db.engine.dialect.do_commit
        claim = module.claim_on
        claims: list[Connection] = []
        failed: list[bool] = []

        def claimed(conn: Connection, *args: Any, **kwargs: Any) -> Any:
            claims.append(conn)
            return claim(conn, *args, **kwargs)

        def fail_the_claim_commit(raw: Any) -> None:
            if len(claims) != 1 or failed:
                commit(raw)
                return
            failed.append(True)
            if committed:
                commit(raw)
            raise retryable_before_commit(ledger_db)

        monkeypatch.setattr(ledger_db.engine.dialect, "do_commit", fail_the_claim_commit)
        with patch.object(module, "claim_on", side_effect=claimed):
            if committed:
                sealed = store.acquire(_DATA, deadline=monotonic() + 20)
                assert store.read_held(sealed, _KEY) == _DATA
            else:
                with pytest.raises(PayloadCommitUnknown):
                    store.acquire(_DATA, deadline=monotonic() + 20)
        assert failed == [True]
        assert len(claims) == 1
        assert attempt_states(ledger_db) == ([PayloadAttemptState.SEALED] if committed else [])
        assert counts.nothing()

    def test_unclassified_failure_is_not_repeated(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        store = _store(ledger_db, tmp_path)

        def break_statement(conn: Connection) -> None:
            conn.exec_driver_sql("SELECT * FROM missing_table")

        claim, claims = first_call_fails(module.claim_on, break_statement)
        with patch.object(module, "claim_on", side_effect=claim), pytest.raises(DBAPIError) as failure:
            store.acquire(_DATA, deadline=monotonic() + 20)
        assert arbitration._transient(failure.value, ledger_db) is None
        assert len(claims) == 1
        assert attempt_states(ledger_db) == []
        assert counts.nothing()

    def test_lock_released_inside_the_budget_is_outlived(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        store = _store(ledger_db, tmp_path)
        release = Event()
        with hold_database(ledger_db, release), ThreadPoolExecutor(max_workers=1) as pool:
            # Several lock waits of 80 ms fit inside the hold.
            pool.submit(lambda: (sleep(0.6), release.set()))
            sealed = store.acquire(_DATA, deadline=monotonic() + 20)
        assert store.read_held(sealed, _KEY) == _DATA
        assert Counts.of(counts.retries, phase="claim", reason="lock") >= 1
        assert counts.waits.added == counts.retries.added
        assert counts.exhausted.added == []
        assert attempt_states(ledger_db) == [PayloadAttemptState.SEALED]

    def test_lock_held_past_the_budget_ends_with_the_typed_error_at_the_budget(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts
    ) -> None:
        store = _store(ledger_db, tmp_path)
        # Long enough for several 80 ms lock waits on a busy host.
        budget = 2.0
        with hold_database(ledger_db, Event()):
            start = monotonic()
            # The last lock wait, or the deadline that a late attempt met with that wait as its cause.
            with pytest.raises((PayloadContentionError, PayloadDeadlineError)) as failure:
                store.acquire(_DATA, deadline=start + budget)
            elapsed = monotonic() - start
        assert isinstance(failure.value, PayloadContentionError) or isinstance(failure.value.__cause__, PayloadContentionError)
        # Not before the budget. A late attempt meets the deadline up to 1 ms early.
        assert elapsed >= budget - 0.005
        assert counts.exhausted.added == [{"phase": "claim", "reason": "lock"}]
        assert len(counts.retries.added) >= 1
        assert len(counts.waits.added) == len(counts.retries.added) + 1
        assert attempt_states(ledger_db) == []

    def test_a_sent_commit_is_confirmed_after_the_operation_budget(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        store = _store(ledger_db, tmp_path)
        deadline = monotonic() + 1.5

        def outlast_the_budget(conn: Connection) -> None:
            while monotonic() <= deadline:
                sleep(0.02)

        claim, claims = first_call_fails(module.claim_on, outlast_the_budget)
        # The claim is known to be committed. The next phase then finds no time left.
        with patch.object(module, "claim_on", side_effect=claim), pytest.raises(PayloadDeadlineError):
            store.acquire(_DATA, deadline=deadline)
        assert len(claims) == 1
        assert attempt_states(ledger_db) == [PayloadAttemptState.PENDING]
        assert counts.nothing()


class TestSQLitePhaseRetry(PhaseRetryCases):
    @pytest.mark.parametrize("held_seconds", [1.6, 4.0])
    def test_another_writer_holding_the_database_does_not_end_a_claim(
        self, ledger_db: LandscapeDB, tmp_path: Path, held_seconds: float
    ) -> None:
        store, policy = shipped_store(ledger_db, tmp_path)
        holding = Event()

        def hold() -> None:
            with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'ledger.db'}") as rival, rival.write_connection():
                holding.set()
                sleep(held_seconds)

        with ThreadPoolExecutor(max_workers=1) as pool:
            holder = pool.submit(hold)
            assert holding.wait(20)
            sealed = store.acquire(_DATA, deadline=policy.deadline())
            holder.result()
        assert store.read_held(sealed, _KEY) == _DATA

    def test_shipped_lock_wait_matches_other_landscape_writes(self, ledger_db: LandscapeDB) -> None:
        with ledger_db.connection() as conn:
            assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == RunPayloadPolicy().limits.lock_timeout_ms


class _Clock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 100.0
        self.pauses: list[float] = []
        monkeypatch.setattr(arbitration, "monotonic", lambda: self.now)
        monkeypatch.setattr(arbitration, "sleep", self.sleep)

    def sleep(self, seconds: float) -> None:
        assert seconds > 0
        self.pauses.append(seconds)
        self.now += seconds


def test_repeats_stop_at_the_budget_with_the_last_wait(ledger_db: LandscapeDB, counts: Counts, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock(monkeypatch)
    deadline = clock.now + 6
    attempts: list[float] = []

    def attempt() -> None:
        assert clock.now < deadline, "attempted after the budget"
        attempts.append(clock.now)
        clock.now += 0.1
        raise PayloadContentionError(f"wait {len(attempts)}")

    with pytest.raises(PayloadContentionError) as failure:
        retry_phase(ledger_db, deadline, "seal", attempt)
    assert str(failure.value) == f"wait {len(attempts)}"
    # Raised at the budget and not before it.
    assert clock.now >= deadline
    assert len(attempts) > 5
    assert len(counts.waits.added) == len(attempts)
    assert len(counts.retries.added) == len(attempts) - 1
    assert counts.exhausted.added == [{"phase": "seal", "reason": "lock"}]
    # 50 ms doubling to 1 s, each shortened by up to half. The last pause waits out the budget.
    assert 0.025 <= clock.pauses[0] <= 0.05
    assert all(pause <= 1.0 for pause in clock.pauses[:-1])
    assert max(clock.pauses[:-1]) > 0.5


def test_deadline_met_by_a_repeat_names_the_wait_that_used_the_budget(
    ledger_db: LandscapeDB, counts: Counts, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Clock(monkeypatch)
    outcomes: list[Exception] = [PayloadContentionError("the wait"), PayloadDeadlineError("no time")]

    def attempt() -> None:
        raise outcomes.pop(0)

    with pytest.raises(PayloadDeadlineError, match="no time") as failure:
        retry_phase(ledger_db, 200.0, "claim", attempt)
    assert isinstance(failure.value.__cause__, PayloadContentionError)
    assert outcomes == []
    assert counts.exhausted.added == [{"phase": "claim", "reason": "lock"}]


@pytest.mark.parametrize("error", [PayloadDeadlineError("no time"), PayloadCommitUnknown("sent"), ValueError("refused")])
def test_other_failures_end_the_phase_at_once(
    ledger_db: LandscapeDB, counts: Counts, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    clock = _Clock(monkeypatch)
    attempts: list[bool] = []

    def attempt() -> None:
        attempts.append(True)
        raise error

    with pytest.raises(type(error)) as failure:
        retry_phase(ledger_db, 200.0, "claim", attempt)
    assert failure.value is error
    assert attempts == [True] and clock.pauses == []
    assert counts.nothing()


def test_shipped_limits_are_nested_and_fit_inside_every_lease() -> None:
    policy = RunPayloadPolicy.for_storage(shared=False)
    limits = policy.limits
    # A statement contains its lock wait. An idle session outlives one statement.
    assert limits.lock_timeout_ms < limits.statement_timeout_ms <= limits.idle_timeout_ms
    assert limits.statement_timeout_ms / 1000 < policy.operation_seconds
    # The leader seat and a staging reservation outlast a whole operation and its last confirmation.
    longest = policy.operation_seconds + limits.confirmation_timeout_ms / 1000
    assert longest < policy.window_seconds == DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
    assert timedelta(seconds=longest) < policy.staging_duration
    # A purge batch stays inside the preference ticket that announces it.
    purge = retention_purge._POLICY
    assert purge.batch_seconds == purge.disposition_seconds == limits.preference_seconds < policy.operation_seconds


def test_counts_reach_a_meter_with_only_the_closed_attributes(ledger_db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    _Clock(monkeypatch)
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader]).get_meter(arbitration.__name__)
    names = {
        "_PHASE_WAITS": "payload_ledger_phase_waits_total",
        "_PHASE_RETRIES": "payload_ledger_phase_retries_total",
        "_PHASE_EXHAUSTED": "payload_ledger_phase_budget_exhausted_total",
    }
    for attribute, name in names.items():
        monkeypatch.setattr(arbitration, attribute, meter.create_counter(name))
    outcomes: list[Exception | None] = [PayloadContentionError("wait"), None]

    def once_busy() -> str:
        outcome = outcomes.pop(0)
        if outcome is not None:
            raise outcome
        return "sealed"

    busy: list[bool] = []

    def always_busy() -> None:
        busy.append(True)
        assert len(busy) < 100, "repeated without end"
        raise PayloadContentionError("wait")

    try:
        assert retry_phase(ledger_db, 200.0, "seal", once_busy) == "sealed"
        with pytest.raises(PayloadContentionError):
            retry_phase(ledger_db, 101.0, "claim", always_busy)
        points = {
            (metric.name, tuple(sorted(dict(point.attributes).items()))): point.value
            for resource in reader.get_metrics_data().resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
            for point in metric.data.data_points
        }
    finally:
        reader.shutdown()
    seal, claim = (("phase", "seal"), ("reason", "lock")), (("phase", "claim"), ("reason", "lock"))
    assert points[names["_PHASE_WAITS"], seal] == points[names["_PHASE_RETRIES"], seal] == 1
    assert points[names["_PHASE_EXHAUSTED"], claim] == 1
    assert points[names["_PHASE_WAITS"], claim] == points[names["_PHASE_RETRIES"], claim] + 1
    assert {attributes for _, attributes in points} == {seal, claim}
