"""Stage-1 mirrors for the collector node kind and its scope binding (spec §3/§7 rule 1/rule 8).

NEW FILE — test_state.py is under active maintainer edit; do not add to it.
Construction idiom copied from ``test_state_bound_regions.py`` (file-local
small builders, never imported from test_state.py).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from elspeth.config_loading import load_settings_from_yaml_string
from elspeth.contracts.enums import NodeType as RuntimeNodeType
from elspeth.web.composer import yaml_generator
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.state import (
    CompositionState,
    NodeSpec,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
    ValidationEntry,
)
from elspeth.web.composer.tools.generation import explain_validation_code
from elspeth.web.composer.yaml_generator import PipelineLoweringError, generate_yaml
from elspeth.web.composer.yaml_importer import (
    RuntimeYamlImportError,
    composition_state_from_runtime_yaml,
)
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution.schemas import ValidationResult
from elspeth.web.execution.validation import validate_pipeline_for_trained_operator
from tests.unit.web.composer.test_fork_relay_real_config import _gate
from tests.unit.web.composer.test_set_pipeline_candidate import _linear_args
from tests.unit.web.composer.test_state_bound_regions import _coalesce, _fork_gate, _row_union
from tests.unit.web.composer.test_tools import _empty_state, execute_tool


def _unscoped_expansion_args(tmp_path: Path) -> dict[str, Any]:
    args = _linear_args(tmp_path)
    source_path = Path(args["source"]["options"]["path"])
    source_path.parent.mkdir(parents=True)
    source_path.write_text("content\nhello\n", encoding="utf-8")
    args["source"]["options"]["schema"] = {"mode": "flexible", "fields": ["content: str"]}
    args["edges"] = []
    args["nodes"] = [
        _gate("split_rows", "rows", ["expand_arm", "control_arm"]),
        {
            "id": "explode",
            "node_type": "transform",
            "plugin": "line_explode",
            "input": "expand_arm",
            "on_success": "lines",
            "on_error": "discard",
            "options": {"source_field": "content", "schema": {"mode": "observed"}},
        },
        {
            "id": "merge_rows",
            "node_type": "coalesce",
            "input": "lines",
            "branches": {"expand_arm": "lines", "control_arm": "control_arm"},
            "policy": "require_all",
            # Keep schema comparisons from masking the region check at preflight.
            "merge": "nested",
            "on_success": "main",
        },
    ]
    return args


def _scope_runtime_validation(state: CompositionState, tmp_path: Path) -> ValidationResult:
    return validate_pipeline_for_trained_operator(state, SimpleNamespace(data_dir=tmp_path), yaml_generator, session_id="test-session")


def _line_collector(on_success: str) -> dict[str, Any]:
    return {
        "id": "collect_lines",
        "node_type": "collector",
        "plugin": "batch_stats",
        "input": "lines",
        "on_success": on_success,
        "scope_name": "lines_scope",
        "scope_opener": "explode",
        "scope_policy": "require_all",
        "options": {"value_field": "line_index", "schema": {"mode": "observed"}},
    }


def test_scope_is_authored_on_a_collector_node_and_closes_inside_the_fork(tmp_path: Path) -> None:
    args = _unscoped_expansion_args(tmp_path)
    catalog = create_catalog_service()
    state = _empty_state()
    original = execute_tool("set_pipeline", args, state, catalog, data_dir=str(tmp_path))
    assert original.success, original.validation.errors

    scopes = {"lines_scope": {"opener": "explode", "closer": "collect_lines", "policy": "require_all"}}
    with pytest.raises(ToolArgumentError):
        execute_tool("set_pipeline", args | {"scopes": scopes}, original.updated_state, catalog, data_dir=str(tmp_path))

    fork, explode, merge = args["nodes"]
    collector = _line_collector("collected")
    merge = merge | {"input": "collected", "branches": {"expand_arm": "collected", "control_arm": "control_arm"}}
    repaired = execute_tool(
        "set_pipeline", args | {"nodes": [fork, explode, collector, merge]}, original.updated_state, catalog, data_dir=str(tmp_path)
    )
    assert repaired.success, repaired.validation.errors
    result = _scope_runtime_validation(repaired.updated_state, tmp_path)
    assert result.is_valid, result.errors


def _make_source(on_success: str) -> SourceSpec:
    return SourceSpec(plugin="csv", on_success=on_success, options={}, on_validation_failure="discard")


def _make_output(name: str) -> OutputSpec:
    return OutputSpec(name=name, plugin="csv", options={}, on_write_failure="discard")


def _transform(node_id: str, input_name: str, on_success: str, *, on_error: str = "discard", plugin: str = "passthrough") -> NodeSpec:
    return NodeSpec(
        id=node_id,
        node_type="transform",
        plugin=plugin,
        input=input_name,
        on_success=on_success,
        on_error=on_error,
        options={},
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )


def _collector(
    node_id: str = "page_stitcher",
    *,
    input_name: str = "pages",
    on_success: str = "out",
    on_error: str | None = None,
    plugin: str | None = "batch_stats",
    scope_name: str | None = "document_pages",
    scope_opener: str | None = "explode",
    scope_policy: str | None = "require_all",
    **overrides: object,
) -> NodeSpec:
    kwargs: dict[str, object] = {
        "id": node_id,
        "node_type": "collector",
        "plugin": plugin,
        "input": input_name,
        "on_success": on_success,
        "on_error": on_error,
        "options": {},
        "condition": None,
        "routes": None,
        "fork_to": None,
        "branches": None,
        "policy": None,
        "merge": None,
        "scope_name": scope_name,
        "scope_opener": scope_opener,
        "scope_policy": scope_policy,
    }
    kwargs.update(overrides)
    return NodeSpec(**kwargs)  # type: ignore[arg-type]


def _state(*nodes: NodeSpec, outputs: tuple[OutputSpec, ...] = ()) -> CompositionState:
    return CompositionState(
        sources={"source": _make_source("rows")},
        nodes=nodes,
        edges=(),
        outputs=outputs or (_make_output("out"),),
        metadata=PipelineMetadata(),
        version=1,
    )


def _errors_for(state: CompositionState, code: str) -> list[ValidationEntry]:
    return [entry for entry in state.validate().errors if entry.error_code == code]


@pytest.mark.parametrize("kind", ["coalesce", "row_union"])
def test_nested_replication_reports_the_offending_collector(kind: str) -> None:
    from elspeth.web.composer.pipeline_planner import _allowlisted_candidate_feedback
    from elspeth.web.composer.tools import ToolResult

    closer = _coalesce if kind == "coalesce" else _row_union
    state = _state(
        _fork_gate("split", "rows", ("left", "right")),
        _transform("explode", "left", "pages", plugin="json_explode"),
        _collector(plugin="batch_replicate", on_success="copies", options={"schema": {"mode": "observed"}, "copies_field": "copies"}),
        closer("join_rows", branches={"left": "copies", "right": "right"}, on_success="out"),
    )
    validation = state.validate()
    [entry] = [error for error in validation.errors if error.error_code == "collector_nested_output_invalid"]
    assert "page_stitcher" in entry.message
    assert "Move replication after the merge" in entry.message
    result = ToolResult(success=False, updated_state=state, validation=validation, affected_nodes=())
    feedback = _allowlisted_candidate_feedback(result)
    [repair] = [error for error in feedback["validation"]["errors"] if error["error_code"] == entry.error_code]
    assert "exactly one row per enclosing member" in repair["explanation"]
    assert "Move replication after the merge" in repair["suggested_fix"]
    assert repair["component"] == "node:page_stitcher"
    assert "message" not in repair
    assert entry.message not in repr(feedback)

    top_level = _state(
        _transform("explode", "rows", "pages", plugin="json_explode"),
        _collector(plugin="batch_replicate", options={"schema": {"mode": "observed"}, "copies_field": "copies"}),
    )
    assert not _errors_for(top_level, "collector_config_invalid")
    assert not _errors_for(top_level, "collector_nested_output_invalid")


@pytest.mark.parametrize("grouped", [False, True])
def test_collector_inside_scope_uses_configured_summary_shape(grouped: bool) -> None:
    options: dict[str, Any] = {"schema": {"mode": "observed"}, "value_field": "score"}
    if grouped:
        options["group_by"] = "category"
    state = _state(
        _transform("documents", "rows", "docs", plugin="json_explode"),
        _transform("explode", "docs", "pages", plugin="json_explode"),
        _collector(on_success="summaries", options=options),
        _collector("outer", input_name="summaries", scope_opener="documents", scope_name="all_documents"),
    )
    errors = _errors_for(state, "collector_nested_output_invalid")
    assert [error.component for error in errors] == (["node:page_stitcher"] if grouped else [])


_COLLECTOR_FAMILY_CODES = (
    "collector_missing_scope",
    "collector_scope_policy_invalid",
    "scope_opener_unknown",
    "scope_opener_not_multi_row",
    "collector_has_trigger_invalid",
    "collector_has_on_error_invalid",
    "collector_missing_plugin",
    "collector_plugin_not_batch_aware",
    "collector_config_invalid",
    "collector_nested_output_invalid",
    "collector_on_success_dangling",
    "scope_name_duplicate",
    "scope_opener_duplicate",
    "scope_name_invalid",
    "node_scope_fields_unsupported",
)


class TestCollectorIntrinsics:
    def test_bound_collector_raises_no_collector_family_code(self) -> None:
        state = _state(_transform("explode", "rows", "pages", plugin="json_explode"), _collector())
        errors = state.validate().errors
        fired = sorted({entry.error_code for entry in errors if entry.error_code in _COLLECTOR_FAMILY_CODES})
        assert fired == [], [entry.message for entry in errors if entry.error_code in fired]

    def test_scope_on_group_failure_is_no_longer_a_node_field(self) -> None:
        # Deleted (ADR-042): group-failure handling is structural. NodeSpec
        # refuses the former field so a stale caller fails loudly.
        with pytest.raises(TypeError):
            _collector(scope_on_group_failure="quarantine")

    def test_scope_policy_is_never_defaulted(self) -> None:
        # ScopeSettings.policy is REQUIRED with no default (spec §3): Stage 1
        # must not invent one — absence is a rejection, not a normalisation.
        node = _collector(scope_policy=None)
        assert node.scope_policy is None
        state = _state(_transform("explode", "rows", "pages"), node)
        [entry] = _errors_for(state, "collector_missing_scope")
        assert "scope_policy" in entry.message

    @pytest.mark.parametrize(
        ("kwargs", "missing_field"),
        [
            pytest.param({"scope_name": None}, "scope_name", id="scope_name_absent"),
            pytest.param({"scope_opener": None}, "scope_opener", id="scope_opener_absent"),
            pytest.param({"scope_policy": None}, "scope_policy", id="scope_policy_absent"),
            pytest.param({"scope_name": "  "}, "scope_name", id="scope_name_blank"),
        ],
    )
    def test_incomplete_scope_binding_is_rejected(self, kwargs: dict[str, str | None], missing_field: str) -> None:
        state = _state(_transform("explode", "rows", "pages"), _collector(**kwargs))
        [entry] = _errors_for(state, "collector_missing_scope")
        assert missing_field in entry.message

    def test_scope_policy_outside_vocabulary_is_rejected(self) -> None:
        state = _state(_transform("explode", "rows", "pages"), _collector(scope_policy="quorum"))
        [entry] = _errors_for(state, "collector_scope_policy_invalid")
        assert "require_all" in entry.message and "best_effort" in entry.message

    def test_scope_opener_must_name_a_transform_node(self) -> None:
        state = _state(_collector(scope_opener="missing_step"))
        [entry] = _errors_for(state, "scope_opener_unknown")
        assert "missing_step" in entry.message

    def test_scope_opener_naming_a_non_transform_is_rejected(self) -> None:
        other = _collector("other_closer", scope_name="other_scope", scope_opener="explode", input_name="pages2", on_success="out")
        state = _state(
            _transform("explode", "rows", "pages"),
            _collector(scope_opener="other_closer"),
            other,
        )
        assert _errors_for(state, "scope_opener_unknown")

    def test_scope_opener_must_be_a_multi_row_transform(self) -> None:
        """elspeth-9783949ed4: the message always claimed creates_tokens=True and
        the code checked only existence + node_type. A passthrough opener
        builds a bound region no token can enter and dies at runtime with an
        internal error naming a phantom sink; now it is an authoring error,
        derived from the plugin registry's creates_tokens the same way the
        is_batch_aware mirror is."""
        state = _state(_transform("explode", "rows", "pages", plugin="passthrough"), _collector())
        [entry] = _errors_for(state, "scope_opener_not_multi_row")
        assert "passthrough" in entry.message and "creates_tokens=False" in entry.message
        assert entry.severity == "high"
        assert explain_validation_code("scope_opener_not_multi_row") is not None

    def test_an_expanding_opener_is_accepted(self) -> None:
        state = _state(_transform("explode", "rows", "pages", plugin="json_explode"), _collector())
        assert _errors_for(state, "scope_opener_not_multi_row") == []
        assert _errors_for(state, "scope_opener_unknown") == []

    def test_an_unknown_opener_plugin_is_left_to_the_availability_checks(self) -> None:
        """An opener naming a plugin the registry does not know is not a
        multi-row finding — the plugin-availability rule owns it."""
        state = _state(_transform("explode", "rows", "pages", plugin="no_such_plugin"), _collector())
        assert _errors_for(state, "scope_opener_not_multi_row") == []

    def test_timeout_rejection_names_every_kind_that_accepts_the_field(self) -> None:
        """elspeth-1768ad240c drift 2: the membership tuple had three kinds and
        the message named two. The message now derives from the accepting
        set; queue is excluded at the rule for its own reason (it refuses the
        field through queue_node_contract_error)."""
        from dataclasses import replace

        from elspeth.web.composer.state import _TIMEOUT_ACCEPTING_NODE_TYPES

        timed = replace(_transform("explode", "rows", "pages", plugin="json_explode"), timeout_seconds=5.0)
        [entry] = _errors_for(_state(timed, _collector()), "node_timeout_unsupported")
        for kind in _TIMEOUT_ACCEPTING_NODE_TYPES:
            assert kind in entry.message, kind
        assert "queue" not in entry.message

    def test_trigger_is_rejected(self) -> None:
        state = _state(_transform("explode", "rows", "pages"), _collector(trigger={"count": 5}))
        [entry] = _errors_for(state, "collector_has_trigger_invalid")
        assert "end_of_group" in entry.message

    def test_on_error_is_rejected_because_group_failure_is_structural(self) -> None:
        state = _state(_transform("explode", "rows", "pages"), _collector(on_error="discard"))
        [entry] = _errors_for(state, "collector_has_on_error_invalid")
        assert "whole-group" in entry.message
        assert "Remove on_error" in entry.message

    def test_missing_plugin_is_rejected(self) -> None:
        state = _state(_transform("explode", "rows", "pages"), _collector(plugin=None))
        assert _errors_for(state, "collector_missing_plugin")

    def test_row_level_plugin_is_rejected(self) -> None:
        state = _state(_transform("explode", "rows", "pages"), _collector(plugin="field_mapper"))
        [entry] = _errors_for(state, "collector_plugin_not_batch_aware")
        assert "is_batch_aware=False" in entry.message

    def test_unknown_plugin_is_not_this_rules_business(self) -> None:
        state = _state(_transform("explode", "rows", "pages"), _collector(plugin="not_a_registered_plugin"))
        assert not _errors_for(state, "collector_plugin_not_batch_aware")

    def test_foreign_fields_are_rejected(self) -> None:
        state = _state(_transform("explode", "rows", "pages"), _collector(condition="True"))
        [entry] = _errors_for(state, "collector_config_invalid")
        assert "condition" in entry.message
        guidance = explain_validation_code("collector_config_invalid")
        assert guidance is not None and "fields outside its shape" in guidance[0]

    def test_timeout_seconds_is_owned_by_the_shared_check(self) -> None:
        state = _state(_transform("explode", "rows", "pages"), _collector(timeout_seconds=5.0))
        assert _errors_for(state, "node_timeout_unsupported")
        assert not _errors_for(state, "collector_config_invalid")

    def test_dangling_on_success_is_rejected(self) -> None:
        state = _state(_transform("explode", "rows", "pages"), _collector(on_success="nowhere"))
        [entry] = _errors_for(state, "collector_on_success_dangling")
        assert "nowhere" in entry.message

    def test_on_success_to_a_downstream_connection_is_accepted(self) -> None:
        state = _state(
            _transform("explode", "rows", "pages"),
            _collector(on_success="assembled"),
            _transform("finisher", "assembled", "out"),
        )
        assert not _errors_for(state, "collector_on_success_dangling")

    def test_reserved_scope_name_is_rejected(self) -> None:
        state = _state(_transform("explode", "rows", "pages"), _collector(scope_name="continue"))
        [entry] = _errors_for(state, "scope_name_invalid")
        assert "reserved" in entry.message

    def test_scope_fields_on_a_transform_are_rejected(self) -> None:
        bad = NodeSpec(
            id="step",
            node_type="transform",
            plugin="passthrough",
            input="rows",
            on_success="out",
            on_error="discard",
            options={},
            condition=None,
            routes=None,
            fork_to=None,
            branches=None,
            policy=None,
            merge=None,
            scope_name="document_pages",
        )
        state = _state(bad)
        [entry] = _errors_for(state, "node_scope_fields_unsupported")
        assert "scope_name" in entry.message

    def test_scope_fields_on_a_queue_are_rejected_by_the_queue_contract(self) -> None:
        queue = NodeSpec(
            id="buffer",
            node_type="queue",
            plugin=None,
            input="buffer",
            on_success=None,
            on_error=None,
            options={},
            condition=None,
            routes=None,
            fork_to=None,
            branches=None,
            policy=None,
            merge=None,
            scope_name="document_pages",
        )
        state = _state(queue)
        [entry] = _errors_for(state, "queue_config_invalid")
        assert "scope_name" in entry.message
        assert not _errors_for(state, "node_scope_fields_unsupported")


class TestCollectorScopeTopology:
    def test_duplicate_scope_name_is_rejected(self) -> None:
        state = _state(
            _transform("explode", "rows", "pages"),
            _transform("explode2", "rows", "pages2"),
            _collector(),
            _collector("other_closer", input_name="pages2", scope_opener="explode2"),
        )
        [entry] = _errors_for(state, "scope_name_duplicate")
        assert "document_pages" in entry.message

    def test_duplicate_scope_opener_is_rejected(self) -> None:
        state = _state(
            _transform("explode", "rows", "pages"),
            _collector(),
            _collector("other_closer", input_name="pages", scope_name="other_scope"),
        )
        [entry] = _errors_for(state, "scope_opener_duplicate")
        assert "one scope per" in entry.message

    def test_two_transform_on_errors_naming_the_collector_do_not_collide_as_producers(self) -> None:
        # Rule-9 mechanism pin, collector analogue of the Task-11 coalesce
        # test in test_state_bound_regions.py: a closer-shaped on_error is a
        # DIVERT edge into an EXISTING node, not a claim to PRODUCE a
        # connection under the closer's name. Before the carve-out included
        # collectors, TWO in-scope claimants produced a false-positive
        # duplicate_connection_producer ("node 't1' on_error and node 't2'
        # on_error") on a shape the committed builder ACCEPTS with two DIVERT
        # edges — the banned composer-red/runtime-green drift.
        state = _state(
            _transform("explode", "rows", "pages"),
            _transform("t1", "pages", "mid", on_error="page_stitcher"),
            _transform("t2", "mid", "pages_done", on_error="page_stitcher"),
            _collector(input_name="pages_done"),
        )
        summary = state.validate()
        codes = {entry.error_code for entry in summary.errors}
        assert "duplicate_connection_producer" not in codes, summary.errors
        assert "transform_on_error_unknown_sink" not in codes, summary.errors

    def test_transform_on_error_may_name_a_collector_closer(self) -> None:
        # Spec §7 rule 9 relax now covers collector closers: the builder's
        # closer_name_to_node holds all three closer kinds.
        inner = NodeSpec(
            id="page_step",
            node_type="transform",
            plugin="passthrough",
            input="pages",
            on_success="staged",
            on_error="page_stitcher",
            options={},
            condition=None,
            routes=None,
            fork_to=None,
            branches=None,
            policy=None,
            merge=None,
        )
        state = _state(
            _transform("explode", "rows", "pages"),
            inner,
            _collector(input_name="staged"),
        )
        assert not _errors_for(state, "transform_on_error_unknown_sink")

    def test_collector_id_collision_message_names_collectors(self) -> None:
        state = _state(
            _transform("explode", "rows", "pages"),
            _collector("out"),  # collides with the sink name
        )
        [entry] = _errors_for(state, "node_id_collides_with_source_or_sink")
        assert RuntimeNodeType.COLLECTOR.value in entry.message  # the rule derives from the enum, so the pin does too

    def test_collection_cap_counts_collectors(self) -> None:
        crowd = tuple(_collector(f"stitch_{index:03d}", scope_name=f"scope_{index:03d}", scope_opener="explode") for index in range(101))
        state = _state(_transform("explode", "rows", "pages"), *crowd)
        assert any("collectors" in entry.message for entry in _errors_for(state, "pipeline_collection_cap_exceeded"))


_ROUND_TRIP_YAML = """
sources:
  main:
    plugin: csv
    on_success: rows
    options:
      on_validation_failure: discard
      path: in.csv
      schema:
        mode: observed
