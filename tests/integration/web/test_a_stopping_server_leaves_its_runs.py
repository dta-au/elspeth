"""A server that is asked to stop ends its runs in order, and the next server continues them.

Through the real routes, execution service, engine and both stores. The first
application is closed while its run is live; a second one is started on the
same data directory, as a restart does. A run its own user cancelled is still
recorded as cancelled.
"""

from __future__ import annotations

import asyncio
import csv
import json
import shutil
import sqlite3
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import structlog
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.exc import OperationalError

from elspeth.contracts.coordination import CoordinationToken, mint_worker_id
from elspeth.contracts.enums import RunStatus
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import run_coordination_table
from elspeth.core.landscape.schema import runs_table as landscape_runs_table
from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.passthrough import PassThrough
from elspeth.web.app import create_app
from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.config import WebSettings
from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
from elspeth.web.coordination.quota_authority import TokenUsageEntry
from elspeth.web.coordination.upkeep_engine import lease_upkeep_authority
from elspeth.web.execution import envelope, recovery
from elspeth.web.execution import service as service_module
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.execution.settlement import BUILD_CHANGED_IMPLEMENTATION, CONTINUATIONS_USED_UP, MID_READ, RUNTIME_CHANGED, WRITTEN_AGAIN
from elspeth.web.sessions.models import (
    quota_provider_attempts_table,
    run_events_table,
    run_execution_inputs_table,
    runs_table,
    token_usage_ledger_table,
)
from elspeth.web.sessions.protocol import CompositionStateData
from tests.helpers.recovered_run_app import pass_often
from tests.helpers.web_sources import connected_draft
from tests.integration.web.conftest import _save_composition_state_with_compose_authority
from tests.integration.web.test_execute_terminal_write_held import _SCHEMA, TEST_CSV, _bounded, _HeldRun, _run_with_a_held_write
from tests.integration.web.test_run_outcome_follows_the_audit_record import (
    _audit_path,
    _audit_store_not_openable,
    _date_the_first_leadership,
    told,
)
from tests.integration.web.test_run_outlasts_a_session_store_outage import _ModelCallAdmissions, _session_store_held, _waits_for_the_store

_TERMINAL_EVENTS = {"completed", "failed", "cancelled"}


@asynccontextmanager
async def _next_server(settings: WebSettings, deployment: ActivationTarget) -> AsyncIterator[Any]:
    """The server that starts after the first one ended, on the same stores."""
    with deployment.launch() as active:
        active.verify_existing(landscape_url=settings.get_landscape_url())
        app = create_app(settings=settings)
        async with LifespanManager(app, startup_timeout=60, shutdown_timeout=60):
            yield app


def _stored(engine: Any, run_id: str) -> tuple[str, list[str]]:
    with engine.connect() as connection:
        status = connection.execute(select(runs_table.c.status).where(runs_table.c.id == run_id)).scalar_one()
        events = connection.execute(
            select(run_events_table.c.event_type).where(run_events_table.c.run_id == run_id).order_by(run_events_table.c.sequence)
        ).scalars()
        return str(status), [event for event in events if event in _TERMINAL_EVENTS]


def _output_ids(path: Path) -> list[str]:
    with path.open(newline="") as handle:
        return [row["id"] for row in csv.DictReader(handle)]


async def _stop_the_server(run: _HeldRun, *, held_by: asyncio.Event | None = None) -> None:
    """Close the application, as a stop does; the run's held write goes on once the stop has reached its worker."""
    service = run.app.state.execution_service
    release = run.release if held_by is None else held_by

    async def let_the_held_write_go() -> None:
        while not service._shutdown_join_declared:
            await asyncio.sleep(0.01)
        release.set()

    letting_go = asyncio.create_task(let_the_held_write_go())
    await run.app_lifetime.aclose()
    await letting_go


