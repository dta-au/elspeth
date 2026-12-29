"""Wire cases for the Composer pages. Run as a module to regenerate the JSON."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from elspeth.contracts.hashing import canonical_json
from elspeth.web.composer.redaction import redact_tool_call_arguments
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.sessions.composer_turn import _message_with_state_response
from elspeth.web.sessions.proposal_projection import project_composition_proposal
from elspeth.web.sessions.protocol import ChatMessageRecord, CompositionProposalRecord, CompositionStateRecord
from elspeth.web.sessions.routes._helpers import _recovery_partial_state_response, _state_response

SESSION = UUID("11111111-1111-4111-8111-111111111111")
STAMP = datetime(2026, 12, 17, tzinfo=UTC)
FIXTURE = Path(__file__).with_suffix(".json")


def draft(version: int) -> CompositionStateRecord:
    names = ["orders", "refunds"]
    digits = ["10", "2"]
    union = ["a", "b", "c"]
    if version == 6:
        names.reverse()
        digits.reverse()
        union = ["a", "c", "b"]
    source = {"plugin": "csv", "options": {}, "on_success": "rows", "on_validation_failure": "discard"}
    common = {"plugin": None, "input": "rows", "on_success": "out", "on_error": None, "options": {}}
    return CompositionStateRecord(
        id=UUID(int=version),
        session_id=SESSION,
        version=version,
        sources=dict.fromkeys(names, source),
        nodes=[
            {**common, "id": "join", "node_type": "coalesce", "branches": {key: f"in_{key}" for key in digits}},
            {**common, "id": "stack", "node_type": "row_union", "branches": {key: f"in_{key}" for key in union}},
            {**common, "id": "clean", "node_type": "transform", "plugin": "passthrough", "branches": {key: f"in_{key}" for key in digits}},
            {
                **common,
                "id": "same",
                "node_type": "coalesce",
                "branches": {"z": "last", "a": "first"},
                "on_success": "out" if version == 5 else "alternate",
            },
        ],
        edges=[],
        outputs=[],
        metadata_={"name": None, "description": None},
        is_valid=False,
        validation_errors=None,
        created_at=STAMP,
        derived_from_state_id=None,
    )


def proposal(session_id: UUID, tool: str = "set_pipeline") -> CompositionProposalRecord:
    target = _state_response(draft(6))
    arguments: dict[str, object] = {"sources": target.sources, "nodes": target.nodes, "edges": [], "outputs": []}
    if tool == "upsert_node":
        assert target.nodes
        arguments = dict(target.nodes[0])
    return CompositionProposalRecord(
        id=UUID(int=7 if tool == "set_pipeline" else 9),
        session_id=session_id,
        tool_call_id=tool,
        user_message_id=None,
        composer_model_identifier=None,
        composer_model_version=None,
        composer_provider=None,
        composer_skill_hash=None,
        tool_arguments_hash=None,
        tool_name=tool,
        status="pending",
        summary="Change the merge",
        rationale="Process refunds first",
        affects=[],
        arguments_json=arguments,
        arguments_redacted_json=redact_tool_call_arguments(tool, arguments, telemetry=NoopRedactionTelemetry()),
        base_state_id=draft(5).id,
        committed_state_id=None,
        audit_event_id=None,
        created_at=STAMP,
        updated_at=STAMP,
    )


def wire_cases() -> dict[str, object]:
    before = draft(5)
    assistant = ChatMessageRecord(
        id=UUID(int=8), session_id=SESSION, role="assistant", content="Review", created_at=STAMP, writer_principal="compose_loop"
    )
    result = _message_with_state_response(
        assistant, (proposal(SESSION),), before, state_response=_state_response(before), live_validation=None
    )
    return {
        "current": _state_response(before).model_dump(mode="json"),
        "fresh": result.proposals[0].model_dump(mode="json"),
        "edit": json.loads(canonical_json(project_composition_proposal(proposal(SESSION, "upsert_node")).model_dump(mode="json"))),
        "result": json.loads(canonical_json(result.model_dump(mode="json"))),
        "partial_state": json.loads(canonical_json(_recovery_partial_state_response(draft(6)).model_dump(mode="json"))),
    }


if __name__ == "__main__":
    FIXTURE.write_text(json.dumps(wire_cases(), indent=2) + "\n")
