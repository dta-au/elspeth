"""Fence custody and durable classification for Composer file effects."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from inspect import signature
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import Connection, Delete, Insert, Select, Update, event, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql import ClauseElement, operators, visitors
from sqlalchemy.sql.elements import BinaryExpression, BindParameter, Label
from sqlalchemy.sql.functions import Function

from elspeth.contracts.blobs import BlobDeletionPlan, BlobRecord, blob_record_snapshot_hash
from elspeth.contracts.composer_effect_receipts import (
    ComposerToolCall,
    EffectArgumentsDigest,
    EffectKind,
    EffectOrigin,
    EffectResultSnapshot,
    ForkCopy,
    ProposalAcceptance,
    SnapshotImport,
    ToolEffectBinding,
    UserRequest,
)
from elspeth.contracts.composer_interpretation import InterpretationKind, InterpretationSurfaceOrigin
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationKind
from elspeth.contracts.tool_calls import PROVIDER_TOOL_CALL_ID_MAX_LENGTH
from elspeth.web.blobs.replacement import BlobReplacementCoordinator
from elspeth.web.blobs.service import (
    BlobServiceImpl,
    inline_custody_staging_path,
    publish_inline_custody_publication,
    publish_inline_custody_publication_locked,
    reconcile_blob_storage_versions,
    reconcile_inline_custody_publications,
)
from elspeth.web.composer.audit import PrivateCandidateStatus, finish_success
from elspeth.web.composer.audit_storage import private_tool_invocation_draft
from elspeth.web.composer.authority_hashing import composer_authority_hash
from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence, build_private_tool_evidence, diagnostic_evidence_identity
from elspeth.web.composer.interpretation_surfacing import surface_pending_interpretation_reviews_for_state
from elspeth.web.composer.redaction import redact_tool_call_arguments
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.tools._common import _options_with_default_prompt_template_review
from elspeth.web.coordination import repository as coordination_repository
from elspeth.web.coordination.composer_operation_authority import ComposerAsyncOperationAuthority
from elspeth.web.coordination.database_clock import database_now, database_now_column, database_now_value
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.coordination.quota_authority import begin_provider_attempt_on_connection
from elspeth.web.coordination.repository import _RepositoryBlobMutations
from elspeth.web.sessions import composer_effect_receipts
from elspeth.web.sessions import service as sessions_service
from elspeth.web.sessions._persist_payload import AuditMessageDraft
from elspeth.web.sessions.composer_effect_receipts import (
    _EFFECT_ORIGIN_TYPES_BY_KIND,
    _settle_receipt,
    _Settlement,
    insert_composer_effect_receipt,
    validate_blob_creation_origin,
    validate_effect_origin,
)
from elspeth.web.sessions.composer_operations import ComposerOperationRunning
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.models import (
    blob_deletion_cleanups_table,
    blobs_table,
    chat_messages_table,
    composer_async_operations_table,
    composer_tool_effect_receipts_table,
    composition_proposals_table,
    proposal_events_table,
    quota_provider_attempts_table,
    session_operation_fences_table,
)
from elspeth.web.sessions.protocol import CompositionStateData
from tests.fixtures import composer_operation_store
from tests.fixtures.identities import grant_test_pipeline_user
from tests.helpers.composer_effect_receipts import seed_create_effect_receipts, seed_planner_effect_receipts
from tests.helpers.proposal_admission import stand_in_admission
from tests.helpers.session_fences import fenced_operation_context
from tests.helpers.tool_calls import begin_dispatch
from tests.unit.web.blobs.test_prompt_editor import _live_prompt_setup, _save
from tests.unit.web.composer.test_blob_inline_tools import _inline_ref_state
from tests.unit.web.sessions.test_composer_async_worker import _admit, _file_app, _worker
from tests.unit.web.sessions.test_composer_proposals import _pipeline_plan_result
from tests.unit.web.sessions.test_composer_worker_historical_controls import _start_without_a_live_worker, _wait_for_real_expiry

operation_store = composer_operation_store.operation_store


@pytest.mark.parametrize(
    "writer",
    [
        BlobServiceImpl.run_output_write_admission,
        BlobServiceImpl.finalize_run_output_blobs,
        BlobServiceImpl._reconcile_run_output_storage,
        BlobServiceImpl._finalize_one_output_blob,
        BlobServiceImpl._mark_run_output_ready,
        BlobServiceImpl._mark_run_output_error,
        BlobServiceImpl._reconcile_output_blob_tombstone,
        BlobServiceImpl._mark_output_blob_error_and_remove_bytes,
        BlobServiceImpl._stage_output_blob_error_and_remove_bytes,
        BlobServiceImpl._restore_and_abort_blob_deletion,
        BlobServiceImpl._purge_blob_deletion_plan,
        reconcile_blob_storage_versions,
        reconcile_inline_custody_publications,
        publish_inline_custody_publication,
        publish_inline_custody_publication_locked,
        BlobServiceImpl._reconcile_abandoned_creations_locked,
        BlobServiceImpl._reconcile_blob_deletions_locked,
        BlobServiceImpl.reconcile_inline_custody_publications,
        BlobReplacementCoordinator.reconcile,
        BlobReplacementCoordinator._recover_plan,
        BlobReplacementCoordinator._reconcile_blob_replacements_locked,
        _RepositoryBlobMutations.retire_abandoned_blob_reservation,
        _RepositoryBlobMutations.retire_atomic_blob_deletion,
        _RepositoryBlobMutations.retire_blob_deletion,
        _RepositoryBlobMutations.abort_blob_deletion,
        _RepositoryBlobMutations.retire_blob_replacement,
        _RepositoryBlobMutations.abort_blob_replacement,
        _RepositoryBlobMutations.reserve_pending_output_blob,
        _RepositoryBlobMutations.finalize_pending_output_blob,
        _RepositoryBlobMutations.reserve_run_output_storage,
        _RepositoryBlobMutations.reconcile_run_output_storage,
        _RepositoryBlobMutations.mark_run_output_blob_ready,
        _RepositoryBlobMutations.mark_run_output_blob_error,
    ],
    ids=lambda writer: writer.__qualname__,
)
def test_output_and_recovery_writers_are_origin_free(writer) -> None:
    """Adding an origin to any named production definition violates the converse."""
    parameters = signature(writer).parameters
    assert "origin" in signature(BlobServiceImpl.create_blob).parameters
    assert all("origin" not in name for name in parameters)


@pytest.mark.asyncio
async def test_proposal_fence_admits_acceptance_but_refuses_creation(operation_store) -> None:
    """sessions/composer_effect_receipts.py:119 excludes creation under a valid acceptance."""
    engine, repository, _authority, _service, sid = operation_store
    lease = await SessionOperationLease.acquire(
        repository, session_id=sid, operation_kind=SessionOperationKind.PROPOSAL, owner_instance_id="test-owner", lease_seconds=30
    )
    async with lease:
        origin = ProposalAcceptance(uuid4())
        with engine.connect() as conn:
            validate_effect_origin(conn, lease.context, origin)
            with pytest.raises(AuditIntegrityError, match="Proposal acceptance cannot create a blob"):
                validate_blob_creation_origin(conn, lease.context, origin)


def test_effect_origin_policy_explicitly_covers_every_operation_kind() -> None:
    assert set(_EFFECT_ORIGIN_TYPES_BY_KIND) == set(SessionOperationKind)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", tuple(SessionOperationKind), ids=lambda kind: kind.value)
@pytest.mark.parametrize(
    ("origin_type", "allowed_kinds"),
    [
        (ComposerToolCall, (SessionOperationKind.COMPOSE,)),
        (UserRequest, (SessionOperationKind.CREATE, SessionOperationKind.COMPOSE, SessionOperationKind.ARCHIVE)),
        (SnapshotImport, (SessionOperationKind.CREATE,)),
        (ProposalAcceptance, (SessionOperationKind.PROPOSAL,)),
        (ForkCopy, (SessionOperationKind.SESSION_FORK,)),
    ],
)
async def test_effect_origin_decision_by_operation_kind(
    operation_store, kind: SessionOperationKind, origin_type: type[EffectOrigin], allowed_kinds: tuple[SessionOperationKind, ...]
) -> None:
    engine, repository, _authority, service, session_id = operation_store
    lease = await SessionOperationLease.acquire(
        repository, session_id=session_id, operation_kind=kind, owner_instance_id="test-owner", lease_seconds=30
    )
    async with lease:
        attempt_id = str(uuid4())
        user_message_id = str(uuid4())
        if kind is SessionOperationKind.COMPOSE and origin_type is ComposerToolCall:
            with engine.begin() as conn:
                grant_test_pipeline_user(conn, identity_id="alice")
            user = await service.add_message(
                session_id, "user", "Build this pipeline", writer_principal="route_user_message", session_operation_context=lease.context
            )
            attempt = await service.begin_provider_attempt(session_operation_context=lease.context, source="composer")
            attempt_id = attempt.attempt_id
            user_message_id = str(user.id)

        origins: dict[type[EffectOrigin], EffectOrigin] = {
            ComposerToolCall: ComposerToolCall(
                ToolEffectBinding(lease.context.fence, attempt_id, user_message_id, "blob-call", "create_blob", str(uuid4()))
            ),
            UserRequest: UserRequest(),
            SnapshotImport: SnapshotImport(),
            ProposalAcceptance: ProposalAcceptance(uuid4()),
            ForkCopy: ForkCopy(),
        }
        origin = origins[origin_type]
        with engine.connect() as conn:
            if kind in allowed_kinds:
                validate_effect_origin(conn, lease.context, origin)
            else:
                with pytest.raises(AuditIntegrityError, match="Blob effect origin does not have the required operation custody"):
                    validate_effect_origin(conn, lease.context, origin)


@pytest.mark.asyncio
async def test_archive_user_origin_refuses_a_composer_attempt_on_the_same_fence(operation_store) -> None:
    engine, repository, _authority, service, session_id = operation_store
    lease = await SessionOperationLease.acquire(
        repository, session_id=session_id, operation_kind=SessionOperationKind.ARCHIVE, owner_instance_id="test-owner", lease_seconds=30
    )
    async with lease:
        with engine.begin() as conn:
            grant_test_pipeline_user(conn, identity_id="alice")
            validate_effect_origin(conn, lease.context, UserRequest())
            # The dispatch service accepts Composer attempts only under COMPOSE.
            # Plant this persisted history through the owned connection writer.
            begin_provider_attempt_on_connection(
                conn, session_operation_context=lease.context, source="composer", policy=service._chargeable_admission_policy
            )
        with engine.connect() as conn, pytest.raises(AuditIntegrityError, match="User effect origin has Composer provider custody"):
            validate_effect_origin(conn, lease.context, UserRequest())


@pytest_asyncio.fixture
async def compose_job_fence(tmp_path: Path):
    app, service, engine, _composer = _file_app(tmp_path)
    owner = service.session_operation_owner_instance_id
    authority = ComposerAsyncOperationAuthority(engine, owner_instance_id=owner, claim_lease_seconds=30)
    try:
        record = await _admit(app, service, authority, operation_id=str(uuid4()))
        (claim,) = authority.claim_next(limit=1)
        context = service.session_operation_authority.start_composer_async_operation(
            claim, owner_instance_id=owner, lease_seconds=30, auth_provider_type=app.state.settings.auth_provider
        )
        persisted = authority.get(session_id=record.session_id, operation_id=record.operation_id)
        assert persisted is not None and persisted.kind == "compose_message" and persisted.status == "running"
        assert (str(persisted.session_id), persisted.session_operation_id, persisted.session_operation_epoch) == (
            context.fence.session_id,
            context.fence.operation_id,
            context.fence.operation_epoch,
        )
        yield engine, context
    finally:
        engine.dispose()


def test_compose_job_refuses_user_origin_before_first_attempt(compose_job_fence) -> None:
    engine, context = compose_job_fence
    with engine.begin() as conn:
        attempts = quota_provider_attempts_table.c
        assert conn.execute(select(attempts.attempt_id).where(attempts.session_id == context.fence.session_id)).first() is None
        with pytest.raises(AuditIntegrityError, match="User effect origin has Composer job custody"):
            validate_effect_origin(conn, context, UserRequest())


def test_compose_job_refuses_user_origin_only_on_its_exact_fence(compose_job_fence) -> None:
    engine, context = compose_job_fence
    fence = context.fence
    # Change each comparison input independently while keeping the real job row fixed.
    other_fences = (
        replace(fence, session_id=str(uuid4())),
        replace(fence, operation_id=str(uuid4())),
        replace(fence, operation_epoch=fence.operation_epoch + 1),
    )
    with engine.begin() as conn:
        for other_fence in other_fences:
            validate_effect_origin(conn, replace(context, fence=other_fence), UserRequest())


def test_prompt_save_admits_user_origin_on_its_compose_fence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _service, _blobs, session_id, blob, _second, _events = _live_prompt_setup(tmp_path)
    replace_blob = BlobReplacementCoordinator.replace_blob
    checked: list[SessionOperationContext] = []

    def check_prompt_replacement(driver, *, context, on_metadata_commit, **kwargs):
        def check_origin(conn, content, transaction):
            assert context.operation_kind is SessionOperationKind.COMPOSE
            assert context.fence.session_id == session_id
            validate_effect_origin(conn, context, UserRequest())
            checked.append(context)
            on_metadata_commit(conn, content, transaction)

        return replace_blob(driver, context=context, on_metadata_commit=check_origin, **kwargs)

    monkeypatch.setattr(BlobReplacementCoordinator, "replace_blob", check_prompt_replacement)
    response = _save(client, session_id, blob["id"], "after\n", blob["content_hash"])
    assert response.status_code == 200, response.text
    assert len(checked) == 1
    assert client.get(f"/api/sessions/{session_id}/blobs/{blob['id']}/content").content == b"after\n"


@pytest_asyncio.fixture
async def approval_receipt(operation_store):
    engine, _repository, _authority, service, session_id = operation_store
    with engine.begin() as conn:
        grant_test_pipeline_user(conn, identity_id="alice")
    with fenced_operation_context(engine, session_id, owner_instance_id="test-owner") as context:
        user = await service.add_message(
            session_id, "user", "Build this pipeline", writer_principal="route_user_message", session_operation_context=context
        )
        attempt = await service.begin_provider_attempt(session_operation_context=context, source="composer")
        binding = ToolEffectBinding(
            fence=context.fence,
            provider_attempt_id=attempt.attempt_id,
            user_message_id=str(user.id),
            tool_call_id="set-pipeline-call",
            tool_name="set_pipeline",
            admission_reference=stand_in_admission("set_pipeline", session_id).reference,
            proposal_locator=uuid4(),
        )
        with engine.begin() as conn:
            insert_composer_effect_receipt(
                conn,
                context=context,
                origin=ComposerToolCall(binding),
                effect_kind=EffectKind.APPROVAL_CUSTODY,
                arguments=EffectArgumentsDigest.empty(),
                snapshot=EffectResultSnapshot(str(uuid4()), "a" * 64, 1, "ready"),
            )
        yield engine, service, session_id, context, binding


@pytest.mark.asyncio
async def test_unrealised_approval_locator_stays_unsettled_after_exact_p4_success(approval_receipt) -> None:
    engine, service, session_id, context, binding = approval_receipt
    (before,) = await service.read_composer_effect_receipts(session_id)
    assert before.receipt.proposal_locator == binding.proposal_locator
    assert before.outcome == "missing_evidence"
    assert before.evidence_id is None

    audit = begin_dispatch(binding.tool_call_id, binding.tool_name, {}, version_before=1, actor="composer-web:user:alice")
    success = replace(
        finish_success(audit, result_payload={"success": True}, version_after=2),
        admission=stand_in_admission(binding.tool_name, session_id),
    )
    draft = private_tool_invocation_draft(success, session_id=str(session_id), session_operation_context=context)
    await service.add_messages_atomic(
        session_id, (draft,), composition_state_id=None, writer_principal="compose_loop", session_operation_context=context
    )

    (after,) = await service.read_composer_effect_receipts(session_id)
    assert after.receipt == before.receipt
    assert after.outcome == "audited_partial"
    assert after.evidence_id == diagnostic_evidence_identity("tool-authoring", binding.tool_call_id)
    with engine.connect() as conn:
        proposal_id = composition_proposals_table.c.id
        assert conn.execute(select(proposal_id).where(proposal_id == str(binding.proposal_locator))).one_or_none() is None
        assert conn.execute(select(composer_tool_effect_receipts_table.c.settled_at)).scalar_one() is None
    service.session_operation_authority.release(context)
    assert await service.unsettled_effect_receipts(session_id) == (after,)


@asynccontextmanager
async def _bound_compose_turn(tmp_path: Path, *, files: list[BlobRecord] | None = None):
    app, service, engine, _composer = _file_app(tmp_path)
    owner = service.session_operation_owner_instance_id
    authority = ComposerAsyncOperationAuthority(engine, owner_instance_id=owner, claim_lease_seconds=30)
    try:
        record = await _admit(app, service, authority, operation_id=str(uuid4()))
        session_id = record.session_id
        lease = await SessionOperationLease.acquire(
            service.session_operation_authority,
            session_id=session_id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=owner,
            lease_seconds=30,
        )
        async with lease:
            if files is not None:
                blobs = BlobServiceImpl(engine, tmp_path, session_operation_authority=service.session_operation_authority)
                for filename, content, mime in (
                    ("existing.csv", b"value\n1\n", "text/csv"),
                    ("prompt.txt", b"Classify {{ row.value }}", "text/plain"),
                    ("other.txt", b"Unrelated content", "text/plain"),
                ):
                    files.append(
                        await blobs.create_blob(
                            session_id, filename, content, mime, session_operation_context=lease.context, origin=UserRequest()
                        )
                    )
            earlier = await service.add_message(
                session_id, "user", "Earlier request", writer_principal="route_user_message", session_operation_context=lease.context
            )
        (claim,) = authority.claim_next(limit=1)
        context = service.session_operation_authority.start_composer_async_operation(
            claim, owner_instance_id=owner, lease_seconds=30, auth_provider_type=app.state.settings.auth_provider
        )
        ingress = await service.add_message_with_transcript(
            session_id,
            "user",
            "Answer plainly",
            operation_id=UUID(record.operation_id),
            requested_state_id=None,
            writer_principal="route_user_message",
            session_operation_context=context,
            running=ComposerOperationRunning(claim=claim, session_operation_context=context),
        )
        job = authority.get(session_id=session_id, operation_id=record.operation_id)
        assert job is not None and job.status == "running" and job.user_message_id == ingress.message.id
        assert earlier.id != ingress.message.id
        attempt = await service.begin_provider_attempt(session_operation_context=context, source="composer")
        binding = ToolEffectBinding(
            context.fence,
            attempt.attempt_id,
            str(ingress.message.id),
            "bound-call",
            "create_blob",
            stand_in_admission("create_blob", session_id).reference,
        )
        yield engine, service, session_id, context, binding, str(earlier.id)
    finally:
        engine.dispose()


@pytest_asyncio.fixture
async def bound_compose_turn(tmp_path: Path):
    async with _bound_compose_turn(tmp_path) as turn:
        yield turn


def test_job_receipt_insert_refuses_another_user_message(bound_compose_turn) -> None:
    engine, _service, _session_id, context, binding, earlier_id = bound_compose_turn
    snapshot = EffectResultSnapshot(str(uuid4()), "a" * 64, 1, "ready")
    wrong_origin = ComposerToolCall(replace(binding, user_message_id=earlier_id))
    with engine.begin() as conn, pytest.raises(AuditIntegrityError, match="Composer job user message"):
        insert_composer_effect_receipt(
            conn,
            context=context,
            origin=wrong_origin,
            effect_kind=EffectKind.CREATE,
            arguments=EffectArgumentsDigest.empty(),
            snapshot=snapshot,
        )


@pytest.mark.asyncio
async def test_job_receipt_read_refuses_another_user_message(bound_compose_turn) -> None:
    engine, service, session_id, context, binding, earlier_id = bound_compose_turn
    table = composer_tool_effect_receipts_table
    with engine.begin() as conn:
        insert_composer_effect_receipt(
            conn,
            context=context,
            origin=ComposerToolCall(binding),
            effect_kind=EffectKind.CREATE,
            arguments=EffectArgumentsDigest.empty(),
            snapshot=EffectResultSnapshot(str(uuid4()), "a" * 64, 1, "ready"),
        )
    (valid,) = await service.read_composer_effect_receipts(session_id)
    assert valid.receipt.user_message_id == binding.user_message_id
    with engine.begin() as conn:
        assert conn.execute(update(table).where(table.c.session_id == str(session_id)).values(user_message_id=earlier_id)).rowcount == 1
    with pytest.raises(AuditIntegrityError, match="Composer job user message"):
        await service.read_composer_effect_receipts(session_id)


@pytest.fixture
def deletion_receipt(bound_compose_turn):
    engine, service, session_id, context, binding, _earlier_id = bound_compose_turn
    blob_id = uuid4()
    snapshot = EffectResultSnapshot(str(blob_id), "a" * 64, 1, "deleted")
    with engine.begin() as conn:
        insert_composer_effect_receipt(
            conn,
            context=context,
            origin=ComposerToolCall(replace(binding, tool_name="delete_blob")),
            effect_kind=EffectKind.DELETE,
            arguments=EffectArgumentsDigest.delete_blob(blob_id=blob_id),
            snapshot=snapshot,
        )
    return engine, service, session_id, snapshot


@pytest.mark.asyncio
async def test_composer_deletion_without_file_or_hash_refuses_nonzero_size(tmp_path: Path) -> None:
    files: list[BlobRecord] = []
    async with _bound_compose_turn(tmp_path, files=files) as (engine, service, session_id, context, binding, _earlier_id):
        blob = files[0]
        repository = service.session_operation_authority
        origin = ComposerToolCall(replace(binding, tool_name="delete_blob"))
        blob_id_matches = blobs_table.c.id == str(blob.id)
        blob_row = select(blobs_table).where(blob_id_matches)
        receipts = select(composer_tool_effect_receipts_table).where(composer_tool_effect_receipts_table.c.session_id == str(session_id))
        plans = select(blob_deletion_cleanups_table).where(blob_deletion_cleanups_table.c.session_id == str(session_id))

        def prepare_deletion(expected: BlobRecord) -> BlobDeletionPlan:
            return repository.mutate(
                context,
                lambda transaction: transaction.blobs.prepare_blob_deletion(
                    blob_id=expected.id,
                    tombstone_path=f"{expected.storage_path}.delete",
                    blob_snapshot_hash=blob_record_snapshot_hash(expected),
                    expected_file_present=False,
                    expected_file_size=None,
                    expected_file_hash=None,
                    origin=origin,
                ),
            )

        Path(blob.storage_path).unlink()
        with engine.begin() as conn:
            assert conn.execute(update(blobs_table).where(blob_id_matches).values(status="error", content_hash=None)).rowcount == 1
            before = conn.execute(blob_row).one()
            assert before.content_hash is None and before.size_bytes > 0
            assert conn.execute(receipts).all() == []
            assert conn.execute(plans).all() == []

        expected = repository.mutate(context, lambda transaction: transaction.blobs.read_blob(blob_id=blob.id))
        with pytest.raises(AuditIntegrityError, match=r"^Composer blob deletion with no file or hash requires zero recorded bytes$"):
            prepare_deletion(expected)

        with engine.begin() as conn:
            assert conn.execute(blob_row).one() == before
            assert conn.execute(receipts).all() == []
            assert conn.execute(plans).all() == []
            assert conn.execute(update(blobs_table).where(blob_id_matches).values(size_bytes=0)).rowcount == 1

        expected = repository.mutate(context, lambda transaction: transaction.blobs.read_blob(blob_id=blob.id))
        plan = prepare_deletion(expected)
        assert plan.blob == expected
        with engine.connect() as conn:
            persisted = conn.execute(plans).one()
            assert (persisted.blob_id, persisted.phase, persisted.expected_file_present) == (str(blob.id), "intent", False)


@pytest.mark.parametrize(
    ("content_hash", "size_bytes", "status", "accepted"),
    [
        pytest.param(None, 0, "deleted", True, id="absent-file"),
        pytest.param(None, 1, "deleted", False, id="null-hash-with-bytes"),
        pytest.param(None, 0, "ready", False, id="null-hash-on-ready"),
        pytest.param("G" * 64, 0, "deleted", False, id="invalid-hash"),
    ],
)
def test_sqlite_checks_result_snapshot_content_hash(deletion_receipt, content_hash, size_bytes, status, accepted) -> None:
    engine, _service, session_id, snapshot = deletion_receipt
    payload = snapshot.to_dict() | {"content_hash": content_hash, "size_bytes": size_bytes, "status": status}
    receipts = composer_tool_effect_receipts_table
    statement = (
        update(receipts)
        .where(receipts.c.session_id == str(session_id), receipts.c.blob_id == snapshot.blob_id)
        .values(result_snapshot=payload, result_hash=stable_hash(payload))
    )
    if accepted:
        with engine.begin() as conn:
            assert conn.execute(statement).rowcount == 1
    else:
        with pytest.raises(IntegrityError, match="ck_composer_effect_receipts_snapshot_content_hash"), engine.begin() as conn:
            conn.execute(statement)


@pytest.mark.asyncio
async def test_receipt_decoder_refuses_null_hash_with_nonzero_size(deletion_receipt) -> None:
    engine, service, session_id, snapshot = deletion_receipt
    (valid,) = await service.read_composer_effect_receipts(session_id)
    assert valid.receipt.result_snapshot == snapshot
    payload = snapshot.to_dict() | {"content_hash": None}
    receipts = composer_tool_effect_receipts_table
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA ignore_check_constraints = ON")
        try:
            assert (
                conn.execute(
                    update(receipts)
                    .where(receipts.c.session_id == str(session_id), receipts.c.blob_id == snapshot.blob_id)
                    .values(result_snapshot=payload, result_hash=stable_hash(payload))
                ).rowcount
                == 1
            )
            conn.commit()
        finally:
            conn.exec_driver_sql("PRAGMA ignore_check_constraints = OFF")

    with pytest.raises(AuditIntegrityError, match="invalid blob metadata"):
        await service.read_composer_effect_receipts(session_id)


def _create_blob_evidence(context: SessionOperationContext, call_id: str):
    fence = context.fence
    return build_private_tool_evidence(
        session_id=fence.session_id,
        operation_id=fence.operation_id,
        operation_epoch=fence.operation_epoch,
        tool_call_id=call_id,
        tool_name="create_blob",
        status="success",
        arguments_canonical="{}",
        result_canonical='{"success":true}',
        admission=stand_in_admission("create_blob", fence.session_id),
    )


@pytest.mark.asyncio
async def test_chat_insert_requires_typed_private_evidence_and_settles_atomically(operation_store) -> None:
    engine, _repository, _authority, service, session_id = operation_store
    sid = str(session_id)
    messages = chat_messages_table
    receipts = composer_tool_effect_receipts_table
    audit_rows = select(
        messages.c.id,
        messages.c.tool_calls,
        messages.c.private_call_operation_id,
        messages.c.private_call_operation_epoch,
        messages.c.private_call_tool_call_id,
    ).where(messages.c.session_id == sid, messages.c.role == "audit")
    marker = select(receipts.c.settled_at, receipts.c.settlement_kind, receipts.c.settlement_evidence_id, receipts.c.settlement_message_id)
    with fenced_operation_context(engine, session_id) as context:
        await seed_create_effect_receipts(service, context, {"typed": None})
        evidence = _create_blob_evidence(context, "typed")
        envelope = evidence.to_envelope()
        with engine.connect() as conn:
            assert conn.execute(audit_rows).all() == []
            assert tuple(conn.execute(marker).one()) == (None, None, None, None)
        with pytest.raises(AuditIntegrityError, match="requires the typed chat writer"):
            await service.add_message(
                session_id, "audit", "private", writer_principal="compose_loop", tool_calls=[envelope], session_operation_context=context
            )
        with service._session_process_locked_begin(sid) as conn, service._session_write_lock(conn, sid):
            fields = {
                "role": "audit",
                "content": "private",
                "raw_content": None,
                "sequence_no": service._reserve_sequence_range(conn, sid, count=1),
                "writer_principal": "compose_loop",
                "composition_state_id": None,
                "tool_call_id": None,
                "parent_assistant_id": None,
                "created_at": service._now(),
                "session_operation_context": context,
            }

            class EnvelopeList(list):
                pass

            class EnvelopeDict(dict):
                pass

            for raw in ([{"_kind": "ordinary"}, envelope], EnvelopeList([envelope]), [EnvelopeDict(envelope)], EnvelopeDict(envelope)):
                with pytest.raises(AuditIntegrityError, match="requires the typed chat writer"):
                    service._insert_chat_message(conn, session_id=sid, **fields, tool_calls=raw)
            assert conn.execute(audit_rows).all() == []
            assert tuple(conn.execute(marker).one()) == (None, None, None, None)
            message_id = service._insert_chat_message(conn, session_id=sid, **fields, private_evidence=evidence)
            stored = conn.execute(audit_rows).one()
            decoded = ComposerDiagnosticEvidence.from_envelope(stored.tool_calls[0], expected_session_id=sid)
            assert stored == (message_id, [envelope], decoded.operation_id, decoded.operation_epoch, decoded.tool_call_id)
            settled_at, kind, evidence_id, marker_message_id = conn.execute(marker).one()
            assert settled_at is not None
            assert (kind, evidence_id, marker_message_id) == ("invocation", evidence.evidence_id, message_id)
            ordinary_fields = fields | {
                "role": "system",
                "content": "Ordinary system message",
                "writer_principal": "route_system_message",
                "sequence_no": service._reserve_sequence_range(conn, sid, count=1),
            }
            ordinary_id = service._insert_chat_message(conn, session_id=sid, **ordinary_fields, tool_calls=[{"_kind": "ordinary"}])
    with engine.connect() as conn:
        assert conn.execute(audit_rows).one() == stored
        assert conn.execute(marker).one() == (settled_at, kind, evidence_id, marker_message_id)
        assert conn.execute(
            select(
                messages.c.tool_calls,
                messages.c.private_call_operation_id,
                messages.c.private_call_operation_epoch,
                messages.c.private_call_tool_call_id,
            ).where(messages.c.id == ordinary_id)
        ).one() == ([{"_kind": "ordinary"}], None, None, None)
    assert await service.unsettled_effect_receipts(session_id) == ()


@pytest.mark.asyncio
async def test_ordinary_chat_writers_leave_call_locator_null(operation_store) -> None:
    engine, _repository, _authority, service, session_id = operation_store
    messages = chat_messages_table.c
    inserts = []

    def capture(_conn, _cursor, statement, parameters, execution, _executemany):
        compiled = execution.compiled
        if compiled is not None and isinstance(compiled.statement, Insert) and compiled.statement.table is chat_messages_table:
            inserts.append((statement, parameters))

    with fenced_operation_context(engine, session_id) as context:
        event.listen(engine, "before_cursor_execute", capture)
        try:
            direct = await service.add_message(
                session_id, "user", "Ordinary request", writer_principal="route_user_message", session_operation_context=context
            )
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        await service.add_messages_atomic(
            session_id,
            (AuditMessageDraft(role="audit", content="Ordinary audit", tool_calls=({"_kind": "ordinary"},)),),
            writer_principal="compose_loop",
            session_operation_context=context,
        )
        evidence = _create_blob_evidence(context, "typed-cohort")
        await service.add_messages_atomic(
            session_id,
            (AuditMessageDraft(role="audit", content="Private audit", tool_calls=(evidence.to_envelope(),)),),
            writer_principal="compose_loop",
            session_operation_context=context,
        )
    ((sql, parameters),) = inserts
    assert "private_call_" not in sql
    with engine.connect() as conn:
        assert conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, parameters).all() == []
        rows = conn.execute(
            select(
                messages.content,
                messages.tool_calls,
                messages.private_call_operation_id,
                messages.private_call_operation_epoch,
                messages.private_call_tool_call_id,
            )
            .where(messages.session_id == str(session_id))
            .order_by(messages.sequence_no)
        ).all()
    ordinary, audit, typed = rows
    assert ordinary == (direct.content, None, None, None, None)
    assert audit == ("Ordinary audit", [{"_kind": "ordinary"}], None, None, None)
    decoded = ComposerDiagnosticEvidence.from_envelope(typed.tool_calls[0], expected_session_id=str(session_id))
    assert typed[2:] == (decoded.operation_id, decoded.operation_epoch, decoded.tool_call_id)


@pytest.mark.asyncio
async def test_settling_read_refuses_new_message_with_a_different_stored_key(operation_store, monkeypatch) -> None:
    engine, _repository, _authority, service, session_id = operation_store
    messages = chat_messages_table
    settle = composer_effect_receipts.settle_composer_effect_receipts_for_evidence

    def write_wrong_key(conn, evidence, *, message_id):
        assert (
            conn.execute(update(messages).where(messages.c.id == message_id).values(private_call_tool_call_id="different-call")).rowcount
            == 1
        )
        settle(conn, evidence, message_id=message_id)

    monkeypatch.setattr(composer_effect_receipts, "settle_composer_effect_receipts_for_evidence", write_wrong_key)
    with fenced_operation_context(engine, session_id) as context:
        await seed_create_effect_receipts(service, context, {"wrong-key": None})
        evidence = _create_blob_evidence(context, "wrong-key")
        draft = AuditMessageDraft(role="audit", content="Private audit", tool_calls=(evidence.to_envelope(),))
        with pytest.raises(AuditIntegrityError, match="settlement evidence differs from its stored call key"):
            await service.add_messages_atomic(session_id, (draft,), writer_principal="compose_loop", session_operation_context=context)
    with engine.connect() as conn:
        assert conn.execute(select(messages.c.id).where(messages.c.role == "audit")).all() == []
        assert conn.execute(select(composer_tool_effect_receipts_table.c.settled_at)).scalar_one() is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"role": "system"},
        {"role": "assistant"},
        {"writer_principal": "run_diagnostics"},
        {"writer_principal": "route_user_message"},
        {"private_call_operation_epoch": None},
    ],
)
async def test_sqlite_chat_private_call_check(operation_store, change) -> None:
    engine, _repository, _authority, service, session_id = operation_store
    with fenced_operation_context(engine, session_id) as context:
        await seed_create_effect_receipts(service, context, {"located": True})
    messages = chat_messages_table
    owned = (messages.c.session_id == str(session_id), messages.c.private_call_tool_call_id == "located")
    with engine.connect() as conn:
        assert conn.execute(select(messages.c.role, messages.c.writer_principal).where(*owned)).one() == ("audit", "compose_loop")
    with pytest.raises(IntegrityError, match="ck_chat_messages_private_call_custody"), engine.begin() as conn:
        conn.execute(update(messages).where(*owned).values(**change))


@pytest.mark.asyncio
async def test_cohort_conversion_refuses_extra_private_envelope_before_any_insert(operation_store, monkeypatch) -> None:
    engine, _repository, _authority, service, session_id = operation_store
    before = await service.get_messages(session_id, limit=None)
    original = sessions_service.uncheckpointed_envelopes

    def append_extra(conn, *, session_id, envelopes):
        retained = original(conn, session_id=session_id, envelopes=envelopes)
        return (*retained, {"_kind": "unexpected companion"})

    monkeypatch.setattr(sessions_service, "uncheckpointed_envelopes", append_extra)
    with fenced_operation_context(engine, session_id) as context:
        evidence = _create_blob_evidence(context, "cohort")
        draft = AuditMessageDraft(role="audit", content="private", tool_calls=(evidence.to_envelope(),))
        writes: list[str] = []

        def record_write(_conn, _cursor, statement, _parameters, execution, _executemany):
            if execution.compiled is not None and isinstance(execution.compiled.statement, (Insert, Update, Delete)):
                writes.append(statement)

        with pytest.raises(AuditIntegrityError, match="requires exactly one audit envelope"):
            event.listen(engine, "before_cursor_execute", record_write)
            try:
                await service.add_messages_atomic(session_id, (draft,), writer_principal="compose_loop", session_operation_context=context)
            finally:
                event.remove(engine, "before_cursor_execute", record_write)
        assert writes == []
    assert await service.get_messages(session_id, limit=None) == before


def _reads_chat_messages(statement: ClauseElement) -> bool:
    return any(
        isinstance(node, Select) and any(part is chat_messages_table for part in visitors.iterate(node))
        for node in visitors.iterate(statement)
    )


def _compiled_database_now(conn: Connection) -> datetime:
    return database_now_value(conn.execute(select(database_now_column(conn.dialect.name))).scalar_one())


def _settling_statement_kind(clause: ClauseElement | None) -> tuple[str, str] | None:
    if isinstance(clause, Insert):
        return ("insert", clause.table.name)
    if isinstance(clause, Update):
        return ("update", clause.table.name)
    if not isinstance(clause, Select):
        return None

    columns = clause.selected_columns
    froms = clause.get_final_froms()
    if (
        froms == [session_operation_fences_table]
        and len(columns) == 1
        and columns.contains_column(session_operation_fences_table.c.session_id)
    ):
        return ("select", "session_operation_fences")
    if froms == [composer_async_operations_table] and columns.contains_column(composer_async_operations_table.c.operation_id):
        return ("select", "composer_async_operations")
    if froms == [chat_messages_table] and columns.contains_column(chat_messages_table.c.private_call_tool_call_id):
        return ("select evidence", "chat_messages")
    anchor = columns.get("anchor_id")
    if (
        isinstance(anchor, Label)
        and anchor.element is chat_messages_table.c.id
        and columns.contains_column(composer_tool_effect_receipts_table.c.session_id)
    ):
        return ("select anchor", "composer_tool_effect_receipts")
    if clause.compare(select(database_now_column("sqlite"))):
        return ("select clock", "")
    return None


def _assert_settling_chat_read_plans(conn, statements) -> int:
    expected_inventory = [
        ("select clock", ""),
        ("select", "session_operation_fences"),
        ("select", "composer_async_operations"),
        ("insert", "chat_messages"),
        ("select anchor", "composer_tool_effect_receipts"),
        ("select evidence", "chat_messages"),
        ("select clock", ""),
        ("update", "composer_tool_effect_receipts"),
    ]
    inventory = [_settling_statement_kind(clause) for clause, _, _ in statements]
    assert inventory == expected_inventory, [(kind, sql) for kind, (_, sql, _) in zip(inventory, statements, strict=True)]

    evidence_read = inventory.index(("select evidence", "chat_messages"))
    anchor_read = inventory.index(("select anchor", "composer_tool_effect_receipts"))
    _, anchor_sql, anchor_params = statements[anchor_read]
    anchor_plan = [row.detail for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + anchor_sql, anchor_params)]
    assert [step for step in anchor_plan if "chat_messages" in step] == [
        "SEARCH chat_messages USING INDEX sqlite_autoindex_chat_messages_2 (id=? AND session_id=?) LEFT-JOIN"
    ], anchor_plan

    _, sql, parameters = statements[evidence_read]
    plan = [row.detail for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, parameters)]
    searches = [step for step in plan if "chat_messages" in step]
    assert len(searches) == 3, plan
    assert all(step.startswith("SEARCH chat_messages") for step in searches), plan
    assert any(
        "ix_chat_messages_private_call" in step
        and "(session_id=? AND private_call_operation_id=? AND private_call_operation_epoch=? AND private_call_tool_call_id=?)" in step
        for step in searches
    ), plan
    assert sum("(id=?" in step for step in searches) == 2, plan
    return inventory.count(("select evidence", "chat_messages"))


@pytest.mark.asyncio
async def test_receipt_settling_write_uses_key_seeks_at_both_transcript_sizes(operation_store, monkeypatch) -> None:
    engine, _repository, _authority, service, session_id = operation_store
    sid = str(session_id)
    statements = []

    def capture(_conn, _cursor, statement, parameters, execution, _executemany):
        compiled = execution.compiled
        statements.append((compiled.statement if compiled is not None else None, statement, parameters))

    with fenced_operation_context(engine, session_id) as context:
        await seed_create_effect_receipts(service, context, {"fixed-missing": None, "fixed-partial": False})
        previous_turns = 0
        evidence_select_counts = []
        for prior_turns in (1, 8):
            for turn in range(previous_turns, prior_turns):
                await service.add_message(
                    session_id, "user", f"Prior request {turn}", writer_principal="route_user_message", session_operation_context=context
                )
                await service.add_message(
                    session_id, "assistant", f"Prior answer {turn}", writer_principal="compose_loop", session_operation_context=context
                )
            call_id = f"settle-after-{prior_turns}"
            await seed_create_effect_receipts(service, context, {call_id: None})
            evidence = _create_blob_evidence(context, call_id)
            with (
                service._session_process_locked_begin(sid) as conn,
                service._session_write_lock(conn, sid),
                monkeypatch.context() as patch,
            ):
                sequence_no = service._reserve_sequence_range(conn, sid, count=1)
                statements.clear()
                # Keep both database-clock reads inside the inventory as compiled SELECTs.
                patch.setattr(sessions_service, "database_now", _compiled_database_now)
                patch.setattr(composer_effect_receipts, "database_now", _compiled_database_now)
                event.listen(conn, "before_cursor_execute", capture)
                try:
                    message_id = service._insert_chat_message(
                        conn,
                        session_id=sid,
                        role="audit",
                        content="private",
                        raw_content=None,
                        sequence_no=sequence_no,
                        writer_principal="compose_loop",
                        composition_state_id=None,
                        tool_call_id=None,
                        parent_assistant_id=None,
                        created_at=service._now(),
                        session_operation_context=context,
                        private_evidence=evidence,
                    )
                finally:
                    event.remove(conn, "before_cursor_execute", capture)
                evidence_select_counts.append(_assert_settling_chat_read_plans(conn, statements))
                receipts = composer_tool_effect_receipts_table.c
                assert (
                    conn.execute(select(receipts.settlement_message_id).where(receipts.tool_call_id == call_id)).scalar_one() == message_id
                )
            previous_turns = prior_turns
        assert evidence_select_counts == [1, 1]
    assert {item.tool_call_id: item.outcome for item in await service.unsettled_effect_receipts(session_id)} == {
        "fixed-missing": "missing_evidence",
        "fixed-partial": "audited_partial",
    }


def _assert_sequence_allocator_shape(clause: ClauseElement) -> None:
    assert isinstance(clause, Select), clause
    (coalesce,) = clause.selected_columns
    assert isinstance(coalesce, Function) and coalesce.name == "coalesce", clause
    maximum, fallback = coalesce.clauses
    assert isinstance(maximum, Function) and maximum.name == "max", clause
    (max_arg,) = maximum.clauses
    assert max_arg is chat_messages_table.c.sequence_no, clause
    assert isinstance(fallback, BindParameter) and fallback.value == 0, clause

    where = clause.whereclause
    assert isinstance(where, BinaryExpression), clause
    assert where.left is chat_messages_table.c.session_id and where.operator is operators.eq, clause
    assert isinstance(where.right, BindParameter), clause


@pytest.mark.asyncio
async def test_ordinary_add_message_has_fixed_write_cost_at_both_transcript_sizes(operation_store) -> None:
    engine, _repository, _authority, service, _session_id = operation_store
    statement_counts = []
    statements = []
    chat_insert_parameters = []
    chat_reads = []

    def capture(_conn, _cursor, statement, parameters, execution, _executemany):
        statements.append(statement)
        compiled = execution.compiled
        if compiled is not None:
            clause = compiled.statement
            if isinstance(clause, Insert) and clause.table is chat_messages_table:
                chat_insert_parameters.append(parameters)
            if _reads_chat_messages(clause):
                chat_reads.append((clause, statement, parameters))

    for prior_turns in (1, 8):
        session = await service.create_session("alice", f"History of {prior_turns} turns", "local")
        with fenced_operation_context(engine, session.id, owner_instance_id=service.session_operation_owner_instance_id) as context:
            for turn in range(prior_turns):
                await service.add_message(
                    session.id, "user", f"Prior request {turn}", writer_principal="route_user_message", session_operation_context=context
                )
                await service.add_message(
                    session.id, "assistant", f"Prior answer {turn}", writer_principal="compose_loop", session_operation_context=context
                )
            statements.clear()
            chat_insert_parameters.clear()
            chat_reads.clear()
            event.listen(engine, "before_cursor_execute", capture)
            try:
                message = await service.add_message(
                    session.id, "user", "Ordinary request", writer_principal="route_user_message", session_operation_context=context
                )
            finally:
                event.remove(engine, "before_cursor_execute", capture)

        assert message.sequence_no == 2 * prior_turns + 1
        (insert_parameters,) = chat_insert_parameters
        assert len(insert_parameters) == 12
        statement_counts.append(len(statements))
        ((clause, sql, parameters),) = chat_reads
        _assert_sequence_allocator_shape(clause)
        with engine.connect() as conn:
            plan = [row.detail for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, parameters)]
        assert (
            len(plan) == 1 and plan[0].startswith("SEARCH chat_messages ") and "ix_chat_messages_session_sequence (session_id=?)" in plan[0]
        ), plan
    assert statement_counts == [11, 11]


@pytest.mark.asyncio
async def test_partial_evidence_with_tampered_success_digest_is_refused(operation_store) -> None:
    engine, _repository, _authority, service, session_id = operation_store
    with fenced_operation_context(engine, session_id) as context:
        await seed_create_effect_receipts(service, context, {"partial": False})
    (partial,) = await service.unsettled_effect_receipts(session_id)
    assert partial.outcome == "audited_partial"
    messages = chat_messages_table
    with engine.begin() as conn:
        assert conn.execute(select(composer_tool_effect_receipts_table.c.settled_at)).scalar_one() is None
        row = conn.execute(select(messages.c.id, messages.c.tool_calls).where(messages.c.role == "audit")).one()
        (envelope,) = row.tool_calls
        assert envelope["evidence"]["status"] != "success"
        envelope["evidence"]["status"] = "success"
        assert conn.execute(update(messages).where(messages.c.id == row.id).values(tool_calls=[envelope])).rowcount == 1
    with pytest.raises(AuditIntegrityError, match="Private evidence correlation or integrity binding mismatch"):
        await service.unsettled_effect_receipts(session_id)
    with pytest.raises(AuditIntegrityError, match="Private evidence correlation or integrity binding mismatch"):
        await service.export_session_audit(session_id)


@pytest.mark.asyncio
async def test_receipt_readiness_validates_custody_with_every_receipt_settled(operation_store) -> None:
    engine, _repository, _authority, service, session_id = operation_store
    with fenced_operation_context(engine, session_id) as context:
        await seed_create_effect_receipts(service, context, {"settled": True})
    assert await service.unsettled_effect_receipts(session_id) == ()
    messages = chat_messages_table
    receipts = composer_tool_effect_receipts_table
    with engine.begin() as conn:
        marker_message_id = conn.execute(select(receipts.c.settlement_message_id).where(receipts.c.settled_at.is_not(None))).scalar_one()
        tool_calls = conn.execute(select(messages.c.tool_calls).where(messages.c.id == marker_message_id)).scalar_one()
        assert (
            conn.execute(
                update(messages).where(messages.c.id == marker_message_id).values(tool_calls=[{"_kind": "ordinary"}, *tool_calls])
            ).rowcount
            == 1
        )
    with pytest.raises(AuditIntegrityError, match="requires a dedicated Composer audit row"):
        await service.unsettled_effect_receipts(session_id)


@pytest.mark.asyncio
async def test_receipt_settlement_compare_and_set_refuses_second_write(operation_store) -> None:
    engine, _repository, _authority, service, session_id = operation_store
    with fenced_operation_context(engine, session_id) as context:
        await seed_create_effect_receipts(service, context, {"settled": True})
    (finding,) = await service.read_composer_effect_receipts(session_id)
    receipts = composer_tool_effect_receipts_table
    with engine.begin() as conn:
        before = conn.execute(select(receipts)).one()
        assert before.settled_at is not None
        marker = _Settlement(before.settlement_kind, before.settlement_evidence_id, before.settlement_message_id)
        with pytest.raises(AuditIntegrityError, match="lost its compare-and-set"):
            _settle_receipt(conn, finding.receipt, marker)
        assert conn.execute(select(receipts)).one() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["evidence_id", "message_id"])
async def test_full_export_refuses_settlement_marker_with_inexact_evidence_identity(operation_store, changed) -> None:
    engine, _repository, _authority, service, session_id = operation_store
    with fenced_operation_context(engine, session_id) as context:
        await seed_create_effect_receipts(service, context, {"settled": True})
    (finding,) = (await service.export_session_audit(session_id)).composer_effect_receipts
    assert finding.outcome == "settled"
    receipts = composer_tool_effect_receipts_table
    with engine.begin() as conn:
        original = conn.execute(select(receipts)).one()
        if changed == "evidence_id":
            replacement = diagnostic_evidence_identity("tool-authoring", "other-call")
            assert replacement != original.settlement_evidence_id
            changes = {"settlement_evidence_id": replacement}
        else:
            assert original.user_message_id != original.settlement_message_id
            changes = {"settlement_message_id": original.user_message_id}
        assert conn.execute(update(receipts).values(**changes)).rowcount == 1
    with pytest.raises(AuditIntegrityError, match="marker conflicts with its settlement evidence"):
        await service.export_session_audit(session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("same_operation", [False, True], ids=["new-operation", "epoch-only"])
async def test_new_epoch_evidence_does_not_settle_dead_epoch_receipt(operation_store, monkeypatch, same_operation) -> None:
    engine, repository, _authority, service, session_id = operation_store
    stale = repository.acquire(
        session_id=session_id, operation_kind=SessionOperationKind.COMPOSE, owner_instance_id="dead-owner", lease_seconds=30
    )
    await seed_create_effect_receipts(service, stale, {"reused-call": None})
    assert await service.unsettled_effect_receipts(session_id) == ()
    fences = session_operation_fences_table
    with engine.begin() as conn:
        assert (
            conn.execute(
                update(fences)
                .where(fences.c.session_id == str(session_id))
                .values(lease_expires_at=database_now(conn) - timedelta(seconds=1))
            ).rowcount
            == 1
        )
    if same_operation:
        monkeypatch.setattr(coordination_repository, "_new_operation_id", lambda: stale.fence.operation_id)
    decoded_epochs: list[int] = []
    decode = composer_effect_receipts._decode_receipt

    def record_epoch(row):
        decoded_epochs.append(row.operation_epoch)
        return decode(row)

    with fenced_operation_context(engine, session_id) as current:
        assert current.fence.operation_epoch == stale.fence.operation_epoch + 1
        assert (current.fence.operation_id == stale.fence.operation_id) is same_operation
        # An identical call ID has successful evidence under the new fence.
        with monkeypatch.context() as controlled:
            controlled.setattr(composer_effect_receipts, "_decode_receipt", record_epoch)
            await seed_create_effect_receipts(service, current, {"reused-call": True})
        assert decoded_epochs == [current.fence.operation_epoch]
    receipts = composer_tool_effect_receipts_table
    with engine.connect() as conn:
        assert conn.execute(select(receipts.c.operation_epoch, receipts.c.settlement_kind).order_by(receipts.c.operation_epoch)).all() == [
            (stale.fence.operation_epoch, None),
            (current.fence.operation_epoch, "invocation"),
        ]
    (unsettled,) = await service.unsettled_effect_receipts(session_id)
    assert (unsettled.operation_epoch, unsettled.outcome, unsettled.evidence_id) == (stale.fence.operation_epoch, "missing_evidence", None)


@pytest.mark.asyncio
async def test_readiness_reports_incomplete_planner_and_partial_invocation(operation_store) -> None:
    engine, _repository, _authority, service, session_id = operation_store
    with fenced_operation_context(engine, session_id) as context:
        await seed_create_effect_receipts(service, context, {"invocation-success": True, "invocation-partial": False})
        await seed_planner_effect_receipts(
            service,
            context,
            {
                "planner-accepted": PrivateCandidateStatus.ACCEPTED,
                "planner-incomplete": PrivateCandidateStatus.CANDIDATE_EVALUATION_STARTED,
            },
        )
    assert {row.tool_call_id: row.outcome for row in await service.read_composer_effect_receipts(session_id)} == {
        "invocation-success": "settled",
        "invocation-partial": "audited_partial",
        "planner-accepted": "settled",
        "planner-incomplete": "missing_evidence",
    }
    receipts = composer_tool_effect_receipts_table
    with engine.connect() as conn:
        assert dict(conn.execute(select(receipts.c.tool_call_id, receipts.c.settlement_kind)).tuples().all()) == {
            "invocation-success": "invocation",
            "invocation-partial": None,
            "planner-accepted": "planner_candidate",
            "planner-incomplete": None,
        }
    assert {row.tool_call_id: row.outcome for row in await service.unsettled_effect_receipts(session_id)} == {
        "invocation-partial": "audited_partial",
        "planner-incomplete": "missing_evidence",
    }


def _ready_snapshot(blob: BlobRecord) -> EffectResultSnapshot:
    assert blob.status == "ready" and blob.content_hash is not None
    return EffectResultSnapshot(str(blob.id), blob.content_hash, blob.size_bytes, "ready")


@pytest_asyncio.fixture
async def approval_files(tmp_path: Path):
    files: list[BlobRecord] = []
    async with _bound_compose_turn(tmp_path, files=files) as turn:
        engine, service, session_id, context, binding, _earlier_id = turn
        reused, prompt, unrelated = files
        pipeline = {
            "source": {
                "plugin": "csv",
                "blob_id": str(reused.id),
                "on_success": "rows",
                "on_validation_failure": "discard",
                "options": {"schema": {"mode": "observed"}},
            },
            "nodes": [
                {
                    "id": "classify",
                    "node_type": "transform",
                    "plugin": "llm",
                    "input": "rows",
                    "on_success": "main",
                    "on_error": "discard",
                    "options": {"prompt_template": {"blob_ref": str(prompt.id), "mode": "inline_content", "sha256": prompt.content_hash}},
                }
            ],
            "edges": [],
            "outputs": [],
        }
        admission = stand_in_admission("set_pipeline", session_id)
        plan = replace(
            _pipeline_plan_result(tool_call_id=binding.tool_call_id, pipeline=pipeline), custody_result="ready", admission=admission
        )
        approval = replace(binding, tool_name="set_pipeline", admission_reference=admission.reference, proposal_locator=uuid4())

        async def publish(resource: BlobRecord):
            with engine.begin() as conn:
                insert_composer_effect_receipt(
                    conn,
                    context=context,
                    origin=ComposerToolCall(approval),
                    effect_kind=EffectKind.APPROVAL_CUSTODY,
                    arguments=EffectArgumentsDigest(composer_authority_hash(pipeline)),
                    snapshot=_ready_snapshot(resource),
                )
            return await service.create_pipeline_composition_proposal(
                session_id=session_id,
                plan=plan,
                preallocated_proposal_id=approval.proposal_locator,
                summary="Build a pipeline",
                rationale="Test proposal creation evidence",
                affects=(),
                arguments_redacted_json=redact_tool_call_arguments("set_pipeline", pipeline, telemetry=NoopRedactionTelemetry()),
                actor="composer-web:user:alice",
                composer_model_identifier=plan.model_identifier,
                composer_model_version=plan.model_version,
                composer_provider=plan.provider,
                user_message_id=UUID(binding.user_message_id),
                session_operation_context=context,
            )

        yield engine, service, session_id, publish, prompt, unrelated, context, binding


@pytest_asyncio.fixture
async def realised_approval_receipt(approval_files):
    engine, service, session_id, publish, prompt, _unrelated, _context, _binding = approval_files
    proposal = await publish(prompt)
    # Only the new prompt has a creation receipt. The ready source was reused.
    with engine.connect() as conn:
        assert conn.execute(select(composer_tool_effect_receipts_table.c.blob_id)).scalars().all() == [str(prompt.id)]
    return engine, service, session_id, proposal.audit_event_id


@pytest.mark.asyncio
async def test_approval_publication_refuses_unreferenced_blob(approval_files) -> None:
    """sessions/service.py:3451 must reject B before publishing A."""
    engine, _service, _sid, publish, prompt, unrelated, _context, _binding = approval_files
    assert unrelated.id != prompt.id
    with pytest.raises(AuditIntegrityError, match="Approval custody receipt names a blob outside the proposed pipeline"):
        await publish(unrelated)
    with engine.connect() as conn:
        assert conn.execute(select(composition_proposals_table)).first() is None
        assert conn.execute(select(proposal_events_table)).first() is None
        assert conn.execute(select(composer_tool_effect_receipts_table.c.blob_id)).scalar_one() == str(unrelated.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("corruption", ["digest", "envelope_call", "payload_call", "mixed", "locator"])
async def test_approval_publication_refuses_corrupt_evidence_for_its_call(approval_files, corruption) -> None:
    engine, service, sid, publish, prompt, _unrelated, context, binding = approval_files
    audit = begin_dispatch(binding.tool_call_id, "set_pipeline", {}, version_before=1, actor="composer-web:user:alice")
    draft = private_tool_invocation_draft(
        finish_success(audit, result_payload={"success": True}, version_after=1),
        session_id=str(sid),
        session_operation_context=context,
    )
    await service.add_messages_atomic(sid, (draft,), writer_principal="compose_loop", session_operation_context=context)
    messages = chat_messages_table
    with engine.begin() as conn:
        row = conn.execute(select(messages.c.id, messages.c.tool_calls).where(messages.c.role == "audit")).one()
        (envelope,) = row.tool_calls
        stored = [envelope]
        if corruption == "mixed":
            stored.append({"_kind": "unexpected companion"})
            message = "requires dedicated private evidence"
        elif corruption == "locator":
            stored = [_create_blob_evidence(context, "different-call").to_envelope()]
            message = "settlement evidence differs from its stored call key"
        else:
            message = "Private evidence correlation or integrity binding mismatch"
            if corruption == "digest":
                envelope["evidence_sha256"] = "0" * 64
            elif corruption == "envelope_call":
                envelope["tool_call_id"] = "different-call"
            else:
                envelope["evidence"]["tool_call_id"] = "different-call"
                message = "cannot attest to an admitted operation"
        assert conn.execute(update(messages).where(messages.c.id == row.id).values(tool_calls=stored)).rowcount == 1
    with pytest.raises(AuditIntegrityError, match=message):
        await publish(prompt)
    receipts = composer_tool_effect_receipts_table.c
    with engine.connect() as conn:
        assert conn.execute(select(composition_proposals_table)).first() is None
        assert conn.execute(select(proposal_events_table)).first() is None
        assert conn.execute(
            select(receipts.settled_at, receipts.settlement_kind, receipts.settlement_evidence_id, receipts.settlement_message_id)
        ).one() == (None, None, None, None)


@pytest.mark.asyncio
async def test_approval_read_refuses_unreferenced_blob(realised_approval_receipt, approval_files) -> None:
    """Post-settlement receipt corruption is a ruled readiness residual. Full export rechecks membership."""
    engine, service, sid, event_id = realised_approval_receipt
    (positive,) = await service.read_composer_effect_receipts(sid)
    assert positive.outcome == "proposal_backed" and positive.evidence_id == str(event_id)
    _engine, _service, _sid, _publish, prompt, unrelated, context, _binding = approval_files
    service.session_operation_authority.release(context)
    snapshot = _ready_snapshot(unrelated).to_dict()
    table = composer_tool_effect_receipts_table
    with engine.begin() as conn:
        assert conn.execute(select(table.c.settlement_kind)).scalar_one() == "proposal"
        assert (
            conn.execute(
                update(table)
                .where(table.c.blob_id == str(prompt.id))
                .values(blob_id=str(unrelated.id), result_snapshot=snapshot, result_hash=stable_hash(snapshot))
            ).rowcount
            == 1
        )
    assert await service.unsettled_effect_receipts(sid) == ()
    with pytest.raises(AuditIntegrityError, match="Approval custody receipt names a blob outside the proposed pipeline"):
        await service.export_session_audit(sid)


@pytest.mark.asyncio
async def test_approval_receipt_exact_creation_binding_is_proposal_backed(realised_approval_receipt) -> None:
    engine, service, session_id, event_id = realised_approval_receipt
    (finding,) = await service.read_composer_effect_receipts(session_id)
    assert finding.outcome == "proposal_backed"
    assert finding.evidence_id == str(event_id)
    columns = composer_tool_effect_receipts_table.c
    with engine.connect() as conn:
        assert conn.execute(select(columns.settlement_kind, columns.settlement_evidence_id, columns.settlement_message_id)).one() == (
            "proposal",
            str(event_id),
            None,
        )


@pytest.mark.asyncio
async def test_receipt_readiness_decoding_does_not_grow_with_mixed_settled_history(approval_files, monkeypatch: pytest.MonkeyPatch) -> None:
    engine, service, session_id, publish, prompt, _unrelated, context, binding = approval_files
    await publish(prompt)
    await seed_create_effect_receipts(service, context, {"missing": None, "partial": False}, bound_origin=ComposerToolCall(binding))
    service.session_operation_authority.release(context)

    decoded_receipts: list[str] = []
    decoded_evidence: list[str] = []
    decode_receipt = composer_effect_receipts._decode_receipt
    decode_evidence = composer_effect_receipts.ComposerDiagnosticEvidence.from_envelope

    def record_receipt(row):
        receipt = decode_receipt(row)
        decoded_receipts.append(receipt.tool_call_id)
        return receipt

    def record_evidence(envelope, **kwargs):
        evidence = decode_evidence(envelope, **kwargs)
        decoded_evidence.append(evidence.tool_call_id)
        return evidence

    measurements = []
    for settled_count in (1, 8):
        if settled_count == 8:
            with fenced_operation_context(engine, session_id) as context:
                await seed_create_effect_receipts(service, context, {f"invocation-{index}": True for index in range(5)})
                await seed_planner_effect_receipts(
                    service,
                    context,
                    {f"planner-{index}": PrivateCandidateStatus.ACCEPTED for index in range(2)},
                )
        history = await service.read_composer_effect_receipts(session_id)
        assert sum(finding.outcome in {"settled", "proposal_backed"} for finding in history) == settled_count
        assert sum(finding.outcome == "proposal_backed" for finding in history) == 1
        if settled_count == 8:
            assert sum(finding.outcome == "settled" and finding.receipt.candidate_evidence_id is not None for finding in history) == 2

        decoded_receipts.clear()
        decoded_evidence.clear()
        with monkeypatch.context() as recording:
            recording.setattr(composer_effect_receipts, "_decode_receipt", record_receipt)
            recording.setattr(composer_effect_receipts.ComposerDiagnosticEvidence, "from_envelope", staticmethod(record_evidence))
            findings = await service.unsettled_effect_receipts(session_id)
        assert {finding.tool_call_id: finding.outcome for finding in findings} == {
            "missing": "missing_evidence",
            "partial": "audited_partial",
        }
        measurements.append((settled_count, sorted(decoded_receipts), sorted(decoded_evidence)))

    assert measurements == [(1, ["missing", "partial"], ["partial"]), (8, ["missing", "partial"], ["partial"])]


def _name_another_operation(engine) -> None:
    receipts = composer_tool_effect_receipts_table
    with engine.begin() as conn:
        assert conn.execute(update(receipts).values(admission_reference=str(uuid4()))).rowcount > 0


@pytest.mark.asyncio
async def test_receipt_settlement_refuses_evidence_of_another_operation(operation_store) -> None:
    """Call, epoch and prepared arguments agree. Only the admitted operation differs."""
    engine, _repository, _authority, service, session_id = operation_store
    with fenced_operation_context(engine, session_id) as context:
        await seed_create_effect_receipts(service, context, {"call": None})
        _name_another_operation(engine)
        draft = AuditMessageDraft(role="audit", content="private", tool_calls=(_create_blob_evidence(context, "call").to_envelope(),))
        with pytest.raises(AuditIntegrityError, match="names a different admitted operation"):
            await service.add_messages_atomic(session_id, (draft,), writer_principal="compose_loop", session_operation_context=context)
    with engine.connect() as conn:
        assert conn.execute(select(composer_tool_effect_receipts_table.c.settled_at)).scalar_one() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["invocation", "planner"])
async def test_receipt_export_refuses_evidence_of_another_operation(operation_store, origin: str) -> None:
    engine, _repository, _authority, service, session_id = operation_store
    with fenced_operation_context(engine, session_id) as context:
        if origin == "planner":
            await seed_planner_effect_receipts(service, context, {"call": PrivateCandidateStatus.ACCEPTED})
        else:
            await seed_create_effect_receipts(service, context, {"call": True})
    (settled,) = await service.read_composer_effect_receipts(session_id)
    assert settled.outcome == "settled"
    _name_another_operation(engine)
    with pytest.raises(AuditIntegrityError, match="names a different admitted operation"):
        await service.export_session_audit(session_id)


@pytest.mark.asyncio
async def test_approval_receipt_refuses_a_proposal_from_another_operation(realised_approval_receipt) -> None:
    engine, service, session_id, _event_id = realised_approval_receipt
    _name_another_operation(engine)
    with pytest.raises(AuditIntegrityError, match="proposal locator refers to different custody"):
        await service.export_session_audit(session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("null", "proposal locator has no Composer operation binding"),
        ("absent", "pipeline proposal creation event fields are malformed"),
        ("wrong-fence-id", "proposal locator refers to a different operation"),
        ("wrong-fence-epoch", "proposal locator refers to a different operation"),
        ("wrong-job-id", "historical proposal operation authority mismatch"),
    ],
)
async def test_approval_receipt_refuses_inexact_creation_binding(realised_approval_receipt, change: str, message: str) -> None:
    engine, service, session_id, event_id = realised_approval_receipt
    event_row = proposal_events_table
    with engine.begin() as conn:
        payload = conn.execute(select(event_row.c.payload).where(event_row.c.id == str(event_id))).scalar_one()
        assert payload["schema"] == "pipeline_proposal_created.v4"
        assert payload["composer_operation"] is not None
        if change == "null":
            payload["composer_operation"] = None
        elif change == "absent":
            del payload["composer_operation"]
        elif change == "wrong-fence-id":
            payload["composer_operation"]["session_operation_id"] = str(uuid4())
        elif change == "wrong-fence-epoch":
            payload["composer_operation"]["session_operation_epoch"] += 1
        else:
            assert change == "wrong-job-id"
            payload["composer_operation"]["operation_id"] = str(uuid4())
        assert conn.execute(update(event_row).where(event_row.c.id == str(event_id)).values(payload=payload)).rowcount == 1
    with pytest.raises(AuditIntegrityError, match=message):
        await service.read_composer_effect_receipts(session_id)


@pytest.mark.asyncio
async def test_receipt_read_refuses_private_evidence_after_first_slot(approval_receipt) -> None:
    engine, service, session_id, context, binding = approval_receipt
    audit = begin_dispatch(binding.tool_call_id, binding.tool_name, {}, version_before=1, actor="composer-web:user:alice")
    success = replace(
        finish_success(audit, result_payload={"success": True}, version_after=2),
        admission=stand_in_admission(binding.tool_name, session_id),
    )
    draft = private_tool_invocation_draft(success, session_id=str(session_id), session_operation_context=context)
    await service.add_messages_atomic(
        session_id, (draft,), composition_state_id=None, writer_principal="compose_loop", session_operation_context=context
    )
    (valid,) = await service.read_composer_effect_receipts(session_id)
    assert valid.outcome == "audited_partial"

    messages = chat_messages_table
    with engine.begin() as conn:
        row = conn.execute(select(messages.c.id, messages.c.tool_calls).where(messages.c.role == "audit")).one()
        ordinary = {"id": "ordinary-call", "type": "function", "function": {"name": "list_sources", "arguments": "{}"}}
        assert conn.execute(update(messages).where(messages.c.id == row.id).values(tool_calls=[ordinary, *row.tool_calls])).rowcount == 1
    with pytest.raises(AuditIntegrityError, match="requires a dedicated Composer audit row"):
        await service.read_composer_effect_receipts(session_id)


def test_binding_admits_projected_planner_call_id_and_refuses_oversize_raw_id(approval_receipt) -> None:
    _engine, _service, _session_id, _context, binding = approval_receipt
    raw = "p" * 557
    projected = diagnostic_evidence_identity("planner-candidate", raw)
    candidate_id = diagnostic_evidence_identity("planner-candidate", f"planner-response:1:{raw}")
    planner = replace(
        binding, tool_name="emit_pipeline_proposal", tool_call_id=projected, candidate_evidence_id=candidate_id, proposal_locator=None
    )
    assert planner.tool_call_id == projected
    assert replace(planner, tool_call_id=raw[:512]).tool_call_id == raw[:512]
    with pytest.raises(AuditIntegrityError, match="tool call ID exceeds the stored limit"):
        replace(planner, tool_call_id=raw)


def test_binding_refuses_oversize_ordinary_call_id(approval_receipt) -> None:
    _engine, _service, _session_id, _context, binding = approval_receipt
    raw = "p" * PROVIDER_TOOL_CALL_ID_MAX_LENGTH
    assert replace(binding, tool_call_id=raw).tool_call_id == raw
    with pytest.raises(AuditIntegrityError, match="tool call ID exceeds the stored limit"):
        replace(binding, tool_call_id=raw + "p")


@pytest.mark.asyncio
async def test_receipt_read_refuses_unprojected_oversize_planner_call_id(approval_receipt) -> None:
    engine, service, session_id, _context, binding = approval_receipt
    raw = "p" * 557
    projected = diagnostic_evidence_identity("planner-candidate", raw)
    candidate_id = diagnostic_evidence_identity("planner-candidate", f"planner-response:1:{raw}")
    table = composer_tool_effect_receipts_table
    with engine.begin() as conn:
        assert (
            conn.execute(
                update(table)
                .where(table.c.tool_call_id == binding.tool_call_id)
                .values(
                    tool_call_id=projected,
                    tool_name="emit_pipeline_proposal",
                    effect_kind=EffectKind.CUSTODY.value,
                    candidate_evidence_id=candidate_id,
                    proposal_locator=None,
                )
            ).rowcount
            == 1
        )
    (valid,) = await service.read_composer_effect_receipts(session_id)
    assert valid.tool_call_id == projected
    with engine.begin() as conn:
        assert conn.execute(update(table).where(table.c.tool_call_id == projected).values(tool_call_id=raw)).rowcount == 1
    with pytest.raises(AuditIntegrityError, match="tool call ID exceeds the stored limit"):
        await service.read_composer_effect_receipts(session_id)


@pytest.mark.parametrize(
    ("effect_kind", "has_locator", "accepted"),
    [
        pytest.param(EffectKind.APPROVAL_CUSTODY, True, True, id="approval-with-locator"),
        pytest.param(EffectKind.APPROVAL_CUSTODY, False, False, id="approval-without-locator"),
        pytest.param(EffectKind.CUSTODY, True, False, id="custody-with-locator"),
        pytest.param(EffectKind.CUSTODY, False, True, id="custody-without-locator"),
    ],
)
def test_sqlite_checks_proposal_locator_iff_approval_custody(approval_receipt, effect_kind, has_locator, accepted) -> None:
    engine, _service, _session_id, _context, binding = approval_receipt
    # Exercise the database CHECK directly, bypassing the typed receipt constructor.
    receipts = composer_tool_effect_receipts_table
    locator = str(binding.proposal_locator) if has_locator else None
    statement = (
        update(receipts)
        .where(receipts.c.tool_call_id == binding.tool_call_id)
        .values(effect_kind=effect_kind.value, proposal_locator=locator)
    )
    if accepted:
        with engine.begin() as conn:
            assert conn.execute(statement).rowcount == 1
    else:
        with pytest.raises(IntegrityError, match="ck_composer_effect_receipts_proposal_locator"), engine.begin() as conn:
            conn.execute(statement)


@pytest.mark.asyncio
async def test_worker_recovery_settles_without_a_provider_attempt_or_blob_write(tmp_path: Path) -> None:
    app, service, engine, composer = _file_app(tmp_path)
    authority = ComposerAsyncOperationAuthority(
        engine, owner_instance_id=service.session_operation_owner_instance_id, claim_lease_seconds=30
    )
    worker = _worker(app, authority)
    writes: set[str] = set()

    def record_write(_conn, statement, _multiparams, _params, _execution_options) -> None:
        if isinstance(statement, (Insert, Update, Delete)):
            writes.add(statement.table.name)

    try:
        record = await _start_without_a_live_worker(app, service, authority)
        await _wait_for_real_expiry(authority, {record.operation_id})
        event.listen(engine, "before_execute", record_write)
        try:
            assert await worker.reap_once() == 1
        finally:
            event.remove(engine, "before_execute", record_write)

        terminal = authority.get(session_id=record.session_id, operation_id=record.operation_id)
        assert terminal is not None and terminal.status == "failed" and terminal.settled_by == "settle_lost"
        assert composer.calls == 0
        assert writes == {composer_async_operations_table.name, session_operation_fences_table.name}
        with engine.connect() as conn:
            attempts = quota_provider_attempts_table.c
            assert conn.execute(select(attempts.attempt_id).where(attempts.session_id == str(record.session_id))).first() is None
    finally:
        await worker.stop()
        engine.dispose()


@pytest.mark.asyncio
async def test_interpretation_surfacing_recovers_inline_bytes_before_any_provider_attempt(operation_store, tmp_path: Path) -> None:
    engine, repository, _authority, service, session_id = operation_store
    blobs = BlobServiceImpl(engine, tmp_path, session_operation_authority=repository)
    compose = await SessionOperationLease.acquire(
        repository, session_id=session_id, operation_kind=SessionOperationKind.COMPOSE, owner_instance_id="test-owner", lease_seconds=30
    )
    content = b"Classify this row: {{ row.text }}"
    async with compose:
        blob = await blobs.create_blob(
            session_id, "prompt.txt", content, "text/plain", session_operation_context=compose.context, origin=UserRequest()
        )
        graph = _inline_ref_state().to_dict()
        (node,) = graph["nodes"]
        node["options"]["prompt_template"] = {"blob_ref": str(blob.id), "mode": "inline_content", "sha256": blob.content_hash}
        node["options"] = _options_with_default_prompt_template_review(node_id="classify", plugin="llm", options=node["options"])
        saved = await service.save_composition_state(
            session_id,
            CompositionStateData(
                sources=graph["sources"], nodes=graph["nodes"], edges=graph["edges"], outputs=graph["outputs"], metadata_=graph["metadata"]
            ),
            provenance="tool_call",
            session_operation_context=compose.context,
        )

    stored = Path(blob.storage_path)
    staged = inline_custody_staging_path(stored)
    stored.rename(staged)
    assert not stored.exists()
    writer_contexts: set[SessionOperationContext] = set()

    def observe_and_read(context: SessionOperationContext, blob_id: UUID) -> tuple[BlobRecord, bytes]:
        assert context.operation_kind is SessionOperationKind.COMPOSE
        assert context.fence.operation_epoch > compose.context.fence.operation_epoch
        attempts = quota_provider_attempts_table.c
        with engine.connect() as conn:
            assert conn.execute(select(attempts.attempt_id).where(attempts.session_id == str(session_id))).first() is None
            validate_effect_origin(conn, context, UserRequest())
        writer_contexts.add(context)
        return blobs.read_blob_content_sync(blob_id, context)

    service._inline_blob_read = observe_and_read
    read = await SessionOperationLease.acquire(
        repository, session_id=session_id, operation_kind=SessionOperationKind.BLOB_READ, owner_instance_id="test-owner", lease_seconds=30
    )
    async with read:
        await surface_pending_interpretation_reviews_for_state(
            state_from_record(saved),
            sessions_service=service,
            session_id=str(session_id),
            current_state_id=str(saved.id),
            surface_origin=InterpretationSurfaceOrigin.COMPOSER_LLM,
            model_identifier="test-model",
            model_version="1",
            provider="test-provider",
            composer_skill_hash="a" * 64,
            only_missing_evidence=True,
            session_operation_context=read.context,
        )

    assert len(writer_contexts) == 1
    assert stored.read_bytes() == content and not staged.exists()
    events = await service.list_interpretation_events(session_id, status="pending", composition_state_id=saved.id)
    assert InterpretationKind.LLM_PROMPT_TEMPLATE in {item.kind for item in events}