def _hold_the_step(run: _HeldRun, monkeypatch: pytest.MonkeyPatch, step: str) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold one step beside the engine: set when a worker has reached it, and the event that lets it go on."""
    reached, go_on = asyncio.Event(), asyncio.Event()
    sessions, blobs = run.app.state.session_service, run.app.state.blob_service
    owner, name, real = {
        "start permit": (sessions, "issue_run_start_permit", sessions.issue_run_start_permit),
        "status": (sessions, "update_run_status", sessions.update_run_status),
        "outputs": (blobs, "finalize_run_output_blobs", blobs.finalize_run_output_blobs),
        "terminal event": (sessions, "append_run_event", sessions.append_run_event),
    }[step]

    async def held(*args: Any, **kwargs: Any) -> Any:
        if step != "terminal event" or kwargs["event_type"] in _TERMINAL_EVENTS:
            reached.set()
            await go_on.wait()
        return await real(*args, **kwargs)

    monkeypatch.setattr(owner, name, held)
    return reached, go_on


async def _queue_a_second_run(run: _HeldRun, pipeline: Callable[[Path, Path], CompositionState] | None = None) -> tuple[str, Path]:
    """A run of another session, waiting for the one worker that the held run occupies; its id and output file."""
    created = await run.client.post("/api/sessions", headers=run.headers, json={"title": "queued behind"})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    blobs = run.settings.data_dir / "blobs" / session_id
    blobs.mkdir(parents=True)
    shutil.copy(TEST_CSV, blobs / "input.csv")
    output_file = run.settings.data_dir / "outputs" / session_id / "result.csv"
    declared = CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="primary",
            options={"path": str(blobs / "input.csv"), "schema": _SCHEMA, "snapshot_for_resume": True},
            on_validation_failure="discard",
        ),
        nodes=(),
        edges=(),
        outputs=(
            OutputSpec(name="primary", plugin="csv", options={"path": str(output_file), "schema": _SCHEMA}, on_write_failure="discard"),
        ),
        metadata=PipelineMetadata(name="Queued behind", description="CSV passthrough"),
        version=1,
    )
    if pipeline is not None:
        declared = pipeline(blobs, output_file.parent)
        output_file = Path(declared.outputs[0].options["path"])
    state = await connected_draft(run.session_engine, run.settings.data_dir, session_id, declared)
    await _save_composition_state_with_compose_authority(
        run.app.state.session_service,
        UUID(session_id),
        CompositionStateData(
            sources=state["sources"],
            nodes=state["nodes"],
            edges=state["edges"],
            outputs=state["outputs"],
            metadata_=state["metadata"],
            is_valid=True,
            validation_errors=None,
        ),
        provenance="session_seed",
    )
    started = await run.client.post(f"/api/sessions/{session_id}/execute", headers=run.headers)
    assert started.status_code == 202, started.text
    return started.json()["run_id"], output_file


@pytest.fixture
def deployment(tmp_path: Path) -> ActivationTarget:
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    (tmp_path / "data").mkdir(mode=0o700)
    return ActivationTarget(control / "record", "web", 1)


def _stored_error(engine: Any, run_id: str) -> str | None:
    with engine.connect() as connection:
        error: str | None = connection.execute(select(runs_table.c.error).where(runs_table.c.id == run_id)).scalar_one()
    return error


async def _offered_downloads(run: _HeldRun, app: Any) -> list[bytes | int]:
    """What the outputs panel's download buttons give: the file's bytes, or the status of a refusal."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        login = await client.post("/api/auth/login", json={"username": "testuser", "password": "testpass123"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        listed = await client.get(f"/api/runs/{run.run_id}/outputs", headers=headers)
        assert listed.status_code == 200, listed.text
        given: list[bytes | int] = []
        for artifact in listed.json()["artifacts"]:
            if artifact["downloadable"]:
                answer = await client.get(f"/api/runs/{run.run_id}/outputs/{artifact['artifact_id']}/content", headers=headers)
                given.append(answer.content if answer.status_code == 200 else answer.status_code)
        return given


def _in_order(run: _HeldRun) -> dict[str, Any]:
    """What a run stopped in order leaves: the audit record has ended, the page still waits for the next server."""
    return {
        "page": run.stored_status(),
        "audit record": run.audit_status(),
        "terminal writes": run.terminal_writes(),
        "terminal events": run.stored_terminal_events(),
        "output finalisations": run.output_finalisations,
    }


_STOPPED_IN_ORDER = {
    "page": "running",
    "audit record": "interrupted",
    "terminal writes": [],
    "terminal events": [],
    "output finalisations": [],
}


@pytest.mark.integration
@_bounded
async def test_a_live_run_is_stopped_in_order_and_continued_by_the_next_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    """Its finished rows are in the output when the server has ended, and the next one adds only the others."""
    async with _run_with_a_held_write(
        tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, snapshot_for_resume=True
    ) as run:
        await _stop_the_server(run)
        assert _in_order(run) == _STOPPED_IN_ORDER
        written = _output_ids(run.output_file)
        assert written

        async with _next_server(run.settings, deployment) as app:
            engine = app.state.session_engine
            await run.until(lambda: _stored(engine, run.run_id)[1] != [])
            assert _stored(engine, run.run_id) == ("completed", ["completed"])
            assert run.audit_status() == "completed"
            assert await _offered_downloads(run, app) == [run.output_file.read_bytes()]
            assert _output_ids(run.output_file)[: len(written)] == written
            assert sorted(_output_ids(run.output_file)) == ["1", "2", "3"]


