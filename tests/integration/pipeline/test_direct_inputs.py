"""Only unconditional reads of impossible input fields fail at build time."""

import pytest

from elspeth.core.dag.models import EdgeContractError
from tests.integration.pipeline._schema_checks import OBS, judge, schema, sink, source, transform


def _batch_pipeline(tmp_path, plugin, fields, **options):
    return {
        "sources": {"src": source(tmp_path, fields)},
        "aggregations": [dict(transform(plugin, **options), trigger={"count": 2}, output_mode="transform")],
        "sinks": {"main": sink(tmp_path, "main")},
    }


@pytest.mark.parametrize(
    "plugin,options",
    [
        ("batch_stats", {"value_field": "measurement"}),
        ("batch_distribution_profile", {"value_field": "measurement"}),
        ("batch_drift_compare", {"value_field": "measurement", "cohort_field": "arm"}),
        ("batch_effect_size", {"score_field": "measurement", "variant_field": "arm"}),
        ("batch_experiment_compare", {"score_field": "measurement", "variant_field": "arm"}),
        ("batch_outlier_annotator", {"value_field": "measurement"}),
        ("batch_paired_preference", {"score_field": "measurement", "pair_field": "pair_id", "variant_field": "arm"}),
        ("batch_rank", {"value_field": "measurement"}),
        ("batch_threshold_summary", {"value_field": "measurement", "thresholds": [{"name": "positive", "operator": ">=", "value": 0.0}]}),
    ],
)
@pytest.mark.parametrize("kind", ["str", "bool", "int", "float", "any", "observed", "optional", "nullable", "absent"])
def test_numeric_declaration(tmp_path, plugin, options, kind):
    extras = ["arm: str", "pair_id: str"]
    if kind == "observed":
        fields = OBS
    elif kind == "absent":
        fields = schema(*extras)
    elif kind == "nullable":
        fields = schema(*extras, {"name": "measurement", "field_type": "str", "required": True, "nullable": True})
    else:
        fields = schema(*extras, "measurement: str?" if kind == "optional" else f"measurement: {kind}")
    data = _batch_pipeline(tmp_path, plugin, fields, **options)
    if kind in ("str", "bool"):
        code = "batch_value_field_not_numeric" if plugin == "batch_distribution_profile" else "edge_field_type_incompatible"
        error = judge(data, code, component="aggregation")
        assert isinstance(error, EdgeContractError)
        assert error.compatibility_result.type_mismatches == (("measurement", "int or float", kind),)
    elif kind == "absent" and plugin != "batch_rank":
        error = judge(data, "schema_contract_violation", component="aggregation")
        assert isinstance(error, EdgeContractError)
        assert error.compatibility_result.missing_fields == ("measurement",)
    else:
        judge(data)


@pytest.mark.parametrize("kind", ["str", "int", "bool"])
def test_categorical_drift_accepts_category_values(tmp_path, kind):
    fields = schema("arm: str", f"measurement: {kind}")
    judge(_batch_pipeline(tmp_path, "batch_drift_compare", fields, cohort_field="arm", value_field="measurement", value_type="categorical"))


@pytest.mark.parametrize(
    "field,code",
    [("line: str", None), ("line: int", "transform_string_input_field_type_incompatible"), ("other: str", "schema_contract_violation")],
)
def test_batch_string_declaration(tmp_path, field, code):
    judge(_batch_pipeline(tmp_path, "report_assemble", schema(field), text_field="line"), code, component="aggregation")


def test_only_processing_nodes_declare_numeric_inputs():
    from elspeth.contracts.enums import NodeType
    from elspeth.contracts.types import NodeID
    from elspeth.core.dag.models import GraphValidationError, NodeInfo

    with pytest.raises(GraphValidationError) as refusal:
        NodeInfo(NodeID("main"), NodeType.SINK, "json", declared_numeric_input_fields=frozenset({"measurement"}))
    assert refusal.value.component_id == "main"
    assert refusal.value.component_type == "sink"


