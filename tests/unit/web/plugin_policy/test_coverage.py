"""Queue-aware required-control coverage over authored pipeline streams."""

from __future__ import annotations

from dataclasses import replace

import pytest

from elspeth.contracts.plugin_capabilities import PluginCapability
from elspeth.plugins.infrastructure.discovery import create_dynamic_hookimpl
from elspeth.plugins.infrastructure.manager import PluginManager
from elspeth.plugins.sources.llm.source import LLMSource
from elspeth.web.composer._producer_resolver import _IMPLICIT_SELF_PUBLISHING_NODE_TYPES
from elspeth.web.composer.state import (
    CompositionState,
    NodeSpec,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
    _validate_prompt_template_variable_bindings,
)
from elspeth.web.plugin_policy.coverage import (
    _declared_scan_scopes,
    _translate_protected_fields_through_mapper,
    build_output_stream_graph,
    control_coverage_findings,
)


@pytest.fixture
def llm_source_policy_manager(monkeypatch: pytest.MonkeyPatch) -> PluginManager:
    """Give coverage an isolated registry with the canonical LLM source."""
    manager = PluginManager()
    manager.register_builtin_plugins()
    assert manager.get_source_by_name("llm") is LLMSource
    monkeypatch.setattr(
        "elspeth.web.plugin_policy.coverage.get_shared_plugin_manager",
        lambda: manager,
    )
    return manager


def _node(
    node_id: str,
    plugin: str | None,
    input_stream: str,
    on_success: str | None,
    *,
    node_type: str = "transform",
    options: dict[str, object] | None = None,
    routes: dict[str, str] | None = None,
    fork_to: tuple[str, ...] | None = None,
) -> NodeSpec:
    return NodeSpec(
        id=node_id,
        node_type=node_type,  # type: ignore[arg-type]
        plugin=plugin,
        input=input_stream,
        on_success=on_success,
        on_error="discard" if node_type in ("transform", "gate") else None,
        options=options or {},
        condition=None,
        routes=routes,
        fork_to=fork_to,
        branches=None,
        policy=None,
        merge=None,
    )


def _queue(queue_id: str) -> NodeSpec:
    return _node(queue_id, None, queue_id, None, node_type="queue")


def _row_union(
    *,
    branches: dict[str, str],
    on_success: str = "unioned_rows",
) -> NodeSpec:
    return replace(
        _node("variant_union", None, next(iter(branches.values())), on_success, node_type="row_union"),
        branches=branches,
    )


def _coalesce(node_id: str, branches: dict[str, str], *, merge: str = "union") -> NodeSpec:
    return replace(
        _node(node_id, None, next(iter(branches.values())), None, node_type="coalesce"),
        branches=branches,
        policy="require_all",
        merge=merge,
    )


def _state(*nodes: NodeSpec, source_target: str = "llm_in", sinks: tuple[str, ...] = ("main",)) -> CompositionState:
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success=source_target,
            options={"path": "rows.csv", "schema": {"mode": "observed"}},
            on_validation_failure="discard",
        ),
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


def _llm_source_state(
    *nodes: NodeSpec,
    source_name: str = "source",
    on_success: str = "main",
    on_validation_failure: str = "discard",
    response_field: str = "llm_response",
    other_sources: dict[str, SourceSpec] | None = None,
    sinks: tuple[str, ...] = ("main",),
) -> CompositionState:
    sources = dict(other_sources or {})
    sources[source_name] = SourceSpec(
        plugin="llm",
        on_success=on_success,
        options={
            "prompt_template": "Write one concise audit briefing.",
            "lookup": {"audience": "operators"},
            "response_field": response_field,
        },
        on_validation_failure=on_validation_failure,
    )
    return CompositionState(
        sources=sources,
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


def _llm(
    input_stream: str = "llm_in",
    on_success: str = "main",
    *,
    prompt_fields: tuple[str, ...] = ("prompt",),
    declared_prompt_fields: tuple[str, ...] | None = None,
    response_field: str = "llm_response",
) -> NodeSpec:
    declared_fields = prompt_fields if declared_prompt_fields is None else declared_prompt_fields
    return _node(
        "judge",
        "llm",
        input_stream,
        on_success,
        options={
            "system_prompt": "You judge each submitted prompt. Reply with a one-line verdict.",
            "prompt_template": " ".join(f"{{{{ row.{field} }}}}" for field in prompt_fields),
            "required_input_fields": list(declared_fields),
            "response_field": response_field,
        },
    )


def _shield(
    node_id: str,
    input_stream: str,
    on_success: str,
    *,
    analysis_type: str = "both",
    fields: tuple[str, ...] = ("prompt",),
    plugin: str = "azure_prompt_shield",
) -> NodeSpec:
    options: dict[str, object] = {"fields": list(fields)}
    if plugin == "azure_prompt_shield":
        options["analysis_type"] = analysis_type
    return _node(
        node_id,
        plugin,
        input_stream,
        on_success,
        options=options,
    )


def _safety(
    node_id: str,
    input_stream: str,
    on_success: str,
    *,
    threshold: int = 4,
    fields: tuple[str, ...] = ("llm_response",),
    plugin: str = "azure_content_safety",
) -> NodeSpec:
    options: dict[str, object] = {"fields": list(fields)}
    if plugin == "azure_content_safety":
        options["thresholds"] = {"hate": threshold, "violence": threshold, "sexual": threshold, "self_harm": threshold}
    return _node(
        node_id,
        plugin,
        input_stream,
        on_success,
        options=options,
    )


def _mapper(
    node_id: str,
    input_stream: str,
    on_success: str,
    mapping: object,
    *,
    select_only: object = False,
) -> NodeSpec:
    return _node(
        node_id,
        "field_mapper",
        input_stream,
        on_success,
        options={"mapping": mapping, "select_only": select_only},
    )


def test_power_automate_source_to_llm_keeps_ordinary_shield_requirement() -> None:
    from elspeth.web.interpretation_state import prompt_shield_recommendation_warning_pairs

    unshielded = _state(_llm())
    source_name, source = next(iter(unshielded.sources.items()))
    unshielded = replace(unshielded, sources={source_name: replace(source, plugin="power_automate")})
    findings = control_coverage_findings(unshielded, PluginCapability.PROMPT_SHIELD)
    assert any(finding.reason == "input_not_dominated" for finding in findings)
    assert prompt_shield_recommendation_warning_pairs(unshielded)

    shielded = _state(_shield("shield", "raw", "llm_in"), _llm(), source_target="raw")
    source_name, source = next(iter(shielded.sources.items()))
    shielded = replace(shielded, sources={source_name: replace(source, plugin="power_automate")})
    assert control_coverage_findings(shielded, PluginCapability.PROMPT_SHIELD) == ()
    assert prompt_shield_recommendation_warning_pairs(shielded) == ()


@pytest.mark.parametrize(
    ("state", "covered"),
    [
        (_state(_llm()), False),
        (_state(_shield("shield", "raw", "llm_in"), _llm(), source_target="raw"), True),
        # Role mismatch: OUTPUT control cannot satisfy INPUT coverage.
        (_state(_safety("wrong_role", "raw", "llm_in"), _llm(), source_target="raw"), False),
        # A shield after the LLM is too late.
        (_state(_llm(on_success="shield_in"), _shield("shield", "shield_in", "main")), False),
        # A single-analysis shield (a real non-blocking config) cannot receive blocking credit.
        (_state(_shield("shield", "raw", "llm_in", analysis_type="user_prompt"), _llm(), source_target="raw"), False),
        # An external-call result after a shield reintroduces untrusted content.
        (
            _state(
                _shield("shield", "raw", "fetch_in"),
                _node("fetch", "web_scrape", "fetch_in", "llm_in"),
                _llm(),
                source_target="raw",
            ),
            False,
        ),
    ],
)
def test_prompt_shield_input_coverage(state: CompositionState, covered: bool) -> None:
    assert (control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()) is covered


def test_prompt_shield_coverage_ignores_malformed_source_success_stream_without_raising() -> None:
    state = _state(_llm())
    state = replace(
        state,
        sources={
            "source": replace(
                state.sources["source"],
                on_success=[],  # type: ignore[arg-type]
            )
        },
    )

    findings = control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)

    assert [(finding.component_id, finding.component_type) for finding in findings] == [
        ("judge", "transform"),
    ]


@pytest.mark.parametrize(
    ("shield_fields", "covered"),
    [
        (("benign_label",), False),
        (("untrusted_prompt",), True),
    ],
)
def test_prompt_shield_input_coverage_requires_llm_field_scope(
    shield_fields: tuple[str, ...],
    covered: bool,
) -> None:
    state = _state(
        _shield("shield", "raw", "llm_in", fields=shield_fields),
        _llm(prompt_fields=("untrusted_prompt",)),
        source_target="raw",
    )

    assert (control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()) is covered


def test_prompt_shield_input_coverage_protects_every_declared_field_the_template_can_see() -> None:
    """ADR-051: the protected set is the declaration, not what the template text happens to read.

    The template reads only ``benign_label``, but the node declares
    ``untrusted_prompt`` too, so at render the template's row holds it and a
    template form the analysis cannot see (``row | dictsort``) would send it.
    A shield scanning only ``benign_label`` must not be credited.
    """
    state = _state(
        _shield("shield", "raw", "llm_in", fields=("benign_label",)),
        _llm(
            prompt_fields=("benign_label",),
            declared_prompt_fields=("benign_label", "untrusted_prompt"),
        ),
        source_target="raw",
    )

    findings = control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)

    assert [(finding.component_id, finding.reason) for finding in findings] == [("judge", "input_not_dominated")]
    assert findings[0].protected_fields == ("benign_label", "untrusted_prompt")


def test_prompt_shield_input_coverage_ignores_a_template_read_outside_the_declaration() -> None:
    """A read outside the declaration cannot reach the provider: at render it fails the row (ADR-051)."""
    state = _state(
        _shield("shield", "raw", "llm_in", fields=("benign_label",)),
        _llm(
            prompt_fields=("untrusted_prompt",),
            declared_prompt_fields=("benign_label",),
        ),
        source_target="raw",
    )

    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()