@pytest.mark.integration
@_bounded
async def test_a_stopped_run_with_a_damaged_resume_record_waits_for_the_repair_and_then_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    """The next server sets it aside, ends nothing and tells of it once; its finished rows stay as they are."""
    async with _run_with_a_held_write(
        tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, snapshot_for_resume=True
    ) as run:
        await _stop_the_server(run)
        assert _in_order(run) == _STOPPED_IN_ORDER
        written = run.output_file.read_bytes()

        def store_release(value: str) -> str:
            with LandscapeDB.from_url(str(run.settings.landscape_url), create_tables=False) as db, db.engine.begin() as conn:
                of_the_run = landscape_runs_table.c.run_id == run.run_id
                before = conn.execute(select(landscape_runs_table.c.runtime_val_manifest_json).where(of_the_run)).scalar_one()
                conn.execute(update(landscape_runs_table).where(of_the_run).values(runtime_val_manifest_json=value))
            return str(before)

        passes = 0
        recover = recovery.RunRecoveryCoordinator.recover

        async def counted(self: recovery.RunRecoveryCoordinator, *, early: bool = False) -> frozenset[str]:
            nonlocal passes
            undecided = await recover(self, early=early)
            passes += 1
            return undecided

        monkeypatch.setattr(recovery.RunRecoveryCoordinator, "recover", counted)
        pass_often(monkeypatch)
        as_written = store_release('{"x": 1}')
        with structlog.testing.capture_logs() as logs:
            async with _next_server(run.settings, deployment) as app:
                engine = app.state.session_engine
                await run.until(lambda: passes > 3)
                assert _stored(engine, run.run_id) == ("running", [])
                assert run.audit_status() == "interrupted"
                assert app.state.execution_service.get_damaged_run_ids() == {run.run_id}
                assert run.output_file.read_bytes() == written

                store_release(as_written)
                await run.until(lambda: _stored(engine, run.run_id)[1] != [])
                assert _stored(engine, run.run_id) == ("completed", ["completed"])
                assert sorted(_output_ids(run.output_file)) == ["1", "2", "3"]
        assert [entry["run_id"] for entry in logs if entry["event"] == "run_recovery_record_damaged"] == [run.run_id]


@pytest.mark.integration
@pytest.mark.parametrize("why", ["its input was not kept", "the next server is another build", "the next server is another machine"])
@_bounded
async def test_a_run_the_next_server_cannot_continue_keeps_its_finished_rows_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, why: str
) -> None:
    kept = why != "its input was not kept"
    async with _run_with_a_held_write(
        tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, snapshot_for_resume=kept
    ) as run:
        await _stop_the_server(run)
        assert _in_order(run) == _STOPPED_IN_ORDER
        written = run.output_file.read_bytes()
        assert _output_ids(run.output_file)

        ended_with = MID_READ
        if why == "the next server is another build":
            ended_with = BUILD_CHANGED_IMPLEMENTATION
            monkeypatch.setattr(service_module, "runtime_implementation_fingerprint", lambda _snapshot: "0" * 64)
        elif why == "the next server is another machine":
            ended_with = RUNTIME_CHANGED
            monkeypatch.setattr(envelope, "current_runtime_fingerprint", lambda: "0" * 64)
        async with _next_server(run.settings, deployment) as app:
            engine = app.state.session_engine
            await run.until(lambda: _stored(engine, run.run_id)[1] != [])
            assert _stored(engine, run.run_id) == ("cancelled", ["cancelled"])
            assert run.audit_status() == "interrupted"
            assert _stored_error(engine, run.run_id) == f"{ended_with.message} {WRITTEN_AGAIN}"
            assert run.output_file.read_bytes() == written
            if not kept:
                assert "Its output is missing or incomplete." in str(_stored_error(engine, run.run_id))


