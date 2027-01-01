"""A shield decision and its warning count every branch that reaches the LLM step."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Literal

import pytest

from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.plugin_capabilities import PluginCapability
from elspeth.web.composer.state import CompositionState, NodeSpec, SourceSpec
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    PROMPT_SHIELD_USER_TERM,
    _llm_has_authorized_shield_upstream,
    _prompt_shield_matter,
    _prompt_shield_upstream_paths,
    _shield_upstream,
    open_unfit_reviews,
    pipeline_decision_artifact_hash,
    pipeline_decision_facts,
    prompt_shield_recommendation_warning_groups,
    reconcile_authoritative_reviews,
)
from elspeth.web.plugin_policy.coverage import build_output_stream_graph, control_coverage_findings
from tests.unit.web.composer.test_decision_rows_stay_owed import (
    IDENTITY,
    SHIELD_OPTIONS,
    _apply,
    _decided,
    _gate,
    _node,
    _rows,
    _scrape_options,
    _state,
)

JoinKind = Literal["coalesce", "row_union"]
PASS = {"schema": {"mode": "observed"}}
CONTACT = {**IDENTITY, "abuse_contact": "ops@somecompany.gov.au"}
FIRST_BRANCH = pytest.mark.parametrize("first", ["left", "right"], ids=["left_is_input", "right_is_input"])
JOIN = pytest.mark.parametrize("kind", ["coalesce", "row_union"])
STATUS = pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "open"])


def _step(node_id: str, step: str, input_name: str, output: str) -> NodeSpec:
    if step == "shield":
        return _node(node_id, "azure_prompt_shield", SHIELD_OPTIONS, input_name=input_name, output=output)
    if step == "web_scrape":
        return _node(node_id, "web_scrape", _scrape_options(CONTACT), input_name=input_name, output=output)
    return _node(node_id, "passthrough", PASS, input_name=input_name, output=output)


def _fork(node_id: str, input_name: str, *branches: str) -> NodeSpec:
    return replace(_gate(node_id, input_name), condition="True", routes={"true": "fork", "false": "discard"}, fork_to=branches)


def _join(node_id: str, kind: JoinKind, branches: dict[str, str]) -> NodeSpec:
    """A join whose ``input`` names its first branch, as the Composer writes it.

    A row_union names its output, here its own id. The step behind a coalesce reads the coalesce by its id.
    """
    return replace(
        _node(node_id, None, {}, input_name=next(iter(branches.values())), output=node_id),
        node_type=kind,
        on_success=node_id if kind == "row_union" else None,
        on_error=None,
        branches=branches,
        policy="require_all" if kind == "coalesce" else None,
        merge="nested" if kind == "coalesce" else None,
    )


def _model(input_name: str) -> NodeSpec:
    return _node(
        "model", "llm", {"system_prompt": "You summarise.", "prompt_template": "Summarise the text.", **PASS}, input_name=input_name
    )


def _joined(kind: JoinKind, *, left: str, right: str, first: str, right_id: str = "right_step") -> CompositionState:
    branches = {"left": "left_out", "right": "right_out"}
    ordered = {name: branches[name] for name in sorted(branches, key=lambda name: name != first)}
    return _state(
        _fork("split", "rows", "left", "right"),
        _step("left_step", left, "left", "left_out"),
        _step(right_id, right, "right", "right_out"),
        _join("join", kind, ordered),
        _model("join"),
    )


def _nested(*, inner: str, outer: str, inner_first: bool) -> CompositionState:
    """The step ``inner`` sits on the second branch of a coalesce that is itself a branch of another."""
    branches = {"near": "inner_join", "far": "outer_out"}
    ordered = branches if inner_first else dict(reversed(branches.items()))
    return _state(
        _fork("split", "rows", "near", "far"),
        _fork("inner_split", "near", "a", "b"),
        _step("a_step", "shield", "a", "a_out"),
        _step("b_step", inner, "b", "b_out"),
        _join("inner_join", "coalesce", {"a": "a_out", "b": "b_out"}),
        _step("outer_step", outer, "far", "outer_out"),
        _join("outer_join", "coalesce", ordered),
        _model("outer_join"),
    )


def _model_of(state: CompositionState) -> NodeSpec:
    return next(node for node in state.nodes if node.id == "model")


def _shield_state(state: CompositionState) -> str:
    graph = build_output_stream_graph(state.nodes, state.sources)
    return "A" if _llm_has_authorized_shield_upstream(_model_of(state), graph) else "B"


def _check_all_fields(state: CompositionState) -> CompositionState:
    """Branch fixtures have no fixed list of prompt inputs."""
    nodes = tuple(
        replace(step, options={**step.options, "fields": "all"}) if step.plugin == "azure_prompt_shield" else step for step in state.nodes
    )
    return replace(state, nodes=nodes)


def _with_unions(state: CompositionState) -> CompositionState:
    """A union keeps every field under its name, so a check before it still counts."""
    return replace(state, nodes=tuple(replace(node, merge="union") if node.node_type == "coalesce" else node for node in state.nodes))


def _check_after_join(state: CompositionState) -> CompositionState:
    model = _model_of(state)
    guard = _node("final_guard", "azure_prompt_shield", {**SHIELD_OPTIONS, "fields": "all"}, input_name=model.input, output="final_check")
    return replace(state, nodes=(*state.nodes[:-1], guard, replace(model, input="final_check")))


def _warnings(state: CompositionState) -> tuple[tuple[str, str], ...]:
    return prompt_shield_recommendation_warning_groups(state)


def _statuses(state: CompositionState) -> list[str]:
    return [row["status"] for row in _rows(state, "model") if row["user_term"] == PROMPT_SHIELD_USER_TERM]


@pytest.mark.parametrize(
    ("fields", "inputs", "target", "reason"),
    [
        (["title"], ["title", "content"], None, "content"),
        (["content"], ["content"], "content", "rewrite"),
        ("all", [], "content", "rewrite"),
        (["content"], [], None, "every field"),
        (["content"], ["content"], "title", "rewrite"),
        ("all", [], None, None),
    ],
)
def test_shield_warning_and_card_follow_the_prompt_inputs(
    fields: list[str] | str, inputs: list[str], target: str | None, reason: str | None
) -> None:
    guard = _node("guard", "azure_prompt_shield", {**SHIELD_OPTIONS, "fields": fields}, output="checked")
    steps = [guard]
    if target is not None:
        options = {**PASS, "operations": [{"target": target, "expression": "row['other']"}]}
        steps.append(_node("rewrite", "value_transform", options, input_name="checked", output="edited"))
    model = _model("edited" if target else "checked")
    options = {**model.options, "required_input_fields": inputs, "prompt_template": "Summarise {{ row.content }}."}
    state = _state(*steps, replace(model, options=options))
    source = state.sources["source"]
    schema = {"mode": "observed", "guaranteed_fields": ["title", "content", "other"]}
    state = state.with_named_source("source", replace(source, options={**source.options, "schema": schema}))
    staged = _decided(state, "model", PROMPT_SHIELD_USER_TERM, accepted=False)
    after = reconcile_authoritative_reviews(state, staged, turn_start=state)

    assert not state.validate().errors
    assert bool(control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)) is (reason is not None)
    if reason is None:
        assert (_shield_state(state), _warnings(state), _statuses(after)) == ("A", (), [])
    else:
        assert (_shield_state(state), _statuses(after)) == ("B", ["pending"])
        assert _warnings(state) == prompt_shield_recommendation_warning_groups(state, has_card=None)
        [(component, message)] = _warnings(state)
        assert component == "node:model" and reason in message
        facts = pipeline_decision_facts(_model_of(after), after, user_term=PROMPT_SHIELD_USER_TERM)
        [detail] = [fact.value for fact in facts if fact.name == "shield_scope" and reason in fact.value]
        assert detail in message
        assert any(detail in warning.message for warning in state.validate().warnings)


def test_unchanged_uncovered_pipeline_keeps_its_accepted_decision() -> None:
    guard = _step("guard", "shield", "rows", "checked")
    mapper = _node("rename", "field_mapper", {**PASS, "mapping": {"content": "body"}}, input_name="checked", output="renamed")
    model = _model("renamed")
    options = {**model.options, "required_input_fields": ["body"], "prompt_template": "Summarise {{ row.body }}."}
    state = _state(guard, mapper, replace(model, options=options))
    source = state.sources["source"]
    schema = {"mode": "observed", "guaranteed_fields": ["content"]}
    state = state.with_named_source("source", replace(source, options={**source.options, "schema": schema}))
    assert not state.validate().errors
    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)
    decided = _decided(state, "model", PROMPT_SHIELD_USER_TERM, accepted=True)
    settled = reconcile_authoritative_reviews(decided, decided, turn_start=decided)
    assert _statuses(settled) == ["resolved"]
    unchanged = reconcile_authoritative_reviews(settled, settled, turn_start=settled)
    assert (_shield_state(unchanged), _warnings(unchanged), _statuses(unchanged)) == ("B", (), ["resolved"])


def test_a_shared_shield_before_branch_processing_does_not_cover_the_later_model() -> None:
    guard = _step("guard", "shield", "rows", "checked")
    split = _fork("split", "checked", "a", "b")
    first = _node("first", "field_mapper", {**PASS, "mapping": {"content": "body"}}, input_name="a", output="a_out")
    second = _node("second", "field_mapper", {**PASS, "mapping": {"notes": "body"}}, input_name="b", output="b_out")
    join = _join("joined", "row_union", {"a": "a_out", "b": "b_out"})
    model = _model("joined")
    options = {**model.options, "required_input_fields": ["body"], "prompt_template": "Summarise {{ row.body }}."}
    state = _state(guard, split, first, second, join, replace(model, options=options))
    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)
    [(_, message)] = _warnings(state)
    assert "'first'" in message and "'second'" in message
    covered = _check_after_join(state)
    assert control_coverage_findings(covered, PluginCapability.PROMPT_SHIELD) == ()
    assert _warnings(covered) == ()


def _steps_named(state: CompositionState) -> set[str]:
    facts = pipeline_decision_facts(_model_of(state), state, user_term=PROMPT_SHIELD_USER_TERM)
    return {fact.value for fact in facts if fact.name in ("step_before", "shield_before")}


F6 = pytest.mark.parametrize(
    ("kind", "first", "input_name"),
    [
        ("coalesce", "left", "left_out"),
        ("coalesce", "left", "right_out"),
        ("coalesce", "right", "left_out"),
        ("coalesce", "right", "right_out"),
        ("row_union", "left", "left_out"),
        ("row_union", "right", "right_out"),
    ],
)


@F6
def test_one_shielded_branch_does_not_shield_the_other(kind: JoinKind, first: str, input_name: str) -> None:
    state = _check_all_fields(_joined(kind, left="shield", right="web_scrape", first=first))
    state = state.with_node(replace(state.nodes[-2], input=input_name))
    assert not state.validate().errors
    assert _shield_state(state) == "B"
    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)
    [(component, message)] = _warnings(state)
    assert component == "node:model"
    assert "produced by web_scrape without" in message
    facts = pipeline_decision_facts(_model_of(state), state, user_term=PROMPT_SHIELD_USER_TERM)
    assert {(f.name, f.value, f.label) for f in facts if f.name != "branch_order"} == {
        ("llm_step", "model", None),
        ("shield_risk", "Whoever writes the text could steer the model toward a decision that benefits them.", None),
        ("step_before", "join", None),
        ("shield_before", "left_step", "azure_prompt_shield"),
        ("shield_scope", "every field", "left_step"),
        ("step_before", "right_step", "web_scrape"),
    }
    assert _hash(state) == _hash(_joined(kind, left="shield", right="web_scrape", first=first))


@F6
def test_shields_on_every_branch_cover_both_join_kinds(kind: JoinKind, first: str, input_name: str) -> None:
    state = _with_unions(_check_all_fields(_joined(kind, left="shield", right="shield", first=first)))
    state = state.with_node(replace(state.nodes[-2], input=input_name))
    assert not state.validate().errors
    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()
    assert _shield_state(state) == "A"
    assert _warnings(state) == ()


@FIRST_BRANCH
def test_one_shield_before_a_fork_covers_value_preserving_branches_and_their_coalesce(first: str) -> None:
    joined = _with_unions(_joined("coalesce", left="pass", right="pass", first=first))
    guard = _step("guard", "shield", "rows", "checked")
    split, *tail = joined.nodes
    state = _check_all_fields(replace(joined, nodes=(guard, replace(split, input="checked"), *tail)))

    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()
    assert _shield_state(state) == "A"


@FIRST_BRANCH
def test_a_value_changing_branch_breaks_coverage_before_a_coalesce(first: str) -> None:
    joined = _with_unions(_joined("coalesce", left="pass", right="pass", first=first))
    guard = _step("guard", "shield", "rows", "checked")
    split, left, _right, join, model = joined.nodes
    rewrite = _node(
        "right_step",
        "value_transform",
        {**PASS, "operations": [{"target": "text", "expression": "row['text'] + '!'"}]},
        input_name="right",
        output="right_out",
    )
    state = _check_all_fields(replace(joined, nodes=(guard, replace(split, input="checked"), left, rewrite, join, model)))

    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)
    assert _shield_state(state) == "B"


@pytest.mark.parametrize(
    ("plugin", "options"),
    [
        ("blob_csv_expand", PASS),
        ("blob_json_expand", PASS),
        ("llm", {"system_prompt": "You summarise.", "prompt_template": "Summarise the text.", **PASS}),
        ("web_scrape", _scrape_options(CONTACT)),
    ],
)
@pytest.mark.parametrize("branch", [False, True], ids=["in_line", "in_a_branch"])
def test_a_step_that_adds_fields_after_the_shield_leaves_the_model_uncovered(plugin: str, options: dict[str, object], branch: bool) -> None:
    guard = _step("guard", "shield", "rows", "checked")
    if branch:
        joined = _with_unions(_joined("coalesce", left="pass", right="pass", first="left"))
        split, left, _right, join, model = joined.nodes
        adds = _node("right_step", plugin, options, input_name="right", output="right_out")
        state = replace(joined, nodes=(guard, replace(split, input="checked"), left, adds, join, model))
    else:
        state = _state(guard, _node("adds", plugin, options, input_name="checked", output="added"), _model("added"))
    state = _check_all_fields(state)

    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)
    assert _shield_state(state) == "B"


@pytest.mark.parametrize("fields", [["left"], "all"], ids=["named_field", "all_fields"])
def test_a_nested_join_after_the_shields_needs_its_own_check(fields: object) -> None:
    """The join names a whole branch row ``left``, with fields the branch shield did not read."""
    joined = _joined("coalesce", left="shield", right="shield", first="left")
    *steps, join, model = (
        replace(node, options={**node.options, "fields": fields}) if node.plugin == "azure_prompt_shield" else node for node in joined.nodes
    )
    model = replace(model, options={**model.options, "prompt_template": "Summarise {{ row.left }}.", "required_input_fields": ["left"]})
    state = replace(joined, nodes=(*steps, replace(join, merge="nested"), model))

    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)
    assert _shield_state(state) == "B"


@pytest.mark.parametrize("node_type", ["aggregation", "collector"])
def test_only_a_transform_counts_as_an_unchanged_step(node_type: str) -> None:
    guard = _step("guard", "shield", "rows", "checked")
    batch = replace(_step("batch", "pass", "checked", "batched"), node_type=node_type)
    state = _check_all_fields(_state(guard, batch, _model("batched")))

    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)


def test_another_check_between_the_shield_and_the_model_keeps_coverage() -> None:
    guard = _step("guard", "shield", "rows", "checked")
    safety = _node("safety", "azure_content_safety", {**SHIELD_OPTIONS, "fields": "all"}, input_name="checked", output="safe")
    state = _check_all_fields(_state(guard, safety, _model("safe")))

    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()
    assert _shield_state(state) == "A"


def test_every_transform_allowed_after_a_shield_keeps_its_row_and_adds_no_field() -> None:
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
    from elspeth.web.plugin_policy.coverage import _is_input_adjacent_passthrough

    allowed = {
        plugin.name
        for plugin in get_shared_plugin_manager().get_transforms()
        if _is_input_adjacent_passthrough(_node("step", plugin.name, {}, input_name="in", output="out")) and not plugin.policy_capabilities
    }
    assert allowed == {"passthrough", "keyword_filter"}


def test_keyword_filter_between_a_shield_and_model_preserves_coverage() -> None:
    guard = _step("guard", "shield", "rows", "checked")
    keyword_filter = _node(
        "filter",
        "keyword_filter",
        {**PASS, "fields": ["text"], "blocked_patterns": ["blocked"]},
        input_name="checked",
        output="filtered",
    )
    state = _check_all_fields(_state(guard, keyword_filter, _model("filtered")))

    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()
    assert _shield_state(state) == "A"


@pytest.mark.parametrize("inner_first", [True, False], ids=["inner_is_input", "inner_is_second"])
def test_a_branch_inside_a_branch_counts(inner_first: bool) -> None:
    unshielded = _check_all_fields(_nested(inner="web_scrape", outer="shield", inner_first=inner_first))
    checked_branches = _with_unions(_check_all_fields(_nested(inner="shield", outer="shield", inner_first=inner_first)))

    assert _shield_state(unshielded) == "B"
    [(_, message)] = _warnings(unshielded)
    assert "produced by web_scrape without" in message
    assert _shield_state(checked_branches) == "A"
    assert _warnings(checked_branches) == ()


@pytest.mark.parametrize("kind", ["coalesce", "row_union"])
def test_a_branch_without_a_known_producer_is_not_shielded(kind: JoinKind) -> None:
    state = _joined(kind, left="shield", right="shield", first="left")
    graph = build_output_stream_graph([node for node in state.nodes if node.id != "right_step"], state.sources)
    assert not _llm_has_authorized_shield_upstream(_model_of(state), graph)


@JOIN
@FIRST_BRANCH
@STATUS
def test_shielding_one_branch_leaves_the_decision_owed(kind: JoinKind, first: str, accepted: bool) -> None:
    before = _decided(_joined(kind, left="pass", right="web_scrape", first=first), "model", PROMPT_SHIELD_USER_TERM, accepted=accepted)

    after = reconcile_authoritative_reviews(
        before, _with_rows_of(before, _joined(kind, left="shield", right="web_scrape", first=first)), turn_start=before
    )

    assert _statuses(after) == ["pending"]


@JOIN
@FIRST_BRANCH
@STATUS
def test_covering_the_joined_inputs_settles_the_decision(kind: JoinKind, first: str, accepted: bool) -> None:
    before = _decided(_joined(kind, left="pass", right="web_scrape", first=first), "model", PROMPT_SHIELD_USER_TERM, accepted=accepted)

    changed = _with_unions(_check_all_fields(_joined(kind, left="shield", right="shield", first=first)))
    after = reconcile_authoritative_reviews(before, _with_rows_of(before, changed), turn_start=before)
    assert _statuses(after) == []


def _with_rows_of(decided: CompositionState, changed: CompositionState) -> CompositionState:
    """``changed`` with the LLM step, and so the decision row, of ``decided``."""
    options: dict[str, Any] = {
        **deep_thaw(_model_of(changed).options),
        INTERPRETATION_REQUIREMENTS_KEY: _rows(decided, "model"),
    }
    return changed.with_node(replace(_model_of(changed), options=options))


@JOIN
@FIRST_BRANCH
@pytest.mark.parametrize(
    "change",
    [pytest.param({"right": "web_scrape"}, id="other_plugin"), pytest.param({"right_id": "other_step"}, id="other_step")],
)
@pytest.mark.parametrize("carried", [True, False], ids=["row_sent", "row_left_out"])
def test_an_accepted_decision_is_asked_again_when_any_branch_changes(
    kind: JoinKind, first: str, change: dict[str, str], carried: bool
) -> None:
    before = _decided(_joined(kind, left="pass", right="pass", first=first), "model", PROMPT_SHIELD_USER_TERM, accepted=True)
    changed = _joined(kind, **{"left": "pass", "right": "pass", "first": first, **change})

    after = reconcile_authoritative_reviews(before, _with_rows_of(before, changed) if carried else changed, turn_start=before)

    assert _statuses(after) == ["pending"]


@JOIN
@FIRST_BRANCH
def test_an_accepted_decision_stays_accepted_when_no_branch_changes(kind: JoinKind, first: str) -> None:
    before = _decided(_joined(kind, left="pass", right="web_scrape", first=first), "model", PROMPT_SHIELD_USER_TERM, accepted=True)
    model = _model_of(before)
    warmer = before.with_node(replace(model, options={**deep_thaw(model.options), "temperature": 0.4}))

    assert _statuses(reconcile_authoritative_reviews(before, warmer, turn_start=before)) == ["resolved"]


@pytest.mark.parametrize("edit", ["elsewhere", "model", "prompt_template"])
def test_an_edit_elsewhere_leaves_the_shield_decision_alone(edit: str) -> None:
    state = _state(_step("side", "pass", "other_rows", "other_output"), _model("rows"))
    state = replace(
        state,
        sources={**state.sources, "other": replace(state.sources["source"], on_success="other_rows")},
        outputs=(
            *state.outputs,
            replace(state.outputs[0], name="other_output", options={**state.outputs[0].options, "path": "other.jsonl"}),
        ),
    )
    before = _decided(state, "model", PROMPT_SHIELD_USER_TERM, accepted=True)
    if edit == "elsewhere":
        changed = replace(before, nodes=(replace(before.nodes[0], id="renamed"), _model_of(before)))
    else:
        model = _model_of(before)
        value = "openai/gpt-4o-mini" if edit == "model" else "Classify the text."
        changed = before.with_node(replace(model, options={**model.options, edit: value}))
    assert not before.validate().errors and not changed.validate().errors
    assert _hash(before) == _hash(changed)
    assert _statuses(reconcile_authoritative_reviews(before, changed, turn_start=before)) == ["resolved"]


@FIRST_BRANCH
def test_an_accepted_decision_is_asked_again_when_a_branch_is_added(first: str) -> None:
    two = _joined("coalesce", left="pass", right="pass", first=first)
    before = _decided(two, "model", PROMPT_SHIELD_USER_TERM, accepted=True)
    split, left, right, join, _ = two.nodes
    three = _state(
        replace(split, fork_to=("left", "right", "third")),
        left,
        right,
        _step("third_step", "web_scrape", "third", "third_out"),
        replace(join, branches={**deep_thaw(join.branches), "third": "third_out"}),
        _model_of(before),
    )

    after = reconcile_authoritative_reviews(before, three, turn_start=before)

    assert _statuses(after) == ["pending"]
    assert "third_step" in _steps_named(after)


@JOIN
@FIRST_BRANCH
def test_the_decision_names_the_steps_of_every_branch(kind: JoinKind, first: str) -> None:
    state = _joined(kind, left="pass", right="web_scrape", first=first)

    assert _steps_named(state) == {"join", "left_step", "right_step", "split"}


def test_the_order_of_the_branches_of_a_row_union_does_not_change_the_decision() -> None:
    states = [_joined("row_union", left="pass", right="web_scrape", first=first) for first in ("left", "right")]

    assert _hash(states[0]) == _hash(states[1])


def test_moving_a_step_between_branches_changes_the_links_on_the_card() -> None:
    def draft(after: str) -> CompositionState:
        return _state(
            _fork("split", "rows", "left", "right"),
            _step("a", "pass", "left", "a_out"),
            _step("b", "pass", "right", "b_out"),
            _step("c", "pass", f"{after}_out", "c_out"),
            _join("join", "row_union", {"left": "c_out" if after == "a" else "a_out", "right": "c_out" if after == "b" else "b_out"}),
            _model("join"),
        )

    before, after = draft("b"), draft("a")
    assert not before.validate().errors and not after.validate().errors
    assert _hash(before) != _hash(after)
    old = pipeline_decision_facts(_model_of(before), before, user_term=PROMPT_SHIELD_USER_TERM)
    new = pipeline_decision_facts(_model_of(after), after, user_term=PROMPT_SHIELD_USER_TERM)
    assert set(old) != set(new)
    for state, facts, a_feeds, b_feeds in ((before, old, "join", "c"), (after, new, "c", "join")):
        reordered = replace(state, nodes=tuple(reversed(state.nodes)))
        assert _hash(reordered) == _hash(state)
        assert pipeline_decision_facts(_model_of(reordered), reordered, user_term=PROMPT_SHIELD_USER_TERM) == facts
        assert sorted((f.value, f.feeds) for f in facts if f.name == "step_before") == [
            ("a", (a_feeds,)),
            ("b", (b_feeds,)),
            ("c", ("join",)),
            ("join", ("model",)),
            ("split", ("a", "b")),
        ]


@FIRST_BRANCH
def test_a_composer_write_on_the_other_branch_asks_again(first: str) -> None:
    """The same through the tool: the write names only the step on the branch."""
    before = _decided(_joined("coalesce", left="pass", right="pass", first=first), "model", PROMPT_SHIELD_USER_TERM, accepted=True)
    write = {
        "id": "right_step",
        "node_type": "transform",
        "plugin": "web_scrape",
        "input": "right",
        "on_success": "right_out",
        "on_error": "discard",
        "options": _scrape_options(CONTACT),
    }

    after = _apply(before, ("upsert_node", write))

    assert _statuses(after) == ["pending"]


def _queue(*, sources: tuple[str, ...], step: str = "shield") -> CompositionState:
    """One step and ``sources`` publish to the queue in front of the LLM step."""
    state = _state(
        _step("first_step", step, "rows", "pool"),
        replace(_node("pool", None, {}, input_name="pool", output="pool"), node_type="queue", on_success=None, on_error=None),
        _model("pool"),
    )
    direct = SourceSpec(
        plugin="csv", on_success="pool", options={"path": "more.csv", "schema": {"mode": "observed"}}, on_validation_failure="discard"
    )
    return replace(state, sources={**state.sources, **dict.fromkeys(sources, direct)})


def _hash(state: CompositionState) -> str:
    return pipeline_decision_artifact_hash(_model_of(state), state, user_term=PROMPT_SHIELD_USER_TERM)


def test_a_source_straight_into_a_queue_is_not_shielded_by_the_step_beside_it() -> None:
    covered, uncovered = _check_all_fields(_queue(sources=())), _check_all_fields(_queue(sources=("direct",)))

    assert _shield_state(covered) == "A"
    assert _warnings(covered) == ()
    assert _shield_state(uncovered) == "B"
    [(component, _)] = _warnings(uncovered)
    assert component == "node:model"


@STATUS
def test_a_source_added_to_a_queue_asks_the_decision_again(accepted: bool) -> None:
    before = _decided(_queue(sources=(), step="pass"), "model", PROMPT_SHIELD_USER_TERM, accepted=accepted)

    after = reconcile_authoritative_reviews(before, _with_rows_of(before, _queue(sources=("direct",), step="pass")), turn_start=before)

    assert _statuses(after) == ["pending"]


def test_a_shield_that_stops_shielding_asks_the_decision_again() -> None:
    """The first step after the source: no step stands behind it that the decision could name instead."""
    before = _decided(_queue(sources=("direct",)), "model", PROMPT_SHIELD_USER_TERM, accepted=True)
    shield = next(node for node in before.nodes if node.id == "first_step")
    weaker = before.with_node(replace(shield, options={**deep_thaw(shield.options), "analysis_type": "user_prompt"}))

    assert _statuses(reconcile_authoritative_reviews(before, weaker, turn_start=before)) == ["pending"]


def test_the_card_names_each_shields_fields_without_binding_its_options() -> None:
    state = _queue(sources=("direct",))
    shield = next(node for node in state.nodes if node.plugin == "azure_prompt_shield")
    other_fields = state.with_node(replace(shield, options={**deep_thaw(shield.options), "fields": ["other", "title"]}))

    def fields(shown: CompositionState) -> set[tuple[str | None, str]]:
        facts = pipeline_decision_facts(_model_of(shown), shown, user_term=PROMPT_SHIELD_USER_TERM)
        return {(fact.label, fact.value) for fact in facts if fact.name == "shield_field"}

    assert fields(state) == {("first_step", "content")}
    assert fields(other_fields) == {("first_step", "other"), ("first_step", "title")}
    assert _hash(state) == _hash(other_fields)


def test_the_card_distinguishes_every_field_from_a_field_named_all() -> None:
    state = _queue(sources=("direct",))
    shield = state.nodes[0]

    def shown(fields: str | list[str]) -> list[tuple[str, str | None, str]]:
        draft = state.with_node(replace(shield, options={**shield.options, "fields": fields}))
        assert _hash(draft) == _hash(state)
        facts = pipeline_decision_facts(_model_of(draft), draft, user_term=PROMPT_SHIELD_USER_TERM)
        return [(f.name, f.label, f.value) for f in facts if f.name in ("shield_scope", "shield_field")]

    named, scope = shown(["all"])
    assert named == ("shield_field", "first_step", "all")
    assert scope[:2] == ("shield_scope", "first_step") and "check every field" in scope[2]
    every, path = shown("all")
    assert every == ("shield_scope", "first_step", "every field")
    assert path[:2] == ("shield_scope", "first_step") and "directly before" in path[2]
    facts = pipeline_decision_facts(_model_of(state), state, user_term=PROMPT_SHIELD_USER_TERM)
    assert [(f.value, f.feeds) for f in facts if f.name == "shield_before"] == [("first_step", ("pool",))]


@pytest.mark.parametrize("fields", [None, [], "", "  ", [""]], ids=["missing", "empty_list", "empty_text", "blank", "empty_name"])
def test_the_card_says_the_shield_requires_a_field(fields: str | list[str] | None) -> None:
    state = _queue(sources=("direct",))
    shield = state.nodes[0]
    options = {key: value for key, value in shield.options.items() if key != "fields"}
    if fields is not None:
        options["fields"] = fields
    draft = state.with_node(replace(shield, options=options))
    facts = pipeline_decision_facts(_model_of(draft), draft, user_term=PROMPT_SHIELD_USER_TERM)
    missing, scope = [(f.name, f.label, f.value) for f in facts if f.name in ("shield_scope", "shield_field")]
    assert missing == ("shield_scope", "first_step", "The shield needs at least one field to run.")
    assert scope[:2] == ("shield_scope", "first_step") and "check every field" in scope[2]


def test_each_source_of_a_queue_counts_once() -> None:
    """The queue's own ways, not a second time at the step that reads the queue."""
    state = _queue(sources=("direct",), step="pass")
    matter = _prompt_shield_matter(_model_of(state), state)

    assert sorted(len(path) for path in matter["upstream_paths"]) == [1, 1, 2]


