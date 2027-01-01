"""Adjacent required-control coverage over authored pipeline streams."""

from __future__ import annotations

from dataclasses import replace

import pytest

from elspeth.contracts.composer_state import NodeType
from elspeth.contracts.plugin_capabilities import PluginCapability
from elspeth.contracts.schema_contract import FieldContract, PipelineRow, SchemaContract
from elspeth.plugins.infrastructure.templates import DeclaredFields, TemplateRow
from elspeth.plugins.transforms.llm import query_input_fields
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.interpretation_state import prompt_shield_recommendation_warning_groups
from elspeth.web.plugin_policy.coverage import (
    build_output_stream_graph,
    control_coverage_findings,
    control_coverage_repair,
    declared_control_scan_scopes,
)


def _node(
    node_id: str,
    plugin: str | None,
    input_stream: str,
    on_success: str | None,
    *,
    node_type: NodeType = "transform",
    options: dict[str, object] | None = None,
    routes: dict[str, str] | None = None,
    fork_to: tuple[str, ...] | None = None,
    on_error: str | None = None,
) -> NodeSpec:
    return NodeSpec(
        id=node_id,
        node_type=node_type,
        plugin=plugin,
        input=input_stream,
        on_success=on_success,
        on_error=("discard" if node_type in ("transform", "gate") else None) if on_error is None else on_error,
        options=options or {},
        condition="True" if node_type == "gate" else None,
        routes=routes,
        fork_to=fork_to,
        branches=None,
        policy=None,
        merge=None,
    )


def _queue(queue_id: str) -> NodeSpec:
    return _node(queue_id, None, queue_id, None, node_type="queue")


def _row_union(node_id: str, branches: dict[str, str], on_success: str) -> NodeSpec:
    return replace(
        _node(node_id, None, next(iter(branches.values())), on_success, node_type="row_union"),
        branches=branches,
    )


def _coalesce(node_id: str, branches: dict[str, str]) -> NodeSpec:
    return replace(
        _node(node_id, None, next(iter(branches.values())), None, node_type="coalesce"),
        branches=branches,
        policy="require_all",
        merge="union",
    )


def _source(target: str, *, plugin: str = "csv") -> SourceSpec:
    return SourceSpec(
        plugin=plugin,
        on_success=target,
        options={"path": "rows.csv", "schema": {"mode": "observed"}},
        on_validation_failure="discard",
    )


def _state(
    *nodes: NodeSpec,
    source_target: str = "model_in",
    sources: dict[str, SourceSpec] | None = None,
    sinks: tuple[str, ...] = ("main",),
) -> CompositionState:
    return CompositionState(
        sources=sources or {"source": _source(source_target)},
        nodes=nodes,
        edges=(),
        outputs=tuple(
            OutputSpec(
                name=name,
                plugin="json",
                options={"path": f"{name}.jsonl", "schema": {"mode": "observed"}},
                on_write_failure="discard",
            )
            for name in sinks
        ),
        metadata=PipelineMetadata(),
        version=1,
    )


def _model(
    node_id: str = "judge",
    input_stream: str = "model_in",
    on_success: str = "main",
    *,
    input_fields: tuple[str, ...] | None = ("prompt",),
    response_field: str = "llm_response",
    output_fields: list[dict[str, object]] | None = None,
    queries: object | None = None,
    on_error: str = "discard",
) -> NodeSpec:
    options: dict[str, object] = {
        "system_prompt": "Assess the submitted text.",
        "prompt_template": "Assess {{ row.prompt }}.",
        "response_field": response_field,
    }
    if input_fields is not None:
        options["required_input_fields"] = list(input_fields)
    if output_fields is not None:
        options["output_fields"] = output_fields
    if queries is not None:
        options["queries"] = queries
    return _node(node_id, "llm", input_stream, on_success, options=options, on_error=on_error)


def _shield(
    node_id: str,
    input_stream: str,
    on_success: str,
    *,
    fields: tuple[str, ...] | str = ("prompt",),
    analysis_type: str = "both",
    plugin: str = "azure_prompt_shield",
) -> NodeSpec:
    options: dict[str, object] = {"fields": fields if isinstance(fields, str) else list(fields)}
    if plugin == "azure_prompt_shield":
        options["analysis_type"] = analysis_type
    return _node(node_id, plugin, input_stream, on_success, options=options)


