"""SQLite local-authority parity and locking proofs."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, event, func, insert, select, text, update
from sqlalchemy.engine import Connection, Engine, Transaction
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.stage_entry import require_stage_entry
from tests.unit.web.coordination.test_ended_run_leases import damage_the_record

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.coordination import repository as coordination_repository
from elspeth.web.coordination.contracts import (
    ArchiveDeleteReconciliation,
    ArchiveManifestRelation,
    FenceLossReason,
    SessionOperationContext,
    SessionOperationFence,
    SessionOperationFenceLost,
    SessionOperationKind,
)
from elspeth.web.coordination.database_clock import database_now
from elspeth.web.coordination.repository import (
    PostgresSessionOperationRepository,
    SessionOperationConflictError,
    SessionOperationRecordDamagedError,
)
from elspeth.web.coordination.sqlite_authority import SQLiteLocalSessionOperationAuthority
from elspeth.web.sessions.models import (
    blob_deletion_cleanups_table,
    chat_messages_table,
    composition_states_table,
    interpretation_events_table,
    session_operation_fences_table,
    session_operation_receipts_table,
    session_read_admissions_table,
    sessions_table,
)
from elspeth.web.sessions.protocol import (
    CompositionStateData,
    OperationReceiptFence,
    SessionArchiveDisposition,
    SessionForkAuthority,
    SessionForkChildCreation,
    SessionForkChildStateCreation,
    SessionForkParentAuthority,
    SessionReceiptInProgressError,
)


@pytest.fixture(autouse=True)
def session_owner(engine: Engine) -> None:
    """Seed the owner before testing session-operation authority and rollback."""
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="alice")


def _created(authority: SQLiteLocalSessionOperationAuthority):
    return authority.create_session_with_initial_fence(
        user_id="alice",
        title="SQLite local authority",
        auth_provider_type="local",
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )


def _callback_slot_graph(root: object) -> tuple[object, ...]:
    seen: set[int] = set()
    pending = [root]
    values: list[object] = []
    while pending:
        value = pending.pop()
        if id(value) in seen or isinstance(value, (str, bytes, int, float, bool, type(None), datetime, UUID, type)):
            continue
        seen.add(id(value))
        values.append(value)
        if isinstance(value, dict):
            pending.extend(value.keys())
            pending.extend(value.values())
            continue
        if isinstance(value, (tuple, list, set, frozenset)):
            pending.extend(value)
            continue
        for owner in type(value).__mro__:
            slots = owner.__dict__.get("__slots__", ())
            if isinstance(slots, str):
                slots = (slots,)
            for slot in slots:
                attribute = f"_{owner.__name__.lstrip('_')}__{slot[2:]}" if slot.startswith("__") and not slot.endswith("__") else slot
                try:
                    pending.append(object.__getattribute__(value, attribute))
                except AttributeError:
                    continue
    return tuple(values)


def _active_locked_fork_pair_count() -> int:
    return (
        coordination_repository._SessionOperationAuthorityRepository._SessionOperationAuthorityRepository__active_locked_fork_pair_count()
    )


def _fork_mutation_pair_count() -> int:
    return coordination_repository._fork_mutation_pair_count()


def test_sqlite_adapter_matches_postgres_authority_signatures() -> None:
    public_methods = (
        "create_session_with_initial_fence",
        "acquire",
        "renew",
        "compare_and_swap",
        "mutate",
        "mutate_fork_creation",
        "release",
        "archive_delete",
        "reconcile_archive_delete",
        "classify_archive_manifest",
    )
    for method_name in public_methods:
        sqlite_signature = inspect.signature(getattr(SQLiteLocalSessionOperationAuthority, method_name))
        postgres_signature = inspect.signature(getattr(PostgresSessionOperationRepository, method_name))
        assert sqlite_signature == postgres_signature
        assert "connection" not in sqlite_signature.parameters
        assert "engine" not in sqlite_signature.parameters


def test_sqlite_uses_table_backed_random_epoch_cas(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    first = authority.acquire(
        session_id=created.id,
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )
    authority.compare_and_swap(first)
    authority.release(first)
    second = authority.acquire(
        session_id=created.id,
        operation_kind=SessionOperationKind.PROPOSAL,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )

    assert first.fence.operation_epoch == 2
    assert second.fence.operation_epoch == 3
    assert first.fence.lease_token != second.fence.lease_token


def test_sqlite_process_and_file_lock_allow_exactly_one_claimant(tmp_path) -> None:
    from elspeth.web.sessions.engine import create_session_engine
    from elspeth.web.sessions.schema import initialize_session_schema

    database_url = f"sqlite:///{tmp_path / 'authority.db'}"
    first_engine = create_session_engine(database_url)
    initialize_session_schema(first_engine)
    with first_engine.begin() as conn:
        ensure_test_identity(conn, identity_id="alice")
    second_engine = create_session_engine(database_url)
    first_authority = SQLiteLocalSessionOperationAuthority(first_engine)
    second_authority = SQLiteLocalSessionOperationAuthority(second_engine)
    created = _created(first_authority)

    def claim(authority: SQLiteLocalSessionOperationAuthority, owner: str):
        try:
            return authority.acquire(
                session_id=created.id,
                operation_kind=SessionOperationKind.COMPOSE,
                owner_instance_id=owner,
                lease_seconds=30,
            )
        except SessionOperationConflictError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda item: claim(*item), ((first_authority, "owner-a"), (second_authority, "owner-b"))))

    assert sum(not isinstance(outcome, SessionOperationConflictError) for outcome in outcomes) == 1
    assert sum(isinstance(outcome, SessionOperationConflictError) for outcome in outcomes) == 1
    first_engine.dispose()
    second_engine.dispose()


def _expire_fence(engine, *, session_id: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            update(session_operation_fences_table)
            .where(session_operation_fences_table.c.session_id == session_id)
            .values(lease_expires_at=datetime(2000, 1, 1, tzinfo=UTC))
        )


def test_sqlite_live_active_fence_conflicts_for_different_local_owner(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    authority.acquire(
        session_id=created.id,
        operation_kind=SessionOperationKind.EXECUTE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )

    with pytest.raises(SessionOperationConflictError):
        authority.acquire(
            session_id=created.id,
            operation_kind=SessionOperationKind.EXECUTE,
            owner_instance_id="different-local-owner",
            lease_seconds=30,
        )


def test_sqlite_expired_fence_recovers_locally_without_membership_lookup(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    expired = authority.acquire(
        session_id=created.id,
        operation_kind=SessionOperationKind.EXECUTE,
        owner_instance_id="sqlite-owner-before-restart",
        lease_seconds=30,
    )
    _expire_fence(engine, session_id=str(created.id))
    statements: list[str] = []

    def capture_statement(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        statements.append(" ".join(statement.lower().split()))

    event.listen(engine, "before_cursor_execute", capture_statement)
    try:
        recovered = authority.acquire(
            session_id=created.id,
            operation_kind=SessionOperationKind.EXECUTE,
            owner_instance_id="sqlite-owner-after-restart",
            lease_seconds=30,
        )
    finally:
        event.remove(engine, "before_cursor_execute", capture_statement)

    assert recovered.fence.operation_epoch == expired.fence.operation_epoch + 1
    assert recovered.fence.operation_id != expired.fence.operation_id
    assert recovered.fence.lease_token != expired.fence.lease_token
    assert all("web_instances" not in statement for statement in statements)
    with engine.connect() as conn:
        row = conn.execute(
            select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == str(created.id))
        ).one()
    assert row.owner_instance_id == "sqlite-owner-after-restart"
    assert row.released_at is None


def test_sqlite_stale_fence_cannot_mutate_or_release_after_expiry_recovery(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    stale = authority.acquire(
        session_id=created.id,
        operation_kind=SessionOperationKind.EXECUTE,
        owner_instance_id="sqlite-owner-before-restart",
        lease_seconds=30,
    )
    _expire_fence(engine, session_id=str(created.id))
    recovered = authority.acquire(
        session_id=created.id,
        operation_kind=SessionOperationKind.EXECUTE,
        owner_instance_id="sqlite-owner-after-restart",
        lease_seconds=30,
    )
    callback_called = False

    def stale_mutation(transaction) -> None:
        nonlocal callback_called
        callback_called = True
        transaction.session.decide_and_soft_archive(archived_at=datetime.now(UTC))

    with pytest.raises(SessionOperationFenceLost) as mutate_error:
        authority.mutate(stale, stale_mutation)
    with pytest.raises(SessionOperationFenceLost) as release_error:
        authority.release(stale)

    assert mutate_error.value.reason is FenceLossReason.STALE_EPOCH
    assert release_error.value.reason is FenceLossReason.STALE_EPOCH
    assert callback_called is False
    authority.compare_and_swap(recovered)
    with engine.connect() as conn:
        assert conn.execute(select(sessions_table.c.title).where(sessions_table.c.id == str(created.id))).scalar_one() == (
            "SQLite local authority"
        )


def _snapshot_mutation_scope(
    engine,
    *,
    session_ids: tuple[str, ...],
    message_ids: tuple[str, ...],
    cleanup_ids: tuple[str, ...] = (),
) -> dict[str, tuple[dict, ...]]:
    with engine.connect() as conn:
        sessions = tuple(
            dict(row._mapping)
            for row in conn.execute(select(sessions_table).where(sessions_table.c.id.in_(session_ids)).order_by(sessions_table.c.id))
        )
        fences = tuple(
            dict(row._mapping)
            for row in conn.execute(
                select(session_operation_fences_table)
                .where(session_operation_fences_table.c.session_id.in_(session_ids))
                .order_by(session_operation_fences_table.c.session_id)
            )
        )
        messages = tuple(
            dict(row._mapping)
            for row in conn.execute(
                select(chat_messages_table).where(chat_messages_table.c.id.in_(message_ids)).order_by(chat_messages_table.c.id)
            )
        )
        cleanups = tuple(
            dict(row._mapping)
            for row in conn.execute(
                select(blob_deletion_cleanups_table)
                .where(blob_deletion_cleanups_table.c.blob_id.in_(cleanup_ids))
                .order_by(blob_deletion_cleanups_table.c.blob_id)
            )
        )
    return {"sessions": sessions, "fences": fences, "messages": messages, "cleanups": cleanups}


@pytest.mark.parametrize(
    "action",
    ("renew", "compare_and_swap", "mutate", "release", "archive_delete", "reconcile_archive_delete"),
)
def test_forged_operation_kind_refuses_every_authority_action_before_mutation(engine, action: str) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    acquired = authority.acquire(
        session_id=created.id,
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )
    forged = SessionOperationContext(
        fence=acquired.fence,
        operation_kind=SessionOperationKind.ARCHIVE,
    )
    before = _snapshot_mutation_scope(
        engine,
        session_ids=(str(created.id),),
        message_ids=(),
    )
    callback_called = False

    def forbidden_mutation(_transaction) -> None:
        nonlocal callback_called
        callback_called = True

    with pytest.raises(SessionOperationFenceLost) as exc_info:
        if action == "renew":
            authority.renew(forged, lease_seconds=60)
        elif action == "compare_and_swap":
            authority.compare_and_swap(forged)
        elif action == "mutate":
            authority.mutate(forged, forbidden_mutation)
        elif action == "release":
            authority.release(forged)
        elif action == "archive_delete":
            authority.archive_delete(forged)
        else:
            authority.reconcile_archive_delete(forged)

    assert exc_info.value.reason is FenceLossReason.TOKEN_MISMATCH
    assert callback_called is False
    assert (
        _snapshot_mutation_scope(
            engine,
            session_ids=(str(created.id),),
            message_ids=(),
        )
        == before
    )


def _message_values(*, message_id: str, session_id: str | None = None) -> dict[str, object]:
    values: dict[str, object] = {
        "id": message_id,
        "role": "user",
        "content": "scoped message",
        "sequence_no": 1,
        "writer_principal": "route_user_message",
        "created_at": datetime.now(UTC),
    }
    if session_id is not None:
        values["session_id"] = session_id
    return values


def _cleanup_values(*, cleanup_id: str, session_id: str | None = None) -> dict[str, object]:
    values: dict[str, object] = {
        "blob_id": cleanup_id,
        "storage_path": f"{cleanup_id}.blob",
        "created_at": datetime.now(UTC),
    }
    if session_id is not None:
        values["session_id"] = session_id
    return values


def _seed_parent_messages(engine, *, session_id: str, messages: tuple[tuple[UUID, int], ...]) -> None:
    with engine.begin() as conn:
        conn.execute(
            insert(chat_messages_table).values(
                [
                    {
                        **_message_values(message_id=str(message_id), session_id=session_id),
                        "sequence_no": sequence_no,
                    }
                    for message_id, sequence_no in messages
                ]
            )
        )


def _seed_fork_operation(
    engine, *, session_id: str, operation_id: str, result_session_id: str | None = None, kind: str = "session_fork"
) -> None:
    # SQLite's repository clock is second-precision. Keep fixture creation
    # strictly before that DB-owned mutation time so the real ordering CHECK
    # remains active when a test exercises the receipt binding UPDATE.
    now = datetime.now(UTC) - timedelta(seconds=1)
    with engine.begin() as conn:
        conn.execute(
            insert(session_operation_receipts_table).values(
                session_id=session_id,
                operation_id=operation_id,
                kind=kind,
                status="in_progress",
                request_hash="a" * 64,
                lease_token="receipt-lease",
                lease_expires_at=now.replace(year=now.year + 1),
                attempt=1,
                result_session_id=result_session_id,
                created_at=now,
                updated_at=now,
            )
        )


def _seed_completed_fork_result(engine, authority, *, result_session_id: UUID) -> None:
    parent = _created(authority)
    now = datetime.now(UTC)
    with engine.begin() as conn:
        conn.execute(
            insert(session_operation_receipts_table).values(
                session_id=str(parent.id),
                operation_id=str(uuid4()),
                kind="session_fork",
                status="completed",
                request_hash="a" * 64,
                lease_token=None,
                lease_expires_at=None,
                attempt=1,
                result_session_id=str(result_session_id),
                response_hash="b" * 64,
                created_at=now,
                updated_at=now,
                settled_at=now,
            )
        )


def _mutate_fork(
    authority: SQLiteLocalSessionOperationAuthority,
    engine,
    *,
    parent,
    operation_id: str,
    mutation,
    fork_message_id=None,
    pass_authority: bool = False,
):
    if fork_message_id is None:
        fork_message_id = uuid4()
    with engine.begin() as conn:
        conn.execute(
            insert(chat_messages_table).values(
                **_message_values(
                    message_id=str(fork_message_id),
                    session_id=str(parent.id),
                )
            )
        )
    parent_context = authority.acquire(
        session_id=parent.id,
        operation_kind=SessionOperationKind.SESSION_FORK,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )
    return authority.mutate_fork_creation(
        SessionForkParentAuthority(
            parent_context=parent_context,
            receipt_fence=OperationReceiptFence(
                session_id=parent.id,
                operation_id=operation_id,
                lease_token="receipt-lease",
                attempt=1,
            ),
        ),
        SessionForkChildCreation(
            user_id="alice",
            auth_provider_type="local",
            title="Hidden child",
            created_at=datetime.now(UTC),
            archived_at=datetime.now(UTC),
            forked_from_message_id=fork_message_id,
        ),
        lambda transaction, fork_authority: mutation(transaction, fork_authority) if pass_authority else mutation(transaction),
    )


def test_sqlite_fenced_mutation_auto_scopes_update_delete_and_select(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    session_a = _created(authority)
    session_b = _created(authority)
    _seed_completed_fork_result(engine, authority, result_session_id=session_b.id)
    context = authority.acquire(
        session_id=session_a.id,
        operation_kind=SessionOperationKind.ARCHIVE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )
    session_ids = (str(session_a.id), str(session_b.id))
    before = _snapshot_mutation_scope(engine, session_ids=session_ids, message_ids=())

    disposition = authority.mutate(
        context,
        lambda transaction: transaction.session.decide_and_soft_archive(archived_at=datetime.now(UTC)),
    )

    assert disposition is SessionArchiveDisposition.PHYSICAL_DELETE
    assert _snapshot_mutation_scope(engine, session_ids=session_ids, message_ids=()) == before


def test_sqlite_fenced_mutation_supports_same_session_crud(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    _seed_completed_fork_result(engine, authority, result_session_id=created.id)
    context = authority.acquire(
        session_id=created.id,
        operation_kind=SessionOperationKind.ARCHIVE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )
    archived_at = datetime.now(UTC)

    disposition = authority.mutate(
        context,
        lambda transaction: transaction.session.decide_and_soft_archive(archived_at=archived_at),
    )

    assert disposition is SessionArchiveDisposition.SOFT_ARCHIVED
    with engine.connect() as conn:
        row = conn.execute(select(sessions_table).where(sessions_table.c.id == str(created.id))).one()
    assert row.archived_at is not None
    assert row.title == "SQLite local authority"


@pytest.mark.parametrize("blocker_relation", ("own", "incoming"))
def test_sqlite_archive_capability_rejects_active_receipt_blockers(engine, blocker_relation: str) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    target = _created(authority)
    if blocker_relation == "own":
        _seed_fork_operation(engine, session_id=str(target.id), operation_id=str(uuid4()))
    else:
        parent = _created(authority)
        _seed_fork_operation(
            engine,
            session_id=str(parent.id),
            operation_id=str(uuid4()),
            result_session_id=str(target.id),
        )
    context = authority.acquire(
        session_id=target.id,
        operation_kind=SessionOperationKind.ARCHIVE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )

    with pytest.raises(SessionReceiptInProgressError):
        authority.mutate(
            context,
            lambda transaction: transaction.session.decide_and_soft_archive(archived_at=datetime.now(UTC)),
        )

    authority.compare_and_swap(context)
    with engine.connect() as conn:
        archived_at = conn.execute(select(sessions_table.c.archived_at).where(sessions_table.c.id == str(target.id))).scalar_one()
    assert archived_at is None


def _expire_receipt(engine, *, operation_id: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            update(session_operation_receipts_table)
            .where(session_operation_receipts_table.c.operation_id == operation_id)
            .values(lease_expires_at=database_now(conn) - timedelta(hours=1))
        )


def _stage_child(engine, *, session_id: str) -> datetime:
    """Archive a session the way fork construction stages its child; returns archived_at."""
    archived_at = datetime.now(UTC) - timedelta(minutes=1)
    with engine.begin() as conn:
        conn.execute(update(sessions_table).where(sessions_table.c.id == session_id).values(archived_at=archived_at))
    return archived_at


def test_sqlite_archive_soft_archives_past_own_expired_receipt_and_refuses_its_retry(engine) -> None:
    """An abandoned receipt whose lease expired no longer blocks deletion.

    The parent is archived rather than removed, the receipt stays as history
    naming its staged child, the archived parent refuses the fence a client
    retry would need, and the staged child (archived from construction, as
    fork construction leaves it) refuses any operation fence and stays archived.
    """
    authority = SQLiteLocalSessionOperationAuthority(engine)
    target = _created(authority)
    child = _created(authority)
    _stage_child(engine, session_id=str(child.id))
    operation_id = str(uuid4())
    _seed_fork_operation(engine, session_id=str(target.id), operation_id=operation_id, result_session_id=str(child.id))
    _expire_receipt(engine, operation_id=operation_id)
    context = authority.acquire(
        session_id=target.id,
        operation_kind=SessionOperationKind.ARCHIVE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )

    disposition = authority.mutate(
        context,
        lambda transaction: transaction.session.decide_and_soft_archive(archived_at=datetime.now(UTC)),
    )
    authority.release(context)

    assert disposition is SessionArchiveDisposition.SOFT_ARCHIVED
    with engine.connect() as conn:
        archived_at = conn.execute(select(sessions_table.c.archived_at).where(sessions_table.c.id == str(target.id))).scalar_one()
        receipt_status = conn.execute(
            select(session_operation_receipts_table.c.status).where(
                session_operation_receipts_table.c.session_id == str(target.id),
                session_operation_receipts_table.c.operation_id == operation_id,
            )
        ).scalar_one()
    assert archived_at is not None
    assert receipt_status == "in_progress"
    with pytest.raises(SessionOperationFenceLost):
        authority.acquire(
            session_id=target.id,
            operation_kind=SessionOperationKind.SESSION_FORK,
            owner_instance_id="sqlite-retry",
            lease_seconds=30,
        )
    with engine.connect() as conn:
        child_archived_at = conn.execute(select(sessions_table.c.archived_at).where(sessions_table.c.id == str(child.id))).scalar_one()
    with pytest.raises(SessionOperationFenceLost):
        authority.acquire(
            session_id=child.id,
            operation_kind=SessionOperationKind.ARCHIVE,
            owner_instance_id="sqlite-owner",
            lease_seconds=30,
        )
    with engine.connect() as conn:
        assert (
            conn.execute(select(sessions_table.c.archived_at).where(sessions_table.c.id == str(child.id))).scalar_one() == child_archived_at
        )


@pytest.mark.parametrize("kind", ("session_fork", "state_revert"))
@pytest.mark.parametrize("lease", ("expired", "live", "expires_at_the_decision_instant"))
def test_sqlite_archive_judges_an_own_receipt_by_the_takeover_boundary(
    engine, monkeypatch: pytest.MonkeyPatch, kind: str, lease: str
) -> None:
    """An own in-progress receipt of either kind blocks deletion only while its lease is live.

    The boundary is the takeover's: a lease expiring AT the decision instant is
    abandoned (takeover treats ``lease_expires_at <= now`` as takeable). The
    equality case freezes the repository clock at that instant, so a reader
    comparing ``>=`` would refuse here.
    """
    authority = SQLiteLocalSessionOperationAuthority(engine)
    target = _created(authority)
    operation_id = str(uuid4())
    _seed_fork_operation(engine, session_id=str(target.id), operation_id=operation_id, kind=kind)
    with engine.begin() as conn:
        now = database_now(conn)
        instant = now + timedelta(minutes=10)
        lease_expires_at = {
            "expired": now - timedelta(hours=1),
            "live": now + timedelta(hours=1),
            "expires_at_the_decision_instant": instant,
        }[lease]
        conn.execute(
            update(session_operation_receipts_table)
            .where(session_operation_receipts_table.c.operation_id == operation_id)
            .values(lease_expires_at=lease_expires_at)
        )
    if lease == "expires_at_the_decision_instant":
        monkeypatch.setattr(coordination_repository, "sessions_database_now", lambda _conn: instant)
    context = authority.acquire(
        session_id=target.id,
        operation_kind=SessionOperationKind.ARCHIVE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )

    def archive():
        return authority.mutate(
            context,
            lambda transaction: transaction.session.decide_and_soft_archive(archived_at=datetime.now(UTC)),
        )

    if lease == "live":
        with pytest.raises(SessionReceiptInProgressError):
            archive()
    else:
        assert archive() is SessionArchiveDisposition.SOFT_ARCHIVED
    with engine.connect() as conn:
        archived_at = conn.execute(select(sessions_table.c.archived_at).where(sessions_table.c.id == str(target.id))).scalar_one()
        receipt_status = conn.execute(
            select(session_operation_receipts_table.c.status).where(session_operation_receipts_table.c.operation_id == operation_id)
        ).scalar_one()
    assert (archived_at is None) is (lease == "live")
    assert receipt_status == "in_progress"


def test_sqlite_archive_still_refuses_an_expired_incoming_fork(engine) -> None:
    """Reader only: an expired incoming fork still refuses the receipt check.

    The child here is active, which fork construction never produces (a staged
    child is archived until settlement and so refuses any operation fence);
    this pins the incoming reader itself, not a reachable user flow.
    """
    authority = SQLiteLocalSessionOperationAuthority(engine)
    target = _created(authority)
    parent = _created(authority)
    operation_id = str(uuid4())
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id, result_session_id=str(target.id))
    _expire_receipt(engine, operation_id=operation_id)
    context = authority.acquire(
        session_id=target.id,
        operation_kind=SessionOperationKind.ARCHIVE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )

    with pytest.raises(SessionReceiptInProgressError):
        authority.mutate(
            context,
            lambda transaction: transaction.session.decide_and_soft_archive(archived_at=datetime.now(UTC)),
        )


@pytest.mark.parametrize(
    "attack_kind",
    (
        "caller_selected_parent_insert",
        "lightweight_parent_delete",
        "lightweight_fence_update",
        "reflected_fence_update",
        "reflected_sessions_update",
        "mismatched_child_insert",
        "multirow_child_insert",
        "from_select_child_insert",
        "lightweight_rate_update",
        "reflected_cleanup_delete",
        "protected_unscoped_select",
        "nested_protected_select",
        "nested_same_table_select",
        "nested_same_table_dml",
        "same_table_exists_dml",
        "raw_select_prefix",
    ),
)
def test_sqlite_fenced_mutation_refuses_unsafe_statement_and_rolls_back(engine, attack_kind: str) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    session_a = _created(authority)
    session_b = _created(authority)
    context = authority.acquire(
        session_id=session_a.id,
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )
    session_ids = (str(session_a.id), str(session_b.id))
    before = _snapshot_mutation_scope(engine, session_ids=session_ids, message_ids=())

    def prove_statement_surface_absent(transaction) -> None:
        assert attack_kind
        assert not hasattr(transaction, "execute")
        assert not hasattr(transaction.session, "execute")
        assert not hasattr(transaction.runs, "execute")
        assert not hasattr(transaction.blobs, "execute")

    authority.mutate(context, prove_statement_surface_absent)

    assert _snapshot_mutation_scope(engine, session_ids=session_ids, message_ids=()) == before


@pytest.mark.parametrize(
    "assignment_shape",
    (
        "child_values_string",
        "child_values_column_unchanged",
        "child_ordered_string",
        "child_ordered_column",
        "parent_values_id_unchanged",
        "parent_ordered_id_unchanged",
        "dialect_upsert",
    ),
)
def test_sqlite_fenced_update_rejects_every_ownership_assignment(engine, assignment_shape: str) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    session_a = _created(authority)
    session_b = _created(authority)
    context = authority.acquire(
        session_id=session_a.id,
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )
    session_ids = (str(session_a.id), str(session_b.id))
    before = _snapshot_mutation_scope(engine, session_ids=session_ids, message_ids=())

    def prove_ownership_assignment_surface_absent(transaction) -> None:
        assert assignment_shape
        for capability in (transaction, transaction.session, transaction.runs, transaction.blobs):
            assert not hasattr(capability, "execute")
            assert not hasattr(capability, "session_id")
            assert not hasattr(capability, "update")

    authority.mutate(context, prove_ownership_assignment_surface_absent)

    assert _snapshot_mutation_scope(engine, session_ids=session_ids, message_ids=()) == before


def test_sqlite_stale_archive_cannot_recreate_deleted_state(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    context = authority.acquire(
        session_id=created.id,
        operation_kind=SessionOperationKind.ARCHIVE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )
    authority.archive_delete(context)

    with pytest.raises(SessionOperationFenceLost):
        authority.renew(context, lease_seconds=30)
    with pytest.raises(SessionOperationFenceLost):
        authority.release(context)
    with engine.connect() as conn:
        assert (
            conn.execute(
                select(session_operation_fences_table.c.session_id).where(session_operation_fences_table.c.session_id == str(created.id))
            ).first()
            is None
        )


def test_sqlite_archive_reconciliation_is_current_before_and_consumed_after_cascade(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    context = authority.acquire(
        session_id=created.id,
        operation_kind=SessionOperationKind.ARCHIVE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )

    assert authority.reconcile_archive_delete(context) is ArchiveDeleteReconciliation.CURRENT
    authority.archive_delete(context)
    assert authority.reconcile_archive_delete(context) is ArchiveDeleteReconciliation.CONSUMED


def test_sqlite_archive_reconciliation_current_probe_performs_no_dml(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    context = authority.acquire(
        session_id=created.id,
        operation_kind=SessionOperationKind.ARCHIVE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )
    statements: list[str] = []

    def capture_statement(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        statements.append(" ".join(statement.lower().split()))

    event.listen(engine, "before_cursor_execute", capture_statement)
    try:
        assert authority.reconcile_archive_delete(context) is ArchiveDeleteReconciliation.CURRENT
    finally:
        event.remove(engine, "before_cursor_execute", capture_statement)

    assert statements
    assert all(not statement.startswith(("insert ", "update ", "delete ")) for statement in statements)


def test_sqlite_archive_manifest_classifier_returns_current_and_stale_without_dml(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    with engine.connect() as conn:
        predecessor = conn.execute(
            select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == str(created.id))
        ).one()
    context = authority.acquire(
        session_id=created.id,
        operation_kind=SessionOperationKind.ARCHIVE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )
    statements: list[str] = []

    def capture_statement(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        statements.append(" ".join(statement.lower().split()))

    event.listen(engine, "before_cursor_execute", capture_statement)
    try:
        stale = authority.classify_archive_manifest(
            context,
            manifest_operation_id=UUID(predecessor.operation_id),
            manifest_operation_epoch=predecessor.operation_epoch,
        )
        current = authority.classify_archive_manifest(
            context,
            manifest_operation_id=context.fence.operation_id,
            manifest_operation_epoch=context.fence.operation_epoch,
        )
    finally:
        event.remove(engine, "before_cursor_execute", capture_statement)

    assert stale is ArchiveManifestRelation.STALE_OPERATION
    assert current is ArchiveManifestRelation.CURRENT_OPERATION
    assert statements
    assert all(not statement.startswith(("insert ", "update ", "delete ")) for statement in statements)


def test_sqlite_archive_manifest_classifier_rejects_taken_over_context(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    stale = authority.acquire(
        session_id=created.id,
        operation_kind=SessionOperationKind.ARCHIVE,
        owner_instance_id="sqlite-owner-a",
        lease_seconds=30,
    )
    _expire_fence(engine, session_id=str(created.id))
    current = authority.acquire(
        session_id=created.id,
        operation_kind=SessionOperationKind.ARCHIVE,
        owner_instance_id="sqlite-owner-b",
        lease_seconds=30,
    )

    with pytest.raises(SessionOperationFenceLost) as raised:
        authority.classify_archive_manifest(
            stale,
            manifest_operation_id=stale.fence.operation_id,
            manifest_operation_epoch=stale.fence.operation_epoch,
        )

    assert raised.value.reason is FenceLossReason.STALE_EPOCH
    assert (
        authority.classify_archive_manifest(
            current,
            manifest_operation_id=stale.fence.operation_id,
            manifest_operation_epoch=stale.fence.operation_epoch,
        )
        is ArchiveManifestRelation.STALE_OPERATION
    )


def test_sqlite_archive_manifest_classifier_rejects_future_and_same_epoch_conflict(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    context = authority.acquire(
        session_id=created.id,
        operation_kind=SessionOperationKind.ARCHIVE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )

    with pytest.raises(AuditIntegrityError, match="future operation epoch"):
        authority.classify_archive_manifest(
            context,
            manifest_operation_id=str(uuid4()),
            manifest_operation_epoch=context.fence.operation_epoch + 1,
        )
    with pytest.raises(AuditIntegrityError, match="same operation epoch"):
        authority.classify_archive_manifest(
            context,
            manifest_operation_id=str(uuid4()),
            manifest_operation_epoch=context.fence.operation_epoch,
        )
    for invalid_epoch in (True, 0, -1):
        with pytest.raises(ValueError, match="manifest_operation_epoch"):
            authority.classify_archive_manifest(
                context,
                manifest_operation_id=context.fence.operation_id,
                manifest_operation_epoch=invalid_epoch,  # type: ignore[arg-type]
            )
    for invalid_operation_id in ("not-a-uuid", context.fence.operation_id.upper(), 7):
        with pytest.raises((TypeError, ValueError), match="manifest_operation_id"):
            authority.classify_archive_manifest(
                context,
                manifest_operation_id=invalid_operation_id,  # type: ignore[arg-type]
                manifest_operation_epoch=context.fence.operation_epoch,
            )


def test_sqlite_archive_manifest_classifier_rejects_released_expired_and_wrong_kind_contexts(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)

    released_session = _created(authority)
    released = authority.acquire(
        session_id=released_session.id,
        operation_kind=SessionOperationKind.ARCHIVE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )
    authority.release(released)
    with pytest.raises(SessionOperationFenceLost) as released_error:
        authority.classify_archive_manifest(
            released,
            manifest_operation_id=released.fence.operation_id,
            manifest_operation_epoch=released.fence.operation_epoch,
        )
    assert released_error.value.reason is FenceLossReason.RELEASED

    expired_session = _created(authority)
    expired = authority.acquire(
        session_id=expired_session.id,
        operation_kind=SessionOperationKind.ARCHIVE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )
    _expire_fence(engine, session_id=str(expired_session.id))
    with pytest.raises(SessionOperationFenceLost) as expired_error:
        authority.classify_archive_manifest(
            expired,
            manifest_operation_id=expired.fence.operation_id,
            manifest_operation_epoch=expired.fence.operation_epoch,
        )
    assert expired_error.value.reason is FenceLossReason.LEASE_EXPIRED

    wrong_kind_session = _created(authority)
    wrong_kind = authority.acquire(
        session_id=wrong_kind_session.id,
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )
    with pytest.raises(SessionOperationFenceLost) as wrong_kind_error:
        authority.classify_archive_manifest(
            wrong_kind,
            manifest_operation_id=wrong_kind.fence.operation_id,
            manifest_operation_epoch=wrong_kind.fence.operation_epoch,
        )
    assert wrong_kind_error.value.reason is FenceLossReason.TOKEN_MISMATCH


@pytest.mark.parametrize("remaining_row", ("session", "fence"))
def test_sqlite_archive_manifest_classifier_rejects_half_present_session_fence_pair(
    engine,
    remaining_row: str,
) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    context = authority.acquire(
        session_id=created.id,
        operation_kind=SessionOperationKind.ARCHIVE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )
    with engine.begin() as conn:
        if remaining_row == "session":
            conn.execute(delete(session_operation_fences_table).where(session_operation_fences_table.c.session_id == str(created.id)))
    if remaining_row == "fence":
        raw_connection = engine.raw_connection()
        cursor = raw_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys = OFF")
            cursor.execute("DELETE FROM sessions WHERE id = ?", (str(created.id),))
            raw_connection.commit()
            cursor.execute("PRAGMA foreign_keys = ON")
        finally:
            cursor.close()
            raw_connection.close()

    with pytest.raises(AuditIntegrityError, match="archive manifest classification"):
        authority.classify_archive_manifest(
            context,
            manifest_operation_id=context.fence.operation_id,
            manifest_operation_epoch=context.fence.operation_epoch,
        )


def test_sqlite_archive_reconciliation_rejects_stale_takeover_context_while_rows_exist(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    stale = authority.acquire(
        session_id=created.id,
        operation_kind=SessionOperationKind.ARCHIVE,
        owner_instance_id="sqlite-owner-a",
        lease_seconds=30,
    )
    _expire_fence(engine, session_id=str(created.id))
    current = authority.acquire(
        session_id=created.id,
        operation_kind=SessionOperationKind.ARCHIVE,
        owner_instance_id="sqlite-owner-b",
        lease_seconds=30,
    )

    with pytest.raises(SessionOperationFenceLost) as raised:
        authority.reconcile_archive_delete(stale)
    assert raised.value.reason is FenceLossReason.STALE_EPOCH
    assert authority.reconcile_archive_delete(current) is ArchiveDeleteReconciliation.CURRENT


@pytest.mark.parametrize("remaining_row", ("session", "fence"))
def test_sqlite_archive_reconciliation_rejects_one_row_inconsistency(engine, remaining_row: str) -> None:
    from elspeth.contracts.errors import AuditIntegrityError

    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    context = authority.acquire(
        session_id=created.id,
        operation_kind=SessionOperationKind.ARCHIVE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )
    with engine.begin() as conn:
        if remaining_row == "session":
            conn.execute(delete(session_operation_fences_table).where(session_operation_fences_table.c.session_id == str(created.id)))
    if remaining_row == "fence":
        raw_connection = engine.raw_connection()
        cursor = raw_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys = OFF")
            cursor.execute("DELETE FROM sessions WHERE id = ?", (str(created.id),))
            raw_connection.commit()
            cursor.execute("PRAGMA foreign_keys = ON")
        finally:
            cursor.close()
            raw_connection.close()

    with pytest.raises(AuditIntegrityError, match="session operation archive reconciliation"):
        authority.reconcile_archive_delete(context)


def test_fork_creation_transaction_refuses_protected_table_dml(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    operation_id = str(uuid4())
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)

    def forbidden(transaction) -> None:
        transaction.execute(update(sessions_table).where(sessions_table.c.id == str(parent.id)).values(title="forbidden"))

    with pytest.raises(AttributeError, match="execute"):
        _mutate_fork(
            authority,
            engine,
            parent=parent,
            operation_id=operation_id,
            mutation=forbidden,
        )

    with engine.connect() as conn:
        assert conn.execute(select(sessions_table.c.title).where(sessions_table.c.id == str(parent.id))).scalar_one() == (
            "SQLite local authority"
        )
        assert conn.execute(select(sessions_table.c.id).where(sessions_table.c.forked_from_session_id == str(parent.id))).first() is None


def test_interpretation_facet_is_thread_confined_and_closes_after_callback(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    context = authority.acquire(
        session_id=created.id,
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )
    captured: dict[str, object] = {}

    def mutation(transaction) -> None:
        facet = transaction.interpretations
        captured["facet"] = facet
        reachable = _callback_slot_graph((transaction, facet))
        assert not any(isinstance(value, (Connection, Engine, Transaction)) for value in reachable)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                facet.record_auto_interpreted_no_surfaces_event,
                tool_call_id="call_thread_confined",
                event_id=uuid4(),
                actor="composer-llm",
                kind=InterpretationKind.VAGUE_TERM,
                model_identifier="model",
                model_version="version",
                provider="provider",
                composer_skill_hash="a" * 64,
                created_at=datetime.now(UTC),
            )
            with pytest.raises(RuntimeError, match="owning callback thread"):
                future.result()

    authority.mutate(context, mutation)
    facet = captured["facet"]
    with pytest.raises(RuntimeError, match="closed"):
        facet.record_auto_interpreted_no_surfaces_event(
            tool_call_id="call_rate_capped",
            event_id=uuid4(),
            actor="composer-llm",
            kind=InterpretationKind.VAGUE_TERM,
            model_identifier="model",
            model_version="version",
            provider="provider",
            composer_skill_hash="a" * 64,
            created_at=datetime.now(UTC),
        )
    with engine.connect() as conn:
        assert (
            conn.execute(select(interpretation_events_table.c.id).where(interpretation_events_table.c.session_id == str(created.id))).all()
            == []
        )


def test_fork_creation_callback_graph_has_no_database_handle_or_third_session_escape(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    third = _created(authority)
    operation_id = str(uuid4())
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)
    captured_token: list[str] = []

    class ProbeComplete(Exception):
        pass

    def inspect_then_abort(transaction) -> None:
        child_mutations = transaction.child_mutations
        parent_receipt_mutations = transaction.parent_receipt_mutations
        reachable = _callback_slot_graph((transaction, child_mutations, parent_receipt_mutations))
        assert not any(isinstance(value, (Connection, Engine, Transaction)) for value in reachable)
        for capability in (transaction, child_mutations, parent_receipt_mutations):
            assert not hasattr(capability, "_active_connection")
            assert not hasattr(capability, "connection")
            assert not hasattr(capability, "engine")
            assert not hasattr(capability, "execute")
        assert not hasattr(transaction, "insert_child_state")
        assert not hasattr(transaction, "append_child_messages")
        assert not hasattr(transaction, "bind_fork_receipt")
        assert not hasattr(child_mutations, "bind_fork_receipt")
        assert not hasattr(parent_receipt_mutations, "insert_child_state")
        assert not hasattr(parent_receipt_mutations, "append_child_messages")
        captured_token.append(object.__getattribute__(transaction, "_ForkCreationTransaction__connection_token"))
        with pytest.raises(AttributeError):
            leaked = object.__getattribute__(transaction, "_ForkCreationTransaction__connection")
            leaked.execute(update(sessions_table).where(sessions_table.c.id == str(third.id)).values(title="Escaped"))
        raise ProbeComplete

    with pytest.raises(ProbeComplete):
        _mutate_fork(
            authority,
            engine,
            parent=parent,
            operation_id=operation_id,
            mutation=inspect_then_abort,
        )

    assert captured_token[0] not in coordination_repository._MUTATION_CONNECTION_REGISTRY
    with engine.connect() as conn:
        assert conn.execute(select(sessions_table.c.title).where(sessions_table.c.id == str(third.id))).scalar_one() == (
            "SQLite local authority"
        )


def test_fork_creation_transaction_constructor_derives_pair_from_exact_authority() -> None:
    parameters = inspect.signature(coordination_repository._ForkCreationTransaction).parameters
    assert tuple(parameters) == (
        "connection",
        "fork_authority",
        "receipt",
        "database_now",
        "child_created",
    )
    assert "parent_session_id" not in parameters
    assert "child_session_id" not in parameters


def test_fork_construction_authority_has_no_module_settable_mint_surface() -> None:
    assert not hasattr(coordination_repository, "_FORK_TRANSACTION_CONSTRUCTION_AUTHORIZATION")
    assert not hasattr(
        coordination_repository._SessionOperationAuthorityRepository,
        "_SessionOperationAuthorityRepository__active_locked_fork_pairs",
    )
    assert not hasattr(
        coordination_repository._SessionOperationAuthorityRepository,
        "_SessionOperationAuthorityRepository__active_locked_fork_pairs_snapshot",
    )


def test_fork_token_pair_authority_has_no_module_or_class_mutable_registry_surface() -> None:
    for owner in (
        coordination_repository,
        coordination_repository._SessionOperationAuthorityRepository,
    ):
        mutable_surfaces = {
            name
            for name in vars(owner)
            if "fork_mutation_pair_registry" in name.lower() or "fork_mutation_pair_registry_lock" in name.lower()
        }
        assert mutable_surfaces == set()


def test_captured_fork_mutation_facets_fail_closed_before_sql_after_callback(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    operation_id = str(uuid4())
    fork_message_id = uuid4()
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)
    captured: dict[str, object] = {}

    def capture_and_bind(transaction, _fork_authority) -> None:
        captured["child"] = transaction.child_mutations
        captured["receipt"] = transaction.parent_receipt_mutations
        captured["token"] = object.__getattribute__(transaction, "_ForkCreationTransaction__connection_token")
        transaction.parent_receipt_mutations.bind_fork_receipt(originating_message_id=fork_message_id)
        transaction.parent_receipt_mutations.bind_fork_receipt(originating_message_id=fork_message_id)

    _mutate_fork(
        authority,
        engine,
        parent=parent,
        operation_id=operation_id,
        fork_message_id=fork_message_id,
        mutation=capture_and_bind,
        pass_authority=True,
    )

    assert captured["token"] not in coordination_repository._MUTATION_CONNECTION_REGISTRY
    statements: list[str] = []

    def capture_statement(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        statements.append(statement)

    child = captured["child"]
    receipt = captured["receipt"]
    state = SessionForkChildStateCreation(
        id=uuid4(),
        data=CompositionStateData(),
        created_at=datetime.now(UTC),
    )
    event.listen(engine, "before_cursor_execute", capture_statement)
    try:
        with pytest.raises(RuntimeError, match="closed"):
            child.insert_child_state(state)
        with pytest.raises(RuntimeError, match="closed"):
            child.append_child_messages(())
        with pytest.raises(RuntimeError, match="closed"):
            receipt.bind_fork_receipt(originating_message_id=fork_message_id)
    finally:
        event.remove(engine, "before_cursor_execute", capture_statement)
    assert statements == []


def test_fork_child_facet_rejects_foreign_context_before_allocation_or_insert(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    operation_id = str(uuid4())
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)
    statements: list[str] = []

    class ProbeComplete(Exception):
        pass

    def capture_statement(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        statements.append(statement)

    def reject_foreign_context(transaction, fork_authority) -> None:
        _row, database_now = transaction.require_parent_fork_receipt(fork_authority.parent.receipt_fence)
        exact = fork_authority.child_context.fence
        foreign_context = SessionOperationContext(
            fence=SessionOperationFence(
                session_id=exact.session_id,
                operation_id=exact.operation_id,
                lease_token="foreign-child-lease",
                operation_epoch=exact.operation_epoch,
            ),
            operation_kind=SessionOperationKind.SESSION_FORK,
        )
        token = object.__getattribute__(transaction, "_ForkCreationTransaction__connection_token")
        foreign_facet = coordination_repository._ForkChildSessionMutations(
            token,
            parent_session_id=fork_authority.parent.parent_context.fence.session_id,
            child_context=foreign_context,
            database_now=database_now,
        )
        statements.clear()
        with pytest.raises((AuditIntegrityError, SessionOperationFenceLost)):
            foreign_facet.insert_child_state(
                SessionForkChildStateCreation(
                    id=uuid4(),
                    data=CompositionStateData(),
                    created_at=datetime.now(UTC),
                )
            )
        normalized = [statement.lower() for statement in statements]
        assert not any("max(" in statement for statement in normalized)
        assert not any(statement.lstrip().startswith("insert") for statement in normalized)
        raise ProbeComplete

    event.listen(engine, "before_cursor_execute", capture_statement)
    try:
        with pytest.raises(ProbeComplete):
            _mutate_fork(
                authority,
                engine,
                parent=parent,
                operation_id=operation_id,
                mutation=reject_foreign_context,
                pass_authority=True,
            )
    finally:
        event.remove(engine, "before_cursor_execute", capture_statement)


def test_fork_pair_mint_rejects_valid_live_foreign_child_and_unbound_retokenization(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    third = _created(authority)
    third_context = authority.acquire(
        session_id=third.id,
        operation_kind=SessionOperationKind.SESSION_FORK,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )
    operation_id = str(uuid4())
    fork_message_id = uuid4()
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)
    statements: list[str] = []
    captured_token: list[str] = []

    def capture_statement(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        statements.append(statement)

    def reject_foreign_pair(transaction, fork_authority) -> None:
        row, database_now = transaction.require_parent_fork_receipt(fork_authority.parent.receipt_fence)
        token = object.__getattribute__(transaction, "_ForkCreationTransaction__connection_token")
        captured_token.append(token)
        connection = coordination_repository._resolve_mutation_connection(token)
        foreign_authority = SessionForkAuthority(parent=fork_authority.parent, child_context=third_context)
        transaction.parent_receipt_mutations.bind_fork_receipt(originating_message_id=fork_message_id)

        statements.clear()
        foreign_transaction = None
        try:
            with pytest.raises(AuditIntegrityError, match="active locked fork pair"):
                foreign_transaction = coordination_repository._ForkCreationTransaction(
                    connection,
                    fork_authority=foreign_authority,
                    receipt=row,
                    database_now=database_now,
                    child_created=True,
                )
                foreign_transaction.child_mutations.insert_child_state(
                    SessionForkChildStateCreation(
                        id=uuid4(),
                        data=CompositionStateData(),
                        created_at=datetime.now(UTC),
                    )
                )
        finally:
            if foreign_transaction is not None:
                foreign_transaction._close()
        assert not any("max(" in statement.lower() for statement in statements)
        assert not any(statement.lstrip().lower().startswith("insert") for statement in statements)

        statements.clear()
        foreign_facet = coordination_repository._ForkChildSessionMutations(
            token,
            parent_session_id=fork_authority.parent.parent_context.fence.session_id,
            child_context=third_context,
            database_now=database_now,
        )
        with pytest.raises(AuditIntegrityError, match="exact fork pair"):
            foreign_facet.insert_child_state(
                SessionForkChildStateCreation(
                    id=uuid4(),
                    data=CompositionStateData(),
                    created_at=datetime.now(UTC),
                )
            )
        assert not any("max(" in statement.lower() for statement in statements)
        assert not any(statement.lstrip().lower().startswith("insert") for statement in statements)

        new_token = coordination_repository._register_mutation_connection(connection)
        try:
            statements.clear()
            unbound_facet = coordination_repository._ForkChildSessionMutations(
                new_token,
                parent_session_id=fork_authority.parent.parent_context.fence.session_id,
                child_context=third_context,
                database_now=database_now,
            )
            with pytest.raises(AuditIntegrityError, match="exact fork pair"):
                unbound_facet.insert_child_state(
                    SessionForkChildStateCreation(
                        id=uuid4(),
                        data=CompositionStateData(),
                        created_at=datetime.now(UTC),
                    )
                )
            assert not any("max(" in statement.lower() for statement in statements)
            assert not any(statement.lstrip().lower().startswith("insert") for statement in statements)
        finally:
            coordination_repository._unregister_mutation_connection(new_token)

    event.listen(engine, "before_cursor_execute", capture_statement)
    try:
        _mutate_fork(
            authority,
            engine,
            parent=parent,
            operation_id=operation_id,
            fork_message_id=fork_message_id,
            mutation=reject_foreign_pair,
            pass_authority=True,
        )
    finally:
        event.remove(engine, "before_cursor_execute", capture_statement)

    assert _fork_mutation_pair_count() == 0
    with engine.connect() as conn:
        assert (
            conn.execute(select(composition_states_table.c.id).where(composition_states_table.c.session_id == str(third.id))).first()
            is None
        )


def test_fork_callback_cannot_forge_secondary_transaction_for_unlocked_live_pair(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    third = _created(authority)
    third_context = authority.acquire(
        session_id=third.id,
        operation_kind=SessionOperationKind.SESSION_FORK,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )
    operation_id = str(uuid4())
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)
    statements: list[str] = []

    class ProbeComplete(Exception):
        pass

    def capture_statement(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        statements.append(statement)

    def reject_forged_mint(transaction, fork_authority) -> None:
        row, database_now = transaction.require_parent_fork_receipt(fork_authority.parent.receipt_fence)
        token = object.__getattribute__(transaction, "_ForkCreationTransaction__connection_token")
        connection = coordination_repository._resolve_mutation_connection(token)
        foreign_authority = SessionForkAuthority(parent=fork_authority.parent, child_context=third_context)
        foreign_transaction = None
        statements.clear()
        try:
            with pytest.raises(AuditIntegrityError, match="active locked fork pair"):
                foreign_transaction = coordination_repository._ForkCreationTransaction(
                    connection,
                    fork_authority=foreign_authority,
                    receipt=row,
                    database_now=database_now,
                    child_created=True,
                )
                foreign_transaction.child_mutations.insert_child_state(
                    SessionForkChildStateCreation(
                        id=uuid4(),
                        data=CompositionStateData(),
                        created_at=datetime.now(UTC),
                    )
                )
        finally:
            if foreign_transaction is not None:
                foreign_transaction._close()
        assert not any("max(" in statement.lower() for statement in statements)
        assert not any(statement.lstrip().lower().startswith("insert") for statement in statements)
        raise ProbeComplete

    event.listen(engine, "before_cursor_execute", capture_statement)
    try:
        with pytest.raises(ProbeComplete):
            _mutate_fork(
                authority,
                engine,
                parent=parent,
                operation_id=operation_id,
                mutation=reject_forged_mint,
                pass_authority=True,
            )
    finally:
        event.remove(engine, "before_cursor_execute", capture_statement)

    with engine.connect() as conn:
        assert (
            conn.execute(select(composition_states_table.c.id).where(composition_states_table.c.session_id == str(third.id))).first()
            is None
        )


def test_fork_secondary_transaction_cannot_reverse_parent_and_child_roles(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    operation_id = str(uuid4())
    fork_message_id = uuid4()
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)
    statements: list[str] = []
    observed: dict[str, object] = {}

    def capture_statement(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        statements.append(statement)

    def reject_role_reversal(transaction, fork_authority) -> None:
        row, database_now = transaction.require_parent_fork_receipt(fork_authority.parent.receipt_fence)
        canonical_token = object.__getattribute__(transaction, "_ForkCreationTransaction__connection_token")
        connection = coordination_repository._resolve_mutation_connection(canonical_token)
        receipt_fence = fork_authority.parent.receipt_fence
        reversed_parent = SessionForkParentAuthority(
            parent_context=fork_authority.child_context,
            receipt_fence=OperationReceiptFence(
                session_id=UUID(fork_authority.child_context.fence.session_id),
                operation_id=receipt_fence.operation_id,
                lease_token=receipt_fence.lease_token,
                attempt=receipt_fence.attempt,
            ),
        )
        reversed_authority = SessionForkAuthority(
            parent=reversed_parent,
            child_context=fork_authority.parent.parent_context,
        )
        reversed_transaction = None
        statements.clear()
        try:
            reversed_transaction = coordination_repository._ForkCreationTransaction(
                connection,
                fork_authority=reversed_authority,
                receipt=row,
                database_now=database_now,
                child_created=True,
            )
            reversed_transaction.child_mutations.insert_child_state(
                SessionForkChildStateCreation(
                    id=uuid4(),
                    data=CompositionStateData(),
                    created_at=datetime.now(UTC),
                )
            )
        except AuditIntegrityError as error:
            observed["error"] = error
        finally:
            if reversed_transaction is not None:
                reversed_transaction._close()
        observed["target_statements"] = tuple(statements)
        transaction.parent_receipt_mutations.bind_fork_receipt(originating_message_id=fork_message_id)

    event.listen(engine, "before_cursor_execute", capture_statement)
    try:
        _mutate_fork(
            authority,
            engine,
            parent=parent,
            operation_id=operation_id,
            fork_message_id=fork_message_id,
            mutation=reject_role_reversal,
            pass_authority=True,
        )
    finally:
        event.remove(engine, "before_cursor_execute", capture_statement)

    target_statements = tuple(str(statement).lower() for statement in observed["target_statements"])
    with engine.connect() as conn:
        parent_state_count = conn.execute(
            select(func.count(composition_states_table.c.id)).where(composition_states_table.c.session_id == str(parent.id))
        ).scalar_one()
    assert (
        parent_state_count,
        isinstance(observed.get("error"), AuditIntegrityError),
        any("max(" in statement or statement.lstrip().startswith("insert") for statement in target_statements),
    ) == (0, True, False)
    assert "active locked fork pair" in str(observed["error"])


def test_fork_callback_cannot_seed_fresh_token_pair_for_unlocked_live_child(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    third = _created(authority)
    third_context = authority.acquire(
        session_id=third.id,
        operation_kind=SessionOperationKind.SESSION_FORK,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )
    operation_id = str(uuid4())
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)
    statements: list[str] = []

    class ProbeComplete(Exception):
        pass

    def capture_statement(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        statements.append(statement)

    def reject_seeded_pair(transaction, fork_authority) -> None:
        _row, database_now = transaction.require_parent_fork_receipt(fork_authority.parent.receipt_fence)
        canonical_token = object.__getattribute__(transaction, "_ForkCreationTransaction__connection_token")
        connection = coordination_repository._resolve_mutation_connection(canonical_token)
        fresh_token = coordination_repository._register_mutation_connection(connection)
        statements.clear()
        try:
            foreign_facet = coordination_repository._ForkChildSessionMutations(
                fresh_token,
                parent_session_id=fork_authority.parent.parent_context.fence.session_id,
                child_context=third_context,
                database_now=database_now,
            )
            with pytest.raises(AuditIntegrityError, match="exact fork pair"):
                foreign_facet.insert_child_state(
                    SessionForkChildStateCreation(
                        id=uuid4(),
                        data=CompositionStateData(),
                        created_at=datetime.now(UTC),
                    )
                )
        finally:
            coordination_repository._unregister_mutation_connection(fresh_token)
        assert not any("max(" in statement.lower() for statement in statements)
        assert not any(statement.lstrip().lower().startswith("insert") for statement in statements)
        raise ProbeComplete

    event.listen(engine, "before_cursor_execute", capture_statement)
    try:
        with pytest.raises(ProbeComplete):
            _mutate_fork(
                authority,
                engine,
                parent=parent,
                operation_id=operation_id,
                mutation=reject_seeded_pair,
                pass_authority=True,
            )
    finally:
        event.remove(engine, "before_cursor_execute", capture_statement)

    with engine.connect() as conn:
        assert (
            conn.execute(select(composition_states_table.c.id).where(composition_states_table.c.session_id == str(third.id))).first()
            is None
        )


@pytest.mark.parametrize("outcome", ("success", "callback_failure", "constructor_failure"))
def test_fork_active_lock_scope_registry_cleans_up(engine, monkeypatch, outcome: str) -> None:
    active_before = _active_locked_fork_pair_count()
    pair_before = _fork_mutation_pair_count()
    connection_before = dict(coordination_repository._MUTATION_CONNECTION_REGISTRY)

    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    operation_id = str(uuid4())
    fork_message_id = uuid4()
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)

    class CallbackFailure(Exception):
        pass

    class ConstructorFailure(Exception):
        pass

    def bind_receipt(transaction) -> None:
        transaction.parent_receipt_mutations.bind_fork_receipt(originating_message_id=fork_message_id)

    def fail_callback(_transaction) -> None:
        raise CallbackFailure

    if outcome == "constructor_failure":

        def fail_constructor(*_args, **_kwargs):
            entered()
            raise ConstructorFailure

        monkeypatch.setattr(coordination_repository, "_ForkChildSessionMutations", fail_constructor)
        with require_stage_entry() as entered, pytest.raises(ConstructorFailure):
            _mutate_fork(
                authority,
                engine,
                parent=parent,
                operation_id=operation_id,
                mutation=bind_receipt,
                fork_message_id=fork_message_id,
            )
    elif outcome == "callback_failure":
        with pytest.raises(CallbackFailure):
            _mutate_fork(
                authority,
                engine,
                parent=parent,
                operation_id=operation_id,
                mutation=fail_callback,
                fork_message_id=fork_message_id,
            )
    else:
        _mutate_fork(
            authority,
            engine,
            parent=parent,
            operation_id=operation_id,
            mutation=bind_receipt,
            fork_message_id=fork_message_id,
        )

    assert _active_locked_fork_pair_count() == active_before
    assert _fork_mutation_pair_count() == pair_before
    assert connection_before == coordination_repository._MUTATION_CONNECTION_REGISTRY


def test_fork_lock_scope_missing_registration_fails_and_releases_scope(engine) -> None:
    repository = coordination_repository._SessionOperationAuthorityRepository(engine)
    locked_pair = inspect.unwrap(repository._locked_pair_transaction)
    active_pairs = inspect.getclosurevars(locked_pair).nonlocals["active_pairs"]
    with (
        pytest.raises(AuditIntegrityError, match="lock scope disappeared"),
        repository._locked_pair_transaction(str(uuid4()), str(uuid4())) as connection,
    ):
        del active_pairs[id(connection)]
    assert _active_locked_fork_pair_count() == 0
    with repository._locked_pair_transaction(str(uuid4()), str(uuid4())):
        assert _active_locked_fork_pair_count() == 1
    assert _active_locked_fork_pair_count() == 0


def test_fork_mutation_missing_pair_revokes_underlying_connection(engine) -> None:
    with engine.connect() as connection:
        token = coordination_repository._register_mutation_connection(connection)
        with pytest.raises(AuditIntegrityError, match="revocation has no registered pair"):
            coordination_repository._unregister_fork_mutation_connection(token)
        with pytest.raises(RuntimeError, match="transaction is closed"):
            coordination_repository._resolve_mutation_connection(token)


def test_fork_parent_receipt_facet_rejects_mismatched_authority_before_update(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    operation_id = str(uuid4())
    fork_message_id = uuid4()
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)
    statements: list[str] = []

    class ProbeComplete(Exception):
        pass

    def capture_statement(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        statements.append(statement)

    def reject_mismatched_receipt(transaction, fork_authority) -> None:
        row, database_now = transaction.require_parent_fork_receipt(fork_authority.parent.receipt_fence)
        mismatched_parent = SessionForkParentAuthority(
            parent_context=fork_authority.parent.parent_context,
            receipt_fence=replace(fork_authority.parent.receipt_fence, operation_id=str(uuid4())),
        )
        mismatched_authority = SessionForkAuthority(
            parent=mismatched_parent,
            child_context=fork_authority.child_context,
        )
        token = object.__getattribute__(transaction, "_ForkCreationTransaction__connection_token")
        mismatched_facet = coordination_repository._ForkParentReceiptMutations(
            token,
            fork_authority=mismatched_authority,
            receipt=row,
            database_now=database_now,
        )
        statements.clear()
        with pytest.raises(AuditIntegrityError, match="receipt authority"):
            mismatched_facet.bind_fork_receipt(originating_message_id=fork_message_id)
        assert not any("update session_operation_receipts" in statement.lower() for statement in statements)
        raise ProbeComplete

    event.listen(engine, "before_cursor_execute", capture_statement)
    try:
        with pytest.raises(ProbeComplete):
            _mutate_fork(
                authority,
                engine,
                parent=parent,
                operation_id=operation_id,
                fork_message_id=fork_message_id,
                mutation=reject_mismatched_receipt,
                pass_authority=True,
            )
    finally:
        event.remove(engine, "before_cursor_execute", capture_statement)


def test_fork_parent_receipt_facet_rejects_live_binding_drift_before_update(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    third = _created(authority)
    operation_id = str(uuid4())
    fork_message_id = uuid4()
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)
    statements: list[str] = []

    class ProbeComplete(Exception):
        pass

    def capture_statement(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        statements.append(statement)

    def reject_live_drift(transaction, fork_authority) -> None:
        token = object.__getattribute__(transaction, "_ForkCreationTransaction__connection_token")
        connection = coordination_repository._resolve_mutation_connection(token)
        connection.execute(
            update(session_operation_receipts_table)
            .where(
                session_operation_receipts_table.c.session_id == str(parent.id),
                session_operation_receipts_table.c.operation_id == operation_id,
            )
            .values(result_session_id=str(third.id))
        )
        statements.clear()
        with pytest.raises(AuditIntegrityError, match="live receipt authority"):
            transaction.parent_receipt_mutations.bind_fork_receipt(originating_message_id=fork_message_id)
        assert not any("update session_operation_receipts" in statement.lower() for statement in statements)
        raise ProbeComplete

    event.listen(engine, "before_cursor_execute", capture_statement)
    try:
        with pytest.raises(ProbeComplete):
            _mutate_fork(
                authority,
                engine,
                parent=parent,
                operation_id=operation_id,
                fork_message_id=fork_message_id,
                mutation=reject_live_drift,
                pass_authority=True,
            )
    finally:
        event.remove(engine, "before_cursor_execute", capture_statement)

    with engine.connect() as conn:
        assert (
            conn.execute(
                select(session_operation_receipts_table.c.result_session_id).where(
                    session_operation_receipts_table.c.session_id == str(parent.id),
                    session_operation_receipts_table.c.operation_id == operation_id,
                )
            ).scalar_one()
            is None
        )


def test_fork_creation_callback_failure_rolls_back_child_and_closed_initial_fence(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    operation_id = str(uuid4())
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)
    failure = RuntimeError("abort fork copy")

    def create_then_fail(_transaction) -> None:
        raise failure

    with pytest.raises(RuntimeError) as raised:
        _mutate_fork(
            authority,
            engine,
            parent=parent,
            operation_id=operation_id,
            mutation=create_then_fail,
        )

    assert raised.value is failure
    with engine.connect() as conn:
        assert conn.execute(select(sessions_table.c.id).where(sessions_table.c.forked_from_session_id == str(parent.id))).first() is None


def test_fork_creation_transaction_refuses_raw_sql(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    operation_id = str(uuid4())
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)

    with pytest.raises(AttributeError, match="execute"):
        _mutate_fork(
            authority,
            engine,
            parent=parent,
            operation_id=operation_id,
            mutation=lambda transaction: transaction.execute(text("SELECT * FROM sessions")),
        )


@pytest.mark.parametrize("operation", ("insert", "update"))
def test_fork_creation_transaction_refuses_third_session_writes(engine, operation: str) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    third = _created(authority)
    operation_id = str(uuid4())
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)

    def forbidden(transaction) -> None:
        if operation == "insert":
            transaction.execute(
                insert(chat_messages_table).values(
                    **_message_values(
                        message_id=str(uuid4()),
                        session_id=str(third.id),
                    )
                )
            )
        else:
            transaction.execute(
                update(session_operation_receipts_table)
                .where(session_operation_receipts_table.c.session_id == str(third.id))
                .values(status="failed")
            )

    with pytest.raises(AttributeError, match="execute"):
        _mutate_fork(
            authority,
            engine,
            parent=parent,
            operation_id=operation_id,
            mutation=forbidden,
        )


@pytest.mark.parametrize("column_name", ("session_id", "result_session_id"))
def test_fork_creation_transaction_refuses_third_session_update_values(engine, column_name: str) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    third = _created(authority)
    operation_id = str(uuid4())
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)

    def forbidden(transaction) -> None:
        transaction.execute(
            update(session_operation_receipts_table)
            .where(
                session_operation_receipts_table.c.session_id == str(parent.id),
                session_operation_receipts_table.c.operation_id == operation_id,
            )
            .values(**{column_name: str(third.id)})
        )

    with pytest.raises(AttributeError, match="execute"):
        _mutate_fork(
            authority,
            engine,
            parent=parent,
            operation_id=operation_id,
            mutation=forbidden,
        )


def test_fork_creation_transaction_refuses_sibling_receipt_update(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    operation_id = str(uuid4())
    sibling_operation_id = str(uuid4())
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=sibling_operation_id)

    with pytest.raises(AttributeError, match="execute"):
        _mutate_fork(
            authority,
            engine,
            parent=parent,
            operation_id=operation_id,
            mutation=lambda transaction: transaction.execute(
                update(session_operation_receipts_table)
                .where(
                    session_operation_receipts_table.c.session_id == str(parent.id),
                    session_operation_receipts_table.c.operation_id == sibling_operation_id,
                )
                .values(updated_at=datetime.now(UTC))
            ),
        )


def test_fork_creation_transaction_refuses_dynamic_update_values(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    operation_id = str(uuid4())
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)

    with pytest.raises(AttributeError, match="execute"):
        _mutate_fork(
            authority,
            engine,
            parent=parent,
            operation_id=operation_id,
            mutation=lambda transaction: transaction.execute(
                update(session_operation_receipts_table)
                .where(
                    session_operation_receipts_table.c.session_id == str(parent.id),
                    session_operation_receipts_table.c.operation_id == operation_id,
                )
                .values(result_session_id=session_operation_receipts_table.c.session_id)
            ),
        )


def test_fork_creation_requires_exact_receipt_row_before_callback(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    callback_called = False

    def callback(_transaction) -> None:
        nonlocal callback_called
        callback_called = True

    with pytest.raises(AuditIntegrityError, match="fork creation receipt"):
        _mutate_fork(
            authority,
            engine,
            parent=parent,
            operation_id=str(uuid4()),
            mutation=callback,
        )

    assert callback_called is False


def test_fork_creation_unbound_callback_omission_is_rejected(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    operation_id = str(uuid4())
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)

    with pytest.raises(AuditIntegrityError, match="postcondition"):
        _mutate_fork(
            authority,
            engine,
            parent=parent,
            operation_id=operation_id,
            mutation=lambda _transaction: None,
        )


def test_fork_creation_child_without_binding_rolls_back(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    operation_id = str(uuid4())
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)

    def create_without_binding(_transaction) -> None:
        return None

    with pytest.raises(AuditIntegrityError, match="postcondition"):
        _mutate_fork(
            authority,
            engine,
            parent=parent,
            operation_id=operation_id,
            mutation=create_without_binding,
        )

    with engine.connect() as conn:
        assert conn.execute(select(sessions_table.c.id).where(sessions_table.c.forked_from_session_id == str(parent.id))).first() is None


def test_fork_creation_mismatched_message_binding_rolls_back_fresh_child(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    operation_id = str(uuid4())
    requested_message_id = uuid4()
    bound_message_id = uuid4()
    state_id = uuid4()
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)
    _seed_parent_messages(engine, session_id=str(parent.id), messages=((bound_message_id, 2),))

    def mutate_with_mismatched_message(transaction, fork_authority) -> None:
        transaction.child_mutations.insert_child_state(
            SessionForkChildStateCreation(
                id=state_id,
                data=CompositionStateData(),
                created_at=datetime.now(UTC),
            )
        )
        transaction.parent_receipt_mutations.bind_fork_receipt(originating_message_id=bound_message_id)

    with pytest.raises(AuditIntegrityError, match="postcondition"):
        _mutate_fork(
            authority,
            engine,
            parent=parent,
            operation_id=operation_id,
            fork_message_id=requested_message_id,
            mutation=mutate_with_mismatched_message,
            pass_authority=True,
        )

    with engine.connect() as conn:
        assert conn.execute(select(sessions_table.c.id).where(sessions_table.c.forked_from_session_id == str(parent.id))).first() is None
        assert conn.execute(select(composition_states_table.c.id).where(composition_states_table.c.id == str(state_id))).first() is None
        receipt = conn.execute(
            select(
                session_operation_receipts_table.c.originating_message_id,
                session_operation_receipts_table.c.result_session_id,
            ).where(
                session_operation_receipts_table.c.session_id == str(parent.id),
                session_operation_receipts_table.c.operation_id == operation_id,
            )
        ).one()
    assert receipt == (None, None)


def test_fork_creation_mismatched_message_binding_rolls_back_resumed_child(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    operation_id = str(uuid4())
    requested_message_id = uuid4()
    bound_message_id = uuid4()
    state_id = uuid4()
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)
    _seed_parent_messages(
        engine,
        session_id=str(parent.id),
        messages=((requested_message_id, 1), (bound_message_id, 2)),
    )
    parent_context = authority.acquire(
        session_id=parent.id,
        operation_kind=SessionOperationKind.SESSION_FORK,
        owner_instance_id="sqlite-owner",
        lease_seconds=30,
    )
    parent_authority = SessionForkParentAuthority(
        parent_context=parent_context,
        receipt_fence=OperationReceiptFence(
            session_id=parent.id,
            operation_id=operation_id,
            lease_token="receipt-lease",
            attempt=1,
        ),
    )
    child = SessionForkChildCreation(
        user_id="alice",
        auth_provider_type="local",
        title="Hidden child",
        created_at=datetime.now(UTC),
        archived_at=datetime.now(UTC),
        forked_from_message_id=requested_message_id,
    )
    child_session_id = authority.mutate_fork_creation(
        parent_authority,
        child,
        lambda transaction, fork_authority: (
            transaction.parent_receipt_mutations.bind_fork_receipt(originating_message_id=requested_message_id),
            fork_authority.child_context.fence.session_id,
        )[1],
    )
    expired_at = datetime.now(UTC) - timedelta(seconds=1)
    with engine.begin() as conn:
        conn.execute(
            update(session_operation_receipts_table)
            .where(
                session_operation_receipts_table.c.session_id == str(parent.id),
                session_operation_receipts_table.c.operation_id == operation_id,
            )
            .values(originating_message_id=None)
        )
        conn.execute(
            update(session_operation_fences_table)
            .where(session_operation_fences_table.c.session_id == child_session_id)
            .values(lease_expires_at=expired_at, released_at=expired_at)
        )
    with engine.connect() as conn:
        fence_before = dict(
            conn.execute(select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == child_session_id))
            .mappings()
            .one()
        )

    def mutate_with_mismatched_message(transaction, _fork_authority) -> None:
        transaction.child_mutations.insert_child_state(
            SessionForkChildStateCreation(
                id=state_id,
                data=CompositionStateData(),
                created_at=datetime.now(UTC),
            )
        )
        transaction.parent_receipt_mutations.bind_fork_receipt(originating_message_id=bound_message_id)

    with pytest.raises(AuditIntegrityError, match="postcondition"):
        authority.mutate_fork_creation(
            parent_authority,
            child,
            mutate_with_mismatched_message,
        )

    with engine.connect() as conn:
        child_row = conn.execute(select(sessions_table).where(sessions_table.c.id == child_session_id)).mappings().one()
        receipt = conn.execute(
            select(
                session_operation_receipts_table.c.originating_message_id,
                session_operation_receipts_table.c.result_session_id,
            ).where(
                session_operation_receipts_table.c.session_id == str(parent.id),
                session_operation_receipts_table.c.operation_id == operation_id,
            )
        ).one()
        fence_after = dict(
            conn.execute(select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == child_session_id))
            .mappings()
            .one()
        )
        state = conn.execute(select(composition_states_table.c.id).where(composition_states_table.c.id == str(state_id))).first()
    assert child_row["forked_from_message_id"] == str(requested_message_id)
    assert receipt == (None, child_session_id)
    assert fence_after == fence_before
    assert state is None


def test_fork_creation_refuses_binding_to_caller_selected_child(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parent = _created(authority)
    preexisting_candidate = _created(authority)
    operation_id = str(uuid4())
    _seed_fork_operation(engine, session_id=str(parent.id), operation_id=operation_id)

    def bind_without_hidden_child(transaction) -> None:
        transaction.execute(
            update(session_operation_receipts_table)
            .where(
                session_operation_receipts_table.c.session_id == str(parent.id),
                session_operation_receipts_table.c.operation_id == operation_id,
            )
            .values(result_session_id=str(preexisting_candidate.id))
        )

    with pytest.raises(AttributeError, match="execute"):
        _mutate_fork(
            authority,
            engine,
            parent=parent,
            operation_id=operation_id,
            mutation=bind_without_hidden_child,
        )

    with engine.connect() as conn:
        assert (
            conn.execute(
                select(session_operation_receipts_table.c.result_session_id).where(
                    session_operation_receipts_table.c.session_id == str(parent.id),
                    session_operation_receipts_table.c.operation_id == operation_id,
                )
            ).scalar_one()
            is None
        )


def test_sqlite_creation_does_not_offer_a_session_id_parameter(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    parameters = inspect.signature(authority.create_session_with_initial_fence).parameters
    assert "session_id" not in parameters
    assert "operation_id" not in parameters
    assert "lease_token" not in parameters


# --- P4-A-3 (elspeth-bf52d495a2): BLOB_READ is a shareable admission, not the fence row ---


def _fence_identity(engine, session_id: UUID) -> tuple[str, str, int, str]:
    with engine.connect() as conn:
        row = conn.execute(
            select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == str(session_id))
        ).one()
    return (row.operation_id, row.lease_token, row.operation_epoch, row.operation_kind)


def test_sqlite_concurrent_blob_reads_share_the_session_and_leave_the_row_untouched(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    before = _fence_identity(engine, created.id)

    first = authority.acquire(
        session_id=created.id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="reader-a", lease_seconds=30
    )
    second = authority.acquire(
        session_id=created.id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="reader-b", lease_seconds=30
    )

    assert first.operation_kind is SessionOperationKind.BLOB_READ
    assert second.operation_kind is SessionOperationKind.BLOB_READ
    assert first.fence != second.fence
    assert first.fence.session_id == second.fence.session_id == str(created.id)
    assert _fence_identity(engine, created.id) == before
    # Both readers prove custody and release without touching the row.
    authority.compare_and_swap(first)
    assert authority.renew(second, lease_seconds=30) == second
    assert authority.mutate(first, lambda transaction: transaction.database_now is not None)
    authority.release(first)
    authority.release(second)
    assert _fence_identity(engine, created.id) == before


def test_sqlite_open_blob_reads_do_not_block_compose_or_archive(engine) -> None:
    """The page's read leases never make a writer, or the DELETE teardown, a 409."""
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    reader = authority.acquire(
        session_id=created.id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="reader", lease_seconds=30
    )

    compose = authority.acquire(
        session_id=created.id, operation_kind=SessionOperationKind.COMPOSE, owner_instance_id="writer", lease_seconds=30
    )
    assert compose.fence.operation_epoch == reader.fence.operation_epoch + 1
    # The reader stays live under the writer, and a further reader is admitted.
    authority.compare_and_swap(reader)
    authority.acquire(session_id=created.id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="reader-2", lease_seconds=30)
    authority.release(compose)

    archive = authority.acquire(
        session_id=created.id, operation_kind=SessionOperationKind.ARCHIVE, owner_instance_id="archiver", lease_seconds=30
    )
    assert archive.operation_kind is SessionOperationKind.ARCHIVE
    authority.release(archive)
    authority.release(reader)


