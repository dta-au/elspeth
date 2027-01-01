"""Web runs whose stored audit record is damaged, seen through a real app start and its recovery passes.

Every scenario runs the production lifespan on real stores. A run is left as a
dead web process leaves it: Landscape has ended it, the session store still
says ``running``. The damage is one edited value, and the repair puts the
stored value back.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import ColumnElement, MetaData, Table, Text, create_engine, delete, insert, select, update
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from elspeth.contracts.audit import TokenRef
from elspeth.contracts.enums import NodeType, RunStatus, TerminalOutcome, TerminalPath
from elspeth.core.landscape.database import LandscapeDB, SchemaCompatibilityError
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import metadata as landscape_metadata
from elspeth.core.landscape.schema import run_coordination_events_table, run_coordination_table
from elspeth.core.landscape.schema import runs_table as landscape_runs_table
from elspeth.web import app as app_module
from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.config import WebSettings
from elspeth.web.coordination.contracts import SessionOperationKind
from elspeth.web.execution import recovery as recovery_module
from elspeth.web.execution.recovery import RunRecoveryCoordinator
from elspeth.web.sessions.models import identities_table, run_start_permits_table, session_operation_fences_table
from elspeth.web.sessions.models import metadata as session_metadata
from elspeth.web.sessions.models import runs_table as session_runs_table
from elspeth.web.sessions.protocol import SESSION_TERMINAL_RUN_STATUS_VALUES, CompositionStateData
from tests.fixtures.identities import grant_test_pipeline_user
from tests.fixtures.landscape import leader_coordination_token, register_test_node
from tests.fixtures.process_watchdog import OwnedTestProcessWatchdog
from tests.helpers.standstill import follow_run, hold_session_leases
from tests.helpers.web_sources import upload_source

USERNAME = "damaged-record-owner"
PASSWORD = "damaged record test password"
DAMAGED_RUN_DETAIL = (
    "This run's record is damaged, so ELSPETH cannot continue or finish the run. An administrator has to repair the record. "
    "Until then, start a new session to run a pipeline."
)
_BOUND_SECONDS = 60.0

type EndedAs = Literal["completed", "interrupted_mid_read"]
type KeptOutBy = Literal["an operation in the session", "another server's lease", "a store that does not answer"]
type AdmittedAs = Literal["not_started", "cancel_requested", "admission_refused"]
type DamageKind = Literal[
    "run_row",
    "run_status",
    "leadership_event",
    "session_row",
    "fence_missing",
    "fence_expiry",
    "fence_undecodable",
    "permit_missing",
    "permit_hash",
    "permit_decision",
]

# How Landscape ended the run each kind damages, the status its session shows
# once the record is repaired, and the error its reader raises. A leadership
# event is read only for a run that was interrupted while it read its source.
# ``session_row`` is the run's row in the session store and the ``fence`` kinds are its
# session's fence there, the others are Landscape's. PostgreSQL cannot hold ``fence_expiry``
# and ``fence_undecodable``, a text that is not UTF-8.
# The ``permit`` kinds damage the start permit of a run that Landscape never heard of, one kind
# for each way in which recovery comes to decide on that permit (``ADMITTED_AS``).
ENDED_AS: Mapping[DamageKind, EndedAs] = {
    "run_row": "completed",
    "run_status": "completed",
    "leadership_event": "interrupted_mid_read",
    "session_row": "completed",
    "fence_missing": "completed",
    "fence_expiry": "completed",
    "fence_undecodable": "completed",
}
ADMITTED_AS: Mapping[DamageKind, AdmittedAs] = {
    "permit_missing": "not_started",
    "permit_hash": "cancel_requested",
    "permit_decision": "admission_refused",
}
STATUS_AFTER_REPAIR: Mapping[DamageKind, str] = {
    "run_row": "completed",
    "run_status": "completed",
    "leadership_event": "cancelled",
    "session_row": "completed",
    "fence_missing": "completed",
    "fence_expiry": "completed",
    "fence_undecodable": "completed",
    "permit_missing": "completed",
    "permit_hash": "cancelled",
    "permit_decision": "failed",
}
DAMAGE_ERROR_TYPE: Mapping[DamageKind, str] = {
    "run_row": "AuditIntegrityError",
    "run_status": "ValueError",
    "leadership_event": "AuditIntegrityError",
    "session_row": "AuditIntegrityError",
    "fence_missing": "AuditIntegrityError",
    "fence_expiry": "ValueError",
    "fence_undecodable": "OperationalError",
    "permit_missing": "AuditIntegrityError",
    "permit_hash": "AuditIntegrityError",
    "permit_decision": "ValidationError",
}


@dataclass(frozen=True)
class SeededRun:
    run_id: str
    session_id: str


@dataclass
class RecoveryPasses:
    """The recovery passes of one app: the start-up pass, then periodic ones held until ``allow``."""

    finished: int = 0
    coordinator: RunRecoveryCoordinator | None = None
    _allowed: asyncio.Event = field(default_factory=asyncio.Event)
    _held_back: bool = False

    def allow(self) -> None:
        self._allowed.set()

    def hold(self) -> None:
        self._allowed.clear()

    async def wait_until_allowed(self) -> None:
        self._held_back = True
        try:
            await self._allowed.wait()
        finally:
            self._held_back = False

    async def park(self, app: Any) -> None:
        """Hold the passes and return once the periodic task waits before its next one."""
        self.hold()
        deadline = asyncio.get_running_loop().time() + _BOUND_SECONDS
        while not self._held_back:
            assert_server_stays_up(app)
            assert asyncio.get_running_loop().time() < deadline, "the periodic task did not come to its next pass"
            await asyncio.sleep(0.02)

    async def wait_for_more(self, app: Any, count: int) -> None:
        """Return after ``count`` further passes; fail at once if the server starts to shut down."""
        target = self.finished + count
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _BOUND_SECONDS
        while self.finished < target and loop.time() < deadline:
            assert_server_stays_up(app)
            await asyncio.sleep(0.02)
        assert_server_stays_up(app)
        assert self.finished >= target, f"only {self.finished} of {target} recovery passes finished"


@contextmanager
def observed_recovery_passes() -> Iterator[RecoveryPasses]:
    """Run the app's own periodic task every 50 ms instead of every 30 s or more."""
    passes = RecoveryPasses()
    real_recover = RunRecoveryCoordinator.recover
    real_periodic = app_module._periodic_orphan_cleanup

    async def recover(coordinator: RunRecoveryCoordinator, *, early: bool = False) -> frozenset[str]:
        if passes.coordinator is not None:
            await passes.wait_until_allowed()
        passes.coordinator = coordinator
        try:
            return await real_recover(coordinator, early=early)
        finally:
            passes.finished += 1

    async def periodic(*args: Any, **kwargs: Any) -> None:
        await real_periodic(*args, **{**kwargs, "interval_seconds": 0.05})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(RunRecoveryCoordinator, "recover", recover)
        patch.setattr(app_module, "_periodic_orphan_cleanup", periodic)
        yield passes


