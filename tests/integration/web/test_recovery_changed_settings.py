"""A run whose server came back with other plugins or credentials ends with a message, and its session is free."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts import RunStatus
from elspeth.web.execution.recovery import observe_run
from tests.helpers.recovered_run_app import admit_runs, ended, kill_before_the_first_effect, lose_workers, recovery_app, request

_CHANGES = pytest.mark.parametrize(
    ("before", "after", "message"),
    [
        pytest.param(
            {"plugin_allowlist": ("transform:passthrough",)},
            {"plugin_allowlist": ()},
            "The plugins or rules that this server allows changed while this run was in progress, and the run cannot continue "
            "with the old ones; run it again. What it has already written is kept.",
            id="plugins",
        ),
        pytest.param(
            {"secret_key": "the first secret key of this deployment"},
            {"secret_key": "the second secret key of this deployment"},
            "The connections or credentials that this run was started with changed while it was in progress, and the run cannot "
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
async def test_a_run_killed_before_its_first_effect_starts_again_on_an_unchanged_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await kill_before_the_first_effect(monkeypatch, tmp_path)

    second = recovery_app(tmp_path)
    async with second.router.lifespan_context(second):
        assert (await ended(second, run)).status == "completed"
