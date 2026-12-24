"""Session archival preserves Composer receipts with their accounting history."""

from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import structlog
from sqlalchemy import Engine, delete, event, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateTable

from elspeth.contracts.chargeable_admission import ChargeableAdmissionPolicy
from elspeth.contracts.composer_effect_receipts import (
    ComposerToolCall,
    EffectArgumentsDigest,
    EffectKind,
    EffectResultSnapshot,
    UserRequest,
)
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer.audit import finish_success
from elspeth.web.composer.audit_storage import private_tool_invocation_draft
from elspeth.web.composer.authority_hashing import composer_authority_hash
from elspeth.web.composer.diagnostic_evidence import build_private_tool_evidence
from elspeth.web.composer.redaction import redact_tool_call_arguments
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.coordination.quota_authority import begin_provider_attempt_on_connection
from elspeth.web.sessions._persist_payload import AuditMessageDraft
from elspeth.web.sessions.composer_effect_receipts import insert_composer_effect_receipt
from elspeth.web.sessions.composer_operations import ComposerOperationRunning
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import (
    chat_messages_table,
    composer_tool_effect_receipts_table,
    quota_provider_attempts_table,
    sessions_table,
    token_usage_ledger_table,
)
from elspeth.web.sessions.protocol import SessionArchiveDisposition
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity, grant_test_pipeline_user
from tests.helpers.composer_effect_origins import composer_origin
from tests.helpers.composer_effect_receipts import seed_create_effect_receipts
from tests.helpers.proposal_admission import stand_in_admission
from tests.helpers.session_fences import acquire_compose_context, acquire_operation_context
from tests.helpers.tool_calls import begin_dispatch
from tests.unit.web.audit_readiness.test_service import _readiness_with_receipts
from tests.unit.web.sessions.test_composer_proposals import _pipeline_plan_result
from tests.unit.web.sessions.test_service import _admit_durable_ingress


def test_sqlite_receipt_delete_rules(tmp_path: Path) -> None:
    """Pin the receipt's custody foreign keys and their delete rules."""
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        with engine.connect() as conn:
            rows = conn.exec_driver_sql("PRAGMA foreign_key_list(composer_tool_effect_receipts)").mappings().all()
        # SQLite returns one row per column of each composite key.
        assert len({row["id"] for row in rows}) == 3
        assert sorted((row["table"], row["seq"], row["from"], row["to"], row["on_delete"]) for row in rows) == [
            ("chat_messages", 0, "settlement_message_id", "id", "RESTRICT"),
            ("chat_messages", 0, "user_message_id", "id", "RESTRICT"),
            ("chat_messages", 1, "session_id", "session_id", "RESTRICT"),
            ("chat_messages", 1, "session_id", "session_id", "RESTRICT"),
            ("quota_provider_attempts", 0, "provider_attempt_id", "attempt_id", "RESTRICT"),
            ("quota_provider_attempts", 1, "session_id", "session_id", "RESTRICT"),
        ]
    finally:
        engine.dispose()


async def _new_session(
    engine: Engine, *, owner: str | None = None, owner_instance_id: str | None = None
) -> tuple[SessionServiceImpl, UUID]:
    owner = owner if owner is not None else str(uuid4())
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id=owner)
        grant_test_pipeline_user(conn, identity_id=owner)
    service = SessionServiceImpl(
        engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"), owner_instance_id=owner_instance_id
    )
    session = await service.create_session(owner, "Receipt archive", "local")
    return service, session.id


