"""A decision that stood on a step stays owed until the user decides on what stands there now."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

import pytest

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.prompts import project_server_owned_option_metadata
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.state import CompositionRestoreError, CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.yaml_generator import generate_public_composition_dict
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.interpretation_state import (
    GATE_CONDITION_AUTHORED_USER_TERM,
    INTERPRETATION_REQUIREMENTS_KEY,
    NO_LLM_TEXT_DRAFT,
    PROMPT_SHIELD_USER_TERM,
    WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
    DecisionValuesMissingError,
    InterpretationReviewPending,
    interpretation_sites,
    materialize_state_for_execution,
    metadata_after_decision,
    owed_decisions_after_choice,
    pipeline_decision_artifact_hash,
    pipeline_decision_facts,
    reconcile_authoritative_reviews,
    validate_pipeline_decision_node_semantics,
)
from tests.unit.web.composer.test_tools import execute_tool

GATE: dict[str, Any] = {
    "id": "g",
    "node_type": "gate",
    "input": "rows",
    "condition": "row['score'] >= 80",
    "routes": {"true": "main", "false": "discard"},
    "on_error": "discard",
}
LOWER = "row['score'] >= 50"
TURNED = {"true": "discard", "false": "main"}
IDENTITY = {"abuse_contact": "ops@example.org", "scraping_reason": "Synthetic test page", "allowed_hosts": "public_only"}
OTHER_IDENTITY = {**IDENTITY, "abuse_contact": "other@example.net", "scraping_reason": "Another reason"}
SCRAPE: dict[str, Any] = {
    "id": "scrape",
    "node_type": "transform",
    "plugin": "web_scrape",
    "input": "rows",
    "on_success": "main",
    "on_error": "discard",
}

Write = tuple[str, dict[str, Any]]


def _node(node_id: str, plugin: str | None, options: Mapping[str, Any], *, input_name: str = "rows", output: str = "main") -> NodeSpec:
    return NodeSpec(
        id=node_id,
        node_type="transform",
        plugin=plugin,
        input=input_name,
        on_success=output,
        on_error="discard",
        options=options,
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )


def _gate(node_id: str = "g", input_name: str = "rows") -> NodeSpec:
    return replace(
        _node(node_id, None, {}, input_name=input_name),
        node_type="gate",
        on_success=None,
        condition=GATE["condition"],
        routes=dict(GATE["routes"]),
    )


def _state(*nodes: NodeSpec) -> CompositionState:
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="rows",
            options={"path": "rows.csv", "schema": {"mode": "observed"}},
            on_validation_failure="discard",
        ),
        nodes=nodes,
        edges=(),
        outputs=(
            OutputSpec(
                name="main",
                plugin="json",
                options={"path": "out.jsonl", "schema": {"mode": "observed"}, "mode": "write", "collision_policy": "auto_increment"},
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(name="decided"),
        version=3,
    )


def _decided(state: CompositionState, node_id: str, user_term: str, *, accepted: bool) -> CompositionState:
    """The step carries the decision, open or accepted for the values that stand on it."""
    node = next(node for node in state.nodes if node.id == node_id)
    row = {
        "id": f"{user_term}:{node_id}",
        "kind": InterpretationKind.PIPELINE_DECISION.value,
        "user_term": user_term,
        "status": "resolved" if accepted else "pending",
        "draft": "The model's words.",
        "event_id": "event-1" if accepted else None,
        "accepted_value": "The model's words." if accepted else None,
        "accepted_artifact_hash": pipeline_decision_artifact_hash(node, state, user_term=user_term) if accepted else None,
        "resolved_prompt_template_hash": None,
    }
    return state.with_node(replace(node, options={**deep_thaw(node.options), INTERPRETATION_REQUIREMENTS_KEY: [row]}))


def _apply(state: CompositionState, write: Write) -> CompositionState:
    name, arguments = write
    result = execute_tool(name, arguments, state, create_catalog_service())
    assert result.success, result.to_dict()["validation"]["errors"]
    return result.updated_state


def _rows(state: CompositionState, node_id: str) -> list[dict[str, Any]]:
    options = deep_thaw(next(node for node in state.nodes if node.id == node_id).options)
    return options[INTERPRETATION_REQUIREMENTS_KEY] if INTERPRETATION_REQUIREMENTS_KEY in options else []


def _noted(state: CompositionState) -> dict[str, list[str]]:
    """The note as the stored draft holds it."""
    metadata = state.to_dict()["metadata"]
    return dict(metadata["owed_decisions"]) if "owed_decisions" in metadata else {}


def _owed(state: CompositionState) -> set[tuple[str, str]]:
    """The open decisions; the prompt and model reviews of an LLM step are not the matter here."""
    return {
        (site.component_id, site.user_term) for site in interpretation_sites(state) if site.kind is InterpretationKind.PIPELINE_DECISION
    }


def _whole_pipeline(*nodes: dict[str, Any]) -> Write:
    state = _state()
    source = state.sources["source"]
    output = state.outputs[0]
    return (
        "set_pipeline",
        {
            "sources": {
                "source": {
                    "plugin": source.plugin,
                    "on_success": source.on_success,
                    "options": deep_thaw(source.options),
                    "on_validation_failure": source.on_validation_failure,
                }
            },
            "nodes": list(nodes),
            "edges": [],
            "outputs": [
                {
                    "sink_name": output.name,
                    "plugin": output.plugin,
                    "options": deep_thaw(output.options),
                    "on_write_failure": output.on_write_failure,
                }
            ],
            "metadata": {"name": "decided", "description": ""},
        },
    )


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "open"])
@pytest.mark.parametrize(
    "write",
    [
        pytest.param(("upsert_node", {**GATE, "condition": LOWER}), id="upsert_condition"),
        pytest.param(("upsert_node", {**GATE, "routes": TURNED}), id="upsert_routes"),
        pytest.param(("upsert_node", {**GATE, "on_error": "main"}), id="upsert_on_error"),
        pytest.param(_whole_pipeline({**GATE, "on_error": "main"}), id="set_pipeline_on_error"),
        pytest.param(
            ("upsert_node", {**GATE, "condition": LOWER, "options": {INTERPRETATION_REQUIREMENTS_KEY: []}}), id="upsert_empty_rows"
        ),
        pytest.param(_whole_pipeline({**GATE, "condition": LOWER}), id="set_pipeline_condition"),
    ],
)
def test_changed_gate_written_without_its_row_owes_the_decision(accepted: bool, write: Write) -> None:
    before = _decided(_state(_gate()), "g", GATE_CONDITION_AUTHORED_USER_TERM, accepted=accepted)

    after = _apply(before, write)

    assert _owed(after) == {("g", GATE_CONDITION_AUTHORED_USER_TERM)}
    assert type(materialize_state_for_execution(after)) is InterpretationReviewPending


def test_row_taken_over_for_a_changed_gate_holds_no_text_of_the_llm() -> None:
    before = _decided(_state(_gate()), "g", GATE_CONDITION_AUTHORED_USER_TERM, accepted=True)

    after = _apply(before, ("upsert_node", {**GATE, "condition": LOWER, "routes": TURNED}))

    [row] = _rows(after, "g")
    assert (row["status"], row["draft"]) == ("pending", NO_LLM_TEXT_DRAFT)


@pytest.mark.parametrize(
    "write",
    [
        pytest.param(("upsert_node", {**GATE, "description": "Check the score."}), id="upsert_node"),
        pytest.param(("patch_node_options", {"node_id": "g", "patch": {INTERPRETATION_REQUIREMENTS_KEY: []}}), id="patch_node_options"),
        pytest.param(("upsert_node", GATE), id="same_on_error"),
        pytest.param(_whole_pipeline(GATE), id="set_pipeline"),
    ],
)
@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "open"])
def test_unchanged_gate_written_without_its_row_keeps_the_row(accepted: bool, write: Write) -> None:
    before = _decided(_state(_gate()), "g", GATE_CONDITION_AUTHORED_USER_TERM, accepted=accepted)

    after = _apply(before, write)

    assert _rows(after, "g") == _rows(before, "g")


def _scrape_options(http: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "schema": {"mode": "fixed", "fields": ["url: str"]},
        "url_field": "url",
        "content_field": "content",
        "fingerprint_field": "fingerprint",
        "format": "markdown",
        "http": dict(http),
    }


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "open"])
def test_changed_request_identity_written_without_its_row_owes_the_decision(accepted: bool) -> None:
    before = _decided(
        _state(_node("scrape", "web_scrape", _scrape_options(IDENTITY))), "scrape", WEB_SCRAPE_HTTP_IDENTITY_USER_TERM, accepted=accepted
    )

    after = _apply(before, ("upsert_node", {**SCRAPE, "options": _scrape_options(OTHER_IDENTITY)}))

    assert _owed(after) == {("scrape", WEB_SCRAPE_HTTP_IDENTITY_USER_TERM)}
    [row] = _rows(after, "scrape")
    assert (row["status"], row["draft"]) == ("pending", NO_LLM_TEXT_DRAFT)


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "open"])
def test_unchanged_request_identity_written_without_its_row_keeps_the_row(accepted: bool) -> None:
    before = _decided(
        _state(_node("scrape", "web_scrape", _scrape_options(IDENTITY))), "scrape", WEB_SCRAPE_HTTP_IDENTITY_USER_TERM, accepted=accepted
    )

    after = _apply(before, ("upsert_node", {**SCRAPE, "options": _scrape_options(IDENTITY)}))

    assert _rows(after, "scrape") == _rows(before, "scrape")


def _unshielded(*, upstream: str) -> CompositionState:
    """An LLM step that reads scraped text, straight or through one more step."""
    scrape = _node("scrape", "web_scrape", _scrape_options(IDENTITY), output="scraped")
    middle = _node("middle", "passthrough", {"schema": {"mode": "observed"}}, input_name="scraped", output="passed")
    model = _node("model", "llm", {"prompt_template": "Summarise {{ row.content }}", "schema": {"mode": "observed"}}, input_name=upstream)
    return _state(scrape, middle, model)


def _without_rows(state: CompositionState, node_id: str) -> CompositionState:
    node = next(node for node in state.nodes if node.id == node_id)
    options = {key: value for key, value in deep_thaw(node.options).items() if key != INTERPRETATION_REQUIREMENTS_KEY}
    return state.with_node(replace(node, options=options))


def _shield_rows(state: CompositionState) -> list[dict[str, Any]]:
    return [row for row in _rows(state, "model") if row["user_term"] == PROMPT_SHIELD_USER_TERM]


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "open"])
def test_shield_decision_left_out_on_the_same_path_keeps_the_row(accepted: bool) -> None:
    before = _decided(_unshielded(upstream="scraped"), "model", PROMPT_SHIELD_USER_TERM, accepted=accepted)

    after = reconcile_authoritative_reviews(before, _without_rows(before, "model"), turn_start=None)

    assert _shield_rows(after) == _shield_rows(before)


def test_shield_decision_left_out_on_another_path_is_owed_again() -> None:
    before = _decided(_unshielded(upstream="scraped"), "model", PROMPT_SHIELD_USER_TERM, accepted=True)

    after = reconcile_authoritative_reviews(before, _unshielded(upstream="passed"), turn_start=None)

    [row] = _shield_rows(after)
    assert (row["status"], row["draft"]) == ("pending", NO_LLM_TEXT_DRAFT)


@pytest.mark.parametrize(
    "write",
    [
        pytest.param(("remove_node", {"id": "g"}), id="step_removed"),
        pytest.param(
            (
                "upsert_node",
                {
                    "id": "g",
                    "node_type": "transform",
                    "plugin": "passthrough",
                    "input": "rows",
                    "on_success": "main",
                    "on_error": "discard",
                    "options": {"schema": {"mode": "observed"}},
                },
            ),
            id="another_kind_of_step",
        ),
    ],
)
def test_row_goes_with_its_step_and_the_draft_notes_the_decision(write: Write) -> None:
    before = _decided(_state(_gate()), "g", GATE_CONDITION_AUTHORED_USER_TERM, accepted=True)

    after = _apply(before, write)

    assert _owed(after) == set()
    assert _noted(after) == {GATE_CONDITION_AUTHORED_USER_TERM: []}


def test_gate_without_a_decision_may_change_beside_a_decided_gate() -> None:
    second = replace(_gate("h", "kept"), routes={"true": "main", "false": "discard"})
    first = replace(_gate(), routes={"true": "kept", "false": "discard"})
    before = _decided(_state(first, second), "g", GATE_CONDITION_AUTHORED_USER_TERM, accepted=True)

    after = _apply(before, ("upsert_node", {**GATE, "id": "h", "input": "kept", "condition": LOWER}))

    assert _rows(after, "g") == _rows(before, "g")
    assert _owed(after) == set()


def _facts(state: CompositionState, node_id: str, user_term: str) -> list[tuple[str, str | None, str]]:
    node = next(node for node in state.nodes if node.id == node_id)
    return [(fact.name, fact.label, fact.value) for fact in pipeline_decision_facts(node, state, user_term=user_term)]


@pytest.mark.parametrize("choice", ["main", "discard"])
def test_facts_of_a_gate_are_its_condition_every_route_and_the_place_of_failed_rows(choice: str) -> None:
    assert _facts(_state(replace(_gate(), on_error=choice)), "g", GATE_CONDITION_AUTHORED_USER_TERM) == [
        ("condition", None, GATE["condition"]),
        ("route", "false", "discard"),
        ("route", "true", "main"),
        ("on_error", None, choice),
    ]


def test_facts_of_a_request_identity_are_what_is_sent_and_where() -> None:
    state = _state(_node("scrape", "web_scrape", _scrape_options({**IDENTITY, "allowed_hosts": ["a.example", "b.example"]})))

    assert _facts(state, "scrape", WEB_SCRAPE_HTTP_IDENTITY_USER_TERM) == [
        ("abuse_contact", None, IDENTITY["abuse_contact"]),
        ("scraping_reason", None, IDENTITY["scraping_reason"]),
        ("allowed_hosts", None, "a.example"),
        ("allowed_hosts", None, "b.example"),
        ("request", "address_field", "url"),
        ("request", "method", "GET"),
    ]


def test_a_changed_request_is_shown_line_by_line_without_header_values() -> None:
    options = {
        **_scrape_options({**IDENTITY, "allowed_origins": ["https://b.example", "https://a.example"]}),
        "method": "POST",
        "request_form_field": "payload",
        "query": {"region": "au"},
        "query_fields": {"q": "words"},
        "headers": {"Accept-Language": "header-value-stays-out"},
        "header_fields": {"User-Agent": "agent"},
        "pagination": {"mode": "next_link_css", "max_pages": 6},
    }
    state = _state(_node("scrape", "web_scrape", options))

    facts = _facts(state, "scrape", WEB_SCRAPE_HTTP_IDENTITY_USER_TERM)

    assert [(label, value) for name, label, value in facts if name == "request"] == [
        ("address_field", "url"),
        ("allowed_origins", "https://a.example"),
        ("allowed_origins", "https://b.example"),
        ("method", "POST"),
        ("body_fields", "request_form_field: payload"),
        ("query", "region: au"),
        ("query_fields", "q: words"),
        ("header_names", "Accept-Language"),
        ("header_fields", "User-Agent: agent"),
        ("pagination", "max_pages: 6"),
        ("pagination", 'mode: "next_link_css"'),
    ]
    assert "header-value-stays-out" not in repr(facts)


def test_facts_of_a_shield_decision_are_the_llm_step_and_the_steps_before_it() -> None:
    assert _facts(_unshielded(upstream="passed"), "model", PROMPT_SHIELD_USER_TERM) == [
        ("llm_step", None, "model"),
        ("shield_risk", None, "Whoever writes the text could steer the model toward a decision that benefits them."),
        ("step_before", "passthrough", "middle"),
        ("step_before", "web_scrape", "scrape"),
    ]


@pytest.mark.parametrize(
    ("node", "user_term", "missing"),
    [
        pytest.param(replace(_gate(), condition=None), GATE_CONDITION_AUTHORED_USER_TERM, "condition", id="no_condition"),
        pytest.param(replace(_gate(), condition=" "), GATE_CONDITION_AUTHORED_USER_TERM, "condition", id="blank_condition"),
        pytest.param(replace(_gate(), routes=None), GATE_CONDITION_AUTHORED_USER_TERM, "routes for its rows", id="no_routes"),
        pytest.param(replace(_gate(), routes={}), GATE_CONDITION_AUTHORED_USER_TERM, "routes for its rows", id="empty_routes"),
        *(
            pytest.param(
                replace(_gate(), on_error=choice),
                GATE_CONDITION_AUTHORED_USER_TERM,
                "place for the rows it cannot route (on_error)",
                id=f"on_error_{choice!r}",
            )
            for choice in (None, " ")
        ),
        pytest.param(
            _node("g", "web_scrape", {"http": {"scraping_reason": "Synthetic test page"}}),
            WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
            "contact address and reason for its web requests",
            id="no_contact",
        ),
        pytest.param(
            _node("g", "web_scrape", {"http": {**IDENTITY, "allowed_hosts": []}}),
            WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
            "allowed hosts for its web requests",
            id="empty_hosts",
        ),
        pytest.param(
            _node("g", "web_scrape", {"http": {**IDENTITY, "allowed_hosts": 7}}),
            WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
            "allowed hosts for its web requests",
            id="unreadable_hosts",
        ),
        pytest.param(
            _node("g", "web_scrape", {"http": {**IDENTITY, "allowed_hosts": ["a.example", 17]}}),
            WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
            "allowed hosts for its web requests",
            id="unreadable_host_entry",
        ),
    ],
)
def test_facts_that_the_step_does_not_state_are_named(node: NodeSpec, user_term: str, missing: str) -> None:
    with pytest.raises(DecisionValuesMissingError) as refused:
        _facts(_state(node), "g", user_term)

    assert (refused.value.component_id, refused.value.missing) == ("g", missing)


def _pair(*, decided: str) -> CompositionState:
    """Two gates in a row; one of them carries an accepted decision."""
    first = replace(_gate(), routes={"true": "kept", "false": "discard"})
    return _decided(_state(first, _gate("h", "kept")), decided, GATE_CONDITION_AUTHORED_USER_TERM, accepted=True)


FIRST = {**GATE, "routes": {"true": "kept", "false": "discard"}}
SECOND = {**GATE, "id": "h", "input": "kept"}


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "open"])
def test_renamed_gate_owes_the_decision(accepted: bool) -> None:
    before = _decided(_state(_gate()), "g", GATE_CONDITION_AUTHORED_USER_TERM, accepted=accepted)

    after = _apply(before, _whole_pipeline({**GATE, "id": "score_check"}))

    assert _owed(after) == {("score_check", GATE_CONDITION_AUTHORED_USER_TERM)}


def test_every_new_gate_owes_the_decision_when_a_decided_gate_is_gone() -> None:
    before = _decided(_state(_gate()), "g", GATE_CONDITION_AUTHORED_USER_TERM, accepted=True)

    after = _apply(before, _whole_pipeline({**FIRST, "id": "one"}, {**SECOND, "id": "two", "condition": LOWER}))

    assert _owed(after) == {("one", GATE_CONDITION_AUTHORED_USER_TERM), ("two", GATE_CONDITION_AUTHORED_USER_TERM)}


def test_gate_that_changes_in_the_write_that_drops_a_decided_gate_owes_the_decision() -> None:
    after = _apply(_pair(decided="g"), _whole_pipeline({**SECOND, "input": "rows", "condition": LOWER}))

    assert _owed(after) == {("h", GATE_CONDITION_AUTHORED_USER_TERM)}


def test_unchanged_gate_is_not_asked_when_a_decided_gate_is_gone() -> None:
    after = _apply(_pair(decided="g"), _whole_pipeline({**SECOND, "input": "rows"}))

    assert _owed(after) == set()


def test_row_on_a_step_it_is_not_about_binds_no_gate() -> None:
    """A gate decision that stands on a transform is nobody's decision, so losing it asks nothing."""
    gate, step = _gate("h", "kept"), _node("t", "passthrough", {"schema": {"mode": "observed"}}, output="kept")
    row = _rows(_decided(_state(_gate()), "g", GATE_CONDITION_AUTHORED_USER_TERM, accepted=False), "g")
    before = _state(replace(step, options={**step.options, INTERPRETATION_REQUIREMENTS_KEY: row}), gate)

    after = reconcile_authoritative_reviews(before, _state(replace(gate, input="rows", condition=LOWER)), turn_start=None)

    assert _owed(after) == set()


