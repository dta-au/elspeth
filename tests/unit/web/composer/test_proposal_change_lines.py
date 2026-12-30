"""A proposal names each setting that differs between the draft and the draft that accepting would save."""

from __future__ import annotations

from dataclasses import asdict, fields, replace
from typing import Any

import pytest

from elspeth.web.composer.call_arguments import RedactedToolArguments
from elspeth.web.composer.proposals import ToolProposalSummary
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.state import CompositionState, EdgeSpec, NodeSpec, NodeType, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.yaml_generator import generate_pipeline_dict
from elspeth.web.interpretation_state import GATE_CONDITION_AUTHORED_USER_TERM
from tests.unit.web.composer.test_decision_rows_stay_owed import _apply, _decided, _gate, _state

GATE = NodeSpec(
    id="g",
    node_type="gate",
    plugin=None,
    input="rows",
    on_success=None,
    on_error="discard",
    options={"path": "OPTION_CANARY"},
    condition="row['score'] >= 80",
    routes={"true": "main", "false": "discard"},
    fork_to=None,
    branches=None,
    policy=None,
    merge=None,
)
SOURCE = SourceSpec(plugin="csv", on_success="rows", options={"path": "OPTION_CANARY"}, on_validation_failure="discard")
OUTPUT = OutputSpec(name="main", plugin="csv", options={"path": "OPTION_CANARY"}, on_write_failure="discard")
SENTENCE = ToolProposalSummary(
    summary="A sentence.",
    rationale="",
    affects=(),
    redacted_arguments=RedactedToolArguments.of_call("get_expression_grammar", {}, telemetry=NoopRedactionTelemetry()),
)

# Every setting of a component with another value and what its line says. A new field without an entry fails here.
NODE_CHANGES: dict[str, tuple[Any, str]] = {
    "node_type": ("transform", 'node_type: "gate" becomes "transform"'),
    "plugin": ("passthrough", 'plugin: not set becomes "passthrough"'),
    "input": ("other", 'input: "rows" becomes "other"'),
    "on_success": ("main", 'on_success: not set becomes "main"'),
    "on_error": (None, 'on_error: "discard" becomes not set'),
    "condition": ('row["score"] >= 50', 'condition: "row[\'score\'] >= 80" becomes "row[\\"score\\"] >= 50"'),
    "routes": ({"true": "other", "false": "discard"}, 'route "true": "main" becomes "other"'),
    "fork_to": (("a", "b"), 'fork_to: not set becomes ["a", "b"]'),
    "branches": ({"a": "x"}, 'branches: not set becomes {"a": "x"}'),
    "policy": ("quorum", 'policy: not set becomes "quorum"'),
    "merge": ("union", 'merge: not set becomes "union"'),
    "trigger": ({"count": 10}, "trigger count: not set becomes 10"),
    "output_mode": ("transform", 'output_mode: not set becomes "transform"'),
    "expected_output_count": (2, "expected_output_count: not set becomes 2"),
    "timeout_seconds": (5, "timeout_seconds: not set becomes 5"),
    "description": ("Prüft\ndie Zahl", 'description: not set becomes "Prüft\\ndie Zahl"'),
    "scope_name": ("s", 'scope_name: not set becomes "s"'),
    "scope_opener": ("o", 'scope_opener: not set becomes "o"'),
    "scope_policy": ("require_all", 'scope_policy: not set becomes "require_all"'),
}
SOURCE_CHANGES: dict[str, tuple[Any, str]] = {
    "plugin": ("json", 'plugin: "csv" becomes "json"'),
    "on_success": ("other", 'on_success: "rows" becomes "other"'),
    "on_validation_failure": ("bad", 'on_validation_failure: "discard" becomes "bad"'),
    "description": ("Orders", 'description: not set becomes "Orders"'),
}
OUTPUT_CHANGES: dict[str, tuple[Any, str]] = {
    "plugin": ("json", 'plugin: "csv" becomes "json"'),
    "on_write_failure": ("bad", 'on_write_failure: "discard" becomes "bad"'),
    "description": ("Result", 'description: not set becomes "Result"'),
}


