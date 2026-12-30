"""Integration contracts for custody-safe canonical pipeline proposals."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, Literal
from uuid import UUID, uuid4

import pytest
import structlog
from sqlalchemy import Engine, select, update
from sqlalchemy.exc import OperationalError

from elspeth.contracts.blobs import BlobRecord, InlineCustodyRequest
from elspeth.contracts.composer_effect_receipts import SnapshotImport, UserRequest
from elspeth.contracts.enums import CreationModality
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationFence, SessionOperationKind
from elspeth.core.canonical import stable_hash
from elspeth.web.async_workers import run_sync_in_worker
from elspeth.web.blobs.service import BlobServiceImpl, content_hash
from elspeth.web.composer import pipeline_custody
from elspeth.web.composer.call_arguments import CustodySafeArguments
from elspeth.web.composer.pipeline_custody import (
    PipelineCustodyPreparation,
    finalize_pipeline_custody,
    finalize_pipeline_custody_sync,
    prepare_pipeline_custody,
    verify_finalized_pipeline_custody,
)
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.tools.blobs import _PreparedBlobCreate
from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.locking import sqlite_process_session_lock
from elspeth.web.sessions.models import blobs_table, session_operation_fences_table
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.composer_effect_origins import composer_origin
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness


def _prepared(
    tmp_path: Path,
    *,
    content: bytes = b"private-inline-value\n42\n",
    session_id: str | None = None,
    created_from_message_id: str | None = None,
) -> _PreparedBlobCreate:
    session_id = session_id or str(uuid4())
    blob_id = str(uuid4())
    return _PreparedBlobCreate(
        blob_id=blob_id,
        filename="candidate.csv",
        mime_type="text/csv",
        content_bytes=content,
        content_hash=content_hash(content),
        storage_path=tmp_path / "blobs" / session_id / f"{blob_id}_candidate.csv",
        description="reviewed candidate",
        creation_modality=CreationModality.LLM_GENERATED,
        created_from_message_id=created_from_message_id or str(uuid4()),
        creating_model_identifier="composer-model",
        creating_model_version="composer-version",
        creating_provider="provider",
        creating_composer_skill_hash="a" * 64,
        creating_arguments_hash="b" * 64,
    )


def _arguments(content: str = "private-inline-value\n42\n") -> dict[str, object]:
    return {
        "source": {
            "plugin": "csv",
            "options": {"schema": {"mode": "observed"}},
            "on_success": "main",
            "on_validation_failure": "discard",
            "inline_blob": {
                "filename": "candidate.csv",
                "mime_type": "text/csv",
                "content": content,
                "description": "reviewed candidate",
            },
        },
        "nodes": [],
        "edges": [],
        "outputs": [],
        "metadata": {"name": "custody proposal"},
    }


def _assert_custody_fence_loss(error: BaseException) -> None:
    assert type(error) is SessionOperationFenceLost
    pending = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        assert not isinstance(current, AuditIntegrityError)
        for chained in (current.__cause__, current.__context__):
            if chained is not None:
                pending.append(chained)


@pytest.mark.asyncio
async def test_finalize_reports_fence_loss_after_sqlite_lease_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with ExitStack() as cleanup:
        engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
        cleanup.callback(engine.dispose)
        initialize_session_schema(engine)
        with engine.begin() as conn:
            ensure_test_identity(conn, identity_id="custody-owner")
        sessions = SessionServiceImpl(engine, tmp_path, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
        session = await sessions.create_session("custody-owner", "Inline custody", "local")
        authority = sessions.session_operation_authority
        context = authority.acquire(
            session_id=session.id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=sessions.session_operation_owner_instance_id,
            lease_seconds=120,
        )
        message = await sessions.add_message(
            session.id,
            "user",
            "Create the inline source.",
            writer_principal="route_user_message",
            session_operation_context=context,
        )
        session_id = str(session.id)
        ceiling = 500 * 1024 * 1024
        prepared = _prepared(tmp_path, session_id=session_id, created_from_message_id=str(message.id))
        custody = prepare_pipeline_custody(
            ReceivedToolArguments(_arguments()), prepared, session_id=session_id, max_storage_per_session=ceiling
        )
        real_reserve = BlobServiceImpl.reserve_inline_custody
        recovered = False

        async def reserve_then_recover(
            self: BlobServiceImpl, request: InlineCustodyRequest, *, session_operation_context: SessionOperationContext, **effect: Any
        ) -> BlobRecord:
            nonlocal recovered
            record = await real_reserve(self, request, session_operation_context=session_operation_context, **effect)
            assert record.status == "ready"
            assert Path(record.storage_path).read_bytes() == request.content
            with engine.begin() as conn:
                conn.execute(
                    update(session_operation_fences_table)
                    .where(session_operation_fences_table.c.session_id == session_id)
                    .values(lease_expires_at=datetime(2000, 1, 1, tzinfo=UTC))
                )
            successor = authority.acquire(
                session_id=session.id,
                operation_kind=SessionOperationKind.ARCHIVE,
                owner_instance_id="custody-successor",
                lease_seconds=120,
            )
            cleanup.callback(authority.release, successor)
            assert successor.fence.operation_epoch == context.fence.operation_epoch + 1
            recovered = True
            return record

        monkeypatch.setattr(BlobServiceImpl, "reserve_inline_custody", reserve_then_recover)
        with pytest.raises(SessionOperationFenceLost) as raised:
            await finalize_pipeline_custody(
                custody,
                origin=composer_origin(engine, context, "set_pipeline", custody.request.created_from_message_id),
                effect_arguments=custody.arguments_digest,
                engine=engine,
                data_dir=tmp_path,
                max_storage_per_session=ceiling,
                session_operation_context=context,
                session_operation_authority=authority,
            )
        assert recovered
        _assert_custody_fence_loss(raised.value)


_SQLITE_CEILING = 500 * 1024 * 1024
# Renewed every lease / 3 = 1 s on the event loop.
_CONTROL_LEASE_SECONDS = 3


async def _sqlite_custody_session(tmp_path: Path, cleanup: ExitStack) -> tuple[Engine, SessionServiceImpl, UUID]:
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    cleanup.callback(engine.dispose)
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="custody-owner")
    sessions = SessionServiceImpl(engine, tmp_path, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    session = await sessions.create_session("custody-owner", "Inline custody", "local")
    return engine, sessions, session.id


async def _sqlite_custody(
    tmp_path: Path, sessions: SessionServiceImpl, session_id: UUID, context: SessionOperationContext
) -> PipelineCustodyPreparation:
    message = await sessions.add_message(
        session_id,
        "user",
        "Create the inline source.",
        writer_principal="route_user_message",
        session_operation_context=context,
    )
    prepared = _prepared(tmp_path, session_id=str(session_id), created_from_message_id=str(message.id))
    return prepare_pipeline_custody(
        ReceivedToolArguments(_arguments()), prepared, session_id=str(session_id), max_storage_per_session=_SQLITE_CEILING
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("sync_finalizer", [False, True])
async def test_finalizer_refuses_snapshot_on_compose(tmp_path: Path, sync_finalizer: bool) -> None:
    """composer/pipeline_custody.py:382,442 forward the origin to blobs/service.py:2796."""
    with ExitStack() as cleanup:
        engine, sessions, session_id = await _sqlite_custody_session(tmp_path, cleanup)
        authority = sessions.session_operation_authority
        context = authority.acquire(
            session_id=session_id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=sessions.session_operation_owner_instance_id,
            lease_seconds=120,
        )
        cleanup.callback(authority.release, context)
        custody = await _sqlite_custody(tmp_path, sessions, session_id, context)
        options = {
            "engine": engine,
            "data_dir": tmp_path,
            "max_storage_per_session": _SQLITE_CEILING,
            "session_operation_context": context,
            "session_operation_authority": authority,
            "origin": SnapshotImport(),
        }
        with pytest.raises(AuditIntegrityError, match="Blob effect origin does not have the required operation custody"):
            if sync_finalizer:
                await asyncio.to_thread(finalize_pipeline_custody_sync, custody, effect_arguments=custody.arguments_digest, **options)
            else:
                await finalize_pipeline_custody(custody, effect_arguments=custody.arguments_digest, **options)
        with engine.connect() as conn:
            assert conn.execute(select(blobs_table)).all() == []
        assert not any(path.is_file() for path in (tmp_path / "blobs").rglob("*"))


def _after_verify_read(monkeypatch: pytest.MonkeyPatch, *, sync_finalizer: bool, action: Callable[[Path], None]) -> list[Path]:
    """Run ``action`` once, right after the first read of the settled file.

    The hook arms only when persistence returns, so the reads that publication
    makes itself do not trigger it. After that, only verification reads the
    file, so ``action`` runs in verification's thread between its byte read
    and its fence proof.
    """
    armed: list[Path] = []
    fired: list[Path] = []
    real_open = pipeline_custody.open_blob_custody_content

    @contextmanager
    def read_then_act(path: Path, **identity: str) -> Iterator[BinaryIO]:
        with real_open(path, **identity) as handle:
            yield handle
        if armed and not fired and path == armed[0]:
            fired.append(path)
            action(path)

    if sync_finalizer:
        real_persist = pipeline_custody._persist_blob_content

        def persist_then_arm(**kwargs: Any) -> BlobRecord:
            record = real_persist(**kwargs)
            assert type(record) is BlobRecord
            armed.append(Path(record.storage_path))
            return record

        monkeypatch.setattr(pipeline_custody, "_persist_blob_content", persist_then_arm)
    else:
        real_reserve = BlobServiceImpl.reserve_inline_custody

        async def reserve_then_arm(
            self: BlobServiceImpl, request: InlineCustodyRequest, *, session_operation_context: SessionOperationContext, **effect: Any
        ) -> BlobRecord:
            record = await real_reserve(self, request, session_operation_context=session_operation_context, **effect)
            armed.append(Path(record.storage_path))
            return record

        monkeypatch.setattr(BlobServiceImpl, "reserve_inline_custody", reserve_then_arm)
    monkeypatch.setattr(pipeline_custody, "open_blob_custody_content", read_then_act)
    return fired


@pytest.mark.asyncio
@pytest.mark.parametrize("sync_finalizer", [pytest.param(False, id="async"), pytest.param(True, id="sync")])
async def test_finalize_reports_fence_loss_for_a_takeover_during_the_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sync_finalizer: bool
) -> None:
    """A successor takes the session after verification read the file and before its fence proof.

    The file still holds exactly the authorized bytes, so only a fence proof
    taken after the read can see the takeover. A proof taken before the read
    passes, and the matching bytes would then report the custody as settled.
    """
    with ExitStack() as cleanup:
        engine, sessions, session_id = await _sqlite_custody_session(tmp_path, cleanup)
        authority = sessions.session_operation_authority
        context = authority.acquire(
            session_id=session_id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=sessions.session_operation_owner_instance_id,
            lease_seconds=120,
        )
        custody = await _sqlite_custody(tmp_path, sessions, session_id, context)
        successors: list[SessionOperationContext] = []

        def take_over(_storage: Path) -> None:
            with engine.begin() as conn:
                conn.execute(
                    update(session_operation_fences_table)
                    .where(session_operation_fences_table.c.session_id == str(session_id))
                    .values(lease_expires_at=datetime(2000, 1, 1, tzinfo=UTC))
                )
            successor = authority.acquire(
                session_id=session_id,
                operation_kind=SessionOperationKind.ARCHIVE,
                owner_instance_id="custody-successor",
                lease_seconds=120,
            )
            cleanup.callback(authority.release, successor)
            successors.append(successor)

        fired = _after_verify_read(monkeypatch, sync_finalizer=sync_finalizer, action=take_over)
        with pytest.raises(SessionOperationFenceLost) as raised:
            if sync_finalizer:
                await asyncio.to_thread(
                    finalize_pipeline_custody_sync,
                    custody,
                    effect_arguments=custody.arguments_digest,
                    engine=engine,
                    origin=composer_origin(engine, context, "set_pipeline", custody.request.created_from_message_id),
                    data_dir=tmp_path,
                    max_storage_per_session=_SQLITE_CEILING,
                    session_operation_context=context,
                    session_operation_authority=authority,
                )
            else:
                await finalize_pipeline_custody(
                    custody,
                    origin=composer_origin(engine, context, "set_pipeline", custody.request.created_from_message_id),
                    effect_arguments=custody.arguments_digest,
                    engine=engine,
                    data_dir=tmp_path,
                    max_storage_per_session=_SQLITE_CEILING,
                    session_operation_context=context,
                    session_operation_authority=authority,
                )
        assert len(fired) == 1
        assert [successor.fence.operation_epoch for successor in successors] == [context.fence.operation_epoch + 1]
        assert raised.value.reason is FenceLossReason.STALE_EPOCH
        _assert_custody_fence_loss(raised.value)
        assert fired[0].read_bytes() == custody.request.content


@pytest.mark.asyncio
@pytest.mark.timing_sensitive
@pytest.mark.timeout(60, method="thread")
@pytest.mark.parametrize(
    "stall_seconds",
    [
        pytest.param(2.0, id="stall-past-one-renewal"),
        pytest.param(2.5 * _CONTROL_LEASE_SECONDS, id="stall-past-the-whole-lease"),
    ],
)
async def test_finalize_settles_after_a_slow_read_while_the_lease_renews(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stall_seconds: float
) -> None:
    """No takeover: verification's read stalls in its worker thread while the lease renews.

    The owner holds a real renewing lease, as a composer turn does. The stall
    runs inside the read, in the worker, so the event loop stays free to renew.
    The first arm stalls past one renewal; it would pass without renewal too.
    The second stalls past the whole lease, so it settles only because renewal
    kept the lease alive: with renewal stopped it reports the expired lease.
    """
    with ExitStack() as cleanup:
        engine, sessions, session_id = await _sqlite_custody_session(tmp_path, cleanup)
        authority = sessions.session_operation_authority
        lease = await SessionOperationLease.acquire(
            authority,
            session_id=session_id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=sessions.session_operation_owner_instance_id,
            lease_seconds=_CONTROL_LEASE_SECONDS,
        )
        try:
            custody = await _sqlite_custody(tmp_path, sessions, session_id, lease.context)
            loop_thread = threading.current_thread()
            stalled_off_loop: list[bool] = []

            def stall(_storage: Path) -> None:
                stalled_off_loop.append(threading.current_thread() is not loop_thread)
                time.sleep(stall_seconds)

            _after_verify_read(monkeypatch, sync_finalizer=False, action=stall)
            record = await finalize_pipeline_custody(
                custody,
                origin=composer_origin(engine, lease.context, "set_pipeline", custody.request.created_from_message_id),
                effect_arguments=custody.arguments_digest,
                engine=engine,
                data_dir=tmp_path,
                max_storage_per_session=_SQLITE_CEILING,
                session_operation_context=lease.context,
                session_operation_authority=authority,
            )
            assert stalled_off_loop == [True]
            assert record.id == custody.blob_id
            assert record.status == "ready"
            assert lease.renewal_error is None
        finally:
            await lease.close()


def test_prepare_pipeline_custody_is_pure_and_hashes_only_safe_arguments(tmp_path: Path) -> None:
    prepared = _prepared(tmp_path)
    arguments = _arguments()
    session_id = prepared.storage_path.parent.name

    custody = prepare_pipeline_custody(
        ReceivedToolArguments(arguments), prepared, session_id=session_id, max_storage_per_session=500 * 1024 * 1024
    )

    source = custody.arguments.value["source"]
    assert isinstance(source, Mapping)
    assert "inline_blob" not in source
    assert source["blob_id"] == str(custody.blob_id)
    assert custody.max_storage_per_session == 500 * 1024 * 1024, "the plan-time ceiling must be stamped on the preparation"
    assert custody.request.creating_arguments_hash == stable_hash(custody.arguments.value)
    assert custody.request.content == prepared.content_bytes
    assert not prepared.storage_path.parent.exists()
    assert "private-inline-value" not in repr(prepared)
    assert "private-inline-value" not in repr(custody.request)


def test_audit_projection_recursively_removes_inline_content_from_malformed_and_named_shapes() -> None:
    secret = "redacted inline test value"
    arguments = _arguments(secret)
    arguments["sources"] = {
        "named": {
            "inline_blob": {
                "content": {"malformed": [secret]},
                "filename": "named.csv",
                "mime_type": "text/csv",
            }
        }
    }

    projected = CustodySafeArguments.of_call("set_pipeline", arguments).to_wire()

    assert secret not in repr(projected)
    assert projected["source"]["inline_blob"] == "[redacted inline content held for custody]"
    assert projected["sources"]["named"]["inline_blob"] == "[redacted inline content held for custody]"


def test_finalize_refuses_ceiling_divergent_from_plan_time(tmp_path: Path) -> None:
    """The settle-time quota must equal the plan-time quota, or nothing settles.

    The guard fires before any filesystem or DB I/O, so no connection is
    consumed — a divergent ceiling can never be enforced, not even
    transiently.
    """
    prepared = _prepared(tmp_path)
    arguments = _arguments()
    custody = prepare_pipeline_custody(
        ReceivedToolArguments(arguments),
        prepared,
        session_id=prepared.storage_path.parent.name,
        max_storage_per_session=500 * 1024 * 1024,
    )

    context = SessionOperationContext(
        fence=SessionOperationFence(
            session_id=prepared.storage_path.parent.name,
            operation_id="quota-check",
            lease_token="quota-check-token",
            operation_epoch=1,
        ),
        operation_kind=SessionOperationKind.COMPOSE,
    )
    with pytest.raises(AuditIntegrityError, match="diverges from the plan-time ceiling"):
        asyncio.run(
            finalize_pipeline_custody(
                custody,
                origin=UserRequest(),
                effect_arguments=custody.arguments_digest,
                engine=create_session_engine("sqlite:///:memory:"),
                data_dir=tmp_path,
                max_storage_per_session=1024,
                session_operation_context=context,
                session_operation_authority=object(),  # guard fires before authority methods are reached
            )
        )


@pytest.mark.asyncio
async def test_cancelled_planner_leaves_blocked_custody_to_settle_exactly_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """elspeth-8607553d3b: custody settlement follows the WORKER, not the request.

    Block the custody worker at the filesystem write — it already holds the
    session custody lock and the pending row — then cancel the awaiting
    planner task (deadline / request cancel). The settlement must be neither
    released early (the task stays pending and the session lock stays held
    while the worker runs) nor retained forever (once the worker finishes,
    the row is ``ready`` exactly once, the lock is free, and the caller's
    cancellation is re-raised). A retry then settles idempotently onto the
    same row.
    """
    from elspeth.web.blobs import service as blobs_service
    from elspeth.web.composer.pipeline_planner import _await_custody_settlement

    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="test-user")
    sessions = FencedSessionServiceHarness(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    session = await sessions.create_session("test-user", "Blocked inline custody", "local")
    message = await sessions.add_message(
        session.id,
        "user",
        "Create the inline source.",
        writer_principal="route_user_message",
    )
    session_id = str(session.id)
    prepared = _prepared(tmp_path, session_id=session_id, created_from_message_id=str(message.id))
    custody = prepare_pipeline_custody(
        ReceivedToolArguments(_arguments()),
        prepared,
        session_id=session_id,
        max_storage_per_session=500 * 1024 * 1024,
    )

    blocked = threading.Event()
    release = threading.Event()
    real_write = blobs_service._atomic_write_blob

    def gated_write(
        storage: Path,
        content: bytes,
        *,
        write_guard: Callable[[], None] | None = None,
        directory_fd: int | None = None,
    ) -> None:
        blocked.set()
        assert release.wait(timeout=30), "test harness never released the custody worker"
        real_write(storage, content, write_guard=write_guard, directory_fd=directory_fd)

    monkeypatch.setattr(blobs_service, "_atomic_write_blob", gated_write)
    operation_context = sessions.session_operation_authority.acquire(
        session_id=session.id,
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id=sessions.session_operation_owner_instance_id,
        lease_seconds=120,
    )

    async def finalize() -> BlobRecord:
        return await finalize_pipeline_custody(
            custody,
            origin=composer_origin(engine, operation_context, "set_pipeline", custody.request.created_from_message_id),
            effect_arguments=custody.arguments_digest,
            engine=engine,
            data_dir=tmp_path,
            max_storage_per_session=500 * 1024 * 1024,
            session_operation_context=operation_context,
            session_operation_authority=sessions.session_operation_authority,
        )

    try:
        settlement = asyncio.create_task(_await_custody_settlement(finalize()))
        assert await run_sync_in_worker(blocked.wait, 5), "custody worker never reached the blocked write"

        # The planner gives up on the request while the worker is mid-flight.
        settlement.cancel()
        await asyncio.sleep(0.2)
        assert not settlement.done(), "settlement was released before the custody worker finished"

        # The session custody lock is still held by the running worker: a
        # competing same-session writer must wait, not slip in.
        competitor_entered = threading.Event()

        def competitor() -> None:
            with sqlite_process_session_lock(engine, session_id):
                competitor_entered.set()

        competitor_thread = threading.Thread(target=competitor, daemon=True)
        competitor_thread.start()
        assert not competitor_entered.wait(0.3), "session lock was released while the custody worker still ran"

        # Actual worker completion: settle once, free the lock, then re-raise
        # the caller's cancellation.
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await settlement
        assert competitor_entered.wait(60), "session lock was not released after the custody worker finished"
        competitor_thread.join(timeout=5)
    finally:
        release.set()

    with engine.connect() as conn:
        rows = conn.execute(select(blobs_table.c.id, blobs_table.c.status).where(blobs_table.c.session_id == session_id)).all()
    assert [(str(row.id), row.status) for row in rows] == [(str(custody.blob_id), "ready")]
    storage = tmp_path.expanduser().resolve() / "blobs" / session_id / f"{custody.blob_id}_candidate.csv"
    assert storage.read_bytes() == custody.request.content

    # The retry (next planner attempt) is idempotent: same row, no duplicate.
    retried = await finalize()
    sessions.session_operation_authority.release(operation_context)
    assert str(retried.id) == str(custody.blob_id)
    with engine.connect() as conn:
        assert conn.execute(select(blobs_table.c.id).where(blobs_table.c.session_id == session_id)).all() == [(str(custody.blob_id),)]


def test_preparation_rejects_non_positive_or_inexact_ceiling(tmp_path: Path) -> None:
    prepared = _prepared(tmp_path)
    for bad_ceiling in (0, -1, True, 10.5):
        with pytest.raises(AuditIntegrityError, match="positive exact integer"):
            prepare_pipeline_custody(
                ReceivedToolArguments(_arguments()),
                prepared,
                session_id=prepared.storage_path.parent.name,
                max_storage_per_session=bad_ceiling,  # type: ignore[arg-type]
            )


@pytest.mark.parametrize(
    "inline_value",
    [
        "private scalar value",
        ["private list value", {"nested": "private nested list value"}],
        {"content": "private content value", "unknown": {"payload": "private unknown value"}},
    ],
)
def test_audit_projection_replaces_every_inline_blob_value_wholesale(inline_value: object) -> None:
    arguments = {
        "source": {"inline_blob": inline_value},
        "sources": {"named": {"inline_blob": inline_value}},
    }

    projected = CustodySafeArguments.of_call("set_pipeline", arguments).to_wire()

    marker = "[redacted inline content held for custody]"
    assert projected["source"]["inline_blob"] == marker
    assert projected["sources"]["named"]["inline_blob"] == marker
    assert "private" not in repr(projected)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda arguments: arguments["source"]["options"].update({"blob_ref": str(uuid4())}),
        lambda arguments: arguments.update({"sources": {"named": {"inline_blob": {"content": "second secret"}}}}),
    ],
)
def test_prepare_pipeline_custody_rejects_manual_or_residual_blob_authority(tmp_path: Path, mutate) -> None:
    prepared = _prepared(tmp_path)
    arguments = _arguments()
    mutate(arguments)

    with pytest.raises(AuditIntegrityError):
        prepare_pipeline_custody(
            ReceivedToolArguments(arguments),
            prepared,
            session_id=prepared.storage_path.parent.name,
            max_storage_per_session=500 * 1024 * 1024,
        )

    assert not prepared.storage_path.parent.exists()


@pytest.mark.parametrize(
    ("arguments_patch", "prepared_patch"),
    [
        ({"content": "different private content"}, {}),
        ({"mime_type": "text/plain"}, {}),
        ({"filename": "different.csv"}, {}),
        ({"description": "different description"}, {}),
        ({}, {"content_hash": "f" * 64}),
    ],
)
def test_prepare_pipeline_custody_rejects_candidate_argument_seam_mismatch_without_values(
    tmp_path: Path,
    arguments_patch: dict[str, str],
    prepared_patch: dict[str, str],
) -> None:
    prepared = replace(_prepared(tmp_path), **prepared_patch)
    arguments = _arguments()
    arguments["source"]["inline_blob"].update(arguments_patch)

    with pytest.raises(AuditIntegrityError) as exc_info:
        prepare_pipeline_custody(
            ReceivedToolArguments(arguments),
            prepared,
            session_id=prepared.storage_path.parent.name,
            max_storage_per_session=500 * 1024 * 1024,
        )

    assert "different private content" not in str(exc_info.value)
    assert "different description" not in str(exc_info.value)
    assert not prepared.storage_path.parent.exists()


_CUSTODY_CONTENT = b"private-inline-value\n42\n"


def _settled(tmp_path: Path) -> tuple[PipelineCustodyPreparation, BlobRecord]:
    """Prepare one custody plan and the exact settled row it promises.

    Expected values are written out literally rather than re-derived through
    ``_normalized_inline_custody_fields``: a record built by the same helper the
    verifier calls would agree with itself no matter what either one did.  Only
    ``creating_arguments_hash`` comes from the preparation, because
    ``prepare_pipeline_custody`` deliberately rebinds it to the hash of the
    custody-safe arguments and no literal can stand in for that.
    """
    prepared = _prepared(tmp_path, content=_CUSTODY_CONTENT)
    session_id = prepared.storage_path.parent.name
    custody = prepare_pipeline_custody(
        ReceivedToolArguments(_arguments()),
        prepared,
        session_id=session_id,
        max_storage_per_session=500 * 1024 * 1024,
    )
    storage = tmp_path.expanduser().resolve() / "blobs" / session_id / f"{custody.blob_id}_candidate.csv"
    storage.parent.mkdir(parents=True, exist_ok=True)
    storage.write_bytes(_CUSTODY_CONTENT)
    record = BlobRecord(
        id=custody.blob_id,
        session_id=custody.request.session_id,
        filename="candidate.csv",
        mime_type="text/csv",
        size_bytes=len(_CUSTODY_CONTENT),
        content_hash=content_hash(_CUSTODY_CONTENT),
        storage_path=str(storage),
        created_at=datetime.now(UTC),
        created_by="assistant",
        source_description="reviewed candidate",
        status="ready",
        creation_modality=CreationModality.LLM_GENERATED,
        created_from_message_id=prepared.created_from_message_id,
        creating_model_identifier="composer-model",
        creating_model_version="composer-version",
        creating_provider="provider",
        creating_composer_skill_hash="a" * 64,
        creating_arguments_hash=custody.request.creating_arguments_hash,
    )
    return custody, record


class _FenceProbe:
    """Stands in for the session operation authority: records each fence proof.

    ``lost`` makes every proof raise, as a successor's takeover would.
    """

    def __init__(self, lost: BaseException | None = None) -> None:
        self.proofs: list[SessionOperationContext] = []
        self._lost = lost

    def compare_and_swap(self, context: SessionOperationContext) -> None:
        self.proofs.append(context)
        if self._lost is not None:
            raise self._lost


def _custody_context(custody: PipelineCustodyPreparation) -> SessionOperationContext:
    return SessionOperationContext(
        fence=SessionOperationFence(
            session_id=str(custody.request.session_id),
            operation_id="custody-verify",
            lease_token="custody-verify-token",
            operation_epoch=1,
        ),
        operation_kind=SessionOperationKind.COMPOSE,
    )


def _verify(custody: PipelineCustodyPreparation, record: BlobRecord, data_dir: Path, fence: _FenceProbe | None = None) -> None:
    verify_finalized_pipeline_custody(
        custody,
        record,
        data_dir=data_dir,
        session_operation_context=_custody_context(custody),
        session_operation_authority=fence if fence is not None else _FenceProbe(),
    )


type _Outcome = Literal["match", "field", "missing", "changed", "vanished"]
_HELD_OUTCOMES: tuple[tuple[_Outcome, type[BaseException] | None, str | None], ...] = (
    ("match", None, None),
    ("field", AuditIntegrityError, "mismatched filename"),
    ("missing", AuditIntegrityError, "missing storage file"),
    ("changed", AuditIntegrityError, "mismatched storage bytes"),
    ("vanished", AuditIntegrityError, "missing storage file"),
)


def _apply_outcome(outcome: _Outcome, record: BlobRecord, monkeypatch: pytest.MonkeyPatch) -> BlobRecord:
    storage = Path(record.storage_path)
    if outcome == "field":
        return replace(record, filename="attacker.csv")
    if outcome == "missing":
        storage.unlink()
    elif outcome == "changed":
        storage.write_bytes(b"substituted-after-the-row-was-written\n")
    elif outcome == "vanished":
        # Present when verification begins, gone by the open: a delete racing it.
        real_open = pipeline_custody.open_blob_custody_content

        def vanish_then_open(path: Path, **identity: str) -> AbstractContextManager[BinaryIO]:
            storage.unlink()
            return real_open(path, **identity)

        monkeypatch.setattr(pipeline_custody, "open_blob_custody_content", vanish_then_open)
    return record


@pytest.mark.parametrize(("outcome", "raised", "message"), _HELD_OUTCOMES, ids=[row[0] for row in _HELD_OUTCOMES])
def test_verify_proves_the_held_fence_once_on_every_outcome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: _Outcome,
    raised: type[BaseException] | None,
    message: str | None,
) -> None:
    """With the fence held, each outcome is unchanged and the fence was still proven."""
    custody, record = _settled(tmp_path)
    record = _apply_outcome(outcome, record, monkeypatch)
    fence = _FenceProbe()

    if raised is None:
        _verify(custody, record, tmp_path, fence)
    else:
        with pytest.raises(raised, match=message) as caught:
            _verify(custody, record, tmp_path, fence)
        assert type(caught.value) is raised

    assert fence.proofs == [_custody_context(custody)]


@pytest.mark.parametrize("outcome", [row[0] for row in _HELD_OUTCOMES])
def test_verify_reports_a_lost_fence_in_place_of_every_outcome(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: _Outcome) -> None:
    """A lost fence never settles, even on matching custody, and replaces any discrepancy unchained."""
    custody, record = _settled(tmp_path)
    record = _apply_outcome(outcome, record, monkeypatch)
    lost = SessionOperationFenceLost(FenceLossReason.STALE_EPOCH)
    fence = _FenceProbe(lost)

    with pytest.raises(SessionOperationFenceLost) as caught:
        _verify(custody, record, tmp_path, fence)

    assert caught.value is lost
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert len(fence.proofs) == 1


def test_verify_reports_an_expired_lease_as_fence_loss_without_a_successor(tmp_path: Path) -> None:
    """An owner whose lease lapsed must not settle custody, even with no successor."""
    custody, record = _settled(tmp_path)
    expired = SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED)

    with pytest.raises(SessionOperationFenceLost) as caught:
        _verify(custody, record, tmp_path, _FenceProbe(expired))

    assert caught.value is expired


@pytest.mark.parametrize("outcome", [row[0] for row in _HELD_OUTCOMES if row[1] is not None])
def test_verify_raises_the_fence_proof_failure_in_place_of_a_discrepancy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: _Outcome
) -> None:
    """With the fence unknown, the retryable proof failure wins over the discrepancy and is not chained to it."""
    custody, record = _settled(tmp_path)
    record = _apply_outcome(outcome, record, monkeypatch)
    failure = OperationalError("fence proof", {}, RuntimeError("database unavailable"))
    fence = _FenceProbe(failure)

    with pytest.raises(OperationalError) as caught:
        _verify(custody, record, tmp_path, fence)

    assert caught.value is failure
    assert caught.value.__context__ is None
    assert len(fence.proofs) == 1


def test_verify_raises_the_fence_proof_failure_when_custody_matched(tmp_path: Path) -> None:
    custody, record = _settled(tmp_path)
    failure = OperationalError("fence proof", {}, RuntimeError("database unavailable"))

    with pytest.raises(OperationalError) as caught:
        _verify(custody, record, tmp_path, _FenceProbe(failure))

    assert caught.value is failure


def test_verify_rejects_a_linked_session_directory(tmp_path: Path) -> None:
    custody, record = _settled(tmp_path)
    session_dir = Path(record.storage_path).parent
    session_dir.rename(tmp_path / "outside")
    session_dir.symlink_to(tmp_path / "outside", target_is_directory=True)

    with pytest.raises(AuditIntegrityError, match="session directory is not stable"):
        _verify(custody, record, tmp_path)


def test_verify_refuses_a_fence_for_another_session_before_any_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custody, record = _settled(tmp_path)
    accesses: list[Path] = []
    real_open = pipeline_custody.open_blob_custody_content

    def observed_open(path: Path, **identity: str) -> AbstractContextManager[BinaryIO]:
        accesses.append(path)
        return real_open(path, **identity)

    monkeypatch.setattr(pipeline_custody, "open_blob_custody_content", observed_open)
    _verify(custody, record, tmp_path)
    assert accesses == [Path(record.storage_path)]
    accesses.clear()
    other = SessionOperationContext(
        fence=replace(_custody_context(custody).fence, session_id=str(uuid4())),
        operation_kind=SessionOperationKind.COMPOSE,
    )
    fence = _FenceProbe()

    with pytest.raises(AuditIntegrityError, match="targets a different session"):
        verify_finalized_pipeline_custody(
            custody, record, data_dir=tmp_path, session_operation_context=other, session_operation_authority=fence
        )

    assert accesses == []
    assert fence.proofs == []


def test_verify_accepts_the_row_the_preparation_promised(tmp_path: Path) -> None:
    custody, record = _settled(tmp_path)

    _verify(custody, record, tmp_path)


def test_verify_accepts_a_naive_created_at(tmp_path: Path) -> None:
    """``created_at`` is checked for shape only, and deliberately so.

    The column is ``DateTime(timezone=True)`` and the write stamps an aware
    value, but the SQLite round-trip returns it naive.  Asserting awareness here
    would raise on every inline custody finalization under SQLite, so this pins
    the narrowing against a well-meaning future tightening.
    """
    custody, record = _settled(tmp_path)

    _verify(custody, replace(record, created_at=datetime.now()), tmp_path)  # noqa: DTZ005


def test_verify_rejects_a_value_equal_but_differently_typed_size(tmp_path: Path) -> None:
    """``24.0 == 24`` is True; the settled row still carried the wrong type."""
    custody, record = _settled(tmp_path)
    widened = replace(record, size_bytes=float(len(_CUSTODY_CONTENT)))

    assert widened.size_bytes == record.size_bytes
    with pytest.raises(AuditIntegrityError, match="mismatched size_bytes"):
        _verify(custody, widened, tmp_path)


@pytest.mark.parametrize(
    ("field_name", "tampered_value"),
    [
        ("filename", "attacker.csv"),
        ("mime_type", "text/plain"),
        ("content_hash", "f" * 64),
        ("created_by", "user"),
        ("source_description", "quietly relabelled"),
        ("status", "pending"),
        ("creation_modality", CreationModality.VERBATIM),
        ("creating_model_identifier", "other-model"),
        ("creating_provider", "other-provider"),
        ("creating_composer_skill_hash", "c" * 64),
        ("creating_arguments_hash", "d" * 64),
    ],
)
def test_verify_rejects_every_tampered_provenance_field(tmp_path: Path, field_name: str, tampered_value: object) -> None:
    custody, record = _settled(tmp_path)

    with pytest.raises(AuditIntegrityError, match=f"mismatched {field_name}"):
        _verify(custody, replace(record, **{field_name: tampered_value}), tmp_path)


def test_verify_rejects_a_row_pointing_at_another_blobs_storage(tmp_path: Path) -> None:
    custody, record = _settled(tmp_path)
    elsewhere = tmp_path / "blobs" / "elsewhere.csv"
    elsewhere.parent.mkdir(parents=True, exist_ok=True)
    elsewhere.write_bytes(_CUSTODY_CONTENT)

    with pytest.raises(AuditIntegrityError, match="mismatched storage_path"):
        _verify(custody, replace(record, storage_path=str(elsewhere)), tmp_path)


def test_verify_rejects_a_missing_storage_file(tmp_path: Path) -> None:
    custody, record = _settled(tmp_path)
    Path(record.storage_path).unlink()

    with pytest.raises(AuditIntegrityError, match="missing storage file"):
        _verify(custody, record, tmp_path)


def test_verify_rejects_storage_bytes_that_drifted_from_the_authorized_content(tmp_path: Path) -> None:
    custody, record = _settled(tmp_path)
    Path(record.storage_path).write_bytes(b"substituted-after-the-row-was-written\n")

    with pytest.raises(AuditIntegrityError, match="mismatched storage bytes"):
        _verify(custody, record, tmp_path)


def test_verify_rejects_a_symbolic_link_planted_at_the_storage_path(tmp_path: Path) -> None:
    custody, record = _settled(tmp_path)
    settled_path = Path(record.storage_path)
    target = tmp_path / "attacker-controlled.csv"
    target.write_bytes(_CUSTODY_CONTENT)
    settled_path.unlink()
    settled_path.symlink_to(target)

    with pytest.raises(AuditIntegrityError, match="not a regular file"):
        _verify(custody, record, tmp_path)