def test_row_of_another_kind_does_not_answer_the_decision() -> None:
    before = _decided(_state(_gate()), "g", GATE_CONDITION_AUTHORED_USER_TERM, accepted=True)
    other = {**_rows(before, "g")[0], "id": "other", "kind": InterpretationKind.VAGUE_TERM.value, "status": "pending"}
    other |= {"event_id": None, "accepted_value": None, "accepted_artifact_hash": None}
    changed = replace(_gate(), condition=LOWER, options={INTERPRETATION_REQUIREMENTS_KEY: [other]})

    after = reconcile_authoritative_reviews(before, _state(changed), turn_start=None)

    assert GATE_CONDITION_AUTHORED_USER_TERM in {row["user_term"] for row in _rows(after, "g") if row["kind"] == "pipeline_decision"}


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "open"])
def test_gate_removed_and_added_again_since_the_turn_began_owes_the_decision(accepted: bool) -> None:
    start = _decided(_state(_gate()), "g", GATE_CONDITION_AUTHORED_USER_TERM, accepted=accepted)

    after = reconcile_authoritative_reviews(_state(), _state(replace(_gate(), condition=LOWER)), turn_start=start)

    assert _owed(after) == {("g", GATE_CONDITION_AUTHORED_USER_TERM)}


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "open"])
def test_equal_gate_removed_and_added_again_since_the_turn_began_keeps_the_row(accepted: bool) -> None:
    start = _decided(_state(_gate()), "g", GATE_CONDITION_AUTHORED_USER_TERM, accepted=accepted)

    after = reconcile_authoritative_reviews(_state(), _state(_gate()), turn_start=start)

    assert _rows(after, "g") == _rows(start, "g")


