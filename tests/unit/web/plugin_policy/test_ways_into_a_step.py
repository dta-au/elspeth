"""Required-control coverage asks about every way rows take into and out of an LLM step."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import pytest
from tests.integration.web.test_execute_stored_workflow_required_control import _accepted

from elspeth.config_loading import load_settings_from_config_dict
from elspeth.contracts.plugin_capabilities import ControlMode, PluginCapability
from elspeth.core.config import ElspethSettings
from elspeth.core.dynaconf_normalization import lowercase_schema_keys, output_name_in_a_run
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer import yaml_generator
from elspeth.web.composer.required_controls import required_control_refusal
from elspeth.web.composer.state import CompositionState, NodeSpec, NodeType, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.yaml_generator import generate_pipeline_dict
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution.schemas import ValidationResult
from elspeth.web.execution.validation import validate_pipeline_for_trained_operator
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    model_choice_artifact_hash,
    prompt_review_anchor_hash_from_options,
    prompt_shield_recommendation_warning_groups,
)
from elspeth.web.plugin_policy.coverage import (
    ControlCoverageFinding,
    _node_input_streams,
    _node_output_streams,
    build_output_stream_graph,
    control_coverage_findings,
    producers_into,
)
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.plugin_policy.validation import _control_coverage_finding

SHIELD = PluginCapability.PROMPT_SHIELD
SAFETY = PluginCapability.CONTENT_SAFETY
OBSERVED = {"schema": {"mode": "observed"}}
AZURE = {"endpoint": "https://example.cognitiveservices.azure.com", "api_key": "synthetic-key", "fields": "all", **OBSERVED}
JoinKind = Literal["coalesce", "row_union"]
JOINS = pytest.mark.parametrize("kind", ["coalesce", "row_union"])
FIRST = pytest.mark.parametrize("first", ["a", "b"], ids=["a_is_input", "b_is_input"])


def _step(
    node_id: str, plugin: str | None, reads: str, writes: str | None, options: dict[str, Any] | None = None, **fields: Any
) -> NodeSpec:
    node = NodeSpec(
        id=node_id,
        node_type="transform",
        plugin=plugin,
        input=reads,
        on_success=writes,
        on_error="discard",
        options=OBSERVED if options is None else options,
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )
    return replace(node, **fields)


def _plain(node_id: str, reads: str, writes: str, **fields: Any) -> NodeSpec:
    return _step(node_id, "passthrough", reads, writes, **fields)


def _rewrite(node_id: str, reads: str, writes: str) -> NodeSpec:
    """A step that changes a field: a check before it does not count for the step after it."""
    options = {**OBSERVED, "operations": [{"target": "text", "expression": "row['text'] + '!'"}]}
    return _step(node_id, "value_transform", reads, writes, options)


def _shield(node_id: str, reads: str, writes: str, **fields: Any) -> NodeSpec:
    return _step(node_id, "azure_prompt_shield", reads, writes, AZURE, **fields)


def _safety(reads: str, writes: str) -> NodeSpec:
    thresholds = {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 0}
    return _step("safety", "azure_content_safety", reads, writes, {**AZURE, "thresholds": thresholds})


def _llm(reads: str, writes: str = "main") -> NodeSpec:
    options = {
        "provider": "openrouter",
        "model": "example/model",
        "system_prompt": "Rate the text.",
        "prompt_template": "{{ row.text }}",
        "required_input_fields": ["text"],
        "response_field": "answer",
        "api_key": {"secret_ref": "EXAMPLE_KEY"},
    }
    return _step("model", "llm", reads, writes, {**options, **OBSERVED})


def _queue(queue_id: str) -> NodeSpec:
    return _step(queue_id, None, queue_id, None, {}, node_type="queue", on_error=None)


def _gate(reads: str, *, fork_to: tuple[str, ...] | None = None, routes: dict[str, str] | None = None) -> NodeSpec:
    routes = {"true": "fork", "false": "discard"} if routes is None else routes
    return _step("gate", None, reads, None, {}, node_type="gate", condition="True", routes=routes, fork_to=fork_to)


def _join(kind: JoinKind, branches: dict[str, str], first: str) -> NodeSpec:
    """A join that publishes ``joined``: a coalesce under its own id, a row_union under its ``on_success``."""
    ordered = {name: branches[name] for name in sorted(branches, key=lambda name: name != first)}
    coalesce = kind == "coalesce"
    return _step(
        "joined" if coalesce else "union",
        None,
        next(iter(ordered.values())),
        None if coalesce else "joined",
        {},
        node_type=kind,
        on_error=None,
        branches=ordered,
        policy="require_all" if coalesce else None,
        merge="union" if coalesce else None,
    )


def _draft(
    sources: dict[str, str], *nodes: NodeSpec, failed_rows: str = "discard", outputs: tuple[str, ...] = ("main",)
) -> CompositionState:
    fixed = {"schema": {"mode": "flexible", "fields": ["text: str"]}}
    return CompositionState(
        sources={
            name: SourceSpec(plugin="csv", on_success=stream, options={"path": f"{name}.csv", **fixed}, on_validation_failure=failed_rows)
            for name, stream in sources.items()
        },
        nodes=nodes,
        edges=(),
        outputs=tuple(
            OutputSpec(
                name=name,
                plugin="json",
                options={"path": f"out{number}.jsonl", **OBSERVED, "mode": "write", "collision_policy": "auto_increment"},
                on_write_failure="discard",
            )
            for number, name in enumerate(outputs)
        ),
        metadata=PipelineMetadata(),
        version=1,
    )


def _run_settings(state: CompositionState) -> ElspethSettings:
    return load_settings_from_config_dict(generate_pipeline_dict(state))


def _snapshot_that_requires(capability: PluginCapability) -> PluginAvailabilitySnapshot:
    base = PluginAvailabilitySnapshot.for_trained_operator(create_catalog_service())
    return PluginAvailabilitySnapshot.create(
        policy_hash=base.policy_hash,
        principal_scope=base.principal_scope,
        available=base.available,
        unavailable=base.unavailable,
        selected=base.selected,
        usable_profile_aliases=base.usable_profile_aliases,
        selected_profile_aliases=base.selected_profile_aliases,
        control_modes=((capability, ControlMode.REQUIRED),),
        binding_generation_fingerprint=base.binding_generation_fingerprint,
        authority=base.authority,
    )


def _wiring_errors(state: CompositionState) -> list[str]:
    """Errors of the draft, without the field guarantees an observed schema cannot give."""
    return [entry.message for entry in state.validate().errors if "guarantees" not in entry.message]


def _shield_findings(state: CompositionState) -> tuple[ControlCoverageFinding, ...]:
    return control_coverage_findings(state, SHIELD)


SHIELDED = _shield("shield", "rows", "q")
TRIMMED_BY_A_RUN = pytest.mark.parametrize(
    "written", ["q ", " q", "q\n", "q\u00a0"], ids=["blank_behind", "blank_before", "line_break", "fixed_blank"]
)


@pytest.mark.parametrize(
    ("behind", "through_covered"),
    [
        pytest.param((_llm("q"),), True, id="llm_reads_the_queue"),
        pytest.param((_plain("between", "q", "x"), _llm("x")), True, id="unchanged_step_between"),
        pytest.param((_rewrite("between", "q", "x"), _llm("x")), False, id="step_between"),
        pytest.param((_rewrite("between", "q", "p"), _queue("p"), _llm("p")), False, id="second_queue"),
        pytest.param((_gate("q", routes={"true": "x", "false": "discard"}), _llm("x")), True, id="gate_between"),
    ],
)
def test_a_source_straight_into_a_queue_counts(behind: tuple[NodeSpec, ...], through_covered: bool) -> None:
    direct = _draft({"checked": "rows", "direct": "q"}, SHIELDED, _queue("q"), *behind)
    through = _draft({"checked": "rows", "other": "rows2"}, SHIELDED, _shield("shield2", "rows2", "q"), _queue("q"), *behind)

    assert _wiring_errors(direct) == []
    assert _wiring_errors(through) == []
    [finding] = _shield_findings(direct)
    assert (finding.component_id, finding.reason) == ("model", "input_not_dominated")
    assert ("source:direct" in finding.neighbor_streams) or bool(finding.neighbor_steps)
    assert (_shield_findings(through) == ()) is through_covered


@TRIMMED_BY_A_RUN
@pytest.mark.parametrize("producer", ["source", "step"])
def test_a_name_counts_as_a_run_reads_it(written: str, producer: str) -> None:
    """A run trims the name and connects the rows to the queue."""
    if producer == "source":
        state = _draft({"checked": "rows", "direct": written}, SHIELDED, _queue("q"), _llm("q"))
    else:
        state = _draft({"checked": "rows", "direct": "rows2"}, SHIELDED, _rewrite("plain", "rows2", written), _queue("q"), _llm("q"))

    settings = _run_settings(state)
    written_in_a_run = {step.name: step.on_success for step in settings.transforms} | {"direct": settings.sources["direct"].on_success}
    assert written_in_a_run["direct" if producer == "source" else "plain"] == "q"

    [finding] = _shield_findings(state)
    if producer == "source":
        assert finding.neighbor_streams == ("source:direct",)
    else:
        assert finding.neighbor_steps == ("plain",)


@TRIMMED_BY_A_RUN
def test_a_control_counts_under_the_name_a_run_reads(written: str) -> None:
    published = _draft({"source": "rows"}, _shield("shield", "rows", written), _llm("q"))
    read = _draft({"source": "rows"}, _shield("shield", "rows", "q"), _llm(written))

    assert _shield_findings(published) == ()
    assert _shield_findings(read) == ()


@TRIMMED_BY_A_RUN
def test_a_branch_counts_under_the_name_a_run_reads(written: str) -> None:
    def draft(plugin: str) -> CompositionState:
        other = _shield("other", "b", "q") if plugin == "shield" else _plain("other", "b", "q")
        join = _join("row_union", {"a": "a_out", "b": written}, "a")
        return _draft({"source": "rows"}, _gate("rows", fork_to=("a", "b")), _shield("shield", "a", "a_out"), other, join, _llm("joined"))

    assert _shield_findings(draft("shield")) == ()
    assert [finding.component_id for finding in _shield_findings(draft("plain"))] == ["model"]


@TRIMMED_BY_A_RUN
def test_content_safety_counts_under_the_name_a_run_reads(written: str) -> None:
    covered = _draft({"source": "rows"}, _llm("rows", written), _safety("q", "main"))
    uncovered = _draft({"source": "rows"}, _llm("rows", written), _plain("plain", "q", "main"))

    assert control_coverage_findings(covered, SAFETY) == ()
    assert [finding.component_id for finding in control_coverage_findings(uncovered, SAFETY)] == ["model"]


SPELLINGS = {
    "clean": "x1",
    "blank_before": " x1",
    "blank_behind": "x1 ",
    "line_break": "x1\n",
    "two_line_breaks": "x1\n\n",
    "fixed_blank": "x1\u00a0",
    "upper_case": "X1",
}
EVERY_SPELLING = frozenset(SPELLINGS)
LOADED_SPELLINGS = {
    "source_on_success": EVERY_SPELLING,
    "input": EVERY_SPELLING,
    "on_success": EVERY_SPELLING,
    "on_error": EVERY_SPELLING,
    "fork_branch": EVERY_SPELLING,
    "coalesce_branch": EVERY_SPELLING,
    "row_union_branch": EVERY_SPELLING,
    "coalesce_id": EVERY_SPELLING,
    "gate_route": frozenset({"clean", "upper_case"}),
    "queue_id": frozenset({"clean"}),
}


def _draft_with_name(kind: str, name: str) -> CompositionState:
    if kind == "source_on_success":
        return _draft({"source": name}, _plain("step", "x1", "main"))
    if kind in ("input", "on_success", "on_error"):
        return _draft({"source": "x1"}, _step("step", "passthrough", "x1", "main", **{kind: name}))
    if kind == "fork_branch":
        return _draft({"source": "rows"}, _gate("rows", fork_to=(name, "b")))
    if kind == "gate_route":
        return _draft({"source": "rows"}, _gate("rows", routes={"true": name, "false": "discard"}))
    if kind == "queue_id":
        return _draft({"source": "x1"}, _queue(name))
    if kind == "coalesce_id":
        return _draft({"source": "rows"}, replace(_join("coalesce", {"a": "a", "b": "b"}, "a"), id=name))
    return _draft({"source": "rows"}, _join("coalesce" if kind == "coalesce_branch" else "row_union", {"a": name, "b": "b"}, "a"))


def _name_in_a_run(kind: str, settings: ElspethSettings) -> str | None:
    if kind == "source_on_success":
        return settings.sources["source"].on_success
    if kind in ("input", "on_success", "on_error"):
        [step] = settings.transforms
        return {"input": step.input, "on_success": step.on_success, "on_error": step.on_error}[kind]
    if kind == "fork_branch":
        fork_to = settings.gates[0].fork_to
        assert fork_to is not None
        return fork_to[0]
    if kind == "gate_route":
        return settings.gates[0].routes["true"]
    if kind == "queue_id":
        return next(iter(settings.queues))
    if kind == "coalesce_id":
        return settings.coalesce[0].name
    return (settings.coalesce or settings.row_unions)[0].branches["a"]


def _name_in_coverage(kind: str, state: CompositionState) -> str:
    graph = build_output_stream_graph(state.nodes, state.sources)
    if kind == "source_on_success":
        return next(iter(graph.sources_by_stream))
    if kind == "queue_id":
        return next(iter(graph.queue_predecessors))
    [node] = state.nodes
    if kind in ("input", "coalesce_branch", "row_union_branch"):
        return _node_input_streams(node)[0]
    [name] = [name for name in _node_output_streams(node) if name not in ("main", "discard", "fork", "b")]
    return name


@pytest.mark.parametrize(
    ("kind", "spelling"),
    [(kind, spelling) for kind in LOADED_SPELLINGS for spelling in SPELLINGS if (kind, spelling) != ("queue_id", "upper_case")],
)
def test_a_run_refuses_a_name_or_connects_by_the_name_coverage_reads(kind: str, spelling: str) -> None:
    state = _draft_with_name(kind, SPELLINGS[spelling])

    if spelling in LOADED_SPELLINGS[kind]:
        assert _name_in_coverage(kind, state) == _name_in_a_run(kind, _run_settings(state))
    else:
        with pytest.raises(ValueError, match=r"invalid characters|must be lowercase"):
            _run_settings(state)


@pytest.mark.parametrize("connection", ["x1", "X1"])
def test_every_way_counts_beside_a_queue_whose_id_has_capitals(connection: str) -> None:
    """The loader of a run writes the queue's id in lower case and leaves the names that lead there as they are."""
    direct = _draft({"checked": "rows", "direct": connection}, _shield("shield", "rows", connection), _queue("X1"), _llm(connection))
    checked = _draft({"checked": "rows"}, _shield("shield", "rows", connection), _queue("X1"), _llm(connection))

    assert list(_run_settings(direct).queues) == ["x1"]
    assert [finding.component_id for finding in _shield_findings(direct)] == ["model"]
    assert _shield_findings(checked) == ()