@pytest.mark.parametrize(
    "declared",
    [pytest.param([], id="opt-out-whole-row"), pytest.param(None, id="omitted"), pytest.param(["", "prompt"], id="malformed")],
)
def test_prompt_shield_input_coverage_is_unprovable_without_an_explicit_declaration(declared: list[str] | None) -> None:
    """``[]`` is the whole row and an omitted or malformed declaration proves nothing: only ``fields: all`` covers them."""
    options: dict[str, object] = {"prompt_template": "{{ row.prompt }}", "response_field": "llm_response"}
    if declared is not None:
        options["required_input_fields"] = declared
    llm = _node("judge", "llm", "llm_in", "main", options=options)

    scoped = _state(_shield("shield", "raw", "llm_in", fields=("prompt",)), llm, source_target="raw")
    assert [(finding.component_id, finding.reason) for finding in control_coverage_findings(scoped, PluginCapability.PROMPT_SHIELD)] == [
        ("judge", "input_fields_unprovable")
    ]

    everything = _state(_all_fields_shield("shield", "raw", "llm_in"), llm, source_target="raw")
    assert control_coverage_findings(everything, PluginCapability.PROMPT_SHIELD) == ()


def _value_transform(
    node_id: str,
    input_stream: str,
    on_success: str,
    operations: object,
) -> NodeSpec:
    return _node(
        node_id,
        "value_transform",
        input_stream,
        on_success,
        options={"schema": {"mode": "observed"}, "operations": operations},
    )


def test_prompt_shield_input_coverage_rejects_value_transform_overwrite_below_shield() -> None:
    state = _state(
        _shield("shield", "raw", "rewrite_in"),
        _value_transform(
            "rewrite",
            "rewrite_in",
            "llm_in",
            [{"target": "prompt", "expression": "row['untrusted']"}],
        ),
        _llm(),
        source_target="raw",
    )

    findings = control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)

    assert [(finding.component_id, finding.reason) for finding in findings] == [
        ("judge", "input_not_dominated"),
    ]


def test_prompt_shield_input_coverage_allows_value_transform_writing_unshielded_fields() -> None:
    state = _state(
        _shield("shield", "raw", "rewrite_in"),
        _value_transform(
            "rewrite",
            "rewrite_in",
            "llm_in",
            [{"target": "derived_score", "expression": "1"}],
        ),
        _llm(),
        source_target="raw",
    )

    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()


@pytest.mark.parametrize(
    "operations",
    [
        "not a list",
        [{"expression": "1"}],
        [{"target": 7, "expression": "1"}],
        [{"target": "  ", "expression": "1"}],
        ["not a mapping"],
    ],
)
def test_prompt_shield_input_coverage_fails_closed_for_unprovable_value_transform(
    operations: object,
) -> None:
    state = _state(
        _shield("shield", "raw", "rewrite_in"),
        _value_transform("rewrite", "rewrite_in", "llm_in", operations),
        _llm(),
        source_target="raw",
    )

    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)


def test_prompt_shield_input_coverage_passes_through_passthrough() -> None:
    state = _state(
        _shield("shield", "raw", "pass_in"),
        _node("relay", "passthrough", "pass_in", "llm_in"),
        _llm(),
        source_target="raw",
    )

    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()


def test_prompt_shield_input_coverage_fails_closed_for_unknown_write_set_transform() -> None:
    # json_explode writes parsed fields into the row; coverage cannot prove the
    # shielded prompt survives, so the path must fail closed.
    state = _state(
        _shield("shield", "raw", "explode_in"),
        _node(
            "explode",
            "json_explode",
            "explode_in",
            "llm_in",
            options={"schema": {"mode": "observed"}, "source_field": "payload", "fields": ["prompt"]},
        ),
        _llm(),
        source_target="raw",
    )

    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)


def test_prompt_shield_input_coverage_follows_field_mapper_rename_upstream() -> None:
    state = _state(
        _shield("shield", "raw", "mapped_in", fields=("raw_prompt",)),
        _mapper("rename", "mapped_in", "llm_in", {"raw_prompt": "prompt"}),
        _llm(prompt_fields=("prompt",)),
        source_target="raw",
    )

    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()


@pytest.mark.parametrize(
    ("mapping", "prompt_template", "shield_fields"),
    [
        ({"meta.prompt": "prompt"}, "{{ row.prompt }}", ["meta.prompt"]),
        ({"meta.prompt": "meta.prompt"}, '{{ row["meta.prompt"] }}', ["meta.prompt"]),
        ({"meta.prompt": "prompt"}, "{{ row.prompt }}", "all"),
    ],
)
def test_prompt_shield_input_coverage_fails_closed_for_dotted_mapper_source(
    mapping: dict[str, str],
    prompt_template: str,
    shield_fields: list[str] | str,
) -> None:
    shield = replace(
        _shield("shield", "raw", "mapped_in"),
        options={"fields": shield_fields},
    )
    llm = _node(
        "judge",
        "llm",
        "llm_in",
        "main",
        options={
            "prompt_template": prompt_template,
            "required_input_fields": [next(iter(mapping.values()))],
            "response_field": "llm_response",
        },
    )
    state = _state(
        shield,
        _mapper("rename", "mapped_in", "llm_in", mapping),
        llm,
        source_target="raw",
    )

    findings = control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)

    assert [(finding.component_id, finding.reason) for finding in findings] == [
        ("judge", "input_not_dominated"),
    ]


def test_prompt_shield_input_coverage_preserves_fields_unrelated_to_dotted_mapping() -> None:
    state = _state(
        _shield("shield", "raw", "mapped_in", fields=("prompt",)),
        _mapper("rename", "mapped_in", "llm_in", {"meta.audit": "audit"}),
        _llm(prompt_fields=("prompt",)),
        source_target="raw",
    )

    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()


@pytest.mark.parametrize(("select_only", "covered"), [(False, True), (True, False)])
def test_prompt_shield_input_coverage_tracks_dotted_literal_passthrough(
    select_only: bool,
    covered: bool,
) -> None:
    llm = _node(
        "judge",
        "llm",
        "llm_in",
        "main",
        options={
            "prompt_template": '{{ row["meta.prompt"] }}',
            "required_input_fields": ["meta.prompt"],
            "response_field": "llm_response",
        },
    )
    state = _state(
        _shield("shield", "raw", "mapped_in", fields=("meta.prompt",)),
        _mapper(
            "extract_nested",
            "mapped_in",
            "llm_in",
            {"meta.prompt": "audit"},
            select_only=select_only,
        ),
        llm,
        source_target="raw",
    )

    assert (control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()) is covered


@pytest.mark.parametrize(
    ("mapping", "select_only", "translated"),
    [
        ({"meta.prompt": "audit"}, False, frozenset({"meta.prompt", "audit"})),
        ({"meta.prompt": "audit"}, True, frozenset({"audit"})),
        ({"meta.prompt": "meta.prompt"}, False, frozenset({"meta.prompt"})),
        ({"meta.prompt": "meta.prompt"}, True, frozenset({"meta.prompt"})),
    ],
)
def test_downstream_translation_tracks_dotted_literal_passthrough(
    mapping: dict[str, str],
    select_only: bool,
    translated: frozenset[str] | None,
) -> None:
    mapper = _mapper("mapper", "in", "out", mapping, select_only=select_only)

    assert (
        _translate_protected_fields_through_mapper(
            mapper,
            frozenset({"meta.prompt"}),
            direction="downstream",
        )
        == translated
    )


@pytest.mark.parametrize(
    ("mapping", "select_only", "safety_fields", "covered"),
    [
        ({"q.a_llm_response": "answer"}, False, ("q.a_llm_response",), False),
        ({"q.a_llm_response": "answer"}, False, ("q.a_llm_response", "answer"), True),
        ({"q.a_llm_response": "answer"}, True, ("answer",), True),
        ({"q.a_llm_response": "q.a_llm_response"}, False, ("q.a_llm_response",), True),
        ({"q.a_llm_response": "q.a_llm_response"}, True, ("q.a_llm_response",), True),
    ],
)
def test_content_safety_output_coverage_tracks_dotted_multi_query_response_mapping(
    mapping: dict[str, str],
    select_only: bool,
    safety_fields: tuple[str, ...],
    covered: bool,
) -> None:
    llm = _node(
        "judge",
        "llm",
        "llm_in",
        "mapped_in",
        options={
            "prompt_template": "{{ row.prompt }}",
            "required_input_fields": ["prompt"],
            "response_field": "llm_response",
            "queries": {"q.a": {"input_fields": {"prompt": "prompt"}}},
        },
    )
    state = _state(
        llm,
        _mapper("mapper", "mapped_in", "safe_in", mapping, select_only=select_only),
        _safety("safety", "safe_in", "main", fields=safety_fields),
    )

    assert (control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()) is covered


def test_prompt_shield_queue_fan_in_requires_every_path() -> None:
    state = _state(
        _node("left", "passthrough", "left_in", "inbound"),
        _shield("right_shield", "right_in", "inbound"),
        _queue("inbound"),
        _llm("inbound"),
        source_target="left_in",
    )
    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)


def test_prompt_shield_queue_fan_in_passes_when_every_path_is_shielded() -> None:
    state = CompositionState(
        sources={
            "left": SourceSpec("csv", "left_raw", {}, "discard"),
            "right": SourceSpec("json", "right_raw", {}, "discard"),
        },
        nodes=(
            _shield("left_shield", "left_raw", "inbound"),
            _shield("right_shield", "right_raw", "inbound"),
            _queue("inbound"),
            _llm("inbound"),
        ),
        edges=(),
        outputs=(OutputSpec("main", "json", {}, "discard"),),
        metadata=PipelineMetadata(),
        version=1,
    )
    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()


def _branch_llm(node_id: str, input_stream: str) -> NodeSpec:
    return _node(
        node_id,
        "llm",
        input_stream,
        "main",
        options={
            "prompt_template": "{{ row.prompt }}",
            "required_input_fields": ["prompt"],
            "response_field": f"{node_id}_response",
        },
    )


def _fork_gate(gate_id: str, input_stream: str, branches: tuple[str, ...]) -> NodeSpec:
    return _node(
        gate_id,
        None,
        input_stream,
        None,
        node_type="gate",
        routes={"true": "fork", "false": "fork"},
        fork_to=branches,
    )


def test_prompt_shield_dominates_every_branch_through_fork_gate() -> None:
    # Config gates route rows without modifying them, so one shield above the
    # fork dominates both LLM branches.
    state = _state(
        _shield("shield", "raw", "shielded"),
        _fork_gate("fan_out", "shielded", ("branch_a", "branch_b")),
        _branch_llm("llm_a", "branch_a"),
        _branch_llm("llm_b", "branch_b"),
        source_target="raw",
    )
    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()


