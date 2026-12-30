"""A refused database output ends the run even when both stores use the same driver."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
import structlog
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from elspeth.contracts.sink_effects import RestrictedSinkEffectContext, SinkEffectCommitResult, SinkEffectPlan
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.unanswered import store_deferral_reason
from elspeth.plugins.sinks.csv_sink import CSVSink
from elspeth.plugins.sinks.database_sink import DatabaseSink
from elspeth.web.sessions.engine import create_session_engine
from tests.fixtures.base_classes import inject_write_failure
from tests.integration.plugins.sinks.test_database_sink_effects import _config, _prepare, _provision
from tests.integration.web import test_execute_terminal_write_held as held
from tests.integration.web.test_run_outcome_follows_the_audit_record import (
    _coordinator,
    _lease_is_held,
    _leave_the_run_to_driven_passes,
    _page_record,
    _record_worker_databases,
    _started_run_whose_input_is_read,
    _told,
)

pytestmark = pytest.mark.integration


def test_both_stores_identify_refusals_before_a_run_exists(tmp_path: Path) -> None:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'audit.db'}") as audit:
        sessions = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
        try:
            for engine in (audit.engine, sessions):
                with engine.connect() as connection, pytest.raises(OperationalError) as refused:
                    connection.exec_driver_sql("PRAGMA query_only = ON")
                    connection.exec_driver_sql("CREATE TABLE refused (id INTEGER)")
                assert store_deferral_reason(refused.value) == "write_refused"
        finally:
            sessions.dispose()


@pytest.fixture(autouse=True)
def _bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(held, "_BOUND_SECONDS", 60.0)
    monkeypatch.setattr(held, "_SCENARIO_BOUND_SECONDS", 60.0)


@held._bounded
async def test_refused_output_fails_in_the_same_handover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _record_worker_databases(monkeypatch)
    url = f"sqlite:///{tmp_path / 'output.db'}"
    _provision(url)
    refusals: list[int] = []

    def read_only(connection: sqlite3.Connection, *_: object) -> None:
        connection.execute("PRAGMA query_only = ON")

    def publish(_sink: CSVSink, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectCommitResult:
        # Web admission excludes local SQLite outputs. At the held run's publication
        # step use the real database sink, including its own connection and ledger.
        output = inject_write_failure(DatabaseSink(_config(url)))
        try:
            prepared = _prepare(output, ({"id": 1, "name": "alpha"},), effect_id=plan.effect_id)
            assert output._engine is not None
            event.listen(output._engine, "checkout", read_only)
            return output.commit_effect(prepared, ctx)
        except OperationalError as error:
            assert isinstance(error.orig, sqlite3.Error)
            refusals.append(error.orig.sqlite_errorcode)
            raise
        finally:
            output.close()

    async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
        requests = await _leave_the_run_to_driven_passes(run, monkeypatch)
        execution = run.app.state.execution_service
        coordinator = _coordinator(run)
        coordinator._audit_engine = execution._audit_engine
        monkeypatch.setattr(execution, "_takeover_got_no_answer", coordinator.takeover_got_no_answer)
        monkeypatch.setattr(CSVSink, "commit_effect", publish)
        with structlog.testing.capture_logs() as logs:
            await coordinator.recover()
            await run.until(lambda: bool(refusals))
            await run.until(run.thread_has_left_the_run)
            await run.until(lambda: not _lease_is_held(run))
        assert refusals == [sqlite3.SQLITE_READONLY]
        assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("failed", "failed", ["failed"])
        (failure,) = _told(logs, run, "run_pipeline_failed")
        assert failure["exc_class"] == "OperationalError"
        diagnostic = _page_record(run)["error"]
        assert "OperationalError" in diagnostic
        assert failure["exc_message"] and failure["exc_message"] in diagnostic
        assert not _told(logs, run, "run_worker_ended_early")
        assert coordinator._handed_over[run.run_id][1] == 1
        assert run.run_id not in coordinator._on_hold
        assert not requests