def _draft(node: NodeSpec | None = GATE, source: SourceSpec = SOURCE, output: OutputSpec = OUTPUT) -> CompositionState:
    return CompositionState(
        sources={"source": source},
        nodes=() if node is None else (node,),
        edges=(),
        outputs=(output,),
        metadata=PipelineMetadata(),
        version=1,
    )


def _changes(before: CompositionState, after: CompositionState, tool_name: str = "set_pipeline") -> tuple[str, ...]:
    return SENTENCE.with_changes(tool_name, before, after).changes


@pytest.mark.parametrize("name", [field.name for field in fields(NodeSpec) if field.name not in {"id", "options"}])
def test_each_setting_of_a_node_has_its_line(name: str) -> None:
    value, said = NODE_CHANGES[name]
    assert _changes(_draft(), _draft(replace(GATE, **{name: value}))) == (f'Node "g", {said}.',)


@pytest.mark.parametrize("name", [field.name for field in fields(SourceSpec) if field.name != "options"])
def test_each_setting_of_a_source_has_its_line(name: str) -> None:
    value, said = SOURCE_CHANGES[name]
    assert _changes(_draft(), _draft(source=replace(SOURCE, **{name: value}))) == (f'Source "source", {said}.',)


@pytest.mark.parametrize("name", [field.name for field in fields(OutputSpec) if field.name not in {"name", "options"}])
def test_each_setting_of_an_output_has_its_line(name: str) -> None:
    value, said = OUTPUT_CHANGES[name]
    assert _changes(_draft(), _draft(output=replace(OUTPUT, **{name: value}))) == (f'Output "main", {said}.',)


def test_turned_routes_name_both_labels_and_a_lost_label_is_named() -> None:
    assert _changes(_draft(), _draft(replace(GATE, routes={"true": "discard", "else": "main"}))) == (
        'Node "g", route "true": "main" becomes "discard".',
        'Node "g", route "false": "discard" becomes not set.',
        'Node "g", route "else": not set becomes "main".',
    )


def test_another_order_of_the_sources_is_named() -> None:
    before = replace(_draft(), sources={"a": SOURCE, "b": SOURCE})
    after = replace(_draft(), sources={"b": SOURCE, "a": SOURCE})
    assert _changes(before, after) == ('Order of the sources: ["a", "b"] becomes ["b", "a"].',)


def test_merge_approval_matches_generated_settings() -> None:
    merge = replace(
        GATE,
        node_type="coalesce",
        branches={"a": "left", "b": "right"},
        policy="require_all",
        merge="nested",
        options={},
        condition=None,
        routes=None,
        on_success="main",
    )
    draft = _draft(merge)
    (entry,) = generate_pipeline_dict(draft)["coalesce"]
    assert entry["branches"] == {"a": "left", "b": "right"}
    assert "input" not in entry and "on_error" not in entry
    (line,) = _changes(_draft(None), draft)
    assert 'branches {"a": "left", "b": "right"}' in line
    assert "input" not in line and "on_error" not in line
    assert _changes(draft, _draft(replace(merge, input="other", on_error="failures"))) == ()


def test_edges_compare_drawings_including_multiplicity() -> None:
    edge = EdgeSpec("feed", "source", "g", "on_success", None)
    twin = replace(edge, id="other")
    before = replace(_draft(), edges=(edge, twin))
    renamed = replace(before, edges=(replace(edge, id="copy"), replace(edge, id="new")))
    assert _changes(before, renamed) == ()
    one = replace(before, edges=(edge,))
    assert _changes(before, one) == ('Edge "other" from "source" to "g" is removed.',)
    assert _changes(one, before) == ('Edge "other" from "source" to "g" is added.',)
    relabelled = replace(edge, label="Orders")
    # The original drawing survives as "other". Only the labelled copy is new.
    assert _changes(one, replace(before, edges=(relabelled, twin))) == ('Edge "feed" labelled "Orders" from "source" to "g" is added.',)