async def assert_private_replay_lookup(engine: Engine) -> None:
    """Exercise both physical copies, including cached IN lists of different sizes."""
    service, session_id = await _new_session(engine)
    sid = str(session_id)
    async with acquire_compose_context(service, session_id) as context:

        def receipt(ordinal: int) -> AuditMessageDraft:
            evidence = build_private_tool_evidence(
                session_id=sid,
                operation_id=context.fence.operation_id,
                operation_epoch=context.fence.operation_epoch,
                tool_call_id="reused-call",
                tool_name="set_pipeline",
                status="received_response",
                arguments_canonical="{}",
                result_canonical=None,
                evidence_id=f"planner-response:provider:channel:{ordinal}:0",
            )
            return AuditMessageDraft(role="audit", content="private", tool_calls=(evidence.to_envelope(),))

        first, second = receipt(1), receipt(2)
        retained = (first, *(receipt(i) for i in range(3, 130)))
        await service.add_messages_atomic(session_id, retained, writer_principal="compose_loop", session_operation_context=context)
        with service._session_process_locked_begin(sid) as conn, service._session_write_lock(conn, sid):
            if engine.dialect.name == "postgresql":
                # Give the planner the actual same-session distribution.
                conn.exec_driver_sql("ANALYZE chat_messages")
            statements = []

            def capture(_conn, _cursor, sql, parameters, _execution, _executemany):
                statements.append((sql, parameters))

            def pending(drafts: tuple[AuditMessageDraft, ...]) -> tuple[AuditMessageDraft, ...]:
                return service._deduplicate_private_audit_drafts(
                    conn,
                    session_id=sid,
                    drafts=drafts,
                    writer_principal="compose_loop",
                    session_operation_context=context,
                    composition_state_id=None,
                )

            for drafts, expected in (((first,), ()), ((second,), (second,)), ((first, second), (second,))):
                statements.clear()
                event.listen(conn, "before_cursor_execute", capture)
                try:
                    assert pending(drafts) == expected
                finally:
                    event.remove(conn, "before_cursor_execute", capture)
                ((sql, parameters),) = statements
                if engine.dialect.name == "postgresql":
                    plan = conn.exec_driver_sql("EXPLAIN (COSTS OFF) " + sql, parameters).scalars().all()
                else:
                    plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, parameters).scalars(3).all()
                for copy in ("envelope", "payload"):
                    assert any(f"ix_chat_messages_private_{copy}_replay" in step for step in plan), plan

            columns = chat_messages_table.c
            original, sibling = conn.execute(
                select(columns.id, columns.tool_calls).where(columns.session_id == sid).order_by(columns.sequence_no).limit(2)
            ).all()
            # Only the nested identity now matches the second draft. A lookup
            # through that copy must surface the inconsistent envelope.
            sibling.tool_calls[0]["evidence"]["evidence_id"] = "planner-response:provider:channel:2:0"
            conn.execute(update(chat_messages_table).where(columns.id == sibling.id).values(tool_calls=sibling.tool_calls))
            keys = select(columns.private_envelope_replay_key, columns.private_payload_replay_key).where(columns.id == sibling.id)
            prefix = f"{context.fence.operation_id}:planner-response:provider:channel"
            assert conn.execute(keys).one() == (f"{prefix}:3:0", f"{prefix}:2:0")
            with pytest.raises(AuditIntegrityError):
                pending((second,))

            # Both copies of one row may match. Two physically distinct rows
            # with the same identity must still be reported as corruption.
            conn.execute(update(chat_messages_table).where(columns.id == sibling.id).values(tool_calls=original.tool_calls))
            with pytest.raises(AuditIntegrityError, match="persisted private diagnostic identity repeats"):
                pending((first,))


@pytest.mark.asyncio
async def test_sqlite_private_replay_lookup(tmp_path: Path) -> None:
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        await assert_private_replay_lookup(engine)
    finally:
        engine.dispose()


async def assert_receipt_settlement_marker_values(engine: Engine) -> None:
    service, session_id = await _new_session(engine)
    async with acquire_compose_context(service, session_id) as context:
        await seed_create_effect_receipts(service, context, {"settled": True})
    receipts = composer_tool_effect_receipts_table
    owned = receipts.c.session_id == str(session_id)
    receipt = select(receipts).where(owned)
    with engine.connect() as conn:
        seeded = conn.execute(receipt).one()
    prefix, delimiter, suffix = seeded.settlement_evidence_id.partition(":")
    assert (prefix, delimiter) == ("tool-authoring", ":") and suffix

    cases = (
        ({"settlement_evidence_id": "tool-authoring:"}, True),
        ({"settlement_evidence_id": seeded.settlement_evidence_id}, True),
        ({"settlement_evidence_id": f"tool-authoring{suffix}"}, False),
        ({"settlement_evidence_id": f"Tool-authoring:{suffix}"}, False),
        ({"settlement_evidence_id": f" tool-authoring:{suffix}"}, False),
        ({"settlement_evidence_id": None}, False),
        (
            {"settled_at": None, "settlement_kind": None, "settlement_evidence_id": None, "settlement_message_id": None},
            True,
        ),
    )
    for changes, admits in cases:
        with engine.connect() as conn:
            before = conn.execute(receipt).one()
        assert before.settlement_kind == "invocation"
        statement = update(receipts).where(owned).values(**changes)
        if admits:
            with engine.begin() as conn:
                conn.execute(statement)
            with engine.connect() as conn:
                after = conn.execute(receipt).one()
            assert {name: after._mapping[name] for name in changes} == changes
        else:
            with pytest.raises(IntegrityError, match="ck_composer_effect_receipts_settlement"), engine.begin() as conn:
                conn.execute(statement)
            with engine.connect() as conn:
                assert conn.execute(receipt).one() == before


