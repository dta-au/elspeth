"""Review identity survives each consumer, including the wire projection."""

import json

import pytest

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.enums import CreationModality
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web import interpretation_state as reviews
from elspeth.web.composer.interpretation_surfacing import _has_pending_prompt_template_requirement, _matching_requirement_draft
from elspeth.web.composer.invariants import InvariantError
from elspeth.web.composer.prompts import _project_component_options, project_server_owned_option_metadata
from elspeth.web.composer.state import SourceSpec
from elspeth.web.composer.tools._common import (
    _normalize_echoed_interpretation_requirements,
    _pending_interpretation_requirement,
    _server_staged_requirement_boundary,
)
from elspeth.web.composer.tools.blobs import (
    _count_pending_terms_stranded_by_query_file,
    _prompt_replacement,
    _written_options_for_prompt_replacement,
)
from elspeth.web.composer.tools.sources import _source_authoring_options
from elspeth.web.composer.yaml_importer import composition_state_from_runtime_yaml
from elspeth.web.interpretation_state import parse_interpretation_requirements
from elspeth.web.sessions import pending_interpretation as pending
from elspeth.web.sessions.protocol import InterpretationPlaceholderConsumedError


def _options():
    row = _pending_interpretation_requirement(requirement_id="r", kind=InterpretationKind.VAGUE_TERM, user_term="total", draft="sum")
    return json.loads(
        json.dumps(
            {
                "interpretation_requirements": [row],
                "prompt_template_parts": [{"kind": "interpretation_ref", "requirement_id": "r"}],
                "prompt_template": "sum",
            }
        )
    )


@pytest.mark.parametrize("missing", tuple(_options()["interpretation_requirements"][0]))
def test_missing_stored_review_field_refuses_that_component(missing: str) -> None:
    bad = _options()
    del bad["interpretation_requirements"][0][missing]
    with pytest.raises(ValueError):
        reviews.stored_decision_review_refs(SourceSpec("csv", "in", bad, "discard"), component_id="n")
    with pytest.raises((KeyError, ValueError, TypeError)):
        reviews._validated_review_index(bad)
    assert _project_component_options(bad)["interpretation_requirements"] == bad["interpretation_requirements"]
    with pytest.raises(InvariantError):
        _has_pending_prompt_template_requirement(bad, user_term="total")
    assert _matching_requirement_draft(bad, kind=InterpretationKind.VAGUE_TERM, user_term="total") is None
    with pytest.raises((KeyError, ValueError, TypeError)):
        _prompt_replacement(bad)
    with pytest.raises(InterpretationPlaceholderConsumedError):
        list(parse_interpretation_requirements(bad, refusal=InterpretationPlaceholderConsumedError) or ())
    with pytest.raises(InterpretationPlaceholderConsumedError):
        pending._patch_structured_interpretation_prompt(options=bad, affected_node_id="n", user_term="total", accepted_value="sum")
    good = _options()
    assert reviews.stored_decision_review_refs(SourceSpec("csv", "in", good, "discard"), component_id="other") == ()
    assert len(reviews._validated_review_index(good)) == 1
    assert _project_component_options(good)["interpretation_requirements"][0]["kind"] == "vague_term"
    assert _prompt_replacement(good).superseded_review_ids == ("r",)
    rows = list(parse_interpretation_requirements(good, refusal=InterpretationPlaceholderConsumedError) or ())
    assert pending._has_matching_vague_term_requirement(rows, user_term="total", require_pending=True)
    assert pending._matching_pending_requirement_index(rows, kind=InterpretationKind.VAGUE_TERM, user_term="total", context="test")[1] == 0
    assert pending._repended_file_prompt_requirements(rows, draft="new") == rows
    patched = pending._patch_structured_interpretation_prompt(
        options=good, affected_node_id="n", user_term="total", accepted_value="sum", event_id="e"
    )
    assert patched is not None
    assert _project_component_options(patched)["interpretation_requirements"][0]["historical_draft"] == "sum"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (7, 7),
        ([7, {"draft": "a"}], [7, {"draft": "a"}]),
        ([{"id": "x"}], [{"id": "x"}]),
        ([{"draft": "a", "status": "resolved", "event_id": "e"}], [{"historical_draft": "a", "status": "resolved"}]),
    ],
)
def test_unfinished_sink_options_are_plugin_data(value, expected) -> None:
    options = {"interpretation_requirements": value}
    sink = {"plugin": "unknown", "on_write_failure": "discard", "options": options}
    draft = composition_state_from_runtime_yaml(json.dumps({"sinks": {"out": sink}}))
    projected = project_server_owned_option_metadata(draft.to_dict())
    assert projected["outputs"][0]["options"]["interpretation_requirements"] == expected
    assert draft.to_dict()["outputs"][0]["options"] == options