def test_the_shared_review_graph_includes_the_sources_of_the_draft() -> None:
    before = _decided(_queue(sources=("direct",), step="pass"), "model", PROMPT_SHIELD_USER_TERM, accepted=True)
    assert open_unfit_reviews(before) is before
    assert _statuses(open_unfit_reviews(_renamed_source(before))) == ["pending"]
    assert _statuses(reconcile_authoritative_reviews(before, before, turn_start=before)) == ["resolved"]


def test_a_chain_is_described_by_one_path() -> None:
    state = _state(_step("first_step", "pass", "rows", "one"), _step("second_step", "pass", "one", "two"), _model("two"))

    assert _prompt_shield_matter(_model_of(state), state)["upstream_paths"] == [
        [("second_step", "passthrough"), ("first_step", "passthrough")]
    ]


def _joins(kind: JoinKind, pairs: int) -> CompositionState:
    nodes = [_step("guard", "shield", "rows", "checked")]
    stream = "checked"
    for at in range(pairs):
        a, b = f"a_{at}", f"b_{at}"
        nodes += [
            _fork(f"split_{at}", stream, a, b),
            _step(f"left_{at}", "pass", a, f"left_out_{at}"),
            _step(f"right_{at}", "pass", b, f"right_out_{at}"),
            # A row union may only be the final barrier.
            _join(f"join_{at}", kind if at == pairs - 1 else "coalesce", {a: f"left_out_{at}", b: f"right_out_{at}"}),
        ]
        stream = f"join_{at}"
    return _state(*nodes, _model(stream))


