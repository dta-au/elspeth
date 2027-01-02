"""Trouble with one run holds up that run alone: the server lives, and the same pass recovers the other runs."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections import Counter
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy import Table, delete, select, update
from sqlalchemy.engine import make_url
from structlog.testing import capture_logs

from elspeth.contracts import RunStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_lifecycle_repository import RunLifecycleRepository
from elspeth.core.landscape.schema import checkpoints_table
from elspeth.core.landscape.schema import runs_table as landscape_runs_table
from elspeth.core.payload_ledger.arbitration import PayloadLedgerError
from elspeth.core.payload_ledger.provisioning import PayloadProvisioningError, require_ready_payload_root
from elspeth.engine.orchestrator.abandon import abandon_leaderless_run
from elspeth.plugins.transforms.batch_replicate import BatchReplicate
from elspeth.web.execution import recovery as recovery_module
from elspeth.web.execution import service as service_module
from elspeth.web.execution.recovery import HANDOVERS_AT_ONE_EPOCH_LIMIT, RecoveryObservation, RunRecoveryCoordinator, observe_run
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.execution.settlement import ENDED_IN_AUDIT
from elspeth.web.sessions.models import identities_table, run_start_permits_table, runs_table
from elspeth.web.sessions.protocol import DAMAGED_RUN_DETAIL, SESSION_TERMINAL_RUN_STATUS_VALUES, RunRecord
from tests.fixtures.landscape import expire_leader_seat
from tests.helpers.recovered_run_app import (
    admit_runs,
    count_failed_attempts,
    ended,
    kill_before_the_first_effect,
    kill_during_the_step,
    kill_during_the_step_with_another_run_queued,
    lose_workers,
    pass_often,
    recovery_app,
    request,
)
from tests.helpers.session_store_errors import busy_store
from tests.helpers.start_permits import store_issued_permit
from tests.unit.web.coordination.test_ended_run_leases import damage_the_record

# More than the passes in a row that may fail as a whole before the server ends.
_PASSES = 7


class _UnknownFailure(Exception):
    """A failure that nothing in the product knows."""


def _count_passes(monkeypatch: pytest.MonkeyPatch, before_the_first: Callable[[], object]) -> list[None]:
    """One entry for each pass that came to its end, the pass of the server's start included."""
    passes: list[None] = []
    recover = RunRecoveryCoordinator.recover

    async def counted(self: RunRecoveryCoordinator, *, early: bool = False) -> frozenset[str]:
        if not passes:
            before_the_first()
        undecided = await recover(self, early=early)
        passes.append(None)
        return undecided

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
    ("observed", "cancelled", "works"),
    [
        pytest.param(
            RecoveryObservation(RunStatus.RUNNING, False, None), True, ExecutionServiceImpl._materialize_durable_cancellation, id="cancel"
        ),
        pytest.param(
            RecoveryObservation(RunStatus.FAILED, False, None),
            True,
            ExecutionServiceImpl.recovery_payload_binding,
            id="cancel-of-an-ended-run",
        ),
        pytest.param(RecoveryObservation(None, False, None), False, ExecutionServiceImpl._restore_admitted_run, id="restart"),
        pytest.param(
            RecoveryObservation(RunStatus.RUNNING, False, None, sources_complete=True),
            False,
            ExecutionServiceImpl._restore_admitted_run,
            id="resume",
        ),
        pytest.param(
            RecoveryObservation(RunStatus.FAILED, False, None), False, ExecutionServiceImpl.recovery_payload_binding, id="plain-ending"
        ),
    ],
)
async def test_any_failure_at_one_run_leaves_the_server_and_the_other_runs_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    observed: RecoveryObservation,
    cancelled: bool,
    works: Callable[..., Any],
    failure: type[Exception],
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

    def fail(self: ExecutionServiceImpl, *args: Any, **kwargs: Any) -> Any:
        if any(argument == str(broken.id) or (isinstance(argument, RunRecord) and argument.id == broken.id) for argument in args):
            visits.append(None)
            raise failure("the stub")
        return works(self, *args, **kwargs)

    monkeypatch.setattr(recovery_module, "observe_run", observe)
    monkeypatch.setattr(ExecutionServiceImpl, works.__name__, fail)
    pass_often(monkeypatch)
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
async def test_a_damaged_lease_record_sets_only_its_own_run_aside_until_it_is_repaired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The damage is in a value that only the take-over of the lease reads, not the list of the runs to recover."""
    workers_are_back = lose_workers(monkeypatch)
    first = recovery_app(tmp_path)
    async with first.router.lifespan_context(first):
        broken, healthy = await admit_runs(first, tmp_path, 2)
    workers_are_back()
    second = recovery_app(tmp_path)
    engine, session_id = second.state.session_engine, str(broken.session_id)
    with engine.connect() as conn:
        token = conn.exec_driver_sql("SELECT lease_token FROM session_operation_fences WHERE session_id = ?", (session_id,)).scalar_one()
    damage_the_record(engine, session_id, "a token that is no text")
    passes = _count_passes(monkeypatch, lambda: None)
    pass_often(monkeypatch)
    with capture_logs() as logs:
        async with second.router.lifespan_context(second):
            assert (await ended(second, healthy)).status == "completed"
            await _until(lambda: len(passes) > _PASSES)
            waiting = await second.state.session_service.get_run(broken.id)
            (listed,) = (await request(second, "GET", f"/api/sessions/{session_id}/runs")).json()
            assert (waiting.status, waiting.finished_at) == (broken.status, None)
            assert listed["accounting_corruption"]["violations"] == [DAMAGED_RUN_DETAIL]
            assert [(entry["run_id"], entry["error_type"]) for entry in logs if entry["event"].startswith("run_recovery")] == [
                (str(broken.id), "TypeError")
            ]
            assert not second.state.instance_draining.is_set()

            with engine.begin() as conn:
                conn.exec_driver_sql("UPDATE session_operation_fences SET lease_token = ? WHERE session_id = ?", (token, session_id))
            assert (await ended(second, broken)).status == "completed"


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
    pass_often(monkeypatch)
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


_STEP_ALLOWED = {"plugin_allowlist": ("transform:batch_replicate",)}


def _count_calls_of_the_step(monkeypatch: pytest.MonkeyPatch) -> list[None]:
    calls: list[None] = []
    process = BatchReplicate.process

    def counted(self: BatchReplicate, *args: Any, **kwargs: Any) -> Any:
        calls.append(None)
        return process(self, *args, **kwargs)

    monkeypatch.setattr(BatchReplicate, "process", counted)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.parametrize(
    ("table", "column", "broken"),
    [
        pytest.param(landscape_runs_table, "runtime_val_manifest_json", '{"x": 1}', id="manifest"),
        pytest.param(checkpoints_table, "sequence_number", -1, id="checkpoint"),
    ],
)
async def test_a_begun_run_with_a_damaged_resume_record_blocks_only_its_own_session_until_it_is_repaired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, table: Table, column: str, broken: str | int, cancelled: bool
) -> None:
    run, queued = await kill_during_the_step_with_another_run_queued(monkeypatch, tmp_path, **_STEP_ALLOWED)
    app = recovery_app(tmp_path, **_STEP_ALLOWED)
    landscape_url = app.state.settings.get_landscape_url()

    def store(value: Any) -> Any:
        with LandscapeDB.from_url(landscape_url, create_tables=False) as db, db.engine.begin() as conn:
            before = conn.execute(select(table.c[column]).where(table.c.run_id == str(run.id))).scalar_one()
            conn.execute(update(table).where(table.c.run_id == str(run.id)).values({column: value}))
        return before

    as_written = store(broken)
    if cancelled:
        with app.state.session_engine.begin() as conn:
            conn.execute(
                update(runs_table)
                .where(runs_table.c.id == str(run.id))
                .values(cancel_requested_at=datetime.now(UTC), cancellation_source="user", saga_state="cancel_pending")
            )
    calls = _count_calls_of_the_step(monkeypatch)
    passes = _count_passes(monkeypatch, lambda: None)
    pass_often(monkeypatch)
    with capture_logs() as logs:
        async with app.router.lifespan_context(app):
            assert (await ended(app, queued)).status == "completed"
            assert len(calls) == 1
            calls.clear()
            await _until(lambda: len(passes) > _PASSES)
            waiting = await app.state.session_service.get_run(run.id)
            audit = _audit_status(landscape_url, run)
            (listed,) = (await request(app, "GET", f"/api/sessions/{run.session_id}/runs")).json()
            reports = [
                (entry["event"], entry["run_id"]) for entry in logs if entry["log_level"] in {"warning", "error"} and "run_id" in entry
            ]
            assert reports == [("run_recovery_record_damaged", str(run.id))]
            assert (waiting.status, audit, len(calls)) == ("running", "running", 0)
            assert listed["accounting_corruption"]["violations"] == [DAMAGED_RUN_DETAIL]
            assert not app.state.instance_draining.is_set()

            store(as_written)
            final = await ended(app, run)
    assert (final.status, len(calls)) == (("cancelled", 0) if cancelled else ("completed", 1))


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.parametrize(
    ("table", "column", "broken"),
    [
        pytest.param(landscape_runs_table, "runtime_val_manifest_json", '{"x": 1}', id="manifest"),
        pytest.param(checkpoints_table, "sequence_number", -1, id="checkpoint"),
    ],
)
async def test_an_administrator_can_end_a_run_whose_resume_record_is_damaged_and_free_its_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, table: Table, column: str, broken: str | int, cancelled: bool
) -> None:
    run = await kill_during_the_step(monkeypatch, tmp_path, **_STEP_ALLOWED)
    app = recovery_app(tmp_path, **_STEP_ALLOWED)
    landscape_url = app.state.settings.get_landscape_url()
    with LandscapeDB.from_url(landscape_url, create_tables=False) as db, db.engine.begin() as conn:
        conn.execute(update(table).where(table.c.run_id == str(run.id)).values({column: broken}))
    passes = _count_passes(monkeypatch, lambda: None)
    pass_often(monkeypatch)
    async with app.router.lifespan_context(app):
        await _until(lambda: len(passes) > _PASSES)
        if cancelled:
            refused = await request(app, "POST", f"/api/runs/{run.id}/cancel")
            assert (refused.status_code, refused.json()["detail"]) == (
                409,
                f"{DAMAGED_RUN_DETAIL} Your request to stop the run is kept and takes effect once the record is repaired.",
            )
        looked = len(passes)
        await _until(lambda: len(passes) > looked + _PASSES)
        waiting = await app.state.session_service.get_run(run.id)
        assert (waiting.status, waiting.cancel_requested_at is not None, _audit_status(landscape_url, run)) == (
            "running",
            cancelled,
            "running",
        )

        with LandscapeDB.from_url(landscape_url, create_tables=False) as db:
            binding = await asyncio.to_thread(app.state.execution_service.recovery_payload_binding, db, str(run.id))
            await asyncio.to_thread(abandon_leaderless_run, db, str(run.id), payload_binding=binding)
        final = await ended(app, run)

        assert (final.status, final.error) == ("cancelled", None if cancelled else ENDED_IN_AUDIT.told_with(rows_written=False).message)
        # The pass that closed the run takes it off the list at its end.
        await _until(lambda: app.state.execution_service.get_damaged_run_ids() == frozenset())
        async with asyncio.timeout(60):
            # A pass may hold the session for a moment.
            while (again := await request(app, "POST", f"/api/sessions/{run.session_id}/execute")).status_code == 409:
                await asyncio.sleep(0.05)
        assert again.status_code == 202, again.text


@pytest.mark.asyncio
@pytest.mark.parametrize("unanswered", [0, 3], ids=["the audit store answers", "the audit store answers only later passes"])
async def test_a_run_whose_owners_account_is_not_active_is_reported_once_and_its_user_can_stop_it_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unanswered: int
) -> None:
    """With workflow governance; without it the run's admission is refused, and the run ends with that reason.

    A pass that could not read the run's audit record decides nothing: the
    next one looks again, so the run is not said to stand still yet.
    """
    run = await kill_during_the_step(monkeypatch, tmp_path, **_STEP_ALLOWED)
    app = recovery_app(tmp_path, workflow_governance="on", **_STEP_ALLOWED)

    def set_accounts(access_state: str) -> None:
        with app.state.session_engine.begin() as conn:
            conn.execute(update(identities_table).values(access_state=access_state))

    passes = _count_passes(monkeypatch, lambda: set_accounts("disabled"))
    _refuse_the_decisions_own_look(monkeypatch, times=unanswered)
    pass_often(monkeypatch)
    with capture_logs() as logs:
        async with app.router.lifespan_context(app):
            await _until(lambda: len(passes) > unanswered + 2)
            told = [(entry["event"], entry["log_level"]) for entry in logs if "run_id" in entry and entry["run_id"] == str(run.id)]
            assert told == [
                *[("run_audit_record_not_read", "warning"), ("run_worker_refusal_deferred_to_recovery", "warning")] * unanswered,
                ("run_not_continued_for_its_owner", "warning"),
            ]
            assert (await app.state.session_service.get_run(run.id)).status == "running"

            set_accounts("active")
            stopped = await request(app, "POST", f"/api/runs/{run.id}/cancel")
            assert stopped.status_code == 200, stopped.text
            assert (await ended(app, run)).status == "cancelled"


def _refuse_the_decisions_own_look(monkeypatch: pytest.MonkeyPatch, *, times: int) -> None:
    """The audit store answers a pass's look at the run, and not the look that decides whether the run is set aside."""
    decide = ExecutionServiceImpl._settle_worker_recovery_refusal
    refused: list[None] = []

    async def decide_without_an_answer(*args: Any) -> Any:
        def unanswered(*_: Any, **__: Any) -> Any:
            refused.append(None)
            raise busy_store()

        with monkeypatch.context() as meanwhile:
            if len(refused) < times:
                meanwhile.setattr(recovery_module, "observe_run", unanswered)
            return await decide(*args)

    monkeypatch.setattr(ExecutionServiceImpl, "_settle_worker_recovery_refusal", decide_without_an_answer)


