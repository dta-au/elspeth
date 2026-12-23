"""A server that is asked to stop lets go of its runs, and the next server finishes them.

Through the real routes, execution service, engine and both stores. The first
application is closed while its run is live; a second one is started on the
same data directory, as a restart does. A run its own user cancelled is still
recorded as cancelled.
"""

from __future__ import annotations

import asyncio
import csv
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import structlog
from asgi_lifespan import LifespanManager
from sqlalchemy import select

from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.web.app import create_app
from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.config import WebSettings
from elspeth.web.sessions.models import run_events_table, runs_table
from elspeth.web.sessions.protocol import CompositionStateData
from tests.integration.web.conftest import _save_composition_state_with_compose_authority
from tests.integration.web.test_execute_terminal_write_held import _SCHEMA, TEST_CSV, _bounded, _HeldRun, _run_with_a_held_write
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


async def _queue_a_second_run(run: _HeldRun) -> tuple[str, Path]:
    """A run of another session, waiting for the one worker that the held run occupies; its id and output file."""
    created = await run.client.post("/api/sessions", headers=run.headers, json={"title": "queued behind"})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    blobs = run.settings.data_dir / "blobs" / session_id
    blobs.mkdir(parents=True)
    shutil.copy(TEST_CSV, blobs / "input.csv")
    output_file = run.settings.data_dir / "outputs" / session_id / "result.csv"
    state = CompositionState(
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
    ).to_dict()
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


@pytest.mark.integration
@pytest.mark.parametrize("engine_sees_the_stop", [False, True], ids=["the check refuses first", "the engine also sees the stop"])
@_bounded
async def test_a_live_run_is_left_running_and_finished_by_the_next_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, engine_sees_the_stop: bool
) -> None:
    """The worker lets go at the engine's next coordination check, with or without the stop signal beside it.

    With the signal, the engine has to ask that check before it takes the
    signal for its user's; without it, this is the Web side alone.
    """
    with structlog.testing.capture_logs() as logs:
        async with _run_with_a_held_write(
            tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, snapshot_for_resume=True
        ) as run:
            if not engine_sees_the_stop:
                monkeypatch.setattr(run.app.state.execution_service._shutdown_events[run.run_id], "set", lambda: None)
            await _stop_the_server(run)
            assert {
                "page": run.stored_status(),
                "audit record": run.audit_status(),
                "terminal writes": run.terminal_writes(),
                "terminal events": run.stored_terminal_events(),
                "output finalisations": run.output_finalisations,
            } == {"page": "running", "audit record": "running", "terminal writes": [], "terminal events": [], "output finalisations": []}

            async with _next_server(run.settings, deployment) as app:
                engine = app.state.session_engine
                await run.until(lambda: _stored(engine, run.run_id)[1] != [])
                assert _stored(engine, run.run_id) == ("completed", ["completed"])
                assert run.audit_status() == "completed"
                assert sorted(_output_ids(run.output_file)) == ["1", "2", "3"]
    assert [entry["run_id"] for entry in logs if entry["event"] == "run_left_to_the_next_process"] == [run.run_id]


@pytest.mark.integration
@_bounded
async def test_a_run_its_user_cancelled_is_recorded_as_cancelled_when_the_server_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    """The audit record ends at the stop; the page follows with the next server, as an ending process stores nothing more."""
    async with _run_with_a_held_write(
        tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, snapshot_for_resume=True
    ) as run:
        cancelled = await run.client.post(f"/api/runs/{run.run_id}/cancel", headers=run.headers)
        assert cancelled.status_code == 200, cancelled.text
        await _stop_the_server(run)
        assert run.audit_status() == "interrupted"

        async with _next_server(run.settings, deployment) as app:
            engine = app.state.session_engine
            await run.until(lambda: _stored(engine, run.run_id)[1] != [])
            assert _stored(engine, run.run_id) == ("cancelled", ["cancelled"])
            assert run.audit_status() == "interrupted"


@pytest.mark.integration
@pytest.mark.parametrize(
    ("step", "page_after_the_stop"), [("status", "running"), ("outputs", "completed"), ("terminal event", "completed")]
)
@_bounded
async def test_a_finished_run_whose_next_session_write_the_stop_refuses_is_settled_by_the_next_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, step: str, page_after_the_stop: str
) -> None:
    """The engine has ended: no write refused by the stop may change that outcome or give the run a second one."""
    async with _run_with_a_held_write(
        tmp_path / "data", monkeypatch, hold="progress event", deployment=deployment, snapshot_for_resume=True
    ) as run:
        reached, go_on = _hold_the_step(run, monkeypatch, step)
        run.release.set()
        await run.until(reached.is_set)
        await _stop_the_server(run, held_by=go_on)
        assert (run.stored_status(), run.stored_terminal_events(), run.audit_status()) == (page_after_the_stop, [], "completed")

        async with _next_server(run.settings, deployment) as app:
            engine = app.state.session_engine
            await run.until(lambda: _stored(engine, run.run_id)[1] != [])
            assert _stored(engine, run.run_id) == ("completed", ["completed"])
            assert run.audit_status() == "completed"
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
    assert "run_left_to_the_next_process" in events and "run_pipeline_failed" not in events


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
@pytest.mark.parametrize("engine_sees_the_stop", [False, True], ids=["the check refuses first", "the engine also sees the stop"])
@_bounded
async def test_a_stop_that_arrives_while_a_plugin_thread_waits_for_the_session_store_leaves_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, engine_sees_the_stop: bool
) -> None:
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
            if not engine_sees_the_stop:
                monkeypatch.setattr(service._shutdown_events[run.run_id], "set", lambda: None)
            calls.hold_the_next_row()
            run.release.set()
            await run.until(calls.entered.is_set)
            with _session_store_held(run):
                calls.go_on.set()
                await run.until(lambda: _waits_for_the_store(logs))
                stopping = asyncio.create_task(_stop_the_server(run))
                await run.until(lambda: service._shutdown_join_declared)
            await stopping
            assert (run.stored_status(), run.audit_status(), run.stored_terminal_events()) == ("running", "running", [])

            async with _next_server(run.settings, deployment) as app:
                engine = app.state.session_engine
                await run.until(lambda: _stored(engine, run.run_id)[1] != [])
                assert _stored(engine, run.run_id) == ("completed", ["completed"])
                assert run.audit_status() == "completed"
                assert sorted(_output_ids(run.output_file)) == ["1", "2", "3"]