def make_app(settings: WebSettings) -> Any:
    app = app_module.create_app(settings=settings, process_watchdog_factory=OwnedTestProcessWatchdog)
    hold_session_leases(app.state.session_service)
    return app


def assert_server_stays_up(app: Any) -> None:
    assert (app.state.instance_draining.is_set(), app.state.process_watchdog.reasons) == (False, []), "the server is shutting down"


@asynccontextmanager
async def serving(app: Any, passes: RecoveryPasses) -> AsyncIterator[None]:
    """The app's lifespan, left with no pass under way: at 50 ms a pass would meet nearly every shutdown."""
    async with app.router.lifespan_context(app):
        yield
        await passes.park(app)


async def ensure_owner(app: Any) -> str:
    """The one user who owns every seeded session."""
    provider = app.state.auth_provider
    provider.create_user(USERNAME, PASSWORD, "Damaged Record Owner")
    principal = await provider.authenticate(await provider.login(USERNAME, PASSWORD))
    with app.state.session_engine.begin() as connection:
        grant_test_pipeline_user(connection, identity_id=principal.user_id)
    return str(principal.user_id)


@contextmanager
def session_operation(app: Any, session_id: UUID, kind: SessionOperationKind) -> Iterator[Any]:
    service = app.state.session_service
    authority = service.session_operation_authority
    context = authority.acquire(
        session_id=session_id,
        operation_kind=kind,
        owner_instance_id=service.session_operation_owner_instance_id,
        lease_seconds=service.session_operation_lease_seconds,
    )
    try:
        yield context
    finally:
        authority.release(context)