def _draft_with_every_name(*, source: str = "source", queue: str = "q", route: str = "side", output: str = "side") -> CompositionState:
    return _draft(
        {source: queue},
        _queue(queue),
        _gate(queue, routes={"true": route, "false": "discard"}),
        outputs=("main", output),
    )


@pytest.mark.parametrize(
    ("names", "code"),
    [
        pytest.param({"source": "source\n"}, "source_name_invalid", id="source"),
        pytest.param({"queue": "q\n"}, "node_id_invalid", id="queue"),
        pytest.param({"route": "side\n"}, "connection_label_invalid", id="gate_route"),
        pytest.param({"output": "side\n"}, "output_name_invalid", id="output"),
    ],
)
def test_a_name_with_a_line_break_at_its_end_is_refused_by_a_run_and_by_the_composer(names: dict[str, str], code: str) -> None:
    clean = _draft_with_every_name()
    broken = _draft_with_every_name(**names)

    assert set(_run_settings(clean).sinks) == {"main", "side"}
    assert code not in {error.error_code for error in clean.validate().errors}
    with pytest.raises(ValueError, match="invalid characters"):
        _run_settings(broken)
    assert code in {error.error_code for error in broken.validate().errors}


def test_a_run_trims_the_name_of_a_step_and_the_composer_asks_for_the_clean_name() -> None:
    state = _draft({"source": "rows"}, _plain("step\n", "rows", "main"))

    assert [step.name for step in _run_settings(state).transforms] == ["step"]
    assert "node_id_invalid" in {error.error_code for error in state.validate().errors}