def _safety(
    node_id: str,
    input_stream: str,
    on_success: str,
    *,
    fields: tuple[str, ...] | str = ("llm_response",),
    plugin: str = "azure_content_safety",
) -> NodeSpec:
    options: dict[str, object] = {"fields": fields if isinstance(fields, str) else list(fields)}
    if plugin == "azure_content_safety":
        options["thresholds"] = {"hate": 4, "violence": 4, "sexual": 4, "self_harm": 4}
    else:
        options["source"] = "OUTPUT"
    return _node(node_id, plugin, input_stream, on_success, options=options)


def _plain(node_id: str, input_stream: str, on_success: str) -> NodeSpec:
    return _node(node_id, "passthrough", input_stream, on_success, options={"schema": {"mode": "observed"}})


def _findings(state: CompositionState, capability: PluginCapability) -> tuple[tuple[str, str], ...]:
    return tuple((finding.component_id, finding.reason) for finding in control_coverage_findings(state, capability))


@pytest.mark.parametrize(
    ("state", "covered"),
    [
        (_state(_model()), False),
        (_state(_shield("shield", "raw", "model_in"), _model(), source_target="raw"), True),
        (_state(_safety("wrong_role", "raw", "model_in", fields=("prompt",)), _model(), source_target="raw"), False),
        (_state(_model(on_success="shield_in"), _shield("shield", "shield_in", "main")), False),
        (
            _state(
                _shield("shield", "raw", "tidy_in"),
                _plain("tidy", "tidy_in", "model_in"),
                _model(),
                source_target="raw",
            ),
            True,
        ),
        (
            _state(
                _shield("shield", "raw", "rewrite_in"),
                _node("rewrite", "value_transform", "rewrite_in", "model_in"),
                _model(),
                source_target="raw",
            ),
            False,
        ),
    ],
)
def test_prompt_shield_requires_adjacent_input_control(state: CompositionState, covered: bool) -> None:
    assert (control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()) is covered


def test_prompt_shield_requires_every_declared_and_query_input_field() -> None:
    model = _model(
        input_fields=("prompt", "context"),
        queries={"review": {"input_fields": {"evidence": "evidence_text"}}},
    )
    partial = _state(
        _shield("shield", "raw", "model_in", fields=("prompt", "context")),
        model,
        source_target="raw",
    )
    complete = replace(
        partial,
        nodes=(
            _shield("shield", "raw", "model_in", fields=("prompt", "context", "evidence_text")),
            model,
        ),
    )

    finding = control_coverage_findings(partial, PluginCapability.PROMPT_SHIELD)[0]
    assert finding.protected_fields == ("context", "evidence_text", "prompt")
    assert control_coverage_findings(complete, PluginCapability.PROMPT_SHIELD) == ()


def test_ordered_query_internal_outputs_are_not_external_model_inputs() -> None:
    model = _model(
        input_fields=("text",),
        queries=[
            {"name": "draft", "input_fields": {"text": "text"}, "template": "Draft {{ row.text }}."},
            {
                "name": "polish",
                "input_fields": {"draft": "draft_llm_response", "text": "text"},
                "template": "Polish {{ row.draft }} using {{ row.text }}.",
            },
        ],
    )
    model = replace(model, options={**model.options, "query_input_mode": "ordered"})
    state = _state(
        _shield("shield", "raw", "model_in", fields=("text",)),
        model,
        source_target="raw",
    )

    assert query_input_fields(model.options).external == frozenset({"text"})
    assert _findings(state, PluginCapability.PROMPT_SHIELD) == (("judge", "inter_query_control_required"),)


@pytest.mark.parametrize("declared", [None, (), ("", "prompt")])
def test_only_all_fields_covers_an_unprovable_model_input(declared: tuple[str, ...] | None) -> None:
    model = _model(input_fields=declared)
    scoped = _state(_shield("shield", "raw", "model_in"), model, source_target="raw")
    all_fields = replace(scoped, nodes=(_shield("shield", "raw", "model_in", fields="all"), model))

    assert _findings(scoped, PluginCapability.PROMPT_SHIELD) == (("judge", "input_fields_unprovable"),)
    assert control_coverage_findings(all_fields, PluginCapability.PROMPT_SHIELD) == ()