async def seed_ended_run(app: Any, owner_id: str, ended_as: EndedAs, *, session_status: str = "running") -> SeededRun:
    """A run Landscape has ended and whose web process died before the session store heard of it."""
    service = app.state.session_service
    session = await service.create_session(owner_id, "Pipeline", "local")
    with session_operation(app, session.id, SessionOperationKind.COMPOSE) as compose:
        state = await service.save_composition_state(
            session.id, CompositionStateData(is_valid=True), provenance="session_seed", session_operation_context=compose
        )
    with session_operation(app, session.id, SessionOperationKind.EXECUTE) as execute:
        run = await service.create_run(session.id, state.id, session_operation_context=execute)
        run_id = str(run.id)
        await service.update_run_status(run.id, "running", landscape_run_id=run_id, session_operation_context=execute)
        if session_status == "failed":
            await service.update_run_status(run.id, "failed", error="The run failed.", session_operation_context=execute)
    with LandscapeDB.from_url(app.state.settings.get_landscape_url(), create_tables=False) as db:
        repositories = RecorderFactory(db)
        repositories.run_lifecycle.begin_run(
            config={},
            canonical_version="v1",
            run_id=run_id,
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )
        leader = leader_coordination_token(repositories, run_id)
        source_id = register_test_node(repositories.data_flow, run_id, "source", node_type=NodeType.SOURCE)
        if ended_as == "completed":
            _, token = repositories.data_flow.create_row_with_token(
                source_id, 0, {"value": 1}, source_row_index=0, ingest_sequence=0, coordination_token=leader
            )
            repositories.data_flow.record_token_outcome_leader(
                TokenRef(token.token_id, run_id), TerminalOutcome.SUCCESS, TerminalPath.FILTER_DROPPED, coordination_token=leader
            )
            repositories.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader)
        else:
            repositories.run_lifecycle.record_run_source(
                source_node_id=source_id,
                source_name="source",
                plugin_name="test_source",
                config_hash="0" * 64,
                lifecycle_state="loading",
                coordination_token=leader,
            )
            repositories.run_lifecycle.complete_run(RunStatus.INTERRUPTED, coordination_token=leader)
        repositories.run_coordination.release_seat(token=leader)
    return SeededRun(run_id, str(session.id))


async def seed_admitted_run(app: Any, client: AsyncClient, admitted_as: AdmittedAs) -> SeededRun:
    """A run whose web process died after admission and before Landscape heard of it.

    Its execution input is that of a run the owner completed before in the same session.
    """
    service = app.state.session_service
    earlier = await complete_a_run_in_another_session(app, client)
    before = await service.get_run(UUID(earlier.run_id))
    execution_input = await service.get_run_execution_input(before.id)
    with session_operation(app, before.session_id, SessionOperationKind.EXECUTE) as execute:
        run = await service.create_run(
            before.session_id,
            before.state_id,
            before.pipeline_yaml,
            session_operation_context=execute,
            execution_input=execution_input,
        )
        if admitted_as == "cancel_requested":
            await service.issue_run_start_permit(run.id, session_operation_context=execute)
            session = await service.get_session(run.session_id)
            await service.request_run_cancellation(
                run.id, session_id=session.id, user_id=session.user_id, auth_provider_type=session.auth_provider_type
            )
        elif admitted_as == "admission_refused":
            session = await service.get_session(run.session_id)
            with _disabled_identity(app, session.user_id):
                await service.assess_run_start_admission(run.id, session_operation_context=execute)
    return SeededRun(str(run.id), earlier.session_id)


@contextmanager
def _disabled_identity(app: Any, identity_id: str) -> Iterator[None]:
    owner = identities_table.c.identity_id == identity_id
    with app.state.session_engine.begin() as connection:
        connection.execute(update(identities_table).where(owner).values(access_state="disabled"))
    try:
        yield
    finally:
        with app.state.session_engine.begin() as connection:
            connection.execute(update(identities_table).where(owner).values(access_state="active"))


async def seed_run(app: Any, stack: Any, owner_id: str, kind: DamageKind) -> SeededRun:
    """The run that ``kind`` is about to damage, as its dead web process left it."""
    if kind in ADMITTED_AS:
        return await seed_admitted_run(app, await signed_in_client(app, stack), ADMITTED_AS[kind])
    return await seed_ended_run(app, owner_id, ENDED_AS[kind])