def test_prompt_shield_dominates_through_routing_gate() -> None:
    state = _state(
        _shield("shield", "raw", "shielded"),
        _node("router", None, "shielded", None, node_type="gate", routes={"hot": "llm_in", "cold": "discard"}),
        _llm(),
        source_target="raw",
    )
    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()


def test_fork_gate_without_upstream_shield_reports_every_branch() -> None:
    state = _state(
        _fork_gate("fan_out", "raw", ("branch_a", "branch_b")),
        _branch_llm("llm_a", "branch_a"),
        _branch_llm("llm_b", "branch_b"),
        source_target="raw",
    )

    findings = control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)

    assert {finding.component_id for finding in findings} == {"llm_a", "llm_b"}


def test_fork_gate_pass_through_keeps_per_branch_shielding_exact() -> None:
    # A shield inside one branch covers that branch only; the gate pass-through
    # must not leak its credit to the sibling.
    state = _state(
        _fork_gate("fan_out", "raw", ("branch_a", "branch_b")),
        _shield("branch_shield", "branch_a", "shielded_a"),
        _branch_llm("llm_a", "shielded_a"),
        _branch_llm("llm_b", "branch_b"),
        source_target="raw",
    )

    findings = control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)

    assert {finding.component_id for finding in findings} == {"llm_b"}


def test_prompt_shield_cycle_fails_safe() -> None:
    state = _state(
        _node("cycle_a", "passthrough", "cycle_b_out", "cycle_a_out"),
        _node("cycle_b", "passthrough", "cycle_a_out", "cycle_b_out"),
        _llm("cycle_a_out"),
        source_target="unused",
    )
    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)


def test_extracted_graph_preserves_error_stream_producers() -> None:
    producer = replace(_node("producer", "passthrough", "raw", "success"), on_error="failure")
    graph = build_output_stream_graph((producer,), {})

    assert graph.producers_by_stream["failure"] == (producer,)


@pytest.mark.parametrize(
    ("state", "covered"),
    [
        (_state(_llm()), False),
        (_state(_llm(on_success="safe_in"), _safety("safety", "safe_in", "main")), True),
        # Role mismatch: INPUT control after the LLM cannot satisfy OUTPUT coverage.
        (_state(_llm(on_success="shield_in"), _shield("wrong_role", "shield_in", "main")), False),
        # A safety control before the LLM does not post-dominate its output.
        (_state(_safety("safety", "raw", "llm_in"), _llm(), source_target="raw"), False),
        # No-op thresholds (all 6) are a real non-blocking config: no credit.
        (_state(_llm(on_success="safe_in"), _safety("safety", "safe_in", "main", threshold=6)), False),
        # Multiple effective controls remain valid.
        (
            _state(
                _llm(on_success="safe_a_in"),
                _safety("safety_a", "safe_a_in", "safe_b_in"),
                _safety("safety_b", "safe_b_in", "main"),
            ),
            True,
        ),
    ],
)
def test_content_safety_output_coverage(state: CompositionState, covered: bool) -> None:
    assert (control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()) is covered


@pytest.mark.parametrize(
    ("safety_fields", "covered"),
    [
        (("benign_label",), False),
        (("model_answer",), True),
    ],
)
def test_content_safety_output_coverage_requires_llm_field_scope(
    safety_fields: tuple[str, ...],
    covered: bool,
) -> None:
    state = _state(
        _llm(on_success="safe_in", response_field="model_answer"),
        _safety("safety", "safe_in", "main", fields=safety_fields),
    )

    assert (control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()) is covered


def test_llm_source_content_safety_finding_has_stable_component_identity(
    llm_source_policy_manager: PluginManager,
) -> None:
    state = _llm_source_state()

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)

    assert [(finding.component_id, finding.component_type, finding.reason) for finding in findings] == [
        ("source", "source", "output_not_post_dominated")
    ]


def test_named_llm_source_finding_uses_qualified_component_id(
    llm_source_policy_manager: PluginManager,
) -> None:
    state = _llm_source_state(source_name="briefing")

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)

    assert [(finding.component_id, finding.component_type) for finding in findings] == [
        ("source:briefing", "source"),
    ]


def test_llm_source_capability_uses_nominal_source_registry(
    llm_source_policy_manager: PluginManager,
) -> None:
    class SourceOnlyLLM(LLMSource):
        name = "source_only_llm"
        determinism = LLMSource.determinism

    llm_source_policy_manager.register(create_dynamic_hookimpl([SourceOnlyLLM], "elspeth_get_source"))
    state = _llm_source_state()
    state = replace(
        state,
        sources={"source": replace(state.sources["source"], plugin="source_only_llm")},
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)

    assert [(finding.component_id, finding.component_type) for finding in findings] == [
        ("source", "source"),
    ]


def test_malformed_source_plugin_defers_to_plugin_enablement_without_raising(
    llm_source_policy_manager: PluginManager,
) -> None:
    state = _llm_source_state()
    state = replace(
        state,
        sources={"source": replace(state.sources["source"], plugin=[])},  # type: ignore[arg-type]
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


def test_llm_source_prompt_is_not_subject_to_prompt_shield(
    llm_source_policy_manager: PluginManager,
) -> None:
    state = _llm_source_state()

    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()


@pytest.mark.parametrize(
    ("safety_fields", "covered"),
    [
        (("briefing",), True),
        (("llm_response",), False),
        (("briefing_usage", "briefing_model"), False),
    ],
)
def test_llm_source_content_safety_covers_only_configured_response_field(
    llm_source_policy_manager: PluginManager,
    safety_fields: tuple[str, ...],
    covered: bool,
) -> None:
    state = _llm_source_state(
        _safety("safety", "safe_in", "main", fields=safety_fields),
        on_success="safe_in",
        response_field="briefing",
    )

    assert (control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()) is covered


def test_llm_source_ignores_transform_only_query_shapes_when_selecting_protected_field(
    llm_source_policy_manager: PluginManager,
) -> None:
    state = _llm_source_state(
        _safety("safety", "safe_in", "main", fields=("ignored_briefing",)),
        on_success="safe_in",
        response_field="briefing",
    )
    source = state.sources["source"]
    state = replace(
        state,
        sources={
            "source": replace(
                source,
                options={
                    **source.options,
                    "queries": {"ignored": {"input_fields": {}}},
                },
            )
        },
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)


def test_llm_source_malformed_options_are_unprovable_and_fail_closed(
    llm_source_policy_manager: PluginManager,
) -> None:
    safety = replace(
        _safety("safety", "safe_in", "main"),
        options={"fields": "all"},
    )
    state = _llm_source_state(safety, on_success="safe_in")
    state = replace(
        state,
        sources={"source": replace(state.sources["source"], options=[])},  # type: ignore[arg-type]
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)

    assert [(finding.component_id, finding.component_type) for finding in findings] == [
        ("source", "source"),
    ]


def test_llm_source_content_safety_must_post_dominate_every_success_path(
    llm_source_policy_manager: PluginManager,
) -> None:
    state = _llm_source_state(
        _node(
            "fanout",
            None,
            "generated",
            None,
            node_type="gate",
            routes={"all": "fork"},
            fork_to=("safe_in", "unsafe_in"),
        ),
        _safety("safety", "safe_in", "safe"),
        _node("unsafe", "passthrough", "unsafe_in", "unsafe"),
        on_success="generated",
        sinks=("safe", "unsafe"),
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)

    assert [(finding.component_id, finding.component_type) for finding in findings] == [
        ("source", "source"),
    ]


@pytest.mark.parametrize("invalid_stream", [[], None, 7])
def test_llm_source_malformed_success_stream_fails_closed_without_raising(
    llm_source_policy_manager: PluginManager,
    invalid_stream: object,
) -> None:
    state = _llm_source_state(
        _safety("safety", "safe_in", "main"),
        on_success="safe_in",
    )
    state = replace(
        state,
        sources={
            "source": replace(
                state.sources["source"],
                on_success=invalid_stream,  # type: ignore[arg-type]
            )
        },
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)

    assert [(finding.component_id, finding.component_type) for finding in findings] == [
        ("source", "source"),
    ]


def test_llm_source_non_exact_success_stream_fails_closed(
    llm_source_policy_manager: PluginManager,
) -> None:
    class StreamAlias(str):
        pass

    state = _llm_source_state(
        _safety("safety", "safe_in", "main"),
        on_success=StreamAlias("safe_in"),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)


def test_llm_source_direct_sink_success_is_uncovered(
    llm_source_policy_manager: PluginManager,
) -> None:
    state = _llm_source_state(on_success="main")

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)


def test_llm_source_validation_failure_sink_is_unrepairable_even_when_success_is_covered(
    llm_source_policy_manager: PluginManager,
) -> None:
    state = _llm_source_state(
        _safety("safety", "safe_in", "main"),
        on_success="safe_in",
        on_validation_failure="quarantine",
        sinks=("main", "quarantine"),
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)

    assert [(finding.component_id, finding.component_type, finding.reason, finding.uncovered_stream) for finding in findings] == [
        (
            "source",
            "source",
            "output_validation_failure_route_not_post_dominated",
            "quarantine",
        )
    ]


@pytest.mark.parametrize("name", ["stop", "discard", "quarantine"])
@pytest.mark.parametrize("exists", [True, False], ids=["output_of_that_name", "no_output"])
def test_llm_source_failure_target_counts_as_dropped_only_as_discard(
    llm_source_policy_manager: PluginManager, name: str, exists: bool
) -> None:
    """A run drops failed rows at ``discard`` also beside an output of that name."""
    state = _llm_source_state(
        _safety("safety", "safe_in", "main"),
        on_success="safe_in",
        on_validation_failure=name,
        sinks=("main", name) if exists else ("main",),
    )

    assert (control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()) is (name == "discard")


@pytest.mark.parametrize("name", ["stop", "discard"])
@pytest.mark.parametrize("exists", [True, False], ids=["output_of_that_name", "no_output"])
def test_llm_source_success_stream_needs_the_control(llm_source_policy_manager: PluginManager, name: str, exists: bool) -> None:
    state = _llm_source_state(on_success=name, sinks=("main", name) if exists else ("main",))

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)