def test_gate_changed_before_the_decided_gate_goes_owes_the_decision_within_one_turn() -> None:
    """First the condition moves into another gate, then the decided gate goes: two writes, one turn."""
    start = _pair(decided="g")
    moved = reconcile_authoritative_reviews(start, start.with_node(replace(_gate("h", "kept"), condition=LOWER)), turn_start=start)
    assert _owed(moved) == set()

    after = reconcile_authoritative_reviews(moved, _state(replace(_gate("h"), condition=LOWER)), turn_start=start)

    assert _owed(after) == {("h", GATE_CONDITION_AUTHORED_USER_TERM)}


def test_gate_added_to_a_draft_that_lost_no_decision_owes_none() -> None:
    after = reconcile_authoritative_reviews(_state(), _state(_gate()), turn_start=_state())

    assert _owed(after) == set()


def test_new_gate_without_an_error_route_is_no_decision() -> None:
    """A setting that is merely missing was not decided by anyone."""
    after = reconcile_authoritative_reviews(_state(), _state(replace(_gate(), on_error=None)), turn_start=None)

    assert _owed(after) == set()


def test_accepted_row_that_does_not_fit_its_own_step_is_carried_on_open() -> None:
    before = _decided(_state(_gate()), "g", GATE_CONDITION_AUTHORED_USER_TERM, accepted=True)
    other = _state(replace(before.nodes[0], condition=LOWER))

    after = reconcile_authoritative_reviews(other, _state(_gate()), turn_start=None)

    assert _owed(after) == {("g", GATE_CONDITION_AUTHORED_USER_TERM)}