@pytest.mark.integration
@_bounded
async def test_a_stopped_run_resumed_by_another_process_just_before_its_hand_over_stays_with_that_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    """Recovery has asked its last question and hands the run over; the engine seat then refuses the worker."""
    held_by_the_other: list[CoordinationToken] = []
    handed_over: list[bool] = []
    real_question = recovery.interrupted_by_its_owner
    real_hand_over = ExecutionServiceImpl.recover_run

    async with _run_with_a_held_write(
        tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, snapshot_for_resume=True
    ) as run:
        await _stop_the_server(run)
        assert _in_order(run) == _STOPPED_IN_ORDER
        written = run.output_file.read_bytes()

        def stopped_by_its_owner_then_resumed_elsewhere(url: str, run_id: str, **options: Any) -> bool:
            answer = real_question(url, run_id, **options)
            if answer and not held_by_the_other:
                with LandscapeDB.from_url(url, create_tables=False) as db:
                    held_by_the_other.append(
                        RecorderFactory(db).run_coordination.acquire_run_leadership(
                            run_id=run_id,
                            worker_id=mint_worker_id(run_id),
                            window_seconds=300,
                            entry_point="resume",
                            payload_binding=run.app.state.execution_service.recovery_payload_binding(db, run_id),
                        )
                    )
            return answer

        async def hand_over(service: ExecutionServiceImpl, *args: Any, **kwargs: Any) -> bool:
            handed_over.append(await real_hand_over(service, *args, **kwargs))
            return handed_over[-1]

        monkeypatch.setattr(recovery, "interrupted_by_its_owner", stopped_by_its_owner_then_resumed_elsewhere)
        monkeypatch.setattr(ExecutionServiceImpl, "recover_run", hand_over)
        async with _next_server(run.settings, deployment) as app:
            engine, service = app.state.session_engine, app.state.execution_service
            await run.until(lambda: handed_over != [])
            await run.until(lambda: not service.execution_lease_release_registry._pending)
            (other,) = held_by_the_other
            with LandscapeDB.from_url(str(run.settings.landscape_url), create_tables=False) as db:
                with db.engine.connect() as connection:
                    seat = connection.execute(
                        select(run_coordination_table.c.leader_worker_id, run_coordination_table.c.leader_epoch).where(
                            run_coordination_table.c.run_id == run.run_id
                        )
                    ).one()
                assert handed_over == [True]
                assert tuple(seat) == (other.worker_id, other.leader_epoch)
                assert run.audit_status() == "running"
                assert _stored(engine, run.run_id) == ("running", [])
                assert _stored_error(engine, run.run_id) is None
                with engine.connect() as connection:
                    asks_its_user = connection.execute(
                        select(runs_table.c.recovery_required_reason).where(runs_table.c.id == run.run_id)
                    ).scalar_one()
                assert asks_its_user is None
                assert run.output_file.read_bytes() == written

                # The other process is stopped in order too; the next pass continues the run.
                repositories = RecorderFactory(db)
                repositories.run_lifecycle.complete_run(RunStatus.INTERRUPTED, coordination_token=other)
                repositories.run_coordination.release_seat(token=other)
            await recovery.RunRecoveryCoordinator(
                app.state.session_service,
                service,
                app.state.blob_service,
                landscape_url=str(run.settings.landscape_url),
                create_tables=False,
            ).recover()
            await run.until(lambda: _stored(engine, run.run_id)[1] != [])
            assert _stored(engine, run.run_id) == ("completed", ["completed"])
            assert sorted(_output_ids(run.output_file)) == ["1", "2", "3"]