@pytest.mark.parametrize(
    "nodes",
    [
        (
            _shield("shield", "raw", "gate_in"),
            _node("gate", None, "gate_in", None, node_type="gate", routes={"true": "model_in", "false": "model_in"}),
            _model(),
        ),
        (_shield("shield", "raw", "rows"), _queue("rows"), _model(input_stream="rows")),
        (_shield("shield", "raw", "branch"), _row_union("union", {"a": "branch"}, "model_in"), _model()),
        (
            _safety("extra_content_check", "raw", "shield_in", fields=("prompt",)),
            _shield("shield", "shield_in", "model_in"),
            _model(),
        ),
        (
            _shield("shield", "raw", "extra_check_in"),
            _safety("extra_content_check", "extra_check_in", "model_in", fields=("prompt",)),
            _model(),
        ),
    ],
)
def test_prompt_shield_allows_only_routing_and_pass_through_checks_between(nodes: tuple[NodeSpec, ...]) -> None:
    assert control_coverage_findings(_state(*nodes, source_target="raw"), PluginCapability.PROMPT_SHIELD) == ()


def test_prompt_shield_behind_queue_covers_every_queue_source() -> None:
    state = _state(
        _queue("rows"),
        _shield("shield", "rows", "model_in"),
        _model(),
        sources={"one": _source("rows"), "two": _source("rows", plugin="power_automate")},
    )
    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()


def test_prompt_shield_before_queue_fails_when_an_unshielded_source_also_enters() -> None:
    state = _state(
        _shield("shield", "one", "rows"),
        _queue("rows"),
        _model(input_stream="rows"),
        sources={"one": _source("one"), "two": _source("rows")},
    )
    assert _findings(state, PluginCapability.PROMPT_SHIELD) == (("judge", "input_not_dominated"),)


def test_both_check_orders_between_source_and_model_are_valid() -> None:
    safety_then_shield = _state(
        _safety("content", "raw", "shield_in", fields=("prompt",)),
        _shield("shield", "shield_in", "model_in"),
        _model(),
        source_target="raw",
    )
    shield_then_safety = _state(
        _shield("shield", "raw", "content_in"),
        _safety("content", "content_in", "model_in", fields=("prompt",)),
        _model(),
        source_target="raw",
    )
    assert control_coverage_findings(safety_then_shield, PluginCapability.PROMPT_SHIELD) == ()
    assert control_coverage_findings(shield_then_safety, PluginCapability.PROMPT_SHIELD) == ()


@pytest.mark.parametrize(
    ("state", "covered"),
    [
        (_state(_model()), False),
        (_state(_model(on_success="safety_in"), _safety("safety", "safety_in", "main")), True),
        (
            _state(
                _model(on_success="ordinary_in"),
                _plain("ordinary", "ordinary_in", "safety_in"),
                _safety("safety", "safety_in", "main"),
            ),
            False,
        ),
        (_state(_safety("safety", "raw", "model_in", fields=("prompt",)), _model(), source_target="raw"), False),
        (
            _state(
                _model(on_success="shield_in"),
                _shield("extra_shield", "shield_in", "safety_in"),
                _safety("safety", "safety_in", "main"),
            ),
            True,
        ),
    ],
)
def test_content_safety_requires_adjacent_output_control(state: CompositionState, covered: bool) -> None:
    assert (control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()) is covered


def test_content_safety_uses_model_owned_raw_and_structured_text_fields() -> None:
    model = _model(
        response_field="answer",
        output_fields=[
            {"suffix": "summary", "type": "string"},
            {"suffix": "label", "type": "enum", "values": ["one", "two"]},
            {"suffix": "score", "type": "number"},
            {"suffix": "accepted", "type": "boolean"},
        ],
        on_success="safety_in",
    )
    partial = _state(model, _safety("safety", "safety_in", "main", fields=("answer", "summary")))
    complete = replace(
        partial,
        nodes=(model, _safety("safety", "safety_in", "main", fields=("answer", "summary", "label"))),
    )

    finding = control_coverage_findings(partial, PluginCapability.CONTENT_SAFETY)[0]
    assert finding.protected_fields == ("answer", "label", "summary")
    assert control_coverage_findings(complete, PluginCapability.CONTENT_SAFETY) == ()


