"""Runs that a web server admitted before it was lost, for the next server to recover.

The servers are real applications on one SQLite deployment: ``create_app`` with
its lifespan, local sign-in and the execute route. Only the pipeline worker of
the lost server is replaced, by one that ends before its first step.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport

from elspeth.web.app import create_app
from elspeth.web.auth.local import LocalAuthProvider
from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.config import WebSettings
from elspeth.web.coordination.contracts import SessionOperationKind
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.sessions.protocol import CompositionStateData, RunRecord
from tests.fixtures.identities import grant_test_pipeline_user
from tests.fixtures.process_watchdog import OwnedTestProcessWatchdog

_USER = "recovery-user"
_PASSWORD = "recovery local test password"


def recovery_app(data_dir: Path, **settings: Any) -> FastAPI:
    return create_app(
        settings=WebSettings(
            data_dir=data_dir,
            composer_boot_probe_enabled=False,
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=bytes(range(32)),
            **settings,
        ),
        process_watchdog_factory=OwnedTestProcessWatchdog,
    )


async def _token(app: FastAPI) -> str:
    provider = app.state.auth_provider
    assert isinstance(provider, LocalAuthProvider)
    token = await provider.login(_USER, _PASSWORD)
    assert isinstance(token, str)
    return token


def _client(app: FastAPI, token: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://recovery.test", headers={"authorization": f"Bearer {token}"}
    )


async def request(app: FastAPI, method: str, path: str) -> httpx.Response:
    """One call of the runs' user."""
    async with _client(app, await _token(app)) as client:
        return await client.request(method, path)


async def admit_runs(app: FastAPI, data_dir: Path, count: int) -> list[RunRecord]:
    """Admit ``count`` runs over the execute route, each in its own session with its own input file."""
    provider = app.state.auth_provider
    assert isinstance(provider, LocalAuthProvider)
    provider.create_user(_USER, _PASSWORD, "Recovery User")
    token = await _token(app)
    principal = await provider.authenticate(token)
    with app.state.session_engine.begin() as conn:
        grant_test_pipeline_user(conn, identity_id=principal.user_id)
    sessions = app.state.session_service
    runs: list[RunRecord] = []
    async with _client(app, token) as client:
        for number in range(count):
            session = await sessions.create_session(principal.user_id, f"run {number}", "local")
            source = data_dir / "blobs" / str(session.id) / "input.csv"
            output = data_dir / "outputs" / str(session.id) / "output.csv"
            source.parent.mkdir(parents=True)
            output.parent.mkdir(parents=True)
            source.write_text(f"value\nrow-of-run-{number}\n")
            schema = {"mode": "fixed", "fields": ["value: str"]}
            state = CompositionState(
                source=SourceSpec(
                    plugin="csv", on_success="primary", options={"path": str(source), "schema": schema}, on_validation_failure="discard"
                ),
                nodes=(),
                edges=(),
                outputs=(
                    OutputSpec(name="primary", plugin="csv", options={"path": str(output), "schema": schema}, on_write_failure="discard"),
                ),
                metadata=PipelineMetadata(name=f"recovery {number}", description="process recovery"),
                version=1,
            ).to_dict()
            compose = await SessionOperationLease.acquire(
                sessions.session_operation_authority,
                session_id=session.id,
                operation_kind=SessionOperationKind.COMPOSE,
                owner_instance_id=sessions.session_operation_owner_instance_id,
                lease_seconds=sessions.session_operation_lease_seconds,
            )
            try:
                await sessions.save_composition_state(
                    session.id,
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
                    session_operation_context=compose.context,
                )
            finally:
                await compose.close()
            response = await client.post(f"/api/sessions/{session.id}/execute")
            assert response.status_code == 202, response.text
            runs.append(await sessions.get_run(UUID(response.json()["run_id"])))
    return runs


def lose_workers(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """Every worker ends before its first step, as a killed server's does, until the returned function is called."""
    real = ExecutionServiceImpl._run_pipeline
    lost = True

    def run_pipeline(self: ExecutionServiceImpl, run_id: str, *args: Any, **kwargs: Any) -> Any:
        if not lost:
            return real(self, run_id, *args, **kwargs)
        with self._shutdown_events_lock:
            del self._shutdown_events[run_id]
        return None

    monkeypatch.setattr(ExecutionServiceImpl, "_run_pipeline", run_pipeline)

    def workers_are_back() -> None:
        nonlocal lost
        lost = False

    return workers_are_back


async def retained_path(app: FastAPI, run: RunRecord) -> Path:
    """The kept copy of the run's one input file."""
    execution_input = await app.state.session_service.get_run_execution_input(run.id)
    (retained,) = json.loads(execution_input.envelope_json)["retained_inputs"]
    return Path(retained["retained_path"])


async def ended(app: FastAPI, run: RunRecord) -> RunRecord:
    """The run once it has a final status."""
    async with asyncio.timeout(60):
        while (current := await app.state.session_service.get_run(run.id)).status in {"pending", "running"}:
            await asyncio.sleep(0.05)
    return current