@pytest.mark.integration
@_bounded
async def test_a_server_starts_although_the_audit_store_does_not_answer_for_a_run_it_cannot_take(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    """The file its input was kept in is gone, and the store goes silent while that is decided: the next pass decides it."""
    asked: list[str] = []
    real_question = recovery.interrupted_by_its_owner
    async with _run_with_a_held_write(
        tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, snapshot_for_resume=True
    ) as run:
        await _stop_the_server(run)
        assert _in_order(run) == _STOPPED_IN_ORDER
        with run.session_engine.connect() as connection:
            kept = connection.execute(
                select(run_execution_inputs_table.c.envelope).where(run_execution_inputs_table.c.run_id == run.run_id)
            ).scalar_one()
        for retained in kept["retained_inputs"]:
            Path(retained["retained_path"]).unlink()

        def silent_the_second_time(url: str, run_id: str, **options: Any) -> bool:
            asked.append(run_id)
            if len(asked) != 2:
                return real_question(url, run_id, **options)
            with _audit_store_not_openable(run):
                return real_question(url, run_id, **options)

        def stored_reason(engine: Any) -> str | None:
            with engine.connect() as connection:
                reason: str | None = connection.execute(
                    select(runs_table.c.recovery_required_reason).where(runs_table.c.id == run.run_id)
                ).scalar_one()
            return reason

        monkeypatch.setattr(recovery, "interrupted_by_its_owner", silent_the_second_time)
        async with _next_server(run.settings, deployment) as app:
            engine = app.state.session_engine
            assert asked == [run.run_id] * 2
            assert (_stored(engine, run.run_id), stored_reason(engine)) == (("running", []), None)
            await recovery.RunRecoveryCoordinator(
                app.state.session_service,
                app.state.execution_service,
                app.state.blob_service,
                landscape_url=str(run.settings.landscape_url),
                create_tables=False,
            ).recover()
            assert stored_reason(engine) == "incomplete_source"


@pytest.mark.integration
@_bounded
async def test_a_stopped_run_that_no_longer_advances_ends_at_the_ceiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    """A run each server stops in order is bounded like one whose server died."""
    async with _run_with_a_held_write(
        tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, snapshot_for_resume=True
    ) as run:
        await _stop_the_server(run)
        assert _in_order(run) == _STOPPED_IN_ORDER

        monkeypatch.setattr(recovery, "RESUME_LEADER_EPOCH_CEILING", 1)
        _date_the_first_leadership(run, seconds=60)
        async with _next_server(run.settings, deployment) as app:
            engine = app.state.session_engine
            await run.until(lambda: _stored(engine, run.run_id)[1] != [])
            assert _stored(engine, run.run_id) == ("cancelled", ["cancelled"])
            assert _stored_error(engine, run.run_id) == told(run, CONTINUATIONS_USED_UP.message)


@pytest.mark.integration
@_bounded
async def test_a_cancel_stored_for_a_stopped_run_wins_over_its_continuation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    """The audit record does not say who stopped the run; the stored request does."""
    async with _run_with_a_held_write(
        tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, snapshot_for_resume=True
    ) as run:
        await _stop_the_server(run)
        assert _in_order(run) == _STOPPED_IN_ORDER
        with run.session_engine.begin() as connection:
            connection.execute(update(runs_table).where(runs_table.c.id == run.run_id).values(cancel_requested_at=datetime.now(UTC)))

        async with _next_server(run.settings, deployment) as app:
            engine = app.state.session_engine
            await run.until(lambda: _stored(engine, run.run_id)[1] != [])
            assert _stored(engine, run.run_id) == ("cancelled", ["cancelled"])
            assert run.audit_status() == "interrupted"


@pytest.mark.integration
@_bounded
async def test_a_stop_reaches_the_live_runs_before_the_server_waits_for_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    """From that moment session work is refused, so no run may go on as if nothing had happened."""
    async with _run_with_a_held_write(
        tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, snapshot_for_resume=True
    ) as run:
        membership = type(run.app.state.web_instance_membership)
        stop_event = run.app.state.execution_service._shutdown_events[run.run_id]
        told: list[bool] = []
        real = membership.begin_drain

        async def begin_drain(self: Any) -> Any:
            told.append(stop_event.is_set())
            return await real(self)

        monkeypatch.setattr(membership, "begin_drain", begin_drain)
        await _stop_the_server(run)
        assert told == [True]


@pytest.mark.integration
@_bounded
async def test_a_run_its_user_cancelled_is_recorded_as_cancelled_when_the_server_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    """Its cancel is stored before the stop, so the ending process still records how the run ended."""
    async with _run_with_a_held_write(
        tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, snapshot_for_resume=True
    ) as run:
        cancelled = await run.client.post(f"/api/runs/{run.run_id}/cancel", headers=run.headers)
        assert cancelled.status_code == 200, cancelled.text
        await _stop_the_server(run)
        assert (run.stored_status(), run.stored_terminal_events(), run.audit_status()) == ("cancelled", ["cancelled"], "interrupted")

        async with _next_server(run.settings, deployment) as app:
            engine = app.state.session_engine
            assert _stored(engine, run.run_id) == ("cancelled", ["cancelled"])
            assert run.audit_status() == "interrupted"


@pytest.mark.integration
@pytest.mark.parametrize("step", ["status", "outputs", "terminal event"])
@_bounded
async def test_a_finished_run_that_meets_the_stop_is_recorded_before_the_server_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, step: str
) -> None:
    """The engine has ended: its page is not left waiting for the next server, which finds nothing to do."""
    async with _run_with_a_held_write(
        tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, snapshot_for_resume=True
    ) as run:
        reached, go_on = _hold_the_step(run, monkeypatch, step)
        run.release.set()
        await run.until(reached.is_set)
        await _stop_the_server(run, held_by=go_on)
        assert (run.stored_status(), run.stored_terminal_events(), run.audit_status()) == ("completed", ["completed"], "completed")

        async with _next_server(run.settings, deployment) as app:
            assert _stored(app.state.session_engine, run.run_id) == ("completed", ["completed"])
            assert sorted(_output_ids(run.output_file)) == ["1", "2", "3"]