transforms:
  - name: explode
    plugin: json_explode
    input: rows
    on_success: pages
    on_error: discard
    options:
      field: items
      schema:
        mode: observed
collectors:
  - name: page_stitcher
    plugin: batch_stats
    input: pages
    on_success: out
    options:
      schema:
        mode: observed
scopes:
  - name: document_pages
    opener: explode
    closer: page_stitcher
    policy: require_all
sinks:
  out:
    plugin: json
    options:
      path: out.json
    on_write_failure: discard
"""


class TestImporterAndGenerator:
    def test_import_folds_scopes_onto_collector_nodes(self) -> None:
        state = composition_state_from_runtime_yaml(_ROUND_TRIP_YAML)
        [collector] = [node for node in state.nodes if node.node_type == "collector"]
        assert collector.id == "page_stitcher"
        assert collector.plugin == "batch_stats"
        assert collector.input == "pages"
        assert collector.on_success == "out"
        assert collector.on_error is None
        assert collector.scope_name == "document_pages"
        assert collector.scope_opener == "explode"
        assert collector.scope_policy == "require_all"

    def test_import_rejects_scope_with_unknown_closer(self) -> None:
        yaml_text = _ROUND_TRIP_YAML.replace("closer: page_stitcher", "closer: nobody")
        with pytest.raises(RuntimeYamlImportError, match="collectors: entry"):
            composition_state_from_runtime_yaml(yaml_text)

    def test_import_rejects_second_scope_on_one_closer(self) -> None:
        yaml_text = _ROUND_TRIP_YAML.replace(
            "sinks:",
            "  - name: second_scope\n    opener: explode\n    closer: page_stitcher\n    policy: require_all\nsinks:",
        )
        with pytest.raises(RuntimeYamlImportError, match="one scope per closer"):
            composition_state_from_runtime_yaml(yaml_text)

    def test_import_rejects_unknown_collector_field(self) -> None:
        yaml_text = _ROUND_TRIP_YAML.replace("    input: pages\n", "    input: pages\n    trigger: {}\n")
        with pytest.raises(RuntimeYamlImportError, match="unknown or inapplicable"):
            composition_state_from_runtime_yaml(yaml_text)

    def test_import_rejects_collector_on_error_as_inapplicable(self) -> None:
        yaml_text = _ROUND_TRIP_YAML.replace("    on_success: out\n", "    on_success: out\n    on_error: discard\n")
        with pytest.raises(RuntimeYamlImportError, match=r"page_stitcher.*whole-group.*Remove on_error"):
            composition_state_from_runtime_yaml(yaml_text)

    def test_full_round_trip_preserves_collectors_and_scopes(self) -> None:
        original = load_settings_from_yaml_string(_ROUND_TRIP_YAML)
        state = composition_state_from_runtime_yaml(_ROUND_TRIP_YAML)
        regenerated = generate_yaml(state)
        result = load_settings_from_yaml_string(regenerated)
        assert result.collectors == original.collectors
        assert result.scopes == original.scopes

    def test_generator_refuses_to_lower_a_collector_without_scope_policy(self) -> None:
        state = _state(_transform("explode", "rows", "pages"), _collector(scope_policy=None))
        with pytest.raises(PipelineLoweringError, match="scope_policy"):
            generate_yaml(state)

    def test_generator_refuses_to_lower_a_pluginless_collector(self) -> None:
        state = _state(_transform("explode", "rows", "pages"), _collector(plugin=None))
        with pytest.raises(PipelineLoweringError, match="plugin"):
            generate_yaml(state)

    def test_generator_refuses_to_silently_drop_collector_on_error(self) -> None:
        state = _state(_transform("explode", "rows", "pages"), _collector(on_error="discard"))
        with pytest.raises(PipelineLoweringError, match="does not accept on_error"):
            generate_yaml(state)
