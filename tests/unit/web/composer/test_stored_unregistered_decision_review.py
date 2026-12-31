"""A stored decision review whose term this release does not register refuses the session.

Every reader that meets such a review in STORED data raises
``UnregisteredStoredDecisionReviewError``; none skips, drops or reinterprets
it. A term the planner proposes now keeps its ordinary admission refusal.

The stored row in every test is the shape an earlier release wrote
(``tests.helpers.earlier_release_reviews``).
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.interpretation_surfacing import InterpretationSurfacing
from elspeth.web.composer.invariants import InvariantError
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools._common import _server_staged_requirement_boundary
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    REGISTERED_PIPELINE_DECISION_USER_TERMS,
    SOURCE_COMPONENT_ID,
    UnregisteredStoredDecisionReviewError,
    reconcile_authoritative_reviews,
    refuse_unregistered_stored_decision_pipeline,
    refuse_unregistered_stored_decision_reviews,
    server_staged_review_preservation_error,
    source_component_id,
)
from elspeth.web.sessions.converters import require_copyable_state
from elspeth.web.sessions.pending_interpretation import StoredDraft, _resolve_pipeline_decision_review
from elspeth.web.sessions.protocol import CompositionStateRecord, InterpretationResolveError
from tests.helpers.earlier_release_reviews import (
    EARLIER_RELEASE_NODE_ID,
    EARLIER_RELEASE_PUBLIC_DETAIL,
    EARLIER_RELEASE_USER_TERM,
    earlier_release_node,
    earlier_release_row,
    earlier_release_state_dict,
)
from tests.helpers.session_fences import make_compose_context
from tests.unit.web.composer import test_server_staged_review_preservation as preservation
from tests.unit.web.composer.test_planner_authoring_aids import _guardrail_profile_view
from tests.unit.web.sessions.test_converters import _make_record

KEY = INTERPRETATION_REQUIREMENTS_KEY


def _stored_state() -> CompositionState:
    return CompositionState.from_dict(earlier_release_state_dict())


def _stored_rows(state: CompositionState, node_id: str) -> list[Any]:
    node = next(node for node in state.nodes if node.id == node_id)
    return deep_thaw(node.options)[KEY]


def _without_row(state: CompositionState, node_id: str) -> CompositionState:
    node = next(node for node in state.nodes if node.id == node_id)
    options = {key: value for key, value in deep_thaw(node.options).items() if key != KEY}
    return state.with_node(replace(node, options=options))


def _assert_refused(raised: pytest.ExceptionInfo[UnregisteredStoredDecisionReviewError], component_id: str | None) -> None:
    assert raised.value.component_id == component_id
    assert raised.value.user_term == EARLIER_RELEASE_USER_TERM
    assert raised.value.http_detail() == EARLIER_RELEASE_PUBLIC_DETAIL


def test_the_refusal_is_not_a_type_that_an_except_arm_launders() -> None:
    # ValueError arms turn an error into a tool refusal or a drift verdict, the
    # dead-site sweep retires a review on InterpretationResolveError, and an
    # audit-integrity failure answers 500.
    assert not issubclass(UnregisteredStoredDecisionReviewError, (ValueError, InterpretationResolveError, AuditIntegrityError))


@pytest.mark.parametrize("requirements", ["omitted", "emptied"])
def test_upsert_node_on_a_stored_earlier_release_review_refuses_and_keeps_the_row(tmp_path: Path, requirements: str) -> None:
    view, snapshot = _guardrail_profile_view(tmp_path)
    state = _stored_state()
    args = preservation._node_args(state, view, snapshot, EARLIER_RELEASE_NODE_ID, omit=True)
    if requirements == "emptied":
        args["options"][KEY] = []

    with pytest.raises(UnregisteredStoredDecisionReviewError) as raised:
        preservation._write("upsert_node", args, state, view, snapshot)

    _assert_refused(raised, EARLIER_RELEASE_NODE_ID)
    assert _stored_rows(state, EARLIER_RELEASE_NODE_ID) == [earlier_release_row()]


def test_preservation_guard_refuses_a_stored_earlier_release_review() -> None:
    stored = _stored_state()
    with pytest.raises(UnregisteredStoredDecisionReviewError) as raised:
        server_staged_review_preservation_error(stored, _without_row(stored, EARLIER_RELEASE_NODE_ID))
    _assert_refused(raised, EARLIER_RELEASE_NODE_ID)


def test_reconcile_refuses_a_stored_earlier_release_review_instead_of_leaving_it_behind() -> None:
    stored = _stored_state()
    with pytest.raises(UnregisteredStoredDecisionReviewError) as raised:
        reconcile_authoritative_reviews(stored, _without_row(stored, EARLIER_RELEASE_NODE_ID), turn_start=None)
    _assert_refused(raised, EARLIER_RELEASE_NODE_ID)


def test_tool_boundary_refuses_a_stored_earlier_release_review() -> None:
    stored_options = earlier_release_node()["options"]
    with pytest.raises(UnregisteredStoredDecisionReviewError) as raised:
        _server_staged_requirement_boundary({KEY: []}, stored_options=stored_options, node_id=EARLIER_RELEASE_NODE_ID)
    _assert_refused(raised, EARLIER_RELEASE_NODE_ID)


def test_resolving_a_stored_earlier_release_review_refuses_before_any_semantic_check() -> None:
    row = earlier_release_row()
    with pytest.raises(UnregisteredStoredDecisionReviewError) as raised:
        _resolve_pipeline_decision_review(
            StoredDraft(_make_record(nodes=[earlier_release_node()])),
            event_id=str(uuid4()),
            affected_node_id=EARLIER_RELEASE_NODE_ID,
            user_term=row["user_term"],
            llm_draft=row["draft"],
            accepted_value=row["draft"],
        )
    _assert_refused(raised, EARLIER_RELEASE_NODE_ID)


@pytest.mark.parametrize(
    ("pipeline", "component_id"),
    [
        pytest.param({"nodes": [earlier_release_node()]}, EARLIER_RELEASE_NODE_ID, id="node"),
        pytest.param({"source": {"options": {KEY: [earlier_release_row()]}}}, SOURCE_COMPONENT_ID, id="source"),
        pytest.param({"sources": {"primary": {"options": {KEY: [earlier_release_row()]}}}}, source_component_id("primary"), id="sources"),
    ],
)
def test_a_stored_proposal_pipeline_with_an_earlier_release_review_is_refused(pipeline: dict[str, Any], component_id: str) -> None:
    with pytest.raises(UnregisteredStoredDecisionReviewError) as raised:
        refuse_unregistered_stored_decision_pipeline(pipeline)
    _assert_refused(raised, component_id)


def _checkpoint_record(data: dict[str, Any]) -> CompositionStateRecord:
    return _make_record(
        sources=data["sources"], nodes=data["nodes"], edges=data["edges"], outputs=data["outputs"], metadata_=data["metadata"]
    )


def test_copying_a_checkpoint_with_an_earlier_release_review_is_refused() -> None:
    # Revert, fork, library copy and prompt-file save all copy a stored
    # checkpoint through this check; none may carry the row to a new head.
    with pytest.raises(UnregisteredStoredDecisionReviewError) as raised:
        require_copyable_state(_checkpoint_record(earlier_release_state_dict()))
    _assert_refused(raised, EARLIER_RELEASE_NODE_ID)

    data = earlier_release_state_dict()
    for node in data["nodes"]:
        node["options"] = {key: value for key, value in node["options"].items() if key != KEY}
    require_copyable_state(_checkpoint_record(data))


def _surfacing() -> InterpretationSurfacing:
    return InterpretationSurfacing(
        sessions_service=None,
        per_term_cap=1,
        per_session_day_cap=1,
        model_identifier="planner-model",
        provider="test",
        composer_skill_hash="a" * 64,
    )


def test_accepted_head_cohort_preparation_refuses_a_stored_earlier_release_review() -> None:
    # The accepted-head cohort skips sites it cannot surface; this one is
    # refused instead, never skipped. (The committed-head cohort is prepared
    # for a planner candidate or for a replayed head its caller has already
    # checked; the replay refusal is pinned at the accept route.)
    with pytest.raises(UnregisteredStoredDecisionReviewError) as raised:
        _surfacing().prepare_surfaceable_pending_interpretation_reviews(_stored_state())
    _assert_refused(raised, EARLIER_RELEASE_NODE_ID)


@pytest.mark.asyncio
async def test_committed_pipeline_replay_refuses_before_preparing_its_review_cohort() -> None:
    from unittest.mock import AsyncMock, Mock

    from elspeth.web.composer.pipeline_proposal import PipelineProposal
    from elspeth.web.required_work import RequiredWorkTicket
    from elspeth.web.sessions.composer_app_services import ComposerAppServices
    from elspeth.web.sessions.protocol import AuthoritativePipelineProposal, CompositionProposalRecord, SessionServiceProtocol
    from elspeth.web.sessions.routes.composer.pipeline_settlement import _settle_pipeline_proposal_under_compose_lock

    head = _checkpoint_record(earlier_release_state_dict())
    proposal_row = Mock(
        spec=CompositionProposalRecord,
        id=uuid4(),
        session_id=head.session_id,
        tool_call_id="committed-tool-call",
        status="committed",
        committed_state_id=head.id,
    )
    draft_hash = "a" * 64
    authority = Mock(spec=AuthoritativePipelineProposal, row=proposal_row, proposal=Mock(spec=PipelineProposal, draft_hash=draft_hash))

    async def read_state(state_id: UUID, *, required_work: RequiredWorkTicket) -> CompositionStateRecord:
        assert state_id == head.id
        required_work.complete_without_submission()
        return head

    read_checkpoint = AsyncMock(spec=SessionServiceProtocol.get_state, side_effect=read_state)
    surfacing = _surfacing()
    prepare = Mock(wraps=surfacing.prepare_pending_interpretation_reviews)
    services = Mock(
        spec=ComposerAppServices,
        session_service=Mock(spec=SessionServiceProtocol, get_state=read_checkpoint),
        interpretation_surfacing=Mock(spec=InterpretationSurfacing, prepare_pending_interpretation_reviews=prepare),
    )

    with pytest.raises(UnregisteredStoredDecisionReviewError) as raised:
        await _settle_pipeline_proposal_under_compose_lock(
            services=services,
            user_id="alice",
            authority=authority,
            draft_hash=draft_hash,
            session_operation_context=make_compose_context(str(head.session_id)),
            commit_timeout_seconds=1,
        )

    _assert_refused(raised, EARLIER_RELEASE_NODE_ID)
    read_checkpoint.assert_awaited_once()
    prepare.assert_not_called()


def test_planner_candidate_cohort_preparation_rejects_an_unsurfaceable_site() -> None:
    data = earlier_release_state_dict()
    data["nodes"] = [earlier_release_node()]
    candidate = CompositionState.from_dict(data)

    with pytest.raises(InvariantError) as raised:
        _surfacing().prepare_pending_interpretation_reviews(candidate)

    assert str(raised.value) == "pipeline candidate has an unsurfaceable pending interpretation site"


@pytest.mark.asyncio
async def test_backend_surfacing_of_a_persisted_state_refuses_a_stored_earlier_release_review() -> None:
    session_id = uuid4()
    with pytest.raises(UnregisteredStoredDecisionReviewError) as raised:
        await _surfacing().surface_pending_interpretation_reviews(
            _stored_state(),
            session_id=str(session_id),
            current_state_id=str(uuid4()),
            only_missing_evidence=True,
            session_operation_context=make_compose_context(str(session_id)),
        )
    _assert_refused(raised, EARLIER_RELEASE_NODE_ID)


@pytest.mark.parametrize("term", sorted(REGISTERED_PIPELINE_DECISION_USER_TERMS))
def test_a_stored_registered_decision_review_is_not_refused(term: str) -> None:
    # Negative control: the registry, not the row's shape, decides.
    data = earlier_release_state_dict()
    for node in data["nodes"]:
        for row in node["options"][KEY]:
            if row["kind"] == "pipeline_decision":
                row["user_term"] = term
    state = CompositionState.from_dict(data)
    refuse_unregistered_stored_decision_reviews(state)
    refuse_unregistered_stored_decision_pipeline(data)


def test_an_unregistered_term_on_another_review_kind_is_not_refused() -> None:
    data = earlier_release_state_dict()
    for node in data["nodes"]:
        for row in node["options"][KEY]:
            if row["kind"] == "pipeline_decision":
                row["kind"] = "vague_term"
    refuse_unregistered_stored_decision_reviews(CompositionState.from_dict(data))


@pytest.mark.parametrize("term", [EARLIER_RELEASE_USER_TERM, "made_up_decision"])
def test_a_proposed_unregistered_decision_term_keeps_its_admission_refusal(tmp_path: Path, term: str) -> None:
    # A term the planner proposes now is a model mistake, answered as one.
    state, view, snapshot, node_id = preservation._build(tmp_path)
    args = preservation._node_args(state, view, snapshot, node_id, omit=True)
    args["options"][KEY] = [{"kind": "pipeline_decision", "user_term": term, "draft": "A decision."}]

    result = preservation._write("upsert_node", args, state, view, snapshot)

    assert not result.success
    codes = [entry["error_code"] for entry in result.to_dict()["validation"]["errors"]]
    assert "interpretation_requirements_invalid" in codes