@pytest.mark.integration
@_bounded
async def test_a_run_still_waiting_for_a_worker_is_left_and_run_by_the_next_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    """Its worker starts only after the stop: it must not take the stop for its user's cancel, or for a failure."""
    with structlog.testing.capture_logs() as logs:
        async with _run_with_a_held_write(
            tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, snapshot_for_resume=True
        ) as run:
            queued_id, queued_output = await _queue_a_second_run(run)
            waiting_as = _stored(run.session_engine, queued_id)
            assert waiting_as[1] == []
            await _stop_the_server(run)
            assert _stored(run.session_engine, queued_id) == waiting_as

            async with _next_server(run.settings, deployment) as app:
                engine = app.state.session_engine
                await run.until(lambda: _stored(engine, queued_id)[1] != [])
                assert _stored(engine, queued_id) == ("completed", ["completed"])
                assert sorted(_output_ids(queued_output)) == ["1", "2", "3"]
    events = [entry["event"] for entry in logs if "run_id" in entry and entry["run_id"] == queued_id]
    assert "run_left_to_the_next_process" in events and not {"run_worker_ended_early", "run_pipeline_failed"} & set(events)


@pytest.mark.integration
@_bounded
async def test_a_run_whose_setup_the_stop_interrupts_is_left_and_run_by_the_next_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    """Between two session calls of its set-up: the refused one records nothing about the run."""
    async with _run_with_a_held_write(
        tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, snapshot_for_resume=True
    ) as run:
        queued_id, queued_output = await _queue_a_second_run(run)
        reached, go_on = _hold_the_step(run, monkeypatch, "start permit")
        run.release.set()
        await run.until(reached.is_set)
        waiting_as = _stored(run.session_engine, queued_id)
        assert waiting_as[1] == []
        await _stop_the_server(run, held_by=go_on)
        assert _stored(run.session_engine, queued_id) == waiting_as

        async with _next_server(run.settings, deployment) as app:
            engine = app.state.session_engine
            await run.until(lambda: _stored(engine, queued_id)[1] != [])
            assert _stored(engine, queued_id) == ("completed", ["completed"])
            assert sorted(_output_ids(queued_output)) == ["1", "2", "3"]


@pytest.mark.integration
@_bounded
async def test_a_stop_that_arrives_while_a_plugin_thread_waits_for_the_session_store_leaves_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    """An ending in order needs an answer from the store the run waits for. Its seat is given back, and the next server finishes it."""
    calls = _ModelCallAdmissions(monkeypatch)
    with structlog.testing.capture_logs() as logs:
        async with _run_with_a_held_write(
            tmp_path / "data",
            monkeypatch,
            hold="progress event",
            deployment=deployment,
            snapshot_for_resume=True,
            through_a_transform=True,
        ) as run:
            service = run.app.state.execution_service
            calls.hold_the_next_row()
            run.release.set()
            await run.until(calls.entered.is_set)
            with _session_store_held(run):
                calls.go_on.set()
                await run.until(lambda: _waits_for_the_store(logs))
                stopping = asyncio.create_task(_stop_the_server(run))
                await run.until(lambda: service._shutdown_join_declared)
            await stopping
            assert _in_order(run) == {**_STOPPED_IN_ORDER, "audit record": "running"}

            async with _next_server(run.settings, deployment) as app:
                engine = app.state.session_engine
                await run.until(lambda: _stored(engine, run.run_id)[1] != [])
                assert _stored(engine, run.run_id) == ("completed", ["completed"])
                assert run.audit_status() == "completed"
                assert sorted(_output_ids(run.output_file)) == ["1", "2", "3"]