@pytest.mark.parametrize("bad", [None, 42, "invalid", {"kind": "invalid"}, {"id": "incomplete"}])
def test_direct_projection_keeps_malformed_items_and_reduces_valid_neighbours(bad) -> None:
    good = _options()["interpretation_requirements"][0]
    state = {"nodes": [{"options": {"interpretation_requirements": [bad, good]}}, {"options": {"interpretation_requirements": bad}}]}
    nodes = project_server_owned_option_metadata(state)["nodes"]
    left, right = nodes[0]["options"]["interpretation_requirements"]
    assert left == bad
    assert right == {"id": "r", "kind": "vague_term", "user_term": "total", "draft": "sum", "status": "pending"}
    assert nodes[1]["options"]["interpretation_requirements"] == bad
    assert "accepted_value" in good


@pytest.mark.parametrize(
    "pipeline",
    [
        [],
        {"nodes": {}},
        {"nodes": [["id"]]},
        {"nodes": [{}]},
        {"nodes": [{"id": 7}]},
        {"source": []},
        {"sources": []},
        {"sources": {7: {}}},
        {"sources": {"main": []}},
        {"source": {"options": []}},
    ],
)
def test_invalid_proposal_component_cannot_hide_a_decision(pipeline) -> None:
    with pytest.raises(AuditIntegrityError):
        reviews.refuse_unregistered_stored_decision_pipeline(pipeline)


@pytest.mark.parametrize(
    "rows",
    [
        {},
        [["kind", "user_term"]],
        [{"kind": "vague_term"}],
        [{"kind": 7, "user_term": "total"}],
        [{"kind": "vague_term", "user_term": 7}],
        [{"kind": "vague_term", "user_term": " "}],
    ],
)
def test_proposal_review_requires_a_kind_and_a_term(rows) -> None:
    with pytest.raises(AuditIntegrityError) as caught:
        reviews.refuse_unregistered_stored_decision_pipeline({"source": {"options": {"interpretation_requirements": rows}}})
    assert isinstance(caught.value.__cause__, ValueError)
    assert str(caught.value.__cause__).startswith("Invalid stored interpretation requirement")


@pytest.mark.parametrize(("rows", "reason"), [({}, "must be a list"), ([[]], "must be mappings")])
def test_malformed_stored_reviews_stop_the_edit_at_the_boundary(rows, reason: str) -> None:
    stored = {"interpretation_requirements": rows}
    with pytest.raises(TypeError, match=reason):
        parse_interpretation_requirements(stored)
    with pytest.raises(AuditIntegrityError, match="Malformed stored review on node 'n'") as caught:
        _server_staged_requirement_boundary(_options(), stored_options=stored, node_id="n")
    assert caught.value.damaged_session_state


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ({"extra": None}, ValueError),
        ({"settled_by_opt_out": False}, ValueError),
        ({"kind": "source_data_contract", "status": "resolved", "accepted_value": "sum", "settled_by_opt_out": 1}, TypeError),
    ],
)
def test_review_fields_belong_to_their_record(fields, error) -> None:
    options = _options()
    options["interpretation_requirements"][0].update(fields)
    with pytest.raises(error):
        parse_interpretation_requirements(options)


def test_echo_needs_a_list_and_a_stored_draft() -> None:
    options = _options()
    invalid = {"interpretation_requirements": None}
    assert _normalize_echoed_interpretation_requirements(invalid, stored_options=options) == (invalid, False)
    options["interpretation_requirements"][0]["draft"] = None
    assert _normalize_echoed_interpretation_requirements(options, stored_options=options) == (options, False)


@pytest.mark.parametrize(
    ("change", "pending", "draft"),
    [
        ({}, True, "sum"),
        ({"kind": "vague_term"}, False, None),
        ({"status": "resolved", "accepted_value": "sum"}, False, None),
        ({"user_term": "other"}, False, None),
        ({"draft": ""}, True, None),
    ],
)
def test_prompt_draft_must_match_the_pending_review(change, pending: bool, draft: str | None) -> None:
    options = _options()
    kind = InterpretationKind.LLM_PROMPT_TEMPLATE
    options["interpretation_requirements"][0].update({"kind": kind.value, **change})
    assert _has_pending_prompt_template_requirement(options, user_term="total") is pending
    assert _matching_requirement_draft(options, kind=kind, user_term="total") == draft