@JOIN
def test_the_description_grows_with_the_steps_not_with_the_ways_through_them(kind: JoinKind) -> None:
    def entries(pairs: int) -> int:
        state = _with_unions(_check_all_fields(_joins(kind, pairs)))
        assert not state.validate().errors
        assert _shield_state(state) == "A"
        assert _shield_state(_check_after_join(state)) == "A"
        return sum(len(path) for path in _prompt_shield_matter(_model_of(state), state)["upstream_paths"])

    one, two, three, thirty = entries(1), entries(2), entries(3), entries(30)
    assert three - two == two - one
    assert thirty == one + 29 * (two - one)


@JOIN
def test_steps_in_front_of_a_fork_are_described_once(kind: JoinKind) -> None:
    def entries(shared: int) -> int:
        chain = [_step(f"shared_{at}", "pass", f"rows_{at}" if at else "rows", f"rows_{at + 1}") for at in range(shared)]
        split, *rest = _joined(kind, left="pass", right="pass", first="left").nodes
        state = _state(*chain, replace(split, input=f"rows_{shared}" if shared else "rows"), *rest)
        return sum(len(path) for path in _prompt_shield_matter(_model_of(state), state)["upstream_paths"])

    assert entries(9) - entries(1) == 8


def test_steps_that_only_feed_each_other_shield_nothing() -> None:
    graph = build_output_stream_graph((_step("one", "pass", "b", "a"), _step("two", "pass", "a", "b")), {})
    assert not _llm_has_authorized_shield_upstream(_model("a"), graph)