def _damage_fence_expiry(settings: WebSettings, run_id: str, value: str) -> Callable[[], None]:
    """Write ``value``, SQL that is no time, as the expiry of the fence of the run's session; the returned call restores the stored text."""
    engine = create_engine(settings.get_session_db_url())
    try:
        with engine.begin() as connection:
            session_id = connection.execute(select(session_runs_table.c.session_id).where(session_runs_table.c.id == run_id)).scalar_one()
            stored = connection.exec_driver_sql(
                "SELECT lease_expires_at FROM session_operation_fences WHERE session_id = ?", (session_id,)
            ).scalar_one()
            connection.exec_driver_sql(
                f"UPDATE session_operation_fences SET lease_expires_at = {value} WHERE session_id = ?", (session_id,)
            )
    finally:
        engine.dispose()

    def repair() -> None:
        repairing = create_engine(settings.get_session_db_url())
        try:
            with repairing.begin() as connection:
                connection.exec_driver_sql(
                    "UPDATE session_operation_fences SET lease_expires_at = ? WHERE session_id = ?", (stored, session_id)
                )
        finally:
            repairing.dispose()

    return repair


def _remove_row(url: str, table: Table, row: ColumnElement[bool]) -> Callable[[], None]:
    """Delete one row; the returned call puts it back."""
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            stored = connection.execute(select(table).where(row)).mappings().one()
            connection.execute(table.delete().where(row))
    finally:
        engine.dispose()

    def repair() -> None:
        repairing = create_engine(url)
        try:
            with repairing.begin() as connection:
                connection.execute(table.insert().values(**stored))
        finally:
            repairing.dispose()

    return repair


def damage_record(settings: WebSettings, run_id: str, kind: DamageKind) -> Callable[[], None]:
    """Edit one stored value of the run; the returned call puts the stored value back."""
    runs, events = landscape_runs_table, run_coordination_events_table
    permits, fences = run_start_permits_table, session_operation_fences_table
    if kind == "fence_expiry":
        return _damage_fence_expiry(settings, run_id, "'no time'")
    if kind == "fence_undecodable":
        return _damage_fence_expiry(settings, run_id, "CAST(x'ff' AS TEXT)")
    if kind == "fence_missing":
        session_id = select(session_runs_table.c.session_id).where(session_runs_table.c.id == run_id).scalar_subquery()
        return _remove_row(settings.get_session_db_url(), fences, fences.c.session_id == session_id)
    if kind == "permit_missing":
        return _remove_row(settings.get_session_db_url(), permits, permits.c.run_id == run_id)
    in_session_store = kind in ("session_row", "permit_hash", "permit_decision")
    url = settings.get_session_db_url() if in_session_store else settings.get_landscape_url()
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            if kind == "leadership_event":
                seq = connection.execute(
                    select(events.c.seq)
                    .where(events.c.run_id == run_id, events.c.event_type == "leader_acquire")
                    .order_by(events.c.seq.desc())
                    .limit(1)
                ).scalar_one()
                table, row, column, broken = events, events.c.seq == seq, events.c.context_json, '{"entry_point": 5}'
            elif kind == "run_status":
                table, row, column, broken = runs, runs.c.run_id == run_id, runs.c.status, "finished-ish"
            elif kind == "session_row":
                table, row, column, broken = (
                    session_runs_table,
                    session_runs_table.c.id == run_id,
                    session_runs_table.c.rows_failed,
                    -1,
                )
            elif kind == "permit_hash":
                table, row, column, broken = permits, permits.c.run_id == run_id, permits.c.permit_subject_hash, "0" * 64
            elif kind == "permit_decision":
                table, row, column, broken = permits, permits.c.run_id == run_id, permits.c.admission_decision, {}
            else:
                table, row, column, broken = runs, runs.c.run_id == run_id, runs.c.completed_at, None
            stored = connection.execute(select(column).where(row)).scalar_one()
            connection.execute(update(table).where(row).values({column: broken}))
    finally:
        engine.dispose()

    def repair() -> None:
        repairing = create_engine(url)
        try:
            with repairing.begin() as connection:
                assert connection.execute(update(table).where(row).values({column: stored})).rowcount == 1
        finally:
            repairing.dispose()

    return repair