def _audit_status(landscape_url: str, run: RunRecord) -> str:
    with LandscapeDB.from_url(landscape_url, create_tables=False) as db, db.engine.connect() as conn:
        return str(conn.execute(select(landscape_runs_table.c.status).where(landscape_runs_table.c.run_id == str(run.id))).scalar_one())


@pytest.mark.asyncio
@pytest.mark.parametrize("folder_is", ["away", "writable by everyone"])
async def test_a_begun_run_is_resumed_once_its_payload_folder_can_be_used_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder_is: str
) -> None:
    """More hand-overs than a run may use up, beside another run: its cancel is carried out while the folder is away."""
    run, queued = await kill_during_the_step_with_another_run_queued(monkeypatch, tmp_path, **_STEP_ALLOWED)
    app = recovery_app(tmp_path, **_STEP_ALLOWED)
    session = await app.state.session_service.get_session(queued.session_id)
    await app.state.session_service.request_run_cancellation(
        queued.id, session_id=queued.session_id, user_id=session.user_id, auth_provider_type="local"
    )
    folder = Path(app.state.settings.get_payload_store_path())
    away, mode = folder.with_name("payloads-away"), folder.stat().st_mode
    calls, attempts = _count_calls_of_the_step(monkeypatch), count_failed_attempts(monkeypatch)
    # The server's start checks the folder, so it changes after that check and before the first pass.
    passes = _count_passes(monkeypatch, lambda: folder.rename(away) if folder_is == "away" else folder.chmod(0o777))
    pass_often(monkeypatch)
    with capture_logs() as logs:
        async with app.router.lifespan_context(app):
            await _until(lambda: len(passes) > _PASSES and len(attempts) > HANDOVERS_AT_ONE_EPOCH_LIMIT + 1)
            assert (await ended(app, queued)).status == "cancelled"
            waiting = await app.state.session_service.get_run(run.id)
            await _until(lambda: app.state.execution_service.run_hold(waiting) == "waiting")
            reports = Counter(entry["event"] for entry in logs if entry["log_level"] in {"warning", "error"} and "run_id" in entry)
            assert (waiting.status, len(calls)) == ("running", 0)
            assert reports == {"run_worker_ended_early": 1, "run_worker_failure_left_to_recovery": 1}
            assert app.state.execution_service.get_damaged_run_ids() == frozenset()
            assert not app.state.instance_draining.is_set()

            if folder_is == "away":
                away.rename(folder)
            else:
                folder.chmod(mode)
            final = await ended(app, run)
            assert app.state.execution_service.run_hold(final) is None
    assert (final.status, len(calls)) == ("completed", 1)