def _answers_sent_to(name: str, way: str, *outputs: str) -> CompositionState:
    """The answers of the LLM step pass content safety, except on ``way``, which leads to ``name``."""
    sinks = ("main", *outputs)
    if way == "on_success":
        return _draft({"source": "rows"}, _llm("rows", name), outputs=sinks)
    if way == "on_error":
        model = replace(_llm("rows", "safe_in"), on_error=name)
        return _draft({"source": "rows"}, model, _safety("safe_in", "main"), outputs=sinks)
    if way == "fork_branch":
        gate = _gate("answers", fork_to=("safe_in", name))
    else:
        gate = _gate("answers", routes={"true": "safe_in", "false": name})
    return _draft({"source": "rows"}, _llm("rows", "answers"), gate, _safety("safe_in", "main"), outputs=sinks)


@pytest.mark.parametrize("name", ["side", "stop", "discard"])
@pytest.mark.parametrize("way", ["on_success", "gate_route", "fork_branch"])
def test_an_output_needs_the_control(way: str, name: str) -> None:
    state = _answers_sent_to(name, way, name)

    if name == "discard":
        with pytest.raises(ValueError, match="cannot be called 'discard'"):
            _run_settings(state)
        return
    assert name in _run_settings(state).sinks
    assert [finding.component_id for finding in control_coverage_findings(state, SAFETY)] == ["model"]