def stored_rows(settings: WebSettings, run_id: str, *, in_landscape: bool = True) -> dict[str, list[str]]:
    """Every row of the run in both stores, as stored text; Landscape must hold the run or, if told so, must not."""
    rows: dict[str, list[str]] = {}
    stores: tuple[tuple[str, str, MetaData], ...] = (
        ("landscape", settings.get_landscape_url(), landscape_metadata),
        ("sessions", settings.get_session_db_url(), session_metadata),
    )
    for name, url, metadata in stores:
        engine = create_engine(url)
        try:
            with engine.connect() as connection:
                for table in metadata.tables.values():
                    if table is session_runs_table:
                        owned = table.c.id == run_id
                    elif "run_id" in table.c:
                        owned = table.c.run_id == run_id
                    else:
                        continue
                    # Rendered in the database, so a value the result types refuse is compared too.
                    columns = [column.cast(Text) for column in table.c]
                    rows[f"{name}.{table.name}"] = sorted(repr(tuple(row)) for row in connection.execute(select(*columns).where(owned)))
        finally:
            engine.dispose()
    assert rows["sessions.runs"]
    assert (bool(rows["landscape.runs"]), bool(rows["landscape.run_coordination_events"])) == (in_landscape, in_landscape)
    return rows


def session_status(app: Any, run_id: str) -> str:
    with app.state.session_engine.connect() as connection:
        return str(connection.execute(select(session_runs_table.c.status).where(session_runs_table.c.id == run_id)).scalar_one())


async def wait_until_closed(app: Any, run_id: str) -> str:
    """The status of a run once nothing is left to do for it and its session is free again."""
    runs, fences = session_runs_table, session_operation_fences_table
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _BOUND_SECONDS
    while loop.time() < deadline:
        with app.state.session_engine.connect() as connection:
            row = connection.execute(
                select(runs.c.status, runs.c.saga_state, fences.c.released_at)
                .join(fences, fences.c.session_id == runs.c.session_id)
                .where(runs.c.id == run_id)
            ).one()
        if row.saga_state == "terminal" and row.released_at is not None:
            return str(row.status)
        await asyncio.sleep(0.05)
    raise AssertionError(f"the run is still open: {tuple(row)}")


async def complete_a_run_in_another_session(app: Any, client: AsyncClient) -> SeededRun:
    """The owner starts an ordinary CSV pipeline in a new session, through the routes, and it completes."""
    created = await client.post("/api/sessions", json={"title": "another session"})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    data_dir = app.state.settings.data_dir
    source = await upload_source(app.state.session_engine, data_dir, session_id, b"id,name\n1,first\n2,second\n")
    output = data_dir / "outputs" / session_id / "result.csv"
    schema = {"mode": "fixed", "fields": ["id: int", "name: str"]}
    state = CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="primary",
            options={"path": source.storage_path, "blob_ref": str(source.id), "schema": schema},
            on_validation_failure="discard",
        ),
        nodes=(),
        edges=(),
        outputs=(OutputSpec(name="primary", plugin="csv", options={"path": str(output), "schema": schema}, on_write_failure="discard"),),
        metadata=PipelineMetadata(name="Another session", description="CSV passthrough"),
        version=1,
    ).to_dict()
    with session_operation(app, UUID(session_id), SessionOperationKind.COMPOSE) as compose:
        await app.state.session_service.save_composition_state(
            UUID(session_id),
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
            session_operation_context=compose,
        )
    started = await client.post(f"/api/sessions/{session_id}/execute")
    assert started.status_code == 202, started.text
    run_id = started.json()["run_id"]

    async def look() -> str:
        answer = await client.get(f"/api/runs/{run_id}")
        assert answer.status_code == 200, answer.text
        return str(answer.json()["status"])

    assert await follow_run(app, run_id, look, SESSION_TERMINAL_RUN_STATUS_VALUES.__contains__, poll_seconds=0.05) == "completed"
    assert output.read_text().splitlines() == ["id,name", "1,first", "2,second"]
    await wait_until_closed(app, run_id)
    return SeededRun(run_id, session_id)


async def signed_in_client(app: Any, stack: Any) -> AsyncClient:
    token = await app.state.auth_provider.login(USERNAME, PASSWORD)
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver", headers={"Authorization": f"Bearer {token}"})
    entered: AsyncClient = await stack.enter_async_context(client)
    return entered