@pytest.mark.parametrize("change", [{"to_node": "main"}, {"from_node": "new"}, {"edge_type": "on_error"}])
def test_same_id_can_join_different_endpoints(change: dict[str, Any]) -> None:
    edge = EdgeSpec("feed", "source", "g", "on_success", None)
    before = replace(_draft(), edges=(edge,))
    removed, added = _changes(before, replace(before, edges=(replace(edge, **change),)))
    assert removed == 'Edge "feed" from "source" to "g" is removed.'
    assert added.endswith("is added.") and added != removed.replace("removed", "added")


def test_only_the_label_changes() -> None:
    edge = EdgeSpec("feed", "source", "g", "on_success", "Before")
    before = replace(_state(_gate()), edges=(edge,))
    after = _apply(before, ("upsert_edge", {**asdict(edge), "label": "New\nlabel"}))
    assert _changes(before, after, "upsert_edge") == ('Edge "feed", label: "Before" becomes "New\\nlabel".',)


@pytest.mark.parametrize("names", [("a", "b", "c"), ("2", "10", "1")], ids=["words", "numbers"])
@pytest.mark.parametrize("node_type", ["row_union", "coalesce"])
def test_another_order_of_the_branches_is_named(node_type: NodeType, names: tuple[str, str, str]) -> None:
    first, second, third = names
    barrier = replace(GATE, node_type=node_type, condition=None, routes=None, options={})
    before = replace(barrier, branches={name: f"{name}_done" for name in (first, second, third)})
    after = replace(barrier, branches={name: f"{name}_done" for name in (first, third, second)})

    was = f'{{"{first}": "{first}_done", "{second}": "{second}_done", "{third}": "{third}_done"}}'
    now = f'{{"{first}": "{first}_done", "{third}": "{third}_done", "{second}": "{second}_done"}}'
    assert _changes(_draft(before), _draft(after)) == (f'Node "g", branches: {was} becomes {now}.',)


def test_option_values_are_not_shown() -> None:
    before, after = _draft(), _draft(replace(GATE, options={"path": "OTHER_CANARY"}))

    assert _changes(before, after) == ('Node "g": other settings change. Their values are hidden.',)
    assert all("CANARY" not in line for line in _changes(before, after))
    # The sentence of this tool says it already.
    assert _changes(before, after, "patch_node_options") == ()


def test_a_node_that_comes_or_goes_is_named_with_its_settings() -> None:
    settings = (
        'node_type "gate", input "rows", condition "row[\'score\'] >= 80", route "true" "main", route "false" "discard", '
        'on_error "discard", other settings hidden.'
    )
    assert _changes(_draft(None), _draft()) == (f'Node "g" is added: {settings}',)
    assert _changes(_draft(), _draft(None)) == (f'Node "g" is removed. It had: {settings}',)


def test_removing_a_decided_gate_names_only_the_removal() -> None:
    before = _decided(_state(_gate()), "g", GATE_CONDITION_AUTHORED_USER_TERM, accepted=True)

    after = _apply(before, ("remove_node", {"id": "g"}))

    assert GATE_CONDITION_AUTHORED_USER_TERM in after.metadata.owed_decisions
    assert _changes(before, after, "remove_node") == (
        'Node "g" is removed. It had: node_type "gate", input "rows", condition "row[\'score\'] >= 80", '
        'route "true" "main", route "false" "discard", on_error "discard".',
    )


def test_an_equal_draft_adds_no_line() -> None:
    summary = SENTENCE.with_changes("set_pipeline", _draft(), _draft())
    assert summary.shown_text == summary.summary == "A sentence."


def test_the_lines_stay_out_of_the_sentence_the_model_gets() -> None:
    summary = SENTENCE.with_changes("upsert_node", _draft(), _draft(replace(GATE, input="other")))
    assert summary.summary == "A sentence."
    assert summary.shown_text == 'A sentence.\nNode "g", input: "rows" becomes "other".'
