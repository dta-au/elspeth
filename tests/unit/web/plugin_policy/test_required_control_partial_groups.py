"""Only operator-required checks constrain partial groups."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

import pytest
from tests.unit.web.composer.test_planner_authoring_aids import _custody_context
from tests.unit.web.plugin_policy.test_coverage import (
    _coalesce as _coverage_coalesce,
)
from tests.unit.web.plugin_policy.test_coverage import (
    _model as _coverage_model,
)
from tests.unit.web.plugin_policy.test_coverage import (
    _node as _coverage_node,
)
from tests.unit.web.plugin_policy.test_coverage import (
    _plain as _coverage_plain,
)
from tests.unit.web.plugin_policy.test_coverage import (
    _row_union as _coverage_row_union,
)
from tests.unit.web.plugin_policy.test_coverage import (
    _safety as _coverage_safety,
)
from tests.unit.web.plugin_policy.test_coverage import (
    _shield as _coverage_shield,
)
from tests.unit.web.plugin_policy.test_coverage import (
    _state as _coverage_state,
)

from elspeth.contracts.plugin_capabilities import ControlMode, PluginCapability
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.required_controls import required_control_refusal
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer.tools import build_set_pipeline_candidate
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.plugin_policy.coverage import control_coverage_findings
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot

_CONTENT = "ticket_id,body\nT-1,one line\n"
_PARTIAL_POLICIES = ("best_effort", "first")


def _empty_state() -> CompositionState:
    return CompositionState(sources={}, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)


def _view(required: PluginCapability | None = None) -> tuple[PluginAvailabilitySnapshot, PolicyCatalogView]:
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    if required is not None:
        snapshot = replace(snapshot, control_modes=((required, ControlMode.REQUIRED),))
    return snapshot, PolicyCatalogView.for_trained_operator(catalog, snapshot)


def _control_options(plugin: str, fields: str | list[str]) -> dict[str, Any]:
    common: dict[str, Any] = {
        "endpoint": "https://b601.cognitiveservices.azure.com",
        "api_key": {"secret_ref": "AZURE_CONTENT_SAFETY_KEY"},
        "fields": fields,
        "schema": {"mode": "observed"},
    }
    if plugin == "azure_content_safety":
        common["thresholds"] = {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 2}
    return common


def _llm(input_name: str, output_name: str, *, input_field: str = "body") -> dict[str, Any]:
    return {
        "id": "model",
        "node_type": "transform",
        "plugin": "llm",
        "input": input_name,
        "on_success": output_name,
        "on_error": "discard",
        "options": {
            "provider": "bedrock",
            "model": "bedrock/anthropic.claude-3-haiku-20240307-v1:0",
            "region_name": "us-east-1",
            "system_prompt": "Return a brief assessment.",
            "prompt_template": f"Assess {{{{ row.{input_field} }}}}.",
            "required_input_fields": [input_field],
            "response_field": "answer",
            "schema": {"mode": "observed"},
        },
    }


def _output(name: str) -> dict[str, Any]:
    return {
        "sink_name": name,
        "plugin": "json",
        "options": {
            "path": f"outputs/{name}.jsonl",
            "format": "jsonl",
            "mode": "write",
            "collision_policy": "auto_increment",
            "schema": {"mode": "observed"},
        },
        "on_write_failure": "discard",
    }


def _source() -> dict[str, Any]:
    return {
        "plugin": "csv",
        "on_success": "rows",
        "options": {
            "schema": {
                "mode": "flexible",
                "fields": ["ticket_id: str", "body: str"],
                "guaranteed_fields": ["ticket_id", "body"],
            },
        },
        "on_validation_failure": "discard",
        "inline_blob": {"filename": "tickets.csv", "mime_type": "text/csv", "content": _CONTENT},
    }


def _join_pipeline(
    tmp_path: Path,
    *,
    capability: PluginCapability,
    policy: str,
    content_fields: str | list[str] | tuple[str, ...] = ("answer", "body"),
    control_before_split: bool = False,
    with_join: bool = True,
    control_error: str = "errors",
) -> dict[str, Any]:
    if capability is PluginCapability.PROMPT_SHIELD:
        control = {
            "id": "required_check",
            "node_type": "transform",
            "plugin": "azure_prompt_shield",
            "input": "rows" if control_before_split else "left",
            "on_success": "checked_rows" if control_before_split else "shielded",
            "on_error": control_error,
            "options": _control_options("azure_prompt_shield", ["body"]),
        }
        model = _llm("left" if control_before_split else "shielded", "left_done")
        branch_nodes = [model] if control_before_split else [control, model]
    else:
        model = _llm("left", "model_answer")
        control = {
            "id": "required_check",
            "node_type": "transform",
            "plugin": "azure_content_safety",
            "input": "model_answer",
            "on_success": "left_done",
            "on_error": control_error,
            "options": _control_options(
                "azure_content_safety",
                list(content_fields) if isinstance(content_fields, tuple) else content_fields,
            ),
        }
        branch_nodes = [model, control]

    split_input = "checked_rows" if control_before_split else "rows"
    nodes: list[dict[str, Any]] = []
    if control_before_split:
        nodes.append(control)
    nodes.extend(
        [
            {
                "id": "split",
                "node_type": "gate",
                "input": split_input,
                "on_error": "discard",
                "condition": "True",
                "routes": {"true": "fork", "false": "discard"},
                "fork_to": ["left", "right"],
            },
            *branch_nodes,
            {
                "id": "right_copy",
                "node_type": "transform",
                "plugin": "passthrough",
                "input": "right",
                "on_success": "right_done" if with_join else "archive",
                "on_error": "discard",
                "options": {"schema": {"mode": "observed"}},
            },
        ]
    )
    if with_join:
        join: dict[str, Any] = {
            "id": "merge",
            "node_type": "coalesce",
            "input": "left_done",
            "branches": {"left": "left_done", "right": "right_done"},
            "policy": policy,
            "merge": "nested",
            "on_success": "main",
        }
        if policy == "best_effort":
            join["timeout_seconds"] = 5
        nodes.append(join)

    outputs = [_output("main" if with_join else "left_done"), _output("errors")]
    if not with_join:
        outputs.append(_output("archive"))
    return {
        "source": _source(),
        "nodes": nodes,
        "edges": [],
        "outputs": outputs,
        "metadata": {"name": "Required-control join policy"},
    }


def _collector_pipeline(
    tmp_path: Path,
    *,
    capability: PluginCapability,
    policy: Literal["require_all", "best_effort"],
    content_fields: str | list[str] | tuple[str, ...] = ("answer", "line"),
) -> dict[str, Any]:
    explode = {
        "id": "explode",
        "node_type": "transform",
        "plugin": "line_explode",
        "input": "rows",
        "on_success": "lines",
        "on_error": "discard",
        "options": {
            "source_field": "body",
            "output_field": "line",
            "include_index": True,
            "index_field": "line_index",
            "schema": {"mode": "observed"},
        },
    }
    if capability is PluginCapability.PROMPT_SHIELD:
        check = {
            "id": "required_check",
            "node_type": "transform",
            "plugin": "azure_prompt_shield",
            "input": "lines",
            "on_success": "shielded",
            "on_error": "errors",
            "options": _control_options("azure_prompt_shield", ["line"]),
        }
        model = _llm("shielded", "members", input_field="line")
        members = [check, model]
    else:
        model = _llm("lines", "model_answer", input_field="line")
        check = {
            "id": "required_check",
            "node_type": "transform",
            "plugin": "azure_content_safety",
            "input": "model_answer",
            "on_success": "members",
            "on_error": "errors",
            "options": _control_options(
                "azure_content_safety",
                list(content_fields) if isinstance(content_fields, tuple) else content_fields,
            ),
        }
        members = [model, check]
    collector = {
        "id": "collect",
        "node_type": "collector",
        "plugin": "batch_stats",
        "input": "members",
        "on_success": "main",
        "scope_name": "lines_scope",
        "scope_opener": "explode",
        "scope_policy": policy,
        "options": {"value_field": "line_index", "schema": {"mode": "observed"}},
    }
    return {
        "source": _source(),
        "nodes": [explode, *members, collector],
        "edges": [],
        "outputs": [_output("main"), _output("errors")],
        "metadata": {"name": "Required-control collector policy"},
    }


@dataclass(frozen=True)
class _Outcome:
    built: str
    refusal: str | None


def _set_pipeline(tmp_path: Path, pipeline: dict[str, Any], *, required: PluginCapability | None = None) -> _Outcome:
    """Build the pipeline, then ask the one admission rule every change passes."""
    snapshot, view = _view(required)
    context = _custody_context(tmp_path, _CONTENT, view=view, snapshot=snapshot)
    (tmp_path / "outputs").mkdir()
    built = build_set_pipeline_candidate(pipeline, _empty_state(), context)
    refusal = required_control_refusal(_empty_state(), built.result.updated_state, snapshot, view)
    return _Outcome(
        "" if built.acceptable else str(built.result.validation.errors),
        None if refusal is None else refusal.message,
    )


def _assert_accepted(outcome: _Outcome) -> None:
    assert outcome == _Outcome("", None)


def _assert_required_group_refusal(outcome: _Outcome, *, advice: str = "before the split") -> None:
    assert outcome.built == ""
    assert outcome.refusal is not None
    for required_text in ("merge", "left", "required_check", "require_all", advice):
        assert required_text in outcome.refusal


@pytest.mark.parametrize("capability", [PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY])
@pytest.mark.parametrize("policy", _PARTIAL_POLICIES)
def test_web_without_operator_requirement_accepts_partial_join(
    tmp_path: Path,
    capability: PluginCapability,
    policy: str,
) -> None:
    result = _set_pipeline(tmp_path, _join_pipeline(tmp_path, capability=capability, policy=policy))
    _assert_accepted(result)


@pytest.mark.parametrize("policy", _PARTIAL_POLICIES)
def test_required_prompt_shield_refuses_partial_join(tmp_path: Path, policy: str) -> None:
    result = _set_pipeline(
        tmp_path,
        _join_pipeline(tmp_path, capability=PluginCapability.PROMPT_SHIELD, policy=policy),
        required=PluginCapability.PROMPT_SHIELD,
    )
    _assert_required_group_refusal(result)


def test_prompt_shield_on_a_non_model_branch_field_requires_complete_group(tmp_path: Path) -> None:
    def pipeline(policy: str) -> dict[str, Any]:
        authored = _join_pipeline(tmp_path, capability=PluginCapability.PROMPT_SHIELD, policy=policy)
        check = next(node for node in authored["nodes"] if node["id"] == "required_check")
        check["input"] = "mapped"
        check["options"]["fields"] = ["page"]
        model = next(node for node in authored["nodes"] if node["id"] == "model")
        model["options"]["prompt_template"] = "Assess {{ row.page }}."
        model["options"]["required_input_fields"] = ["page"]
        mapper = {
            "id": "make_page",
            "node_type": "transform",
            "plugin": "field_mapper",
            "input": "left",
            "on_success": "mapped",
            "on_error": "discard",
            "options": {"mapping": {"body": "page"}, "schema": {"mode": "observed"}},
        }
        authored["nodes"].insert(authored["nodes"].index(check), mapper)
        return authored

    partial = tmp_path / "partial"
    complete = tmp_path / "complete"
    partial.mkdir()
    complete.mkdir()
    refused = _set_pipeline(
        partial,
        pipeline("best_effort"),
        required=PluginCapability.PROMPT_SHIELD,
    )
    assert refused.refusal is not None
    assert "Use require_all or, when the text exists before the split and isn't checked there yet, put the check there." in refused.refusal
    _assert_accepted(_set_pipeline(complete, pipeline("require_all"), required=PluginCapability.PROMPT_SHIELD))


def test_prompt_shield_may_read_only_an_earlier_model_answer_inside_its_branch(tmp_path: Path) -> None:
    pipeline = _join_pipeline(tmp_path, capability=PluginCapability.PROMPT_SHIELD, policy="best_effort")
    split = next(node for node in pipeline["nodes"] if node["id"] == "split")
    split["input"] = "checked_rows"
    entry_check = {
        "id": "entry_check",
        "node_type": "transform",
        "plugin": "azure_prompt_shield",
        "input": "rows",
        "on_success": "checked_rows",
        "on_error": "discard",
        "options": _control_options("azure_prompt_shield", ["body"]),
    }
    first_model = _llm("left", "first_answer")
    first_model["id"] = "first_model"
    check = next(node for node in pipeline["nodes"] if node["id"] == "required_check")
    check["input"] = "first_answer"
    check["options"]["fields"] = ["answer"]
    model = next(node for node in pipeline["nodes"] if node["id"] == "model")
    model["options"]["prompt_template"] = "Assess {{ row.answer }}."
    model["options"]["required_input_fields"] = ["answer"]
    model["options"]["response_field"] = "second_answer"
    pipeline["nodes"].insert(0, entry_check)
    pipeline["nodes"].insert(pipeline["nodes"].index(check), first_model)

    _assert_accepted(_set_pipeline(tmp_path, pipeline, required=PluginCapability.PROMPT_SHIELD))


@pytest.mark.parametrize("control_error", ["discard", "merge"])
def test_required_prompt_shield_refusal_includes_discarded_and_join_routed_rejections(
    tmp_path: Path,
    control_error: str,
) -> None:
    result = _set_pipeline(
        tmp_path,
        _join_pipeline(
            tmp_path,
            capability=PluginCapability.PROMPT_SHIELD,
            policy="best_effort",
            control_error=control_error,
        ),
        required=PluginCapability.PROMPT_SHIELD,
    )
    _assert_required_group_refusal(result)


@pytest.mark.parametrize("fields", [["answer", "body"], "all"], ids=["named-original-field", "all-fields"])
def test_required_content_safety_refuses_partial_join_when_it_reads_original_text(
    tmp_path: Path,
    fields: str | list[str],
) -> None:
    result = _set_pipeline(
        tmp_path,
        _join_pipeline(
            tmp_path,
            capability=PluginCapability.CONTENT_SAFETY,
            policy="best_effort",
            content_fields=fields,
        ),
        required=PluginCapability.CONTENT_SAFETY,
    )
    _assert_required_group_refusal(result, advice="read only the model's answers")
    assert result.refusal is not None
    assert "model's answers (fields [answer])" in result.refusal
    assert "first 'model'" in result.refusal
    assert "first 'required_check'" not in result.refusal


def test_required_content_safety_allows_partial_join_for_only_the_model_answer(tmp_path: Path) -> None:
    result = _set_pipeline(
        tmp_path,
        _join_pipeline(
            tmp_path,
            capability=PluginCapability.CONTENT_SAFETY,
            policy="best_effort",
            content_fields=["answer"],
        ),
        required=PluginCapability.CONTENT_SAFETY,
    )
    _assert_accepted(result)


@pytest.mark.parametrize("capability", [PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY])
def test_required_check_allows_require_all_join(tmp_path: Path, capability: PluginCapability) -> None:
    result = _set_pipeline(
        tmp_path,
        _join_pipeline(tmp_path, capability=capability, policy="require_all"),
        required=capability,
    )
    _assert_accepted(result)


def test_required_prompt_shield_before_split_keeps_best_effort_available(tmp_path: Path) -> None:
    result = _set_pipeline(
        tmp_path,
        _join_pipeline(
            tmp_path,
            capability=PluginCapability.PROMPT_SHIELD,
            policy="best_effort",
            control_before_split=True,
        ),
        required=PluginCapability.PROMPT_SHIELD,
    )
    _assert_accepted(result)


@pytest.mark.parametrize("capability", [PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY])
def test_required_check_without_join_may_write_the_other_copy(tmp_path: Path, capability: PluginCapability) -> None:
    result = _set_pipeline(
        tmp_path,
        _join_pipeline(
            tmp_path,
            capability=capability,
            policy="best_effort",
            with_join=False,
        ),
        required=capability,
    )
    _assert_accepted(result)


@pytest.mark.parametrize("capability", [PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY])
def test_web_without_operator_requirement_accepts_best_effort_collector(
    tmp_path: Path,
    capability: PluginCapability,
) -> None:
    result = _set_pipeline(tmp_path, _collector_pipeline(tmp_path, capability=capability, policy="best_effort"))
    _assert_accepted(result)


@pytest.mark.parametrize("capability", [PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY])
def test_required_check_refuses_best_effort_collector(tmp_path: Path, capability: PluginCapability) -> None:
    result = _set_pipeline(
        tmp_path,
        _collector_pipeline(tmp_path, capability=capability, policy="best_effort"),
        required=capability,
    )
    assert result.built == ""
    assert result.refusal is not None
    for required_text in ("collect", "required_check", "require_all"):
        assert required_text in result.refusal
    assert "model and its required check before 'explode'" in result.refusal


@pytest.mark.parametrize("capability", [PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY])
def test_moving_the_model_and_check_before_the_collector_opener_is_accepted(
    tmp_path: Path,
    capability: PluginCapability,
) -> None:
    pipeline = _collector_pipeline(tmp_path, capability=capability, policy="best_effort")
    nodes = pipeline["nodes"]
    explode = next(node for node in nodes if node["id"] == "explode")
    model = next(node for node in nodes if node["id"] == "model")
    check = next(node for node in nodes if node["id"] == "required_check")
    model["options"]["prompt_template"] = "Assess {{ row.body }}."
    model["options"]["required_input_fields"] = ["body"]
    if capability is PluginCapability.PROMPT_SHIELD:
        check["input"] = "rows"
        check["options"]["fields"] = ["body"]
        model["input"] = "shielded"
        model["on_success"] = "checked_before_group"
    else:
        model["input"] = "rows"
        model["on_success"] = "model_answer"
        check["input"] = "model_answer"
        check["on_success"] = "checked_before_group"
        check["options"]["fields"] = ["answer"]
    explode["input"] = "checked_before_group"
    collector = next(node for node in nodes if node["id"] == "collect")
    collector["input"] = "lines"
    pipeline["nodes"] = (
        [check, model, explode, collector] if capability is PluginCapability.PROMPT_SHIELD else [model, check, explode, collector]
    )

    _assert_accepted(_set_pipeline(tmp_path, pipeline, required=capability))


@pytest.mark.parametrize("capability", [PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY])
def test_voluntary_required_check_in_partial_group_without_a_model_is_accepted(
    tmp_path: Path,
    capability: PluginCapability,
) -> None:
    pipeline = _join_pipeline(tmp_path, capability=capability, policy="best_effort")
    check = next(node for node in pipeline["nodes"] if node["id"] == "required_check")
    check["input"] = "left"
    check["on_success"] = "left_done"
    check["options"]["fields"] = ["body"]
    pipeline["nodes"] = [node for node in pipeline["nodes"] if node["id"] != "model"]

    _assert_accepted(_set_pipeline(tmp_path, pipeline, required=capability))


@pytest.mark.parametrize("policy", ["require_all", "best_effort", "first"])
@pytest.mark.parametrize("capability", [PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY])
def test_required_branch_check_counts_when_its_model_is_outside_the_branch(capability: PluginCapability, policy: str) -> None:
    """A shield serves the model after the join; a content check serves the model before the split."""
    fork = _coverage_node("fork", None, "rows", None, node_type="gate", fork_to=("a", "b"))
    join = replace(_coverage_coalesce("join", {"a": "a_done", "b": "b_done"}), policy=policy)
    if capability is PluginCapability.PROMPT_SHIELD:
        nodes = (
            fork,
            _coverage_shield("check_a", "a", "a_done"),
            _coverage_shield("check_b", "b", "b_done"),
            join,
            _coverage_model(input_stream="join"),
        )
    else:
        nodes = (
            _coverage_model(input_stream="rows", on_success="answers"),
            replace(fork, input="answers"),
            _coverage_safety("check_a", "a", "a_done"),
            _coverage_safety("check_b", "b", "b_done"),
            join,
            _coverage_plain("save", "join", "main"),
        )

    findings = control_coverage_findings(_coverage_state(*nodes, source_target="rows"), capability)

    expected = [] if policy == "require_all" else ["check_a", "check_b"]
    assert [finding.component_id for finding in findings if finding.reason == "partial_group_required_control"] == expected


def test_required_content_safety_allows_best_effort_collector_for_only_the_model_answer(tmp_path: Path) -> None:
    result = _set_pipeline(
        tmp_path,
        _collector_pipeline(
            tmp_path,
            capability=PluginCapability.CONTENT_SAFETY,
            policy="best_effort",
            content_fields=["answer"],
        ),
        required=PluginCapability.CONTENT_SAFETY,
    )
    _assert_accepted(result)


@pytest.mark.parametrize("capability", [PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY])
def test_required_check_allows_require_all_collector(tmp_path: Path, capability: PluginCapability) -> None:
    result = _set_pipeline(
        tmp_path,
        _collector_pipeline(tmp_path, capability=capability, policy="require_all"),
        required=capability,
    )
    _assert_accepted(result)


def _coverage_split(node_id: str, input_stream: str, branches: tuple[str, ...]) -> Any:
    return _coverage_node(
        node_id,
        None,
        input_stream,
        None,
        node_type="gate",
        routes={"yes": "fork", "no": "discard"},
        fork_to=branches,
    )


def _partial_prompt_state(policy: str = "best_effort") -> CompositionState:
    merge = replace(
        _coverage_coalesce("merge", {"left": "left_done", "right": "right_done"}),
        policy=policy,
    )
    return _coverage_state(
        _coverage_split("split", "raw", ("left", "right")),
        _coverage_shield("required_check", "left", "model_in", fields=("prompt",)),
        _coverage_model(input_stream="model_in", on_success="left_done"),
        _coverage_plain("right_copy", "right", "right_done"),
        merge,
        source_target="raw",
    )


def test_partial_quorum_is_a_partial_group() -> None:
    findings = control_coverage_findings(_partial_prompt_state("quorum"), PluginCapability.PROMPT_SHIELD)
    assert [(finding.component_id, finding.reason, finding.group_id) for finding in findings] == [
        ("required_check", "partial_group_required_control", "merge")
    ]


def test_row_union_keeps_all_branch_semantics() -> None:
    state = _partial_prompt_state()
    union = _coverage_row_union("merge", {"left": "left_done", "right": "right_done"}, "main")
    state = replace(state, nodes=(*state.nodes[:-1], union))
    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()


def test_inner_complete_group_is_still_inside_an_outer_partial_group() -> None:
    inner = _coverage_coalesce("inner_merge", {"inner_left": "inner_left_done", "inner_right": "inner_right_done"})
    outer = replace(
        _coverage_coalesce("outer_merge", {"outer_left": "inner_merge", "outer_right": "outer_right_done"}),
        policy="best_effort",
    )
    state = _coverage_state(
        _coverage_split("outer_split", "raw", ("outer_left", "outer_right")),
        _coverage_split("inner_split", "outer_left", ("inner_left", "inner_right")),
        _coverage_shield("required_check", "inner_left", "model_in", fields=("prompt",)),
        _coverage_model(input_stream="model_in", on_success="inner_left_done"),
        _coverage_plain("inner_copy", "inner_right", "inner_right_done"),
        inner,
        _coverage_plain("outer_copy", "outer_right", "outer_right_done"),
        outer,
        source_target="raw",
    )
    findings = control_coverage_findings(state, PluginCapability.PROMPT_SHIELD)
    assert [(finding.component_id, finding.group_id) for finding in findings] == [("required_check", "outer_merge")]


def test_split_without_closer_has_no_partial_group_finding() -> None:
    state = _coverage_state(
        _coverage_split("split", "raw", ("left", "right")),
        _coverage_shield("required_check", "left", "model_in", fields=("prompt",)),
        _coverage_model(input_stream="model_in"),
        source_target="raw",
    )
    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()


def test_ordinary_branch_failure_does_not_create_a_required_control_finding() -> None:
    merge = replace(
        _coverage_coalesce("merge", {"left": "left_done", "right": "right_done"}),
        policy="best_effort",
    )
    state = _coverage_state(
        _coverage_split("split", "raw", ("left", "right")),
        _coverage_plain("left_copy", "left", "left_done"),
        _coverage_plain("right_copy", "right", "right_done"),
        merge,
        source_target="raw",
    )
    assert control_coverage_findings(state, PluginCapability.PROMPT_SHIELD) == ()
