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
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from psycopg import sql
from sqlalchemy import Engine, create_engine, make_url, select, text, update
from sqlalchemy.exc import DBAPIError, OperationalError
from starlette.requests import Request
from structlog.testing import capture_logs
from tests.fixtures.identities import ensure_test_identity
from tests.fixtures.process_watchdog import OwnedTestProcessWatchdog
from tests.helpers.composer_pg_http import pg_http_settings
from tests.helpers.tcp_relay import TcpRelay
from tests.testcontainer.web.test_external_deployment_postgres import _DatabasePair, _identifier
from tests.testcontainer.web.test_global_run_recovery_postgres import _create_running_run
from tests.testcontainer.web.test_lease_repeat_postgres import _end_the_backend_that_waits
from tests.testcontainer.web.test_lease_upkeep_pool_postgres import _build_app, _prepare

from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.app import create_app
from elspeth.web.coordination.lifecycle import SessionOperationLease, store_gave_no_answer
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
@pytest.mark.parametrize("how", ["no_answer", "refused", "ran_out"])
def test_a_close_that_releases_nothing_holds_that_session_only_until_the_next_recovery_pass(
    databases: _DatabasePair, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The close releases nothing: no try of its release gets an answer, the store refuses it, or the lease ran out before it.

    ``no_answer``: every try of the release loses its connection while a plain
    read of the store is served. ``refused``: the store answers the release of
    this one row with a constraint error. ``ran_out``: nothing ran on the loop
    for longer than the lease, and the store says so to the release.

    The row stays this server's, and on PostgreSQL nothing may take over a row
    of a server that lives: the next start in that session is refused, and the
    answer says that the run is being recovered. A start in another session is
    served. The server's next recovery pass releases the row, exactly that one,
    and the next start in the session is served without a restart.
    """
    _prepare(databases, tmp_path, monkeypatch)
    owner = create_session_engine(databases.session_owner_url)
    lease_seconds = 6 if how == "no_answer" else 2
    refusing = how == "refused"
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
            elif refusing:
                await asyncio.to_thread(_refuse_the_release_of, owner, session_id)
                try:
                    closing = asyncio.create_task(lease.close())
                    await asyncio.wait({closing}, timeout=30)
                finally:
                    await asyncio.to_thread(_refuse_no_release, owner)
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
            # Once the row has run out, it is still this server's.
            await asyncio.sleep(1.0)
            await _until_the_row_has_run_out(owner, session_id)
            left = _lease_row(owner, session_id)
            seen["message"] = await _what_a_start_is_told(app, start, session_id)
            other = await start(other_session_id)
            await asyncio.wait_for(other.close(), timeout=30)
            seen["other_disposition"] = str(other.disposition)
            seen["freed_after"] = await _until_a_recovery_pass_has_released(app, owner, session_id)
            freed = _lease_row(owner, session_id)
            seen["the_row_released_is_the_one_left"] = {**freed, "released_at": None} == left
            again = await start(session_id)
            await asyncio.wait_for(again.close(), timeout=30)
            seen["next_start"] = str(again.disposition)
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
    assert seen["disposition"] == ("lost" if how == "ran_out" else "given_up")
    assert not seen["entries_left"]
    assert not seen["released"]
    assert seen["message"] == (409, "The last run in this session was interrupted and is being recovered. Try again shortly.")
    assert seen["other_disposition"] == "released"
    assert seen["freed_after"] is not None, "no recovery pass released the row"
    assert seen["the_row_released_is_the_one_left"]
    assert seen["next_start"] == "released"
    assert seen["stop_ended"], f"the application's shutdown did not finish within {_STOP_SECONDS} s"
    assert seen["stop_error"] is None


_PINNED_INSTANCE_ID = "web-lease-answers"


def _leaves(error: BaseException) -> list[BaseException]:
    if isinstance(error, BaseExceptionGroup):
        return [leaf for inner in error.exceptions for leaf in _leaves(inner)]
    return [error]


@pytest.mark.timeout(400, method="thread")
def test_a_release_the_store_still_refuses_when_the_recovery_pass_comes_holds_that_session_only(
    databases: _DatabasePair, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store answers the release of one session's ended run lease with a constraint error, and goes on doing so.

    That is this one session's damage. The server's own recovery pass leaves
    the row and says so once; it releases the other ended run leases, comes to
    the run that waits for it, and the server stays up. The session's user is
    told that the record is damaged, every other session is served, and a
    server that starts again under the same instance id comes up.
    """
    _prepare(databases, tmp_path, monkeypatch)
    owner = create_session_engine(databases.session_owner_url)
    seen: dict[str, Any] = {}

    def application() -> Any:
        settings = pg_http_settings(databases.session_runtime_url, databases.landscape_runtime_url, tmp_path)
        return create_app(
            settings=settings.model_copy(update={"instance_id": _PINNED_INSTANCE_ID}), process_watchdog_factory=OwnedTestProcessWatchdog
        )

    def ran_out(session_id: UUID) -> None:
        with owner.begin() as writer:
            writer.execute(
                update(session_operation_fences_table)
                .where(session_operation_fences_table.c.session_id == str(session_id))
                .values(lease_expires_at=datetime.now(UTC) - timedelta(hours=1))
            )

    def released(session_id: UUID) -> bool:
        return _lease_row(owner, session_id)["released_at"] is not None

    async def stop(lifespan: Any, name: str) -> None:
        stopping = asyncio.create_task(lifespan.__aexit__(None, None, None))
        await asyncio.wait({stopping}, timeout=_STOP_SECONDS)
        seen[f"{name}: stop ended"] = stopping.done()
        if stopping.done():
            seen[f"{name}: stop error"] = stopping.exception()

    async def scenario() -> None:
        app = application()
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
                    lease_seconds=_LEASE_SECONDS,
                )
                return UUID(str(session.id))

            async def start(session_id: UUID) -> SessionOperationLease:
                obligation = registry.admit(authority, session_id=session_id, owner_instance_id=server, lease_seconds=_LEASE_SECONDS)
                return await SessionOperationLease.acquire(
                    authority,
                    session_id=session_id,
                    operation_kind=SessionOperationKind.EXECUTE,
                    owner_instance_id=server,
                    lease_seconds=_LEASE_SECONDS,
                    execution_obligation=obligation,
                )

            def ended_run_lease(session_id: UUID) -> None:
                """An unreleased run lease of this server that ran out, and that nothing in this process holds."""
                context = authority.acquire(
                    session_id=session_id,
                    operation_kind=SessionOperationKind.EXECUTE,
                    owner_instance_id=server,
                    lease_seconds=_LEASE_SECONDS,
                )
                assert context.fence.session_id == str(session_id)
                ran_out(session_id)

            refused, others, untouched = new_session(), [new_session() for _ in range(3)], new_session()
            for session_id in (refused, *others):
                await asyncio.to_thread(ended_run_lease, session_id)
            # A run that waits for a recovery pass, behind an ended lease of its own.
            waiting, _context = await _create_running_run(sessions, owner)
            await asyncio.to_thread(ran_out, waiting.session_id)
            waiting_left = _lease_row(owner, waiting.session_id)
            await asyncio.to_thread(_refuse_the_release_of, owner, refused)
            seen["told before the pass"] = await _what_a_start_is_told(app, start, refused)

            with capture_logs() as logs:
                loop = asyncio.get_running_loop()
                asked_at = asked_again_at = loop.time()
                app.state.execution_service._early_recovery_passes.request(str(uuid4()))
                while loop.time() - asked_at < 60:
                    if app.state.instance_draining.is_set():
                        break
                    if (
                        all(released(one) for one in others)
                        and _lease_row(owner, waiting.session_id)["operation_epoch"] > (waiting_left["operation_epoch"])
                    ):
                        break
                    await asyncio.sleep(0.2)
                    if loop.time() - asked_again_at >= 3:
                        asked_again_at = loop.time()
                        app.state.execution_service._early_recovery_passes.request(str(uuid4()))
                # Further passes meet the same refusal.
                for _ in range(2):
                    app.state.execution_service._early_recovery_passes.request(str(uuid4()))
                    await asyncio.sleep(1.5)
            seen["asked to stop by its own pass"] = app.state.instance_draining.is_set()
            seen["others released"] = [released(one) for one in others]
            seen["refused one released"] = released(refused)
            seen["the waiting run"] = (await sessions.get_run(waiting.id)).status
            seen["said of the row left"] = [
                (entry["log_level"], entry["session_id"], entry["error_type"])
                for entry in logs
                if entry["event"] == "session_operation.ended_run_lease_left"
            ]
            seen["refused session"] = str(refused)
            waiting_now = _lease_row(owner, waiting.session_id)
            seen["the waiting run's lease"] = {
                "epochs": (waiting_left["operation_epoch"], waiting_now["operation_epoch"]),
                "same operation": waiting_left["operation_id"] == waiting_now["operation_id"],
                "released": waiting_now["released_at"] is not None,
                "owner": waiting_now["owner_instance_id"] == server,
                "kind": waiting_now["operation_kind"],
            }
            print("MEASURED", {key: seen[key] for key in ("the waiting run", "the waiting run's lease")})
            if not seen["asked to stop by its own pass"]:
                seen["told after the pass"] = await _what_a_start_is_told(app, start, refused)
                seen["a start in another session"] = await _what_a_start_is_told(app, start, untouched)
                seen["a start where a row was released"] = await _what_a_start_is_told(app, start, others[0])
        finally:
            await stop(lifespan, "first")

        # The server starts again under its instance id while the store still refuses that release.
        again = application()
        again_lifespan = again.router.lifespan_context(again)
        try:
            await again_lifespan.__aenter__()
        except BaseException as error:
            seen["the next start"] = sorted({type(leaf).__name__ for leaf in _leaves(error)})
            return
        seen["the next start"] = "came up"
        await stop(again_lifespan, "again")

    try:
        asyncio.run(scenario())
    finally:
        _refuse_no_release(owner)
        owner.dispose()

    assert seen["told before the pass"] == (409, "The last run in this session was interrupted and is being recovered. Try again shortly.")
    assert not seen["asked to stop by its own pass"], "the pass stopped the server over one row the store refuses"
    assert seen["others released"] == [True, True, True], "the rows beside the refused one were not released"
    assert not seen["refused one released"]
    # The pass came to the run that waited behind an ended lease: after the step had released that lease, the pass
    # took the session's run lease for the run as a new operation and gave it back.
    assert seen["the waiting run's lease"] == {
        "epochs": (waiting_epoch := seen["the waiting run's lease"]["epochs"][0], waiting_epoch + 1),
        "same operation": False,
        "released": True,
        "owner": True,
        "kind": "execute",
    }, "the pass did not come to the run that waited for it"
    assert seen["said of the row left"] == [("error", seen["refused session"], "IntegrityError")]
    assert seen["told after the pass"] == (
        409,
        "This session's record is damaged. A new session works; an administrator has to look at the record.",
    )
    assert seen["a start in another session"] == "served"
    assert seen["a start where a row was released"] == "served"
    assert seen["first: stop ended"] and seen["first: stop error"] is None
    assert seen["the next start"] == "came up", "the server does not start again under its instance id while that one row is refused"
    assert seen["again: stop ended"] and seen["again: stop error"] is None


