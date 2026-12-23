"""A run whose server came back with other plugins or credentials ends with a message, and its session is free."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from elspeth.contracts import RunStatus
from elspeth.contracts.errors import WriteLockHeldError
from elspeth.core.config import RateLimitSettings, TelemetrySettings
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.run_lifecycle_repository import RunLifecycleRepository
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.engine.orchestrator.abandon import abandon_leaderless_run
from elspeth.web import operator_telemetry
from elspeth.web.execution.recovery import observe_run
from elspeth.web.sessions.protocol import SESSION_TERMINAL_RUN_STATUS_VALUES
from tests.helpers.recovered_run_app import admit_runs, ended, kill_before_the_first_effect, lose_workers, recovery_app, request

_CHANGES = pytest.mark.parametrize(
    ("before", "after", "message"),
    [
        pytest.param(
            {"plugin_allowlist": ("transform:passthrough",)},
            {"plugin_allowlist": ()},
            "The plugins or rules of this server are not the ones that this run began with, and the run cannot continue; run it "
            "again. What it has already written is kept.",
            id="plugins",
        ),
        pytest.param(
            {"secret_key": "the first secret key of this deployment"},
            {"secret_key": "the second secret key of this deployment"},
            "The connections or credentials that are available to this run are not the same as when it began, and the run cannot "
            "continue; run it again. What it has already written is kept.",
            id="credentials",
        ),
    ],
)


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
        "error": message,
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
            "other limits; run it again. What it has already written is kept.",
            id="rate-limits",
        ),
        pytest.param(
            {},
            TelemetrySettings(granularity="rows"),
            "The settings of this server that are recorded with a run are not the ones that this run began with, and the run "
            "cannot continue; run it again. What it has already written is kept.",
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
        "error": message,
    }
    assert (audit.status, audit.admission_prepared) == (RunStatus.INTERRUPTED, True)
    assert again.status_code == 202, again.text


@pytest.mark.asyncio
async def test_a_restart_that_fails_ends_the_run_in_both_stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An error that nobody foresaw, before the engine leads the run, still ends its audit record."""
    run = await kill_before_the_first_effect(monkeypatch, tmp_path)

    def fails(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("the restart failed")

    monkeypatch.setattr(RunLifecycleRepository, "_observe_header_on", fails)
    second = recovery_app(tmp_path)
    async with second.router.lifespan_context(second):
        await ended(second, run)
        shown = (await request(second, "GET", f"/api/runs/{run.id}")).json()
        audit = observe_run(second.state.settings.get_landscape_url(), str(run.id), create_tables=False)
    assert (shown["status"], audit.status, audit.live_leader) == ("failed", RunStatus.FAILED, False), shown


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
                while not any(entry["event"] == "run_failure_audit_record_not_ended" for entry in logs):
                    await asyncio.sleep(0.05)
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
        "error": "This run was interrupted and then ended, and it cannot continue; run it again. What it has already written is kept.",
    }


@pytest.mark.asyncio
async def test_a_run_killed_before_its_first_effect_starts_again_on_an_unchanged_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await kill_before_the_first_effect(monkeypatch, tmp_path)

    second = recovery_app(tmp_path)
    async with second.router.lifespan_context(second):
        assert (await ended(second, run)).status == "completed"
