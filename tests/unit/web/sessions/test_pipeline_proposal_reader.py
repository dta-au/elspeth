"""What the reader of a stored pipeline proposal returns and what it refuses.

Every case seals the outer bindings of the row and its creation event again
after a change, so a refusal comes from the check that the case names.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.authority_hashing import composer_authority_hash
from elspeth.web.composer.pipeline_proposal import (
    AbsentBase,
    PipelineProposal,
    PresentBase,
    owned_composition_state_authority,
)
from elspeth.web.composer.state import CompositionState, EdgeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.sessions.proposal_decoder import (
    _PIPELINE_CREATED_SCHEMA,
    _pipeline_audit_payload_hash,
    _pipeline_private_arguments_hash,
    _pipeline_provenance_hash,
    _proposal_base_payload,
    _restore_authoritative_pipeline_proposal,
)
from elspeth.web.sessions.protocol import CompositionProposalRecord, ProposalEventRecord

_SESSION_ID = UUID("00000000-0000-4000-8000-000000000001")
_PROPOSAL_ID = UUID("00000000-0000-4000-8000-000000000002")
_EVENT_ID = UUID("00000000-0000-4000-8000-000000000003")
_STATE_ID = UUID("00000000-0000-4000-8000-00000000000a")
_ADMISSION_REFERENCE = "00000000-0000-4000-8000-000000000005"
_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_SKILL_HASH = "c" * 64
_PRESENT = PresentBase(state_id=_STATE_ID, composition_content_hash="b" * 64)
_PIPELINE: dict[str, Any] = {
    "source": {"plugin": "csv", "on_success": "rows", "options": {"columns": ["name", "score"]}},
    "nodes": [{"id": "clean", "plugin": "normalize", "options": {"rules": [{"column": "name"}]}}],
    "edges": [{"from": "rows", "to": "clean"}],
    "outputs": [{"sink_name": "clean", "plugin": "json", "options": {}}],
}


def _proposal(*, pipeline: dict[str, Any] | None = None, base: AbsentBase | PresentBase = _PRESENT) -> PipelineProposal:
    return PipelineProposal.create(
        pipeline=_PIPELINE if pipeline is None else pipeline,
        base=base,
        repair_count=1,
        skill_hash=_SKILL_HASH,
    )


def _stored(
    proposal: PipelineProposal, *, stored_pipeline: dict[str, Any] | None = None
) -> tuple[CompositionProposalRecord, ProposalEventRecord]:
    """The row and creation event of ``proposal``; ``stored_pipeline`` replaces its arguments under matching outer hashes."""
    arguments = deep_thaw(proposal.pipeline) if stored_pipeline is None else stored_pipeline
    arguments_hash = composer_authority_hash(arguments)
    row = CompositionProposalRecord(
        id=_PROPOSAL_ID,
        session_id=_SESSION_ID,
        tool_call_id="call_1",
        user_message_id=None,
        composer_model_identifier="planner-model",
        composer_model_version="planner-model-v1",
        composer_provider="provider",
        composer_skill_hash=proposal.skill_hash,
        tool_arguments_hash=arguments_hash,
        tool_name="set_pipeline",
        status="pending",
        summary="Replace the pipeline.",
        rationale="Requested by the user.",
        affects=("graph",),
        arguments_json=arguments,
        arguments_redacted_json={},
        base_state_id=proposal.base.state_id if type(proposal.base) is PresentBase else None,
        committed_state_id=None,
        audit_event_id=_EVENT_ID,
        created_at=_NOW,
        updated_at=_NOW,
    )
    event = ProposalEventRecord(
        id=_EVENT_ID,
        session_id=_SESSION_ID,
        proposal_id=_PROPOSAL_ID,
        event_type="proposal.created",
        actor="system:test",
        payload={
            "schema": _PIPELINE_CREATED_SCHEMA,
            "tool_call_id": "call_1",
            "tool_name": "set_pipeline",
            "status": "pending",
            "draft_hash": proposal.draft_hash,
            "base": _proposal_base_payload(proposal.base),
            "repair_count": proposal.repair_count,
            "skill_hash": proposal.skill_hash,
            "custody_result": "not_required",
            "private_arguments_hash": _pipeline_private_arguments_hash(arguments),
            "provenance_hash": _pipeline_provenance_hash(
                user_message_id=None,
                composer_model_identifier="planner-model",
                composer_model_version="planner-model-v1",
                composer_provider="provider",
                composer_skill_hash=proposal.skill_hash,
                tool_arguments_hash=arguments_hash,
            ),
            "audit_payload_hash": _pipeline_audit_payload_hash(
                summary="Replace the pipeline.",
                rationale="Requested by the user.",
                affects=("graph",),
                arguments_redacted_json={},
            ),
            "composer_operation": None,
            "admission_reference": _ADMISSION_REFERENCE,
            "candidate_evidence_id": None,
        },
        created_at=_NOW,
    )
    return row, event


def _read(row: CompositionProposalRecord, event: ProposalEventRecord) -> PipelineProposal:
    return _restore_authoritative_pipeline_proposal(row=row, creation_event=event).proposal


def _refuses(message: str, change: Callable[[dict[str, Any]], None], *, base: AbsentBase | PresentBase = _PRESENT) -> None:
    """The unchanged event must be read, and the changed one refused with ``message``."""
    row, event = _stored(_proposal(base=base))
    _read(row, event)
    payload = deep_thaw(event.payload)
    change(payload)
    with pytest.raises(AuditIntegrityError, match=message):
        _read(row, replace(event, payload=payload))


def _nested(depth: int) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for _ in range(depth):
        value = {"child": value}
    return value


def _owned_state() -> dict[str, Any]:
    return deep_thaw(
        owned_composition_state_authority(
            CompositionState(
                sources={"source": SourceSpec("csv", "out", {}, "discard")},
                nodes=(),
                edges=(EdgeSpec("e1", "source", "out", "on_success", None),),
                outputs=(OutputSpec("out", "json", {}, "discard"),),
                metadata=PipelineMetadata("Proposed", ""),
                version=1,
            )
        )
    )


@pytest.mark.parametrize("base", [AbsentBase(), _PRESENT], ids=["absent", "present"])
@pytest.mark.parametrize(
    "pipeline",
    [
        pytest.param(_PIPELINE, id="arguments"),
        pytest.param(_owned_state(), id="owned-state"),
        pytest.param(_nested(63), id="just-below-depth"),
        pytest.param({"values": [None] * 9_984}, id="just-below-nodes"),
        pytest.param({"values": ["x" * 65_400] * 16}, id="just-below-bytes"),
    ],
)
def test_reader_returns_the_proposal_that_was_stored(pipeline: dict[str, Any], base: AbsentBase | PresentBase) -> None:
    proposal = _proposal(pipeline=pipeline, base=base)

    assert _read(*_stored(proposal)) == proposal


@pytest.mark.parametrize(
    "pipeline",
    [
        pytest.param(_nested(65), id="depth"),
        pytest.param({"values": [None] * 10_000}, id="nodes"),
        pytest.param({"values": ["x" * 61_700] * 17}, id="bytes"),
    ],
)
def test_reader_refuses_a_stored_pipeline_over_the_size_limits(pipeline: dict[str, Any]) -> None:
    with pytest.raises(AuditIntegrityError, match="pipeline"):
        _read(*_stored(_proposal(), stored_pipeline=pipeline))


@pytest.mark.parametrize("draft_hash", [None, "", 42])
def test_reader_refuses_a_draft_hash_that_is_not_a_hash(draft_hash: object) -> None:
    _refuses(
        "draft_hash must be exactly 64 lowercase hexadecimal characters",
        lambda payload: payload.update(draft_hash=draft_hash),
    )


@pytest.mark.parametrize(
    "draft_hash",
    ["0" * 64, _proposal(pipeline={"value": "other"}).draft_hash],
    ids=["unknown", "of-another-pipeline"],
)
def test_reader_refuses_a_draft_hash_of_something_else(draft_hash: str) -> None:
    _refuses("PipelineProposal draft_hash mismatch", lambda payload: payload.update(draft_hash=draft_hash))


@pytest.mark.parametrize("field", ["draft_hash", "base", "repair_count", "skill_hash"])
def test_reader_refuses_a_creation_event_without_a_proposal_field(field: str) -> None:
    def remove(payload: dict[str, Any]) -> None:
        del payload[field]

    _refuses("creation event fields are malformed", remove)


def test_reader_refuses_a_creation_event_with_an_unknown_field() -> None:
    _refuses(
        "creation event fields are malformed",
        lambda payload: payload.update(rationale="model-authored text must not enter the envelope"),
    )


def test_absent_and_present_bases_are_stored_under_unambiguous_tags() -> None:
    assert _proposal_base_payload(AbsentBase()) == {"kind": "absent"}
    assert _proposal_base_payload(_PRESENT) == {
        "kind": "present",
        "state_id": str(_STATE_ID),
        "composition_content_hash": "b" * 64,
    }


@pytest.mark.parametrize("base", [AbsentBase(), _PRESENT], ids=["absent", "present"])
def test_reader_requires_the_exact_fields_of_each_base(base: AbsentBase | PresentBase) -> None:
    fields = _proposal_base_payload(base)

    _refuses("base metadata is malformed", lambda payload: payload["base"].update(extra="unknown"), base=base)
    for field in fields:
        incomplete = {key: value for key, value in fields.items() if key != field}

        def shorten(payload: dict[str, Any], incomplete: dict[str, str] = incomplete) -> None:
            payload["base"] = incomplete

        _refuses("base metadata is malformed", shorten, base=base)


@pytest.mark.parametrize("stored_base", [{"kind": "wildcard"}, None, "absent"], ids=["unknown-kind", "null", "text"])
def test_reader_refuses_a_base_that_is_neither_absent_nor_present(stored_base: object) -> None:
    _refuses("base metadata is malformed", lambda payload: payload.update(base=stored_base))


@pytest.mark.parametrize(
    ("state_id", "message"),
    [
        (7, "base state id is malformed"),
        ("not-a-uuid", "base state id is malformed"),
        (str(_STATE_ID).upper(), "base state id is not canonical"),
    ],
    ids=["number", "not-a-uuid", "upper-case"],
)
def test_reader_refuses_a_base_state_id_that_is_not_canonical(state_id: object, message: str) -> None:
    _refuses(message, lambda payload: payload["base"].update(state_id=state_id))
