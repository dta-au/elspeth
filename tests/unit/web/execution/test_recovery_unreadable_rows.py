"""One run's rows that the session store cannot hand out hold up only that run; a store that gives no answer decides nothing.

The stored values, the locks and the errors are SQLite's own.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from sqlalchemy import Engine
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web import app as app_module
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.execution.recovery import RunRecoveryCoordinator
from elspeth.web.sessions.protocol import DamagedRunRecordError, RunRecord
from elspeth.web.sessions.service import SessionServiceImpl
from tests.helpers.recovery_doubles import execution_service_double
from tests.helpers.session_fences import seed_live_operation_context
from tests.helpers.session_store_errors import refused
from tests.unit.web.execution.test_recovery_not_decidable_now import (
    _held_exclusively,
    _run_periodic_passes,
    _running_run_without_baseline,
    _sessions,
)

NOT_UTF_8 = "CAST(x'ff' AS TEXT)"
UNREADABLE = [
    pytest.param("runs", "error", "id", NOT_UTF_8, "OperationalError", id="the run's row, a text that is not UTF-8"),
    pytest.param("runs", "started_at", "id", "5", "TypeError", id="the run's row, a number for a time"),
    pytest.param("session_operation_fences", "lease_expires_at", "session_id", NOT_UTF_8, "OperationalError", id="the lease, not UTF-8"),
    pytest.param("session_operation_fences", "lease_expires_at", "session_id", "'soon'", "ValueError", id="the lease, no time"),
    pytest.param("session_operation_fences", "lease_expires_at", "session_id", "5", "TypeError", id="the lease, a number for a time"),
]


@dataclass
class _Stored:
    engine: Engine
    sessions: SessionServiceImpl
    path: Path
    broken: RunRecord
    sound: RunRecord
    coordinator: RunRecoveryCoordinator
    visited: list[str]

    def write(self, table: str, column: str, key: str, value: str) -> None:
        """Store a value past the application and past the table's own checks, as damage does."""
        run_or_session = self.broken.id if key == "id" else self.broken.session_id
        with self.engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA ignore_check_constraints = ON")
            changed = conn.exec_driver_sql(f"UPDATE {table} SET {column} = {value} WHERE {key} = ?", (str(run_or_session),))
            conn.exec_driver_sql("PRAGMA ignore_check_constraints = OFF")
            assert changed.rowcount == 1


@pytest_asyncio.fixture
async def stored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Stored]:
    """Two sessions with a run that recovery can take; a visit only notes the run."""
    engine, sessions = _sessions(tmp_path)
    broken = await _running_run_without_baseline(engine, sessions)
    sound = await _running_run_without_baseline(engine, sessions)
    coordinator = RunRecoveryCoordinator(
        sessions,
        execution_service_double(),
        Mock(spec=BlobServiceImpl),
        landscape_url="sqlite://",
        create_tables=False,
        session_engine=engine,
    )
    visited: list[str] = []

    async def visit(run: RunRecord, *, early: bool) -> None:
        visited.append(str(run.id))

    monkeypatch.setattr(coordinator, "_recover_candidate", visit)
    yield _Stored(engine, sessions, tmp_path / "sessions.db", broken, sound, coordinator, visited)
    engine.dispose()


def _reports(logs: list) -> list[tuple[str, str, str]]:
    return [(entry["event"], entry["run_id"], entry["error_type"]) for entry in logs if entry["event"].startswith("run_recovery")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("table", "column", "key", "value", "error_type"), UNREADABLE)
