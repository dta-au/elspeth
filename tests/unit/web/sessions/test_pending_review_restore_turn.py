"""A provider-selected restore must preserve pending evidence it cannot read."""

import json

import pytest
from sqlalchemy import select, update

from elspeth.contracts.composer_interpretation import InterpretationChoice, InterpretationKind
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer.availability import ComposerAvailability
from elspeth.web.composer.diagnostic_evidence import ComposerDiagnosticEvidence
from elspeth.web.sessions.graph_recovery import checkpoint_data
from elspeth.web.sessions.models import composition_graph_parks_table, composition_states_table, interpretation_events_table
from elspeth.web.sessions.protocol import CompositionStateData
from tests.helpers.session_fences import fenced_operation_context
from tests.unit.web.composer.test_compose_loop_interpretation_review_dispatch import _build_composer
from tests.unit.web.composer.test_compose_loop_persistence import _tool_batch_response
from tests.unit.web.sessions.test_composer_recovery_security import _park
from tests.unit.web.sessions.test_interpretation_events_service import _llm_node
from tests.unit.web.sessions.test_routes import _EMPTY_STATE, _make_app
from tests.unit.web.sessions.test_run_composer_turn import _row, _run, _running_job


def _review_and_graph_history(engine):
    with engine.connect() as conn:
        return tuple(
            conn.execute(select(table).order_by(table.c.id)).all()
            for table in (composition_states_table, composition_graph_parks_table, interpretation_events_table)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupt", [False, True], ids=["valid", "partial-hash"])
async def test_provider_restore_checks_preexisting_pending_review(tmp_path, monkeypatch, corrupt):
    app, service = _make_app(tmp_path)
    engine = app.state.session_engine
    session = await service.create_session("alice", "Restore", "local")
    target = await service.save_composition_state(
        session.id, CompositionStateData(nodes=[_llm_node()], metadata_={"name": "Parked", "description": ""}), provenance="session_seed"
    )
    park_id = _park(engine, session.id, target.id)
    current = await service.save_composition_state(
        session.id, CompositionStateData(nodes=[_llm_node()], metadata_={"name": "Review", "description": ""}), provenance="session_seed"
    )
    with fenced_operation_context(engine, session.id) as context:
        pending = (
            await service.create_pending_interpretation_event(
                session_id=session.id,
                composition_state_id=current.id,
                affected_node_id="llm_transform_1",
                tool_call_id="review-1",
                user_term="cool",
                kind=InterpretationKind.VAGUE_TERM,
                llm_draft="concise",
                model_identifier="synthetic/model",
                model_version="synthetic-v1",
                provider="synthetic",
                composer_skill_hash="a" * 64,
                session_operation_context=context,
            )
        ).event
    assert pending.choice is InterpretationChoice.PENDING
    if corrupt:
        with engine.begin() as conn:
            result = conn.execute(
                update(interpretation_events_table)
                .where(interpretation_events_table.c.id == str(pending.id))
                .values(arguments_hash="b" * 64)
            )
            assert result.rowcount == 1
    before = _review_and_graph_history(engine)
    composer = _build_composer(tmp_path, service)
    monkeypatch.setattr(composer, "_availability", ComposerAvailability(True, "anthropic/claude-opus-4-7", "anthropic"))
    app.state.composer_service = composer
    requests = []

    async def provider(*args, **kwargs):
        requests.append(kwargs)
        assert park_id in json.dumps(kwargs["messages"])
        assert "b" * 64 not in json.dumps(kwargs["messages"])
        assert "restore_parked_graph" in {tool["function"]["name"] for tool in kwargs["tools"]}
        return _tool_batch_response(("restore-1", "restore_parked_graph", {"park_id": park_id, "message": "Restore the draft."}))

    monkeypatch.setattr("litellm.acompletion", provider)
    async with _running_job(app, service, session.id, kind="compose_message", content="Restore the parked graph.") as job:
        if corrupt:
            with pytest.raises(AuditIntegrityError, match=str(pending.id)) as refused:
                await _run(app, job)
            assert isinstance(refused.value.__cause__, ValueError)
            assert _review_and_graph_history(engine) == before
            assert (await _row(job)).status == "running"
            assert not job.observation.audit_cohort_durable
            rows = await service.get_messages(session.id, limit=None)
            assert [(row.role, row.content) for row in rows if row.role != "audit"] == [("user", "Restore the parked graph.")]
            # Physical provider evidence survives. No recovery decision was published.
            assert all(row.tool_calls for row in rows if row.role == "audit")
            private = [
                ComposerDiagnosticEvidence.from_envelope(row.tool_calls[0], expected_session_id=str(session.id))
                for row in rows
                if row.tool_calls and row.tool_calls[0].get("_kind") == "composer_diagnostic_evidence"
            ]
            (received,) = [item for item in private if item.tool_name == "restore_parked_graph"]
            assert received.status == "received_response"
            assert received.operation_id == job.running.session_operation_context.fence.operation_id
            assert len(requests) == 1
            return
        record = await _run(app, job)
        assert record.status == "completed" and job.observation.audit_cohort_durable
    assert len(requests) == 1
    restored = await service.get_current_state(session.id)
    assert restored.derived_from_state_id == target.id and restored.version == current.version + 1
    assert await service.list_interpretation_events(session.id) == [pending]
    await service.save_composition_state(session.id, checkpoint_data(_EMPTY_STATE), provenance="session_seed")
    (retired,) = await service.list_interpretation_events(session.id)
    assert retired.id == pending.id and retired.choice is InterpretationChoice.SUPERSEDED