@pytest.mark.parametrize("producer", ["step", "source"])
def test_a_gate_discard_route_reaches_no_output_even_when_one_normalizes_to_that_name(producer: str) -> None:
    state = _answers_sent_to("discard", "gate_route", "DISCARD")
    if producer == "source":
        asks_a_model = SourceSpec(
            plugin="llm",
            on_success="answers",
            options={"provider": "openrouter", "model": "example/model", "prompt": "Name a town.", "count": 2, **OBSERVED},
            on_validation_failure="discard",
        )
        state = replace(state, sources={"source": asks_a_model}, nodes=state.nodes[1:])

    with pytest.raises(ValueError, match="cannot be called 'discard'"):
        _run_settings(state)
    assert control_coverage_findings(replace(state, outputs=state.outputs[:1]), SAFETY) == ()


def test_an_output_written_in_capitals_counts_as_written_too() -> None:
    state = _draft({"source": "rows"}, _llm("rows", "SAFE_IN"), _safety("SAFE_IN", "main"), outputs=("main", "SAFE_IN"))

    assert [finding.component_id for finding in control_coverage_findings(state, SAFETY)] == ["model"]


@pytest.mark.parametrize("written", ["OUT", "OUT_2", "A1", "_OUT", "Out", "OUt_2", "out", "out_2", "o1"])
def test_the_loader_and_the_check_give_an_output_the_same_name(written: str) -> None:
    [in_a_run] = lowercase_schema_keys({"sinks": {written: {}}})["sinks"]

    def findings(connection: str) -> int:
        """The answers go to content safety over ``connection``, which counts as covered unless an output has that name."""
        state = _draft({"source": "rows"}, _llm("rows", connection), _safety(connection, "main"), outputs=("main", written))
        return len(control_coverage_findings(state, SAFETY))

    assert output_name_in_a_run(written) == in_a_run
    assert findings(in_a_run) == findings(written) == 1
    assert not any(findings(other) for other in {written.lower(), written.upper(), written.title()} - {in_a_run, written})


@pytest.mark.parametrize("name", ["stop", "discard", "fork", "nowhere"])
@pytest.mark.parametrize("way", ["on_success", "on_error", "gate_route", "fork_branch"])
def test_rows_count_as_dropped_only_where_a_run_drops_them(way: str, name: str) -> None:
    dropped = name == "discard" and way in ("on_error", "gate_route")

    assert (control_coverage_findings(_answers_sent_to(name, way), SAFETY) == ()) is dropped


@pytest.mark.parametrize("way", ["on_success", "on_error", "gate_route", "fork_branch"])
def test_a_reserved_output_name_is_refused_by_a_run_and_by_the_check(way: str) -> None:
    state = _answers_sent_to("fork", way, "fork")

    with pytest.raises(ValueError, match="is reserved"):
        _run_settings(state)
    assert [finding.component_id for finding in control_coverage_findings(state, SAFETY)] == ["model"]


def test_the_route_fork_stands_for_the_branches() -> None:
    """The route itself needs no control; each branch does."""
    covered = _draft(
        {"source": "rows"},
        _llm("rows", "answers"),
        _gate("answers", fork_to=("safe_in",), routes={"true": "fork", "false": "fork"}),
        _safety("safe_in", "main"),
    )

    assert control_coverage_findings(covered, SAFETY) == ()
    assert control_coverage_findings(_answers_sent_to("side", "fork_branch", "side"), SAFETY) != ()


@pytest.mark.parametrize("written", ["discard", " discard\n"])
@pytest.mark.parametrize("outputs", [(), ("discard",)], ids=["no_output", "output_of_that_name"])
def test_an_error_route_discard_drops_the_rows_beside_any_output(written: str, outputs: tuple[str, ...]) -> None:
    state = _answers_sent_to(written, "on_error", *outputs)

    if outputs:
        with pytest.raises(ValueError, match="cannot be called 'discard'"):
            _run_settings(state)
        return
    assert _run_settings(state).transforms[0].on_error == "discard"
    assert control_coverage_findings(state, SAFETY) == ()


def test_gate_routes_that_all_discard_reach_nobody() -> None:
    state = _draft({"source": "rows"}, _llm("rows", "answers"), _gate("answers", routes={"true": "discard", "false": "discard"}))

    assert control_coverage_findings(state, SAFETY) == ()


def test_an_entry_routes_at_the_llm_step_itself_sends_no_rows_where_it_names_discard() -> None:
    """The composer stores such an entry; a run has routes at gates only."""
    covered = _draft({"source": "rows"}, replace(_llm("rows", "safe_in"), routes={"true": "discard"}), _safety("safe_in", "main"))

    assert [step.name for step in _run_settings(covered).transforms] == ["model", "safety"]
    assert control_coverage_findings(covered, SAFETY) == ()