def damage_reports(logs: list[Any]) -> list[tuple[str, str]]:
    return [(entry["run_id"], entry["error_type"]) for entry in logs if entry["event"] == "run_recovery_record_damaged"]


async def damaged_run_beside_a_healthy_one(
    settings: WebSettings, kind: DamageKind, *, found: Literal["at start-up", "while serving"]
) -> None:
    """One damaged run beside a healthy one of the same user: only its own session is held up, until it is repaired."""
    in_landscape = kind in ENDED_AS
    with observed_recovery_passes() as passes, capture_logs() as logs:
        if found == "at start-up":
            before = make_app(settings)
            async with serving(before, passes), AsyncExitStack() as stack:
                owner_id = await ensure_owner(before)
                damaged = await seed_run(before, stack, owner_id, kind)
                healthy = await seed_ended_run(before, owner_id, "completed")
            repair = damage_record(settings, damaged.run_id, kind)
            as_found = stored_rows(settings, damaged.run_id, in_landscape=in_landscape)
            passes.coordinator = None
        app = make_app(settings)
        async with serving(app, passes), AsyncExitStack() as stack:
            if found == "while serving":
                owner_id = await ensure_owner(app)
                damaged = await seed_run(app, stack, owner_id, kind)
                healthy = await seed_ended_run(app, owner_id, "completed")
                repair = damage_record(settings, damaged.run_id, kind)
                as_found = stored_rows(settings, damaged.run_id, in_landscape=in_landscape)
                passes.allow()
                await passes.wait_for_more(app, 1)
                passes.hold()
            assert_server_stays_up(app)
            assert session_status(app, healthy.run_id) == "completed"

            # Three more passes find the same damage, change nothing and report nothing new.
            passes.allow()
            await passes.wait_for_more(app, 3)
            passes.hold()
            assert damage_reports(logs) == [(damaged.run_id, DAMAGE_ERROR_TYPE[kind])]
            assert stored_rows(settings, damaged.run_id, in_landscape=in_landscape) == as_found

            # The damaged run's own session says so; the owner's other sessions work as before.
            client = await signed_in_client(app, stack)
            refused = await client.get(f"/api/runs/{damaged.run_id}")
            assert (refused.status_code, refused.json()["error_type"]) == (500, "audit_integrity_error")
            # A damaged session-store row is read before its owner is known, so that answer stays general.
            assert (refused.json()["detail"] == DAMAGED_RUN_DETAIL) is (kind != "session_row")
            session_runs = (await client.get(f"/api/sessions/{damaged.session_id}/runs")).json()
            assert len(session_runs) == (1 if in_landscape else 2)
            (listed,) = [run for run in session_runs if run["id"] == damaged.run_id]
            assert listed["accounting_corruption"] == {"landscape_run_id": damaged.run_id, "violations": [DAMAGED_RUN_DETAIL]}
            fine = await client.get(f"/api/runs/{healthy.run_id}")
            assert (fine.status_code, fine.json()["status"]) == (200, "completed")
            (listed,) = (await client.get(f"/api/sessions/{healthy.session_id}/runs")).json()
            assert (listed["status"], listed["accounting_corruption"]) == ("completed", None)
            await complete_a_run_in_another_session(app, client)
            deleted = await client.delete(f"/api/sessions/{healthy.session_id}")
            assert deleted.status_code == 204, deleted.text

            # Repaired by hand, the run is recovered by the next ordinary pass of the same process.
            repair()
            passes.allow()
            # A pass may already have read the record when it was repaired.
            await passes.wait_for_more(app, 2)
            assert await wait_until_closed(app, damaged.run_id) == STATUS_AFTER_REPAIR[kind]
            recovered = await client.get(f"/api/runs/{damaged.run_id}")
            assert (recovered.status_code, recovered.json()["status"]) == (200, STATUS_AFTER_REPAIR[kind])
            assert len(damage_reports(logs)) == 1


async def assert_shown_as_damaged(client: AsyncClient, run: SeededRun) -> None:
    assert (await client.get(f"/api/runs/{run.run_id}")).status_code == 500
    listed = {row["id"]: row for row in (await client.get(f"/api/sessions/{run.session_id}/runs")).json()}
    assert listed[run.run_id]["accounting_corruption"]["violations"] == [DAMAGED_RUN_DETAIL]


def raising(failure: Exception) -> Any:
    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise failure

    return fail


