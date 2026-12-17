"""PostgreSQL session archival preserves Composer receipts and quota history."""

from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import event, inspect, select, update
from sqlalchemy.exc import IntegrityError
from tests.helpers.composer_effect_receipts import seed_create_effect_receipts
from tests.helpers.session_fences import acquire_compose_context
from tests.testcontainer.web.test_session_operation_fence_postgres import _register_instance
from tests.unit.web.sessions.test_effect_receipt_session_delete import (
    _new_session,
    assert_pending_attempt_soft_archive,
    assert_readiness_refuses_unlocated_approval_evidence,
    assert_receipt_restricts_attempt_delete,
    assert_receipt_settlement_marker_values,
    assert_receipt_soft_archive,
)

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.sessions.composer_effect_receipts import _read_settling_evidence, _settle_receipt, _Settlement
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import chat_messages_table, composer_tool_effect_receipts_table
from elspeth.web.sessions.schema import initialize_session_schema

pytestmark = pytest.mark.testcontainer


def test_postgres_chat_private_call_locator_ddl(external_deployment_postgres_url: str) -> None:
    engine = create_session_engine(external_deployment_postgres_url)
    try:
        initialize_session_schema(engine)
        inspector = inspect(engine)
        columns = {column["name"]: column for column in inspector.get_columns("chat_messages")}
        locator = ["private_call_operation_id", "private_call_operation_epoch", "private_call_tool_call_id"]
        assert all(columns[name]["nullable"] and "computed" not in columns[name] for name in locator)
        assert columns["private_call_operation_epoch"]["type"].python_type is int
        (index,) = (index for index in inspector.get_indexes("chat_messages") if index["name"] == "ix_chat_messages_private_call")
        assert index["column_names"] == ["session_id", *locator]
        assert index["dialect_options"]["postgresql_where"].strip("()") == "private_call_operation_id IS NOT NULL"
        assert "ck_chat_messages_private_call_custody" in {row["name"] for row in inspector.get_check_constraints("chat_messages")}
    finally:
        engine.dispose()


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
async def test_postgres_chat_private_call_check(external_deployment_postgres_url: str, change: dict[str, object]) -> None:
    engine = create_session_engine(external_deployment_postgres_url)
    try:
        initialize_session_schema(engine)
        service, session_id = await _new_session(engine)
        async with acquire_compose_context(service, session_id) as context:
            await seed_create_effect_receipts(service, context, {"located": True})
        messages = chat_messages_table
        owned = (messages.c.session_id == str(session_id), messages.c.private_call_tool_call_id == "located")
        with engine.connect() as conn:
            assert conn.execute(select(messages.c.role, messages.c.writer_principal).where(*owned)).one() == ("audit", "compose_loop")
        with pytest.raises(IntegrityError, match="ck_chat_messages_private_call_custody"), engine.begin() as conn:
            conn.execute(update(messages).where(*owned).values(**change))
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_postgres_settling_read_seeks_the_partial_call_index(external_deployment_postgres_url: str) -> None:
    engine = create_session_engine(external_deployment_postgres_url)
    try:
        initialize_session_schema(engine)
        service, session_id = await _new_session(engine)
        async with acquire_compose_context(service, session_id) as context:
            await seed_create_effect_receipts(service, context, {"located": True})
        (finding,) = await service.read_composer_effect_receipts(session_id)
        receipt = finding.receipt
        call = (receipt.operation_id, receipt.operation_epoch, receipt.tool_call_id)
        statements = []

        def capture(_conn, _cursor, statement, parameters, _execution, _executemany):
            statements.append((statement, parameters))

        with engine.begin() as conn:
            message_id = conn.execute(
                select(chat_messages_table.c.id).where(
                    chat_messages_table.c.session_id == str(session_id), chat_messages_table.c.private_call_tool_call_id == "located"
                )
            ).scalar_one()
            # The acceptance data is tiny. Show that the real query is eligible for each index seek.
            conn.exec_driver_sql("SET LOCAL enable_seqscan = off")
            for included_id in (None, message_id):
                statements.clear()
                event.listen(conn, "before_cursor_execute", capture)
                try:
                    assert (
                        _read_settling_evidence(conn, str(session_id), call, message_id=included_id)[(call, "tool-authoring")].message_id
                        == message_id
                    )
                finally:
                    event.remove(conn, "before_cursor_execute", capture)
                ((sql, parameters),) = statements
                plan = conn.exec_driver_sql("EXPLAIN (COSTS OFF) " + sql, parameters).scalars().all()
                assert any("ix_chat_messages_private_call" in step for step in plan), plan
                assert any(
                    "Index Cond:" in step
                    and step.count(" = ") == 4
                    and all(
                        key in step
                        for key in ("session_id", "private_call_operation_id", "private_call_operation_epoch", "private_call_tool_call_id")
                    )
                    for step in plan
                ), plan
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_postgres_receipt_settlement_marker_values(external_deployment_postgres_url: str) -> None:
    engine = create_session_engine(external_deployment_postgres_url)
    try:
        initialize_session_schema(engine)
        await assert_receipt_settlement_marker_values(engine)
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate", [False, True], ids=["unlocated", "unlocated-duplicate"])
async def test_postgres_readiness_refuses_unlocated_approval_evidence(
    external_deployment_postgres_url: str, tmp_path: Path, duplicate: bool
) -> None:
    engine = create_session_engine(external_deployment_postgres_url)
    try:
        initialize_session_schema(engine)
        owner_instance_id = f"readiness-pg-{uuid4()}"
        _register_instance(engine, instance_id=owner_instance_id, lease_delta=timedelta(minutes=10))
        await assert_readiness_refuses_unlocated_approval_evidence(
            engine, tmp_path, duplicate=duplicate, owner_instance_id=owner_instance_id
        )
    finally:
        engine.dispose()


