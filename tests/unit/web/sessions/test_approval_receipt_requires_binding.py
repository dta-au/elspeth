"""An approval custody receipt requires the Composer job that owns the turn."""

from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import pytest
from sqlalchemy import select

from elspeth.contracts.composer_effect_receipts import EffectKind
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.sessions.models import composer_async_operations_table
from tests.helpers.composer_lease import install_fenced_compose_adapter
from tests.helpers.session_fences import fenced_operation_context
from tests.integration.web.composer.test_freeform_proposal_prevalidation import (
    _approval_job,
    _harness,
    _incremental_base_state,
    _inline_pipeline_args,
    _raw_tool_turn,
    _ScriptedProvider,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("claimed", [False, True], ids=["no-job", "running-job"])
async def test_approval_receipt_requires_binding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, claimed: bool) -> None:
    """Removing ``or binding is None`` admits the no-job proposal despite its unbound receipt."""
    install_fenced_compose_adapter(monkeypatch)
    harness = _harness(tmp_path)
    call_id = "call_approval"
    llm = _ScriptedProvider(_raw_tool_turn(call_id, "set_pipeline", _inline_pipeline_args(tmp_path)))
    operation = (
        _approval_job(harness)
        if claimed
        else fenced_operation_context(
            harness.engine, harness.session_id, owner_instance_id=harness.sessions.session_operation_owner_instance_id
        )
    )
    with operation as context, patch("litellm.acompletion", new=llm.complete):
        jobs = composer_async_operations_table.c
        with harness.engine.connect() as conn:
            statuses = conn.scalars(select(jobs.status).where(jobs.session_id == harness.session_id)).all()
        assert statuses == (["running"] if claimed else [])

        with (
            nullcontext()
            if claimed
            else pytest.raises(AuditIntegrityError, match=r"^Pipeline proposal locator does not match its committed custody$")
        ):
            await harness.service.compose(
                "Build a reviewed pipeline.",
                [],
                _incremental_base_state(tmp_path),
                session_id=harness.session_id,
                user_id="proposal-prevalidation-user",
                user_message_id=harness.user_message_id,
                session_operation_context=context,
            )

    session_id = UUID(harness.session_id)
    (finding,) = await harness.sessions.read_composer_effect_receipts(session_id)
    receipt = finding.receipt
    assert receipt.effect_kind is EffectKind.APPROVAL_CUSTODY
    assert receipt.tool_call_id == call_id
    assert receipt.user_message_id == harness.user_message_id
    assert (receipt.operation_id, receipt.operation_epoch) == (context.fence.operation_id, context.fence.operation_epoch)
    assert receipt.proposal_locator is not None
    proposals = await harness.sessions.list_composition_proposals(session_id)
    if claimed:
        (proposal,) = proposals
        assert proposal.id == receipt.proposal_locator
        assert proposal.status == "pending"
        assert finding.outcome == "proposal_backed"
    else:
        assert proposals == []