@pytest.mark.asyncio
async def test_sqlite_receipt_settlement_marker_values(tmp_path: Path) -> None:
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        await assert_receipt_settlement_marker_values(engine)
    finally:
        engine.dispose()


async def _publish_approval_with_unlocated_evidence(
    engine: Engine, tmp_path: Path, *, duplicate: bool, owner_instance_id: str | None
) -> tuple[SessionServiceImpl, UUID]:
    owner = "alice"  # The durable ingress fixture admits this actor.
    service, session_id = await _new_session(engine, owner=owner, owner_instance_id=owner_instance_id)
    blobs = BlobServiceImpl(engine, tmp_path, session_operation_authority=service.session_operation_authority)
    async with acquire_compose_context(service, session_id) as context:
        blob = await blobs.create_blob(
            session_id, "input.csv", b"value\n1\n", "text/csv", session_operation_context=context, origin=UserRequest()
        )
    assert blob.content_hash is not None and blob.status == "ready"
    proposal_id = uuid4()
    operation_id = uuid4()
    content = "Use the uploaded CSV."
    authority, _, fresh = _admit_durable_ingress(service, session_id, operation_id=operation_id, content=content, requested_state_id=None)
    assert fresh
    (claim,) = authority.claim_next(limit=1)
    context = service.session_operation_authority.start_composer_async_operation(
        claim, owner_instance_id=service.session_operation_owner_instance_id, lease_seconds=30, auth_provider_type="local"
    )
    try:
        ingress = await service.add_message_with_transcript(
            session_id,
            "user",
            content,
            operation_id=operation_id,
            requested_state_id=None,
            writer_principal="route_user_message",
            session_operation_context=context,
            running=ComposerOperationRunning(claim=claim, session_operation_context=context),
        )
        user_message_id = ingress.message.id
        pipeline = {
            "source": {
                "plugin": "csv",
                "blob_id": str(blob.id),
                "on_success": "rows",
                "on_validation_failure": "discard",
                "options": {"schema": {"mode": "observed"}},
            },
            "nodes": [],
            "edges": [],
            "outputs": [],
        }
        origin = composer_origin(engine, context, "set_pipeline", str(user_message_id))
        binding = replace(origin.binding, proposal_locator=proposal_id)
        receipts = composer_tool_effect_receipts_table.c
        receipt_mark = select(
            receipts.settled_at, receipts.settlement_kind, receipts.settlement_evidence_id, receipts.settlement_message_id
        ).where(receipts.session_id == str(session_id))
        with engine.begin() as conn:
            insert_composer_effect_receipt(
                conn,
                context=context,
                origin=ComposerToolCall(binding),
                effect_kind=EffectKind.APPROVAL_CUSTODY,
                arguments=EffectArgumentsDigest(composer_authority_hash(pipeline)),
                snapshot=EffectResultSnapshot(str(blob.id), blob.content_hash, blob.size_bytes, "ready"),
            )

        actor = f"composer-web:user:{owner}"
        admission = stand_in_admission(binding.tool_name, session_id)
        audit = begin_dispatch(binding.tool_call_id, binding.tool_name, pipeline, version_before=1, actor=actor)
        draft = private_tool_invocation_draft(
            replace(finish_success(audit, result_payload={"success": True}, version_after=2), admission=admission),
            session_id=str(session_id),
            session_operation_context=context,
        )
        await service.add_messages_atomic(session_id, (draft,), writer_principal="compose_loop", session_operation_context=context)
        messages = chat_messages_table
        owned = messages.c.session_id == str(session_id)
        with engine.begin() as conn:
            row = conn.execute(select(messages).where(owned, messages.c.private_call_tool_call_id == binding.tool_call_id)).one()
            assert (row.private_call_operation_id, row.private_call_operation_epoch) == (
                context.fence.operation_id,
                context.fence.operation_epoch,
            )
            assert conn.execute(receipt_mark).one() == (None, None, None, None)
            corrupted_id = row.id
            if duplicate:
                corrupted_id = str(uuid4())
                stored = {column.name: row._mapping[column] for column in messages.c if column.computed is None}
                conn.execute(messages.insert().values({**stored, "id": corrupted_id, "sequence_no": row.sequence_no + 1}))
            assert (
                conn.execute(
                    update(messages)
                    .where(owned, messages.c.id == corrupted_id)
                    .values(private_call_operation_id=None, private_call_operation_epoch=None, private_call_tool_call_id=None)
                ).rowcount
                == 1
            )

        plan = replace(
            _pipeline_plan_result(tool_call_id=binding.tool_call_id, pipeline=pipeline), custody_result="ready", admission=admission
        )
        proposal = await service.create_pipeline_composition_proposal(
            session_id=session_id,
            plan=plan,
            preallocated_proposal_id=proposal_id,
            summary="Use the CSV source",
            rationale="The requested input is available",
            affects=(),
            arguments_redacted_json=redact_tool_call_arguments("set_pipeline", pipeline, telemetry=NoopRedactionTelemetry()),
            actor=actor,
            composer_model_identifier=plan.model_identifier,
            composer_model_version=plan.model_version,
            composer_provider=plan.provider,
            user_message_id=user_message_id,
            session_operation_context=context,
        )
        with engine.connect() as conn:
            settled_at, kind, evidence_id, message_id = conn.execute(receipt_mark).one()
        assert settled_at is not None and (kind, evidence_id, message_id) == ("proposal", str(proposal.audit_event_id), None)
    finally:
        service.session_operation_authority.release(context)
    return service, session_id