@pytest.mark.asyncio
async def test_a_begun_run_is_resumed_when_its_payload_folder_is_ready_again_before_the_failure_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await kill_during_the_step(monkeypatch, tmp_path, **_STEP_ALLOWED)
    app = recovery_app(tmp_path, **_STEP_ALLOWED)
    folder = Path(app.state.settings.get_payload_store_path())
    away = folder.with_name("payloads-away")
    calls, found_away = _count_calls_of_the_step(monkeypatch), threading.Event()
    _count_passes(monkeypatch, lambda: folder.rename(away))
    pass_often(monkeypatch)

    def ready_or_back(*args: Any, **kwargs: Any) -> Any:
        try:
            return require_ready_payload_root(*args, **kwargs)
        except PayloadLedgerError:
            if not found_away.is_set():
                away.rename(folder)
                found_away.set()
            raise

    monkeypatch.setattr(service_module, "require_ready_payload_root", ready_or_back)
    async with app.router.lifespan_context(app):
        final = await ended(app, run)
    assert found_away.is_set()
    assert (final.status, len(calls)) == ("completed", 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", [AuditIntegrityError, PayloadProvisioningError])
async def test_a_resumed_run_whose_failure_could_not_be_stamped_is_tried_again_and_then_ends_as_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: type[Exception]
) -> None:
    """The audit record still says running, so nothing is recorded in its place: a later pass continues the run once its seat is free."""
    run = await kill_during_the_step(monkeypatch, tmp_path, **_STEP_ALLOWED)
    app = recovery_app(tmp_path, **_STEP_ALLOWED)
    landscape_url = app.state.settings.get_landscape_url()
    calls: list[None] = []
    stamps: list[None] = []
    complete = RunLifecycleRepository._complete_run_in

    def call_and_fail(*_args: Any, **_kwargs: Any) -> Any:
        calls.append(None)
        raise PayloadProvisioningError("the payload store failed after the call")

    def refuse_once(self: RunLifecycleRepository, *args: Any, **kwargs: Any) -> Any:
        stamps.append(None)
        if len(stamps) == 1:
            raise refusal("only the stamp meets this")
        return complete(self, *args, **kwargs)

    monkeypatch.setattr(BatchReplicate, "process", call_and_fail)
    monkeypatch.setattr(RunLifecycleRepository, "_complete_run_in", refuse_once)
    attempts = count_failed_attempts(monkeypatch)
    pass_often(monkeypatch)
    async with app.router.lifespan_context(app):
        await _until(lambda: bool(attempts))
        waiting = await app.state.session_service.get_run(run.id)
        assert (waiting.status, _audit_status(landscape_url, run), len(calls)) == ("running", "running", 1)
        with LandscapeDB.from_url(landscape_url, create_tables=False) as db:
            expire_leader_seat(db, str(run.id))
        final = await ended(app, run)
        assert (final.status, _audit_status(landscape_url, run), len(calls)) == ("failed", "failed", 2)
