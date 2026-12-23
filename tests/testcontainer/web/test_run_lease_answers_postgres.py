"""PostgreSQL: a run's own lease statement whose connection ends before its answer, at its start and at its close.

The statement is the real one, sent by the application through its own registry
and worker pool. Another transaction holds the session's lease row, so the
statement is running when the server ends its backend: an idle backend would be
replaced at checkout and prove nothing. The row is given back right after, so the
store answers the next statement.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from psycopg import sql
from sqlalchemy import Engine, create_engine, select, text
from starlette.requests import Request
from tests.fixtures.identities import ensure_test_identity
from tests.testcontainer.web.test_external_deployment_postgres import _DatabasePair, _identifier
from tests.testcontainer.web.test_lease_repeat_postgres import _end_the_backend_that_waits
from tests.testcontainer.web.test_lease_upkeep_pool_postgres import _build_app, _prepare

from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.coordination.repository import SessionOperationConflictError
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import session_operation_fences_table

pytestmark = pytest.mark.testcontainer

_LEASE_SECONDS = 30
# Long enough for the test application to shut down in order.
_STOP_SECONDS = 60


@pytest.fixture
def databases(external_deployment_postgres_url: str) -> Iterator[_DatabasePair]:
    pair = _DatabasePair(
        postgres_url=external_deployment_postgres_url,
        session_database=_identifier("lease_answers_session"),
        landscape_database=_identifier("lease_answers_landscape"),
        runtime_role=_identifier("lease_answers_runtime"),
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


@pytest.mark.timeout(300, method="thread")
@pytest.mark.parametrize("statement", ["start", "close"])
def test_a_runs_lease_statement_whose_connection_ends_is_sent_again(
    databases: _DatabasePair, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, statement: str
) -> None:
    _prepare(databases, tmp_path, monkeypatch)
    owner = create_session_engine(databases.session_owner_url)
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        app = _build_app(databases, tmp_path)
        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        try:
            sessions = app.state.session_service
            registry = app.state.execution_lease_release_registry
            authority = sessions.session_operation_authority
            server = sessions.session_operation_owner_instance_id
            with app.state.session_engine.begin() as conn:
                ensure_test_identity(conn, identity_id="alice")
            session = authority.create_session_with_initial_fence(
                user_id="alice",
                title="Lease answers",
                auth_provider_type="local",
                owner_instance_id=server,
                lease_seconds=_LEASE_SECONDS,
            )
            session_id = UUID(str(session.id))

            async def start() -> SessionOperationLease:
                obligation = registry.admit(authority, session_id=session_id, owner_instance_id=server, lease_seconds=_LEASE_SECONDS)
                return await SessionOperationLease.acquire(
                    authority,
                    session_id=session_id,
                    operation_kind=SessionOperationKind.EXECUTE,
                    owner_instance_id=server,
                    lease_seconds=_LEASE_SECONDS,
                    # No renewal falls inside the test: the one statement alone meets the cut.
                    renew_interval_seconds=_LEASE_SECONDS / 2,
                    execution_obligation=obligation,
                )

            lease: SessionOperationLease | None = None
            if statement == "close":
                lease = await start()
            with owner.connect() as holder:
                holder_pid = holder.execute(text("SELECT pg_backend_pid()")).scalar_one()
                holder.execute(
                    select(session_operation_fences_table)
                    .where(session_operation_fences_table.c.session_id == str(session.id))
                    .with_for_update()
                )
                waiting: asyncio.Task[Any] = asyncio.create_task(start() if lease is None else lease.close())
                try:
                    await asyncio.to_thread(_end_the_backend_that_waits, owner, holder_pid)
                finally:
                    holder.rollback()
                await asyncio.wait({waiting}, timeout=_LEASE_SECONDS + 10)
            seen["answered"] = waiting.done()
            if not waiting.done():
                return
            seen["error"] = waiting.exception()
            for _ in range(5):
                await asyncio.sleep(0)
            seen["failures"] = list(registry._failures)
            seen["recovery_requested"] = app.state.process_recovery.instance_draining.is_set()
            if lease is None and seen["error"] is None:
                lease = waiting.result()
                await asyncio.wait_for(lease.close(), timeout=30)
            if lease is not None:
                seen["disposition"] = str(lease.disposition)
            registry.observe_ready()
            seen["entries_left"] = registry.has_pending_physical_owners()
            with owner.connect() as reader:
                seen["released"] = (
                    reader.execute(
                        select(session_operation_fences_table.c.released_at).where(
                            session_operation_fences_table.c.session_id == str(session.id)
                        )
                    ).scalar_one()
                    is not None
                )
        finally:
            stopping = asyncio.create_task(lifespan.__aexit__(None, None, None))
            await asyncio.wait({stopping}, timeout=_STOP_SECONDS)
            seen["stop_ended"] = stopping.done()
            if stopping.done():
                seen["stop_error"] = stopping.exception()

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(scenario())
    finally:
        owner.dispose()
        if seen.get("stop_ended"):
            # A shutdown that did not finish leaves pending tasks; such a loop is left as it is.
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()

    assert seen["answered"], "the lease statement never came back"
    assert seen["error"] is None, f"the {statement} raised after one statement without an answer: {seen['error']!r}"
    assert seen["failures"] == []
    assert not seen["recovery_requested"]
    assert seen["disposition"] == "released"
    assert seen["released"]
    assert not seen["entries_left"]
    assert seen["stop_ended"], f"the application's shutdown did not finish within {_STOP_SECONDS} s"
    assert seen["stop_error"] is None


def _end_every_backend_that_waits(owner: Engine, holder_pid: int, done: threading.Event) -> int:
    """Until ``done``: end each backend that ``holder_pid`` blocks. Returns how many were ended."""
    ended = 0
    with owner.connect().execution_options(isolation_level="AUTOCOMMIT") as admin:
        while not done.is_set():
            waiting = admin.execute(
                text("SELECT pid FROM pg_stat_activity WHERE state = 'active' AND :holder = ANY(pg_blocking_pids(pid))"),
                {"holder": holder_pid},
            ).scalars()
            for pid in waiting.all():
                admin.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
                ended += 1
            time.sleep(0.05)
    return ended


@pytest.mark.timeout(300, method="thread")
@pytest.mark.parametrize("how", ["no_answer", "ran_out"])
def test_a_close_that_releases_nothing_holds_that_session_only(
    databases: _DatabasePair, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The close releases nothing: no try of its release gets an answer, or the lease ran out before it.

    ``no_answer``: every try of the release loses its connection while a plain
    read of the store is served. ``ran_out``: nothing ran on the loop for longer
    than the lease, and the store says so to the release.

    The row stays this server's: on PostgreSQL only this server's end frees it,
    so the next start in that session is refused with the plain message, and a
    start in another session is served.
    """
    _prepare(databases, tmp_path, monkeypatch)
    owner = create_session_engine(databases.session_owner_url)
    lease_seconds = 6 if how == "no_answer" else 2
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        app = _build_app(databases, tmp_path)
        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        try:
            sessions = app.state.session_service
            registry = app.state.execution_lease_release_registry
            authority = sessions.session_operation_authority
            server = sessions.session_operation_owner_instance_id
            with app.state.session_engine.begin() as conn:
                ensure_test_identity(conn, identity_id="alice")

            def new_session() -> UUID:
                session = authority.create_session_with_initial_fence(
                    user_id="alice",
                    title="Lease answers",
                    auth_provider_type="local",
                    owner_instance_id=server,
                    lease_seconds=lease_seconds,
                )
                return UUID(str(session.id))

            async def start(session_id: UUID) -> SessionOperationLease:
                obligation = registry.admit(authority, session_id=session_id, owner_instance_id=server, lease_seconds=lease_seconds)
                return await SessionOperationLease.acquire(
                    authority,
                    session_id=session_id,
                    operation_kind=SessionOperationKind.EXECUTE,
                    owner_instance_id=server,
                    lease_seconds=lease_seconds,
                    # No renewal falls inside the test: only the release meets the cuts.
                    renew_interval_seconds=lease_seconds - 0.5,
                    execution_obligation=obligation,
                )

            session_id, other_session_id = new_session(), new_session()
            lease = await start(session_id)
            if how == "ran_out":
                # Nothing runs on the loop while the lease runs out, its renewal included.
                time.sleep(lease_seconds + 0.5)
                closing = asyncio.create_task(lease.close())
                await asyncio.wait({closing}, timeout=30)
                seen["cuts"] = 0
            else:
                done = threading.Event()
                with owner.connect() as holder:
                    holder_pid = holder.execute(text("SELECT pg_backend_pid()")).scalar_one()
                    holder.execute(
                        select(session_operation_fences_table)
                        .where(session_operation_fences_table.c.session_id == str(session_id))
                        .with_for_update()
                    )
                    cutting = asyncio.create_task(asyncio.to_thread(_end_every_backend_that_waits, owner, holder_pid, done))
                    closing = asyncio.create_task(lease.close())
                    try:
                        await asyncio.wait({closing}, timeout=lease_seconds + 30)
                    finally:
                        done.set()
                        seen["cuts"] = await cutting
                        holder.rollback()
            seen["answered"] = closing.done()
            if not closing.done():
                return
            seen["error"] = closing.exception()
            for _ in range(5):
                await asyncio.sleep(0)
            seen["failures"] = list(registry._failures)
            seen["recovery_requested"] = app.state.process_recovery.instance_draining.is_set()
            seen["disposition"] = str(lease.disposition)
            registry.observe_ready()
            seen["entries_left"] = registry.has_pending_physical_owners()
            if seen["error"] is not None or seen["recovery_requested"]:
                return
            with owner.connect() as reader:
                seen["released"] = (
                    reader.execute(
                        select(session_operation_fences_table.c.released_at).where(
                            session_operation_fences_table.c.session_id == str(session_id)
                        )
                    ).scalar_one()
                    is not None
                )
            # The row has run out by now, and it is still this server's.
            await asyncio.sleep(1.0)
            try:
                refused_lease = await start(session_id)
            except SessionOperationConflictError as conflict:
                handler = app.exception_handlers[SessionOperationConflictError]
                messages = []
                for named in (session_id, other_session_id):
                    request = Request(
                        {
                            "type": "http",
                            "method": "POST",
                            "path": f"/api/sessions/{named}/runs",
                            "headers": [],
                            "app": app,
                            "path_params": {"session_id": str(named)},
                        }
                    )
                    response = await handler(request, conflict)
                    messages.append((response.status_code, json.loads(response.body)["detail"]))
                seen["messages"] = messages
            else:
                seen["messages"] = "the next start in the given-up session was served"
                await refused_lease.close()
            other = await start(other_session_id)
            await asyncio.wait_for(other.close(), timeout=30)
            seen["other_disposition"] = str(other.disposition)
        finally:
            stopping = asyncio.create_task(lifespan.__aexit__(None, None, None))
            await asyncio.wait({stopping}, timeout=_STOP_SECONDS)
            seen["stop_ended"] = stopping.done()
            if stopping.done():
                seen["stop_error"] = stopping.exception()

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(scenario())
    finally:
        owner.dispose()
        if seen.get("stop_ended"):
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()

    assert seen["answered"], "the close never came back"
    if how == "no_answer":
        assert seen["cuts"] >= 2, "the release was not sent again after its first try"
    assert seen["error"] is None, f"the close raised: {seen['error']!r}"
    assert seen["failures"] == []
    assert not seen["recovery_requested"]
    assert seen["disposition"] == ("given_up" if how == "no_answer" else "lost")
    assert not seen["entries_left"]
    assert not seen["released"]
    assert seen["messages"] == [
        (409, "The last run in this session could not be closed. Work here is possible again after ELSPETH has been restarted."),
        (409, "Session operation is already active"),
    ]
    assert seen["other_disposition"] == "released"
    assert seen["stop_ended"], f"the application's shutdown did not finish within {_STOP_SECONDS} s"
    assert seen["stop_error"] is None