async def assert_readiness_refuses_unlocated_approval_evidence(
    engine: Engine, tmp_path: Path, *, duplicate: bool, owner_instance_id: str | None = None
) -> None:
    service, session_id = await _publish_approval_with_unlocated_evidence(
        engine, tmp_path, duplicate=duplicate, owner_instance_id=owner_instance_id
    )
    readiness = _readiness_with_receipts(service)
    async with acquire_operation_context(service, session_id, SessionOperationKind.BLOB_READ) as context:
        with pytest.raises(AuditIntegrityError, match="Private Composer evidence requires a dedicated Composer audit row"):
            await readiness.compute_snapshot(session_id=session_id, user_id="alice", session_operation_context=context)


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate", [False, True], ids=["unlocated", "unlocated-duplicate"])
async def test_sqlite_readiness_refuses_unlocated_approval_evidence(tmp_path: Path, duplicate: bool) -> None:
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        await assert_readiness_refuses_unlocated_approval_evidence(engine, tmp_path, duplicate=duplicate)
    finally:
        engine.dispose()


@pytest.mark.parametrize("dialect", [sqlite.dialect(), postgresql.dialect()], ids=["sqlite", "postgresql"])
def test_receipt_ddl_has_one_settlement_check_per_dialect(dialect) -> None:
    ddl = str(CreateTable(composer_tool_effect_receipts_table).compile(dialect=dialect))
    assert ddl.count("CONSTRAINT ck_composer_effect_receipts_settlement CHECK") == 1, ddl


async def _session_with_receipt(engine: Engine) -> tuple[SessionServiceImpl, UUID]:
    service, session_id = await _new_session(engine)
    async with acquire_compose_context(service, session_id) as context:
        origin = composer_origin(engine, context, "delete_blob", None)
        blob_id = uuid4()
        with engine.begin() as conn:
            insert_composer_effect_receipt(
                conn,
                context=context,
                origin=origin,
                effect_kind=EffectKind.DELETE,
                arguments=EffectArgumentsDigest.delete_blob(blob_id=blob_id),
                snapshot=EffectResultSnapshot(str(blob_id), "a" * 64, 1, "deleted"),
            )
    return service, session_id