def _lease_row(owner: Engine, session_id: UUID) -> dict[str, Any]:
    with owner.connect() as reader:
        return dict(
            reader.execute(select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == str(session_id)))
            .mappings()
            .one()
        )


_REFUSAL = "refuse_the_release_of_one_session"


def _refuse_the_release_of(owner: Engine, session_id: UUID) -> None:
    """From here on the store answers a release of this session's lease row with a constraint error; every other statement is served."""
    table = session_operation_fences_table.name
    with owner.begin() as conn:
        conn.execute(
            text(
                f"CREATE FUNCTION {_REFUSAL}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                "IF NEW.released_at IS NOT NULL AND NEW.session_id = TG_ARGV[0] THEN "
                "RAISE EXCEPTION 'this release is refused' USING ERRCODE = 'check_violation'; END IF; "
                "RETURN NEW; END $$"
            )
        )
        conn.execute(text(f"CREATE TRIGGER {_REFUSAL} BEFORE UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION {_REFUSAL}('{session_id}')"))


def _refuse_no_release(owner: Engine) -> None:
    with owner.begin() as conn:
        conn.execute(text(f"DROP TRIGGER IF EXISTS {_REFUSAL} ON {session_operation_fences_table.name}"))
        conn.execute(text(f"DROP FUNCTION IF EXISTS {_REFUSAL}()"))