def test_postgres_receipt_delete_rules(external_deployment_postgres_url: str) -> None:
    """Pin the receipt's custody foreign keys and their delete rules."""
    engine = create_session_engine(external_deployment_postgres_url)
    try:
        initialize_session_schema(engine)
        keys = inspect(engine).get_foreign_keys("composer_tool_effect_receipts")
        assert sorted(
            (key["referred_table"], key["constrained_columns"], key["referred_columns"], key["options"]["ondelete"]) for key in keys
        ) == [
            ("chat_messages", ["settlement_message_id", "session_id"], ["id", "session_id"], "RESTRICT"),
            ("chat_messages", ["user_message_id", "session_id"], ["id", "session_id"], "RESTRICT"),
            ("quota_provider_attempts", ["provider_attempt_id", "session_id"], ["attempt_id", "session_id"], "RESTRICT"),
        ]
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_postgres_read_committed_stale_settlement_loses_compare_and_set(external_deployment_postgres_url: str) -> None:
    engine = create_session_engine(external_deployment_postgres_url)
    try:
        initialize_session_schema(engine)
        service, session_id = await _new_session(engine)
        async with acquire_compose_context(service, session_id) as context:
            await seed_create_effect_receipts(service, context, {"settled": True})
        (finding,) = await service.read_composer_effect_receipts(session_id)
        receipts = composer_tool_effect_receipts_table
        owner = receipts.c.session_id == str(session_id)
        with engine.begin() as conn:
            original = conn.execute(select(receipts).where(owner)).one()
            assert original.settled_at is not None
            marker = _Settlement(original.settlement_kind, original.settlement_evidence_id, original.settlement_message_id)
            # Recreate the point after evidence exists and before either contender settles.
            conn.execute(
                update(receipts)
                .where(owner)
                .values(settled_at=None, settlement_kind=None, settlement_evidence_id=None, settlement_message_id=None)
            )

        with engine.connect().execution_options(isolation_level="READ COMMITTED") as contender, contender.begin():
            timestamp = select(receipts.c.settled_at).where(owner)
            assert contender.execute(timestamp).scalar_one() is None
            with engine.connect().execution_options(isolation_level="READ COMMITTED") as winner, winner.begin():
                assert winner.execute(timestamp).scalar_one() is None
                _settle_receipt(winner, finding.receipt, marker)
            committed = contender.execute(select(receipts).where(owner)).one()
            assert committed.settled_at is not None
            with pytest.raises(AuditIntegrityError, match="lost its compare-and-set"):
                _settle_receipt(contender, finding.receipt, marker)
            assert contender.execute(select(receipts).where(owner)).one() == committed
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_postgres_session_delete_soft_archives_pending_attempt(
    external_deployment_postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = create_session_engine(external_deployment_postgres_url)
    try:
        initialize_session_schema(engine)
        await assert_pending_attempt_soft_archive(engine, monkeypatch)
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_postgres_session_delete_soft_archives_receipt(
    external_deployment_postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = create_session_engine(external_deployment_postgres_url)
    try:
        initialize_session_schema(engine)
        await assert_receipt_soft_archive(engine, monkeypatch)
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_postgres_receipt_restricts_attempt_delete(external_deployment_postgres_url: str) -> None:
    engine = create_session_engine(external_deployment_postgres_url)
    try:
        initialize_session_schema(engine)
        await assert_receipt_restricts_attempt_delete(engine)
    finally:
        engine.dispose()