def test_a_shield_beside_a_plain_step_on_one_connection_is_not_enough() -> None:
    graph = build_output_stream_graph((_step("checked", "shield", "rows", "text"), _step("plain", "pass", "rows", "text")), {})
    assert not _llm_has_authorized_shield_upstream(_model("text"), graph)


FEEDS = pytest.mark.parametrize(
    ("state", "feeds"),
    [
        pytest.param(_joined("coalesce", left="pass", right="shield", first="left"), "join", id="coalesce"),
        pytest.param(_joined("coalesce", left="shield", right="web_scrape", first="right"), "join", id="coalesce_scrape"),
        pytest.param(_joined("row_union", left="pass", right="shield", first="left"), "join", id="row_union"),
        pytest.param(_queue(sources=("direct",)), "pool", id="queue"),
        pytest.param(_state(_step("first_step", "pass", "rows", "one"), _model("one")), "first_step", id="chain"),
    ],
)


def _publishes(node: NodeSpec) -> str:
    return node.on_success or node.id


@FEEDS
def test_the_place_named_for_a_shield_settles_the_decision_and_the_required_control(state: CompositionState, feeds: str) -> None:
    decided = _decided(state, "model", PROMPT_SHIELD_USER_TERM, accepted=True)
    model = _model_of(decided)
    guard = _node("guard", "azure_prompt_shield", {**SHIELD_OPTIONS, "fields": "all"}, input_name=model.input, output="guarded")
    guarded = replace(decided, nodes=(*(node for node in decided.nodes if node.id != "model"), guard, replace(model, input="guarded")))

    after = reconcile_authoritative_reviews(decided, guarded, turn_start=decided)

    assert [producer.id for producer in guarded.nodes if producer.id == feeds and _publishes(producer) == guard.input] == [feeds]
    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) != ()
    assert control_coverage_findings(after, PluginCapability.PROMPT_SHIELD) == ()
    assert _statuses(after) == []
    assert _shield_state(after) == "A"