async def _until_the_row_has_run_out(owner: Engine, session_id: UUID) -> None:
    def run_out() -> bool:
        with owner.connect() as reader:
            now = reader.exec_driver_sql("SELECT clock_timestamp()").scalar_one()
        return _lease_row(owner, session_id)["lease_expires_at"] <= now

    async with asyncio.timeout(10):
        while not await asyncio.to_thread(run_out):
            await asyncio.sleep(0.1)


async def _what_a_start_is_told(app: Any, start: Any, session_id: UUID) -> tuple[int, str] | str:
    """The HTTP answer to a start in the session, or that it was served."""
    try:
        served = await start(session_id)
    except SessionOperationConflictError as conflict:
        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": f"/api/sessions/{session_id}/runs",
                "headers": [],
                "app": app,
                "path_params": {"session_id": str(session_id)},
            }
        )
        response = await app.exception_handlers[SessionOperationConflictError](request, conflict)
        return response.status_code, json.loads(response.body)["detail"]
    await asyncio.wait_for(served.close(), timeout=30)
    return "served"


async def _until_a_recovery_pass_has_released(app: Any, owner: Engine, session_id: UUID, *, seconds: float = 30.0) -> float | None:
    """Ask the server's own recovery task for a pass, as a worker that left a run does; how long until the row was released."""
    loop = asyncio.get_running_loop()
    asked_at = loop.time()
    asked_again_at = asked_at
    app.state.execution_service._early_recovery_passes.request(str(uuid4()))
    while loop.time() - asked_at < seconds:
        if (await asyncio.to_thread(_lease_row, owner, session_id))["released_at"] is not None:
            return loop.time() - asked_at
        await asyncio.sleep(0.1)
        if loop.time() - asked_again_at >= 2.0:
            # A pass that came before the row had run out in database time left it; the next one does not.
            asked_again_at = loop.time()
            app.state.execution_service._early_recovery_passes.request(str(uuid4()))
    return None


