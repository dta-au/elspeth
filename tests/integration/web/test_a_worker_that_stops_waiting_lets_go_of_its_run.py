"""A worker that stops waiting for its session store leaves its run running, and the same server goes on with it.

Through the real routes, execution service, engine, both stores and the
recovery task the application starts. The store is back at once, so nothing
but the worker's own decision keeps the run from being recorded as failed.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution.schemas import RunEvent
from elspeth.web.sessions import service as session_service_module
from elspeth.web.sessions.models import quota_provider_attempts_table
from elspeth.web.sessions.protocol import RunEventRecord
from tests.integration.web.test_execute_terminal_write_held import _bounded, _HeldRun, _run_with_a_held_write
from tests.integration.web.test_run_outcome_follows_the_audit_record import _output_ids, _started_run_whose_input_is_read
from tests.integration.web.test_run_outlasts_a_session_store_outage import _ModelCallAdmissions


def _records_when_left(run: _HeldRun, monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """What both records say each time a worker leaves the run to the recovery pass."""
    seen: list[tuple[Any, ...]] = []
    early = run.app.state.execution_service._early_recovery_passes
    ask = early.request

    def request(run_id: str) -> None:
        seen.append((run.audit_status(), run.stored_status(), run.stored_terminal_events()))
        ask(run_id)

    monkeypatch.setattr(early, "request", request)
    return seen


@pytest.mark.integration
@_bounded
async def test_a_progress_event_whose_wait_ended_leaves_the_run_and_it_completes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loop_thread = threading.get_ident()
    refused: list[str] = []
    ended: list[str] = []
    real_left = SessionOperationLease.seconds_left

    def seconds_left(lease: SessionOperationLease) -> float | None:
        # Only the waiting worker sees the lease at its end; the renewal does not.
        if refused and not ended and threading.get_ident() != loop_thread:
            ended.append("once")
            return 0.0
        return real_left(lease)

    async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
        execution = run.app.state.execution_service
        append = execution._append_run_event

        def append_with_no_answer_once(run_id: str, run_event: RunEvent, **options: Any) -> RunEventRecord:
            if not refused:
                refused.append(run_event.event_type)
                raise OperationalError("INSERT INTO run_events", {}, sqlite3.OperationalError("database is locked"))
            return append(run_id, run_event, **options)

        monkeypatch.setattr(execution, "_append_run_event", append_with_no_answer_once)
        monkeypatch.setattr(SessionOperationLease, "seconds_left", seconds_left)
        left = _records_when_left(run, monkeypatch)
        run.release.set()
        await run.until(lambda: run.stored_terminal_events() != [])

        assert (refused, ended) == (["progress"], ["once"])
        assert left == [("running", "running", [])]
        assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("completed", "completed", ["completed"])
        assert sorted(_output_ids(run)) == ["1", "2", "3"]


@pytest.mark.integration
@_bounded
async def test_a_connection_cut_at_the_commit_of_an_admitted_model_call_leaves_the_run_and_it_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _ModelCallAdmissions(monkeypatch)
    armed = threading.Event()
    written_on: list[Any] = []
    cut: list[Any] = []
    real_begin = session_service_module.begin_provider_attempt_on_connection

    def begin(connection: Any, **kwargs: Any) -> Any:
        attempt = real_begin(connection, **kwargs)
        if armed.is_set():
            written_on.append(connection.connection.dbapi_connection)
        return attempt

    monkeypatch.setattr(session_service_module, "begin_provider_attempt_on_connection", begin)
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    async with _run_with_a_held_write(
        data,
        monkeypatch,
        hold="progress event",
        through_a_transform=True,
        deployment=ActivationTarget(control / "record", "web", 1),
        snapshot_for_resume=True,
    ) as run:
        dialect = run.session_engine.dialect
        real_commit = dialect.do_commit

        def commit_whose_reply_is_lost(connection: Any) -> None:
            real_commit(connection)
            if not cut and written_on and connection.dbapi_connection is written_on[0]:
                cut.append(written_on[0])
                raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(dialect, "do_commit", commit_whose_reply_is_lost)
        left = _records_when_left(run, monkeypatch)
        armed.set()
        run.release.set()
        await run.until(lambda: run.stored_terminal_events() != [])
        await asyncio.sleep(0)

        with run.session_engine.connect() as connection:
            attempts = connection.execute(select(quota_provider_attempts_table)).all()
        print("MEASURED attempts stored", len(attempts), "asked", calls.asked, "unsettled", sum(a.settled_at is None for a in attempts))
        assert len(cut) == 1
        assert left == [("running", "running", [])]
        assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("completed", "completed", ["completed"])
        assert sorted(_output_ids(run)) == ["1", "2", "3"]