async def test_a_row_the_store_cannot_hand_out_sets_only_its_own_run_aside(
    stored: _Stored, monkeypatch: pytest.MonkeyPatch, table: str, column: str, key: str, value: str, error_type: str
) -> None:
    """More passes than the periodic task has failures to spend: one alert, the other run is visited each time, the task lives."""
    stored.write(table, column, key, value)
    passes = app_module._ORPHAN_CLEANUP_ESCALATE_AT_FAILURES + 2
    with capture_logs() as logs:
        returned, ended, ended_with = await _run_periodic_passes(
            monkeypatch, stored.coordinator, stored.sessions, stored.coordinator._execution, passes=passes
        )
    assert (ended, ended_with) == (False, None)
    assert returned == [frozenset()] * passes
    assert stored.visited == [str(stored.sound.id)] * passes
    assert _reports(logs) == [("run_recovery_record_damaged", str(stored.broken.id), error_type)]
    assert stored.coordinator._execution.set_damaged_runs.call_args.args == ({str(stored.broken.id): error_type},)


@pytest.mark.asyncio
@pytest.mark.parametrize("saga_state", ["start_intent", "terminal"])
@pytest.mark.parametrize(
    ("status", "error_type"),
    [pytest.param("'no status'", "AuditIntegrityError", id="unknown"), pytest.param(NOT_UTF_8, "OperationalError", id="not UTF-8")],
)
async def test_a_damaged_status_is_reported_whatever_the_saga_says(stored: _Stored, saga_state: str, status: str, error_type: str) -> None:
    """Without a status that the list knows, no other column may keep the run out of it."""
    stored.write("runs", "saga_state", "id", f"'{saga_state}'")
    stored.write("runs", "status", "id", status)
    with capture_logs() as logs:
        for _pass in range(2):
            assert await stored.coordinator.recover() == frozenset()
        assert _reports(logs) == [("run_recovery_record_damaged", str(stored.broken.id), error_type)]
        assert stored.visited == [str(stored.sound.id)] * 2
        # Repaired: the run is sound again and has nothing left to recover.
        stored.write("runs", "finished_at", "id", "started_at")
        stored.write("runs", "status", "id", "'completed'")
        await stored.coordinator.recover()
    assert stored.coordinator._execution.set_damaged_runs.call_args.args == ({},)


@pytest.mark.asyncio
@pytest.mark.parametrize("column", ["id", "session_id"])
@pytest.mark.parametrize("value", ["'private text'", NOT_UTF_8, "x'fd'"], ids=["no id", "not UTF-8", "no text"])
async def test_run_rows_without_a_valid_id_are_counted_once_and_hold_up_no_other_run(
    stored: _Stored, monkeypatch: pytest.MonkeyPatch, column: str, value: str
) -> None:
    raw = stored.engine.raw_connection()
    try:
        raw.driver_connection.execute("PRAGMA foreign_keys = OFF")
        changed = raw.driver_connection.execute(f"UPDATE runs SET {column} = {value} WHERE id = ?", (str(stored.broken.id),))
        assert changed.rowcount == 1
        raw.driver_connection.commit()
        raw.driver_connection.execute("PRAGMA foreign_keys = ON")
    finally:
        raw.close()
    passes = app_module._ORPHAN_CLEANUP_ESCALATE_AT_FAILURES + 2
    with capture_logs() as logs:
        returned, ended, ended_with = await _run_periodic_passes(
            monkeypatch, stored.coordinator, stored.sessions, stored.coordinator._execution, passes=passes
        )
    assert (returned, ended, ended_with) == ([frozenset()] * passes, False, None)
    assert stored.visited == [str(stored.sound.id)] * passes
    assert [entry["rows"] for entry in logs if entry["event"] == "run_recovery_rows_without_an_id"] == [1]
    assert "private text" not in str(logs)