async def assert_receipt_soft_archive(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    service, session_id = await _session_with_receipt(engine)
    sid = str(session_id)
    receipts = select(composer_tool_effect_receipts_table).where(composer_tool_effect_receipts_table.c.session_id == sid)
    attempts = select(quota_provider_attempts_table).where(quota_provider_attempts_table.c.session_id == sid)
    ledger = select(token_usage_ledger_table).where(token_usage_ledger_table.c.session_id == sid)
    archived_at = select(sessions_table.c.archived_at).where(sessions_table.c.id == sid)
    with engine.connect() as conn:
        assert conn.execute(archived_at).scalar_one() is None
        receipt = conn.execute(receipts).one()
        attempt = conn.execute(attempts).one()
        usage = conn.execute(ledger).one()
        assert receipt.provider_attempt_id == attempt.attempt_id
        assert attempt.settled_at is not None and attempt.ledger_entry_id == usage.entry_id
        assert (usage.prompt_tokens, usage.completion_tokens, usage.cached_prompt_tokens, usage.reasoning_tokens) == (0, 0, 0, 0)

    await _assert_soft_archive(service, session_id, monkeypatch)
    with engine.connect() as conn:
        assert conn.execute(archived_at).scalar_one() is not None
        assert conn.execute(receipts).one() == receipt
        assert conn.execute(attempts).one() == attempt
        assert conn.execute(ledger).one() == usage


async def _assert_soft_archive(service: SessionServiceImpl, session_id: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    # The route's service returns None. Observe the real committed decision
    # without replacing the archive callback, lease, or transaction.
    authority = service.session_operation_authority
    mutate = authority.mutate
    decisions: list[SessionArchiveDisposition] = []

    def observe_archive(context, mutation):
        result = mutate(context, mutation)
        if context.operation_kind is SessionOperationKind.ARCHIVE and isinstance(result, SessionArchiveDisposition):
            decisions.append(result)
        return result

    monkeypatch.setattr(authority, "mutate", observe_archive)
    await service.archive_session(session_id)
    (decision,) = decisions
    assert decision is SessionArchiveDisposition.SOFT_ARCHIVED


async def assert_pending_attempt_soft_archive(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unsettled provider attempt alone requires soft archival, before usage is recorded."""
    service, session_id = await _new_session(engine)
    sid = str(session_id)
    async with acquire_compose_context(service, session_id) as context:
        with engine.begin() as conn:
            pending = begin_provider_attempt_on_connection(
                conn, session_operation_context=context, source="composer", policy=ChargeableAdmissionPolicy(secret_wiring_hash="a" * 64)
            )
    attempts = select(quota_provider_attempts_table).where(quota_provider_attempts_table.c.session_id == sid)
    ledger = select(token_usage_ledger_table).where(token_usage_ledger_table.c.session_id == sid)
    archived_at = select(sessions_table.c.archived_at).where(sessions_table.c.id == sid)
    with engine.connect() as conn:
        assert conn.execute(archived_at).scalar_one() is None
        attempt = conn.execute(attempts).one()
        assert attempt.attempt_id == pending.attempt_id
        assert attempt.settled_at is None and attempt.ledger_entry_id is None
        assert conn.execute(ledger).first() is None

    await _assert_soft_archive(service, session_id, monkeypatch)
    with engine.connect() as conn:
        assert conn.execute(archived_at).scalar_one() is not None
        assert conn.execute(attempts).one() == attempt
        assert conn.execute(ledger).first() is None


@pytest.mark.asyncio
async def test_sqlite_session_delete_soft_archives_pending_attempt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        await assert_pending_attempt_soft_archive(engine, monkeypatch)
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_sqlite_session_delete_soft_archives_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        await assert_receipt_soft_archive(engine, monkeypatch)
    finally:
        engine.dispose()


async def assert_receipt_restricts_attempt_delete(engine: Engine) -> None:
    """Exercise the FK directly. Production retains attempts during archival."""
    _service, session_id = await _session_with_receipt(engine)
    sid = str(session_id)
    receipts = select(composer_tool_effect_receipts_table).where(composer_tool_effect_receipts_table.c.session_id == sid)
    attempts = select(quota_provider_attempts_table).where(quota_provider_attempts_table.c.session_id == sid)
    messages = select(chat_messages_table).where(chat_messages_table.c.session_id == sid)
    ledger = select(token_usage_ledger_table).where(token_usage_ledger_table.c.session_id == sid)
    with engine.connect() as conn:
        receipt = conn.execute(receipts).one()
        attempt = conn.execute(attempts).one()
        message = conn.execute(messages).one()
        usage = conn.execute(ledger).one()
        assert (receipt.provider_attempt_id, receipt.user_message_id) == (attempt.attempt_id, message.id)
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(delete(quota_provider_attempts_table).where(quota_provider_attempts_table.c.attempt_id == attempt.attempt_id))
    with engine.connect() as conn:
        assert conn.execute(receipts).one() == receipt
        assert conn.execute(attempts).one() == attempt
        assert conn.execute(ledger).one() == usage
        assert conn.execute(messages).one() == message


@pytest.mark.asyncio
async def test_sqlite_receipt_restricts_attempt_delete(tmp_path: Path) -> None:
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        await assert_receipt_restricts_attempt_delete(engine)
    finally:
        engine.dispose()