@pytest.mark.parametrize("kind", ["str", "int", "absent"])
def test_new_numeric_reader_needs_only_its_declaration(tmp_path, kind):
    from elspeth.cli_helpers import instantiate_plugins_from_config
    from elspeth.config_loading import load_settings_from_yaml_string
    from elspeth.contracts import Determinism
    from elspeth.core.config import TransformSettings
    from elspeth.core.dag import ExecutionGraph
    from elspeth.core.dag.wiring import WiredTransform
    from elspeth.plugins.transforms.passthrough import PassThrough
    from tests.integration.pipeline.test_composer_runtime_agreement_fan_in_walk import _dump

    class NumericReader(PassThrough):
        name = "sample_numeric_reader"
        determinism = Determinism.DETERMINISTIC
        declared_numeric_input_fields = frozenset({"measurement"})

    fields = schema("id: str") if kind == "absent" else schema(f"measurement: {kind}")
    data = {
        "sources": {"src": source(tmp_path, fields)},
        "transforms": [transform("passthrough")],
        "sinks": {"main": sink(tmp_path, "main")},
    }
    settings = load_settings_from_yaml_string(_dump(data))
    bundle = instantiate_plugins_from_config(settings, preflight_mode=True)
    wiring = TransformSettings(**transform(NumericReader.name))
    reader = NumericReader(dict(wiring.options))
    reader.on_success = wiring.on_success
    reader.on_error = wiring.on_error

    def build():
        return ExecutionGraph.from_plugin_instances(
            sources=bundle.sources,
            source_settings_map=bundle.source_settings_map,
            sinks=bundle.sinks,
            transforms=[WiredTransform(plugin=reader, settings=wiring)],
        )

    if kind == "str":
        with pytest.raises(EdgeContractError) as refusal:
            build()
        assert refusal.value.compatibility_result.type_mismatches == (("measurement", "int or float", "str"),)
    else:
        graph = build()
        node = graph.get_node_info(graph.get_transform_name_id_map()["a"])
        assert node.declared_numeric_input_fields == {"measurement"}
        assert node.declared_input_fields == frozenset()


@pytest.mark.parametrize(
    "plugin,bad",
    [
        (p, b)
        for p in ("truncate", "value_transform", "gate", "batch_stats", "field_mapper", "type_coerce", "json_explode")
        for b in (True, False)
    ],
)
def test_step_inputs(tmp_path, plugin, bad):
    fields = schema("name: str", "score: int")
    key = "zip" if bad else "name"
    data = {"sources": {"src": source(tmp_path, fields)}, "sinks": {"main": sink(tmp_path, "main")}}
    if plugin == "gate":
        data["gates"] = [
            {
                "name": "g",
                "input": "rows",
                "condition": f"row['{key}']=='a'",
                "routes": {"true": "main", "false": "discard"},
                "on_error": "discard",
            }
        ]
    elif plugin == "batch_stats":
        fields["mode"] = "flexible"
        key = "name" if bad else "score"
        data["aggregations"] = [dict(transform(plugin, value_field=key), trigger={"count": 2}, output_mode="transform")]
    else:
        opts = {
            "truncate": {"fields": {key: 5}},
            "value_transform": {"operations": [{"target": "x", "expression": f"row['{key}']"}]},
            "type_coerce": {"conversions": [{"field": key, "to": "int"}]},
            "field_mapper": {"mapping": {key: key}},
            "json_explode": {"array_field": key, "output_field": "item"},
        }
        if plugin == "json_explode" and not bad:
            data["sources"]["src"] = {
                "plugin": "json",
                "on_success": "rows",
                "options": {
                    "path": str(tmp_path / "in.jsonl"),
                    "format": "jsonl",
                    "on_validation_failure": "discard",
                    "schema": schema("name: any"),
                },
            }
        data["transforms"] = [transform(plugin, **opts[plugin])]
    code = "edge_field_type_incompatible" if plugin == "batch_stats" else "schema_contract_violation"
    kind = {"gate": "gate", "batch_stats": "aggregation"}.get(plugin, "transform")
    error = judge(data, code if bad else None, component=kind)
    if bad and plugin in {"truncate", "value_transform", "gate", "batch_stats"}:
        assert isinstance(error, EdgeContractError)
        facts = error.compatibility_result
        assert {key} == set(facts.missing_fields) | {name for name, _, _ in facts.type_mismatches}