@pytest.mark.parametrize("name", ["discard", "stop"])
def test_a_step_behind_a_gate_route_gets_the_rows(name: str) -> None:
    state = _answers_sent_to(name, "gate_route")
    plain = replace(state, nodes=(*state.nodes, _plain("plain", name, "main")))
    safety = replace(state, nodes=(*state.nodes, replace(_safety(name, "main"), id="safety2")))
    queue = replace(state, nodes=(*state.nodes, _queue(name), _plain("plain", name, "main")))

    expected = [] if name == "discard" else ["model"]
    assert [finding.component_id for finding in control_coverage_findings(plain, SAFETY)] == expected
    assert [finding.component_id for finding in control_coverage_findings(queue, SAFETY)] == expected
    assert control_coverage_findings(safety, SAFETY) == ()


@pytest.mark.parametrize("name", ["stop", "discard"])
def test_the_shield_counts_steps_and_sources_on_a_connection(name: str) -> None:
    shielded = _draft({"checked": "rows"}, _shield("shield", "rows", name), _llm(name))
    both = (_shield("shield", "rows", name), _plain("plain", "rows2", name))
    queue = _draft({"checked": "rows", "other": "rows2"}, *both, _queue(name), _llm(name))

    assert _shield_findings(shielded) == ()
    assert [finding.component_id for finding in _shield_findings(queue)] == ["model"]


@pytest.mark.parametrize("name", ["side", "stop", " side", "side\n"])
def test_an_error_route_to_an_output_is_named(name: str) -> None:
    state = _answers_sent_to(name, "on_error", name.strip())
    [finding] = control_coverage_findings(state, SAFETY)

    assert _run_settings(state).transforms[0].on_error == name.strip()
    assert (finding.reason, finding.uncovered_stream) == ("output_error_route_not_post_dominated", name.strip())


def test_an_error_route_that_is_the_success_route_too_is_not_named_alone() -> None:
    findings = control_coverage_findings(_draft({"source": "rows"}, replace(_llm("rows"), on_error="main")), SAFETY)

    assert [(finding.reason, finding.uncovered_stream) for finding in findings] == [
        ("output_not_post_dominated", None),
        ("output_error_route_not_post_dominated", "main"),
    ]


def test_the_id_of_a_queue_is_taken_as_written() -> None:
    assert _node_output_streams(_queue("q ")) == ("q ",)
    assert _node_output_streams(_plain("step", "rows", "q ")) == ("q",)


@pytest.mark.parametrize("name", ["discard\n", "safe_in\n", "stop\n"])
def test_a_gate_route_counts_as_written(name: str) -> None:
    state = _answers_sent_to(name, "gate_route", name)

    assert [finding.component_id for finding in control_coverage_findings(state, SAFETY)] == ["model"]
    with pytest.raises(ValueError, match="invalid characters"):
        _run_settings(state)


def _check_before_a_run(state: CompositionState, data_dir: Path) -> ValidationResult:
    """The answer of the check before a run, for a draft as it is read from the store."""
    return validate_pipeline_for_trained_operator(
        CompositionState.from_dict(state.to_dict()),
        SimpleNamespace(data_dir=data_dir),
        yaml_generator,
        plugin_snapshot=_snapshot_that_requires(SAFETY),
        session_id="session",
    )


def _errors_before_a_run(state: CompositionState, data_dir: Path) -> list[str | None]:
    """The steps that check names for the required control."""
    return [error.component_id for error in _check_before_a_run(state, data_dir).errors if error.error_code == "required_control_coverage"]


@pytest.mark.parametrize("name", ["side", "discard\n", "safe_in\n", "stop\n"])
def test_the_check_before_a_run_refuses_the_uncovered_route(name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "synthetic-fingerprint-key")

    assert _errors_before_a_run(_answers_sent_to(name, "gate_route", name), tmp_path) == ["model"]
    assert _errors_before_a_run(_answers_sent_to("discard", "gate_route"), tmp_path) == []


@pytest.mark.parametrize("name", ["stop", "discard"])
@pytest.mark.parametrize("way", ["on_success", "gate_route", "fork_branch"])
def test_the_check_before_a_run_refuses_an_uncovered_output(way: str, name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "synthetic-fingerprint-key")

    expected = [] if way == "gate_route" and name == "discard" else ["model"]
    assert _errors_before_a_run(_answers_sent_to(name, way, name), tmp_path) == expected


def test_the_check_before_a_run_counts_an_output_written_in_capitals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "synthetic-fingerprint-key")

    assert _errors_before_a_run(_answers_sent_to("discard", "gate_route", "DISCARD"), tmp_path) == []


type FailsAt = Literal["llm", "step", "gate"]


def _failed_rows_to_the_closer(
    kind: JoinKind, closer: str, *, inside: bool = True, outputs: tuple[str, ...] = ("main",), at: FailsAt = "llm"
) -> CompositionState:
    """The LLM step stands on a branch of the join or before the fork.

    Its own ``on_error`` names the join, or that of a step or gate behind it on the branch.
    """
    behind: tuple[NodeSpec, ...] = ()
    if at == "llm":
        model = replace(_llm("a", "a_out") if inside else _llm("rows", "answers"), on_error=closer)
    else:
        model = _llm("a", "answers")
        later = _plain("later", "answers", "a_out") if at == "step" else _gate("answers", routes={"true": "a_out", "false": "discard"})
        behind = (replace(later, id="later", on_error=closer),)
    fork = _gate("rows" if inside else "answers", fork_to=("a", "b"), routes={"true": "fork", "false": "fork"})
    other = (_plain("plain_b", "b", "b_out"),) if inside else (_plain("plain_a", "a", "a_out"), _plain("plain_b", "b", "b_out"))
    join = replace(_join(kind, {"a": "a_out", "b": "b_out"}, "a"), id=closer)
    after = _safety(closer if kind == "coalesce" else "joined", "main")
    return _draft({"source": "rows"}, model, fork, join, after, *behind, *other, outputs=outputs)


