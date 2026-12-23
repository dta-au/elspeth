"""Planner call identity at receipt construction and storage."""

from dataclasses import replace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import update

from elspeth.contracts.composer_effect_receipts import (
    ComposerToolCall,
    EffectArgumentsDigest,
    EffectKind,
    EffectResultSnapshot,
    ToolEffectBinding,
)
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.composer.diagnostic_evidence import diagnostic_evidence_identity
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.sessions.composer_effect_receipts import insert_composer_effect_receipt
from elspeth.web.sessions.models import composer_tool_effect_receipts_table
from tests.fixtures import composer_operation_store
from tests.fixtures.identities import grant_test_pipeline_user

operation_store = composer_operation_store.operation_store
_RAW = "p" * 557
_PROJECTED = diagnostic_evidence_identity("planner-candidate", _RAW)
_OVERSIZE_ERROR = "tool call ID exceeds the stored limit"


@pytest_asyncio.fixture
async def planner_receipt(operation_store):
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
            tool_call_id=_PROJECTED,
            tool_name="emit_pipeline_proposal",
            admission_reference="00000000-0000-4000-8000-000000000000",
            candidate_evidence_id=diagnostic_evidence_identity("planner-candidate", f"planner-response:1:{_RAW}"),
        )
        with engine.begin() as conn:
            insert_composer_effect_receipt(
                conn,
                context=lease.context,
                origin=ComposerToolCall(binding),
                effect_kind=EffectKind.CUSTODY,
                arguments=EffectArgumentsDigest.empty(),
                snapshot=EffectResultSnapshot(str(uuid4()), "a" * 64, 1, "ready"),
            )
        (finding,) = await service.read_composer_effect_receipts(session_id)
        assert finding.receipt.tool_call_id == _PROJECTED
        yield engine, service, session_id, binding, finding.receipt


@pytest.mark.asyncio
@pytest.mark.parametrize("call_id", [_RAW[:512], _PROJECTED], ids=["at-limit", "projected-557"])
async def test_f4_planner_id_survives_construction_and_decode(planner_receipt, call_id: str) -> None:
    engine, service, session_id, binding, receipt = planner_receipt
    assert replace(binding, tool_call_id=call_id).tool_call_id == call_id
    expected = replace(receipt, tool_call_id=call_id)
    assert expected.tool_call_id == call_id
    table = composer_tool_effect_receipts_table
    with engine.begin() as conn:
        assert conn.execute(update(table).where(table.c.tool_call_id == _PROJECTED).values(tool_call_id=call_id)).rowcount == 1
    (decoded,) = await service.read_composer_effect_receipts(session_id)
    assert decoded.receipt == expected


def test_f4_planner_id_of_513_refused_at_construction(planner_receipt) -> None:
    _engine, _service, _session_id, binding, receipt = planner_receipt
    with pytest.raises(AuditIntegrityError, match=_OVERSIZE_ERROR):
        replace(binding, tool_call_id=_RAW[:513])
    with pytest.raises(AuditIntegrityError, match=_OVERSIZE_ERROR):
        replace(receipt, tool_call_id=_RAW[:513])


@pytest.mark.asyncio
async def test_f4_planner_id_of_513_refused_at_decode(planner_receipt) -> None:
    engine, service, session_id, _binding, _receipt = planner_receipt
    table = composer_tool_effect_receipts_table
    with engine.begin() as conn:
        assert conn.execute(update(table).where(table.c.tool_call_id == _PROJECTED).values(tool_call_id=_RAW[:513])).rowcount == 1
    with pytest.raises(AuditIntegrityError, match=_OVERSIZE_ERROR):
        await service.read_composer_effect_receipts(session_id)