def _scraping(node_id: str, http: Mapping[str, Any], *, input_name: str = "rows", output: str = "main") -> NodeSpec:
    return _node(node_id, "web_scrape", _scrape_options(http), input_name=input_name, output=output)


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "open"])
def test_new_web_request_step_owes_the_decision_when_a_decided_one_is_gone(accepted: bool) -> None:
    before = _decided(_state(_scraping("scrape", IDENTITY)), "scrape", WEB_SCRAPE_HTTP_IDENTITY_USER_TERM, accepted=accepted)

    after = reconcile_authoritative_reviews(before, _state(_scraping("fetch", OTHER_IDENTITY)), turn_start=None)

    assert _owed(after) == {("fetch", WEB_SCRAPE_HTTP_IDENTITY_USER_TERM)}


def test_step_that_does_not_state_its_values_owes_the_decision_when_a_decided_one_is_gone() -> None:
    """Without a contact there is nothing to compare, so the step does not count as unchanged."""
    silent = _scraping("other", {"scraping_reason": "Synthetic test page"}, input_name="kept")
    decided = _scraping("scrape", IDENTITY, output="kept")
    before = _decided(_state(decided, silent), "scrape", WEB_SCRAPE_HTTP_IDENTITY_USER_TERM, accepted=True)

    after = reconcile_authoritative_reviews(before, _state(replace(silent, input="rows")), turn_start=None)

    assert _owed(after) == {("other", WEB_SCRAPE_HTTP_IDENTITY_USER_TERM)}


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "open"])
def test_web_request_step_removed_and_added_again_since_the_turn_began_owes_the_decision(accepted: bool) -> None:
    start = _decided(_state(_scraping("scrape", IDENTITY)), "scrape", WEB_SCRAPE_HTTP_IDENTITY_USER_TERM, accepted=accepted)

    after = reconcile_authoritative_reviews(_state(), _state(_scraping("scrape", OTHER_IDENTITY)), turn_start=start)

    assert _owed(after) == {("scrape", WEB_SCRAPE_HTTP_IDENTITY_USER_TERM)}