def test_a_step_a_source_feeds_directly_names_the_source() -> None:
    state = _state(_model("rows"))
    facts = pipeline_decision_facts(_model_of(state), state, user_term=PROMPT_SHIELD_USER_TERM)
    assert [(f.name, f.label, f.value) for f in facts] == [
        ("llm_step", None, "model"),
        ("shield_risk", None, "Whoever writes the text could steer the model toward a decision that benefits them."),
        ("source_before", "model", "source"),
    ]


def test_the_sources_of_a_queue_are_part_of_the_decision() -> None:
    one, two = _queue(sources=("direct",), step="pass"), _queue(sources=("direct", "more"), step="pass")
    turned = replace(two, sources=dict(reversed(two.sources.items())))
    renamed = replace(one, sources={"other" if name == "direct" else name: source for name, source in one.sources.items()})

    assert _prompt_shield_matter(_model_of(two), two)["sources"] == [
        ("first_step", "source", "csv"),
        ("pool", "direct", "csv"),
        ("pool", "more", "csv"),
    ]
    assert len({_hash(_queue(sources=(), step="pass")), _hash(one), _hash(two), _hash(renamed)}) == 4
    assert _hash(turned) == _hash(two)


def test_swapping_which_source_feeds_which_step_changes_the_decision() -> None:
    state = _queue(sources=("direct",), step="pass")
    swapped = replace(state, sources={"source": state.sources["direct"], "direct": state.sources["source"]})
    assert not swapped.validate().errors
    assert _hash(swapped) != _hash(state)
    facts = pipeline_decision_facts(_model_of(swapped), swapped, user_term=PROMPT_SHIELD_USER_TERM)
    assert {(fact.label, fact.value) for fact in facts if fact.name == "source_before"} == {("first_step", "direct"), ("pool", "source")}