def test_llm_source_validation_failure_discard_is_accepted_when_success_is_covered(
    llm_source_policy_manager: PluginManager,
) -> None:
    state = _llm_source_state(
        _safety("safety", "safe_in", "main"),
        on_success="safe_in",
        on_validation_failure="discard",
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


def test_llm_source_validation_failure_requires_exact_discard_literal(
    llm_source_policy_manager: PluginManager,
) -> None:
    class DiscardAlias(str):
        pass

    state = _llm_source_state(
        _safety("safety", "safe_in", "main"),
        on_success="safe_in",
        on_validation_failure=DiscardAlias("discard"),
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)

    assert [(finding.component_id, finding.reason) for finding in findings] == [
        ("source", "output_validation_failure_route_not_post_dominated"),
    ]


def test_llm_source_and_transform_findings_have_stable_mixed_order(
    llm_source_policy_manager: PluginManager,
) -> None:
    state = _llm_source_state(
        _llm(input_stream="rows", on_success="main"),
        source_name="zeta",
        on_success="main",
        other_sources={
            "rows": SourceSpec("csv", "rows", {}, "discard"),
            "alpha": SourceSpec(
                "llm",
                "main",
                {"prompt_template": "Alpha", "response_field": "alpha_response"},
                "discard",
            ),
        },
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)

    assert [(finding.component_id, finding.component_type) for finding in findings] == [
        ("source:alpha", "source"),
        ("source:zeta", "source"),
        ("judge", "transform"),
    ]


def test_digit_only_text_source_key_keeps_its_policy_component_id(
    llm_source_policy_manager: PluginManager,
) -> None:
    state = _llm_source_state(
        source_name="7",
        other_sources={"rows": SourceSpec("csv", "unused", {}, "discard")},
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)

    assert [(finding.component_id, finding.component_type) for finding in findings] == [
        ("source:7", "source"),
    ]


def test_content_safety_output_coverage_follows_field_mapper_rename_downstream() -> None:
    state = _state(
        _llm(on_success="mapped_in"),
        _mapper("rename", "mapped_in", "safe_in", {"llm_response": "answer"}),
        _safety("safety", "safe_in", "main", fields=("answer",)),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


def test_content_safety_output_coverage_rejects_pre_rename_field_name() -> None:
    state = _state(
        _llm(on_success="mapped_in"),
        _mapper("rename", "mapped_in", "safe_in", {"llm_response": "answer"}),
        _safety("safety", "safe_in", "main", fields=("llm_response",)),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)


def test_content_safety_output_coverage_preserves_unmapped_fields() -> None:
    state = _state(
        _llm(on_success="mapped_in"),
        _mapper("rename", "mapped_in", "safe_in", {"metadata": "label"}),
        _safety("safety", "safe_in", "main", fields=("llm_response",)),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


@pytest.mark.parametrize(
    ("operations", "fields", "covered"),
    [
        ([{"target": "full_answer", "expression": "row['answer']"}], ("answer",), True),
        ([{"target": "length", "expression": "len(row['answer'])"}], ("answer",), True),
        (
            [
                {"target": "full_answer", "expression": "row['answer']"},
                {"target": "answer", "expression": "'long' if 'REST' in row['answer'] else 'short'"},
            ],
            ("answer",),
            False,
        ),
        (
            [
                {"target": "full_answer", "expression": "row['answer']"},
                {"target": "answer", "expression": "'long' if 'REST' in row['answer'] else 'short'"},
            ],
            ("answer", "full_answer"),
            True,
        ),
        (
            [
                {"target": "answer", "expression": "'short'"},
                {"target": "later_copy", "expression": "row['answer']"},
            ],
            ("answer",),
            True,
        ),
        (
            [
                {"target": "full_answer", "expression": "row['answer']"},
                {"target": "answer", "expression": "'short'"},
                {"target": "archive", "expression": "row['full_answer']"},
            ],
            ("answer", "full_answer"),
            False,
        ),
        (
            [
                {"target": "full_answer", "expression": "row['answer']"},
                {"target": "answer", "expression": "'short'"},
                {"target": "full_answer", "expression": "len(row['full_answer'])"},
            ],
            ("answer",),
            True,
        ),
        ([{"target": "answer", "expression": "strip(row['answer'])"}], ("answer",), True),
    ],
    ids=(
        "copy",
        "scalar",
        "uncovered-copy",
        "covered-copy",
        "copy-after-write",
        "copy-of-earlier-copy",
        "earlier-copy-overwritten",
        "rewrite-in-place",
    ),
)
def test_content_safety_requires_copies_only_after_a_protected_field_write(
    operations: list[dict[str, str]], fields: tuple[str, ...], covered: bool
) -> None:
    state = _state(
        _llm(on_success="rewrite_in", response_field="answer"),
        _value_transform("rewrite", "rewrite_in", "safe_in", operations),
        _safety("safety", "safe_in", "main", fields=fields),
    )

    assert (control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()) is covered


def test_content_safety_keeps_multi_query_copies_separate() -> None:
    state = _state(
        _node(
            "judge",
            "llm",
            "llm_in",
            "rewrite_in",
            options={
                "required_input_fields": ["prompt"],
                "response_field": "answer",
                "queries": {"first": {"input_fields": {}}, "second": {"input_fields": {}}},
            },
        ),
        _value_transform(
            "rewrite",
            "rewrite_in",
            "safe_in",
            [
                {"target": "first_copy", "expression": "row['first_answer']"},
                {"target": "second_copy", "expression": "row['second_answer']"},
                {"target": "first_answer", "expression": "'short'"},
            ],
        ),
        _safety("safety", "safe_in", "main", fields=("first_answer", "second_answer", "first_copy")),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


@pytest.mark.parametrize(
    ("expression", "carries_text"),
    [
        ("row['answer'] == 'x'", False),
        ("'x' in row['answer']", False),
        ("not row['answer']", False),
        ("len(row['answer'])", False),
        ("1 if row['answer'] else 2", False),
        ("row['answer'] if row['flag'] else 'fallback'", True),
        ("row['answer'] and 'fallback'", False),
        ("'prefix' and row['answer']", True),
        ("lower(row['answer'])", True),
        ("row.get('answer')", True),
        ("[row['answer']]", True),
        ("{'value': row['answer']}", True),
        ("row[row['key']]", True),
    ],
)
def test_content_safety_follows_expression_values(expression: str, carries_text: bool) -> None:
    state = _state(
        _llm(on_success="rewrite_in", response_field="answer"),
        _value_transform(
            "rewrite",
            "rewrite_in",
            "safe_in",
            [
                {"target": "derived", "expression": expression},
                {"target": "answer", "expression": "'short'"},
            ],
        ),
        _safety("safety", "safe_in", "main", fields=("answer",)),
    )

    assert bool(control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)) is carries_text


def test_content_safety_applies_value_transform_operations_in_order() -> None:
    operations = [
        {"target": "full_answer", "expression": "row['answer']"},
        {"target": "archive", "expression": "row['full_answer']"},
        {"target": "answer", "expression": "'short'"},
    ]
    partial = _state(
        _llm(on_success="rewrite_in", response_field="answer"),
        _value_transform("rewrite", "rewrite_in", "safe_in", operations),
        _safety("safety", "safe_in", "main", fields=("answer", "full_answer")),
    )
    covered = replace(
        partial,
        nodes=(*partial.nodes[:-1], replace(partial.nodes[-1], options={**partial.nodes[-1].options, "fields": "all"})),
    )

    assert control_coverage_findings(partial, PluginCapability.CONTENT_SAFETY)
    assert control_coverage_findings(covered, PluginCapability.CONTENT_SAFETY) == ()


def test_content_safety_forgets_a_copy_that_is_overwritten() -> None:
    state = _state(
        _llm(on_success="rewrite_in", response_field="answer"),
        _value_transform(
            "rewrite",
            "rewrite_in",
            "safe_in",
            [
                {"target": "full_answer", "expression": "row['answer']"},
                {"target": "full_answer", "expression": "len(row['full_answer'])"},
                {"target": "answer", "expression": "'short'"},
            ],
        ),
        _safety("safety", "safe_in", "main", fields=("answer",)),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


@pytest.mark.parametrize(
    ("mapping", "fields", "covered"),
    [
        ({"answer": "answer", "full_answer": "archive"}, ("answer",), False),
        ({"answer": "answer", "full_answer": "archive"}, ("answer", "archive"), True),
        ({"answer": "answer"}, ("answer",), True),
    ],
    ids=("renamed-copy-uncovered", "renamed-copy-covered", "copy-dropped"),
)
def test_content_safety_translates_copies_through_field_mapper(mapping: dict[str, str], fields: tuple[str, ...], covered: bool) -> None:
    state = _state(
        _llm(on_success="copy_in", response_field="answer"),
        _value_transform("copy", "copy_in", "map_in", [{"target": "full_answer", "expression": "row['answer']"}]),
        _mapper("shape", "map_in", "rewrite_in", mapping, select_only=True),
        _value_transform("rewrite", "rewrite_in", "safe_in", [{"target": "answer", "expression": "'short'"}]),
        _safety("safety", "safe_in", "main", fields=fields),
    )

    assert (control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()) is covered


def test_content_safety_tracks_a_copy_from_an_earlier_step() -> None:
    state = _state(
        _llm(on_success="copy_in", response_field="answer"),
        _value_transform("copy", "copy_in", "rewrite_in", [{"target": "full_answer", "expression": "row['answer']"}]),
        _value_transform("rewrite", "rewrite_in", "safe_in", [{"target": "answer", "expression": "'short'"}]),
        _safety("safety", "safe_in", "main", fields=("answer",)),
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)

    assert findings[0].protected_fields == ("full_answer",)


def test_content_safety_counts_truncate_as_a_protected_field_write() -> None:
    state = _state(
        _llm(on_success="copy_in", response_field="answer"),
        _value_transform("copy", "copy_in", "write_in", [{"target": "full_answer", "expression": "row['answer']"}]),
        _node("write", "truncate", "write_in", "safe_in", options={"schema": {"mode": "observed"}, "fields": {"answer": 5}}),
        _safety("safety", "safe_in", "main", fields=("answer",)),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)


def test_content_safety_treats_truncate_without_fields_as_a_no_op() -> None:
    state = _state(
        _llm(on_success="write_in", response_field="answer"),
        _node("write", "truncate", "write_in", "safe_in", options={"schema": {"mode": "observed"}}),
        _safety("safety", "safe_in", "main", fields=("answer",)),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


@pytest.mark.parametrize(
    "operations",
    [
        [{"expression": "row['answer']"}],
        [{"target": 7, "expression": "row['answer']"}],
        [{"target": "copy"}],
        [{"target": "copy", "expression": 7}],
        [{"target": "copy", "expression": "str(row['answer'])"}],
    ],
)
def test_content_safety_does_not_credit_unreadable_value_transform_operations(operations: object) -> None:
    state = _state(
        _llm(on_success="rewrite_in", response_field="answer"),
        _value_transform("rewrite", "rewrite_in", "safe_in", operations),
        _safety("safety", "safe_in", "main", fields=("answer",)),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)


def test_content_safety_tracks_copies_from_an_llm_source(llm_source_policy_manager: PluginManager) -> None:
    state = _llm_source_state(
        _value_transform(
            "rewrite",
            "rewrite_in",
            "safe_in",
            [
                {"target": "full_answer", "expression": "row['answer']"},
                {"target": "answer", "expression": "'short'"},
            ],
        ),
        _safety("safety", "safe_in", "main", fields=("answer",)),
        on_success="rewrite_in",
        response_field="answer",
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)


@pytest.mark.parametrize(
    ("mapping", "select_only"),
    [
        ({"metadata": "label"}, True),
        (["not", "a", "mapping"], False),
        ({"llm_response": 7}, False),
        ({"llm_response": "answer", "other": "answer"}, False),
        ({"llm_response": "answer", "answer": "final"}, False),
        ({"llm_response": "answer"}, "false"),
    ],
)
def test_content_safety_output_coverage_fails_closed_for_unprovable_field_mapper(
    mapping: object,
    select_only: object,
) -> None:
    state = _state(
        _llm(on_success="mapped_in"),
        _mapper("mapper", "mapped_in", "safe_in", mapping, select_only=select_only),
        _safety("safety", "safe_in", "main", fields=("llm_response", "answer")),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)


def test_content_safety_fan_out_requires_every_sink_path() -> None:
    state = _state(
        _node("judge", "llm", "llm_in", None, fork_to=("safe_in", "unsafe_in")),
        _safety("safety", "safe_in", "safe"),
        _node("unsafe", "passthrough", "unsafe_in", "unsafe"),
        sinks=("safe", "unsafe"),
    )
    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)


def test_content_safety_fan_out_passes_when_each_sink_path_is_controlled() -> None:
    state = _state(
        _node("judge", "llm", "llm_in", None, fork_to=("left_in", "right_in")),
        _safety("left_safety", "left_in", "left"),
        _safety("right_safety", "right_in", "right"),
        sinks=("left", "right"),
    )
    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


def test_content_safety_error_route_to_sink_is_uncovered() -> None:
    ordinary = replace(
        _node("ordinary", "passthrough", "ordinary_in", "safe_in"),
        on_error="unsafe",
    )
    state = _state(
        _llm(on_success="ordinary_in"),
        ordinary,
        _safety("safety", "safe_in", "safe"),
        sinks=("safe", "unsafe"),
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)

    assert [(finding.component_id, finding.reason) for finding in findings] == [
        ("judge", "output_not_post_dominated"),
    ]


def test_content_safety_post_dominates_valid_coalesce_chain() -> None:
    coalesce = replace(
        _node("join", None, "branches", None, node_type="coalesce"),
        branches={"left": "left_done", "right": "right_done"},
        policy="require_all",
        merge="union",
    )
    state = _state(
        _llm(on_success="fanout_in"),
        _node(
            "fanout",
            None,
            "fanout_in",
            None,
            node_type="gate",
            routes={"all": "fork"},
            fork_to=("left", "right"),
        ),
        _node("left_path", "passthrough", "left", "left_done"),
        _node("right_path", "passthrough", "right", "right_done"),
        coalesce,
        _safety("safety", "join", "main"),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


@pytest.mark.parametrize(
    "branches",
    [
        {"copy": "copy_done", "updated": "updated_done"},
        {"updated": "updated_done", "copy": "copy_done"},
    ],
)
def test_content_safety_union_requires_copy_from_branch_when_peer_updates_protected_field(
    branches: dict[str, str],
) -> None:
    state = _state(
        _llm(on_success="fork_in", response_field="answer"),
        _node("fork", None, "fork_in", None, node_type="gate", routes={"all": "fork"}, fork_to=("copy_in", "updated_in")),
        _value_transform("copy", "copy_in", "copy_done", [{"target": "full_answer", "expression": "row['answer']"}]),
        _value_transform("updated", "updated_in", "updated_done", [{"target": "answer", "expression": "'short'"}]),
        _coalesce("join", branches),
        _safety("safety", "join", "main", fields=("answer",)),
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)
    assert [finding.protected_fields for finding in findings] == [("full_answer",)]


def test_content_safety_union_tracks_copy_through_an_earlier_union() -> None:
    state = _state(
        _llm(on_success="fork_in", response_field="answer"),
        _node(
            "fork",
            None,
            "fork_in",
            None,
            node_type="gate",
            routes={"all": "fork"},
            fork_to=("copy_in", "inner_peer_in", "updated_in"),
        ),
        _value_transform("copy", "copy_in", "copy_done", [{"target": "full_answer", "expression": "row['answer']"}]),
        _node("inner_peer", "passthrough", "inner_peer_in", "inner_peer_done"),
        _coalesce("inner_join", {"copy": "copy_done", "peer": "inner_peer_done"}),
        _value_transform("updated", "updated_in", "updated_done", [{"target": "answer", "expression": "'short'"}]),
        _coalesce("outer_join", {"inner": "inner_join", "updated": "updated_done"}),
        _safety("safety", "outer_join", "main", fields=("answer",)),
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)
    assert [finding.protected_fields for finding in findings] == [("full_answer",)]


def test_content_safety_union_finds_protected_write_before_inner_fork() -> None:
    state = _state(
        _llm(on_success="fork_in", response_field="answer"),
        _node("fork", None, "fork_in", None, node_type="gate", routes={"all": "fork"}, fork_to=("copy_in", "updated_in")),
        _value_transform("copy", "copy_in", "copy_done", [{"target": "full_answer", "expression": "row['answer']"}]),
        _value_transform("updated", "updated_in", "inner_fork_in", [{"target": "answer", "expression": "'short'"}]),
        _node("inner_fork", None, "inner_fork_in", None, node_type="gate", routes={"all": "fork"}, fork_to=("left", "right")),
        _node("left", "passthrough", "left", "left_done"),
        _node("right", "passthrough", "right", "right_done"),
        _coalesce("join", {"copy": "copy_done", "left": "left_done", "right": "right_done"}),
        _safety("safety", "join", "main", fields=("answer",)),
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)
    assert [finding.protected_fields for finding in findings] == [("full_answer",)]


def test_content_safety_union_finds_protected_write_before_inner_join() -> None:
    state = _state(
        _llm(on_success="fork_in", response_field="answer"),
        _node("fork", None, "fork_in", None, node_type="gate", routes={"all": "fork"}, fork_to=("copy_in", "updated_in")),
        _value_transform("copy", "copy_in", "copy_done", [{"target": "full_answer", "expression": "row['answer']"}]),
        _value_transform("updated", "updated_in", "inner_fork_in", [{"target": "answer", "expression": "'short'"}]),
        _node("inner_fork", None, "inner_fork_in", None, node_type="gate", routes={"all": "fork"}, fork_to=("left", "right")),
        _node("left", "passthrough", "left", "left_done"),
        _node("right", "passthrough", "right", "right_done"),
        _coalesce("inner_join", {"left": "left_done", "right": "right_done"}),
        _coalesce("join", {"copy": "copy_done", "updated": "inner_join"}),
        _safety("safety", "join", "main", fields=("answer",)),
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)
    assert [finding.protected_fields for finding in findings] == [("full_answer",)]


def test_content_safety_union_counts_peer_model_output_as_a_protected_write() -> None:
    peer_model = replace(_llm(input_stream="peer_model_in", on_success="peer_done", response_field="answer"), id="peer_model")
    state = _state(
        _node(
            "fork",
            None,
            "llm_in",
            None,
            node_type="gate",
            routes={"all": "fork"},
            fork_to=("model_in", "peer_model_in"),
        ),
        _llm(input_stream="model_in", on_success="copy_in", response_field="answer"),
        peer_model,
        _value_transform("copy", "copy_in", "copy_done", [{"target": "full_answer", "expression": "row['answer']"}]),
        _coalesce("join", {"copy": "copy_done", "peer": "peer_done"}),
        _safety("safety", "join", "main", fields=("answer",)),
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)
    assert [finding.protected_fields for finding in findings] == [("full_answer",)]


def test_content_safety_union_accepts_protected_write_before_common_fork() -> None:
    state = _state(
        _llm(on_success="updated_in", response_field="answer"),
        _value_transform("updated", "updated_in", "fork_in", [{"target": "answer", "expression": "'short'"}]),
        _node("fork", None, "fork_in", None, node_type="gate", routes={"all": "fork"}, fork_to=("copy_in", "peer_in")),
        _value_transform("copy", "copy_in", "copy_done", [{"target": "full_answer", "expression": "row['answer']"}]),
        _node("peer", "passthrough", "peer_in", "peer_done"),
        _coalesce("join", {"copy": "copy_done", "peer": "peer_done"}),
        _safety("safety", "join", "main", fields=("answer",)),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


def test_content_safety_union_sees_protected_write_on_branch_before_model() -> None:
    state = _state(
        _node("fork", None, "llm_in", None, node_type="gate", routes={"all": "fork"}, fork_to=("model_in", "updated_in")),
        _llm(input_stream="model_in", on_success="copy_in", response_field="answer"),
        _value_transform("copy", "copy_in", "copy_done", [{"target": "full_answer", "expression": "row['answer']"}]),
        _value_transform("updated", "updated_in", "updated_done", [{"target": "answer", "expression": "'branch value'"}]),
        _coalesce("join", {"copy": "copy_done", "updated": "updated_done"}),
        _safety("safety", "join", "main", fields=("answer",)),
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)
    assert [finding.protected_fields for finding in findings] == [("full_answer",)]


def test_content_safety_union_requires_copy_when_peer_carries_the_field_from_the_source() -> None:
    state = _state(
        _node("fork", None, "llm_in", None, node_type="gate", routes={"all": "fork"}, fork_to=("model_in", "peer_in")),
        _llm(input_stream="model_in", on_success="copy_in", response_field="answer"),
        _value_transform("copy", "copy_in", "copy_done", [{"target": "full_answer", "expression": "row['answer']"}]),
        _coalesce("join", {"copy": "copy_done", "peer": "peer_in"}),
        _safety("safety", "join", "main", fields=("answer",)),
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)
    assert [finding.protected_fields for finding in findings] == [("full_answer",)]


@pytest.mark.parametrize(
    ("after_join", "fields", "required"),
    [
        ([], ("answer",), [("left", "right")]),
        ([], ("answer", "left", "right"), []),
        (
            [("tidy", "field_mapper", {"mapping": {"answer": "answer", "left.answer": "full"}, "select_only": True})],
            ("answer",),
            [("full",)],
        ),
    ],
)
def test_content_safety_nested_join_requires_the_branch_objects(
    after_join: list[tuple[str, str, dict[str, object]]], fields: tuple[str, ...], required: list[tuple[str, ...]]
) -> None:
    steps = [
        replace(_node(name, plugin, "read_done", "tidy_done"), options={"schema": {"mode": "observed"}, **options})
        for name, plugin, options in after_join
    ]
    state = _state(
        _llm(on_success="fork_in", response_field="answer"),
        _node("fork", None, "fork_in", None, node_type="gate", routes={"all": "fork"}, fork_to=("left_in", "right_in")),
        _node("left_step", "passthrough", "left_in", "left_done"),
        _value_transform("right_step", "right_in", "right_done", [{"target": "answer", "expression": "'short'"}]),
        _coalesce("join", {"left": "left_done", "right": "right_done"}, merge="nested"),
        _value_transform("read", "join", "read_done", [{"target": "answer", "expression": "row['right']['answer']"}]),
        *steps,
        _safety("safety", "tidy_done" if steps else "read_done", "main", fields=fields),
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)
    assert [finding.protected_fields for finding in findings] == required


def test_content_safety_union_requires_copy_when_no_step_writes_the_protected_field() -> None:
    state = _state(
        _llm(on_success="fork_in", response_field="answer"),
        _node("fork", None, "fork_in", None, node_type="gate", routes={"all": "fork"}, fork_to=("copy_in", "peer_in")),
        _value_transform("copy", "copy_in", "copy_done", [{"target": "full_answer", "expression": "row['answer']"}]),
        _node("peer", "passthrough", "peer_in", "peer_done"),
        _coalesce("join", {"copy": "copy_done", "peer": "peer_done"}),
        _safety("safety", "join", "main", fields=("answer",)),
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)
    assert [finding.protected_fields for finding in findings] == [("full_answer",)]


def test_content_safety_union_with_protected_write_and_no_copy_stays_covered() -> None:
    state = _state(
        _llm(on_success="fork_in", response_field="answer"),
        _node("fork", None, "fork_in", None, node_type="gate", routes={"all": "fork"}, fork_to=("peer_in", "updated_in")),
        _node("peer", "passthrough", "peer_in", "peer_done"),
        _value_transform("updated", "updated_in", "updated_done", [{"target": "answer", "expression": "'short'"}]),
        _coalesce("join", {"peer": "peer_done", "updated": "updated_done"}),
        _safety("safety", "join", "main", fields=("answer",)),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


def test_content_safety_copy_after_union_stays_covered() -> None:
    state = _state(
        _llm(on_success="fork_in", response_field="answer"),
        _node("fork", None, "fork_in", None, node_type="gate", routes={"all": "fork"}, fork_to=("peer_in", "updated_in")),
        _node("peer", "passthrough", "peer_in", "peer_done"),
        _value_transform("updated", "updated_in", "updated_done", [{"target": "answer", "expression": "'short'"}]),
        _coalesce("join", {"peer": "peer_done", "updated": "updated_done"}),
        _value_transform("copy", "join", "safe_in", [{"target": "full_answer", "expression": "row['answer']"}]),
        _safety("safety", "safe_in", "main", fields=("answer",)),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


def test_content_safety_controlled_copy_branch_stays_covered_after_union() -> None:
    state = _state(
        _llm(on_success="fork_in", response_field="answer"),
        _node("fork", None, "fork_in", None, node_type="gate", routes={"all": "fork"}, fork_to=("copy_in", "updated_in")),
        _value_transform("copy", "copy_in", "copy_control_in", [{"target": "full_answer", "expression": "row['answer']"}]),
        _safety("copy_safety", "copy_control_in", "copy_done", fields=("answer",)),
        _value_transform("updated", "updated_in", "updated_done", [{"target": "answer", "expression": "'short'"}]),
        _coalesce("join", {"copy": "copy_done", "updated": "updated_done"}),
        _safety("safety", "join", "main", fields=("answer",)),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


def test_content_safety_all_fields_covers_union_copy() -> None:
    safety = _safety("safety", "join", "main")
    state = _state(
        _llm(on_success="fork_in", response_field="answer"),
        _node("fork", None, "fork_in", None, node_type="gate", routes={"all": "fork"}, fork_to=("copy_in", "updated_in")),
        _value_transform("copy", "copy_in", "copy_done", [{"target": "full_answer", "expression": "row['answer']"}]),
        _value_transform("updated", "updated_in", "updated_done", [{"target": "answer", "expression": "'short'"}]),
        _coalesce("join", {"copy": "copy_done", "updated": "updated_done"}),
        replace(safety, options={**safety.options, "fields": "all"}),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


@pytest.mark.parametrize("join_type", ["queue", "row_union"])
def test_content_safety_non_merging_join_with_copy_and_write_stays_covered(join_type: str) -> None:
    left_done = "joined" if join_type == "queue" else "copy_done"
    right_done = "joined" if join_type == "queue" else "updated_done"
    join = (
        _queue("joined") if join_type == "queue" else _row_union(branches={"copy": left_done, "updated": right_done}, on_success="joined")
    )
    state = _state(
        _llm(on_success="fork_in", response_field="answer"),
        _node("fork", None, "fork_in", None, node_type="gate", routes={"all": "fork"}, fork_to=("copy_in", "updated_in")),
        _value_transform("copy", "copy_in", left_done, [{"target": "full_answer", "expression": "row['answer']"}]),
        _value_transform("updated", "updated_in", right_done, [{"target": "answer", "expression": "'short'"}]),
        join,
        _safety("safety", "joined", "main", fields=("answer",)),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


def test_content_safety_routing_gate_queue_with_copy_and_write_stays_covered() -> None:
    state = _state(
        _llm(on_success="route_in", response_field="answer"),
        _node("route", None, "route_in", None, node_type="gate", routes={"copy": "copy_in", "updated": "updated_in"}),
        _value_transform("copy", "copy_in", "joined", [{"target": "full_answer", "expression": "row['answer']"}]),
        _value_transform("updated", "updated_in", "joined", [{"target": "answer", "expression": "'short'"}]),
        _queue("joined"),
        _safety("safety", "joined", "main", fields=("answer",)),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


def test_prompt_shield_must_dominate_every_row_union_branch() -> None:
    union = _row_union(branches={"left": "left_done", "right": "right_done"})
    state = _state(
        _shield("left_shield", "raw", "left_done"),
        _node("right_path", "passthrough", "raw", "right_done"),
        union,
        _llm(input_stream="unioned_rows"),
        source_target="raw",
    )

    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)


def test_content_safety_post_dominates_row_union_release() -> None:
    union = _row_union(branches={"left": "left_done", "right": "right_done"})
    state = _state(
        _llm(on_success="fanout_in"),
        _node(
            "fanout",
            None,
            "fanout_in",
            None,
            node_type="gate",
            routes={"all": "fork"},
            fork_to=("left", "right"),
        ),
        _node("left_path", "passthrough", "left", "left_done"),
        _node("right_path", "passthrough", "right", "right_done"),
        union,
        _safety("safety", "unioned_rows", "main"),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


def test_content_safety_unknown_downstream_fails_safe() -> None:
    assert control_coverage_findings(_state(_llm(on_success="missing")), PluginCapability.CONTENT_SAFETY)


def test_content_safety_no_op_thresholds_do_not_receive_blocking_coverage_credit() -> None:
    no_op = _safety("safety", "safe_in", "main")
    no_op = replace(
        no_op,
        options={
            "thresholds": {"hate": 6, "violence": 6, "sexual": 6, "self_harm": 6},
        },
    )

    assert control_coverage_findings(
        _state(_llm(on_success="safe_in"), no_op),
        PluginCapability.CONTENT_SAFETY,
    )


def test_bedrock_controls_dominate_llm_input_and_post_dominate_every_output() -> None:
    state = _state(
        _shield(
            "prompt_shield",
            "raw",
            "llm_in",
            plugin="aws_bedrock_prompt_shield",
        ),
        _llm(on_success="content_in"),
        _safety(
            "content_safety",
            "content_in",
            "main",
            plugin="aws_bedrock_content_safety",
        ),
        source_target="raw",
    )

    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()
    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


def test_bedrock_content_safety_input_source_does_not_claim_output_coverage() -> None:
    state = _state(
        _llm(on_success="content_in"),
        _node(
            "content_safety",
            "aws_bedrock_content_safety",
            "content_in",
            "main",
            options={"source": "INPUT"},
        ),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)


def test_bedrock_required_coverage_fails_for_an_unshielded_input_or_output_path() -> None:
    unshielded_input = _state(
        _llm(on_success="content_in"),
        _safety("content_safety", "content_in", "main", plugin="aws_bedrock_content_safety"),
    )
    unshielded_output = _state(
        _shield("prompt_shield", "raw", "llm_in", plugin="aws_bedrock_prompt_shield"),
        _llm(),
        source_target="raw",
    )

    assert control_coverage_findings(unshielded_input, PluginCapability.PROMPT_SHIELD)
    assert control_coverage_findings(unshielded_output, PluginCapability.CONTENT_SAFETY)


# ── llm on_error vs a required output control ────────────────────────────────
#
# An llm node's on_error edge is an independent output path, so a quarantine
# sink on it correctly fails required_control_coverage. These tests pin the
# DIAGNOSIS (which reason and stream the finding carries) and — critically —
# the fact that the only authorable repair is on_error='discard'. A coverage
# assertion alone is not enough evidence here: the abstract stream graph
# happily accepts `llm --on_error--> connection --> control --> sink`, while
# the graph builder rejects that edge outright. Both halves are asserted.


def _authorable_state(*nodes: NodeSpec, sinks: tuple[str, ...] = ("main",)) -> CompositionState:
    """Like ``_state``, but with the llm node's prompt field guaranteed.

    ``_state``'s source guarantees no fields, which is fine for the tests that
    only call ``control_coverage_findings``. Declaring ``guaranteed_fields``
    here clears the ``schema_contract_violation`` an ``_llm`` node would
    otherwise raise, so asserting on ``validate().is_valid`` becomes meaningful.
    """
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="llm_in",
            options={"path": "rows.csv", "schema": {"mode": "observed", "guaranteed_fields": ["prompt"]}},
            on_validation_failure="discard",
        ),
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


def test_content_safety_llm_error_route_to_sink_names_the_offending_error_route() -> None:
    state = _authorable_state(
        replace(_llm(on_success="safe_in"), on_error="quarantine"),
        _safety("safety", "safe_in", "main"),
        sinks=("main", "quarantine"),
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)

    assert [(finding.component_id, finding.reason, finding.uncovered_stream) for finding in findings] == [
        ("judge", "output_error_route_not_post_dominated", "quarantine"),
    ]


def test_content_safety_llm_error_route_discard_is_covered_and_authorable() -> None:
    """The one repair the rejection message offers must actually validate."""
    state = _authorable_state(
        replace(_llm(on_success="safe_in"), on_error="discard"),
        _safety("safety", "safe_in", "main"),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()
    assert state.validate().is_valid


def test_llm_error_route_through_the_control_is_not_authorable() -> None:
    """Interposing a control on an error branch is NOT a repair — pin that.

    Stream-level coverage accepts this shape, which makes it look like a
    sanctioned pattern. It is not: on_error may only name a sink or 'discard'
    (core/dag/builder.py:1108, mirrored in composer state validation), so the
    graph rejects the edge. Any message or authoring aid that offers this
    shape sends the planner between two rejections forever.
    """
    state = _authorable_state(
        replace(_llm(on_success="safe_in"), on_error="quarantine_in"),
        _safety("safety", "safe_in", "main"),
        _safety("quarantine_safety", "quarantine_in", "quarantine"),
        sinks=("main", "quarantine"),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()
    assert "transform_on_error_unknown_sink" in {error.error_code for error in state.validate().errors}


def test_llm_error_route_is_named_when_a_multi_hop_success_path_is_covered() -> None:
    """The discriminating case: on_success covered through hops, on_error not.

    This is the shape that must yield the error-route reason, and it is what
    keeps the narrowing honest. Widening the condition to "any uncovered stream
    that happens to be some node's on_error target" would still pass the
    trivially-broken cases below while breaking
    ``test_content_safety_error_route_to_sink_is_uncovered``, where the
    uncovered on_error belongs to a DOWNSTREAM node, not the llm node.
    """
    state = _authorable_state(
        replace(_llm(on_success="mid_in"), on_error="quarantine"),
        _node("mid", "passthrough", "mid_in", "safe_in"),
        _safety("safety", "safe_in", "main"),
        sinks=("main", "quarantine"),
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)

    assert [(finding.reason, finding.uncovered_stream) for finding in findings] == [
        ("output_error_route_not_post_dominated", "quarantine"),
    ]


def test_llm_error_route_reason_stays_general_when_another_path_is_also_uncovered() -> None:
    """The error-route diagnosis claims the SOLE uncovered stream, or nothing.

    Here on_success writes straight to a sink, so both edges are uncovered and
    naming only the error route would send the author on a repair that leaves
    the pipeline rejected.
    """
    state = _authorable_state(
        replace(_llm(on_success="main"), on_error="quarantine"),
        sinks=("main", "quarantine"),
    )

    findings = control_coverage_findings(state, PluginCapability.CONTENT_SAFETY)

    assert [(finding.reason, finding.uncovered_stream) for finding in findings] == [
        ("output_not_post_dominated", None),
    ]


# ── prompt-field provability (R2-F17 compounding half, elspeth-5c0c09db31) ───


def _llm_with_template(template: str, *, input_stream: str = "llm_in", on_success: str = "main") -> NodeSpec:
    """An LLM node whose prompt template is authored verbatim.

    ``_llm`` synthesises ``{{ row.<field> }}`` accesses; these cases turn on
    templates that carry NO provable ``row.*`` access at all.

    The template must be one a real candidate could still carry, so the
    upstream binding guard is asserted here rather than in each case:
    ``_validate_prompt_template_variable_bindings`` (elspeth-bea314a89b) now
    rejects bare-variable templates like ``{{ text }}`` at
    ``CompositionState.validate`` — earlier in the funnel than coverage — so
    that shape can no longer reach a coverage decision at all. Dynamic
    ``row[<expr>]`` access is the surviving route to an empty provable field
    set; it stays clean under the rule's second limb too, because these
    fixtures declare no ``required_input_fields`` (elspeth-a9ba80cb0b). The
    rule returns a TUPLE of entries, so the clean verdict is empty, not None. Without this assertion a later tightening of the binding guard would
    leave the provability cases silently vacuous: they call
    ``control_coverage_findings`` directly and would keep passing on a shape
    production forbids.
    """
    assert not _validate_prompt_template_variable_bindings(
        _node("probe", "llm", input_stream, on_success, options={"prompt_template": template})
    ), f"fixture template is rejected before coverage runs: {template!r}"
    return _node(
        "judge",
        "llm",
        input_stream,
        on_success,
        options={"prompt_template": template, "response_field": "llm_response"},
    )


def _all_fields_shield(node_id: str, input_stream: str, on_success: str) -> NodeSpec:
    """A shield configured with the string scope ``fields: all``."""
    return _node(
        node_id,
        "azure_prompt_shield",
        input_stream,
        on_success,
        options={"fields": "all"},
    )


def test_all_fields_shield_is_credited_when_prompt_fields_are_unprovable() -> None:
    """AWS acceptance run 2 (R2-F17): a correctly placed shield was rejected.

    The incident's own template was ``Classify: {{ text }}``, which has no
    ``row.*`` access, so the provable prompt field set is empty — and the
    empty-set bail-out ran BEFORE the ``fields: all`` shortcut, so a control
    that scans every field was never credited and ``input_not_dominated``
    fired on a conforming pipeline. ``all`` is a superset of every protected
    set, provable or not.

    The fixture uses dynamic ``row[<expr>]`` access rather than the incident's
    literal template because ``{{ text }}`` is now rejected upstream at
    ``CompositionState.validate`` (elspeth-bea314a89b) and can no longer reach
    coverage. The regression this pins is the ordering of the ``fields: all``
    shortcut against the empty-set bail-out, which is unchanged by how the
    protected set came to be empty.
    """
    state = _state(
        _all_fields_shield("shield", "raw", "llm_in"),
        _llm_with_template("Classify: {{ row[lookup.field_name] }}"),
        source_target="raw",
    )

    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()


def test_all_fields_shield_does_not_cover_dynamic_prompt_after_downstream_rewrite() -> None:
    state = _state(
        _all_fields_shield("shield", "raw", "rewrite_in"),
        _value_transform(
            "rewrite",
            "rewrite_in",
            "llm_in",
            [{"target": "prompt", "expression": "row['untrusted']"}],
        ),
        _llm_with_template("Classify: {{ row[lookup.field_name] }}"),
        source_target="raw",
    )

    findings = control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)

    assert [(finding.component_id, finding.reason) for finding in findings] == [
        ("judge", "input_fields_unprovable"),
    ]
    assert findings[0].scanned_fields == ()


def test_all_fields_shield_covers_dynamic_prompt_after_downstream_field_mapping() -> None:
    """A mapper only relocates values already scanned by an all-field shield."""
    state = _state(
        _all_fields_shield("shield", "raw", "mapping_in"),
        _node(
            "rename",
            "field_mapper",
            "mapping_in",
            "llm_in",
            options={"mapping": {"untrusted": "prompt"}, "select_only": False},
        ),
        _llm_with_template("Classify: {{ row[lookup.field_name] }}"),
        source_target="raw",
    )

    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()


def test_unprovable_prompt_fields_are_a_distinct_diagnosis_naming_both_field_sets() -> None:
    """A field-scoped shield still fails closed — but says why, not "not covered".

    An empty extraction is not proof that no row field reaches the prompt, so
    a control scanning a specific list cannot be credited. The author needs
    the distinct diagnosis, not the generic domination message which points at
    a topology that is in fact correct.

    The fixture is the dynamic ``row[<expr>]`` access this rationale names:
    every row field it reads is chosen at render time, so the prompt provably
    DOES consume row data while the statically provable set stays empty — the
    fail-closed case in its purest form, and the shape that survives the
    upstream bare-variable guard (elspeth-bea314a89b).
    """
    state = _state(
        _shield("shield", "raw", "llm_in", fields=("prompt",)),
        _llm_with_template("Classify: {{ row[lookup.field_name] }}"),
        source_target="raw",
    )

    findings = control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)

    assert [(finding.component_id, finding.reason) for finding in findings] == [
        ("judge", "input_fields_unprovable"),
    ]
    assert findings[0].protected_fields == ()
    assert findings[0].scanned_fields == ("prompt",)


def test_missing_shield_preserves_the_unprovable_prompt_field_diagnosis() -> None:
    """Unprovable scope must block unsafe field-scoped auto-wiring."""
    state = _state(_llm_with_template("Classify: {{ row[lookup.field_name] }}"))

    findings = control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)

    assert [(finding.component_id, finding.reason) for finding in findings] == [
        ("judge", "input_fields_unprovable"),
    ]


def _multi_query_llm(
    *,
    prompt_template: str,
    queries: dict[str, object],
    required_input_fields: list[str],
    input_stream: str = "llm_in",
    on_success: str = "main",
) -> NodeSpec:
    """A multi-query LLM node; its declaration, not its templates, decides what the queries can see (ADR-051)."""
    return _node(
        "judge",
        "llm",
        input_stream,
        on_success,
        options={
            "prompt_template": prompt_template,
            "required_input_fields": required_input_fields,
            "response_field": "llm_response",
            "queries": queries,
        },
    )


def test_template_text_does_not_decide_multi_query_provability() -> None:
    """A dynamic shared template cannot widen what a query sees: its ``source_row`` holds the declaration only.

    Required-control coverage reads the declaration plus each query's
    ``input_fields`` values, so a shield scanning exactly that set is credited
    whatever the template text does.
    """
    state = _state(
        _shield("shield", "raw", "llm_in", fields=("prompt",)),
        _multi_query_llm(
            prompt_template="Classify: {{ row.source_row[lookup.field_name] }}",
            queries={"q.a": {"input_fields": {"prompt": "prompt"}}},
            required_input_fields=["prompt"],
        ),
        source_target="raw",
    )

    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()


def test_a_declared_multi_query_node_without_a_shield_is_an_auto_wirable_topology_failure() -> None:
    """A provable declaration makes a missing shield the wirable diagnosis.

    Required-control auto-wiring acts only on ``input_not_dominated``
    (required_controls._AUTO_WIRE_ACTIONABLE_REASONS).
    """
    state = _state(
        _multi_query_llm(
            prompt_template="Classify: {{ row.source_row[lookup.field_name] }}",
            queries={"q.a": {"input_fields": {"prompt": "prompt"}, "template": "Classify: {{ row.prompt }}"}},
            required_input_fields=["prompt"],
        )
    )

    findings = control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)

    assert [(finding.component_id, finding.reason) for finding in findings] == [
        ("judge", "input_not_dominated"),
    ]
    assert findings[0].protected_fields == ("prompt",)


def test_the_multi_query_protected_set_is_the_declaration_and_every_query_input() -> None:
    """Every declared field and every query's ``input_fields`` value can reach a prompt."""
    llm = _multi_query_llm(
        prompt_template="{{ row.source_row.shared_context }}",
        queries={
            "q.a": {"input_fields": {"prompt": "prompt"}},
            "q.b": {"input_fields": {"prompt": "prompt"}, "template": "Classify: {{ row.prompt }}"},
        },
        required_input_fields=["shared_context"],
    )

    partial = _state(_shield("shield", "raw", "llm_in", fields=("prompt",)), llm, source_target="raw")
    findings = control_coverage_findings(partial, PluginCapability.PROMPT_SHIELD)
    assert [(finding.component_id, finding.reason) for finding in findings] == [
        ("judge", "input_not_dominated"),
    ]
    assert findings[0].protected_fields == ("prompt", "shared_context")

    covered = _state(
        _shield("shield", "raw", "llm_in", fields=("prompt", "shared_context")),
        llm,
        source_target="raw",
    )
    assert control_coverage_findings(covered, PluginCapability.PROMPT_SHIELD) == ()


def test_an_opted_out_multi_query_node_stays_unprovable() -> None:
    """``[]`` gives every query's ``source_row`` the whole row: no field-scoped control can be credited."""
    state = _state(
        _shield("shield", "raw", "llm_in", fields=("prompt",)),
        _multi_query_llm(
            prompt_template="Classify: {{ row.source_row[lookup.field_name] }}",
            queries={"q.a": {"input_fields": {"prompt": "prompt"}}},
            required_input_fields=[],
        ),
        source_target="raw",
    )

    findings = control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)

    assert [(finding.component_id, finding.reason) for finding in findings] == [
        ("judge", "input_fields_unprovable"),
    ]


def test_mismatched_shield_still_fires_and_carries_both_field_sets() -> None:
    """The real finding must survive the credit fix, with both sets named."""
    state = _state(
        _shield("shield", "raw", "llm_in", fields=("benign_label",)),
        _llm(prompt_fields=("untrusted_prompt",)),
        source_target="raw",
    )

    findings = control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)

    assert [(finding.component_id, finding.reason) for finding in findings] == [
        ("judge", "input_not_dominated"),
    ]
    assert findings[0].protected_fields == ("untrusted_prompt",)
    assert findings[0].scanned_fields == ("benign_label",)


def test_declared_scan_scopes_renders_a_frozen_authored_list_and_fails_soft() -> None:
    """The DIAGNOSIS read must survive ``freeze_fields``, and never raise.

    ``NodeSpec.__post_init__`` deep-freezes ``options``, so an authored
    ``fields: [...]`` list arrives as a ``tuple`` and an exact ``list`` check
    here would silently render every real control's scope as empty — an
    accept-gate failure the coverage assertions could not see, because the set
    is diagnosis-only and never decides credit.
    """
    node = _shield("shield", "raw", "llm_in", fields=("prompt", "context"))
    assert type(node.options["fields"]) is tuple
    assert _declared_scan_scopes(node.options) == frozenset({"prompt", "context"})

    # A non-string ENTRY is dropped, never stringified: this set is echoed
    # verbatim into an author-facing rejection, so rendering str(7) would state
    # that the control scans a field named "7" — not a field name, and not
    # something the author wrote. Under-reporting a malformed scope is the safe
    # direction; the rejection itself stands either way.
    mixed = _node("s", "azure_prompt_shield", "raw", "out", options={"fields": ["prompt", 7, None, "context"]})
    assert _declared_scan_scopes(mixed.options) == frozenset({"prompt", "context"})

    # A string scope is one name; every other shape, and an absent key, render
    # as nothing rather than raising — this walk must not abort a rejection
    # message it exists to enrich.
    assert _declared_scan_scopes(_node("s", "azure_prompt_shield", "raw", "out", options={"fields": "all"}).options) == frozenset({"all"})
    for malformed in ({}, {"fields": None}, {"fields": 7}, {"fields": {"prompt": True}}, {"fields": b"prompt"}):
        assert _declared_scan_scopes(_node("s", "azure_prompt_shield", "raw", "out", options=malformed).options) == frozenset()


def test_all_fields_control_is_credited_for_output_coverage_too() -> None:
    """The ``all`` shortcut is role-agnostic: it dominates any protected set."""
    state = _authorable_state(
        _llm(on_success="safe_in"),
        _node(
            "safety",
            "azure_content_safety",
            "safe_in",
            "main",
            options={"fields": "all", "thresholds": {"hate": 4, "violence": 4, "sexual": 4, "self_harm": 4}},
        ),
    )

    assert control_coverage_findings(state, PluginCapability.CONTENT_SAFETY) == ()


def test_external_call_below_the_shield_preserves_unprovable_field_diagnosis() -> None:
    """Unprovable scope remains authoritative over the topology diagnosis.

    A ``web_scrape`` between the shield and the LLM reintroduces unscanned
    content, so no upstream shield scope can cover this node. The diagnostic
    renderer uses the empty scanned-field set to avoid claiming the wiring is
    correct, while the unprovable reason prevents unsafe partial auto-wiring.
    """
    state = _state(
        _shield("shield", "raw", "fetch_in"),
        _node("fetch", "web_scrape", "fetch_in", "llm_in"),
        _llm_with_template("Classify: {{ row[lookup.field_name] }}"),
        source_target="raw",
    )

    findings = control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)

    assert [(finding.component_id, finding.reason) for finding in findings] == [
        ("judge", "input_fields_unprovable"),
    ]
    # No field sets are asserted for a topology failure — naming a control
    # that does not dominate would be a second false statement.
    assert findings[0].scanned_fields == ()


def _self_publishing_state(node_type: str, *, guarded: bool) -> CompositionState:
    """An llm feeding one implicit self-publisher that omits ``on_success``.

    Each kind is wired the way the composer actually wires it — a queue is fed
    by producers publishing to its own id, a coalesce declares ``branches`` —
    so a finding is attributable to the missing control rather than to a
    malformed graph. ``on_error="discard"`` is the shape that made the defect
    reachable: it left a non-produced route target as the node's only surviving
    stream.
    """
    node_id = f"{node_type}_x"
    if node_type == "queue":
        producer_target = node_id
        node = replace(_node(node_id, None, node_id, None, node_type=node_type), on_error="discard")
    elif node_type == "coalesce":
        producer_target = "post_llm"
        node = replace(
            _node(node_id, None, "post_llm", None, node_type=node_type),
            on_error="discard",
            branches={"branch": "post_llm"},
        )
    else:
        producer_target = "post_llm"
        node = replace(_node(node_id, None, "post_llm", None, node_type=node_type), on_error="discard")

    nodes = [_llm(on_success=producer_target), node]
    if guarded:
        nodes.append(
            _node(
                "safety",
                "azure_content_safety",
                node_id,
                "main",
                options={"fields": "all", "thresholds": {"hate": 4, "violence": 4, "sexual": 4, "self_harm": 4}},
            )
        )
    return _state(*nodes)


@pytest.mark.parametrize("node_type", sorted(_IMPLICIT_SELF_PUBLISHING_NODE_TYPES))
def test_a_self_publishing_node_does_not_hide_a_missing_required_control(node_type: str) -> None:
    """An implicit self-publisher must not launder a MISSING control into a satisfied one.

    ``queue``, ``coalesce`` and ``aggregation`` all publish their success output
    under their OWN id when ``on_success`` is omitted — that is
    ``published_success_connection``'s whole reason to exist. ``coverage.py``
    restated the rule with a coalesce-only arm, so an aggregation or queue in
    that shape read as publishing nothing. Its only surviving stream was then
    ``on_error`` (``discard``), and ``_stream_proves_output_control``
    short-circuits True on a non-produced route target — so a REQUIRED
    CONTENT_SAFETY control was reported SATISFIED on a pipeline carrying no
    content-safety control at all (elspeth-b231af0c16). A false accept on an
    admission gate, which also suppressed the repair: ``required_controls.py``
    auto-wires the control in only when coverage reports it uncovered.

    BEHAVIOURAL, and enumerated from the runtime authority. Two properties a
    stream-list or set-comparison assertion would not have:

    * It asserts the CONTROL OUTCOME an operator relies on, not an intermediate
      stream tuple. The defect was never that the tuple looked wrong; it was
      that a security verdict came out of it.
    * Membership derives from ``_IMPLICIT_SELF_PUBLISHING_NODE_TYPES``, so a
      fourth self-publishing kind is covered the day it is added. A pin
      comparing two hand-written sets goes green under a mutation that edits
      both sides — the shape ``yaml_generator.py``'s node-type guard still has.
    """
    findings = control_coverage_findings(_self_publishing_state(node_type, guarded=False), PluginCapability.CONTENT_SAFETY)

    assert findings, f"a {node_type} publishing under its own id hid a missing CONTENT_SAFETY control"


@pytest.mark.parametrize("node_type", sorted(_IMPLICIT_SELF_PUBLISHING_NODE_TYPES))
def test_a_self_publishing_node_still_accepts_a_real_downstream_control(node_type: str) -> None:
    """The discriminating half: the guard must not reject a genuinely covered pipeline.

    Without this, the test above would pass equally against a coverage function
    that reported a finding for every pipeline containing one of these kinds —
    a guard that rejects legal configurations is worse than the defect it
    closes. Together the two make the finding attributable to the ABSENT
    control rather than to the node kind.
    """
    findings = control_coverage_findings(_self_publishing_state(node_type, guarded=True), PluginCapability.CONTENT_SAFETY)

    assert findings == (), f"a content-safety control downstream of a {node_type} was not credited: {findings}"
