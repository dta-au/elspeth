"""The stored metadata body must be an object before gate lookup or overlay."""

from collections import UserDict
from datetime import UTC, datetime
from uuid import UUID

import pytest

from elspeth.contracts.freeze import deep_freeze
from elspeth.web.composer.advisor_audit import AdvisorGraphReviewFact, AdvisorGraphReviewIdentity
from elspeth.web.execution.completion_gates import (
    CompletionGateFacts,
    completion_gates_meta_from_facts,
    parse_completion_gates,
    project_committed_graph_review,
)
from elspeth.web.sessions.protocol import CompositionStateRecord
from elspeth.web.sessions.state_envelope import envelope_state_column, unwrap_state_column


def _state(body: object) -> CompositionStateRecord:
    return CompositionStateRecord(
        id=UUID(int=1),
        session_id=UUID(int=2),
        version=1,
        nodes=[],
        edges=[],
        outputs=[],
        metadata_={},
        is_valid=False,
        validation_errors=None,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        derived_from_state_id=None,
        composer_meta=unwrap_state_column(envelope_state_column(body)),
    )


@pytest.mark.parametrize("body", [[], [["completion_gates", {"schema_version": 2}]], "text", False, 0, UserDict()])
def test_outer_shape_is_required_before_membership(body: object) -> None:
    with pytest.raises(ValueError, match="composer_meta"):
        parse_completion_gates(body)


@pytest.mark.parametrize("body", [None, {}, {"repair_turns_used": 0}])
def test_absent_gate_survives_an_adjacent_corrupt_snapshot(body: object) -> None:
    with pytest.raises(ValueError, match="composer_meta"):
        parse_completion_gates(_state([]).composer_meta)
    assert parse_completion_gates(_state(body).composer_meta) is None
    facts = CompletionGateFacts(advisor_signoff=None)
    metadata = {"completion_gates": completion_gates_meta_from_facts(facts)}
    assert parse_completion_gates(deep_freeze(metadata)) == facts


def test_review_projection_cannot_convert_an_array_to_metadata() -> None:
    snapshot = _state([["repair_turns_used", 2]])
    review = AdvisorGraphReviewFact(
        session_id=snapshot.session_id,
        state_id=snapshot.id,
        content_hash="a" * 64,
        operation_id="operation",
        terminal_operation_id="operation",
        operation_epoch=1,
        identity=AdvisorGraphReviewIdentity("b" * 64, "c" * 64, "model"),
        action="passed",
        gates=CompletionGateFacts(advisor_signoff=None),
    )
    with pytest.raises(ValueError, match="composer_meta"):
        project_committed_graph_review(snapshot, review)
    projected = project_committed_graph_review(_state({"repair_turns_used": 2}), review)
    assert projected.composer_meta is not None
    assert projected.composer_meta["repair_turns_used"] == 2
    assert parse_completion_gates(projected.composer_meta) == review.gates