def _merged(first: str) -> CompositionState:
    state = _joined("coalesce", left="shield", right="pass", first=first)
    return state.with_node(replace(next(node for node in state.nodes if node.id == "join"), merge="union"))


def _renamed_source(state: CompositionState) -> CompositionState:
    return replace(state, sources={"other" if name == "direct" else name: source for name, source in state.sources.items()})


def _open_shield(state: CompositionState) -> CompositionState:
    """The shield of ``state`` looks at user prompts only, so it no longer shields the step."""
    shield = next(node for node in state.nodes if node.plugin == "azure_prompt_shield")
    return state.with_node(replace(shield, options={**deep_thaw(shield.options), "analysis_type": "user_prompt"}))


@pytest.mark.parametrize(
    ("accepted_for", "now", "shown"),
    [
        pytest.param(
            _queue(sources=("direct",), step="pass"),
            _renamed_source(_queue(sources=("direct",), step="pass")),
            ("source_before", "pool", "other"),
            id="source_renamed",
        ),
        pytest.param(
            _queue(sources=("direct",), step="pass"),
            _queue(sources=("direct", "more"), step="pass"),
            ("source_before", "pool", "more"),
            id="source_added",
        ),
        pytest.param(
            _merged("left"),
            _merged("right"),
            ("branch_order", "join", '"right", then "left" (fed by "right_step", then "left_step")'),
            id="branches_in_another_order",
        ),
        pytest.param(
            _queue(sources=("direct",)),
            _open_shield(_queue(sources=("direct",))),
            ("step_before", "azure_prompt_shield", "first_step"),
            id="shield_no_longer_covers",
        ),
    ],
)
def test_the_card_shows_what_leads_into_the_step_now(
    accepted_for: CompositionState, now: CompositionState, shown: tuple[str, str, str]
) -> None:
    def facts(state: CompositionState) -> set[tuple[str, str | None, str]]:
        found = pipeline_decision_facts(_model_of(state), state, user_term=PROMPT_SHIELD_USER_TERM)
        return {(fact.name, fact.label, fact.value) for fact in found}

    assert _hash(accepted_for) != _hash(now)
    assert shown in facts(now) - facts(accepted_for)