async def a_pass_that_cannot_look_keeps_the_run_damaged(
    settings: WebSettings, monkeypatch: pytest.MonkeyPatch, kind: DamageKind, kept_out_by: KeptOutBy
) -> None:
    """A pass kept away from a damaged run has not seen it repaired: the run stays listed and is not reported again."""
    with observed_recovery_passes() as passes, capture_logs() as logs:
        app = make_app(settings)
        async with serving(app, passes), AsyncExitStack() as stack:
            run = await seed_ended_run(app, await ensure_owner(app), "completed")
            repair = damage_record(settings, run.run_id, kind)
            client = await signed_in_client(app, stack)
            passes.allow()
            await passes.wait_for_more(app, 1)
            passes.hold()
            with ExitStack() as kept_out:
                if kept_out_by == "an operation in the session":
                    kept_out.enter_context(session_operation(app, UUID(run.session_id), SessionOperationKind.COMPOSE))
                else:
                    patch = kept_out.enter_context(monkeypatch.context())
                    if kept_out_by == "another server's lease":
                        service = app.state.session_service
                        discover = service.list_recoverable_run_records
                        taken: list[Any] = []

                        async def discover_then_lose_the_session() -> Any:
                            # The other server takes the session between this pass's discovery and its own acquire.
                            found = await discover()
                            if not taken:
                                assert [str(candidate.id) for candidate in found] == [run.run_id]
                                lease = session_operation(app, UUID(run.session_id), SessionOperationKind.EXECUTE)
                                taken.append(kept_out.enter_context(lease))
                            return found

                        patch.setattr(service, "list_recoverable_run_records", discover_then_lose_the_session)
                    else:
                        patch.setattr(recovery_module, "observe_run", raising(OperationalError("SELECT 1", {}, Exception("no answer"))))
                passes.allow()
                await passes.wait_for_more(app, 3)
                passes.hold()
                await assert_shown_as_damaged(client, run)
            passes.allow()
            await passes.wait_for_more(app, 2)
            passes.hold()
            await assert_shown_as_damaged(client, run)
            assert damage_reports(logs) == [(run.run_id, "AuditIntegrityError")]
            repair()
            passes.allow()
            await passes.wait_for_more(app, 2)
            assert (await client.get(f"/api/runs/{run.run_id}")).json()["status"] == "completed"


async def a_run_without_its_coordination_seat_blocks_only_itself(settings: WebSettings) -> None:
    """Found when the run is read, before a step that would take the seat."""
    with observed_recovery_passes() as passes, capture_logs() as logs:
        app = make_app(settings)
        landscape = create_engine(settings.get_landscape_url())
        try:
            async with serving(app, passes):
                run = await seed_ended_run(app, await ensure_owner(app), "interrupted_mid_read")
                own_seat = run_coordination_table.c.run_id == run.run_id
                with landscape.begin() as connection:
                    seat = dict(connection.execute(select(run_coordination_table).where(own_seat)).mappings().one())
                    connection.execute(delete(run_coordination_table).where(own_seat))
                as_found = stored_rows(settings, run.run_id)
                passes.allow()
                await passes.wait_for_more(app, 2)
                passes.hold()
                assert damage_reports(logs) == [(run.run_id, "AuditIntegrityError")]
                assert stored_rows(settings, run.run_id) == as_found
                with landscape.begin() as connection:
                    connection.execute(insert(run_coordination_table).values(**seat))
                passes.allow()
                await passes.wait_for_more(app, 2)
                assert session_status(app, run.run_id) == "cancelled"
        finally:
            landscape.dispose()


async def stale_landscape_epoch_still_stops_the_start(settings: WebSettings) -> None:
    """The store as a whole is not the one this build reads: no run is to blame, and the server does not start."""
    app = make_app(settings)
    engine = create_engine(settings.get_landscape_url())
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("UPDATE elspeth_schema_identity SET schema_epoch = schema_epoch - 1 WHERE singleton_id = 1")
            if engine.dialect.name == "sqlite":
                epoch = connection.exec_driver_sql("PRAGMA user_version").scalar_one()
                connection.exec_driver_sql(f"PRAGMA user_version = {int(epoch) - 1}")
    finally:
        engine.dispose()
    with pytest.raises(SchemaCompatibilityError):
        async with app.router.lifespan_context(app):
            pytest.fail("the server started on a store of another epoch")
