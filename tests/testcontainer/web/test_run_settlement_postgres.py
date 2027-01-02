"""Recovery settlement against real PostgreSQL and real app process exits.

Only the test's own spawned children receive signals. Dead-owner fences,
membership and Landscape seats expire on their actual database deadlines.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import multiprocessing
import os
import platform
import shutil
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest
import structlog
from httpx import ASGITransport
from psycopg import sql
from sqlalchemy import Connection as DatabaseConnection
from sqlalchemy import create_engine, event, func, select, text, update
from tests.fixtures.identities import grant_test_pipeline_user
from tests.fixtures.process_watchdog import OwnedTestProcessWatchdog
from tests.helpers.composer_pg_http import pg_http_settings
from tests.helpers.progress_wait import wait_while_progressing
from tests.helpers.run_progress import landscape_work_counts
from tests.helpers.session_fences import seed_live_operation_context
from tests.helpers.web_sources import upload_source
from tests.testcontainer.web.test_external_deployment_postgres import _DatabasePair, _identifier
from tests.unit.web.blobs.test_service import _seed_active_run
from tests.unit.web.blobs.test_service_fencing import _insert_session
from tests.unit.web.execution.test_recovery_close_projected_run import CLOSE_CASES, run_close_case

import elspeth
from elspeth.core.config import RateLimitSettings
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_start_admission import RunStartAdmissionRepository
from elspeth.core.landscape.schema import (
    SOURCE_DELIVERS_NO_MORE_STATES,
    rows_table,
    run_coordination_events_table,
    run_coordination_table,
    run_sources_table,
    token_outcomes_table,
    token_work_items_table,
)
from elspeth.core.landscape.schema import runs_table as landscape_runs_table
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.engine.orchestrator.abandon import abandon_leaderless_run
from elspeth.web.app import create_app
from elspeth.web.auth.local import LocalAuthProvider
from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.coordination.contracts import RecoveryRequiredReason, SessionOperationKind
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.coordination.run_cancellation_authority import RepositoryRunCancellationAuthority
from elspeth.web.execution.recovery import RunRecoveryCoordinator
from elspeth.web.execution.settlement import NOTHING_WRITTEN, WRITTEN_AGAIN
from elspeth.web.schema_probe import SchemaState, init_landscape_schema, init_session_schema, probe_landscape_schema, probe_session_schema
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import (
    run_execution_inputs_table,
    runs_table,
    session_operation_fences_table,
    web_instances_table,
)
from elspeth.web.sessions.protocol import CompositionStateData
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry

pytestmark = pytest.mark.testcontainer

_PASSWORD = "settlement local test password"
# A single sink effect over about 12,000 rows currently fails on the evidence size cap; this test needs fewer rows to test settlement.
_ROWS = 5_000
_DEADLINE = 240.0
# A saga wait fails once the run's recorded work has not changed for _STALL_SECONDS, and otherwise keeps
# waiting up to _SAGA_CEILING_SECONDS. A fixed deadline cannot hold: the same quiet resume took 179.5 s and
# 238.4 s in two runs, and on a loaded host it took 358 s while the work kept moving.
_STALL_SECONDS = 120.0
_SAGA_CEILING_SECONDS = 900.0
# Each poll reads the run row twice (for the condition and for the snapshot) and nine work counts; a 120 s
# stall limit needs no finer sampling, and the polls must not add load to the host whose speed they measure.
_SAGA_POLL_SECONDS = 1.0
# A starting server looks at the runs again 85 s after its first pass; 15 s for the pass itself.
_NEXT_LOOK_SECONDS = 100.0
# The engine's default scheduler item lease (300 s) plus slack.
_ITEM_LEASE_DEADLINE = 360.0
_MID_READ_MESSAGE = "This run was interrupted while reading its input. Its output is missing or incomplete. Run it again."
_ENDED_IN_AUDIT_MESSAGE = "This run was interrupted and then ended, and it cannot be continued here; run it again."
_BUILD_CHANGED_MESSAGE = "ELSPETH was updated while this run was in progress, and the run cannot continue on the new version; run it again."
_PLUGINS_CHANGED_MESSAGE = (
    "The plugins or rules of this server are not the ones that this run began with, and the run cannot continue; run it again."
)
_CREDENTIALS_CHANGED_MESSAGE = (
    "The connections or credentials that are available to this run are not the same as when it began, and the run cannot "
    "continue; run it again."
)


@pytest.fixture
def databases(external_deployment_postgres_url: str) -> Iterator[_DatabasePair]:
    pair = _DatabasePair(
        postgres_url=external_deployment_postgres_url,
        session_database=_identifier("settlement_session"),
        landscape_database=_identifier("settlement_landscape"),
        runtime_role=_identifier("settlement_runtime"),
        runtime_password=uuid4().hex,
    )
    admin = create_engine(external_deployment_postgres_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            for database in (pair.session_database, pair.landscape_database):
                conn.exec_driver_sql(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)).as_string())
        sessions = create_session_engine(pair.session_owner_url)
        landscape = create_engine(pair.landscape_owner_url)
        try:
            init_session_schema(sessions)
            init_landscape_schema(landscape)
            assert probe_session_schema(sessions) is SchemaState.CURRENT
            assert probe_landscape_schema(landscape) is SchemaState.CURRENT
            pair.provision_runtime_role()
            for engine in (sessions, landscape):
                with engine.begin() as conn:
                    conn.exec_driver_sql(
                        sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {}")
                        .format(sql.Identifier(pair.runtime_role))
                        .as_string()
                    )
                    conn.exec_driver_sql(
                        sql.SQL("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {}")
                        .format(sql.Identifier(pair.runtime_role))
                        .as_string()
                    )
        finally:
            sessions.dispose()
            landscape.dispose()
        yield pair
    finally:
        with admin.connect() as conn:
            for database in (pair.session_database, pair.landscape_database):
                conn.exec_driver_sql(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)).as_string())
            if pair.role_created:
                conn.exec_driver_sql(sql.SQL("DROP ROLE {}").format(sql.Identifier(pair.runtime_role)).as_string())
        admin.dispose()


def _settings(session_url: str, landscape_url: str, data_dir: Path):
    return pg_http_settings(session_url, landscape_url, data_dir).model_copy(update={"plugin_allowlist": ()})


async def _login(app) -> str:
    provider = app.state.auth_provider
    assert isinstance(provider, LocalAuthProvider)
    token = await provider.login("settlement-user", _PASSWORD)
    assert isinstance(token, str)
    return token


async def _seed(app, data_dir: Path, *, sealed: bool) -> str:
    provider = app.state.auth_provider
    assert isinstance(provider, LocalAuthProvider)
    token = await _login(app)
    principal = await provider.authenticate(token)
    sessions = app.state.session_service
    session = await sessions.create_session(principal.user_id, "settlement run", "local")
    rows = "value\n" + "".join(f"row-{n}\n" for n in range(_ROWS))
    source = await upload_source(app.state.session_engine, data_dir, session.id, rows.encode())
    output = data_dir / "outputs" / str(session.id) / "output.csv"
    output.parent.mkdir(parents=True)
    schema = {"mode": "fixed", "fields": ["value: str"]}
    state = CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="primary",
            options={
                "path": source.storage_path,
                "blob_ref": str(source.id),
                "schema": schema,
                **({"snapshot_for_resume": True} if sealed else {}),
            },
            on_validation_failure="discard",
        ),
        nodes=(),
        edges=(),
        outputs=(OutputSpec(name="primary", plugin="csv", options={"path": str(output), "schema": schema}, on_write_failure="discard"),),
        metadata=PipelineMetadata(name="settlement", description="process recovery"),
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
    return str(session.id)


def _owner_process(session_url: str, landscape_url: str, data_dir: str, sealed: bool, hold_prepared: bool, pipe: Connection) -> None:
    async def run() -> None:
        stop = asyncio.Event()
        started = threading.Event()
        if hold_prepared:

            def hold_before_effects(self, binding, *, coordination_token) -> None:
                started.wait()
                pipe.send(("prepared", binding.run_id))
                threading.Event().wait()

            patch.object(RunStartAdmissionRepository, "mark_executing", hold_before_effects).start()
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
        app = create_app(settings=_settings(session_url, landscape_url, Path(data_dir)), process_watchdog_factory=OwnedTestProcessWatchdog)
        async with app.router.lifespan_context(app):
            provider = app.state.auth_provider
            assert isinstance(provider, LocalAuthProvider)
            provider.create_user("settlement-user", _PASSWORD, "Settlement User")
            token = await _login(app)
            principal = await provider.authenticate(token)
            with app.state.session_engine.begin() as conn:
                grant_test_pipeline_user(conn, identity_id=principal.user_id)
            session_id = await _seed(app, Path(data_dir), sealed=sealed)
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://settlement.test",
                headers={"authorization": f"Bearer {token}"},
            ) as client:
                response = await client.post(f"/api/sessions/{session_id}/execute")
                assert response.status_code == 202, response.text
                pipe.send(("started", (session_id, response.json()["run_id"])))
                started.set()
                while not stop.is_set():
                    if pipe.poll(0):
                        command, run_id = pipe.recv()
                        assert command == "cancel"
                        response = await client.post(f"/api/runs/{run_id}/cancel")
                        pipe.send(("cancelled", response.status_code))
                    await asyncio.sleep(0.05)
        pipe.send(("drained", None))

    try:
        asyncio.run(run())
    finally:
        pipe.close()


def _report_another_host() -> None:
    """This process reads the kernel and host name of another machine."""
    there = platform.uname()._replace(release="6.1.0-another-host", version="#1 another kernel build", node="another-host")
    platform.uname = lambda: there
    platform._platform_cache.clear()
    assert platform.release() == "6.1.0-another-host" and "6.1.0-another-host" in platform.platform()


def _successor_process(
    session_url: str, landscape_url: str, data_dir: str, another_host: bool, other_settings: dict[str, object], pipe: Connection
) -> None:
    if another_host:
        _report_another_host()

    async def run() -> None:
        stop = asyncio.Event()
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
        settings = _settings(session_url, landscape_url, Path(data_dir)).model_copy(update=other_settings)
        app = create_app(settings=settings, process_watchdog_factory=OwnedTestProcessWatchdog)
        async with app.router.lifespan_context(app):
            token = await _login(app)
            pipe.send(("serving", elspeth.__file__))
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://settlement.test",
                headers={"authorization": f"Bearer {token}"},
            ) as client:
                while not stop.is_set():
                    if pipe.poll(0):
                        command, value = pipe.recv()
                        if command == "get":
                            response = await client.get(f"/api/runs/{value}")
                        elif command == "cancel":
                            response = await client.post(f"/api/runs/{value}/cancel")
                        elif command == "execute":
                            response = await client.post(f"/api/sessions/{value}/execute")
                        elif command == "outputs":
                            response = await client.get(f"/api/runs/{value}/outputs")
                        elif command == "content":
                            content = await client.get(f"/api/runs/{value}/content")
                            pipe.send(("response", (content.status_code, {"size_bytes": len(content.content)})))
                            continue
                        else:
                            raise AssertionError(command)
                        pipe.send(("response", (response.status_code, response.json())))
                    await asyncio.sleep(0.05)
        pipe.send(("drained", None))

    try:
        asyncio.run(run())
    finally:
        pipe.close()


class _Harness:
    def __init__(self, databases: _DatabasePair, data_dir: Path):
        self.databases = databases
        self.data_dir = data_dir
        self.sessions = create_session_engine(databases.session_owner_url)
        self.landscape = create_engine(databases.landscape_owner_url)
        self.processes: list[BaseProcess] = []

    def close(self) -> None:
        for process in self.processes:
            if process.is_alive():
                process.kill()
                process.join(10)
        self.sessions.dispose()
        self.landscape.dispose()

    def spawn(
        self,
        target,
        *,
        sealed: bool = False,
        build: Path | None = None,
        hold_prepared: bool = False,
        another_host: bool = False,
        other_settings: dict[str, object] | None = None,
    ):
        parent, child = multiprocessing.get_context("spawn").Pipe()
        args = (self.databases.session_runtime_url, self.databases.landscape_runtime_url, str(self.data_dir))
        process = multiprocessing.get_context("spawn").Process(
            target=target,
            args=(*args, sealed, hold_prepared, child) if target is _owner_process else (*args, another_host, other_settings or {}, child),
        )
        saved_path = list(sys.path)
        if build is not None:
            sys.path.insert(0, str(build))
        try:
            process.start()
        finally:
            sys.path[:] = saved_path
        child.close()
        self.processes.append(process)
        return process, parent

    @staticmethod
    def receive(pipe: Connection, kind: str):
        assert pipe.poll(_DEADLINE), f"timed out waiting for {kind}"
        observed_kind, value = pipe.recv()
        assert observed_kind == kind, (observed_kind, value)
        return value

    @staticmethod
    def wait[T](predicate: Callable[[], T | None], *, deadline: float = _DEADLINE) -> T:
        end = time.monotonic() + deadline
        while time.monotonic() < end:
            value = predicate()
            if value:
                return value
            time.sleep(0.25)
        raise AssertionError("deadline waiting for recovery state")

    def stop(self, process: BaseProcess, pipe: Connection, *, hard: bool) -> None:
        assert process.pid is not None and process.is_alive()
        os.kill(process.pid, signal.SIGKILL if hard else signal.SIGTERM)
        process.join(_DEADLINE)
        assert not process.is_alive()
        assert process.exitcode == (-signal.SIGKILL if hard else 0)
        if not hard:
            self.receive(pipe, "drained")

    def run(self, run_id: str):
        with self.sessions.connect() as conn:
            return conn.execute(select(runs_table).where(runs_table.c.id == run_id)).one()

    def wait_for_saga(self, run_id: str, saga_state: str):
        """The run row once its saga reaches ``saga_state``.

        Fails once the run's recorded work stops changing for ``_STALL_SECONDS``, or at the ceiling,
        with the state it reached.
        """

        def reached():
            row = self.run(run_id)
            return row if row.saga_state == saga_state else None

        def describe() -> str:
            row = self.run(run_id)
            state = {
                "status": row.status,
                "saga_state": row.saga_state,
                "error": row.error,
                "cancellation_source": row.cancellation_source,
                "recovery_required_reason": row.recovery_required_reason,
                "landscape": self.landscape_view(run_id),
                "work": self.work_progress(run_id),
            }
            return f"waiting for saga {saga_state!r}; reached {state}"

        return wait_while_progressing(
            reached,
            lambda: self.work_progress(run_id),
            stall_seconds=_STALL_SECONDS,
            ceiling_seconds=_SAGA_CEILING_SECONDS,
            poll_seconds=_SAGA_POLL_SECONDS,
            describe=describe,
        )

    def work_progress(self, run_id: str) -> tuple[object, ...]:
        """The run's recorded work, as a comparable snapshot: the run row and its Landscape work counts.

        No liveness clock is included (see ``landscape_work_counts``): a live but stuck leader must still
        count as a stall.
        """
        row = self.run(run_id)
        with self.landscape.connect() as conn:
            return ((row.status, row.saga_state, row.owner_instance_id), *landscape_work_counts(conn, run_id))

    def landscape_view(self, run_id: str) -> dict[str, Any]:
        with self.landscape.connect() as conn:
            run = conn.execute(select(landscape_runs_table.c.status).where(landscape_runs_table.c.run_id == run_id)).one_or_none()
            rows = conn.execute(select(func.count()).select_from(rows_table).where(rows_table.c.run_id == run_id)).scalar_one()
            sources = conn.execute(select(run_sources_table.c.lifecycle_state).where(run_sources_table.c.run_id == run_id)).scalars().all()
            abandoned = conn.execute(
                select(func.count())
                .select_from(token_outcomes_table)
                .where(
                    token_outcomes_table.c.run_id == run_id,
                    token_outcomes_table.c.path == "abandoned",
                )
            ).scalar_one()
        return {
            "status": None if run is None else run.status,
            "rows": rows,
            "complete": bool(sources) and all(source in SOURCE_DELIVERS_NO_MORE_STATES for source in sources),
            "abandoned": abandoned,
        }

    def abandon_count(self, run_id: str) -> int:
        with self.landscape.connect() as conn:
            contexts = conn.execute(
                select(run_coordination_events_table.c.context_json).where(
                    run_coordination_events_table.c.run_id == run_id,
                    run_coordination_events_table.c.event_type == "leader_acquire",
                )
            ).scalars()
            return sum(json.loads(context)["entry_point"] == "abandon" for context in contexts)

    def item_leases_expired(self, run_id: str) -> bool:
        with self.landscape.connect() as conn:
            landscape_now = conn.exec_driver_sql("SELECT now()").scalar_one()
            items = conn.execute(
                select(token_work_items_table.c.status, token_work_items_table.c.lease_expires_at).where(
                    token_work_items_table.c.run_id == run_id
                )
            ).all()
        return not _item_lease_outstanding([(item.status, item.lease_expires_at) for item in items], landscape_now)

    def dead_owner_expired(self, session_id: str, owner_id: str, run_id: str) -> bool:
        with self.sessions.connect() as conn:
            now = conn.exec_driver_sql("SELECT now()").scalar_one()
            fence = conn.execute(
                select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == session_id)
            ).one()
            member = conn.execute(select(web_instances_table).where(web_instances_table.c.instance_id == owner_id)).one()
        with self.landscape.connect() as conn:
            landscape_now = conn.exec_driver_sql("SELECT now()").scalar_one()
            seat = conn.execute(select(run_coordination_table).where(run_coordination_table.c.run_id == run_id)).one()
        return (
            (fence.released_at is not None or fence.lease_expires_at < now)
            and member.lease_expires_at < now
            and (seat.leader_worker_id is None or seat.leader_heartbeat_expires_at < landscape_now)
        )

    def different_build(self) -> Path:
        source = Path(elspeth.__file__).parent
        build = self.data_dir / "build2"
        shutil.copytree(source, build / "elspeth", ignore=shutil.ignore_patterns("__pycache__", "node_modules"))
        original = source / "web" / "execution" / "recovery.py"
        copied = build / "elspeth" / "web" / "execution" / "recovery.py"
        assert hashlib.sha256(original.read_bytes()).digest() == hashlib.sha256(copied.read_bytes()).digest()
        with copied.open("a", encoding="utf-8") as handle:
            handle.write("# settlement test: comment-only implementation change\n")
        assert hashlib.sha256(original.read_bytes()).digest() != hashlib.sha256(copied.read_bytes()).digest()
        return build


@pytest.fixture
def harness(databases: _DatabasePair, tmp_path: Path) -> Iterator[_Harness]:
    for path in (tmp_path, tmp_path / "blobs", tmp_path / "outputs", tmp_path / "payloads"):
        path.mkdir(exist_ok=True, mode=0o700)
    fixture = _Harness(databases, tmp_path)
    try:
        yield fixture
    finally:
        fixture.close()


def _start_in_flight(harness: _Harness, *, sealed: bool, hard: bool) -> tuple[str, str]:
    owner, pipe = harness.spawn(_owner_process, sealed=sealed)
    session_id, run_id = harness.receive(pipe, "started")
    harness.wait(lambda: 0 < harness.landscape_view(run_id)["rows"] < _ROWS)
    before = harness.landscape_view(run_id)
    assert before["status"] == "running" and before["complete"] is sealed, before
    harness.stop(owner, pipe, hard=hard)
    if hard:
        owner_id = harness.run(run_id).owner_instance_id
        assert owner_id is not None
        harness.wait(lambda: harness.dead_owner_expired(session_id, owner_id, run_id))
    return session_id, run_id


def _start_prepared(harness: _Harness) -> tuple[str, str]:
    """A run whose owner is killed when the audit header exists and no effect has begun."""
    owner, pipe = harness.spawn(_owner_process, sealed=False, hold_prepared=True)
    session_id, run_id = harness.receive(pipe, "started")
    assert harness.receive(pipe, "prepared") == run_id
    assert harness.landscape_view(run_id)["rows"] == 0
    harness.stop(owner, pipe, hard=True)
    owner_id = harness.run(run_id).owner_instance_id
    assert owner_id is not None
    harness.wait(lambda: harness.dead_owner_expired(session_id, owner_id, run_id))
    return session_id, run_id


def _successor(harness: _Harness, *, changed: bool, another_host: bool = False, other_settings: dict[str, object] | None = None):
    build = harness.different_build() if changed else None
    process, pipe = harness.spawn(_successor_process, build=build, another_host=another_host, other_settings=other_settings)
    loaded = harness.receive(pipe, "serving")
    if build is not None:
        assert loaded.startswith(str(build)), loaded
    return process, pipe


def _request(harness: _Harness, pipe: Connection, command: str, value: str) -> tuple[int, dict[str, Any]]:
    pipe.send((command, value))
    status, body = harness.receive(pipe, "response")
    return int(status), dict(body)


def _told(harness: _Harness, message: str) -> str:
    """What the page says of a run that ended here, with what the output files really hold."""
    lines = [len(path.read_bytes().splitlines()) for path in (harness.data_dir / "outputs").rglob("output.csv")]
    return f"{message} {WRITTEN_AGAIN if any(count > 1 for count in lines) else NOTHING_WRITTEN}"


def _artifact_download_statuses(harness: _Harness, pipe: Connection, run_id: str) -> list[int]:
    """HTTP status of every artifact the Run outputs panel would offer for download."""
    status, body = _request(harness, pipe, "outputs", run_id)
    assert status == 200, body
    statuses = []
    for artifact in body["artifacts"]:
        if not artifact["downloadable"]:
            continue
        content_status, _ = _request(harness, pipe, "content", f"{run_id}/outputs/{artifact['artifact_id']}")
        statuses.append(content_status)
    return statuses


@pytest.mark.parametrize(
    ("sealed", "settlement", "reason", "message"),
    [
        (False, "stopped_by_system", "incomplete_source", _MID_READ_MESSAGE),
        (True, "stopped_by_system", "implementation_drift", _BUILD_CHANGED_MESSAGE),
    ],
)
def test_hard_kill_after_upgrade_settles_and_frees_slot(
    harness: _Harness, sealed: bool, settlement: str, reason: str, message: str
) -> None:
    session_id, run_id = _start_in_flight(harness, sealed=sealed, hard=True)
    _process, pipe = _successor(harness, changed=True)
    row = harness.wait_for_saga(run_id, "terminal")
    assert (row.status, row.cancellation_source, row.recovery_required_reason, row.error) == (
        "cancelled",
        "reconciler",
        reason,
        _told(harness, message),
    )
    assert harness.landscape_view(run_id)["status"] == "interrupted"
    if sealed:
        assert harness.landscape_view(run_id)["abandoned"] == 0
    status, body = _request(harness, pipe, "get", run_id)
    assert status == 200 and body["settlement"] == settlement and body["error"] == _told(harness, message)
    status, _ = _request(harness, pipe, "execute", session_id)
    assert status == 202


@pytest.mark.parametrize(
    ("other_settings", "message"),
    [
        pytest.param({"plugin_allowlist": ("transform:passthrough",)}, _PLUGINS_CHANGED_MESSAGE, id="plugins"),
        pytest.param(
            {"secret_key": "another-deployment-secret-key-with-more-than-32-bytes"}, _CREDENTIALS_CHANGED_MESSAGE, id="credentials"
        ),
    ],
)
def test_hard_kill_before_a_settings_change_settles_and_frees_slot(
    harness: _Harness, other_settings: dict[str, object], message: str
) -> None:
    session_id, run_id = _start_in_flight(harness, sealed=True, hard=True)
    _process, pipe = _successor(harness, changed=False, other_settings=other_settings)
    row = harness.wait_for_saga(run_id, "terminal")
    assert (row.status, row.cancellation_source, row.recovery_required_reason, row.error) == (
        "cancelled",
        "reconciler",
        "compatibility_mismatch",
        _told(harness, message),
    )
    assert harness.landscape_view(run_id)["status"] == "interrupted"
    status, body = _request(harness, pipe, "get", run_id)
    assert status == 200 and body["settlement"] == "stopped_by_system" and body["error"] == _told(harness, message)
    status, _ = _request(harness, pipe, "execute", session_id)
    assert status == 202


def _waiting_successor(*args) -> None:
    with patch.object(RunRecoveryCoordinator, "_observe", side_effect=RuntimeError()):
        _successor_process(*args)


def test_recovery_hold_is_local_and_cannot_prevent_a_peer_from_completing(harness: _Harness) -> None:
    _, run_id = _start_prepared(harness)
    first, pipe = harness.spawn(_waiting_successor)
    harness.receive(pipe, "serving")
    status, body = _request(harness, pipe, "get", run_id)
    assert status == 200 and body["hold"] == "waiting"
    assert harness.landscape_view(run_id)["rows"] == 0
    second, peer = _successor(harness, changed=False)
    assert harness.wait_for_saga(run_id, "terminal").status == "completed"
    for channel in (pipe, peer):
        status, body = _request(harness, channel, "get", run_id)
        assert status == 200 and body["status"] == "completed" and body["hold"] is None
    harness.stop(first, pipe, hard=False)
    harness.stop(second, peer, hard=False)


def test_prepared_admission_restarts_after_owner_kill(harness: _Harness) -> None:
    _session_id, run_id = _start_prepared(harness)
    _process, successor_pipe = _successor(harness, changed=False)
    row = harness.wait_for_saga(run_id, "terminal")
    assert row.status == "completed"
    assert row.cancellation_source is None
    status, body = _request(harness, successor_pipe, "get", run_id)
    assert status == 200 and body["settlement"] is None


def _leaderships(harness: _Harness, run_id: str) -> int:
    with harness.landscape.connect() as conn:
        return conn.execute(
            select(func.count())
            .select_from(run_coordination_events_table)
            .where(run_coordination_events_table.c.run_id == run_id, run_coordination_events_table.c.event_type == "leader_acquire")
        ).scalar_one()


def test_a_server_started_right_after_a_kill_takes_the_run_before_its_periodic_pass(harness: _Harness) -> None:
    """The dead server still counts as alive when the next one starts, so the pass at start-up leaves its run."""
    owner, pipe = harness.spawn(_owner_process, sealed=True)
    session_id, run_id = harness.receive(pipe, "started")
    harness.wait(lambda: harness.landscape_view(run_id)["complete"])
    harness.stop(owner, pipe, hard=True)
    _process, _pipe = _successor(harness, changed=False)
    serving = time.monotonic()
    owner_id = harness.run(run_id).owner_instance_id
    assert owner_id is not None and not harness.dead_owner_expired(session_id, owner_id, run_id)
    assert _leaderships(harness, run_id) == 1

    harness.wait(lambda: _leaderships(harness, run_id) == 2, deadline=_NEXT_LOOK_SECONDS)

    # The periodic pass comes 300 s after the start.
    assert time.monotonic() - serving < _NEXT_LOOK_SECONDS


def test_a_server_that_starts_beside_a_living_one_leaves_its_run(harness: _Harness) -> None:
    owner, pipe = harness.spawn(_owner_process, sealed=False, hold_prepared=True)
    _session_id, run_id = harness.receive(pipe, "started")
    assert harness.receive(pipe, "prepared") == run_id
    before = harness.run(run_id)
    process, _pipe = _successor(harness, changed=False)

    time.sleep(_NEXT_LOOK_SECONDS)

    after = harness.run(run_id)
    assert (after.status, after.owner_instance_id) == (before.status, before.owner_instance_id) == ("running", before.owner_instance_id)
    assert _leaderships(harness, run_id) == 1
    assert owner.is_alive() and process.is_alive()


@pytest.mark.parametrize(
    ("changed", "other_settings", "reason", "message"),
    [
        pytest.param(
            False, {"plugin_allowlist": ("transform:passthrough",)}, "compatibility_mismatch", _PLUGINS_CHANGED_MESSAGE, id="plugins"
        ),
        pytest.param(True, None, "implementation_drift", _BUILD_CHANGED_MESSAGE, id="upgrade"),
        pytest.param(
            False,
            {"execution_rate_limit": RateLimitSettings(default_requests_per_minute=7)},
            "compatibility_mismatch",
            "The rate limits for this run's external calls changed while it was in progress, and the run cannot continue under "
            "other limits; run it again.",
            id="rate-limits",
        ),
    ],
)
def test_prepared_admission_ends_after_a_change_and_frees_slot(
    harness: _Harness, changed: bool, other_settings: dict[str, object] | None, reason: str, message: str
) -> None:
    session_id, run_id = _start_prepared(harness)
    _process, pipe = _successor(harness, changed=changed, other_settings=other_settings)
    row = harness.wait_for_saga(run_id, "terminal")
    told = f"{message} {NOTHING_WRITTEN}"
    assert (row.status, row.cancellation_source, row.recovery_required_reason, row.error) == ("cancelled", "reconciler", reason, told)
    after = harness.landscape_view(run_id)
    assert (after["status"], after["rows"]) == ("interrupted", 0)
    status, body = _request(harness, pipe, "get", run_id)
    assert status == 200 and body["settlement"] == "stopped_by_system" and body["error"] == told
    status, _ = _request(harness, pipe, "execute", session_id)
    assert status == 202


@pytest.mark.parametrize("sealed", [True, False], ids=["sealed", "mid-read"])
def test_abandoned_run_after_upgrade_ends_with_the_neutral_message(harness: _Harness, sealed: bool) -> None:
    """A run already abandoned in Landscape (the operator's ``elspeth abandon``) ends with the neutral message after an upgrade, whether or not its input was sealed."""
    session_id, run_id = _start_in_flight(harness, sealed=sealed, hard=True)
    with LandscapeDB.from_url(harness.databases.landscape_runtime_url, create_tables=False) as db:
        # The killed writer may have claimed a payload without sealing it.
        binding = require_ready_payload_root(db, harness.data_dir / "payloads")
        abandon_leaderless_run(db, run_id, payload_binding=binding)
    assert harness.abandon_count(run_id) == 1
    assert harness.run(run_id).status == "running"
    _process, pipe = _successor(harness, changed=True)
    row = harness.wait_for_saga(run_id, "terminal")
    assert (row.status, row.cancellation_source, row.recovery_required_reason, row.error) == (
        "cancelled",
        "reconciler",
        "unknown",
        _told(harness, _ENDED_IN_AUDIT_MESSAGE),
    )
    assert harness.abandon_count(run_id) == 1
    status, body = _request(harness, pipe, "get", run_id)
    assert status == 200 and body["settlement"] == "stopped_by_system" and body["error"] == _told(harness, _ENDED_IN_AUDIT_MESSAGE)
    status, _ = _request(harness, pipe, "execute", session_id)
    assert status == 202


@pytest.mark.parametrize("changed", [False, True])
def test_drain_mid_read_settles_and_frees_slot(harness: _Harness, changed: bool) -> None:
    session_id, run_id = _start_in_flight(harness, sealed=False, hard=False)
    _process, pipe = _successor(harness, changed=changed)
    row = harness.wait_for_saga(run_id, "terminal")
    assert (row.status, row.error, row.cancellation_source, row.recovery_required_reason) == (
        "cancelled",
        _told(harness, _MID_READ_MESSAGE),
        "reconciler",
        "incomplete_source",
    )
    assert harness.landscape_view(run_id)["status"] == "interrupted"
    status, body = _request(harness, pipe, "get", run_id)
    assert status == 200 and body["settlement"] == "stopped_by_system" and body["error"] == _told(harness, _MID_READ_MESSAGE)
    status, _ = _request(harness, pipe, "execute", session_id)
    assert status == 202
    # The drained run's sink file stays downloadable after settlement (no output blob rows exist to finalize).
    assert _artifact_download_statuses(harness, pipe, run_id) == [200]


def test_hard_kill_same_build_mid_read_settles(harness: _Harness) -> None:
    session_id, run_id = _start_in_flight(harness, sealed=False, hard=True)
    _process, pipe = _successor(harness, changed=False)
    row = harness.wait_for_saga(run_id, "terminal")
    assert (row.status, row.cancellation_source, row.recovery_required_reason, row.error) == (
        "cancelled",
        "reconciler",
        "incomplete_source",
        _told(harness, _MID_READ_MESSAGE),
    )
    assert harness.landscape_view(run_id)["status"] == "interrupted"
    status, body = _request(harness, pipe, "get", run_id)
    assert status == 200 and body["settlement"] == "stopped_by_system" and body["error"] == _told(harness, _MID_READ_MESSAGE)
    status, _ = _request(harness, pipe, "execute", session_id)
    assert status == 202


@pytest.mark.parametrize("changed", [False, True])
def test_a_sealed_run_stopped_with_its_server_is_continued_or_says_why_not(harness: _Harness, changed: bool) -> None:
    session_id, run_id = _start_in_flight(harness, sealed=True, hard=False)
    assert harness.landscape_view(run_id)["status"] == "interrupted"
    assert harness.run(run_id).status == "running"
    _process, pipe = _successor(harness, changed=changed)
    row = harness.wait_for_saga(run_id, "terminal")
    status, body = _request(harness, pipe, "get", run_id)
    if changed:
        assert (row.status, row.error, row.cancellation_source) == ("cancelled", f"{_BUILD_CHANGED_MESSAGE} {WRITTEN_AGAIN}", "reconciler")
        assert status == 200 and body["settlement"] == "stopped_by_system"
    else:
        assert (row.status, row.rows_failed, row.error, row.cancellation_source) == ("completed", 0, None, None)
        (output,) = (harness.data_dir / "outputs").rglob("output.csv")
        written = output.read_text().splitlines()[1:]
        assert (len(written), len(set(written))) == (_ROWS, _ROWS)
        assert status == 200 and body["settlement"] is None
    status, _ = _request(harness, pipe, "execute", session_id)
    assert status == 202
    assert _artifact_download_statuses(harness, pipe, run_id) == [200]


def _item_lease_outstanding(items: list[tuple[str, datetime | None]], landscape_now: datetime) -> bool:
    """Whether any scheduler item is still under an unexpired lease at ``landscape_now``.

    A leased item with no expiry counts as outstanding, so the wait errs toward waiting.
    """
    return any(status == "leased" and (expires is None or expires >= landscape_now) for status, expires in items)


@pytest.mark.parametrize(
    ("items", "outstanding"),
    [
        # The stranded state measured in the resume repro: the dead worker's
        # lease runs past the resume's database time.
        pytest.param([("pending_sink", None), ("leased", datetime(2026, 11, 28, 14, 2, 45, tzinfo=UTC))], True, id="unexpired-lease-waits"),
        pytest.param([("pending_sink", None), ("leased", datetime(2026, 11, 28, 13, 58, 0, tzinfo=UTC))], False, id="expired-lease-ready"),
        pytest.param([("leased", None)], True, id="leased-without-expiry-waits"),
        pytest.param([("pending_sink", None), ("completed", None)], False, id="no-lease-ready"),
    ],
)
def test_item_lease_wait_separates_stranded_from_expired(items: list[tuple[str, datetime | None]], outstanding: bool) -> None:
    assert _item_lease_outstanding(items, datetime(2026, 11, 28, 13, 59, 6, tzinfo=UTC)) is outstanding


def test_hard_kill_same_build_sealed_run_resumes(harness: _Harness) -> None:
    """A same-build hard kill of a run whose sources are complete resumes; it is never settled.

    The successor runs on a host with another kernel and another name, as a
    replaced container does; the installation is the same.

    Resume does not yet reclaim an evicted worker's unexpired item lease
    (a resume inside that window fails the run), so this test waits the
    lease out before starting the successor; remove the wait when resume
    reclaims it.
    """
    session_id, run_id = _start_in_flight(harness, sealed=True, hard=True)
    harness.wait(lambda: harness.item_leases_expired(run_id), deadline=_ITEM_LEASE_DEADLINE)
    _process, pipe = _successor(harness, changed=False, another_host=True)
    row = harness.wait_for_saga(run_id, "terminal")
    assert (row.status, row.rows_failed) == ("completed", 0)
    status, body = _request(harness, pipe, "get", run_id)
    assert status == 200 and body["settlement"] is None
    status, _ = _request(harness, pipe, "execute", session_id)
    assert status == 202
    # The resumed run finishes and its one output artifact downloads.
    assert _artifact_download_statuses(harness, pipe, run_id) == [200]


def test_user_cancel_on_recovery_required_frees_slot(harness: _Harness) -> None:
    session_id, run_id = _start_in_flight(harness, sealed=True, hard=True)
    with harness.sessions.connect() as conn:
        envelope = conn.execute(
            select(run_execution_inputs_table.c.envelope).where(run_execution_inputs_table.c.run_id == run_id)
        ).scalar_one()
    retained = envelope["retained_inputs"]
    assert len(retained) == 1
    Path(retained[0]["retained_path"]).unlink()
    first, pipe = _successor(harness, changed=False)
    refused = harness.wait_for_saga(run_id, "recovery_required")
    assert refused.recovery_required_reason == "incomplete_source"
    status, _ = _request(harness, pipe, "cancel", run_id)
    assert status == 200
    harness.stop(first, pipe, hard=False)
    _second, second_pipe = _successor(harness, changed=True)
    row = harness.wait_for_saga(run_id, "terminal")
    assert (row.status, row.cancellation_source) == ("cancelled", "user")
    status, body = _request(harness, second_pipe, "get", run_id)
    assert status == 200 and body["settlement"] is None
    status, _ = _request(harness, second_pipe, "execute", session_id)
    assert status == 202


def test_user_cancel_then_drain_keeps_user_authority(harness: _Harness) -> None:
    owner, pipe = harness.spawn(_owner_process, sealed=False)
    session_id, run_id = harness.receive(pipe, "started")
    harness.wait(lambda: 0 < harness.landscape_view(run_id)["rows"] < _ROWS)
    pipe.send(("cancel", run_id))
    assert harness.receive(pipe, "cancelled") == 200
    harness.stop(owner, pipe, hard=False)
    _successor_process, successor_pipe = _successor(harness, changed=False)
    row = harness.wait_for_saga(run_id, "terminal")
    assert (row.status, row.cancellation_source, row.error) == ("cancelled", "user", None)
    status, body = _request(harness, successor_pipe, "get", run_id)
    assert status == 200 and body["settlement"] is None
    status, _ = _request(harness, successor_pipe, "execute", session_id)
    assert status == 202
    assert _artifact_download_statuses(harness, successor_pipe, run_id) == [200]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "prior_error", "terminal_minutes", "finalize_fails", "rebind_ok", "expected_saga", "expected_error", "events", "log_event"),
    [case for case in CLOSE_CASES if case.id in {"young-failure-retried", "old-failure-closed", "unrepairable-old"}],
)
async def test_close_retry_age_bound_on_postgres(
    databases: _DatabasePair,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    prior_error: str | None,
    terminal_minutes: int,
    finalize_fails: bool,
    rebind_ok: bool,
    expected_saga: str,
    expected_error: str | None,
    events: int,
    log_event: str | None,
) -> None:
    # PostgreSQL returns runs.finished_at as timestamptz; the age arithmetic
    # must hold on this backend as well as on SQLite.
    engine = create_session_engine(databases.session_owner_url)
    try:
        await run_close_case(
            engine,
            databases.landscape_owner_url,
            monkeypatch,
            status,
            prior_error,
            terminal_minutes,
            finalize_fails,
            rebind_ok,
            expected_saga,
            expected_error,
            events,
            log_event,
        )
    finally:
        engine.dispose()


