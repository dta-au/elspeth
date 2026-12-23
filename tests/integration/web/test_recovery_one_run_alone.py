"""Trouble with one run holds up that run alone: the server lives, and the same pass recovers the other runs."""

from __future__ import annotations

import asyncio
import sqlite3
from collections import Counter
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy import delete, update
from sqlalchemy.engine import make_url
from structlog.testing import capture_logs

from elspeth.contracts import RunStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web import app as app_module
from elspeth.web.execution import recovery as recovery_module
from elspeth.web.execution.recovery import RecoveryObservation, RunRecoveryCoordinator, observe_run
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.sessions.models import run_start_permits_table, runs_table
from elspeth.web.sessions.protocol import SESSION_TERMINAL_RUN_STATUS_VALUES, RunRecord
from tests.helpers.recovered_run_app import admit_runs, ended, kill_before_the_first_effect, lose_workers, recovery_app, request
from tests.helpers.start_permits import store_issued_permit

# More than the passes in a row that may fail as a whole before the server ends.
_PASSES = 7


class _UnknownFailure(Exception):
    """A failure that nothing in the product knows."""


def _pass_often(monkeypatch: pytest.MonkeyPatch) -> None:
    periodic = app_module._periodic_orphan_cleanup

    async def often(*args: Any, **kwargs: Any) -> None:
        await periodic(*args, **{**kwargs, "interval_seconds": 0.1})

    monkeypatch.setattr(app_module, "_periodic_orphan_cleanup", often)


def _count_passes(monkeypatch: pytest.MonkeyPatch, before_the_first: Callable[[], object]) -> list[None]:
    """One entry for each pass that came to its end, the pass of the server's start included."""
    passes: list[None] = []
    recover = RunRecoveryCoordinator.recover

    async def counted(self: RunRecoveryCoordinator) -> None:
        if not passes:
            before_the_first()
        await recover(self)
        passes.append(None)

    monkeypatch.setattr(RunRecoveryCoordinator, "recover", counted)
    return passes


async def _until(reached: Callable[[], bool]) -> None:
    async with asyncio.timeout(60):
        while not reached():
            await asyncio.sleep(0.02)


