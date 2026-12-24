"""PostgreSQL proofs for globally coordinated run recovery."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from sqlalchemy import Engine, select, update
from structlog.testing import capture_logs
from tests.fixtures.identities import ensure_test_identity

from elspeth.web.coordination.contracts import SessionOperationContext, SessionOperationFenceLost, SessionOperationKind
from elspeth.web.coordination.membership_authority import (
    RepositoryWebInstanceMembershipAuthority,
    WebInstanceIdentity,
    current_compatibility_key,
)
from elspeth.web.coordination.repository import OperationIdentity, SessionOperationConflictError
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import session_operation_fences_table, web_instances_table
from elspeth.web.sessions.protocol import CompositionStateData, RunRecord
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry

pytestmark = pytest.mark.testcontainer


@pytest.fixture()
def deployment(
    external_deployment_postgres_url: str,
) -> Iterator[tuple[Engine, Engine, SessionServiceImpl, SessionServiceImpl]]:
    first_engine = create_session_engine(external_deployment_postgres_url)
    second_engine = create_session_engine(external_deployment_postgres_url)
    initialize_session_schema(first_engine)
    first = SessionServiceImpl(
        first_engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test.pg-run-recovery-a"),
        owner_instance_id=f"run-recovery-a-{uuid4()}",
    )
    second = SessionServiceImpl(
        second_engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test.pg-run-recovery-b"),
        owner_instance_id=f"run-recovery-b-{uuid4()}",
    )
    try:
        yield first_engine, second_engine, first, second
    finally:
        first_engine.dispose()
        second_engine.dispose()


def _register_live_instance(engine: Engine, instance_id: str) -> None:
    """Seed membership through the production writer, exactly as a booting replica does."""
    RepositoryWebInstanceMembershipAuthority(engine).register(
        WebInstanceIdentity(
            instance_id=instance_id,
            deployment_target="testcontainer",
            deployment_generation="global-run-recovery",
            compatibility_key=current_compatibility_key(),
            image_digest="sha256:global-run-recovery",
            revision_label="global-run-recovery",
        ),
        lease_seconds=300,
    )


def _expire_fence(engine: Engine, session_id: UUID) -> None:
    with engine.begin() as conn:
        now = conn.exec_driver_sql("SELECT clock_timestamp()").scalar_one()
        conn.execute(
            update(session_operation_fences_table)
            .where(session_operation_fences_table.c.session_id == str(session_id))
            .values(lease_expires_at=now - timedelta(seconds=1))
        )


def _expire_instance(engine: Engine, instance_id: str) -> None:
    with engine.begin() as conn:
        now = conn.exec_driver_sql("SELECT clock_timestamp()").scalar_one()
        conn.execute(
            update(web_instances_table)
            .where(web_instances_table.c.instance_id == instance_id)
            .values(lease_expires_at=now - timedelta(seconds=1))
        )


async def _create_running_run(service: SessionServiceImpl, engine: Engine) -> tuple[RunRecord, SessionOperationContext]:
    owner_id = str(uuid4())
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id=owner_id)
    session = await service.create_session(owner_id, "Pipeline", "local")
    compose_context = await service._run_sync(
        lambda: service.session_operation_authority.acquire(
            session_id=session.id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
    )
    try:
        state = await service.save_composition_state(
            session.id,
            CompositionStateData(is_valid=True),
            provenance="session_seed",
            session_operation_context=compose_context,
        )
    finally:
        await service._run_sync(service.session_operation_authority.release, compose_context)
    context = await service._run_sync(
        lambda: service.session_operation_authority.acquire(
            session_id=session.id,
            operation_kind=SessionOperationKind.EXECUTE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
    )
    run = await service.create_run(session.id, state.id, session_operation_context=context)
    await service.update_run_status(run.id, "running", session_operation_context=context)
    return run, context


def _this_run(run: RunRecord, *batches: list[RunRecord]) -> list[UUID]:
    """The ids in ``batches`` that are ``run``'s.

    The database is shared by every test in the session, and a recovery sweep
    settles every recoverable run in it, so each check asks about its own run only.
    """
    return [record.id for batch in batches for record in batch if record.id == run.id]


@pytest.mark.asyncio
async def test_recovery_requires_both_fence_and_membership_expiry_and_has_one_winner(deployment) -> None:
    first_engine, _second_engine, first, second = deployment
    _register_live_instance(first_engine, first.session_operation_owner_instance_id)
    run, _context = await _create_running_run(first, first_engine)
    _expire_fence(first_engine, run.session_id)

    assert _this_run(run, await second.cancel_all_orphaned_run_records(max_age_seconds=0, reason="recovered")) == []
    assert (await second.get_run(run.id)).status == "running"

    _expire_instance(first_engine, first.session_operation_owner_instance_id)
    contenders = await asyncio.gather(
        second.cancel_all_orphaned_run_records(max_age_seconds=0, reason="recovered"),
        second.cancel_all_orphaned_run_records(max_age_seconds=0, reason="recovered"),
    )

    assert _this_run(run, *contenders) == [run.id]
    assert (await second.get_run(run.id)).status == "cancelled"


@pytest.mark.asyncio
async def test_a_run_whose_lease_ran_out_unreleased_is_offered_to_recovery_only_once_its_owner_process_is_gone(deployment) -> None:
    """The recovery sweep's own candidate list, for a run thread that ended after its lease lapsed.

    Its release is refused then, so the fence stays unreleased. While the
    owning process still renews its membership, no sweep in any process is
    offered the run; once that membership has lapsed, the next sweep is.
    """
    first_engine, _second_engine, first, second = deployment
    _register_live_instance(first_engine, first.session_operation_owner_instance_id)
    run, _context = await _create_running_run(first, first_engine)
    try:
        _expire_fence(first_engine, run.session_id)

        # The database is shared by this file's tests, so each reading asks about this run only.
        async def offered(service: SessionServiceImpl) -> bool:
            return run.id in [record.id for record in await service.list_recoverable_run_records()]

        while_the_owner_lives = {"to the owner's own sweep": await offered(first), "to another process's sweep": await offered(second)}
        _expire_instance(first_engine, first.session_operation_owner_instance_id)
        after_the_owner_is_gone = await offered(second)

        assert while_the_owner_lives == {"to the owner's own sweep": False, "to another process's sweep": False}
        assert after_the_owner_is_gone
        assert (await second.get_run(run.id)).status == "running"
    finally:
        # Settle the run even when an assertion fails, so the tests after this one start with nothing
        # to recover. Recovery settles a run only once its fence and its owner's membership have both
        # expired; both writes are idempotent, so repeating them here is safe.
        _expire_fence(first_engine, run.session_id)
        _expire_instance(first_engine, first.session_operation_owner_instance_id)
        await second.cancel_all_orphaned_run_records(max_age_seconds=0, reason="recovered")


@pytest.mark.asyncio
async def test_expired_fence_with_missing_membership_fails_closed(deployment) -> None:
    first_engine, _second_engine, first, second = deployment
    run, _context = await _create_running_run(first, first_engine)
    _expire_fence(first_engine, run.session_id)

    assert _this_run(run, await second.cancel_all_orphaned_run_records(max_age_seconds=0, reason="recovered")) == []
    assert (await second.get_run(run.id)).status == "running"


@pytest.mark.asyncio
async def test_new_operation_acquisition_and_recovery_serialize_without_overwrite(deployment) -> None:
    first_engine, _second_engine, first, second = deployment
    _register_live_instance(first_engine, first.session_operation_owner_instance_id)
    run, _context = await _create_running_run(first, first_engine)
    _expire_fence(first_engine, run.session_id)
    _expire_instance(first_engine, first.session_operation_owner_instance_id)

    cleanup_task = asyncio.create_task(second.cancel_all_orphaned_run_records(max_age_seconds=0, reason="recovered"))
    acquire_task = asyncio.create_task(
        asyncio.to_thread(
            second.session_operation_authority.acquire,
            session_id=run.session_id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=second.session_operation_owner_instance_id,
            lease_seconds=second.session_operation_lease_seconds,
        )
    )
    cancelled, successor = await asyncio.gather(cleanup_task, acquire_task)

    if _this_run(run, cancelled):
        assert (await second.get_run(run.id)).status == "cancelled"
    else:
        assert (await second.get_run(run.id)).status == "running"
        assert _this_run(run, await second.cancel_all_orphaned_run_records(max_age_seconds=0, reason="recovered")) == []

    second.session_operation_authority.release(successor)
    final = await second.cancel_all_orphaned_run_records(max_age_seconds=0, reason="recovered")
    assert _this_run(run, cancelled, final) == [run.id]
    assert (await second.get_run(run.id)).status == "cancelled"


# ---- the first step of a recovery pass: a server's own run leases that ran out ----


def _released_by_the_pass_of(service: SessionServiceImpl, **given: Any) -> int:
    """The first step of ``service``'s recovery pass; by default nothing is held and no run has a worker in its process.

    ``held`` is given here as the set that the process names when it is asked.
    """
    request: dict[str, Any] = {
        "owner_instance_id": service.session_operation_owner_instance_id,
        "held": frozenset(),
        "live_run_ids": frozenset(),
        "row_is_left": lambda _session_id, _error: False,
        "row_stays": lambda _session_id: None,
    }
    request.update(given)
    named = request["held"]
    request["held"] = lambda: named
    return service.session_operation_authority.release_ended_run_leases(**request)


def _lease_row(engine: Engine, session_id: UUID) -> dict[str, Any]:
    with engine.connect() as conn:
        return dict(
            conn.execute(select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == str(session_id)))
            .mappings()
            .one()
        )


@pytest.mark.asyncio
async def test_a_sound_lease_row_is_read_as_it_is_while_held_and_after_its_release(deployment) -> None:
    """Each value of an honest row is of the type this release writes: the read refuses nothing and says nothing."""
    engine, _, service, _ = deployment
    owner_id = str(uuid4())
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id=owner_id)
    session = await service.create_session(owner_id, "Pipeline", "local")
    authority = service.session_operation_authority
    with capture_logs() as logs:
        context = authority.acquire(
            session_id=session.id,
            operation_kind=SessionOperationKind.EXECUTE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
        for held in (True, False):
            with engine.begin() as conn:
                read = authority._select_fence(conn, session_id=str(session.id))
            assert dict(read._mapping) == _lease_row(engine, session.id)
            assert (read.released_at is None) is held
            if held:
                authority.release(context)
    assert [entry for entry in logs if entry["event"] == "session_operation.lease_record_damaged"] == []


def _what_an_acquisition_meets(service: SessionServiceImpl, session_id: UUID, kind: SessionOperationKind) -> str:
    try:
        context = service.session_operation_authority.acquire(
            session_id=session_id,
            operation_kind=kind,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
    except SessionOperationConflictError as conflict:
        if conflict.session_of_ended_run_lease is None:
            return "refused: active"
        assert conflict.session_of_ended_run_lease == str(session_id)
        return "refused: the run is being recovered"
    service.session_operation_authority.release(context)
    return "served"


async def _offered(service: SessionServiceImpl, run: RunRecord) -> bool:
    return run.id in [record.id for record in await service.list_recoverable_run_records()]


async def _settle(first_engine: Engine, first: SessionServiceImpl, second: SessionServiceImpl, run: RunRecord) -> None:
    """Leave nothing to recover for the tests after this one; every write here may be repeated."""
    _expire_fence(first_engine, run.session_id)
    _expire_instance(first_engine, first.session_operation_owner_instance_id)
    await second.cancel_all_orphaned_run_records(max_age_seconds=0, reason="recovered")


@pytest.mark.asyncio
async def test_a_servers_own_run_lease_that_ran_out_is_released_by_its_own_pass_and_the_run_is_then_offered(deployment) -> None:
    """The server lives and its lease ran out unreleased: nothing may take the row over, so its own pass releases it.

    Only the exact row, only when this process holds no obligation for it and
    no worker for its run, and never by another server. After that the run is
    an ordinary candidate, and what held the lease before writes nothing.
    """
    first_engine, _second_engine, first, second = deployment
    _register_live_instance(first_engine, first.session_operation_owner_instance_id)
    _register_live_instance(first_engine, second.session_operation_owner_instance_id)
    run, context = await _create_running_run(first, first_engine)
    try:
        _expire_fence(first_engine, run.session_id)
        left = _lease_row(first_engine, run.session_id)
        seen: dict[str, Any] = {
            "offered while the row is held": [await _offered(first, run), await _offered(second, run)],
            "a start on either server": [
                _what_an_acquisition_meets(service, run.session_id, SessionOperationKind.EXECUTE) for service in (first, second)
            ],
            "a turn": _what_an_acquisition_meets(first, run.session_id, SessionOperationKind.COMPOSE),
            "released by the other server's pass": _released_by_the_pass_of(second),
            "released while this process holds its obligation": _released_by_the_pass_of(
                first, held=frozenset({OperationIdentity(context.fence.operation_id, context.fence.lease_token)})
            ),
            "released while its run has a worker here": _released_by_the_pass_of(first, live_run_ids=frozenset({str(run.id)})),
        }
        seen["the row is untouched so far"] = _lease_row(first_engine, run.session_id) == left
        seen["released by its own pass"] = [_released_by_the_pass_of(first), _released_by_the_pass_of(first)]
        freed = _lease_row(first_engine, run.session_id)
        seen["the row released is the one left"] = freed["released_at"] is not None and {**freed, "released_at": None} == left
        seen["offered afterwards"] = [await _offered(first, run), await _offered(second, run)]
        with pytest.raises(SessionOperationFenceLost):
            await first.update_run_status(run.id, "completed", session_operation_context=context)
        seen["the run after a write under the old lease"] = (await first.get_run(run.id)).status

        assert seen == {
            "offered while the row is held": [False, False],
            "a start on either server": ["refused: the run is being recovered", "refused: the run is being recovered"],
            "a turn": "refused: the run is being recovered",
            "released by the other server's pass": 0,
            "released while this process holds its obligation": 0,
            "released while its run has a worker here": 0,
            "the row is untouched so far": True,
            "released by its own pass": [1, 0],
            "the row released is the one left": True,
            "offered afterwards": [True, True],
            "the run after a write under the old lease": "running",
        }
    finally:
        await _settle(first_engine, first, second, run)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [SessionOperationKind.COMPOSE, SessionOperationKind.ARCHIVE, SessionOperationKind.SESSION_FORK])
async def test_an_own_lease_of_another_kind_that_ran_out_is_left_to_its_own_rules(deployment, kind: SessionOperationKind) -> None:
    """A turn, an archive and a fork settle their own rows; the run recovery pass never releases one."""
    first_engine, _second_engine, first, second = deployment
    _register_live_instance(first_engine, first.session_operation_owner_instance_id)
    run, context = await _create_running_run(first, first_engine)
    try:
        with first_engine.begin() as conn:
            # The row as a lease of this kind leaves it: the same server, unreleased, run out.
            conn.execute(
                update(session_operation_fences_table)
                .where(session_operation_fences_table.c.session_id == str(run.session_id))
                .values(operation_kind=kind.value)
            )
        _expire_fence(first_engine, run.session_id)
        left = _lease_row(first_engine, run.session_id)

        assert _released_by_the_pass_of(first) == 0
        assert _lease_row(first_engine, run.session_id) == left
        assert _what_an_acquisition_meets(first, run.session_id, SessionOperationKind.EXECUTE) == "refused: active"
    finally:
        with first_engine.begin() as conn:
            conn.execute(
                update(session_operation_fences_table)
                .where(session_operation_fences_table.c.session_id == str(run.session_id))
                .values(operation_kind=context.operation_kind.value)
            )
        await _settle(first_engine, first, second, run)


@pytest.mark.asyncio
async def test_the_run_lease_of_an_earlier_process_with_the_same_instance_id_is_released_by_the_new_one(deployment) -> None:
    """A pinned instance id comes back after a restart: the new process's membership makes the dead one's row a living server's.

    No sweep is offered the run then, in this process or in any other, until
    the new process's own pass has released the row.
    """
    first_engine, _second_engine, first, second = deployment
    pinned = first.session_operation_owner_instance_id
    _register_live_instance(first_engine, pinned)
    run, _context = await _create_running_run(first, first_engine)
    try:
        # The process dies: its lease and its membership run out.
        _expire_fence(first_engine, run.session_id)
        _expire_instance(first_engine, pinned)
        # A new process starts under the same id and joins the deployment.
        restarted = SessionServiceImpl(
            first_engine,
            telemetry=build_sessions_telemetry(),
            log=structlog.get_logger("test.pg-run-recovery-restarted"),
            owner_instance_id=pinned,
        )
        _register_live_instance(first_engine, pinned)
        offered_before = [await _offered(restarted, run), await _offered(second, run)]
        released = _released_by_the_pass_of(restarted)
        offered_after = [await _offered(restarted, run), await _offered(second, run)]

        assert offered_before == [False, False]
        assert released == 1
        assert offered_after == [True, True]
    finally:
        await _settle(first_engine, first, second, run)
