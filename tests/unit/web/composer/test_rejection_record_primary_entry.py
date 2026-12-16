"""A rejection-led failure is recorded as the refusal that failed the call.

``build_rejection_records`` derives the ``error_code`` / ``message`` columns of
``composition_rejection_events`` (served to operators by the audit-grade
messages view). A refusal built by ``_failure_result`` leads
``validation.errors`` with a ``rejected_mutation`` entry carrying the caller's
code, which is often ``None``, followed by the unchanged draft's own validation
errors, which usually carry codes. The record must describe the leading
refusal exactly as its producer stamped it, coded or not, and never a
standing-graph error that happens to carry a code.

The rule covers failures that lead with a ``rejected_mutation`` entry. A
failed result without one keeps the earlier rule (first coded entry), pinned
here as it stands; a producer that refuses without a leading refusal entry
must add one for its cause to be recorded.

The cases drive the real producers (``_failure_result``, the merged component
rejection, and the dispatcher's unknown-tool refusal through request-scoped
revalidation) rather than hand-built entries, so the producer shape the reader
depends on is pinned alongside the reader.
"""

from __future__ import annotations

from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer._compose_loop_carriers import _AdmittedToolCall, _AdmittedToolFunction, _ToolOutcome
from elspeth.web.composer.state import CompositionState, PipelineMetadata, ValidationEntry, ValidationSummary
from elspeth.web.composer.tools._common import ToolResult, _failure_result, _merged_component_rejection_result
from elspeth.web.composer.tools._dispatch import execute_tool
from elspeth.web.composer.turn_audit import build_rejection_records
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.sessions._persist_payload import RejectionRecord

MISSING_BLOB_REFUSAL = "Blob '00000000-0000-4000-8000-000000000000' not found."


def _empty_state() -> CompositionState:
    return CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)


def _outcome(tool_name: str, response: ToolResult) -> _ToolOutcome:
    return _ToolOutcome(
        call=_AdmittedToolCall(id="call_1", function=_AdmittedToolFunction(name=tool_name, arguments="{}")),
        response=response,
        error_class=None,
        error_category=None,
        error_message=None,
        pre_version=1,
        post_version=1,
    )


def _only_record(tool_name: str, response: ToolResult) -> RejectionRecord:
    (record,) = build_rejection_records((_outcome(tool_name, response),))
    return record


def test_uncoded_refusal_on_a_draft_with_coded_standing_errors_is_recorded_verbatim() -> None:
    result = _failure_result(_empty_state(), MISSING_BLOB_REFUSAL)
    errors = result.validation.errors
    # Instrument controls: the producer shape this case rests on.
    assert errors[0].component == "rejected_mutation"
    assert errors[0].error_code is None
    assert any(entry.error_code for entry in errors[1:]), "control: the empty draft must carry a coded standing error"

    record = _only_record("inspect_source", result)

    assert record.message == MISSING_BLOB_REFUSAL
    assert record.error_code == errors[0].error_code
    assert record.error_code is None


def test_coded_refusal_keeps_its_own_code_and_message() -> None:
    result = _failure_result(_empty_state(), "Node 'x' not found.", error_code="node_not_found")

    record = _only_record("upsert_node", result)

    assert record.error_code == "node_not_found"
    assert record.message == "Node 'x' not found."


def test_merged_component_rejection_records_its_leading_component() -> None:
    first = _failure_result(_empty_state(), "Component one was refused.", with_state_validation=False)
    second = _failure_result(
        _empty_state(),
        "Component two was refused.",
        error_code="node_not_found",
        with_state_validation=False,
    )
    merged = _merged_component_rejection_result((first, second), components_withheld=0)
    # Control: a later rejection entry carries a code the leading one lacks.
    assert [entry.error_code for entry in merged.validation.errors] == [None, "node_not_found"]

    record = _only_record("set_pipeline", merged)

    assert record.message == "Component one was refused."
    assert record.error_code is None


def test_dispatched_unknown_tool_refusal_survives_revalidation_and_is_recorded() -> None:
    # The real dispatcher normalizes the refusal through the request's policy
    # view, which revalidates the draft and re-collects refusal entries ahead of
    # the fresh standing errors. The record must still name the refusal.
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    result = execute_tool(
        "no_such_tool",
        {},
        _empty_state(),
        PolicyCatalogView.for_trained_operator(catalog, snapshot),
        plugin_snapshot=snapshot,
    )
    errors = result.validation.errors
    # Controls: a revalidated result whose uncoded refusal leads coded standing errors.
    assert result.success is False
    assert result._validation_snapshot_hash == snapshot.snapshot_hash
    assert errors[0].component == "rejected_mutation" and errors[0].error_code is None
    assert any(entry.error_code for entry in errors[1:])

    record = _only_record("no_such_tool", result)

    assert record.message == "Unknown tool: no_such_tool"
    assert record.error_code is None


def test_failure_without_a_rejection_entry_keeps_the_first_coded_entry() -> None:
    # A failed result whose errors hold no rejected_mutation entry keeps the
    # earlier rule: the first coded entry, else the first entry.
    response = ToolResult(
        success=False,
        updated_state=_empty_state(),
        validation=ValidationSummary(
            is_valid=False,
            errors=(
                ValidationEntry(component="transform:a", message="uncoded finding", severity="high"),
                ValidationEntry(
                    component="transform:b",
                    message="coded finding",
                    severity="high",
                    error_code="vague_term_unwired",
                ),
            ),
        ),
        affected_nodes=(),
    )

    record = _only_record("set_pipeline", response)

    assert record.error_code == "vague_term_unwired"
    assert record.message == "coded finding"


def test_failure_with_no_errors_records_an_empty_reason() -> None:
    response = ToolResult(
        success=False,
        updated_state=_empty_state(),
        validation=ValidationSummary(is_valid=False, errors=()),
        affected_nodes=(),
    )

    record = _only_record("set_pipeline", response)

    assert record.error_code is None
    assert record.message == ""