class _StepThatSeesTheStop:
    """Makes the ``passthrough`` step wait inside its call; a stop seen there is returned as an error, as a model step does."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.entered = threading.Event()
        self.go_on = threading.Event()
        self.go_on.set()
        real_process = PassThrough.process

        def process(transform: PassThrough, row: Any, ctx: Any) -> Any:
            self.entered.set()
            assert self.go_on.wait(60)
            if ctx.shutdown_event is not None and ctx.shutdown_event.is_set():
                return TransformResult.error({"reason": "shutdown_requested", "error": "stop seen while the call was out"}, retryable=False)
            return real_process(transform, row, ctx)

        monkeypatch.setattr(PassThrough, "process", process)

    def hold_the_next_row(self) -> None:
        """Called while no row is in the step."""
        self.go_on.clear()
        self.entered.clear()

    async def go_on_once(self, stopping: Callable[[], bool]) -> None:
        while not stopping():
            await asyncio.sleep(0.01)
        self.go_on.set()


def _decided_by_the_stop(run: _HeldRun) -> list[str]:
    """Why the audit record says that rows failed: a row that went back undecided is not among them."""
    with sqlite3.connect(_audit_path(run), timeout=30) as store:
        details = store.execute("SELECT error_details_json FROM transform_errors WHERE run_id = ?", (run.run_id,)).fetchall()
    store.close()
    return [json.loads(detail)["reason"] for (detail,) in details]


async def _hold_a_row_in_its_step(run: _HeldRun, step: _StepThatSeesTheStop) -> None:
    step.hold_the_next_row()
    run.release.set()
    await run.until(step.entered.is_set)


@pytest.mark.integration
@_bounded
async def test_a_run_and_its_continuation_are_both_stopped_for_the_server_and_decide_no_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    """The cause the engine is given is this server's own, where a run starts and where it is continued."""
    step = _StepThatSeesTheStop(monkeypatch)
    async with _run_with_a_held_write(
        tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, snapshot_for_resume=True, through_a_transform=True
    ) as run:
        service = run.app.state.execution_service
        await _hold_a_row_in_its_step(run, step)
        letting_go = asyncio.create_task(step.go_on_once(lambda: service._shutdown_join_declared))
        await run.app_lifetime.aclose()
        await letting_go
        assert _in_order(run) == _STOPPED_IN_ORDER
        assert _decided_by_the_stop(run) == []

        step.hold_the_next_row()
        async with _next_server(run.settings, deployment) as app:
            second = app.state.execution_service
            await run.until(step.entered.is_set)
            assert run.audit_status() == "running"
            letting_go = asyncio.create_task(step.go_on_once(lambda: second._shutdown_join_declared))
        await letting_go
        assert _in_order(run) == _STOPPED_IN_ORDER
        assert _decided_by_the_stop(run) == []

        async with _next_server(run.settings, deployment) as app:
            engine = app.state.session_engine
            await run.until(lambda: _stored(engine, run.run_id)[1] != [])
            assert _stored(engine, run.run_id) == ("completed", ["completed"])
            assert sorted(_output_ids(run.output_file)) == ["1", "2", "3"]


@pytest.mark.integration
@pytest.mark.parametrize("first", ["the cancel", "the stop"])
@_bounded
async def test_a_users_cancel_beside_the_servers_stop_decides_the_row_in_work_in_either_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, first: str
) -> None:
    """While the row is in work the cancel can still arrive; the run ends cancelled, with that row decided."""
    step = _StepThatSeesTheStop(monkeypatch)
    async with _run_with_a_held_write(
        tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, snapshot_for_resume=True, through_a_transform=True
    ) as run:
        service = run.app.state.execution_service
        await _hold_a_row_in_its_step(run, step)
        if first == "the stop":
            service.stop_live_runs()
        cancelled = await run.client.post(f"/api/runs/{run.run_id}/cancel", headers=run.headers)
        assert cancelled.status_code == 200, cancelled.text
        letting_go = asyncio.create_task(step.go_on_once(lambda: service._shutdown_join_declared))
        await run.app_lifetime.aclose()
        await letting_go
        assert (run.stored_status(), run.stored_terminal_events(), run.audit_status()) == ("cancelled", ["cancelled"], "interrupted")
        assert _decided_by_the_stop(run) == ["shutdown_requested"]


@pytest.mark.integration
@_bounded
async def test_a_cancel_stored_while_the_server_ends_is_carried_out_by_the_next_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    """Another server took the cancel, too late for this one to read it."""
    step = _StepThatSeesTheStop(monkeypatch)
    async with _run_with_a_held_write(
        tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, snapshot_for_resume=True, through_a_transform=True
    ) as run:
        service = run.app.state.execution_service
        await _hold_a_row_in_its_step(run, step)

        def stored_once_it_stops() -> bool:
            if not service._shutdown_join_declared:
                return False
            with run.session_engine.begin() as connection:
                connection.execute(update(runs_table).where(runs_table.c.id == run.run_id).values(cancel_requested_at=datetime.now(UTC)))
            return True

        letting_go = asyncio.create_task(step.go_on_once(stored_once_it_stops))
        await run.app_lifetime.aclose()
        await letting_go
        assert _in_order(run) == _STOPPED_IN_ORDER

        async with _next_server(run.settings, deployment) as app:
            engine = app.state.session_engine
            await run.until(lambda: _stored(engine, run.run_id)[1] != [])
            assert _stored(engine, run.run_id) == ("cancelled", ["cancelled"])
            assert run.audit_status() == "interrupted"


