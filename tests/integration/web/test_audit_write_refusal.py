"""A readable audit store can refuse a takeover until an operator restores writes."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest
import structlog
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError

from elspeth.contracts.coordination import CoordinationToken
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.web.execution import service
from tests.integration.web import test_execute_terminal_write_held as held
from tests.integration.web.test_run_outcome_follows_the_audit_record import (
    _coordinator,
    _lease_is_held,
    _leave_the_run_to_driven_passes,
    _let_the_seat_lapse,
    _output_ids,
    _page_record,
    _record_worker_databases,
    _started_run_whose_input_is_read,
)


@pytest.fixture(autouse=True)
def _setup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(held, "_BOUND_SECONDS", 60.0)
    monkeypatch.setattr(held, "_SCENARIO_BOUND_SECONDS", 60.0)
    _record_worker_databases(monkeypatch)


@pytest.mark.integration
@pytest.mark.parametrize(("cancel", "encrypted"), [(False, False), (True, False), (False, True)])
@held._bounded
async def test_refused_takeovers_cost_no_handovers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool, encrypted: bool) -> None:
    if encrypted:
        pytest.importorskip("sqlcipher3")
    from elspeth.plugins.sinks.csv_sink import CSVSink

    commits: list[str] = []
    commit = CSVSink.commit_effect

    def track(sink: CSVSink, plan: Any, ctx: Any) -> Any:
        result = commit(sink, plan, ctx)
        commits.append(plan.effect_id)
        return result

    monkeypatch.setattr(CSVSink, "commit_effect", track)
    acquire = RunCoordinationRepository.acquire_run_leadership
    refused: list[str] = []

    def read_only(connection: sqlite3.Connection, *_: object) -> None:
        connection.execute("PRAGMA query_only = ON")
        assert connection.execute("SELECT count(*) FROM runs").fetchone()[0] == 1

    def take_seat(repository: RunCoordinationRepository, **kwargs: Any) -> CoordinationToken:
        # The real takeover transaction, on its own audit connection. Other
        # connections can still inspect the record and Sessions can take a cancel.
        event.listen(repository.engine, "checkout", read_only)
        try:
            return acquire(repository, **kwargs)
        except DBAPIError as failure:
            assert isinstance(failure.orig, sqlite3.Error) and failure.orig.sqlite_errorcode == sqlite3.SQLITE_READONLY
            refused.append(kwargs["entry_point"])
            raise
        finally:
            event.remove(repository.engine, "checkout", read_only)

    async with _started_run_whose_input_is_read(tmp_path, monkeypatch, passphrase="fixture" if encrypted else None) as run:
        await _leave_the_run_to_driven_passes(run, monkeypatch)
        execution = run.app.state.execution_service
        coordinator = _coordinator(run)
        coordinator._audit_engine = execution._audit_engine
        monkeypatch.setattr(execution, "_takeover_got_no_answer", coordinator.takeover_got_no_answer)
        with structlog.testing.capture_logs() as logs, monkeypatch.context() as refusal:
            refusal.setattr(RunCoordinationRepository, "acquire_run_leadership", take_seat)
            for attempt in range(1, 6):
                await coordinator.recover()
                await run.until(run.thread_has_left_the_run)
                await run.until(lambda: not _lease_is_held(run))
                assert refused == ["resume"] * attempt
                assert coordinator._handed_over[run.run_id][1] == 0
                assert coordinator._on_hold[run.run_id].cause.value == "store_write_refused"
                assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("running", "running", [])
            if cancel:
                response = await run.client.post(f"/api/runs/{run.run_id}/cancel", headers=run.headers)
                assert response.status_code == 200, response.text
                await coordinator.recover(early=True)
                assert refused[-1] == "web-durable-cancel"
                assert (await run.status())["cancel_requested"]
                assert run.stored_terminal_events() == []
        assert [entry["cause"] for entry in logs if entry["event"] == "run_recovery_deferred"] == ["store_write_refused"]
        assert not [entry for entry in logs if entry["event"] in {"run_pipeline_failed", "run_recovery_candidate_failed"}]
        await coordinator.recover()
        await run.until(lambda: bool(run.stored_terminal_events()))
        if cancel:
            assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("interrupted", "cancelled", ["cancelled"])
        else:
            assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("completed", "completed", ["completed"])
            assert sorted(_output_ids(run)) == ["1", "2", "3"]
            assert len(commits) == 1


@pytest.mark.integration
@held._bounded
async def test_refused_second_row_keeps_the_recorded_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    opened = service.open_landscape_db
    inserts: list[str] = []

    def fail_second(cursor: sqlite3.Cursor, statement: str, *args: object) -> None:
        if statement.startswith("INSERT INTO rows "):
            inserts.append(statement)
            if len(inserts) == 2:
                cursor.execute("PRAGMA query_only=ON")

    def writable(connection: Any) -> None:
        connection.connection.driver_connection.execute("PRAGMA query_only=OFF")

    def open_worker(*args: Any, **kwargs: Any) -> Any:
        db = opened(*args, **kwargs)
        event.listen(db.engine, "do_execute", fail_second)
        event.listen(db.engine, "rollback", writable)
        return db

    monkeypatch.setattr(service, "open_landscape_db", open_worker)
    with structlog.testing.capture_logs() as logs:
        async with held._run_with_a_held_write(tmp_path, monkeypatch, hold="nothing") as run:
            await run.until(run.thread_has_left_the_run)
            assert len(inserts) == 2
            assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("failed", "failed", ["failed"])
            [failure] = [entry for entry in logs if entry["event"] == "run_pipeline_failed"]
            for diagnostic in (_page_record(run)["error"], failure["exc_message"]):
                assert "attempt to write a readonly database" in diagnostic
                assert "INSERT INTO rows" in diagnostic


@pytest.mark.integration
@pytest.mark.parametrize("unreadable", [False, True])
@held._bounded
async def test_refused_interruption_keeps_the_cancel_until_both_stores_agree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unreadable: bool
) -> None:
    from tests.helpers.sqlite_driver_errors import sqlite_driver_error
    from tests.integration.web import test_run_outcome_follows_the_audit_record as outcome

    refused: list[str] = []
    reads: list[str] = []
    read = service.read_audit_run_status

    def observe(settings: Any, run_id: str) -> Any:
        reads.append(run_id)
        if unreadable:
            raise sqlite_driver_error(tmp_path, "read-only")
        return read(settings, run_id)

    def refuse(cursor: sqlite3.Cursor, statement: str, *args: object) -> None:
        if statement.startswith("UPDATE runs SET"):
            refused.append(statement)
            cursor.execute("PRAGMA query_only=ON")

    async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
        response = await run.client.post(f"/api/runs/{run.run_id}/cancel", headers=run.headers)
        assert response.status_code == 200
        for engine in outcome._WORKER_ENGINES:
            event.listen(engine, "do_execute", refuse)
        monkeypatch.setattr(service, "read_audit_run_status", observe)
        run.release.set()
        await run.until(run.thread_has_left_the_run)
        await run.until(lambda: not _lease_is_held(run))
        assert refused and run.audit_status() == "running"
        assert reads == [run.run_id]
        assert _page_record(run)["saga_state"] == "cancel_pending"
        assert run.stored_terminal_events() == []
        _let_the_seat_lapse(run)
        await run.recover()
        await run.until(lambda: bool(run.stored_terminal_events()))
        assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("interrupted", "cancelled", ["cancelled"])
