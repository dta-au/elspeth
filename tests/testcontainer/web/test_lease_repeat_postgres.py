"""PostgreSQL: a connection that is cut during a running pipeline's lease check does not end the run's lease.

The check is the real one, on the application's own session pool. Another
transaction holds the fence row, so the check's statement is running when the
server ends its backend: an idle backend would be replaced at checkout and
prove nothing.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import structlog
from psycopg import sql
from sqlalchemy import Engine, create_engine, select, text
from sqlalchemy.exc import OperationalError
from tests.fixtures.identities import ensure_test_identity
from tests.testcontainer.web.test_external_deployment_postgres import _DatabasePair, _identifier
from tests.testcontainer.web.test_lease_upkeep_pool_postgres import _build_app, _prepare

from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import session_operation_fences_table

pytestmark = pytest.mark.testcontainer

_LEASE_SECONDS = 30


@pytest.fixture
def databases(external_deployment_postgres_url: str) -> Iterator[_DatabasePair]:
    pair = _DatabasePair(
        postgres_url=external_deployment_postgres_url,
        session_database=_identifier("lease_repeat_session"),
        landscape_database=_identifier("lease_repeat_landscape"),
        runtime_role=_identifier("lease_repeat_runtime"),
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


def _end_the_backend_that_waits(owner: Engine, holder_pid: int) -> int:
    """End the one backend blocked by ``holder_pid``; return its pid."""
    deadline = time.monotonic() + 20
    with owner.connect().execution_options(isolation_level="AUTOCOMMIT") as admin:
        while time.monotonic() < deadline:
            waiting = admin.execute(
                text("SELECT pid FROM pg_stat_activity WHERE state = 'active' AND :holder = ANY(pg_blocking_pids(pid))"),
                {"holder": holder_pid},
            ).scalars()
            for pid in waiting:
                assert admin.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid}).scalar_one() is True
                return int(pid)
            time.sleep(0.02)
    raise AssertionError("no lease check was waiting for the held fence row")


@pytest.mark.timeout(240, method="thread")
@pytest.mark.parametrize("waits_out_the_store", [True, False], ids=["running pipeline", "plain guard"])
def test_one_cut_connection_during_the_check(
    databases: _DatabasePair, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, waits_out_the_store: bool
) -> None:
    """The control is the plain guard, which start, cancel and recovery use: it reports the cut at once."""
    _prepare(databases, tmp_path, monkeypatch)
    owner = create_session_engine(databases.session_owner_url)
    outcome: list[BaseException | None] = []

    async def scenario() -> None:
        app = _build_app(databases, tmp_path)
        async with app.router.lifespan_context(app):
            sessions = app.state.session_service
            with app.state.session_engine.begin() as conn:
                ensure_test_identity(conn, identity_id="alice")
            session = sessions.session_operation_authority.create_session_with_initial_fence(
                user_id="alice",
                title="Lease repeat",
                auth_provider_type="local",
                owner_instance_id=sessions.session_operation_owner_instance_id,
                lease_seconds=_LEASE_SECONDS,
            )
            lease = await SessionOperationLease.acquire(
                sessions.session_operation_authority,
                session_id=UUID(str(session.id)),
                operation_kind=SessionOperationKind.COMPOSE,
                owner_instance_id=sessions.session_operation_owner_instance_id,
                lease_seconds=_LEASE_SECONDS,
                # No renewal falls inside the test: the check alone meets the cut.
                renew_interval_seconds=_LEASE_SECONDS / 2,
            )
            guard = lease.guard_running_pipeline if waits_out_the_store else lease.guard_external_effect

            def check() -> None:
                try:
                    guard()
                except BaseException as error:
                    outcome.append(error)
                else:
                    outcome.append(None)

            with owner.connect() as holder:
                holder_pid = holder.execute(text("SELECT pg_backend_pid()")).scalar_one()
                holder.execute(
                    select(session_operation_fences_table)
                    .where(session_operation_fences_table.c.session_id == str(session.id))
                    .with_for_update()
                )
                checking = asyncio.create_task(asyncio.to_thread(check))
                try:
                    await asyncio.to_thread(_end_the_backend_that_waits, owner, holder_pid)
                finally:
                    holder.rollback()
                await asyncio.wait_for(checking, 40)
            lease.raise_if_lost()
            await asyncio.wait_for(lease.close(), timeout=30)
            assert str(lease.disposition) == "released"

    try:
        with structlog.testing.capture_logs() as logs:
            asyncio.run(scenario())
    finally:
        owner.dispose()
    repeats = [entry["exc_class"] for entry in logs if entry["event"] == "session_operation_statement_unanswered"]
    if waits_out_the_store:
        assert outcome == [None]
        assert repeats == ["OperationalError"]
    else:
        assert [type(error) for error in outcome] == [OperationalError]
        assert repeats == []
