"""A run whose server came back with other plugins or credentials ends with a message, and its session is free."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi import FastAPI
from sqlalchemy import select, update
from structlog.testing import capture_logs

from elspeth.contracts import RunStatus
from elspeth.contracts.cli import ProgressEvent
from elspeth.contracts.errors import WriteLockHeldError
from elspeth.core.config import RateLimitSettings, TelemetrySettings
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.run_lifecycle_repository import RunLifecycleRepository
from elspeth.core.landscape.schema import runs_table
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.engine.orchestrator.abandon import abandon_leaderless_run
from elspeth.web import operator_telemetry
from elspeth.web.coordination.contracts import CancellationSource, RecoveryRequiredReason, RunSagaState, StartPermitState
from elspeth.web.coordination.repository import _RepositoryRunMutations
from elspeth.web.execution import recovery, service
from elspeth.web.execution.recovery import HANDOVERS_AT_ONE_EPOCH_LIMIT, observe_run
from elspeth.web.execution.schemas import CancelledData
from elspeth.web.execution.settlement import CONTINUATIONS_USED_UP, NOTHING_WRITTEN
from elspeth.web.sessions.models import session_operation_fences_table
from elspeth.web.sessions.protocol import SESSION_TERMINAL_RUN_STATUS_VALUES, RunRecord
from tests.helpers.recovered_run_app import (
    admit_runs,
    count_failed_attempts,
    ended,
    kill_before_the_first_effect,
    lose_workers,
    pass_often,
    recovery_app,
    request,
    retained_path,
)
from tests.integration.web.test_run_outcome_follows_the_audit_record import _released

_CHANGES = pytest.mark.parametrize(
    ("before", "after", "message"),
    [
        pytest.param(
            {"plugin_allowlist": ("transform:passthrough",)},
            {"plugin_allowlist": ()},
            "The plugins or rules of this server are not the ones that this run began with, and the run cannot continue; run it again.",
            id="plugins",
        ),
        pytest.param(
            {"secret_key": "the first secret key of this deployment"},
            {"secret_key": "the second secret key of this deployment"},
            "The connections or credentials that are available to this run are not the same as when it began, and the run cannot "
            "continue; run it again.",
            id="credentials",
        ),
    ],
)


async def _left_open(app: FastAPI, run: RunRecord, logs: list[Any]) -> None:
    """Wait until a worker has failed without an ending for its run and is gone, so that it writes nothing any more."""
    async with asyncio.timeout(60):
        while not any(entry["event"] == "run_worker_failure_left_to_recovery" for entry in logs):
            await asyncio.sleep(0.05)
        while str(run.id) in app.state.execution_service.get_live_run_ids():
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stage", ["queued", "permitted", "running", "prepared", "queued-close-retry", "counts", "progress", "after-output"]
)
@pytest.mark.parametrize("identity", ["implementation", "deployment"])
async def test_an_update_before_the_audit_header_means_not_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, identity: str
) -> None:
    if stage == "prepared":
        run = await kill_before_the_first_effect(monkeypatch, tmp_path)
    else:
        workers_are_back = lose_workers(monkeypatch)
        first = recovery_app(tmp_path)
        async with first.router.lifespan_context(first):
            (run,) = await admit_runs(first, tmp_path, 1)
            if stage in ("permitted", "running", "counts", "progress"):
                await _released(first, run.id)
                sessions = first.state.session_service
                _, lease = await service.acquire_execute_lease(
                    sessions, first.state.execution_lease_release_registry, session_id=run.session_id
                )
                try:
                    sessions.session_operation_authority.mutate(lease.context, lambda tx: tx.runs.rebind_run_ownership(run_id=run.id))
                    permit = await sessions.issue_run_start_permit(run.id, session_operation_context=lease.context)
                    assert permit.state is StartPermitState.START_PERMITTED
                    if stage != "permitted":
                        await sessions.update_run_status(
                            run.id,
                            "running",
                            landscape_run_id=str(run.id),
                            rows_processed=int(stage == "counts"),
                            session_operation_context=lease.context,
                        )
                    if stage == "progress":
                        execution = first.state.execution_service
                        event = execution._to_run_event(str(run.id), ProgressEvent(1, 1, 0, 0, 0, 1.0, 0, 0))
                        await asyncio.to_thread(execution._append_run_event, str(run.id), event, session_operation_lease=lease)
                finally:
                    await service.close_execute_lease_before_transfer(lease, primary=None)
        workers_are_back()

    restore = service.restore_execution_envelope

    def updated(*args: Any, **kwargs: Any) -> Any:
        kwargs["implementation_fingerprint" if identity == "implementation" else "deployment_generation"] = "b" * 64
        return restore(*args, **kwargs)

    transition = _RepositoryRunMutations.transition_run_status
    transitions: list[str] = []

    def record(self: _RepositoryRunMutations, **kwargs: Any) -> None:
        if kwargs["run_id"] == run.id:
            transitions.append(kwargs["status"])
        transition(self, **kwargs)

    def unexpected_worker(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Settlement must finish before submitting a worker")

    async def output_store_away(*args: Any, **kwargs: Any) -> None:
        raise OSError("Output store unavailable")

    second = recovery_app(tmp_path)
    sessions = second.state.session_service
    database = second.state.session_engine.url.database
    snapshot = tmp_path / "after-output.db"
    before_repeat: list[RunRecord] = []

    async def repeat_before_release(lease: Any, *, primary: BaseException | None) -> None:
        try:
            closed = await sessions.get_run(run.id)
            before_repeat.append(closed)
            sessions.session_operation_authority.mutate(
                lease.context,
                lambda tx: tx.runs.mark_recovery_settlement(
                    run_id=run.id, reason=closed.recovery_required_reason, message=closed.error, source=closed.cancellation_source
                ),
            )
            with closing(sqlite3.connect(database)) as live, closing(sqlite3.connect(snapshot)) as copy:
                live.backup(copy)
        finally:
            await service.close_execute_lease_before_transfer(lease, primary=primary)

    with monkeypatch.context() as change:
        change.setattr(service, "restore_execution_envelope", updated)
        change.setattr(_RepositoryRunMutations, "transition_run_status", record)
        change.setattr(service.ExecutionServiceImpl, "_submit_owned_pipeline", unexpected_worker)
        if stage == "queued-close-retry":
            change.setattr(second.state.blob_service, "finalize_run_output_blobs", output_store_away)
        if stage == "after-output":
            change.setattr(recovery, "close_execute_lease_before_transfer", repeat_before_release)
        async with second.router.lifespan_context(second):
            final = await sessions.get_run(run.id)
            shown = (await request(second, "GET", f"/api/runs/{run.id}")).json()
            reply = (await request(second, "POST", f"/api/runs/{run.id}/cancel")).json()
            (listed,) = (await request(second, "GET", f"/api/sessions/{run.session_id}/runs")).json()
            events = await sessions.list_run_events(run.id)
            audit = observe_run(second.state.settings.get_landscape_url(), str(run.id), create_tables=False)
    assert final.saga_state is (RunSagaState.CANCEL_PENDING if stage == "queued-close-retry" else RunSagaState.TERMINAL)
    assert [e.event_type for e in events if e.event_type in SESSION_TERMINAL_RUN_STATUS_VALUES] == ["cancelled"]
    assert final.recovery_required_reason is (
        RecoveryRequiredReason.IMPLEMENTATION_DRIFT if identity == "implementation" else RecoveryRequiredReason.GENERATION_DRIFT
    )
    if stage in ("prepared", "counts", "progress"):
        assert audit.status is (RunStatus.INTERRUPTED if stage == "prepared" else None)
        assert final.cancellation_source is CancellationSource.RECONCILER
        settlement = "stopped_by_system"
        message = "ELSPETH was updated while this run was in progress, and the run cannot continue on the new version; run it again."
        if stage == "prepared":
            message += " " + NOTHING_WRITTEN
    else:
        assert transitions == ["cancelled"]
        assert audit.status is None
        assert final.cancellation_source is CancellationSource.OPERATOR
        assert final.rows_processed == 0
        (event,) = events
        data = event.replay().data
        assert isinstance(data, CancelledData) and data.source_rows_processed == 0
        assert not (tmp_path / "outputs" / str(run.session_id) / "output.csv").exists()
        settlement = "not_started"
        message = "Not started. ELSPETH was updated before this run began, and nothing was processed. Start it again."
    assert final.error == message
    assert (reply["status"], reply["settlement"], reply["error"]) == ("cancelled", settlement, message)
    for response in shown, listed:
        assert (response["status"], response["settlement"], response["error"], response["hold"]) == ("cancelled", settlement, message, None)
    if stage == "after-output":
        assert before_repeat == [final] and snapshot.exists()
        with closing(sqlite3.connect(snapshot)) as copy, closing(sqlite3.connect(database)) as live:
            copy.backup(live)
    third = recovery_app(tmp_path)
    if stage == "after-output":
        with third.state.session_engine.begin() as conn:
            conn.execute(update(session_operation_fences_table).values(lease_expires_at=datetime(2000, 1, 1, tzinfo=UTC)))
    async with third.router.lifespan_context(third):
        closed = await third.state.session_service.get_run(run.id)
        assert closed.saga_state is RunSagaState.TERMINAL
        assert (closed.error, closed.cancellation_source) == (message, final.cancellation_source)
        assert await third.state.session_service.list_run_events(run.id) == events
        again = await request(third, "POST", f"/api/sessions/{run.session_id}/execute")
        assert again.status_code == 202, again.text


@pytest.mark.asyncio
async def test_user_cancel_and_damaged_input_keep_their_own_endings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workers_are_back = lose_workers(monkeypatch)
    first = recovery_app(tmp_path)
    async with first.router.lifespan_context(first):
        cancelled, damaged = await admit_runs(first, tmp_path, 2)
        await _released(first, cancelled.id)
        assert (await request(first, "POST", f"/api/runs/{cancelled.id}/cancel")).status_code == 200
        (await retained_path(first, damaged)).write_bytes(b"other content")
    workers_are_back()
    second = recovery_app(tmp_path)
    async with second.router.lifespan_context(second):
        stopped = (await request(second, "GET", f"/api/runs/{cancelled.id}")).json()
        assert (stopped["status"], stopped["settlement"]) == ("cancelled", None)
        assert (await second.state.session_service.get_run(cancelled.id)).cancellation_source is CancellationSource.USER
        held = (await request(second, "GET", f"/api/runs/{damaged.id}")).json()
        assert (held["hold"], held["settlement"]) == ("cannot_continue", None)
        assert (await second.state.session_service.get_run(damaged.id)).recovery_required_reason is RecoveryRequiredReason.INCOMPLETE_SOURCE


@pytest.mark.asyncio
async def test_recovery_leaves_a_run_set_aside_after_discovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workers_are_back = lose_workers(monkeypatch)
    first = recovery_app(tmp_path)
    async with first.router.lifespan_context(first):
        (run,) = await admit_runs(first, tmp_path, 1)
    workers_are_back()

    monkeypatch.setattr(service, "runtime_implementation_fingerprint", lambda snapshot: "a" * 64)
    second = recovery_app(tmp_path)
    sessions = second.state.session_service
    discover = sessions.list_recoverable_run_records

    async def set_aside_after_listing() -> tuple[RunRecord, ...]:
        listed = await discover()
        assert [candidate.id for candidate in listed] == [run.id]
        _, lease = await service.acquire_execute_lease(sessions, second.state.execution_lease_release_registry, session_id=run.session_id)
        try:
            sessions.session_operation_authority.mutate(
                lease.context, lambda tx: tx.runs.mark_recovery_required(run_id=run.id, reason=RecoveryRequiredReason.UNSAFE_EFFECT)
            )
        finally:
            await service.close_execute_lease_before_transfer(lease, primary=None)
        assert await sessions.read_recoverable_run_record(run.id) is None
        return listed

    monkeypatch.setattr(sessions, "list_recoverable_run_records", set_aside_after_listing)
    async with second.router.lifespan_context(second):
        final = await sessions.get_run(run.id)
        assert (final.status, final.saga_state, final.recovery_required_reason) == (
            "pending",
            RunSagaState.RECOVERY_REQUIRED,
            RecoveryRequiredReason.UNSAFE_EFFECT,
        )
        assert await sessions.list_run_events(run.id) == []


@pytest.mark.asyncio
@_CHANGES
async def test_a_run_from_before_a_settings_change_ends_and_its_session_can_run_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: dict[str, Any], after: dict[str, Any], message: str
) -> None:
    workers_are_back = lose_workers(monkeypatch)
    first = recovery_app(tmp_path, **before)
    async with first.router.lifespan_context(first):
        (run,) = await admit_runs(first, tmp_path, 1)
    workers_are_back()

    second = recovery_app(tmp_path, **after)
    async with second.router.lifespan_context(second):
        shown = (await request(second, "GET", f"/api/runs/{run.id}")).json()
        again = await request(second, "POST", f"/api/sessions/{run.session_id}/execute")

    assert {key: shown[key] for key in ("status", "settlement", "error")} == {
        "status": "cancelled",
        "settlement": "stopped_by_system",
        "error": message,
    }
    assert again.status_code == 202, again.text


@pytest.mark.asyncio
async def test_a_run_from_before_an_unchanged_restart_continues(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workers_are_back = lose_workers(monkeypatch)
    first = recovery_app(tmp_path)
    async with first.router.lifespan_context(first):
        (run,) = await admit_runs(first, tmp_path, 1)
    workers_are_back()

    second = recovery_app(tmp_path)
    async with second.router.lifespan_context(second):
        assert (await ended(second, run)).status == "completed"


@pytest.mark.asyncio
@_CHANGES
async def test_a_run_killed_before_its_first_effect_ends_after_a_settings_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: dict[str, Any], after: dict[str, Any], message: str
) -> None:
    run = await kill_before_the_first_effect(monkeypatch, tmp_path, **before)

    second = recovery_app(tmp_path, **after)
    async with second.router.lifespan_context(second):
        shown = (await request(second, "GET", f"/api/runs/{run.id}")).json()
        again = await request(second, "POST", f"/api/sessions/{run.session_id}/execute")
        audit = observe_run(second.state.settings.get_landscape_url(), str(run.id), create_tables=False)

    assert {key: shown[key] for key in ("status", "settlement", "error")} == {
        "status": "cancelled",
        "settlement": "stopped_by_system",
        "error": f"{message} {NOTHING_WRITTEN}",
    }
    assert (audit.status, audit.admission_prepared) == (RunStatus.INTERRUPTED, True)
    assert again.status_code == 202, again.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("after", "telemetry", "message"),
    [
        pytest.param(
            {"execution_rate_limit": RateLimitSettings(default_requests_per_minute=7)},
            None,
            "The rate limits for this run's external calls changed while it was in progress, and the run cannot continue under "
            "other limits; run it again.",
            id="rate-limits",
        ),
        pytest.param(
            {},
            TelemetrySettings(granularity="rows"),
            "The settings of this server that are recorded with a run are not the ones that this run began with, and the run "
            "cannot continue; run it again.",
            id="recorded-settings",
        ),
    ],
)
async def test_a_run_killed_before_its_first_effect_ends_when_its_audit_header_no_longer_fits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: dict[str, Any], telemetry: TelemetrySettings | None, message: str
) -> None:
    """The worker finds this change when it starts the run again; both stores end alike."""
    run = await kill_before_the_first_effect(monkeypatch, tmp_path)

    if telemetry is not None:
        # The operator's telemetry policy enters a run's recorded settings on AWS ECS only.
        monkeypatch.setattr(
            operator_telemetry,
            "apply_operator_pipeline_telemetry",
            lambda settings, _web: settings.model_copy(update={"telemetry": telemetry}),
        )
    second = recovery_app(tmp_path, **after)
    async with second.router.lifespan_context(second):
        await ended(second, run)
        shown = (await request(second, "GET", f"/api/runs/{run.id}")).json()
        audit = observe_run(second.state.settings.get_landscape_url(), str(run.id), create_tables=False)
        again = await request(second, "POST", f"/api/sessions/{run.session_id}/execute")

    assert {key: shown[key] for key in ("status", "settlement", "error")} == {
        "status": "cancelled",
        "settlement": "stopped_by_system",
        "error": f"{message} {NOTHING_WRITTEN}",
    }
    assert (audit.status, audit.admission_prepared) == (RunStatus.INTERRUPTED, True)
    assert again.status_code == 202, again.text


@pytest.mark.asyncio
async def test_a_restart_that_always_fails_ends_the_run_alike_in_both_stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An error that nobody foresaw, before the engine leads the run: it is tried again, and then the run is stopped."""
    run = await kill_before_the_first_effect(monkeypatch, tmp_path)

    def fails(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("the restart failed")

    monkeypatch.setattr(RunLifecycleRepository, "_observe_header_on", fails)
    attempts = count_failed_attempts(monkeypatch)
    pass_often(monkeypatch)
    second = recovery_app(tmp_path)
    async with second.router.lifespan_context(second):
        await ended(second, run)
        shown = (await request(second, "GET", f"/api/runs/{run.id}")).json()
        audit = observe_run(second.state.settings.get_landscape_url(), str(run.id), create_tables=False)
        again = await request(second, "POST", f"/api/sessions/{run.session_id}/execute")
    assert (len(attempts), audit.status, audit.live_leader) == (HANDOVERS_AT_ONE_EPOCH_LIMIT, RunStatus.INTERRUPTED, False)
    assert {key: shown[key] for key in ("status", "settlement", "error")} == {
        "status": "cancelled",
        "settlement": "stopped_by_system",
        "error": CONTINUATIONS_USED_UP.told_with(rows_written=False).message,
    }
    assert again.status_code == 202, again.text


@pytest.mark.asyncio
async def test_a_damaged_run_gets_no_ending_when_it_starts_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its audit header no longer fits its permit: it waits for the repair, through more passes than failed tries may use up."""
    run = await kill_before_the_first_effect(monkeypatch, tmp_path)
    second = recovery_app(tmp_path)
    url = second.state.settings.get_landscape_url()

    def set_catalog(value: str) -> str:
        with LandscapeDB.from_url(url, create_tables=False) as db, db.engine.begin() as conn:
            before = conn.execute(select(runs_table.c.openrouter_catalog_sha256).where(runs_table.c.run_id == str(run.id))).scalar_one()
            conn.execute(update(runs_table).where(runs_table.c.run_id == str(run.id)).values(openrouter_catalog_sha256=value))
        return cast(str, before)

    as_written = set_catalog("f" * 64)
    with monkeypatch.context() as patched:
        attempts = count_failed_attempts(patched)
        pass_often(patched)
        async with second.router.lifespan_context(second):
            async with asyncio.timeout(60):
                while len(attempts) <= HANDOVERS_AT_ONE_EPOCH_LIMIT + 1:
                    await asyncio.sleep(0.02)
            damaged = await second.state.session_service.get_run(run.id)
            audit = observe_run(url, str(run.id), create_tables=False)
            other = await request(second, "GET", "/api/sessions")
    assert damaged.status not in SESSION_TERMINAL_RUN_STATUS_VALUES
    assert (audit.status, audit.live_leader, audit.admission_prepared) == (RunStatus.RUNNING, False, True)
    assert other.status_code == 200

    set_catalog(as_written)
    third = recovery_app(tmp_path)
    async with third.router.lifespan_context(third):
        await ended(third, run)
        assert (await request(third, "GET", f"/api/runs/{run.id}")).json()["status"] == "completed"


@pytest.mark.asyncio
async def test_a_failed_restart_whose_audit_record_cannot_be_ended_is_taken_up_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither store records an ending, and the next pass starts the run again and finishes it."""
    run = await kill_before_the_first_effect(monkeypatch, tmp_path)

    def fails(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("the restart failed")

    def locked(*_args: object, **_kwargs: object) -> None:
        raise WriteLockHeldError(run_id=str(run.id), workers=())

    with monkeypatch.context() as broken:
        broken.setattr(RunLifecycleRepository, "_observe_header_on", fails)
        broken.setattr(RunCoordinationRepository, "acquire_run_leadership", locked)
        second = recovery_app(tmp_path)
        with capture_logs() as logs:
            async with second.router.lifespan_context(second):
                await _left_open(second, run, logs)
                open_run = await second.state.session_service.get_run(run.id)
    assert open_run.status not in SESSION_TERMINAL_RUN_STATUS_VALUES

    third = recovery_app(tmp_path)
    async with third.router.lifespan_context(third):
        await ended(third, run)
        assert (await request(third, "GET", f"/api/runs/{run.id}")).json()["status"] == "completed"


@pytest.mark.asyncio
async def test_a_run_ended_only_in_the_audit_record_ends_with_a_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The process died after it ended the audit record and before it told the session."""
    run = await kill_before_the_first_effect(monkeypatch, tmp_path)
    second = recovery_app(tmp_path)
    with LandscapeDB.from_url(second.state.settings.get_landscape_url(), create_tables=False) as db:
        abandon_leaderless_run(
            db, str(run.id), payload_binding=require_ready_payload_root(db, second.state.settings.get_payload_store_path())
        )
    async with second.router.lifespan_context(second):
        await ended(second, run)
        shown = (await request(second, "GET", f"/api/runs/{run.id}")).json()
    assert {key: shown[key] for key in ("status", "settlement", "error")} == {
        "status": "cancelled",
        "settlement": "stopped_by_system",
        "error": f"This run was interrupted and then ended, and it cannot be continued here; run it again. {NOTHING_WRITTEN}",
    }


@pytest.mark.asyncio
async def test_a_run_killed_before_its_first_effect_starts_again_on_an_unchanged_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await kill_before_the_first_effect(monkeypatch, tmp_path)

    second = recovery_app(tmp_path)
    async with second.router.lifespan_context(second):
        assert (await ended(second, run)).status == "completed"