def test_a_source_that_feeds_the_step_directly_is_part_of_the_decision() -> None:
    state = _state(_model("rows"))
    renamed = replace(state, sources={"other": state.sources["source"]})

    assert _hash(state) != _hash(renamed)


def test_the_order_of_direct_fork_branches_counts_even_with_one_producer() -> None:
    split = _fork("split", "rows", "left", "right")
    first = _state(split, _join("join", "coalesce", {"left": "left", "right": "right"}), _model("join"))
    second = _state(split, _join("join", "coalesce", {"right": "right", "left": "left"}), _model("join"))
    assert not first.validate().errors and not second.validate().errors
    assert _hash(first) != _hash(second)


@pytest.mark.parametrize(
    ("steps", "shown"),
    [
        pytest.param(
            (
                _step("one", "pass", "rows", "left_out"),
                _step("two", "pass", "rows", "left_out"),
                _join("join", "coalesce", {"left": "left_out", "right": "right_out"}),
            ),
            '"left", then "right" (fed by "one", then "two", then no step)',
            id="two_steps_on_one_branch",
        ),
        pytest.param(
            (replace(_join("join", "coalesce", {"left": "left_out"}), branches=None),),
            "no branch (fed by no step)",
            id="no_branch_yet",
        ),
    ],
)
def test_the_card_of_an_unfinished_merge_shows_its_order(steps: tuple[NodeSpec, ...], shown: str) -> None:
    state = _state(*steps, _model("join"))
    facts = pipeline_decision_facts(_model_of(state), state, user_term=PROMPT_SHIELD_USER_TERM)
    assert [fact.value for fact in facts if fact.name == "branch_order"] == [shown]