def _renamed_model(state: CompositionState) -> CompositionState:
    return replace(state, nodes=tuple(replace(node, id="writer") if node.id == "model" else node for node in state.nodes))


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "open"])
def test_new_llm_step_owes_the_shield_decision_when_a_decided_one_is_gone(accepted: bool) -> None:
    before = _decided(_unshielded(upstream="scraped"), "model", PROMPT_SHIELD_USER_TERM, accepted=accepted)

    after = reconcile_authoritative_reviews(before, _renamed_model(_unshielded(upstream="scraped")), turn_start=None)

    assert ("writer", PROMPT_SHIELD_USER_TERM) in _owed(after)


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "open"])
def test_llm_step_removed_and_added_again_since_the_turn_began_owes_the_shield_decision(accepted: bool) -> None:
    start = _decided(_unshielded(upstream="scraped"), "model", PROMPT_SHIELD_USER_TERM, accepted=accepted)

    after = reconcile_authoritative_reviews(_state(), _unshielded(upstream="passed"), turn_start=start)

    assert ("model", PROMPT_SHIELD_USER_TERM) in _owed(after)


SHIELD_OPTIONS = {
    "endpoint": "https://example.cognitiveservices.azure.com",
    "api_key": "synthetic-key",
    "fields": ["content"],
    "schema": {"mode": "observed"},
}