def _errors_of_a_ready_draft(state: CompositionState, data_dir: Path) -> list[str]:
    """Every error of the check before a run, once the reviews of the LLM step are accepted and the files are in place."""
    rows = data_dir / "blobs" / "session" / "rows.csv"
    rows.parent.mkdir(parents=True, exist_ok=True)
    rows.write_text("text\nhello\n")
    (data_dir / "outputs" / "session").mkdir(parents=True, exist_ok=True)
    sources = {name: replace(source, options={**source.options, "path": str(rows)}) for name, source in state.sources.items()}
    outputs = tuple(
        replace(output, options={**output.options, "path": str(data_dir / "outputs" / "session" / f"{output.name}.jsonl")})
        for output in state.outputs
    )
    options = {key: value for key, value in _llm("rows").options.items() if key != "api_key"}
    options |= {"provider": "bedrock", "model": "bedrock/example.model-v1:0"}
    prompt_hash = prompt_review_anchor_hash_from_options(options)
    assert prompt_hash is not None
    options[INTERPRETATION_REQUIREMENTS_KEY] = [
        _accepted("llm_prompt_template", options["prompt_template"], prompt_hash),
        _accepted("llm_model_choice", options["model"], model_choice_artifact_hash(options["model"])),
    ]
    nodes = tuple(replace(node, options=options) if node.id == "model" else node for node in state.nodes)
    ready = replace(state, sources=sources, nodes=nodes, outputs=outputs)
    return [error.message for error in _check_before_a_run(ready, data_dir).errors]


def _ways_into(node_id: str, state: CompositionState) -> list[str | None]:
    [node] = [node for node in state.nodes if node.id == node_id]
    return [way.id if way else None for way in producers_into(node, build_output_stream_graph(state.nodes, state.sources))]


@JOINS
@pytest.mark.parametrize("at", ["llm", "step", "gate"])
@pytest.mark.parametrize("closer", ["stop", "union"])
def test_failed_rows_that_end_at_the_closer_of_their_branch_need_no_control(
    kind: JoinKind, closer: str, at: FailsAt, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "synthetic-fingerprint-key")
    state = _failed_rows_to_the_closer(kind, closer, at=at)
    covered = kind == "row_union" and at in ("llm", "gate")

    assert (control_coverage_findings(state, SAFETY) == ()) is covered
    assert (_errors_of_a_ready_draft(state, tmp_path) == []) is covered
    assert _ways_into(closer, state) == ["model" if at == "llm" else "later", "plain_b"]
    assert _ways_into("safety", state) == [closer]
    # The answers themselves still need it, and so do failed rows that reach an output.
    unsafe = tuple(replace(node, plugin="passthrough", options=OBSERVED) if node.id == "safety" else node for node in state.nodes)
    assert control_coverage_findings(replace(state, nodes=unsafe), SAFETY) != ()
    assert control_coverage_findings(_failed_rows_to_the_closer(kind, closer, outputs=("main", closer), at=at), SAFETY) != ()


@JOINS
@pytest.mark.parametrize("blank_in", ["on_error", "id"])
def test_the_name_of_the_closer_counts_without_blanks_around_it(kind: JoinKind, blank_in: str) -> None:
    state = _failed_rows_to_the_closer(kind, "union")
    changed = {"on_error": ("model", {"on_error": " union\n"}), "id": ("union", {"id": " union\n"})}
    node_id, fields = changed[blank_in]
    nodes = tuple(replace(node, **fields) if node.id == node_id else node for node in state.nodes)

    assert (control_coverage_findings(replace(state, nodes=nodes), SAFETY) == ()) is (kind == "row_union")


@JOINS
def test_failed_rows_sent_to_a_closer_from_outside_its_branches_do_not_bypass_adjacent_control(
    kind: JoinKind, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "synthetic-fingerprint-key")

    messages = _errors_of_a_ready_draft(_failed_rows_to_the_closer(kind, "union", inside=False), tmp_path)

    assert any("directly after 'model'" in message for message in messages)
    assert any("'plain_a', 'plain_b'" in message for message in messages)


@pytest.mark.parametrize(("node_type", "may_end_there"), [("transform", True), ("gate", True), ("aggregation", False)])
def test_a_step_and_a_gate_may_name_a_closer_and_an_aggregation_may_not(node_type: NodeType, may_end_there: bool) -> None:
    """At an aggregation a run knows only outputs, so the name stays one that needs the control."""
    node = replace(_plain("step", "a", "a_out"), node_type=node_type, on_error="union")

    assert ("union" not in _node_output_streams(node, frozenset({"union"}))) is may_end_there


def test_a_queue_fed_by_sources_alone_is_not_covered() -> None:
    [finding] = _shield_findings(_draft({"one": "q", "two": "q"}, _queue("q"), _llm("q")))

    assert finding.neighbor_steps == ("q",)
    assert finding.neighbor_streams == ("source:one", "source:two")


def test_a_control_behind_the_queue_covers_every_source() -> None:
    state = _draft({"one": "q", "two": "q"}, _queue("q"), _shield("shield", "q", "x"), _llm("x"))

    assert _wiring_errors(state) == []
    assert _shield_findings(state) == ()


def test_only_the_queue_past_the_control_is_named() -> None:
    """The first queue lies behind a control, the second does not."""
    state = _draft(
        {"one": "early", "two": "early", "direct": "late"},
        _queue("early"),
        _shield("shield", "early", "late"),
        _queue("late"),
        _llm("late"),
    )

    [finding] = _shield_findings(state)
    assert finding.neighbor_steps == ("late",)
    assert finding.neighbor_streams == ("source:direct",)