def test_the_order_of_the_steps_is_not_part_of_the_decision() -> None:
    state = _queue(sources=("direct",), step="pass")

    assert _hash(replace(state, nodes=tuple(reversed(state.nodes)))) == _hash(state)


@STATUS
def test_a_second_source_into_a_queue_asks_the_decision_again(accepted: bool) -> None:
    before = _decided(_queue(sources=("direct",), step="pass"), "model", PROMPT_SHIELD_USER_TERM, accepted=accepted)

    after = reconcile_authoritative_reviews(
        before, _with_rows_of(before, _queue(sources=("direct", "more"), step="pass")), turn_start=before
    )

    assert _statuses(after) == ["pending"]


@STATUS
def test_a_queue_whose_only_open_way_is_taken_away_needs_no_decision(accepted: bool) -> None:
    before = _decided(_check_all_fields(_queue(sources=("direct",))), "model", PROMPT_SHIELD_USER_TERM, accepted=accepted)

    after = reconcile_authoritative_reviews(before, _with_rows_of(before, _check_all_fields(_queue(sources=()))), turn_start=before)

    assert _statuses(after) == []


def test_a_source_behind_a_shield_is_not_part_of_the_decision() -> None:
    state = _queue(sources=("direct",))

    assert _prompt_shield_matter(_model_of(state), state)["sources"] == [("pool", "direct", "csv")]


def test_a_source_under_the_name_of_a_branch_counts() -> None:
    state = _joined("coalesce", left="shield", right="shield", first="left")
    without_step = replace(state, nodes=tuple(node for node in state.nodes if node.id != "right_step"))
    direct = replace(state.sources["source"], on_success="right_out")
    fed = replace(without_step, sources={**state.sources, "direct": direct})

    assert not fed.validate().errors
    assert _shield_state(fed) == "B"
    assert _prompt_shield_matter(_model_of(fed), fed)["sources"] == [("join", "direct", "csv")]


def test_a_removed_llm_steps_accepted_shield_decision_is_owed_by_the_next_llm_step() -> None:
    before = _decided(_state(_model("rows")), "model", PROMPT_SHIELD_USER_TERM, accepted=True)
    next_model = replace(_model("rows"), id="next_model")

    after = reconcile_authoritative_reviews(before, _state(next_model), turn_start=before)

    assert [row["status"] for row in _rows(after, "next_model") if row["user_term"] == PROMPT_SHIELD_USER_TERM] == ["pending"]


@pytest.mark.parametrize("written", ["pool ", " pool", "pool\n", "pool\u00a0"])
def test_the_decision_reads_names_as_a_run_does(written: str) -> None:
    """Exercise the stream index directly. The draft editor requires already trimmed connections."""
    for step in ("web_scrape", "shield"):
        state = _check_all_fields(_queue(sources=(), step=step))
        first, pool, model = state.nodes
        graph = build_output_stream_graph((replace(first, on_success=written), pool, model), state.sources)
        walk = _shield_upstream(model, graph)
        assert walk.shielded is (step == "shield")
        assert walk.untrusted_plugins == ({"web_scrape"} if step == "web_scrape" else set())
        assert _prompt_shield_upstream_paths(model, walk) == _prompt_shield_matter(model, state)["upstream_paths"]


@pytest.mark.parametrize(("first", "last"), [("right", "left"), ("left", "right")], ids=["shielded_text_wins", "open_text_wins"])
def test_which_branch_wins_a_shared_field_is_part_of_the_decision(first: str, last: str) -> None:
    """The branch listed last wins a field both carry, so another order can bring other text to the LLM step."""

    before = _decided(_merged(first), "model", PROMPT_SHIELD_USER_TERM, accepted=True)
    swapped = _with_rows_of(before, _merged(last))

    assert _statuses(reconcile_authoritative_reviews(before, swapped, turn_start=before)) == ["pending"]
    assert _statuses(reconcile_authoritative_reviews(before, before, turn_start=before)) == ["resolved"]
    assert _shield_state(swapped) == "B"
    assert control_coverage_findings(swapped, PluginCapability.PROMPT_SHIELD) != ()


@pytest.mark.parametrize(
    "state",
    [
        *(_joined(kind, left="shield", right="web_scrape", first="right") for kind in ("coalesce", "row_union")),
        *(_joined(kind, left="pass", right="pass", first="left") for kind in ("coalesce", "row_union")),
        _nested(inner="web_scrape", outer="shield", inner_first=False),
        _queue(sources=("direct",)),
        _queue(sources=("direct",), step="pass"),
    ],
    ids=["coalesce_scrape", "row_union_scrape", "coalesce_pass", "row_union_pass", "nested", "queue_shield", "queue_pass"],
)
def test_the_drafts_of_this_file_are_valid(state: CompositionState) -> None:
    assert [error.message for error in state.validate().errors] == []