def _through(relay: TcpRelay, url: str) -> str:
    """``url`` with the relay in place of its server."""
    return make_url(url).set(host="127.0.0.1", port=relay.port).render_as_string(hide_password=False)


def _relay_to(postgres_url: str) -> TcpRelay:
    server = make_url(postgres_url)
    assert server.host is not None and server.port is not None
    return TcpRelay(server.host, server.port)


def test_a_server_that_is_gone_from_the_network_gives_its_client_no_answer(databases: _DatabasePair) -> None:
    """The driver's own errors for a connection that is cut and for a connect that is refused, read as no answer."""
    with _relay_to(databases.postgres_url) as relay:
        engine = create_session_engine(_through(relay, databases.session_owner_url))
        seen: list[tuple[str, bool]] = []
        try:
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
                relay.cut()
                try:
                    connection.execute(text("SELECT 1"))
                except DBAPIError as cut:
                    seen.append(("cut", store_gave_no_answer(cut, engine)))
            try:
                engine.connect()
            except DBAPIError as refused:
                seen.append(("refused", store_gave_no_answer(refused, engine)))
            relay.restore()
            with engine.connect() as connection:
                assert connection.execute(text("SELECT 1")).scalar_one() == 1
        finally:
            engine.dispose()
    assert seen == [("cut", True), ("refused", True)]