@FIRST
@JOINS
def test_every_branch_of_a_join_counts(kind: JoinKind, first: str) -> None:
    fork = _gate("rows", fork_to=("a", "b"))
    state = _draft(
        {"source": "rows"},
        fork,
        _shield("shield", "a", "a_out"),
        _plain("plain", "b", "b_out"),
        _join(kind, {"a": "a_out", "b": "b_out"}, first),
        _llm("joined"),
    )

    assert _wiring_errors(state) == []
    assert [finding.component_id for finding in _shield_findings(state)] == ["model"]


@JOINS
@pytest.mark.parametrize("connection", [7, {"bad": "connection"}])
def test_a_non_text_branch_leaves_the_join_unprotected(kind: JoinKind, connection: object) -> None:
    join = _step(
        "joined" if kind == "coalesce" else "union",
        None,
        "checked",
        None if kind == "coalesce" else "joined",
        node_type=kind,
        on_error=None,
        branches={"a": "checked", "b": connection},
    )
    shield = _shield("shield", "rows", "checked")
    state = _draft({"source": "rows"}, shield, join, _llm("joined"))

    graph = build_output_stream_graph(state.nodes, state.sources)
    assert set(graph.consumers_by_stream) == {"rows", "checked", "joined"}
    assert producers_into(join, graph) == (shield, None)
    assert [component for component, _ in prompt_shield_recommendation_warning_groups(state)] == ["node:model"]
    assert [finding.component_id for finding in _shield_findings(state)] == ["model"]


@FIRST
def test_a_row_union_with_a_control_on_every_branch_is_covered(first: str) -> None:
    fork = _gate("rows", fork_to=("a", "b"))
    state = _draft(
        {"source": "rows"},
        fork,
        _shield("shield", "a", "a_out"),
        _shield("shield2", "b", "b_out"),
        _join("row_union", {"a": "a_out", "b": "b_out"}, first),
        _llm("joined"),
    )

    assert _wiring_errors(state) == []
    assert _shield_findings(state) == ()


def test_a_source_beside_a_control_on_one_connection_is_not_covered() -> None:
    state = _draft({"checked": "rows", "direct": "x"}, _shield("shield", "rows", "x"), _llm("x"))

    assert [finding.component_id for finding in _shield_findings(state)] == ["model"]
    assert any("Duplicate producer" in message for message in _wiring_errors(state))


@pytest.mark.parametrize(
    "steps",
    [
        pytest.param((_llm(""),), id="llm_without_an_input"),
        pytest.param((_step("union", None, "", "x", {}, node_type="row_union", on_error=None), _llm("x")), id="row_union_without_branches"),
        pytest.param((_queue("q"), _llm("q")), id="queue_nothing_feeds"),
    ],
)
def test_a_step_nothing_feeds_is_not_covered(steps: tuple[NodeSpec, ...]) -> None:
    state = _draft({"source": "rows"}, _shield("shield", "rows", "main"), *steps)

    assert [finding.component_id for finding in _shield_findings(state)] == ["model"]


@pytest.mark.parametrize(
    "state",
    [
        pytest.param(_draft({"source": "rows"}, _shield("shield", "rows", "main", on_error="x"), _llm("x")), id="error_route_to_the_llm"),
        pytest.param(
            _draft({"source": "rows"}, _shield("shield", "rows", "q", on_error="q"), _queue("q"), _llm("q")), id="error_route_to_a_queue"
        ),
        pytest.param(_draft({"source": "rows"}, SHIELDED, _queue("q"), _llm("q"), failed_rows="q"), id="failed_source_rows_to_a_queue"),
        pytest.param(
            _draft({"source": "rows"}, _shield("shield", "rows", "x"), _llm("x"), failed_rows="x"), id="failed_source_rows_to_the_llm"
        ),
    ],
)
def test_error_and_quarantine_routes_cannot_lead_back_into_the_graph(state: CompositionState) -> None:
    """Coverage does not ask about these ways, because no such draft is valid.

    ``on_error`` may name an output or the join that closes the branches the
    step stands on. At that join the failed row ends and goes no further.
    """
    assert any("on_error" in message or "on_validation_failure" in message for message in _wiring_errors(state))


@pytest.mark.parametrize("position", ["llm_feeds_the_queue", "llm_reads_the_queue"])
def test_content_safety_with_two_sources_into_one_queue(position: str) -> None:
    def draft(*behind: NodeSpec, out: str) -> CompositionState:
        if position == "llm_feeds_the_queue":
            return _draft({"asked": "rows", "one": "q", "two": "q"}, _llm("rows", "q"), _queue("q"), *behind)
        return _draft({"one": "q", "two": "q"}, _queue("q"), _llm("q", out), *behind)

    tail = "q" if position == "llm_feeds_the_queue" else "out"
    covered = draft(_safety(tail, "main"), out="out")
    uncovered = draft(_plain("plain", tail, "main"), out="out")

    assert _wiring_errors(covered) == []
    assert _wiring_errors(uncovered) == []
    assert control_coverage_findings(covered, SAFETY) == ()
    assert [finding.component_id for finding in control_coverage_findings(uncovered, SAFETY)] == ["model"]


@FIRST
@JOINS
@pytest.mark.parametrize("safety_at", ["behind_the_join", "on_the_other_branch", "nowhere"])
def test_content_safety_with_a_step_that_has_several_inputs(kind: JoinKind, first: str, safety_at: str) -> None:
    other = _safety("b", "b_out") if safety_at == "on_the_other_branch" else _plain("plain", "b", "b_out")
    last = _safety("joined", "main") if safety_at == "behind_the_join" else _plain("last", "joined", "main")
    state = _draft(
        {"source": "rows"},
        _gate("rows", fork_to=("a", "b")),
        _llm("a", "a_out"),
        other,
        _join(kind, {"a": "a_out", "b": "b_out"}, first),
        last,
    )

    assert _wiring_errors(state) == []
    assert (control_coverage_findings(state, SAFETY) == ()) is (safety_at == "behind_the_join" and kind == "row_union")