def _shielded(state: CompositionState) -> CompositionState:
    """The same steps with an authorized shield between the scraped text and the LLM step."""
    shield = _node("shield", "azure_prompt_shield", {**SHIELD_OPTIONS, "fields": "all"}, input_name="scraped", output="checked")
    model = next(node for node in state.nodes if node.id == "model")
    return replace(state, nodes=(state.nodes[0], shield, replace(model, input="checked")))


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "open"])
def test_shield_on_every_path_settles_the_shield_decision(accepted: bool) -> None:
    before = _decided(_unshielded(upstream="scraped"), "model", PROMPT_SHIELD_USER_TERM, accepted=accepted)

    after = reconcile_authoritative_reviews(before, _shielded(_unshielded(upstream="scraped")), turn_start=None)

    assert _shield_rows(after) == []


@pytest.mark.parametrize("node_id", ["scrape", "middle"])
def test_shield_card_is_made_for_an_llm_step_only(node_id: str) -> None:
    """An imported pipeline passes no tool, so the card itself asks for the kind of step."""
    state = _unshielded(upstream="passed")
    nodes = {node.id: node for node in state.nodes}

    validate_pipeline_decision_node_semantics(
        node=nodes["model"], all_nodes=state.nodes, user_term=PROMPT_SHIELD_USER_TERM, draft="No shield.", context="card"
    )
    with pytest.raises(ValueError, match="is no LLM step"):
        validate_pipeline_decision_node_semantics(
            node=nodes[node_id], all_nodes=state.nodes, user_term=PROMPT_SHIELD_USER_TERM, draft="No shield.", context="card"
        )


def _model(node_id: str) -> NodeSpec:
    return _node(node_id, "llm", {"prompt_template": "Summarise {{ row.content }}", "schema": {"mode": "observed"}})


STEP_OF_THE_KIND = {
    GATE_CONDITION_AUTHORED_USER_TERM: _gate,
    WEB_SCRAPE_HTTP_IDENTITY_USER_TERM: lambda node_id: _scraping(node_id, IDENTITY),
    PROMPT_SHIELD_USER_TERM: _model,
}


def _later(state: CompositionState, *nodes: NodeSpec) -> CompositionState:
    """The next message: one write, and the user last saw ``state``."""
    return reconcile_authoritative_reviews(state, replace(_state(*nodes), version=state.version + 1), turn_start=state)


@pytest.mark.parametrize("user_term", list(STEP_OF_THE_KIND))
@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "open"])
@pytest.mark.parametrize("node_id", ["first", "second"], ids=["same_id", "renamed"])
def test_next_step_of_the_kind_owes_the_decision_some_messages_later(user_term: str, accepted: bool, node_id: str) -> None:
    step = STEP_OF_THE_KIND[user_term]
    draft = _decided(_state(step("first")), "first", user_term, accepted=accepted)
    for _message in range(3):
        draft = _later(draft)

    assert _owed(_later(draft, step(node_id))) == {(node_id, user_term)}


@pytest.mark.parametrize("user_term", list(STEP_OF_THE_KIND))
def test_step_that_stood_when_the_decision_went_is_asked_only_once_it_changes_or_returns(user_term: str) -> None:
    step = STEP_OF_THE_KIND[user_term]
    lost = _later(_decided(_state(step("gone"), step("stood")), "gone", user_term, accepted=True), step("stood"))
    assert (_owed(lost), _noted(lost)) == (set(), {user_term: ["stood"]})

    still = _later(lost, replace(step("stood"), description="Another text."))
    assert (_owed(still), _noted(still)) == (set(), {user_term: ["stood"]})
    assert _owed(_later(still, step("stood"), step("new"))) == {("new", user_term)}

    returned = _later(_later(still), step("stood"))
    assert (_owed(returned), _noted(returned)) == ({("stood", user_term)}, {user_term: []})


def test_standing_gate_that_changes_later_owes_the_decision() -> None:
    lost = _later(_decided(_state(_gate("gone"), _gate("stood")), "gone", GATE_CONDITION_AUTHORED_USER_TERM, accepted=True), _gate("stood"))

    assert _owed(_later(lost, replace(_gate("stood"), condition=LOWER))) == {("stood", GATE_CONDITION_AUTHORED_USER_TERM)}


def test_standing_llm_step_owes_the_shield_decision_once_other_steps_come_before_it() -> None:
    stood = _unshielded(upstream="scraped")
    before = replace(stood, metadata=replace(stood.metadata, owed_decisions={PROMPT_SHIELD_USER_TERM: ("model",)}))

    unchanged = _later(before, *stood.nodes)
    assert (_shield_rows(unchanged), _noted(unchanged)) == ([], {PROMPT_SHIELD_USER_TERM: ["model"]})

    changed = _later(unchanged, *_unshielded(upstream="passed").nodes)
    [row] = _shield_rows(changed)
    assert (row["status"], _noted(changed)) == ("pending", {PROMPT_SHIELD_USER_TERM: []})


