"""Verify custody after a session operation lease passes to another owner.

An UPDATE of the operation fence and the owner's instance lease simulates
expiry after the real reservation has returned. The successor then acquires
an ARCHIVE lease through the same lifecycle as the blob DELETE route.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import pytest
from sqlalchemy import Engine, update
from tests.fixtures.identities import ensure_test_identity
from tests.integration.web.composer.test_pipeline_custody import _arguments, _assert_custody_fence_loss, _prepared
from tests.testcontainer.web import test_blob_custody_lock_isolation_postgres as custody_fixtures

from elspeth.contracts.blobs import BlobRecord, InlineCustodyRequest
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationKind
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer import pipeline_custody
from elspeth.web.coordination.contracts import SessionOperationFenceLost
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.coordination.repository import PostgresSessionOperationRepository
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import session_operation_fences_table, web_instances_table
from elspeth.web.sessions.service import SessionServiceImpl

pytestmark = pytest.mark.testcontainer
deployment = custody_fixtures.deployment

_CEILING = 500 * 1024 * 1024


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sync_finalizer", "takeover", "storage_change", "integrity_message"),
    [
        pytest.param(False, False, None, None, id="async-no-takeover"),
        pytest.param(False, True, None, None, id="async-takeover-only"),
        pytest.param(False, True, "delete", None, id="async-takeover-delete"),
        pytest.param(False, False, "unlink", "missing storage file", id="async-held-missing"),
        pytest.param(False, False, "replace-bytes", "mismatched storage bytes", id="async-held-changed"),
        pytest.param(False, True, "replace-bytes", None, id="async-takeover-changed"),
        pytest.param(True, True, "delete", None, id="sync-takeover-delete"),
        pytest.param(True, False, "unlink", "missing storage file", id="sync-held-missing"),
    ],
)
async def test_pipeline_custody_verification(
    deployment: tuple[Engine, Engine, SessionServiceImpl, Path],
    monkeypatch: pytest.MonkeyPatch,
    sync_finalizer: bool,
    takeover: bool,
    storage_change: Literal["delete", "unlink", "replace-bytes"] | None,
    integrity_message: str | None,
) -> None:
    session_engine, blob_engine, sessions, shared = deployment
    authority = sessions.session_operation_authority
    owner = sessions.session_operation_owner_instance_id
    custody_fixtures._register_instance(session_engine, owner)
    identity = f"custody-{uuid4()}"
    with session_engine.begin() as conn:
        ensure_test_identity(conn, identity_id=identity)
    session = await sessions.create_session(identity, "Inline custody", "local")
    context = authority.acquire(
        session_id=session.id,
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id=owner,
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
    prepared = _prepared(shared, session_id=session_id, created_from_message_id=str(message.id))
    custody = pipeline_custody.prepare_pipeline_custody(_arguments(), prepared, session_id=session_id, max_storage_per_session=_CEILING)
    successor_engine = None
    successor_lease = None
    reserved = None

    async def after_reservation(record: BlobRecord) -> None:
        nonlocal successor_engine, successor_lease, reserved
        storage = Path(record.storage_path)
        assert record.id == custody.blob_id
        assert record.status == "ready"
        assert storage.read_bytes() == custody.request.content
        if takeover:
            successor_owner = f"custody-successor-{uuid4()}"
            custody_fixtures._register_instance(session_engine, successor_owner)
            expired = datetime(2000, 1, 1, tzinfo=UTC)
            with session_engine.begin() as conn:
                conn.execute(
                    update(session_operation_fences_table)
                    .where(session_operation_fences_table.c.session_id == session_id)
                    .values(lease_expires_at=expired)
                )
                conn.execute(update(web_instances_table).where(web_instances_table.c.instance_id == owner).values(lease_expires_at=expired))
            successor_engine = create_session_engine(session_engine.url.render_as_string(hide_password=False))
            successor_authority = PostgresSessionOperationRepository(successor_engine)
            successor_lease = await SessionOperationLease.acquire(
                successor_authority,
                session_id=session.id,
                operation_kind=SessionOperationKind.ARCHIVE,
                owner_instance_id=successor_owner,
                lease_seconds=120,
            )
            assert successor_lease.fence.operation_epoch == context.fence.operation_epoch + 1
            if storage_change == "delete":
                service = BlobServiceImpl(
                    successor_engine, shared, max_storage_per_session=_CEILING, session_operation_authority=successor_authority
                )
                await service.delete_blob(record.id, session_operation_context=successor_lease.context)
                assert not storage.exists()
        if storage_change == "unlink":
            storage.unlink()
        elif storage_change == "replace-bytes":
            storage.write_bytes(b"x" * len(custody.request.content))
        reserved = record

    if sync_finalizer:
        real_persist = pipeline_custody._persist_blob_content
        loop = asyncio.get_running_loop()

        def persist_then_check(**kwargs: Any) -> BlobRecord:
            record = real_persist(**kwargs)
            assert type(record) is BlobRecord
            asyncio.run_coroutine_threadsafe(after_reservation(record), loop).result()
            return record

        monkeypatch.setattr(pipeline_custody, "_persist_blob_content", persist_then_check)
    else:
        real_reserve = BlobServiceImpl.reserve_inline_custody

        async def reserve_then_check(
            self: BlobServiceImpl, request: InlineCustodyRequest, *, session_operation_context: SessionOperationContext
        ) -> BlobRecord:
            record = await real_reserve(self, request, session_operation_context=session_operation_context)
            await after_reservation(record)
            return record

        monkeypatch.setattr(BlobServiceImpl, "reserve_inline_custody", reserve_then_check)

    async def finalize() -> BlobRecord:
        if sync_finalizer:
            return await asyncio.to_thread(
                pipeline_custody.finalize_pipeline_custody_sync,
                custody,
                engine=blob_engine,
                data_dir=shared,
                max_storage_per_session=_CEILING,
                session_operation_context=context,
                session_operation_authority=authority,
            )
        return await pipeline_custody.finalize_pipeline_custody(
            custody,
            engine=blob_engine,
            data_dir=shared,
            max_storage_per_session=_CEILING,
            session_operation_context=context,
            session_operation_authority=authority,
        )

    try:
        if takeover:
            with pytest.raises(SessionOperationFenceLost) as raised:
                await finalize()
            _assert_custody_fence_loss(raised.value)
        elif integrity_message is not None:
            with pytest.raises(AuditIntegrityError, match=integrity_message) as raised:
                await finalize()
            assert type(raised.value) is AuditIntegrityError
        else:
            record = await finalize()
            assert type(record) is BlobRecord
            assert record == reserved
        assert reserved is not None
    finally:
        try:
            if successor_lease is not None:
                await successor_lease.close()
            elif not takeover:
                authority.release(context)
        finally:
            if successor_engine is not None:
                successor_engine.dispose()