def _stored_rows(app: FastAPI) -> dict[str, int]:
    """How many rows each table of both stores holds."""
    rows: dict[str, int] = {}
    for url in (str(app.state.session_engine.url), app.state.settings.get_landscape_url()):
        with closing(sqlite3.connect(str(make_url(url).database))) as store:
            for (table,) in store.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
                rows[f"{url} {table}"] = store.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
    return rows


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [_UnknownFailure, AuditIntegrityError])
@pytest.mark.parametrize(
    ("observed", "cancelled", "fails_in"),
    [
        pytest.param(RecoveryObservation(RunStatus.RUNNING, False, None), True, "_materialize_durable_cancellation", id="cancel"),
        pytest.param(RecoveryObservation(RunStatus.FAILED, False, None), True, "recovery_payload_binding", id="cancel-of-an-ended-run"),
        pytest.param(RecoveryObservation(None, False, None), False, "_restore_admitted_run", id="restart"),
        pytest.param(
            RecoveryObservation(RunStatus.RUNNING, False, None, sources_complete=True), False, "_restore_admitted_run", id="resume"
        ),
        pytest.param(RecoveryObservation(RunStatus.FAILED, False, None), False, "recovery_payload_binding", id="plain-ending"),
    ],
)
async def test_any_failure_at_one_run_leaves_the_server_and_the_other_runs_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, observed: RecoveryObservation, cancelled: bool, fails_in: str, failure: type[Exception]
) -> None:
    workers_are_back = lose_workers(monkeypatch)
    first = recovery_app(tmp_path)
    async with first.router.lifespan_context(first):
        broken, healthy = await admit_runs(first, tmp_path, 2)
    workers_are_back()
    second = recovery_app(tmp_path)
    if cancelled:
        with second.state.session_engine.begin() as conn:
            # A run is still open after a cancel only when it had its start permit.
            conn.execute(delete(run_start_permits_table).where(run_start_permits_table.c.run_id == str(broken.id)))
            store_issued_permit(conn, str(broken.id))
            conn.execute(
                update(runs_table)
                .where(runs_table.c.id == str(broken.id))
                .values(cancel_requested_at=datetime.now(UTC), cancellation_source="user", saga_state="cancel_pending")
            )

    def observe(landscape_url: str, run_id: str, **kwargs: Any) -> RecoveryObservation:
        return observed if run_id == str(broken.id) else observe_run(landscape_url, run_id, **kwargs)

    visits: list[None] = []
    works = getattr(ExecutionServiceImpl, fails_in)

    def fail(self: ExecutionServiceImpl, *args: Any, **kwargs: Any) -> Any:
        if any(argument == str(broken.id) or (isinstance(argument, RunRecord) and argument.id == broken.id) for argument in args):
            visits.append(None)
            raise failure("the stub")
        return works(self, *args, **kwargs)

    monkeypatch.setattr(recovery_module, "observe_run", observe)
    monkeypatch.setattr(ExecutionServiceImpl, fails_in, fail)
    _pass_often(monkeypatch)
    with capture_logs() as logs:
        async with second.router.lifespan_context(second):
            assert (await ended(second, healthy)).status == "completed"
            await _until(lambda: len(visits) > _PASSES)
            left = await second.state.session_service.get_run(broken.id)
            assert not second.state.instance_draining.is_set()

    assert (left.status, left.finished_at, left.cancel_requested_at is not None) == (broken.status, None, cancelled)
    assert [(entry["event"], entry["run_id"], entry["error_type"]) for entry in logs if entry["event"].startswith("run_recovery")] == [
        ("run_recovery_candidate_failed", str(broken.id), failure.__name__)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", ["before-the-restart", "while-it-waits", "none"])
async def test_a_run_waits_for_its_payload_folder_and_then_ends_as_its_user_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: str
) -> None:
    run = await kill_before_the_first_effect(monkeypatch, tmp_path)
    second = recovery_app(tmp_path)
    folder = Path(second.state.settings.get_payload_store_path())
    away = folder.with_name("payloads-away")
    landscape_url = second.state.settings.get_landscape_url()
    if cancel == "before-the-restart":
        with second.state.session_engine.begin() as conn:
            conn.execute(
                update(runs_table)
                .where(runs_table.c.id == str(run.id))
                .values(cancel_requested_at=datetime.now(UTC), cancellation_source="user", saga_state="cancel_pending")
            )
    # The server's start checks the folder, so it goes away after that check and before the first pass.
    passes = _count_passes(monkeypatch, lambda: away.exists() or folder.rename(away))
    _pass_often(monkeypatch)
    with capture_logs() as logs:
        async with second.router.lifespan_context(second):
            await _until(lambda: len(passes) > 2)
            if cancel == "while-it-waits":
                assert (await request(second, "POST", f"/api/runs/{run.id}/cancel")).status_code == 200
            so_far = len(passes) + 2
            await _until(lambda: len(passes) > so_far)
            stored = _stored_rows(second)
            await _until(lambda: len(passes) > so_far + _PASSES)
            waiting = await second.state.session_service.get_run(run.id)
            audit = observe_run(landscape_url, str(run.id), create_tables=False)
            assert waiting.status not in SESSION_TERMINAL_RUN_STATUS_VALUES
            assert audit.status is RunStatus.RUNNING
            assert not second.state.instance_draining.is_set()
            assert _stored_rows(second) == stored
            reports = Counter(
                (entry["event"], entry["run_id"]) for entry in logs if entry["log_level"] in {"warning", "error"} and "run_id" in entry
            )

            away.rename(folder)
            final = await ended(second, run)
            audit = observe_run(landscape_url, str(run.id), create_tables=False)
    assert reports and set(reports.values()) == {1}, reports
    assert (final.status, audit.status) == (
        ("completed", RunStatus.COMPLETED) if cancel == "none" else ("cancelled", RunStatus.INTERRUPTED)
    )
