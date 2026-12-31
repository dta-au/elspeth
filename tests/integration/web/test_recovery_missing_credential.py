"""A run waits while a credential of its server is missing, and continues once the credential is back."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from elspeth.web import app as app_module
from elspeth.web.coordination.contracts import RunSagaState, SessionOperationKind
from elspeth.web.coordination.lifecycle import SessionOperationLease
from tests.helpers.recovered_run_app import admit_runs, ended, kill_before_the_first_effect, lose_workers, recovery_app, request

_PROFILE = {"provider": "openrouter", "model": "test/model", "credential_scope": "server", "credential_ref": "OPENROUTER_API_KEY"}
_PLUGIN = {
    "plugin_allowlist": ("transform:azure_content_safety",),
    "server_secret_allowlist": ("AZURE_CONTENT_SAFETY_KEY",),
}
_PROFILED = {
    "plugin_allowlist": ("transform:llm",),
    "server_secret_allowlist": ("OPENROUTER_API_KEY",),
    "llm_profiles": {"house": _PROFILE},
}
_CREDENTIALS = [
    pytest.param(_PLUGIN, "AZURE_CONTENT_SAFETY_KEY", id="key-of-a-plugin"),
    pytest.param(_PLUGIN, "ELSPETH_FINGERPRINT_KEY", id="fingerprint-key"),
    pytest.param(_PROFILED, "OPENROUTER_API_KEY", id="key-of-a-profile"),
]
_CHANGED = (
    "The connections or credentials that are available to this run are not the same as when it began, and the run cannot "
    "continue; run it again."
)


@pytest.fixture(autouse=True)
def _keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("AZURE_CONTENT_SAFETY_KEY", "ELSPETH_FINGERPRINT_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.setenv(name, "the value at the start of the run")


@pytest.mark.asyncio
@pytest.mark.parametrize(("settings", "name"), _CREDENTIALS)
async def test_a_run_waits_for_a_missing_credential_and_continues_when_it_is_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: dict[str, Any], name: str
) -> None:
    workers_are_back = lose_workers(monkeypatch)
    first = recovery_app(tmp_path, **settings)
    async with first.router.lifespan_context(first):
        (run,) = await admit_runs(first, tmp_path, 1)
    workers_are_back()

    monkeypatch.delenv(name)
    second = recovery_app(tmp_path, **settings)
    async with second.router.lifespan_context(second):
        held = await second.state.session_service.get_run(run.id)
        assert (held.status, held.saga_state is RunSagaState.RECOVERY_REQUIRED, held.error) == ("pending", False, None)

    monkeypatch.setenv(name, "the value at the start of the run")
    third = recovery_app(tmp_path, **settings)
    async with third.router.lifespan_context(third):
        assert (await ended(third, run)).status == "completed"


@pytest.mark.asyncio
async def test_a_run_killed_before_its_first_effect_waits_for_a_missing_credential_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await kill_before_the_first_effect(monkeypatch, tmp_path, **_PLUGIN)

    monkeypatch.delenv("AZURE_CONTENT_SAFETY_KEY")
    second = recovery_app(tmp_path, **_PLUGIN)
    async with second.router.lifespan_context(second):
        held = await second.state.session_service.get_run(run.id)
        assert (held.status, held.saga_state, held.error) == ("running", RunSagaState.RUNNING, None)

    monkeypatch.setenv("AZURE_CONTENT_SAFETY_KEY", "the value at the start of the run")
    third = recovery_app(tmp_path, **_PLUGIN)
    async with third.router.lifespan_context(third):
        assert (await ended(third, run)).status == "completed"


@pytest.mark.asyncio
async def test_a_running_server_continues_the_run_and_logs_its_wait_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workers_are_back = lose_workers(monkeypatch)
    first = recovery_app(tmp_path, **_PLUGIN)
    async with first.router.lifespan_context(first):
        (run,) = await admit_runs(first, tmp_path, 1)
    workers_are_back()

    periodic, one_pass, passes = app_module._periodic_orphan_cleanup, app_module.RunRecoveryCoordinator.recover, 0

    async def often(*args: Any, interval_seconds: float, **kwargs: Any) -> None:
        await periodic(*args, interval_seconds=0.1, **kwargs)

    async def counted(coordinator: Any, *, early: bool = False) -> frozenset[str]:
        nonlocal passes
        undecided = await one_pass(coordinator, early=early)
        passes += 1
        return undecided

    async def several_passes() -> None:
        until = passes + 4
        async with asyncio.timeout(60):
            while passes < until:
                await asyncio.sleep(0.05)

    monkeypatch.setattr(app_module, "_periodic_orphan_cleanup", often)
    monkeypatch.setattr(app_module.RunRecoveryCoordinator, "recover", counted)
    monkeypatch.delenv("AZURE_CONTENT_SAFETY_KEY")
    second = recovery_app(tmp_path, **_PLUGIN)
    with capture_logs() as logs:
        async with second.router.lifespan_context(second):
            await several_passes()
            assert (await second.state.session_service.get_run(run.id)).status == "pending"
            monkeypatch.setenv("AZURE_CONTENT_SAFETY_KEY", "the value at the start of the run")
            assert (await ended(second, run)).status == "completed"
            await several_passes()
    waits = [(entry["event"], entry["cause"], entry["run_id"]) for entry in logs if "deferred" in entry["event"]]
    assert waits == [
        ("run_recovery_deferred", "secret_unavailable", str(run.id)),
        ("run_recovery_no_longer_deferred", "secret_unavailable", str(run.id)),
    ]


@pytest.mark.asyncio
async def test_the_user_can_cancel_a_run_that_waits_for_a_credential(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workers_are_back = lose_workers(monkeypatch)
    first = recovery_app(tmp_path, **_PLUGIN)
    async with first.router.lifespan_context(first):
        (run,) = await admit_runs(first, tmp_path, 1)
    workers_are_back()

    monkeypatch.delenv("AZURE_CONTENT_SAFETY_KEY")
    second = recovery_app(tmp_path, **_PLUGIN)
    async with second.router.lifespan_context(second):
        assert (await request(second, "POST", f"/api/runs/{run.id}/cancel")).status_code < 300
        assert (await ended(second, run)).status == "cancelled"
        again = await request(second, "POST", f"/api/sessions/{run.session_id}/execute")
    assert again.status_code == 202, again.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("after", "value"),
    [
        pytest.param(_PROFILED, "another value", id="key-of-a-profile-replaced"),
        pytest.param({**_PROFILED, "llm_profiles": {}}, None, id="profile-removed-with-its-key"),
    ],
)
async def test_a_replaced_credential_or_a_removed_profile_ends_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: dict[str, Any], value: str | None
) -> None:
    workers_are_back = lose_workers(monkeypatch)
    first = recovery_app(tmp_path, **_PROFILED)
    async with first.router.lifespan_context(first):
        (run,) = await admit_runs(first, tmp_path, 1)
    workers_are_back()

    if value is None:
        monkeypatch.delenv("OPENROUTER_API_KEY")
    else:
        monkeypatch.setenv("OPENROUTER_API_KEY", value)
    second = recovery_app(tmp_path, **after)
    async with second.router.lifespan_context(second):
        shown = await ended(second, run)
    assert (shown.status, shown.error) == ("cancelled", _CHANGED)


@pytest.mark.asyncio
async def test_a_pass_that_cannot_look_at_the_waiting_run_logs_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its user works in the session during every second pass, and the wait is still logged once."""
    workers_are_back = lose_workers(monkeypatch)
    first = recovery_app(tmp_path, **_PLUGIN)
    async with first.router.lifespan_context(first):
        (run,) = await admit_runs(first, tmp_path, 1)
    workers_are_back()

    coordinators: list[Any] = []
    one_pass = app_module.RunRecoveryCoordinator.recover

    async def kept(coordinator: Any, *, early: bool = False) -> frozenset[str]:
        coordinators.append(coordinator)
        return await one_pass(coordinator, early=early)

    monkeypatch.setattr(app_module.RunRecoveryCoordinator, "recover", kept)
    monkeypatch.delenv("AZURE_CONTENT_SAFETY_KEY")
    second = recovery_app(tmp_path, **_PLUGIN)
    with capture_logs() as logs:
        async with second.router.lifespan_context(second):
            sessions = second.state.session_service
            for _ in range(2):
                compose = await SessionOperationLease.acquire(
                    sessions.session_operation_authority,
                    session_id=run.session_id,
                    operation_kind=SessionOperationKind.COMPOSE,
                    owner_instance_id=sessions.session_operation_owner_instance_id,
                    lease_seconds=sessions.session_operation_lease_seconds,
                )
                try:
                    await one_pass(coordinators[0])
                finally:
                    await compose.close()
                await one_pass(coordinators[0])
    assert [entry["event"] for entry in logs if "deferred" in entry["event"]] == ["run_recovery_deferred"]