def test_content_safety_uses_multi_query_raw_and_structured_text_names() -> None:
    model = _model(
        response_field="reply",
        queries={
            "review": {
                "input_fields": {"prompt": "prompt"},
                "output_fields": [
                    {"suffix": "rationale", "type": "string"},
                    {"suffix": "score", "type": "integer"},
                ],
            }
        },
        on_success="safety_in",
    )
    state = _state(model, _safety("safety", "safety_in", "main", fields=("review_reply", "review_rationale")))
    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


@pytest.mark.parametrize(
    "nodes",
    [
        (
            _model(on_success="gate_in"),
            _node("gate", None, "gate_in", None, node_type="gate", routes={"true": "safety_in", "false": "safety_in"}),
            _safety("safety", "safety_in", "main"),
        ),
        (_model(on_success="rows"), _queue("rows"), _safety("safety", "rows", "main")),
        (_model(on_success="branch"), _row_union("union", {"a": "branch"}, "safety_in"), _safety("safety", "safety_in", "main")),
    ],
)
def test_content_safety_allows_routing_steps_between_model_and_control(nodes: tuple[NodeSpec, ...]) -> None:
    assert control_coverage_findings(_state(*nodes), PluginCapability.CONTENT_SAFETY) == ()


@pytest.mark.parametrize("intervening", ["gate", "prompt_shield", "content_safety"])
@pytest.mark.parametrize(("on_error", "covered"), [("errors", False), ("discard", True)])
def test_intervening_steps_must_discard_their_error_route(intervening: str, on_error: str, covered: bool) -> None:
    if intervening == "gate":
        middle = _node(
            "between",
            None,
            "between_in",
            None,
            node_type="gate",
            routes={"true": "safety_in", "false": "safety_in"},
            on_error=on_error,
        )
    elif intervening == "prompt_shield":
        middle = replace(_shield("between", "between_in", "safety_in"), on_error=on_error)
    else:
        middle = replace(_safety("between", "between_in", "safety_in", fields=("other",)), on_error=on_error)
        covered = True
    state = _state(
        _model(on_success="between_in"),
        middle,
        _safety("safety", "safety_in", "main"),
        sinks=("main", "errors"),
    )

    assert (control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()) is covered