@pytest.mark.parametrize(
    "change", [{"kind": "llm_prompt_template"}, {"status": "resolved", "accepted_value": "sum"}, {"user_term": "other"}]
)
def test_a_different_review_cannot_own_the_pending_slot(change) -> None:
    options = _options()
    options["interpretation_requirements"][0].update(change)
    rows = list(parse_interpretation_requirements(options) or ())
    assert not pending._has_matching_vague_term_requirement(rows, user_term="total", require_pending=True)
    assert pending._has_matching_vague_term_requirement(rows, user_term="total", require_pending=False) == ("status" in change)
    with pytest.raises(InterpretationPlaceholderConsumedError):
        pending._matching_pending_requirement_index(rows, kind=InterpretationKind.VAGUE_TERM, user_term="total", context="test")
    assert (
        pending._patch_structured_interpretation_prompt(options=options, affected_node_id="n", user_term="total", accepted_value="sum")
        is None
    )


def test_prompt_replacement_supersedes_only_the_term_and_preserves_other_rows_for_admission() -> None:
    options = _options()
    term = options["interpretation_requirements"][0]
    model = {**term, "id": "model", "kind": "llm_model_choice"}
    options["interpretation_requirements"].append(model)
    replacement = _prompt_replacement(options)
    assert replacement.superseded_review_ids == ("r",)
    assert replacement.base_options == {"prompt_template": "sum", "interpretation_requirements": (model,)}
    written = {"interpretation_requirements": [term, model, {}, 7]}
    assert _written_options_for_prompt_replacement(written, options) == ({"interpretation_requirements": [model, {}, 7]}, None)


@pytest.mark.parametrize(
    ("change", "stranded"),
    [({}, 1), ({"kind": "llm_prompt_template"}, 0), ({"status": "resolved", "accepted_value": "sum"}, 0)],
)
def test_query_file_counts_only_stranded_pending_terms(change, stranded: int) -> None:
    after = _options()
    after["interpretation_requirements"][0].update(change)
    after["queries"] = {"q": {"template": "other"}}
    assert _count_pending_terms_stranded_by_query_file(_options(), after) == stranded


def test_untyped_requirement_cannot_supply_a_slot() -> None:
    options = _options()
    options["interpretation_requirements"][0]["kind"] = "llm_prompt_template"
    assert reviews.vague_term_wiring_count(options, user_term="total") == 0
    del options["interpretation_requirements"][0]["kind"]
    assert reviews.vague_term_wiring_count(options, user_term="total") == 0


def test_no_reviews() -> None:
    assert reviews.stored_decision_review_refs(SourceSpec("csv", "in", {}, "discard"), component_id="n") == ()
    assert _project_component_options({}) == {}
    assert _prompt_replacement({}).superseded_review_ids == ()
    assert not _has_pending_prompt_template_requirement({}, user_term="total")
    assert list(parse_interpretation_requirements({}, refusal=InterpretationPlaceholderConsumedError) or ()) == []
    assert (
        pending._patch_structured_interpretation_prompt(options={}, affected_node_id="n", user_term="total", accepted_value="sum") is None
    )


@pytest.mark.parametrize("member", ["source", "sources", "nodes"])
def test_stored_proposal_needs_its_decision_identity(member: str) -> None:
    options = _options()
    row = options["interpretation_requirements"][0]
    del row["kind"]
    node = {"id": "n", "options": options}
    pipeline = {"nodes": [node], "sources": {"first": node}, "source": node}
    with pytest.raises(AuditIntegrityError):
        reviews.refuse_unregistered_stored_decision_pipeline({member: pipeline[member]})
    row["kind"] = "pipeline_decision"
    row["user_term"] = reviews.WEB_SCRAPE_HTTP_IDENTITY_USER_TERM
    reviews.refuse_unregistered_stored_decision_pipeline({member: pipeline[member]})
    reviews.refuse_unregistered_stored_decision_pipeline({"nodes": []})


@pytest.mark.parametrize("modality", list(CreationModality))
def test_authoring_metadata_checked_before_planning(modality: CreationModality) -> None:
    options = _source_authoring_options(modality, "a" * 64, created_by="assistant")
    if options:
        for change in ({"modality": "other"}, {"content_hash": "not a digest"}):
            bad = {"source_authoring": {**options["source_authoring"], **change}}
            with pytest.raises(ValueError):
                reviews.stored_decision_review_refs(SourceSpec("csv", "in", bad, "discard"), component_id="source")
    assert reviews.stored_decision_review_refs(SourceSpec("csv", "in", options, "discard"), component_id="source") == ()
