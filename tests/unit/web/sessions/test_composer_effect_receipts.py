"""Fence custody and durable classification for Composer file effects."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from inspect import signature
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import Delete, Insert, Update, event, select, update
from sqlalchemy.exc import IntegrityError

from elspeth.contracts.blobs import BlobRecord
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
from elspeth.web.composer.audit import begin_dispatch, finish_success
from elspeth.web.composer.audit_storage import private_tool_invocation_draft
from elspeth.web.composer.authority_hashing import composer_authority_hash
from elspeth.web.composer.diagnostic_evidence import diagnostic_evidence_identity
from elspeth.web.composer.interpretation_surfacing import surface_pending_interpretation_reviews_for_state
from elspeth.web.composer.redaction import redact_tool_call_arguments
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.tools._common import _options_with_default_prompt_template_review
from elspeth.web.coordination.composer_operation_authority import ComposerAsyncOperationAuthority
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.coordination.quota_authority import begin_provider_attempt_on_connection
from elspeth.web.coordination.repository import _RepositoryBlobMutations
from elspeth.web.sessions.composer_effect_receipts import (
    _EFFECT_ORIGIN_TYPES_BY_KIND,
    insert_composer_effect_receipt,
    validate_blob_creation_origin,
    validate_effect_origin,
)
from elspeth.web.sessions.composer_operations import ComposerOperationRunning
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.models import (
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
                ToolEffectBinding(lease.context.fence, attempt_id, user_message_id, "blob-call", "create_blob")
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
    engine, repository, _authority, service, session_id = operation_store
    with engine.begin() as conn:
        grant_test_pipeline_user(conn, identity_id="alice")
    lease = await SessionOperationLease.acquire(
        repository, session_id=session_id, operation_kind=SessionOperationKind.COMPOSE, owner_instance_id="test-owner", lease_seconds=30
    )
    async with lease:
        user = await service.add_message(
            session_id, "user", "Build this pipeline", writer_principal="route_user_message", session_operation_context=lease.context
        )
        attempt = await service.begin_provider_attempt(session_operation_context=lease.context, source="composer")
        binding = ToolEffectBinding(
            fence=lease.context.fence,
            provider_attempt_id=attempt.attempt_id,
            user_message_id=str(user.id),
            tool_call_id="set-pipeline-call",
            tool_name="set_pipeline",
            proposal_locator=uuid4(),
        )
        with engine.begin() as conn:
            insert_composer_effect_receipt(
                conn,
                context=lease.context,
                origin=ComposerToolCall(binding),
                effect_kind=EffectKind.APPROVAL_CUSTODY,
                arguments=EffectArgumentsDigest.empty(),
                snapshot=EffectResultSnapshot(str(uuid4()), "a" * 64, 1, "ready"),
            )
        yield engine, service, session_id, lease.context, binding


@pytest.mark.asyncio
async def test_unrealised_approval_locator_stays_unsettled_after_exact_p4_success(approval_receipt) -> None:
    engine, service, session_id, context, binding = approval_receipt
    (before,) = await service.read_composer_effect_receipts(session_id)
    assert before.receipt.proposal_locator == binding.proposal_locator
    assert before.outcome == "missing_evidence"
    assert before.evidence_id is None

    audit = begin_dispatch(binding.tool_call_id, binding.tool_name, {}, version_before=0, actor="composer-web:user:alice")
    success = finish_success(audit, result_payload={"success": True}, version_after=1)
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
        binding = ToolEffectBinding(context.fence, attempt.attempt_id, str(ingress.message.id), "bound-call", "create_blob")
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
        plan = replace(_pipeline_plan_result(tool_call_id=binding.tool_call_id, pipeline=pipeline), custody_result="ready")
        approval = replace(binding, tool_name="set_pipeline", proposal_locator=uuid4())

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

        yield engine, service, session_id, publish, prompt, unrelated


@pytest_asyncio.fixture
async def realised_approval_receipt(approval_files):
    engine, service, session_id, publish, prompt, _unrelated = approval_files
    proposal = await publish(prompt)
    # Only the new prompt has a creation receipt. The ready source was reused.
    with engine.connect() as conn:
        assert conn.execute(select(composer_tool_effect_receipts_table.c.blob_id)).scalars().all() == [str(prompt.id)]
    return engine, service, session_id, proposal.audit_event_id


@pytest.mark.asyncio
async def test_approval_publication_refuses_unreferenced_blob(approval_files) -> None:
    """sessions/service.py:3451 must reject B before publishing A."""
    engine, _service, _sid, publish, prompt, unrelated = approval_files
    assert unrelated.id != prompt.id
    with pytest.raises(AuditIntegrityError, match="Approval custody receipt names a blob outside the proposed pipeline"):
        await publish(unrelated)
    with engine.connect() as conn:
        assert conn.execute(select(composition_proposals_table)).first() is None
        assert conn.execute(select(proposal_events_table)).first() is None
        assert conn.execute(select(composer_tool_effect_receipts_table.c.blob_id)).scalar_one() == str(unrelated.id)


@pytest.mark.asyncio
async def test_approval_read_refuses_unreferenced_blob(realised_approval_receipt, approval_files) -> None:
    """sessions/composer_effect_receipts.py:315 must recheck membership on read."""
    engine, service, sid, event_id = realised_approval_receipt
    (positive,) = await service.read_composer_effect_receipts(sid)
    assert positive.outcome == "proposal_backed" and positive.evidence_id == str(event_id)
    _engine, _service, _sid, _publish, prompt, unrelated = approval_files
    snapshot = _ready_snapshot(unrelated).to_dict()
    table = composer_tool_effect_receipts_table
    with engine.begin() as conn:
        assert (
            conn.execute(
                update(table)
                .where(table.c.blob_id == str(prompt.id))
                .values(blob_id=str(unrelated.id), result_snapshot=snapshot, result_hash=stable_hash(snapshot))
            ).rowcount
            == 1
        )
    with pytest.raises(AuditIntegrityError, match="Approval custody receipt names a blob outside the proposed pipeline"):
        await service.read_composer_effect_receipts(sid)


@pytest.mark.asyncio
async def test_approval_receipt_exact_creation_binding_is_proposal_backed(realised_approval_receipt) -> None:
    _engine, service, session_id, event_id = realised_approval_receipt
    (finding,) = await service.read_composer_effect_receipts(session_id)
    assert finding.outcome == "proposal_backed"
    assert finding.evidence_id == str(event_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("null-v3", "proposal locator has no Composer operation binding"),
        ("absent-v2", "proposal locator has no Composer operation binding"),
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
        assert payload["schema"] == "pipeline_proposal_created.v3"
        assert payload["composer_operation"] is not None
        if change == "null-v3":
            payload["composer_operation"] = None
        elif change == "absent-v2":
            payload["schema"] = "pipeline_proposal_created.v2"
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
    audit = begin_dispatch(binding.tool_call_id, binding.tool_name, {}, version_before=0, actor="composer-web:user:alice")
    success = finish_success(audit, result_payload={"success": True}, version_after=1)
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
