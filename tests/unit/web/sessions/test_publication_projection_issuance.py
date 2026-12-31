"""Separate a refused first publication projection from a failure after eligibility was issued."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web import async_workers
from elspeth.web.required_work import (
    PublicationProjectionDisposition,
    RequiredAuthorityKind,
    RequiredWorkAuthority,
    RequiredWorkCoordinator,
    RequiredWorkIncomplete,
    RequiredWorkSource,
    required_failure_leaves,
)
from elspeth.web.sessions.models import composition_proposals_table, composition_states_table, proposal_events_table
from elspeth.web.sessions.pipeline_finish_once import ComposerPipelineRaised
from elspeth.web.sessions.service import ComposerTerminalSQLCompletionUnknown
from tests.fixtures import composer_operation_store
from tests.unit.web.sessions.test_atomic_pipeline_review_evidence import _prepared_pipeline

operation_store = composer_operation_store.operation_store


def _publication_rows(engine):
    with engine.connect() as conn:
        return tuple(
            conn.execute(select(table).order_by(table.c.id)).all()
            for table in (composition_states_table, composition_proposals_table, proposal_events_table)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["preflight", "first-issuance-fault", "revocation-issuance-fault", "revocation-unknown"])
async def test_publication_projection_issuance_preserves_failure_ownership(operation_store, monkeypatch, phase):
    engine, repository, _authority, service, sid = operation_store
    row, arguments, _drafts, _record, running = await _prepared_pipeline(operation_store)
    coordinator = RequiredWorkCoordinator(
        RequiredWorkAuthority(
            RequiredAuthorityKind.DURABLE_COMPOSE,
            running.session_operation_context,
            durable_operation_id=running.claim.operation_id,
            claim_attempt=running.claim.attempt,
            proposal_id=str(row.id),
            tool_call_id=row.tool_call_id,
        )
    )
    sql = coordinator.reserve(RequiredWorkSource.PIPELINE_PUBLICATION_SQL)
    projection = coordinator.reserve(RequiredWorkSource.PIPELINE_PUBLICATION_PROJECTION)
    revocation = coordinator.reserve(RequiredWorkSource.TRUST_REVOCATION_SQL)
    revocation_projection = coordinator.reserve(RequiredWorkSource.TRUST_REVOCATION_PROJECTION)
    arguments.update(
        coordinator=coordinator,
        required_work=sql,
        publication_projection_work=projection,
        revocation_required_work=revocation,
        revocation_projection_work=revocation_projection,
    )
    issuance_error = AuditIntegrityError("controlled failure issuing unused projection evidence")
    unknown = ComposerTerminalSQLCompletionUnknown("controlled revocation submission uncertainty")
    if phase == "revocation-unknown":
        await service.update_composer_preferences(sid, trust_mode="explicit_approve", density_default="medium", actor="user:alice")
        arguments["required_trust_mode"] = "auto_commit"
        submit = async_workers._submit_shared

        async def refuse_revocation(call, ticket, **kwargs):
            if ticket is revocation:
                assert coordinator._unused_metadata[projection].disposition is PublicationProjectionDisposition.ELIGIBILITY_SELECTED
                ticket.observe_submission_unknown(unknown)
                raise unknown
            return await submit(call, ticket, **kwargs)

        monkeypatch.setattr(async_workers, "_submit_shared", refuse_revocation)
    else:
        # Enter the real preflight rejection, before any publication SQL.
        arguments["executor_content_hash"] = "0" * 64
        if phase in {"first-issuance-fault", "revocation-issuance-fault"}:
            branch = RequiredWorkCoordinator._publication_branch

            def refuse_first_issue(owner, publication_ticket, outcome):
                disposition = branch(owner, publication_ticket, outcome)
                assert owner is coordinator and publication_ticket is sql
                assert disposition is PublicationProjectionDisposition.PREFLIGHT_REFUSED
                if phase == "revocation-issuance-fault" and projection not in coordinator._unused_metadata:
                    return disposition
                raise issuance_error

            monkeypatch.setattr(RequiredWorkCoordinator, "_publication_branch", refuse_first_issue)

    before = _publication_rows(engine)
    try:
        if phase == "preflight":
            result = await service.settle_pipeline_composition_proposal_finish_once(**arguments)
            assert isinstance(result, ComposerPipelineRaised)
            assert result.publication_projection_disposition is PublicationProjectionDisposition.PREFLIGHT_REFUSED
            assert result.publication_projection_unused.publication_ticket is sql
            assert sql.errors == (result.error,) and isinstance(result.error, AuditIntegrityError)
            assert "content hash mismatch" in str(result.error)
            projection.complete_unused(result.publication_projection_unused)
            (receipt,) = coordinator.failure_receipts()
            assert receipt.key == sql.key and receipt.original_root is result.error
            assert receipt.original_category_witnesses == (result.error,)
        else:
            with pytest.raises((AuditIntegrityError, BaseExceptionGroup, ComposerTerminalSQLCompletionUnknown)) as raised:
                await service.settle_pipeline_composition_proposal_finish_once(**arguments)
            assert sql.complete and not projection.complete
            assert not revocation.complete and not revocation_projection.complete
            with pytest.raises(RequiredWorkIncomplete):
                coordinator.failure_receipts()
            if phase != "revocation-unknown":
                (preflight,) = sql.errors
                assert isinstance(preflight, AuditIntegrityError) and "content hash mismatch" in str(preflight)
                expected_issued = {projection} if phase == "revocation-issuance-fault" else set()
                assert set(coordinator._unused_metadata) == expected_issued
                assert required_failure_leaves(raised.value) == (preflight, issuance_error)
            else:
                assert raised.value is unknown and required_failure_leaves(raised.value) == (unknown,)
                assert unknown.__context__ is None and not unknown.__suppress_context__
                assert sql.errors == ()
                assert set(coordinator._unused_metadata) == {projection}
                assert coordinator._unused_metadata[projection].publication_ticket is sql
        assert _publication_rows(engine) == before
    finally:
        repository.release(running.session_operation_context)