def test_the_finding_names_the_queue_and_the_source() -> None:
    [finding] = _shield_findings(_draft({"checked": "rows", "direct": "q"}, SHIELDED, _queue("q"), _llm("q")))

    message = _control_coverage_finding(finding).message

    assert "directly before 'model'" in message
    assert "move 'q' before it" in message
    assert "'source:direct'" in message
    assert "source:checked" not in message


def test_a_step_that_reads_the_whole_row_gets_the_wiring_as_the_reason() -> None:
    """No declared fields either, but no list of fields would cover the rows of that source."""
    whole_row = replace(_llm("q"), options={**_llm("q").options, "required_input_fields": []})
    [finding] = _shield_findings(_draft({"checked": "rows", "direct": "q"}, SHIELDED, _queue("q"), whole_row))

    shown = _control_coverage_finding(finding)

    assert finding.reason == "input_fields_unprovable"
    assert "required_input_fields" in shown.message
    assert "fields: 'all'" in shown.message
    assert shown.suggestion is not None
    assert "directly before 'model'" in shown.suggestion
    assert "fields: 'all'" in shown.suggestion
    assert "required_input_fields" in shown.suggestion
    assert "Move 'q' before the prompt shield step" in shown.suggestion


def test_a_step_past_the_control_gets_the_wiring_as_the_reason() -> None:
    whole_row = replace(_llm("q"), options={**_llm("q").options, "required_input_fields": []})
    past = _draft({"checked": "rows", "other": "rows2"}, SHIELDED, _rewrite("plain", "rows2", "q"), _queue("q"), whole_row)
    through = replace(past, nodes=(SHIELDED, _shield("shield2", "rows2", "q"), _queue("q"), whole_row))
    [finding] = _shield_findings(past)

    shown = _control_coverage_finding(finding)

    assert _wiring_errors(past) == []
    assert "directly before 'model'" in shown.message
    assert shown.suggestion is not None
    assert "Move 'plain' before the prompt shield step" in shown.suggestion
    assert "fields: 'all'" in shown.message + shown.suggestion
    assert _shield_findings(through) == ()


@pytest.mark.parametrize("control", ["scans_one_field", "behind_it_a_step_writes_the_field", "none"])
def test_a_step_that_reads_the_whole_row_gets_the_fields_as_the_reason_without_a_way_past(control: str) -> None:
    operations = {**OBSERVED, "operations": [{"target": "text", "expression": "row['text'] + '!'"}]}
    shield = _shield("shield", "rows", "x")
    steps = {
        "scans_one_field": (replace(shield, options={**AZURE, "fields": ["text"]}),),
        "behind_it_a_step_writes_the_field": (replace(shield, on_success="y"), _step("rewrite", "value_transform", "y", "x", operations)),
        "none": (_plain("plain", "rows", "x"),),
    }[control]
    whole_row = replace(_llm("x"), options={**_llm("x").options, "required_input_fields": []})
    [finding] = _shield_findings(_draft({"source": "rows"}, *steps, whole_row))

    assert "fields: 'all'" in _control_coverage_finding(finding).message


def test_the_message_speaks_of_the_way_before_the_queue_only() -> None:
    """Behind the first queue one route passes the control and one does not."""
    routes = _gate("early", routes={"true": "x", "false": "late"})
    state = _draft({"direct": "early"}, _queue("early"), routes, _shield("shield", "x", "late"), _queue("late"), _llm("late"))
    [finding] = _shield_findings(state)

    message = _control_coverage_finding(finding).message

    assert _wiring_errors(state) == []
    assert "move 'late' before it" in message
    assert "'source:direct'" in message


def test_the_finding_names_a_few_sources_and_counts_the_rest() -> None:
    [finding] = _shield_findings(_draft({f"s{number}": "q" for number in range(9)}, _queue("q"), _llm("q")))

    message = _control_coverage_finding(finding).message

    assert message.count("'source:s") == 3
    assert "and 6 more" in message


def test_an_edit_that_adds_such_a_source_is_refused_with_both_names() -> None:
    before = _draft({"checked": "rows"}, SHIELDED, _queue("q"), _llm("q"))
    after = replace(before, sources={**before.sources, "direct": replace(before.sources["checked"], on_success="q")})
    snapshot = _snapshot_that_requires(SHIELD)
    view = PolicyCatalogView.for_trained_operator(create_catalog_service(), snapshot)

    refusal = required_control_refusal(before, after, snapshot, view)

    assert refusal is not None
    assert "move 'q' before it" in refusal.message
    assert "'source:direct'" in refusal.message
    assert required_control_refusal(before, replace(before, version=2), snapshot, view) is None


@JOINS
def test_a_branch_that_is_no_text_has_an_unknown_producer(kind: JoinKind) -> None:
    first, second = _shield("left", "a", "a_out"), _shield("right", "b", "7")
    join = _join(kind, {"a": "a_out", "b": "7"}, "a")
    state = _draft({"source": "rows"}, _gate("rows", fork_to=("a", "b")), first, second, join, _llm("joined"))
    malformed: Any = {"a": "a_out", "b": 7}

    draft = state.with_node(replace(join, branches=malformed))

    assert producers_into(draft.nodes[3], build_output_stream_graph(draft.nodes, draft.sources)) == (first, None)
    assert [finding.component_id for finding in _shield_findings(draft)] == ["model"]
    assert not draft.validate().is_valid
