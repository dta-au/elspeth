"""PostgreSQL: the recovery sweep of composer turns and turns whose session's lease record is damaged.

The server is built by ``create_app`` and comes up twice under one instance
id. In its first life five turns start under their sessions' leases, and it
stops as a process that never came to end them. Two of the lease rows then get
a time the driver cannot hand over, the only damaged form a PostgreSQL column
takes. The second life has to start: its first sweep leaves those two turns and
settles a third whose lease ran out. While it serves, a fourth lease row is
damaged and a fifth runs out, and a later sweep leaves the one and settles the
other.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from psycopg import sql
from sqlalchemy import Engine, create_engine
from structlog.testing import capture_logs
from tests.fixtures.identities import ensure_test_identity
from tests.fixtures.process_watchdog import OwnedTestProcessWatchdog
from tests.helpers.composer_pg_http import pg_http_settings
from tests.testcontainer.web.test_external_deployment_postgres import _DatabasePair, _identifier
from tests.testcontainer.web.test_lease_upkeep_pool_postgres import _prepare

from elspeth.web.app import create_app
from elspeth.web.sessions.composer_operations import ComposerOperationRecord, composer_operation_request_hash
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.schemas import SendMessageRequest

pytestmark = pytest.mark.testcontainer

_INSTANCE_ID = "web-composer-sweep"
# Long enough for the test application to shut down in order.
_STOP_SECONDS = 60
_RAN_OUT = "lease_expires_at = clock_timestamp() - interval '1 hour'"
_A_TIME_THE_DRIVER_CANNOT_READ = "lease_expires_at = '-infinity'"


@pytest.fixture
def databases(external_deployment_postgres_url: str) -> Iterator[_DatabasePair]:
    pair = _DatabasePair(
        postgres_url=external_deployment_postgres_url,
        session_database=_identifier("composer_sweep_session"),
        landscape_database=_identifier("composer_sweep_landscape"),
        runtime_role=_identifier("composer_sweep_runtime"),
        runtime_password=uuid4().hex,
    )
    admin = create_engine(external_deployment_postgres_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as connection:
            for name in (pair.session_database, pair.landscape_database):
                connection.exec_driver_sql(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)).as_string())
        yield pair
    finally:
        with admin.connect() as connection:
            for name in (pair.session_database, pair.landscape_database):
                connection.exec_driver_sql(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)).as_string())
            if pair.role_created:
                connection.exec_driver_sql(sql.SQL("DROP ROLE {}").format(sql.Identifier(pair.runtime_role)).as_string())
        admin.dispose()


def _store_in_the_lease_row(owner: Engine, turn: ComposerOperationRecord, values: str) -> None:
    with owner.begin() as writer:
        writer.exec_driver_sql(f"UPDATE session_operation_fences SET {values} WHERE session_id = %s", (str(turn.session_id),))


def _lease_time_as_stored(owner: Engine, turn: ComposerOperationRecord) -> str:
    with owner.connect() as reader:
        return reader.exec_driver_sql(
            "SELECT lease_expires_at::text FROM session_operation_fences WHERE session_id = %s", (str(turn.session_id),)
        ).scalar_one()


def _status(owner: Engine, turn: ComposerOperationRecord) -> str:
    with owner.connect() as reader:
        return reader.exec_driver_sql(
            "SELECT status FROM composer_async_operations WHERE session_id = %s AND operation_id = %s",
            (str(turn.session_id), turn.operation_id),
        ).scalar_one()


async def _until(predicate: Any, *, seconds: float) -> bool:
    deadline = asyncio.get_running_loop().time() + seconds
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return bool(predicate())


@pytest.mark.timeout(300, method="thread")
def test_a_server_starts_and_sweeps_on_past_turns_whose_sessions_lease_record_is_damaged(
    databases: _DatabasePair, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare(databases, tmp_path, monkeypatch)
    owner = create_session_engine(databases.session_owner_url)
    seen: dict[str, Any] = {}
    turns: list[ComposerOperationRecord] = []

    def application() -> Any:
        settings = pg_http_settings(databases.session_runtime_url, databases.landscape_runtime_url, tmp_path)
        return create_app(
            settings=settings.model_copy(update={"instance_id": _INSTANCE_ID}), process_watchdog_factory=OwnedTestProcessWatchdog
        )

    async def stop(lifespan: Any, name: str) -> None:
        stopping = asyncio.create_task(lifespan.__aexit__(None, None, None))
        await asyncio.wait({stopping}, timeout=_STOP_SECONDS)
        seen[f"{name}: stop ended"] = stopping.done()
        if stopping.done():
            seen[f"{name}: stop error"] = stopping.exception()

    async def first_life() -> None:
        app = application()
        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        try:
            sessions = app.state.session_service
            server = sessions.session_operation_owner_instance_id
            jobs = app.state.composer_async_operation_authority
            with app.state.session_engine.begin() as conn:
                ensure_test_identity(conn, identity_id="alice")

            async def claims_nothing() -> int:
                # The turns of this life are started below, by hand, and never run.
                return 0

            monkeypatch.setattr(app.state.composer_async_worker, "_claim_once", claims_nothing)
            for _ in range(5):
                session = await sessions.create_session("alice", "Swept turn", "local")
                request = SendMessageRequest(operation_id=str(uuid4()), content="Answer plainly", state_id=None)
                record, fresh = jobs.admit(
                    quota=app.state.rate_limiter.composer_admission,
                    session_id=session.id,
                    operation_id=request.operation_id,
                    kind="compose_message",
                    request_hash=composer_operation_request_hash(session_id=session.id, kind="compose_message", request=request),
                    actor_user_id="alice",
                    request_id="accepted-request",
                    base_state_id=None,
                    request_json=request.model_dump_json(),
                    deadline_seconds=85.0,
                    max_nonterminal=64,
                    auth_provider_type="local",
                )
                assert fresh
                (claim,) = jobs.claim_next(limit=1)
                assert (claim.session_id, claim.operation_id) == (record.session_id, record.operation_id)
                sessions.session_operation_authority.start_composer_async_operation(
                    claim, owner_instance_id=server, lease_seconds=600, auth_provider_type="local"
                )
                turns.append(record)
        finally:
            await stop(lifespan, "first life")

    async def second_life() -> None:
        damaged_later, runs_out_later = turns[3], turns[4]
        app = application()
        lifespan = app.router.lifespan_context(app)
        try:
            await lifespan.__aenter__()
        except Exception as error:
            seen["the start"] = type(error).__name__
            raise
        seen["the start"] = "came up"
        try:
            worker = app.state.composer_async_worker
            watchdog = app.state.process_recovery.watchdog
            seen["after the start"] = [_status(owner, turn) for turn in turns]
            _store_in_the_lease_row(owner, damaged_later, _A_TIME_THE_DRIVER_CANNOT_READ)
            _store_in_the_lease_row(owner, runs_out_later, _RAN_OUT)
            worker._wake.set()
            seen["a later sweep settled the turn that ran out"] = await _until(
                lambda: _status(owner, runs_out_later) == "failed" or worker._loop_task.done(), seconds=30
            )
            seen["the sweep goes on"] = not worker._loop_task.done()
            seen["a stop was asked for"] = [list(watchdog.reasons), list(watchdog.signals)]
            seen["in the end"] = [_status(owner, turn) for turn in turns]
        finally:
            await stop(lifespan, "second life")

    asyncio.run(first_life())
    assert seen == {"first life: stop ended": True, "first life: stop error": None}, seen
    damaged = [turns[0], turns[1], turns[3]]
    for turn in turns[:2]:
        _store_in_the_lease_row(owner, turn, _A_TIME_THE_DRIVER_CANNOT_READ)
    _store_in_the_lease_row(owner, turns[2], _RAN_OUT)
    try:
        with capture_logs() as logs:
            asyncio.run(second_life())
        set_aside = sorted(
            (entry["log_level"], entry["session_id"], entry["operation_id"], entry["exc_class"])
            for entry in logs
            if entry["event"] == "composer_operation.stored_row_set_aside"
        )
        assert seen == {
            "first life: stop ended": True,
            "first life: stop error": None,
            "the start": "came up",
            "after the start": ["running", "running", "failed", "running", "running"],
            "a later sweep settled the turn that ran out": True,
            "the sweep goes on": True,
            "a stop was asked for": [[], []],
            "in the end": ["running", "running", "failed", "running", "failed"],
            "second life: stop ended": True,
            "second life: stop error": None,
        }, seen
        assert set_aside == sorted(
            ("error", str(turn.session_id), turn.operation_id, "SessionOperationRecordDamagedError") for turn in damaged
        )
        assert [_lease_time_as_stored(owner, turn) for turn in damaged] == ["-infinity"] * 3
    finally:
        owner.dispose()