@pytest.mark.asyncio
@pytest.mark.parametrize(("table", "column", "key", "value", "error_type"), UNREADABLE[:2])
async def test_a_run_outside_the_candidates_whose_row_cannot_be_handed_out_ends_no_pass(
    stored: _Stored, table: str, column: str, key: str, value: str, error_type: str
) -> None:
    """Its session is at work, so only its own row is read; what is remembered of the run is kept."""
    stored.write(table, column, key, value)
    seed_live_operation_context(stored.engine, stored.broken.session_id, operation_kind=SessionOperationKind.EXECUTE)
    remembered = {str(stored.broken.id): (4, 2)}
    stored.coordinator._handed_over = dict(remembered)
    with pytest.raises(DamagedRunRecordError) as damage:
        await stored.sessions.read_recoverable_run_record(stored.broken.id)
    assert (damage.value.run_id, damage.value.error_type) == (str(stored.broken.id), error_type)

    for _pass in range(3):
        assert await stored.coordinator.recover() == frozenset()
    assert stored.visited == [str(stored.sound.id)] * 3
    assert stored.coordinator._handed_over == remembered


@pytest.mark.asyncio
async def test_a_start_permit_the_store_cannot_hand_out_is_damage_to_its_run(stored: _Stored) -> None:
    with stored.engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA ignore_check_constraints = ON")
        conn.exec_driver_sql(f"UPDATE run_start_permits SET issued_at = {NOT_UTF_8} WHERE run_id = ?", (str(stored.broken.id),))
    with pytest.raises(DamagedRunRecordError) as damage:
        await stored.sessions.verify_recoverable_start_permit(stored.broken)
    assert (damage.value.run_id, damage.value.error_type) == (str(stored.broken.id), "OperationalError")


@pytest.mark.asyncio
async def test_a_store_that_gives_no_answer_ends_the_list_and_marks_no_run(stored: _Stored) -> None:
    stored.engine.dispose()
    with _held_exclusively(stored.path), capture_logs() as logs, pytest.raises(OperationalError):
        await stored.coordinator.recover()
    assert (_reports(logs), stored.visited) == ([], [])
    await stored.coordinator.recover()
    assert sorted(stored.visited) == sorted([str(stored.broken.id), str(stored.sound.id)])


@pytest.mark.asyncio
async def test_a_full_store_met_by_a_write_leaves_the_run_and_the_pass_goes_on(stored: _Stored, monkeypatch: pytest.MonkeyPatch) -> None:
    """An answer, so nobody waits for it; it decides nothing about the run, which every later pass visits again."""
    real_visit = stored.coordinator._recover_candidate
    full = [True]

    async def visit(run: RunRecord, *, early: bool) -> None:
        await real_visit(run, early=early)
        if run.id == stored.broken.id and full[0]:
            raise refused(sqlite3.SQLITE_FULL, "database or disk is full")

    monkeypatch.setattr(stored.coordinator, "_recover_candidate", AsyncMock(spec=real_visit, side_effect=visit))
    with capture_logs() as logs:
        for _pass in range(app_module._ORPHAN_CLEANUP_ESCALATE_AT_FAILURES + 2):
            assert await stored.coordinator.recover() == frozenset()
        assert _reports(logs) == [("run_recovery_candidate_failed", str(stored.broken.id), "OperationalError")]
        full[0] = False
        await stored.coordinator.recover()
    assert _reports(logs)[1:] == [("run_recovery_candidate_no_longer_fails", str(stored.broken.id), "OperationalError")]
    assert stored.visited.count(str(stored.broken.id)) == stored.visited.count(str(stored.sound.id)) == 8
    left = await stored.sessions.get_run(stored.broken.id)
    assert (left.status, left.saga_state, left.recovery_required_reason) == ("running", stored.broken.saga_state, None)


@pytest.mark.asyncio
async def test_a_store_without_an_answer_lets_the_run_be_looked_at_sooner(stored: _Stored, monkeypatch: pytest.MonkeyPatch) -> None:
    async def visit(run: RunRecord, *, early: bool) -> None:
        if run.id == stored.broken.id:
            raise refused(sqlite3.SQLITE_IOERR, "disk I/O error")

    monkeypatch.setattr(stored.coordinator, "_recover_candidate", visit)
    assert await asyncio.wait_for(stored.coordinator.recover(), 30) == {str(stored.broken.id)}
