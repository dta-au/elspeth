"""The stored metadata body must be an object before gate lookup or overlay."""

from collections import UserDict
from datetime import UTC, datetime
from uuid import UUID

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_freeze
from elspeth.contracts.provider_rejection import SafeRequestRejection
from elspeth.web.composer.advisor_audit import AdvisorGraphReviewFact, AdvisorGraphReviewIdentity
from elspeth.web.composer_metadata import read_composer_metadata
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


@pytest.mark.parametrize(
    "change",
    [
        {"schema_version": 9},
        {"schema_version": 1},
        {"schema_version": "2"},
        {"extra": True},
        {"advisor_signoff": {"extra": True}},
        {"advisor_signoff": {"status": "passed"}},
        {"advisor_signoff": {"note": ""}},
        {"advisor_signoff": {"detail": ""}},
        {"advisor_signoff": {"for_graph": ""}},
        {"advisor_signoff": {"cause": "unknown"}},
        {"advisor_signoff": {"cause": "request_rejected"}},
        {"advisor_signoff": {"cause": "request_rejected", "request_rejection": {}}},
        {
            "advisor_signoff": {
                "request_rejection": SafeRequestRejection(
                    reason_code="invalid_request", reason_disposition="retained", reason_source="sdk_body"
                ).to_wire()
            }
        },
    ],
)
def test_gate_damage_is_refused_at_metadata_admission_and_direct_read(change) -> None:
    signoff = {"status": "blocked", "detail": "d", "suggestion": None, "for_graph": "f", "note": None, "cause": "unavailable"}
    gate = {"schema_version": 2, "advisor_signoff": signoff}
    metadata = {"completion_gates": gate}
    assert read_composer_metadata(envelope_state_column(metadata)) == metadata
    if "advisor_signoff" in change:
        signoff.update(change["advisor_signoff"])
    else:
        gate.update(change)
    with pytest.raises(ValueError):
        parse_completion_gates(metadata)
    with pytest.raises(AuditIntegrityError):
        read_composer_metadata(envelope_state_column(metadata))


@pytest.mark.parametrize(
    "damage",
    [{"repair_turns_used": value} for value in (-1, 3, True, "1")]
    + [
        {"implicit_decisions": {"schema_version": 1, "entries": []}},
        {"implicit_decisions": {"schema_version": 3, "entries": []}},
        {"validation_lane": "other"},
        {"implicit_decisions": {"schema_version": 2, "entries": [{"path": "p", "category": "other", "provenance": "picked", "value": 1}]}},
        {"implicit_decisions": {"schema_version": 2, "entries": [{"path": "p", "category": "model", "provenance": "other", "value": 1}]}},
        {"ingress": {"text_sha256": "a" * 64, "foreign_compartment_ids": [], "other": 1}},
        {"chat_ingress_inputs": [{"text_sha256": "a" * 64, "foreign_compartment_ids": [], "message_id": "m", "other": 1}]},
    ],
)
def test_named_metadata_refuses_invalid_values(damage) -> None:
    with pytest.raises(AuditIntegrityError):
        read_composer_metadata(envelope_state_column(damage))


@pytest.mark.parametrize("record", ["entry", "report", "library", "shared", "file"])
def test_named_metadata_keeps_lifecycle_keys_only_at_the_top_level(record: str) -> None:
    entry = {"path": "output", "value": {"values": [1, None]}, "category": "output", "provenance": "picked"}
    report = {"schema_version": 2, "entries": [entry]}
    library = {"entry_id": "e", "payload_digest": "a" * 64, "published_from_session_id": None, "compartment_id": "c", "version": 1}
    file = {"sha256": "b" * 64, "blob_id": "b"}
    shared = {
        "payload_digest": "c" * 64,
        "shared_by_user_id": "u",
        "shared_by_username": "alice",
        "shared_from_session_id": "s",
        "shared_from_state_id": "v",
        "files": [file],
    }
    body = {"other": 1, "shared_import": shared, "implicit_decisions": report, "library_fork": library}
    result = read_composer_metadata(envelope_state_column(body))
    assert result == body and list(result) == list(body)
    target = {"entry": entry, "report": report, "library": library, "shared": shared, "file": file}[record]
    target["other"] = 1
    with pytest.raises(AuditIntegrityError):
        read_composer_metadata(envelope_state_column(body))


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
