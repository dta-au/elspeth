"""Session archival preserves Composer receipts with their accounting history."""

from pathlib import Path
from uuid import UUID, uuid4

import pytest
import structlog
from sqlalchemy import Engine, delete, select
from sqlalchemy.exc import IntegrityError

from elspeth.contracts.chargeable_admission import ChargeableAdmissionPolicy
from elspeth.contracts.composer_effect_receipts import EffectArgumentsDigest, EffectKind, EffectResultSnapshot
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.coordination.quota_authority import begin_provider_attempt_on_connection
from elspeth.web.sessions.composer_effect_receipts import insert_composer_effect_receipt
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
from tests.helpers.session_fences import acquire_compose_context


def test_sqlite_receipt_delete_rules(tmp_path: Path) -> None:
    """Schema pin for both delete rules. The append-only trigger already blocks message deletion."""
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        with engine.connect() as conn:
            rows = conn.exec_driver_sql("PRAGMA foreign_key_list(composer_tool_effect_receipts)").mappings().all()
        # SQLite returns one row per column of each composite key.
        assert len({row["id"] for row in rows}) == 2
        assert sorted((row["table"], row["seq"], row["from"], row["to"], row["on_delete"]) for row in rows) == [
            ("chat_messages", 0, "user_message_id", "id", "RESTRICT"),
            ("chat_messages", 1, "session_id", "session_id", "RESTRICT"),
            ("quota_provider_attempts", 0, "provider_attempt_id", "attempt_id", "RESTRICT"),
            ("quota_provider_attempts", 1, "session_id", "session_id", "RESTRICT"),
        ]
    finally:
        engine.dispose()


async def _new_session(engine: Engine) -> tuple[SessionServiceImpl, UUID]:
    owner = str(uuid4())
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id=owner)
        grant_test_pipeline_user(conn, identity_id=owner)
    service = SessionServiceImpl(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    session = await service.create_session(owner, "Receipt archive", "local")
    return service, session.id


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