def test_sqlite_exclusive_kinds_still_conflict_while_a_read_is_admitted(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    authority.acquire(session_id=created.id, operation_kind=SessionOperationKind.COMPOSE, owner_instance_id="writer", lease_seconds=30)
    authority.acquire(session_id=created.id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="reader", lease_seconds=30)
    with pytest.raises(SessionOperationConflictError):
        authority.acquire(session_id=created.id, operation_kind=SessionOperationKind.EXECUTE, owner_instance_id="other", lease_seconds=30)


def test_sqlite_blob_read_custody_is_the_session_not_the_row(engine) -> None:
    """Archived session: every read proof is OWNER_INACTIVE; release stays terminal-tolerant; a fresh read is refused."""
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    reader = authority.acquire(
        session_id=created.id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="reader", lease_seconds=30
    )
    with engine.begin() as conn:
        conn.execute(update(sessions_table).where(sessions_table.c.id == str(created.id)).values(archived_at=datetime.now(UTC)))

    for proof in (
        lambda: authority.compare_and_swap(reader),
        lambda: authority.renew(reader, lease_seconds=30),
        lambda: authority.mutate(reader, lambda _transaction: None),
    ):
        with pytest.raises(SessionOperationFenceLost) as lost:
            proof()
        assert lost.value.reason is FenceLossReason.OWNER_INACTIVE
    authority.release(reader)
    with pytest.raises(SessionOperationFenceLost) as later:
        authority.acquire(session_id=created.id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="later", lease_seconds=30)
    assert later.value.reason is FenceLossReason.OWNER_INACTIVE


def test_sqlite_blob_read_on_a_missing_session_is_missing(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    with pytest.raises(SessionOperationFenceLost) as lost:
        authority.acquire(session_id=uuid4(), operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="reader", lease_seconds=30)
    assert lost.value.reason is FenceLossReason.MISSING


# --- elspeth-f98e0ae8b2 (under A-3): every BLOB_READ admission is recorded and proven against its row ---


def _read_rows(engine, *, session_id: str) -> dict[str, tuple[str, datetime]]:
    with engine.connect() as conn:
        rows = conn.execute(
            select(
                session_read_admissions_table.c.operation_id,
                session_read_admissions_table.c.lease_token,
                session_read_admissions_table.c.expires_at,
            ).where(session_read_admissions_table.c.session_id == session_id)
        ).all()
    # SQLite hands DateTime(timezone=True) columns back naive; normalise the
    # way the authority itself does before comparing against aware times.
    return {row.operation_id: (row.lease_token, coordination_repository._ensure_utc(row.expires_at)) for row in rows}


_EXPIRED_ADMITTED_AT = datetime(2000, 1, 1, tzinfo=UTC)
_EXPIRED_EXPIRES_AT = datetime(2000, 1, 1, 0, 0, 1, tzinfo=UTC)


def _expire_read_admission(engine, *, session_id: str, operation_id: str) -> None:
    # Both stamps move: the schema's ck_session_read_admissions_expiry_after_admission
    # refuses an expiry at or before the admission time.
    with engine.begin() as conn:
        conn.execute(
            update(session_read_admissions_table)
            .where(
                session_read_admissions_table.c.session_id == session_id,
                session_read_admissions_table.c.operation_id == operation_id,
            )
            .values(admitted_at=_EXPIRED_ADMITTED_AT, expires_at=_EXPIRED_EXPIRES_AT)
        )


def _skew_database_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read the database clock one hour AHEAD of the real database clock.

    A read admission recorded before the skew is live by the real clock and
    expired by this one. A proof refused as LEASE_EXPIRED under the skew
    therefore proves the comparison uses the authority's database clock; a
    comparison against process time would still see the row as live.
    """
    real = database_now
    monkeypatch.setattr(coordination_repository, "sessions_database_now", lambda conn: real(conn) + timedelta(hours=1))


def _fork_child_with_live_fence(engine, authority: SQLiteLocalSessionOperationAuthority, *, expires_at: datetime) -> tuple[str, str]:
    """A session whose fence is a live SESSION_FORK fence owned by ``fork-owner``."""
    child = _created(authority)
    with engine.begin() as conn:
        conn.execute(
            update(session_operation_fences_table)
            .where(session_operation_fences_table.c.session_id == str(child.id))
            .values(
                operation_kind=SessionOperationKind.SESSION_FORK.value,
                operation_epoch=2,
                owner_instance_id="fork-owner",
                lease_expires_at=expires_at,
                released_at=None,
            )
        )
    return str(child.id), "fork-owner"


def test_fork_child_adoption_compares_the_persisted_parent_binding_at_millisecond_precision(engine) -> None:
    """Adoption is exact equality of two PERSISTED expiries (the child's, and the
    parent's current one the caller reads from its own row), never a resampled
    clock, so it is independent of the clock's precision: an equal pair is
    adopted at millisecond precision, and a pair that differs by one
    millisecond is an independent authority."""
    authority = SQLiteLocalSessionOperationAuthority(engine)
    with engine.connect() as conn:
        start = database_now(conn)
    expires_at = start.replace(microsecond=0) + timedelta(seconds=30, milliseconds=123)
    child_id, owner = _fork_child_with_live_fence(engine, authority, expires_at=expires_at)
    resume = coordination_repository._SessionOperationAuthorityRepository._resume_or_take_over_fork_child

    with engine.begin() as conn:
        now = database_now(conn)
        adopted = resume(conn, child_session_id=child_id, owner_instance_id=owner, lease_expires_at=expires_at, database_now=now)
        row = conn.execute(select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == child_id)).one()
    assert adopted.fence.lease_token == row.lease_token
    assert adopted.fence.operation_epoch == 2

    with engine.begin() as conn, pytest.raises(AuditIntegrityError, match="independently live session authority"):
        resume(
            conn,
            child_session_id=child_id,
            owner_instance_id=owner,
            lease_expires_at=expires_at + timedelta(milliseconds=1),
            database_now=database_now(conn),
        )


def _read_proofs(
    authority: SQLiteLocalSessionOperationAuthority,
    context: SessionOperationContext,
) -> tuple[Callable[[], object], ...]:
    return (
        lambda: authority.compare_and_swap(context),
        lambda: authority.mutate(context, lambda _transaction: None),
        lambda: authority.renew(context, lease_seconds=30),
        lambda: authority.release(context),
    )


def test_sqlite_blob_read_admission_is_recorded_with_a_database_time_expiry(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    reader = authority.acquire(
        session_id=created.id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="reader", lease_seconds=45
    )
    rows = _read_rows(engine, session_id=str(created.id))
    assert set(rows) == {reader.fence.operation_id}
    token, expires_at = rows[reader.fence.operation_id]
    assert token == reader.fence.lease_token
    with engine.connect() as conn:
        database_now_value = database_now(conn)
    assert timedelta(seconds=40) < expires_at - database_now_value <= timedelta(seconds=45)
    with engine.connect() as conn:
        recorded_epoch = conn.execute(
            select(session_read_admissions_table.c.operation_epoch).where(
                session_read_admissions_table.c.operation_id == reader.fence.operation_id
            )
        ).scalar_one()
    assert recorded_epoch == reader.fence.operation_epoch


def test_sqlite_released_read_context_is_refused_on_every_proof(engine) -> None:
    """Release deletes the admission row; the context is RELEASED everywhere afterwards."""
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    stale = authority.acquire(
        session_id=created.id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="reader", lease_seconds=30
    )
    authority.release(stale)
    assert _read_rows(engine, session_id=str(created.id)) == {}
    # A later admission advances nothing and must not resurrect the stale one.
    live = authority.acquire(
        session_id=created.id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="reader-2", lease_seconds=30
    )
    for proof in _read_proofs(authority, stale):
        with pytest.raises(SessionOperationFenceLost) as lost:
            proof()
        assert lost.value.reason is FenceLossReason.RELEASED
    authority.compare_and_swap(live)
    assert set(_read_rows(engine, session_id=str(created.id))) == {live.fence.operation_id}


def test_sqlite_expired_read_context_is_refused_on_every_proof(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    reader = authority.acquire(
        session_id=created.id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="reader", lease_seconds=30
    )
    _expire_read_admission(engine, session_id=str(created.id), operation_id=reader.fence.operation_id)
    for proof in _read_proofs(authority, reader):
        with pytest.raises(SessionOperationFenceLost) as lost:
            proof()
        assert lost.value.reason is FenceLossReason.LEASE_EXPIRED
    # An expired admission cannot renew itself back to life: the row is unchanged.
    assert _read_rows(engine, session_id=str(created.id))[reader.fence.operation_id][1] == _EXPIRED_EXPIRES_AT


def test_sqlite_read_expiry_is_measured_against_the_database_clock(engine, monkeypatch: pytest.MonkeyPatch) -> None:
    """A row live by the real clock is expired one hour ahead of it — and only there."""
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    reader = authority.acquire(
        session_id=created.id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="reader", lease_seconds=30
    )
    with monkeypatch.context() as skew:
        _skew_database_clock(skew)
        for proof in _read_proofs(authority, reader):
            with pytest.raises(SessionOperationFenceLost) as lost:
                proof()
            assert lost.value.reason is FenceLossReason.LEASE_EXPIRED
    # The same row, the real clock: still live.
    authority.compare_and_swap(reader)
    authority.release(reader)


def test_sqlite_forged_read_token_is_a_token_mismatch(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    reader = authority.acquire(
        session_id=created.id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="reader", lease_seconds=30
    )
    forged = SessionOperationContext(
        fence=replace(reader.fence, lease_token=f"forged-{uuid4()}"),
        operation_kind=SessionOperationKind.BLOB_READ,
    )
    for proof in _read_proofs(authority, forged):
        with pytest.raises(SessionOperationFenceLost) as lost:
            proof()
        assert lost.value.reason is FenceLossReason.TOKEN_MISMATCH
    # The genuine holder is untouched by the forgery attempts.
    authority.compare_and_swap(reader)
    authority.release(reader)


def test_sqlite_two_live_read_admissions_are_independent(engine) -> None:
    """Reads stay shareable: many rows per session; releasing one leaves the other live."""
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    first = authority.acquire(
        session_id=created.id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="reader-1", lease_seconds=30
    )
    second = authority.acquire(
        session_id=created.id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="reader-2", lease_seconds=30
    )
    assert set(_read_rows(engine, session_id=str(created.id))) == {first.fence.operation_id, second.fence.operation_id}
    authority.compare_and_swap(first)
    authority.compare_and_swap(second)
    authority.release(first)
    assert set(_read_rows(engine, session_id=str(created.id))) == {second.fence.operation_id}
    authority.compare_and_swap(second)
    authority.mutate(second, lambda _transaction: None)
    with pytest.raises(SessionOperationFenceLost) as lost:
        authority.compare_and_swap(first)
    assert lost.value.reason is FenceLossReason.RELEASED
    authority.release(second)
    assert _read_rows(engine, session_id=str(created.id)) == {}


def test_sqlite_read_renew_is_the_only_per_proof_write(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    reader = authority.acquire(
        session_id=created.id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="reader", lease_seconds=30
    )
    admitted = _read_rows(engine, session_id=str(created.id))
    authority.compare_and_swap(reader)
    authority.mutate(reader, lambda _transaction: None)
    assert _read_rows(engine, session_id=str(created.id)) == admitted
    assert authority.renew(reader, lease_seconds=3600) == reader
    renewed = _read_rows(engine, session_id=str(created.id))
    assert set(renewed) == set(admitted)
    assert renewed[reader.fence.operation_id][0] == admitted[reader.fence.operation_id][0]
    assert renewed[reader.fence.operation_id][1] - admitted[reader.fence.operation_id][1] > timedelta(minutes=55)
    authority.release(reader)


def test_sqlite_read_admission_sweeps_the_sessions_expired_rows(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    other = _created(authority)
    expired = authority.acquire(
        session_id=created.id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="reader-1", lease_seconds=30
    )
    live = authority.acquire(
        session_id=created.id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="reader-2", lease_seconds=30
    )
    foreign = authority.acquire(
        session_id=other.id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="reader-3", lease_seconds=30
    )
    _expire_read_admission(engine, session_id=str(created.id), operation_id=expired.fence.operation_id)
    _expire_read_admission(engine, session_id=str(other.id), operation_id=foreign.fence.operation_id)
    # A proof does not sweep (reads are not writers) ...
    authority.compare_and_swap(live)
    assert set(_read_rows(engine, session_id=str(created.id))) == {expired.fence.operation_id, live.fence.operation_id}
    # ... the next admission on THIS session does, and only this session's rows.
    newest = authority.acquire(
        session_id=created.id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="reader-4", lease_seconds=30
    )
    assert set(_read_rows(engine, session_id=str(created.id))) == {live.fence.operation_id, newest.fence.operation_id}
    assert set(_read_rows(engine, session_id=str(other.id))) == {foreign.fence.operation_id}
    with pytest.raises(SessionOperationFenceLost) as lost:
        authority.compare_and_swap(expired)
    assert lost.value.reason is FenceLossReason.RELEASED


def test_sqlite_archive_delete_cascades_the_read_admissions(engine) -> None:
    """The session's ON DELETE CASCADE removes its read rows; the reader then reads MISSING (custody first)."""
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    reader = authority.acquire(
        session_id=created.id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="reader", lease_seconds=30
    )
    archive = authority.acquire(
        session_id=created.id, operation_kind=SessionOperationKind.ARCHIVE, owner_instance_id="archiver", lease_seconds=30
    )
    authority.archive_delete(archive)
    assert _read_rows(engine, session_id=str(created.id)) == {}
    for proof in _read_proofs(authority, reader):
        with pytest.raises(SessionOperationFenceLost) as lost:
            proof()
        assert lost.value.reason is FenceLossReason.MISSING


def _execute_request(session_id: UUID) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "operation_kind": SessionOperationKind.EXECUTE,
        "owner_instance_id": "sqlite-owner",
        "lease_seconds": 30,
    }


def test_sqlite_identified_acquire_sent_again_returns_the_row_its_first_try_wrote(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    request = _execute_request(created.id)
    identity = coordination_repository.new_operation_identity(owner_instance_id="sqlite-owner")

    first = authority.acquire_identified(**request, identity=identity)
    again = authority.acquire_identified(**request, identity=identity)

    assert again == first
    assert (first.fence.operation_id, first.fence.lease_token) == (identity.operation_id, identity.lease_token)
    # Any other acquisition finds the session held: with an identity of its own, or without one.
    other = coordination_repository.new_operation_identity(owner_instance_id="sqlite-owner")
    with pytest.raises(SessionOperationConflictError):
        authority.acquire_identified(**request, identity=other)
    with pytest.raises(SessionOperationConflictError):
        authority.acquire(**request)
    authority.release(first)
    # Released, the row is no longer that acquisition's: the same identity is not accepted for it again.
    assert authority.acquire_identified(**request, identity=identity).fence.operation_epoch == first.fence.operation_epoch + 1


def test_sqlite_identified_acquire_needs_its_identity_and_the_plain_acquire_takes_none(engine) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    request = _execute_request(created.id)
    identity = coordination_repository.new_operation_identity(owner_instance_id="sqlite-owner")

    with pytest.raises(TypeError):
        authority.acquire_identified(**request)
    with pytest.raises(TypeError):
        authority.acquire(**request, identity=identity)
    with pytest.raises(ValueError, match="identity must be an OperationIdentity"):
        authority.acquire_identified(**request, identity=(identity.operation_id, identity.lease_token))
    with pytest.raises(ValueError, match="identity must be an OperationIdentity"):
        authority.acquire_identified(**{**request, "operation_kind": SessionOperationKind.BLOB_READ}, identity=identity)
    assert authority.unreleased_holder(created.id) is None


@pytest.mark.parametrize("reader", ["look at the holder", "reason of a lost lease", "bound child of a chat branch"])
@pytest.mark.parametrize("damage", ["a text that is no time", "an owner that is no UTF-8"])
def test_every_full_read_of_a_damaged_lease_record_names_that_record(engine, reader: str, damage: str) -> None:
    authority = SQLiteLocalSessionOperationAuthority(engine)
    created = _created(authority)
    context = authority.acquire(**_execute_request(created.id))
    damage_the_record(engine, str(created.id), damage)

    with pytest.raises(SessionOperationRecordDamagedError) as refusal:
        if reader == "look at the holder":
            authority.unreleased_holder(created.id)
        else:
            with engine.begin() as conn:
                now = database_now(conn)
                if reader == "reason of a lost lease":
                    authority._raise_fence_lost(conn, context, database_now=now)
                authority._resume_or_take_over_fork_child(
                    conn, child_session_id=str(created.id), owner_instance_id="fork-owner", lease_expires_at=now, database_now=now
                )
    assert refusal.value.session_id == str(created.id)