class _CancelRolledBack(Exception):
    """Raised at the parked cancel's commit so its transaction rolls back."""


@pytest.mark.parametrize("cancel_commits", [False, True], ids=["cancel-rolls-back", "cancel-commits"])
def test_recovery_required_write_yields_to_a_cancel_committed_while_it_waits(databases: _DatabasePair, cancel_commits: bool) -> None:
    # The real cancel writer holds the session lock at its commit; the guarded
    # recovery-required write queues behind it on PostgreSQL. A cancel that
    # commits wins: the write returns False and changes nothing. The control
    # parks the same cancel and rolls it back, so the same queued write lands.
    engine = create_session_engine(databases.session_owner_url)
    cancel_engine = create_session_engine(databases.session_owner_url)
    parked = threading.Event()
    release = threading.Event()
    holder_pid: list[int] = []

    def park_at_commit(conn: DatabaseConnection) -> None:
        holder_pid.append(int(conn.connection.dbapi_connection.info.backend_pid))
        parked.set()
        if not release.wait(_DEADLINE):
            raise AssertionError("the parked cancel was never released")
        if not cancel_commits:
            raise _CancelRolledBack

    event.listen(cancel_engine, "commit", park_at_commit)
    try:
        sessions = SessionServiceImpl(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
        session_id = _insert_session(engine)
        compose = seed_live_operation_context(engine, session_id, operation_kind=SessionOperationKind.COMPOSE)
        run_id = UUID(
            asyncio.run(
                _seed_active_run(
                    engine,
                    session_id,
                    session_operation_context=compose,
                    status="running",
                    source={"plugin": "csv", "on_success": "rows", "options": {"path": "input.csv"}, "on_validation_failure": "discard"},
                )
            )
        )
        # A resumed run: running, with no start-permit row, so the cancel takes
        # its cancel_pending branch exactly as it does after an issued permit.
        with engine.begin() as conn:
            conn.execute(update(runs_table).where(runs_table.c.id == str(run_id)).values(saga_state="running"))
        execute = seed_live_operation_context(engine, session_id, operation_kind=SessionOperationKind.EXECUTE)

        def guarded_write() -> bool:
            return sessions.session_operation_authority.mutate(
                execute,
                lambda tx: tx.runs.mark_recovery_required_unless_cancelled(run_id=run_id, reason=RecoveryRequiredReason.INCOMPLETE_SOURCE),
            )

        def run_row() -> Any:
            with engine.connect() as conn:
                return conn.execute(
                    select(
                        runs_table.c.status,
                        runs_table.c.saga_state,
                        runs_table.c.recovery_required_reason,
                        runs_table.c.cancellation_source,
                        runs_table.c.cancel_requested_at,
                    ).where(runs_table.c.id == str(run_id))
                ).one()

        seeded = run_row()
        assert (seeded.status, seeded.saga_state, seeded.cancel_requested_at) == ("running", "running", None)
        waiting_on_holder = text(
            "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND CAST(:blocker AS integer) = ANY(pg_blocking_pids(pid))"
        )
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                cancel = pool.submit(
                    RepositoryRunCancellationAuthority(cancel_engine).request,
                    run_id,
                    session_id=session_id,
                    user_id="test-user",
                    auth_provider_type="local",
                )
                assert parked.wait(_DEADLINE), "the cancel never reached its commit"
                write = pool.submit(guarded_write)
                deadline = time.monotonic() + _DEADLINE
                while True:
                    assert not write.done(), f"the write finished while the cancel held the session lock: {write.exception()!r}"
                    with engine.connect() as observer:
                        if observer.execute(waiting_on_holder, {"blocker": holder_pid[0]}).scalar_one() >= 1:
                            break
                    assert time.monotonic() < deadline, "the write never queued behind the parked cancel"
                    time.sleep(0.05)
                # Both are in flight and nothing is durable yet.
                assert run_row().cancel_requested_at is None
            finally:
                release.set()
            if cancel_commits:
                assert cancel.result(timeout=_DEADLINE).cancellation_source == "user"
            else:
                with pytest.raises(_CancelRolledBack):
                    cancel.result(timeout=_DEADLINE)
            written = write.result(timeout=_DEADLINE)

        row = run_row()
        if cancel_commits:
            assert written is False
            assert (row.status, row.saga_state, row.recovery_required_reason, row.cancellation_source) == (
                "running",
                "cancel_pending",
                None,
                "user",
            )
            assert row.cancel_requested_at is not None
        else:
            assert written is True
            assert (row.status, row.saga_state, row.recovery_required_reason, row.cancellation_source, row.cancel_requested_at) == (
                "running",
                "recovery_required",
                "incomplete_source",
                None,
                None,
            )
    finally:
        event.remove(cancel_engine, "commit", park_at_commit)
        cancel_engine.dispose()
        engine.dispose()