def test_standing_llm_step_owes_the_shield_decision_once_a_step_before_it_reads_another_input() -> None:
    """The LLM step itself is unchanged: only the path to it is another one."""
    stood = _unshielded(upstream="passed")
    before = replace(stood, metadata=replace(stood.metadata, owed_decisions={PROMPT_SHIELD_USER_TERM: ("model",)}))
    scrape, middle, model = stood.nodes

    changed = _later(before, scrape, replace(middle, input="rows"), model)

    [row] = _shield_rows(changed)
    assert (row["status"], _noted(changed)) == ("pending", {PROMPT_SHIELD_USER_TERM: []})


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "open"])
def test_shield_that_stops_counting_leaves_the_decision_owed(accepted: bool) -> None:
    """The steps and their order stay the same: only the shield's analysis setting decides whether it counts."""
    model = _node("model", "llm", {"prompt_template": "Summarise {{ row.content }}", "schema": {"mode": "observed"}}, input_name="checked")

    def shield(analysis_type: str) -> NodeSpec:
        options = {**SHIELD_OPTIONS, "analysis_type": analysis_type, "fields": "all"}
        return _node("shield", "azure_prompt_shield", options, output="checked")

    before = _decided(_state(shield("document"), model), "model", PROMPT_SHIELD_USER_TERM, accepted=accepted)
    settled = _later(before, shield("both"), model)
    assert (_shield_rows(settled), _noted(settled)) == ([], {PROMPT_SHIELD_USER_TERM: []})

    [row] = _shield_rows(_later(settled, shield("document"), model))
    assert (row["status"], row["draft"]) == ("pending", NO_LLM_TEXT_DRAFT)


def test_step_whose_kind_changes_leaves_the_note() -> None:
    lost = _later(_decided(_state(_gate("gone"), _gate("stood")), "gone", GATE_CONDITION_AUTHORED_USER_TERM, accepted=True), _gate("stood"))
    passing = _later(lost, _node("stood", "passthrough", {"schema": {"mode": "observed"}}))

    assert _owed(_later(passing, _gate("stood"))) == {("stood", GATE_CONDITION_AUTHORED_USER_TERM)}


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "open"])
def test_queue_written_over_a_gate_leaves_its_decision_owed(accepted: bool) -> None:
    before = _decided(_state(_gate("rows")), "rows", GATE_CONDITION_AUTHORED_USER_TERM, accepted=accepted)
    queued = _apply(before, ("upsert_node", {"id": "rows", "node_type": "queue", "input": "rows"}))
    assert _noted(queued) == {GATE_CONDITION_AUTHORED_USER_TERM: []}

    assert _owed(_later(queued, _gate("next"))) == {("next", GATE_CONDITION_AUTHORED_USER_TERM)}


def test_gate_dropped_and_written_again_within_one_turn_owes_the_decision_that_went_beside_it() -> None:
    """The gate stood at the start of the turn, but not in the draft before the last write."""
    start = _decided(_state(_gate("c"), _gate("d")), "c", GATE_CONDITION_AUTHORED_USER_TERM, accepted=True)
    emptied = reconcile_authoritative_reviews(start, _state(), turn_start=start)

    after = reconcile_authoritative_reviews(emptied, _state(_gate("d")), turn_start=start)

    assert _owed(after) == {("d", GATE_CONDITION_AUTHORED_USER_TERM)}


def test_gate_made_with_its_row_and_replaced_within_one_turn_owes_the_decision() -> None:
    """The decision stood in neither the draft before the last write nor the one at the start of the turn."""
    start = _state()
    decided = _decided(_state(_gate()), "g", GATE_CONDITION_AUTHORED_USER_TERM, accepted=False)
    passing = reconcile_authoritative_reviews(
        decided, _state(_node("g", "passthrough", {"schema": {"mode": "observed"}})), turn_start=start
    )

    after = reconcile_authoritative_reviews(passing, _state(_gate()), turn_start=start)

    assert _owed(after) == {("g", GATE_CONDITION_AUTHORED_USER_TERM)}


def test_equal_gate_removed_and_added_again_in_one_turn_keeps_the_accepted_row_beside_the_note() -> None:
    start = _decided(_state(_gate()), "g", GATE_CONDITION_AUTHORED_USER_TERM, accepted=True)
    removed = reconcile_authoritative_reviews(start, _state(), turn_start=start)
    assert _noted(removed) == {GATE_CONDITION_AUTHORED_USER_TERM: []}

    after = reconcile_authoritative_reviews(removed, _state(_gate()), turn_start=start)

    assert _rows(after, "g") == _rows(start, "g")


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "open"])
def test_shield_settles_the_decision_only_while_it_stands(accepted: bool) -> None:
    unshielded = _unshielded(upstream="scraped")
    before = _decided(unshielded, "model", PROMPT_SHIELD_USER_TERM, accepted=accepted)

    shielded = _later(before, *_shielded(unshielded).nodes)
    assert _shield_rows(shielded) == []
    assert _shield_rows(_later(shielded, *_shielded(unshielded).nodes)) == []

    [row] = _shield_rows(_later(shielded, *unshielded.nodes))
    assert (row["status"], row["draft"]) == ("pending", NO_LLM_TEXT_DRAFT)


NOTED = PipelineMetadata(name="decided", owed_decisions={GATE_CONDITION_AUTHORED_USER_TERM: ("stood",)})


@pytest.mark.parametrize(
    "written",
    [{}, {GATE_CONDITION_AUTHORED_USER_TERM: ("new", "stood")}, {PROMPT_SHIELD_USER_TERM: ()}],
    ids=["removed", "widened", "another_kind"],
)
def test_note_a_write_brings_in_counts_for_nothing(written: dict[Any, tuple[str, ...]]) -> None:
    before = replace(_state(_gate("stood")), metadata=NOTED)
    proposed = replace(_state(_gate("stood"), _gate("new")), metadata=replace(NOTED, owed_decisions=written))

    after = reconcile_authoritative_reviews(before, proposed, turn_start=before)

    assert (_noted(after), _owed(after)) == (
        {GATE_CONDITION_AUTHORED_USER_TERM: ["stood"]},
        {("new", GATE_CONDITION_AUTHORED_USER_TERM)},
    )
    assert _noted(reconcile_authoritative_reviews(_state(), proposed, turn_start=None)) == {}