def test_a_backend_the_server_ended_gives_its_client_no_answer(databases: _DatabasePair) -> None:
    """The server ends the session by its administrator's word: the statement that meets it got no answer."""
    admin = create_engine(databases.postgres_url, isolation_level="AUTOCOMMIT")
    engine = create_session_engine(databases.session_owner_url)
    seen: list[tuple[str | None, bool]] = []
    try:
        with engine.connect() as connection:
            pid = connection.execute(text("SELECT pg_backend_pid()")).scalar_one()
            with admin.connect() as ending:
                assert ending.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid}).scalar_one()
            try:
                connection.execute(text("SELECT 1"))
            except DBAPIError as ended:
                seen.append((ended.orig.sqlstate if ended.orig is not None else None, store_gave_no_answer(ended, engine)))
    finally:
        engine.dispose()
        admin.dispose()
    assert seen == [("57P01", True)]


@pytest.mark.timeout(300, method="thread")
@pytest.mark.parametrize("statement", ["start", "close", "in the middle"])
def test_a_lease_statement_whose_store_is_away_gives_up_that_lease_only(
    databases: _DatabasePair, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, statement: str
) -> None:
    """The session database is gone from the network: neither the run's lease statement nor the read after it gets an answer.

    ``start``: the database is away for the whole start. ``close``: it is away
    from before the release until after the lease's end. ``in the middle``: it
    goes away while the lease is renewed, the lease runs out, and its close
    still finds it away; another session's longer lease in the same server
    outlasts that, is renewed again and released as usual.

    Nothing is recorded and the server goes on. The start wrote nothing: the
    next start in its session is served. The close released nothing, and on
    PostgreSQL nothing may take over a row of a server that lives: the next
    start in its session is told that the run is being recovered, until the
    server's next recovery pass has released the row; then it is served,
    without a restart.

    This is the lease's own level: no run and no worker are part of it.
    """
    _prepare(databases, tmp_path, monkeypatch)
    owner = create_session_engine(databases.session_owner_url)
    lease_seconds = 6
    long_lease_seconds = 90
    seen: dict[str, Any] = {}

    async def scenario(relay: TcpRelay) -> None:
        app = create_app(
            settings=pg_http_settings(_through(relay, databases.session_runtime_url), databases.landscape_runtime_url, tmp_path),
            process_watchdog_factory=OwnedTestProcessWatchdog,
        )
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

            async def start(session_id: UUID, *, seconds: int = lease_seconds, renew_every: float | None = None) -> SessionOperationLease:
                obligation = registry.admit(authority, session_id=session_id, owner_instance_id=server, lease_seconds=seconds)
                return await SessionOperationLease.acquire(
                    authority,
                    session_id=session_id,
                    operation_kind=SessionOperationKind.EXECUTE,
                    owner_instance_id=server,
                    lease_seconds=seconds,
                    # Unless the case renews: no renewal falls inside the test, only the start or the release meets the outage.
                    renew_interval_seconds=seconds - 0.5 if renew_every is None else renew_every,
                    execution_obligation=obligation,
                )

            session_id, other_session_id, long_session_id = new_session(), new_session(), new_session()
            lease: SessionOperationLease | None = None
            long_lease: SessionOperationLease | None = None
            if statement == "close":
                lease = await start(session_id)
            elif statement == "in the middle":
                lease = await start(session_id, renew_every=1.0)
                long_lease = await start(long_session_id, seconds=long_lease_seconds, renew_every=2.0)
            relay.cut()
            away_at = time.monotonic()
            try:
                if statement == "in the middle":
                    assert lease is not None
                    # The renewals get no answer until the lease's own end; then the lease is closed, as a worker that leaves does.
                    await asyncio.wait_for(lease.wait_until_lost(), timeout=lease_seconds + 30)
                    seen["lost_after"] = time.monotonic() - away_at
                acting: asyncio.Task[Any] = asyncio.create_task(start(session_id) if lease is None else lease.close())
                await asyncio.wait({acting}, timeout=lease_seconds + 30)
                seen["seconds"] = time.monotonic() - away_at
                seen["answered"] = acting.done()
                if not acting.done():
                    return
                seen["error"] = acting.exception()
                for _ in range(5):
                    await asyncio.sleep(0)
                seen["failures"] = list(registry._failures)
                seen["recovery_requested"] = app.state.process_recovery.instance_draining.is_set()
                registry.observe_ready()
                # The longer lease of the case in the middle is still held, so it is asked only where there is none.
                seen["entries_left"] = long_lease is None and registry.has_pending_physical_owners()
            finally:
                relay.restore()
            if seen["recovery_requested"]:
                return
            # The database answers again: a start in another session is served by the same server.
            other = await start(other_session_id)
            await asyncio.wait_for(other.close(), timeout=30)
            seen["other_disposition"] = str(other.disposition)
            if long_lease is not None:
                renewed_before = long_lease._lease_extended_at
                async with asyncio.timeout(30):
                    while long_lease._lease_extended_at == renewed_before:
                        await asyncio.sleep(0.05)
                seen["long_lease_loss"] = long_lease._renewal_error
                await asyncio.wait_for(long_lease.close(), timeout=30)
                seen["long_lease"] = str(long_lease.disposition)
            seen["failures_afterwards"] = list(registry._failures)
            seen["recovery_requested_afterwards"] = app.state.process_recovery.instance_draining.is_set()
            if lease is None:
                again = await start(session_id)
                await asyncio.wait_for(again.close(), timeout=30)
                seen["next_start"] = str(again.disposition)
                return
            seen["disposition"] = str(lease.disposition)
            with owner.connect() as reader:
                seen["released"] = (
                    reader.execute(
                        select(session_operation_fences_table.c.released_at).where(
                            session_operation_fences_table.c.session_id == str(session_id)
                        )
                    ).scalar_one()
                    is not None
                )
            # A lease is given up shortly before its end; until the store's own time has passed it, the row is a live one.
            await _until_the_row_has_run_out(owner, session_id)
            left = _lease_row(owner, session_id)
            seen["message"] = await _what_a_start_is_told(app, start, session_id)
            seen["freed_after"] = await _until_a_recovery_pass_has_released(app, owner, session_id)
            freed = _lease_row(owner, session_id)
            seen["the_row_released_is_the_one_left"] = {**freed, "released_at": None} == left
            seen["next_start"] = await _what_a_start_is_told(app, start, session_id)
        finally:
            relay.restore()
            stopping = asyncio.create_task(lifespan.__aexit__(None, None, None))
            await asyncio.wait({stopping}, timeout=_STOP_SECONDS)
            seen["stop_ended"] = stopping.done()
            if stopping.done():
                seen["stop_error"] = stopping.exception()

    loop = asyncio.new_event_loop()
    try:
        with _relay_to(databases.postgres_url) as relay:
            loop.run_until_complete(scenario(relay))
    finally:
        owner.dispose()
        if seen.get("stop_ended"):
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()

    assert seen["answered"], f"the {statement} never came back"
    print(f"MEASURED {statement}: came back {seen['seconds']:.1f} s after the database went away")
    if statement == "start":
        assert isinstance(seen["error"], OperationalError), f"the start ended with: {seen['error']!r}"
    else:
        assert seen["error"] is None, f"the close raised: {seen['error']!r}"
        # The release, or the renewal before it, was tried until the lease's end.
        assert seen["seconds"] >= lease_seconds - 3
    assert seen["failures"] == []
    assert not seen["recovery_requested"]
    assert not seen["entries_left"]
    assert seen["other_disposition"] == "released"
    assert seen["failures_afterwards"] == []
    assert not seen["recovery_requested_afterwards"]
    if statement == "in the middle":
        assert seen["long_lease_loss"] is None
        assert seen["long_lease"] == "released"
    if statement == "start":
        assert seen["next_start"] == "released"
    else:
        # A lease whose renewal found it ended is lost; one that only its release found so is given up.
        assert seen["disposition"] == ("lost" if statement == "in the middle" else "given_up")
        assert not seen["released"]
        assert seen["message"] == (409, "The last run in this session was interrupted and is being recovered. Try again shortly.")
        assert seen["freed_after"] is not None, "no recovery pass released the row"
        print(f"MEASURED {statement}: the row was released {seen['freed_after']:.1f} s after a recovery pass was asked for")
        assert seen["the_row_released_is_the_one_left"]
        assert seen["next_start"] == "served"
    assert seen["stop_ended"], f"the application's shutdown did not finish within {_STOP_SECONDS} s"
    assert seen["stop_error"] is None