def test_gate_discard_route_reaches_nobody_and_does_not_need_a_control() -> None:
    state = _state(
        _model(on_success="gate_in"),
        _node(
            "gate",
            None,
            "gate_in",
            None,
            node_type="gate",
            routes={"keep": "safety_in", "drop": "discard"},
        ),
        _safety("safety", "safety_in", "main"),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


@pytest.mark.parametrize("shape", ["gates", "row_union"])
def test_converging_routes_are_not_treated_as_a_loop(shape: str) -> None:
    split = _node(
        "split",
        None,
        "split_in",
        None,
        node_type="gate",
        routes={"true": "fork", "false": "discard"},
        fork_to=("left", "right"),
    )
    if shape == "gates":
        middle = (
            _node("left_gate", None, "left", None, node_type="gate", routes={"true": "rows", "false": "rows"}),
            _node("right_gate", None, "right", None, node_type="gate", routes={"true": "rows", "false": "rows"}),
            _queue("rows"),
        )
        safety_input = "rows"
    else:
        middle = (_row_union("union", {"left": "left", "right": "right"}, "safety_in"),)
        safety_input = "safety_in"
    state = _state(
        _model(on_success="split_in"),
        split,
        *middle,
        _safety("safety", safety_input, "main"),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


def test_content_safety_requires_every_gate_branch() -> None:
    gate = _node(
        "fork",
        None,
        "gate_in",
        None,
        node_type="gate",
        routes={"true": "fork", "false": "fork"},
        fork_to=("left", "right"),
    )
    partial = _state(
        _model(on_success="gate_in"),
        gate,
        _safety("left_safety", "left", "main"),
        sinks=("main", "right"),
    )
    complete = replace(
        partial,
        nodes=(*partial.nodes, _safety("right_safety", "right", "main")),
        outputs=partial.outputs[:1],
    )

    assert _findings(partial, PluginCapability.CONTENT_SAFETY) == (("judge", "output_not_post_dominated"),)
    assert control_coverage_findings(complete, PluginCapability.CONTENT_SAFETY) == ()


def test_coalesce_is_processing_not_an_adjacent_routing_step() -> None:
    state = _state(
        _model(on_success="model_done"),
        _coalesce("merge", {"answer": "model_done"}),
        _safety("safety", "merge", "main"),
    )
    assert _findings(state, PluginCapability.CONTENT_SAFETY) == (("judge", "output_not_post_dominated"),)


def test_consecutive_aws_controls_cover_more_than_32_text_fields() -> None:
    output_fields = [{"suffix": f"text_{index}", "type": "string"} for index in range(33)]
    protected = ("answer", *(f"text_{index}" for index in range(33)))
    model = _model(response_field="answer", output_fields=output_fields, on_success="first_check")
    state = _state(
        model,
        _safety("first", "first_check", "second_check", fields=protected[:32], plugin="aws_bedrock_content_safety"),
        _safety("second", "second_check", "main", fields=protected[32:], plugin="aws_bedrock_content_safety"),
    )
    one_oversized = replace(
        state,
        nodes=(model, _safety("one", "first_check", "main", fields=protected, plugin="aws_bedrock_content_safety")),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()
    assert _findings(one_oversized, PluginCapability.CONTENT_SAFETY) == (("judge", "output_not_post_dominated"),)


def test_consecutive_aws_prompt_shields_cover_more_than_32_input_fields() -> None:
    protected = tuple(f"prompt_{index}" for index in range(33))
    model = _model(input_fields=protected)
    state = _state(
        _shield(
            "first",
            "raw",
            "second_check",
            fields=protected[:32],
            plugin="aws_bedrock_prompt_shield",
        ),
        _shield(
            "second",
            "second_check",
            "model_in",
            fields=protected[32:],
            plugin="aws_bedrock_prompt_shield",
        ),
        model,
        source_target="raw",
    )
    one_oversized = replace(
        state,
        nodes=(
            _shield(
                "one",
                "raw",
                "model_in",
                fields=protected,
                plugin="aws_bedrock_prompt_shield",
            ),
            model,
        ),
    )

    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()
    assert _findings(one_oversized, PluginCapability.PROMPT_SHIELD) == (("judge", "input_not_dominated"),)
    assert control_coverage_repair(control_coverage_findings(one_oversized, PluginCapability.PROMPT_SHIELD)[0]).endswith(
        "use consecutive controls if the selected control cannot name every field at once."
    )


def test_different_model_fields_must_be_checked_before_their_shared_queue() -> None:
    shared = _state(
        _model("draft", "draft_in", "rows", response_field="draft_text"),
        _model("polish", "polish_in", "rows", response_field="polished_text"),
        _queue("rows"),
        _safety("shared", "rows", "main", fields=("draft_text", "polished_text")),
        sources={"draft_source": _source("draft_in"), "polish_source": _source("polish_in")},
    )
    local = _state(
        _model("draft", "draft_in", "draft_check", response_field="draft_text"),
        _safety("draft_safety", "draft_check", "rows", fields=("draft_text",)),
        _model("polish", "polish_in", "polish_check", response_field="polished_text"),
        _safety("polish_safety", "polish_check", "rows", fields=("polished_text",)),
        _queue("rows"),
        _plain("release", "rows", "main"),
        sources={"draft_source": _source("draft_in"), "polish_source": _source("polish_in")},
    )

    assert {finding.component_id for finding in control_coverage_findings(shared, PluginCapability.CONTENT_SAFETY)} == {
        "draft",
        "polish",
    }
    assert control_coverage_findings(local, PluginCapability.CONTENT_SAFETY) == ()


def test_model_to_model_chain_has_local_controls_on_both_sides() -> None:
    state = _state(
        _shield("draft_shield", "raw", "draft_in"),
        _model("draft", "draft_in", "draft_check", response_field="draft_text"),
        _safety("draft_safety", "draft_check", "polish_shield_in", fields=("draft_text",)),
        _shield("polish_shield", "polish_shield_in", "polish_in", fields=("draft_text",)),
        _model("polish", "polish_in", "polish_check", input_fields=("draft_text",), response_field="polished_text"),
        _safety("polish_safety", "polish_check", "main", fields=("polished_text",)),
        source_target="raw",
    )
    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()
    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


def test_llm_error_and_source_validation_failure_keep_released_discard_rule() -> None:
    transform = _state(
        _model(on_success="safety_in", on_error="quarantine"),
        _safety("safety", "safety_in", "main"),
        sinks=("main", "quarantine"),
    )
    source = SourceSpec(
        plugin="llm",
        on_success="safety_in",
        options={"prompt_template": "Write a short response.", "response_field": "answer"},
        on_validation_failure="quarantine",
    )
    source_state = _state(
        _safety("safety", "safety_in", "main", fields=("answer",)),
        sources={"model_source": source},
        sinks=("main", "quarantine"),
    )

    assert _findings(transform, PluginCapability.CONTENT_SAFETY) == (("judge", "output_error_route_not_post_dominated"),)
    assert _findings(source_state, PluginCapability.CONTENT_SAFETY) == (
        ("source:model_source", "output_validation_failure_route_not_post_dominated"),
    )


def test_each_distinct_output_gap_reason_is_reported_once_per_model_site() -> None:
    transform = _state(
        _model(on_error="errors"),
        sinks=("main", "errors"),
    )
    source = SourceSpec(
        plugin="llm",
        on_success="main",
        options={"prompt_template": "Write a short response.", "response_field": "answer"},
        on_validation_failure="errors",
    )
    source_state = _state(sources={"model_source": source}, sinks=("main", "errors"))

    assert _findings(transform, PluginCapability.CONTENT_SAFETY) == (
        ("judge", "output_not_post_dominated"),
        ("judge", "output_error_route_not_post_dominated"),
    )
    assert _findings(source_state, PluginCapability.CONTENT_SAFETY) == (
        ("source:model_source", "output_not_post_dominated"),
        ("source:model_source", "output_validation_failure_route_not_post_dominated"),
    )


def test_llm_source_requires_direct_content_safety_for_every_text_field() -> None:
    source = SourceSpec(
        plugin="llm",
        on_success="safety_in",
        options={
            "prompt_template": "Write a short response.",
            "response_field": "answer",
            "output_fields": [{"suffix": "summary", "type": "string"}, {"suffix": "score", "type": "integer"}],
        },
        on_validation_failure="discard",
    )
    state = _state(
        _safety("safety", "safety_in", "main", fields=("answer", "summary")),
        sources={"model_source": source},
    )
    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


def test_additional_check_is_never_a_placement_finding_by_itself() -> None:
    checks_only = _state(
        _shield("shield", "raw", "content_in"),
        _safety("safety", "content_in", "main", fields=("prompt",)),
        source_target="raw",
    )
    assert control_coverage_findings(checks_only, PluginCapability.PROMPT_SHIELD) == ()
    assert control_coverage_findings(checks_only, PluginCapability.CONTENT_SAFETY) == ()


def test_refusal_names_model_fields_and_intervening_neighbor() -> None:
    output_state = _state(
        _model(on_success="tidy_in"),
        _plain("tidy", "tidy_in", "safety_in"),
        _safety("safety", "safety_in", "main"),
    )
    input_state = _state(
        _shield("shield", "raw", "tidy_in"),
        _node("tidy", "value_transform", "tidy_in", "model_in"),
        _model(),
        source_target="raw",
    )

    assert control_coverage_repair(control_coverage_findings(output_state, PluginCapability.CONTENT_SAFETY)[0]) == (
        "Put the content safety step directly after 'judge', with fields [llm_response]; move 'tidy' behind it; "
        "use consecutive controls if the selected control cannot name every field at once."
    )
    assert control_coverage_repair(control_coverage_findings(input_state, PluginCapability.PROMPT_SHIELD)[0]) == (
        "Put the prompt shield step directly before 'judge', with fields [prompt]; move 'tidy' before it; "
        "use consecutive controls if the selected control cannot name every field at once."
    )

    output_repaired = _state(
        _model(on_success="safety_in"),
        _safety("safety", "safety_in", "tidy_in"),
        _plain("tidy", "tidy_in", "main"),
    )
    input_repaired = _state(
        _plain("tidy", "raw", "shield_in"),
        _shield("shield", "shield_in", "model_in"),
        _model(),
        source_target="raw",
    )
    assert control_coverage_findings(output_repaired, PluginCapability.CONTENT_SAFETY) == ()
    assert control_coverage_findings(input_repaired, PluginCapability.PROMPT_SHIELD) == ()


def test_input_repair_moves_passthrough_and_changing_step_before_shield() -> None:
    refused = _state(
        _shield("shield", "raw", "plain_in"),
        _plain("plain", "plain_in", "rewrite_in"),
        _node("rewrite", "value_transform", "rewrite_in", "model_in"),
        _model(),
        source_target="raw",
    )

    finding = control_coverage_findings(refused, PluginCapability.PROMPT_SHIELD)[0]
    assert "move 'rewrite' before it" in control_coverage_repair(finding)
    ((component, warning),) = prompt_shield_recommendation_warning_groups(refused)
    assert component == "node:judge"
    assert "after 'rewrite'" in warning

    repaired = _state(
        _node("rewrite", "value_transform", "raw", "shield_in"),
        _shield("shield", "shield_in", "plain_in"),
        _plain("plain", "plain_in", "model_in"),
        _model(),
        source_target="raw",
    )
    assert control_coverage_findings(repaired, PluginCapability.PROMPT_SHIELD) == ()
    assert prompt_shield_recommendation_warning_groups(repaired) == ()


@pytest.mark.parametrize("plugin", ["azure_prompt_shield", "aws_bedrock_prompt_shield"])
def test_unprovable_input_repair_can_be_followed_for_each_shield_family(plugin: str) -> None:
    unprovable = _state(_model(input_fields=None))
    finding = control_coverage_findings(unprovable, PluginCapability.PROMPT_SHIELD)[0]
    assert control_coverage_repair(finding) == (
        "Name every row field the prompt of 'judge' reads in its required_input_fields, and put the same fields into the "
        "prompt shield step directly before it. A shield that accepts fields: 'all' can use that instead. If one shield "
        "cannot name every field at once, use consecutive prompt shield steps directly before 'judge'."
    )

    declared = _model(input_fields=("prompt",))
    repaired = _state(
        _shield("shield", "raw", "model_in", fields=("prompt",), plugin=plugin),
        declared,
        source_target="raw",
    )
    assert control_coverage_findings(repaired, PluginCapability.PROMPT_SHIELD) == ()


@pytest.mark.parametrize(
    ("shield_plugin", "safety_plugin"),
    [
        ("azure_prompt_shield", "azure_content_safety"),
        ("aws_bedrock_prompt_shield", "aws_bedrock_content_safety"),
    ],
)
def test_every_repair_reason_can_be_followed_for_each_control_family(shield_plugin: str, safety_plugin: str) -> None:
    input_missing = _state(_model())
    input_finding = control_coverage_findings(input_missing, PluginCapability.PROMPT_SHIELD)[0]
    assert input_finding.reason == "input_not_dominated"
    assert control_coverage_repair(input_finding).endswith(
        "use consecutive controls if the selected control cannot name every field at once."
    )
    input_repaired = _state(
        _shield("shield", "raw", "model_in", plugin=shield_plugin),
        _model(),
        source_target="raw",
    )
    assert control_coverage_findings(input_repaired, PluginCapability.PROMPT_SHIELD) == ()

    output_missing = _state(_model(on_success="main"))
    output_finding = control_coverage_findings(output_missing, PluginCapability.CONTENT_SAFETY)[0]
    assert output_finding.reason == "output_not_post_dominated"
    assert control_coverage_repair(output_finding).endswith(
        "use consecutive controls if the selected control cannot name every field at once."
    )
    output_repaired = _state(
        _model(on_success="safety_in"),
        _safety("safety", "safety_in", "main", plugin=safety_plugin),
    )
    assert control_coverage_findings(output_repaired, PluginCapability.CONTENT_SAFETY) == ()

    error_route = _state(
        _model(on_success="safety_in", on_error="errors"),
        _safety("safety", "safety_in", "main", plugin=safety_plugin),
        sinks=("main", "errors"),
    )
    error_finding = control_coverage_findings(error_route, PluginCapability.CONTENT_SAFETY)[0]
    assert error_finding.reason == "output_error_route_not_post_dominated"
    assert control_coverage_repair(error_finding) == "Set 'judge' on_error to 'discard'."
    error_repaired = replace(error_route, nodes=(replace(error_route.nodes[0], on_error="discard"), error_route.nodes[1]))
    assert control_coverage_findings(error_repaired, PluginCapability.CONTENT_SAFETY) == ()

    model_source = SourceSpec(
        plugin="llm",
        on_success="safety_in",
        options={"prompt_template": "Write a short answer.", "response_field": "answer"},
        on_validation_failure="errors",
    )
    source_route = _state(
        _safety("safety", "safety_in", "main", fields=("answer",), plugin=safety_plugin),
        sources={"model_source": model_source},
        sinks=("main", "errors"),
    )
    source_finding = control_coverage_findings(source_route, PluginCapability.CONTENT_SAFETY)[0]
    assert source_finding.reason == "output_validation_failure_route_not_post_dominated"
    assert control_coverage_repair(source_finding) == "Set 'source:model_source' on_validation_failure to 'discard'."
    source_repaired = replace(
        source_route,
        sources={"model_source": replace(model_source, on_validation_failure="discard")},
    )
    assert control_coverage_findings(source_repaired, PluginCapability.CONTENT_SAFETY) == ()


def test_control_scope_is_parsed_by_each_control_family() -> None:
    azure_all = _shield("azure", "in", "out", fields="all")
    aws_32 = _safety(
        "aws",
        "in",
        "out",
        fields=tuple(f"field_{index}" for index in range(32)),
        plugin="aws_bedrock_content_safety",
    )
    aws_33 = replace(aws_32, options={**aws_32.options, "fields": [f"field_{index}" for index in range(33)]})

    assert declared_control_scan_scopes(azure_all) == "all"
    assert len(declared_control_scan_scopes(aws_32)) == 32
    assert declared_control_scan_scopes(aws_33) == ()


def test_header_and_normalized_names_read_the_same_adjacent_value() -> None:
    contract = SchemaContract(
        mode="FLEXIBLE",
        fields=(FieldContract("prompt_text", "Prompt Text", str, True, "declared"),),
        locked=True,
    )
    row = PipelineRow({"prompt_text": "same value"}, contract)
    model_view = TemplateRow.project(row, DeclaredFields(frozenset({"prompt_text"})))

    state = _state(
        _shield("shield", "raw", "model_in", fields=("Prompt Text",)),
        _model(input_fields=("Prompt Text",)),
        source_target="raw",
    )

    assert row["Prompt Text"] == row["prompt_text"] == model_view["Prompt Text"] == model_view["prompt_text"]
    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()


def test_stream_graph_is_insertion_order_independent_and_queue_aware() -> None:
    producer = _plain("producer", "raw", "rows")
    queue = _queue("rows")
    consumer = _plain("consumer", "rows", "main")
    forward = build_output_stream_graph((producer, queue, consumer), {"source": _source("raw")})
    reverse = build_output_stream_graph((consumer, queue, producer), {"source": _source("raw")})

    assert tuple(node.id for node in forward.queue_predecessors["rows"]) == ("producer",)
    assert tuple(node.id for node in forward.consumers_by_stream["rows"]) == ("consumer",)
    assert tuple(node.id for node in forward.producers_by_stream["rows"]) == ("rows",)
    assert forward == reverse


def test_cycles_fail_closed_without_recursion() -> None:
    state = _state(
        _model(on_success="loop_a"),
        _node("gate_a", None, "loop_a", None, node_type="gate", routes={"true": "loop_b", "false": "loop_b"}),
        _node("gate_b", None, "loop_b", None, node_type="gate", routes={"true": "loop_a", "false": "loop_a"}),
    )
    assert _findings(state, PluginCapability.CONTENT_SAFETY) == (("judge", "output_not_post_dominated"),)


def test_malformed_stream_and_control_shapes_fail_closed_without_raising() -> None:
    malformed_source = replace(_source("model_in"), on_success=[])
    malformed_control = replace(_shield("shield", "raw", "model_in"), options={"fields": ["prompt", 7]})

    assert _findings(_state(_model(), sources={"source": malformed_source}), PluginCapability.PROMPT_SHIELD) == (
        ("judge", "input_not_dominated"),
    )
    assert _findings(_state(malformed_control, _model(), source_target="raw"), PluginCapability.PROMPT_SHIELD) == (
        ("judge", "input_not_dominated"),
    )