@pytest.mark.integration
@_bounded
async def test_a_lost_lease_beside_the_servers_stop_records_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    """Without the lease this worker may not end the run in order either: it belongs to whoever holds it next."""
    step = _StepThatSeesTheStop(monkeypatch)
    async with _run_with_a_held_write(
        tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, snapshot_for_resume=True, through_a_transform=True
    ) as run:
        service = run.app.state.execution_service
        (obligation,) = tuple(service.execution_lease_release_registry._pending.values())
        lease, run_context = obligation.lease, obligation.context
        await _hold_a_row_in_its_step(run, step)
        upkeep = lease_upkeep_authority(run.app.state.session_service.session_operation_authority)
        real_renew = upkeep.renew

        def renew(context: Any, *args: Any, **kwargs: Any) -> Any:
            if context == run_context:
                raise SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED)
            return real_renew(context, *args, **kwargs)

        monkeypatch.setattr(upkeep, "renew", renew)
        await asyncio.wait_for(lease.wait_until_lost(), 30)
        letting_go = asyncio.create_task(step.go_on_once(lambda: service._shutdown_join_declared))
        await run.app_lifetime.aclose()
        await letting_go
        assert _in_order(run) == {**_STOPPED_IN_ORDER, "audit record": "running"}
        assert _decided_by_the_stop(run) == []


def _charged_and_waiting(engine: Any) -> tuple[int, int, int]:
    """The charged calls, how many different ones they are, and the calls still waiting to be charged."""
    ledger, attempts = token_usage_ledger_table, quota_provider_attempts_table
    with engine.connect() as connection:
        charged, different = connection.execute(select(func.count(), func.count(ledger.c.prompt_tokens.distinct()))).one()
        waiting = connection.execute(select(func.count()).select_from(attempts).where(attempts.c.settled_at.is_(None))).scalar_one()
    return charged, different, waiting


@pytest.mark.integration
@_bounded
async def test_a_stop_while_a_finished_runs_model_calls_are_charged_leaves_the_rest_to_the_next_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    """150 calls are charged in two pages. The store does not answer the renewal between them, and the server does not wait for it."""
    async with _run_with_a_held_write(
        tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, snapshot_for_resume=True
    ) as run:
        sessions = run.app.state.session_service
        (obligation,) = tuple(run.app.state.execution_service.execution_lease_release_registry._pending.values())

        def admit_the_calls() -> tuple[TokenUsageEntry, ...]:
            admitted = [
                sessions.begin_run_provider_attempt_sync(session_operation_context=obligation.context, run_id=UUID(run.run_id))
                for _call in range(150)
            ]
            return tuple(
                TokenUsageEntry(
                    model="test/model",
                    prompt_tokens=number,
                    completion_tokens=1,
                    cached_prompt_tokens=None,
                    reasoning_tokens=None,
                    recorded_at=datetime(2026, 12, 1, tzinfo=UTC) + timedelta(seconds=number),
                    call_id=attempt.attempt_id,
                )
                for number, attempt in enumerate(admitted)
            )

        calls = await asyncio.to_thread(admit_the_calls)
        for module in (service_module, recovery):
            monkeypatch.setattr(module, "_run_token_usage_entries", lambda *_args, **_kwargs: calls)
        unanswered = asyncio.Event()
        loop = asyncio.get_running_loop()

        def renew(*_args: Any, **_kwargs: Any) -> None:
            loop.call_soon_threadsafe(unanswered.set)
            raise OperationalError("UPDATE", {}, Exception("database is locked"))

        # The background renewal has an authority of its own, so the lease itself is held.
        monkeypatch.setattr(sessions.session_operation_authority, "renew", renew)
        run.release.set()
        await run.until(unanswered.is_set)
        asked_to_stop = time.monotonic()
        await run.app_lifetime.aclose()
        assert time.monotonic() - asked_to_stop < 15, "the stopping server waited for the store"
        assert (run.stored_status(), run.stored_terminal_events(), run.audit_status()) == ("running", [], "completed")
        assert _charged_and_waiting(run.session_engine) == (100, 100, 50)

        async with _next_server(run.settings, deployment) as app:
            engine = app.state.session_engine
            await run.until(lambda: _stored(engine, run.run_id)[1] != [])
            assert _stored(engine, run.run_id) == ("completed", ["completed"])
            assert _charged_and_waiting(engine) == (150, 150, 0)
            assert sorted(_output_ids(run.output_file)) == ["1", "2", "3"]