def test_tools_keep_the_note_and_neither_show_nor_accept_it() -> None:
    before = replace(_state(_gate("stood")), metadata=NOTED)
    named = _apply(before, ("set_metadata", {"patch": {"name": "Another name"}}))
    name, arguments = _whole_pipeline({**GATE, "id": "stood"})
    rewritten = _apply(before, (name, arguments))
    assert _noted(named) == _noted(rewritten) == {GATE_CONDITION_AUTHORED_USER_TERM: ["stood"]}

    assert project_server_owned_option_metadata(before.to_dict())["metadata"] == {"name": "decided", "description": ""}
    shown = execute_tool("get_pipeline_state", {}, before, create_catalog_service()).to_dict()
    assert shown["data"]["metadata"] == {"name": "decided", "description": ""}

    forged = {**arguments, "metadata": {**arguments["metadata"], "owed_decisions": {}}}
    with pytest.raises(ToolArgumentError, match="SetPipelineArgumentsModel"):
        execute_tool(name, forged, before, create_catalog_service())


def test_draft_the_user_picks_has_the_note_with_its_own_steps_standing() -> None:
    picked = owed_decisions_after_choice(NOTED, _state(_gate("b"), _gate("a"), _model("m")))
    assert _noted(picked) == {GATE_CONDITION_AUTHORED_USER_TERM: ["a", "b"]}
    assert _owed(_later(picked, _gate("a"), _gate("b"), _gate("c"))) == {("c", GATE_CONDITION_AUTHORED_USER_TERM)}

    own = replace(_state(_gate("b"), _gate("a")), metadata=replace(NOTED, owed_decisions={GATE_CONDITION_AUTHORED_USER_TERM: ("a",)}))
    assert _noted(owed_decisions_after_choice(NOTED, own)) == {GATE_CONDITION_AUTHORED_USER_TERM: ["a"]}
    assert _noted(owed_decisions_after_choice(PipelineMetadata(), own)) == {GATE_CONDITION_AUTHORED_USER_TERM: ["a"]}

    another = replace(own, metadata=replace(NOTED, owed_decisions={PROMPT_SHIELD_USER_TERM: ()}))
    assert _noted(owed_decisions_after_choice(NOTED, another)) == {
        GATE_CONDITION_AUTHORED_USER_TERM: ["a", "b"],
        PROMPT_SHIELD_USER_TERM: [],
    }


@pytest.mark.parametrize(
    ("node_id", "user_term", "ends"),
    [
        ("new", GATE_CONDITION_AUTHORED_USER_TERM, True),
        ("stood", GATE_CONDITION_AUTHORED_USER_TERM, False),
        ("new", PROMPT_SHIELD_USER_TERM, False),
    ],
)
def test_users_decision_on_a_step_that_did_not_stand_ends_the_note(node_id: str, user_term: str, ends: bool) -> None:
    draft = replace(_state(_gate("stood"), _gate("new")), metadata=NOTED)
    draft = _decided(draft, "new", GATE_CONDITION_AUTHORED_USER_TERM, accepted=False)

    after = metadata_after_decision(draft, node_id=node_id, user_term=user_term)

    assert after == (replace(NOTED, owed_decisions={}) if ends else NOTED)


def test_decision_on_one_llm_step_leaves_the_step_behind_a_shield_noted() -> None:
    unshielded = _unshielded(upstream="scraped")
    shielded = _shielded(unshielded).nodes
    before = _decided(unshielded, "model", PROMPT_SHIELD_USER_TERM, accepted=False)
    both = _later(_later(before, *shielded), *shielded, _model("other"))
    assert _owed(both) == {("other", PROMPT_SHIELD_USER_TERM)}

    after = metadata_after_decision(both, node_id="other", user_term=PROMPT_SHIELD_USER_TERM)

    assert after.owed_decisions == {PROMPT_SHIELD_USER_TERM: ()}
    [row] = _shield_rows(_later(replace(both, metadata=after), *unshielded.nodes))
    assert row["status"] == "pending"


def test_stored_draft_names_the_note_only_when_there_is_one_and_reads_it_back() -> None:
    plain, noted = _state(), replace(_state(_gate("stood")), metadata=NOTED)
    assert set(plain.to_dict()["metadata"]) == {"name", "description"}
    assert noted.to_dict()["metadata"]["owed_decisions"] == {GATE_CONDITION_AUTHORED_USER_TERM: ["stood"]}
    assert CompositionState.from_dict(noted.to_dict()) == noted
    assert set(generate_public_composition_dict(noted)["metadata"]) == {"name", "description"}


@pytest.mark.parametrize(
    "stored",
    [
        None,
        {},
        [],
        {"drop_raw_html_fields": []},
        {GATE_CONDITION_AUTHORED_USER_TERM: None},
        {GATE_CONDITION_AUTHORED_USER_TERM: "stood"},
        {GATE_CONDITION_AUTHORED_USER_TERM: [1]},
        {GATE_CONDITION_AUTHORED_USER_TERM: ["b", "a"]},
        {GATE_CONDITION_AUTHORED_USER_TERM: ["a", "a"]},
    ],
)
def test_note_the_writer_cannot_write_makes_the_draft_unreadable(stored: object) -> None:
    document: dict[str, Any] = {**_state().to_dict(), "metadata": {"name": "decided", "description": "", "owed_decisions": stored}}

    with pytest.raises(CompositionRestoreError, match=r"metadata\.owed_decisions"):
        CompositionState.from_dict(document)
