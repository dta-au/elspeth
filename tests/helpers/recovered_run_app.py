"""Runs that a web server admitted before it was lost, for the next server to recover.

The servers are real applications on one SQLite deployment: ``create_app`` with
its lifespan, local sign-in and the execute route. Only the pipeline worker of
the lost server is replaced, by one that ends before its first step.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport
from sqlalchemy import update
from sqlalchemy.engine import make_url

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_start_admission import RunStartAdmissionRepository
from elspeth.plugins.transforms.batch_replicate import BatchReplicate
from elspeth.web import app as app_module
from elspeth.web.app import create_app
from elspeth.web.auth.local import LocalAuthProvider
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.config import WebSettings
from elspeth.web.coordination.contracts import SessionOperationKind
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import session_operation_fences_table
from elspeth.web.sessions.protocol import CompositionStateData, RunRecord
from tests.fixtures.identities import grant_test_pipeline_user
from tests.fixtures.landscape import expire_leader_seat
from tests.fixtures.process_watchdog import OwnedTestProcessWatchdog
from tests.helpers.standstill import follow_run, hold_session_leases
from tests.helpers.web_sources import upload_source

_USER = "recovery-user"
_PASSWORD = "recovery local test password"


def recovery_app(data_dir: Path, **settings: Any) -> FastAPI:
    app = create_app(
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
    hold_session_leases(app.state.session_service)
    return app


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


# Its one call comes when the input has been read to its end.
_STEP = NodeSpec(
    id="step",
    node_type="aggregation",
    plugin="batch_replicate",
    input="rows",
    on_success="primary",
    on_error="discard",
    options={"schema": {"mode": "observed"}, "include_copy_index": False},
    condition=None,
    routes=None,
    fork_to=None,
    branches=None,
    policy=None,
    merge=None,
)


async def admit_runs(app: FastAPI, data_dir: Path, count: int, *, with_step: bool = False) -> list[RunRecord]:
    """Admit ``count`` runs over the execute route, each in its own session with its own input file.

    ``with_step`` puts one ``batch_replicate`` step between the input and the output.
    """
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
            source = await upload_source(app.state.session_engine, data_dir, session.id, f"value\nrow-of-run-{number}\n".encode())
            output = data_dir / "outputs" / str(session.id) / "output.csv"
            output.parent.mkdir(parents=True)
            schema = {"mode": "fixed", "fields": ["value: str"]}
            state = CompositionState(
                source=SourceSpec(
                    plugin="csv",
                    on_success="rows" if with_step else "primary",
                    options={"path": source.storage_path, "blob_ref": str(source.id), "schema": schema},
                    on_validation_failure="discard",
                ),
                nodes=(_STEP,) if with_step else (),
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


def pass_often(monkeypatch: pytest.MonkeyPatch) -> None:
    """The periodic recovery pass comes every 0.1 s instead of every 30 s or more."""
    periodic = app_module._periodic_orphan_cleanup

    async def often(*args: Any, **kwargs: Any) -> None:
        await periodic(*args, **{**kwargs, "interval_seconds": 0.1})

    monkeypatch.setattr(app_module, "_periodic_orphan_cleanup", often)


def count_failed_attempts(monkeypatch: pytest.MonkeyPatch) -> list[None]:
    """One entry for each worker that failed and has looked at the run's audit record."""
    attempts: list[None] = []
    decide = ExecutionServiceImpl._worker_failure_action

    def counted(self: ExecutionServiceImpl, *args: Any, **kwargs: Any) -> Literal["fail", "wait", "recover"]:
        action = decide(self, *args, **kwargs)
        attempts.append(None)
        return action

    monkeypatch.setattr(ExecutionServiceImpl, "_worker_failure_action", counted)
    return attempts


async def kill_before_the_first_effect(monkeypatch: pytest.MonkeyPatch, data_dir: Path, **settings: Any) -> RunRecord:
    """The stores of a server that was killed when its run had an audit header and had not begun any effect."""
    (run,) = await _kill_at(RunStartAdmissionRepository, "mark_executing", monkeypatch, data_dir, 1, with_step=False, **settings)
    return run


async def kill_during_the_step(monkeypatch: pytest.MonkeyPatch, data_dir: Path, **settings: Any) -> RunRecord:
    """The stores of a server that was killed in its run's step, after the input was read to its end."""
    (run,) = await _kill_at(BatchReplicate, "process", monkeypatch, data_dir, 1, with_step=True, **settings)
    return run


async def kill_during_the_step_with_another_run_queued(
    monkeypatch: pytest.MonkeyPatch, data_dir: Path, **settings: Any
) -> tuple[RunRecord, RunRecord]:
    """As ``kill_during_the_step``, with a second run that waited for the one pipeline worker."""
    begun, queued = await _kill_at(BatchReplicate, "process", monkeypatch, data_dir, 2, with_step=True, **settings)
    return begun, queued


async def _kill_at(
    owner: type, method: str, monkeypatch: pytest.MonkeyPatch, data_dir: Path, count: int, *, with_step: bool, **settings: Any
) -> list[RunRecord]:
    """Copy both databases while the first run's worker calls ``method``, stop the server as usual, and put the copies back with its leases run out."""
    copied, admitted = threading.Event(), threading.Event()
    app = recovery_app(data_dir, **settings)
    session_url, landscape_url = str(app.state.session_engine.url), app.state.settings.get_landscape_url()
    stores = [Path(str(make_url(url).database)) for url in (session_url, landscape_url)]

    def copy_and_stop(*_args: Any, **_kwargs: Any) -> None:
        assert admitted.wait(60)
        if not copied.is_set():
            for store in stores:
                with closing(sqlite3.connect(store)) as live, closing(sqlite3.connect(store.with_suffix(".killed"))) as copy:
                    live.backup(copy)
            copied.set()
        raise RuntimeError("the server is gone")

    with monkeypatch.context() as patched:
        patched.setattr(owner, method, copy_and_stop)
        async with app.router.lifespan_context(app):
            runs = await admit_runs(app, data_dir, count, with_step=with_step)
            admitted.set()
            for run in runs:
                await ended(app, run)
    assert copied.is_set()
    for store in stores:
        for left in store.parent.glob(f"{store.name}-*"):
            left.unlink()
        store.with_suffix(".killed").replace(store)
    engine = create_session_engine(session_url)
    with engine.begin() as conn:
        conn.execute(update(session_operation_fences_table).values(lease_expires_at=datetime(2000, 1, 1, tzinfo=UTC)))
    engine.dispose()
    with LandscapeDB.from_url(landscape_url, create_tables=False) as db:
        expire_leader_seat(db, str(runs[0].id))
    return runs


async def retained_path(app: FastAPI, run: RunRecord) -> Path:
    """The kept copy of the run's one input file."""
    execution_input = await app.state.session_service.get_run_execution_input(run.id)
    (retained,) = json.loads(execution_input.envelope_json)["retained_inputs"]
    return Path(retained["retained_path"])


async def ended(app: FastAPI, run: RunRecord) -> RunRecord:
    """The run once it has a final status."""

    async def look() -> RunRecord:
        current: RunRecord = await app.state.session_service.get_run(run.id)
        return current

    return await follow_run(app, str(run.id), look, lambda current: current.status not in {"pending", "running"}, poll_seconds=0.05)