@pytest.mark.parametrize(
    "expr",
    [
        "row.get('zip')",
        "row['score'] and row['zip']",
        "row['score'] < 0 < row['zip']",
        "row['score'] + 1",
        "row['Score'] + 1",
        "row['zip'] if row['score'] > 0 else 1",
    ],
)
def test_optional_or_prior(tmp_path, expr):
    options = [{"target": "x", "expression": expr}, {"target": "y", "expression": "row['x']"}]
    judge(
        {
            "sources": {"src": source(tmp_path, schema("name: str", "score: int"))},
            "sinks": {"main": sink(tmp_path, "main")},
            "transforms": [transform("value_transform", operations=options)],
        }
    )


@pytest.mark.parametrize("case", ["absent", "unknown", "nullable", "wrong"])
def test_stats_boundaries(tmp_path, case):
    fields = {"absent": schema("id: str"), "unknown": OBS, "nullable": schema("qty: int?"), "wrong": schema("qty: bool")}[case]
    data = {
        "sources": {"src": source(tmp_path, fields)},
        "sinks": {"main": sink(tmp_path, "main")},
        "aggregations": [dict(transform("batch_stats", value_field="qty"), trigger={"count": 2}, output_mode="transform")],
    }
    code = {"absent": "schema_contract_violation", "wrong": "edge_field_type_incompatible"}.get(case)
    error = judge(data, code, component="aggregation")
    if code:
        assert isinstance(error, EdgeContractError)
        facts = error.compatibility_result
        assert {"qty"} == set(facts.missing_fields) | {name for name, _, _ in facts.type_mismatches}


@pytest.mark.parametrize("group", ["name", "zip"])
def test_stats_grouping_field(tmp_path, group):
    stats = transform("batch_stats", value_field="score", group_by=group)
    data = {
        "sources": {"src": source(tmp_path, schema("score: int", "name: str"))},
        "sinks": {"main": sink(tmp_path, "main")},
        "aggregations": [dict(stats, trigger={"count": 2}, output_mode="transform")],
    }
    error = judge(data, "schema_contract_violation" if group == "zip" else None, component="aggregation")
    if group == "zip":
        assert isinstance(error, EdgeContractError)
        assert error.compatibility_result.missing_fields == ("zip",)


@pytest.mark.parametrize("expr,bad", [("row['score'] + row['zip']", True), ("row['zip'] if row['score'] else row['score']", False)])
def test_expression_read_position(tmp_path, expr, bad):
    data = {
        "sources": {"src": source(tmp_path, schema("score: int"))},
        "transforms": [transform("value_transform", operations=[{"target": "total", "expression": expr}])],
        "sinks": {"main": sink(tmp_path, "main")},
    }
    judge(data, "schema_contract_violation" if bad else None, component="transform")


@pytest.mark.parametrize("fields", [OBS, schema("name: str", mode="flexible"), schema("name: str", "zip: str?")])
@pytest.mark.parametrize("plugin", ["truncate", "value_transform", "gate"])
def test_open_or_optional_name(tmp_path, fields, plugin):
    data = {"sources": {"src": source(tmp_path, fields)}, "sinks": {"main": sink(tmp_path, "main")}}
    if plugin == "gate":
        data["gates"] = [
            {
                "name": "g",
                "condition": "row['zip']=='a'",
                "input": "rows",
                "routes": {"true": "main", "false": "discard"},
                "on_error": "discard",
            }
        ]
    elif plugin == "truncate":
        data["transforms"] = [transform(plugin, fields={"zip": 5})]
    else:
        data["transforms"] = [transform(plugin, operations=[{"target": "x", "expression": "row['zip']"}])]
    judge(data)
