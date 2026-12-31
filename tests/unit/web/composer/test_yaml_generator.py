"""Tests for deterministic YAML generation from CompositionState."""

from __future__ import annotations

import hashlib
from dataclasses import replace

import pytest
import yaml

from elspeth.contracts.errors import PipelineLoweringError
from elspeth.web.composer.state import (
    CompositionState,
    EdgeSpec,
    NodeSpec,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
)
from elspeth.web.composer.yaml_generator import (
    _MARKER_LABELS,
    _PUBLIC_SOURCE_LINKAGE_KEYS,
    _PUBLIC_STORAGE_OPTION_KEYS,
    PUBLIC_EXPORT_REBIND_GUIDANCE,
    PUBLIC_EXPORT_REDACTED_NODE_MARKER_PREFIX,
    PUBLIC_EXPORT_REDACTED_OUTPUT_MARKER_PREFIX,
    PUBLIC_EXPORT_REDACTED_SOURCE_MARKER_PREFIX,
    PUBLIC_EXPORT_REDACTION_HEADER,
    _generate_pipeline_dict,
    generate_pipeline_dict,
    generate_public_composition_dict,
    generate_public_pipeline_dict,
    generate_public_yaml,
    generate_yaml,
    public_export_redaction,
    public_export_redaction_header,
    public_projection_digest,
    uploaded_file_options,
)
from elspeth.web.composer.yaml_importer import composition_state_from_runtime_yaml
from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY, PROMPT_TEMPLATE_PARTS_KEY, SOURCE_AUTHORING_KEY


def _make_linear_pipeline() -> CompositionState:
    """Source -> transform -> sink."""
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="transform_1",
            options={"path": "/data/input.csv", "schema": {"fields": ["name", "age"]}},
            on_validation_failure="quarantine",
        ),
        nodes=(
            NodeSpec(
                id="transform_1",
                node_type="transform",
                plugin="passthrough",
                input="source_out",
                on_success="main_output",
                on_error="discard",
                options={"field": "name"},
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(
            EdgeSpec(id="e1", from_node="source", to_node="transform_1", edge_type="on_success", label=None),
            EdgeSpec(id="e2", from_node="transform_1", to_node="main_output", edge_type="on_success", label=None),
        ),
        outputs=(
            OutputSpec(
                name="main_output",
                plugin="csv",
                options={"path": "/data/output.csv"},
                on_write_failure="quarantine",
            ),
        ),
        metadata=PipelineMetadata(name="Linear Pipeline", description="A simple pipeline"),
        version=5,
    )


def _make_gate_pipeline() -> CompositionState:
    """Source -> gate -> two sinks."""
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="quality_check",
            options={"path": "/data/in.csv"},
            on_validation_failure="discard",
        ),
        nodes=(
            NodeSpec(
                id="quality_check",
                node_type="gate",
                plugin=None,
                input="source_out",
                on_success=None,
                on_error="discard",
                options={},
                condition="row['confidence'] >= 0.85",
                routes={"high": "good_output", "low": "review_output"},
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(
            OutputSpec(name="good_output", plugin="csv", options={"path": "/good.csv"}, on_write_failure="quarantine"),
            OutputSpec(name="review_output", plugin="csv", options={"path": "/review.csv"}, on_write_failure="discard"),
        ),
        metadata=PipelineMetadata(name="Gate Pipeline"),
        version=3,
    )


def _make_aggregation_pipeline() -> CompositionState:
    """Source -> aggregation -> sink."""
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="batch_agg",
            options={"path": "/data/in.csv"},
            on_validation_failure="quarantine",
        ),
        nodes=(
            NodeSpec(
                id="batch_agg",
                node_type="aggregation",
                plugin="batch_counter",
                input="source_out",
                on_success="main_output",
                on_error="discard",
                options={"batch_size": 10},
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
                trigger={"count": 10},
            ),
        ),
        edges=(),
        outputs=(OutputSpec(name="main_output", plugin="csv", options={}, on_write_failure="discard"),),
        metadata=PipelineMetadata(),
        version=1,
    )


def _make_fork_coalesce_pipeline() -> CompositionState:
    """Source -> fork gate -> two paths -> coalesce -> sink."""
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="fork_gate",
            options={},
            on_validation_failure="quarantine",
        ),
        nodes=(
            NodeSpec(
                id="fork_gate",
                node_type="gate",
                plugin=None,
                input="source_out",
                on_success=None,
                on_error="discard",
                options={},
                condition="True",
                routes={"all": "fork"},
                fork_to=("path_a", "path_b"),
                branches=None,
                policy=None,
                merge=None,
            ),
            NodeSpec(
                id="merge_point",
                node_type="coalesce",
                plugin=None,
                input="join",
                on_success="main_output",
                on_error=None,
                options={},
                condition=None,
                routes=None,
                fork_to=None,
                branches=("path_a", "path_b"),
                policy="require_all",
                merge="nested",
            ),
        ),
        edges=(),
        outputs=(OutputSpec(name="main_output", plugin="csv", options={}, on_write_failure="discard"),),
        metadata=PipelineMetadata(),
        version=1,
    )


def _make_row_union_pipeline() -> CompositionState:
    """Source -> fork gate -> two ordered row unions -> sink."""
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="fork_in",
            options={"schema": {"mode": "observed"}},
            on_validation_failure="discard",
        ),
        nodes=(
            NodeSpec(
                id="fork_gate",
                node_type="gate",
                plugin=None,
                input="fork_in",
                on_success=None,
                on_error="discard",
                options={},
                condition="True",
                routes={"true": "fork", "false": "discard"},
                fork_to=("control_branch", "treatment_branch"),
                branches=None,
                policy=None,
                merge=None,
            ),
            NodeSpec(
                id="variants",
                node_type="row_union",
                plugin=None,
                input="control_scored",
                on_success="compared",
                on_error=None,
                options={},
                condition=None,
                routes=None,
                fork_to=None,
                branches={
                    "control_branch": "control_scored",
                    "treatment_branch": "treatment_scored",
                },
                policy=None,
                merge=None,
                timeout_seconds=3.5,
            ),
            NodeSpec(
                id="audit_variants",
                node_type="row_union",
                plugin=None,
                input="audit_control",
                on_success="output",
                on_error=None,
                options={},
                condition=None,
                routes=None,
                fork_to=None,
                branches={
                    "audit_control_branch": "audit_control",
                    "audit_treatment_branch": "audit_treatment",
                },
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(OutputSpec(name="output", plugin="json", options={}, on_write_failure="discard"),),
        metadata=PipelineMetadata(),
        version=1,
    )


def _make_named_sources_pipeline() -> CompositionState:
    return CompositionState(
        source=None,
        sources={
            "customers": SourceSpec(
                plugin="csv",
                on_success="customer_rows",
                options={"path": "/data/customers.csv", "schema": {"mode": "observed"}},
                on_validation_failure="discard",
            ),
            "orders": SourceSpec(
                plugin="json",
                on_success="order_rows",
                options={"path": "/data/orders.json", "schema": {"mode": "observed"}},
                on_validation_failure="bad_orders",
            ),
        },
        nodes=(),
        edges=(),
        outputs=(
            OutputSpec(name="customer_rows", plugin="json", options={"path": "/data/customer_rows.json"}, on_write_failure="discard"),
            OutputSpec(name="order_rows", plugin="json", options={"path": "/data/order_rows.json"}, on_write_failure="discard"),
            OutputSpec(name="bad_orders", plugin="json", options={"path": "/data/bad_orders.json"}, on_write_failure="discard"),
        ),
        metadata=PipelineMetadata(),
        version=1,
    )


def _make_blob_bound_named_sources_pipeline() -> CompositionState:
    state = _make_named_sources_pipeline()
    customers = state.sources["customers"]
    bound_customers = replace(
        customers,
        options={**customers.options, "mode": "bind_source", "blob_ref": "98b1357d-5aab-4fb3-85b4-5ad643912e84"},
    )
    return replace(state, sources={**state.sources, "customers": bound_customers})


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        pytest.param(
            _make_linear_pipeline(),
            b"""sources:
  source:
    plugin: csv
    on_success: transform_1
    options:
      schema:
        fields:
        - name
        - age
      on_validation_failure: quarantine
transforms:
- name: transform_1
  plugin: passthrough
  input: source_out
  on_success: main_output
  on_error: discard
  options:
    field: name
sinks:
  main_output:
    plugin: csv
    on_write_failure: quarantine
""",
            id="single-source",
        ),
        pytest.param(
            _make_blob_bound_named_sources_pipeline(),
            b"""sources:
  customers:
    plugin: csv
    on_success: customer_rows
    options:
      schema:
        mode: observed
      on_validation_failure: discard
  orders:
    plugin: json
    on_success: order_rows
    options:
      schema:
        mode: observed
      on_validation_failure: bad_orders
sinks:
  customer_rows:
    plugin: json
    on_write_failure: discard
  order_rows:
    plugin: json
    on_write_failure: discard
  bad_orders:
    plugin: json
    on_write_failure: discard
""",
            id="named-blob-bound-sources",
        ),
        pytest.param(
            _make_fork_coalesce_pipeline(),
            b"""sources:
  source:
    plugin: csv
    on_success: fork_gate
    options:
      on_validation_failure: quarantine
gates:
- name: fork_gate
  input: source_out
  condition: 'True'
  routes:
    all: fork
  on_error: discard
  fork_to:
  - path_a
  - path_b
coalesce:
- name: merge_point
  branches:
  - path_a
  - path_b
  policy: require_all
  merge: nested
  on_success: main_output
sinks:
  main_output:
    plugin: csv
    on_write_failure: discard
""",
            id="gate-fork-coalesce",
        ),
    ],
)
def test_public_yaml_bytes_and_digest(state: CompositionState, expected: bytes) -> None:
    assert generate_public_yaml(state).encode("utf-8") == expected
    assert public_projection_digest(state) == hashlib.sha256(expected).hexdigest()


class TestGenerateYaml:
    def test_generate_pipeline_dict_matches_generate_yaml_shape(self) -> None:
        state = _make_fork_coalesce_pipeline()

        pipeline_dict = generate_pipeline_dict(state)

        assert pipeline_dict == yaml.safe_load(generate_yaml(state))
        assert set(pipeline_dict) == {"sources", "gates", "coalesce", "sinks"}

    def test_generate_pipeline_dict_strips_web_metadata(self) -> None:
        state = _make_linear_pipeline().with_source(
            SourceSpec(
                plugin="csv",
                on_success="transform_1",
                options={"path": "/data/input.csv", "blob_ref": "web-only"},
                on_validation_failure="quarantine",
            )
        )

        pipeline_dict = generate_pipeline_dict(state)

        # ``with_source(...)`` stores the default named source under the
        # composer key ``"source"``; YAML always emits plural ``sources``.
        assert "blob_ref" not in pipeline_dict["sources"]["source"]["options"]
        assert "blob_ref" not in yaml.safe_load(generate_yaml(state))["sources"]["source"]["options"]

    def test_generate_pipeline_dict_strips_source_authoring_metadata(self) -> None:
        state = _make_linear_pipeline().with_source(
            SourceSpec(
                plugin="csv",
                on_success="transform_1",
                options={
                    "path": "/data/input.csv",
                    "blob_ref": "web-only",
                    SOURCE_AUTHORING_KEY: {
                        "modality": "llm_generated",
                        "content_hash": "abc123",
                        "review_event_id": None,
                        "resolved_kind": None,
                    },
                    "schema": {"mode": "observed"},
                },
                on_validation_failure="quarantine",
            )
        )

        pipeline_dict = generate_pipeline_dict(state)
        yaml_options = yaml.safe_load(generate_yaml(state))["sources"]["source"]["options"]

        assert SOURCE_AUTHORING_KEY not in pipeline_dict["sources"]["source"]["options"]
        assert SOURCE_AUTHORING_KEY not in yaml_options
        assert yaml_options["schema"] == {"mode": "observed"}

    def test_generate_pipeline_dict_strips_interpretation_authoring_metadata_from_transforms(self) -> None:
        state = _make_linear_pipeline().with_node(
            NodeSpec(
                id="transform_1",
                node_type="transform",
                plugin="llm",
                input="source_out",
                on_success="main_output",
                on_error="discard",
                options={
                    "prompt_template": "Rate resolved meaning: {{ row.text }}",
                    PROMPT_TEMPLATE_PARTS_KEY: [{"kind": "text", "text": "ignored"}],
                    INTERPRETATION_REQUIREMENTS_KEY: [],
                    "approved_prompt_artifact_hash": "sha256-rfc8785-v1:abc123",
                },
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            )
        )

        pipeline_dict = generate_pipeline_dict(state)
        options = pipeline_dict["transforms"][0]["options"]

        assert PROMPT_TEMPLATE_PARTS_KEY not in options
        assert INTERPRETATION_REQUIREMENTS_KEY not in options
        assert options["prompt_template"] == "Rate resolved meaning: {{ row.text }}"
        assert options["approved_prompt_artifact_hash"] == "sha256-rfc8785-v1:abc123"

    def test_generate_pipeline_dict_emits_sources_mapping_for_named_sources(self) -> None:
        state = _make_named_sources_pipeline()

        pipeline_dict = generate_pipeline_dict(state)

        assert "source" not in pipeline_dict
        assert pipeline_dict["sources"]["customers"]["plugin"] == "csv"
        assert pipeline_dict["sources"]["customers"]["options"]["on_validation_failure"] == "discard"
        assert pipeline_dict["sources"]["orders"]["options"]["on_validation_failure"] == "bad_orders"
        assert yaml.safe_load(generate_yaml(state)) == pipeline_dict

    def test_pipeline_lowering_backstop_rejects_unknown_node_type_in_a_projection(self) -> None:
        """Even an internally malformed public projection is refused, never dropped."""
        from elspeth.web.composer.yaml_generator import _generate_pipeline_dict, generate_public_composition_dict

        state = _make_linear_pipeline()
        projected = generate_public_composition_dict(state)
        node = projected["nodes"][0]
        node["node_type"] = "bogus"
        with pytest.raises(ValueError, match=f"Unknown node_type 'bogus' for node '{node['id']}'"):
            _generate_pipeline_dict(state, omit_source_paths=True, state_dict=projected)

    def test_linear_pipeline(self) -> None:
        state = _make_linear_pipeline()
        yaml_str = generate_yaml(state)
        parsed = yaml.safe_load(yaml_str)

        # Source
        assert parsed["sources"]["source"]["plugin"] == "csv"
        assert parsed["sources"]["source"]["on_success"] == "transform_1"
        assert parsed["sources"]["source"]["options"]["path"] == "/data/input.csv"
        assert parsed["sources"]["source"]["options"]["on_validation_failure"] == "quarantine"

        # Transform
        assert len(parsed["transforms"]) == 1
        t = parsed["transforms"][0]
        assert t["name"] == "transform_1"
        assert t["plugin"] == "passthrough"
        assert t["input"] == "source_out"
        assert t["on_success"] == "main_output"
        assert t["on_error"] == "discard"
        assert t["options"]["field"] == "name"

        # Sink
        assert "main_output" in parsed["sinks"]
        s = parsed["sinks"]["main_output"]
        assert s["plugin"] == "csv"

    def test_gate_pipeline(self) -> None:
        state = _make_gate_pipeline()
        yaml_str = generate_yaml(state)
        parsed = yaml.safe_load(yaml_str)

        assert "gates" in parsed
        assert len(parsed["gates"]) == 1
        g = parsed["gates"][0]
        assert g["name"] == "quality_check"
        assert g["on_error"] == "discard"
        assert g["condition"] == "row['confidence'] >= 0.85"
        assert g["routes"]["high"] == "good_output"
        assert g["routes"]["low"] == "review_output"

    def test_gate_on_error_round_trips_when_configured(self) -> None:
        state = _make_gate_pipeline()
        gate = state.nodes[0]
        state = replace(
            state,
            nodes=(replace(gate, on_error="gate_errors"),),
            outputs=(
                *state.outputs,
                OutputSpec(name="gate_errors", plugin="csv", options={"path": "/errors.csv"}, on_write_failure="discard"),
            ),
        )

        yaml_str = generate_yaml(state)
        parsed = yaml.safe_load(yaml_str)
        imported = composition_state_from_runtime_yaml(yaml_str)

        assert parsed["gates"][0]["on_error"] == "gate_errors"
        assert imported.nodes[0].on_error == "gate_errors"

    def test_gate_without_on_error_refuses_lowering(self) -> None:
        state = _make_gate_pipeline()
        with pytest.raises(PipelineLoweringError, match=r"Gate 'quality_check' has no on_error.*sink name.*'discard'"):
            generate_yaml(replace(state, nodes=(replace(state.nodes[0], on_error=None),)))

    def test_gate_route_to_discard_is_exported_as_virtual_destination(self) -> None:
        from elspeth.config_loading import load_settings_from_yaml_string

        state = _make_gate_pipeline()
        gate = state.nodes[0]
        state = state.with_node(
            NodeSpec(
                id=gate.id,
                node_type=gate.node_type,
                plugin=gate.plugin,
                input=gate.input,
                on_success=gate.on_success,
                on_error=gate.on_error,
                options=gate.options,
                condition=gate.condition,
                routes={"true": "good_output", "false": "discard"},
                fork_to=gate.fork_to,
                branches=gate.branches,
                policy=gate.policy,
                merge=gate.merge,
            )
        )

        yaml_str = generate_yaml(state)
        parsed = yaml.safe_load(yaml_str)

        assert parsed["gates"][0]["routes"]["false"] == "discard"
        settings = load_settings_from_yaml_string(yaml_str)
        assert settings.gates[0].routes["false"] == "discard"

    def test_aggregation_pipeline(self) -> None:
        state = _make_aggregation_pipeline()
        yaml_str = generate_yaml(state)
        parsed = yaml.safe_load(yaml_str)

        assert "aggregations" in parsed
        assert len(parsed["aggregations"]) == 1
        a = parsed["aggregations"][0]
        assert a["name"] == "batch_agg"
        assert a["plugin"] == "batch_counter"
        assert a["trigger"] == {"count": 10}
        assert a["on_error"] == "discard"
        assert a["options"]["batch_size"] == 10

    def test_fork_coalesce_pipeline(self) -> None:
        state = _make_fork_coalesce_pipeline()
        yaml_str = generate_yaml(state)
        parsed = yaml.safe_load(yaml_str)

        assert "gates" in parsed
        gate = parsed["gates"][0]
        assert gate["fork_to"] == ["path_a", "path_b"]

        assert "coalesce" in parsed
        coal = parsed["coalesce"][0]
        assert coal["branches"] == ["path_a", "path_b"]
        assert coal["policy"] == "require_all"
        assert coal["merge"] == "nested"
        assert coal["on_success"] == "main_output"

    def test_deterministic(self) -> None:
        """Same state produces byte-identical YAML."""
        state = _make_linear_pipeline()
        yaml1 = generate_yaml(state)
        yaml2 = generate_yaml(state)
        assert yaml1 == yaml2

    def test_landscape_key_never_emitted(self) -> None:
        """landscape key is never emitted -- URL comes from WebSettings at execution time (S1 fix)."""
        state = _make_linear_pipeline()
        yaml_str = generate_yaml(state)
        parsed = yaml.safe_load(yaml_str)
        assert "landscape" not in parsed

    def test_blob_ref_stripped_from_source_options(self) -> None:
        """blob_ref is web-specific metadata and should not appear in engine YAML.

        The web composer tracks file provenance via blob_ref in source options,
        but plugin configs use Pydantic extra="forbid" and will reject it.
        The YAML generator must strip these web-only keys before output.
        """
        state = CompositionState(
            source=SourceSpec(
                plugin="text",
                on_success="out",
                options={
                    "path": "/data/input.txt",
                    "blob_ref": "20b944e3-fd46-434f-b9a2-4fb508db30f0",  # Should be stripped
                    "column": "line",
                },
                on_validation_failure="discard",
            ),
            nodes=(),
            edges=(),
            outputs=(OutputSpec(name="out", plugin="csv", options={}, on_write_failure="discard"),),
            metadata=PipelineMetadata(),
            version=1,
        )
        yaml_str = generate_yaml(state)
        parsed = yaml.safe_load(yaml_str)

        # blob_ref must not appear in the YAML
        assert "blob_ref" not in parsed["sources"]["source"]["options"]
        # Other options should still be present
        assert parsed["sources"]["source"]["options"]["path"] == "/data/input.txt"
        assert parsed["sources"]["source"]["options"]["column"] == "line"

    def test_bind_source_mode_stripped_with_blob_ref(self) -> None:
        """A blob-bound source carries a ``mode: bind_source`` marker alongside
        ``blob_ref``; both are web-only and must be stripped from engine YAML.

        ``blob_ref`` is dropped by the _WEB_ONLY_OPTION_KEYS filter; ``mode`` is
        not in that set, so the generator pops it explicitly only when the
        blob-bind marker is present.
        """
        state = CompositionState(
            source=SourceSpec(
                plugin="text",
                on_success="out",
                options={
                    "path": "/data/input.txt",
                    "blob_ref": "20b944e3-fd46-434f-b9a2-4fb508db30f0",
                    "mode": "bind_source",
                    "column": "line",
                },
                on_validation_failure="discard",
            ),
            nodes=(),
            edges=(),
            outputs=(OutputSpec(name="out", plugin="csv", options={}, on_write_failure="discard"),),
            metadata=PipelineMetadata(),
            version=1,
        )
        parsed = yaml.safe_load(generate_yaml(state))

        assert "blob_ref" not in parsed["sources"]["source"]["options"]
        assert "mode" not in parsed["sources"]["source"]["options"]
        assert parsed["sources"]["source"]["options"]["path"] == "/data/input.txt"
        assert parsed["sources"]["source"]["options"]["column"] == "line"

    def test_public_yaml_strips_blob_bound_source_storage_path(self) -> None:
        state = CompositionState(
            source=SourceSpec(
                plugin="text",
                on_success="out",
                options={
                    "path": "/data/blobs/session/20b944e3_input.txt",
                    "blob_ref": "20b944e3-fd46-434f-b9a2-4fb508db30f0",
                    "mode": "bind_source",
                    "column": "line",
                    "schema": {"mode": "observed"},
                },
                on_validation_failure="discard",
            ),
            nodes=(),
            edges=(),
            outputs=(OutputSpec(name="out", plugin="csv", options={}, on_write_failure="discard"),),
            metadata=PipelineMetadata(),
            version=1,
        )

        public_dict = generate_public_pipeline_dict(state)
        public_yaml = generate_public_yaml(state)
        public_options = public_dict["sources"]["source"]["options"]

        assert public_dict == yaml.safe_load(public_yaml)
        assert "path" not in public_options
        assert "blob_ref" not in public_options
        assert "mode" not in public_options
        assert public_options["column"] == "line"
        assert public_options["schema"] == {"mode": "observed"}
        assert "/data/blobs/session/20b944e3_input.txt" not in public_yaml
        assert generate_pipeline_dict(state)["sources"]["source"]["options"]["path"] == "/data/blobs/session/20b944e3_input.txt"

    def test_public_projection_recursively_strips_all_source_custody_data(self) -> None:
        """Public dict/YAML must not depend on blob_ref truthiness.

        A blob binding, an explicit-null binding, and a path-only source all
        cross the same public projection. Nested authoring metadata is removed
        as a unit so its private path/blob facts cannot survive indirectly.
        """
        private_values = {
            "/private/blob-backed.csv",
            "/private/explicit-null.csv",
            "/private/path-only.csv",
            "/private/nested.csv",
            "/private/source-index",
            "/private/vector-index",
            "/private/node-input.csv",
            "/private/output.csv",
            "98b1357d-5aab-4fb3-85b4-5ad643912e84",
            "20b944e3-fd46-434f-b9a2-4fb508db30f0",
            "30b944e3-fd46-434f-b9a2-4fb508db30f0",
        }
        state = CompositionState(
            sources={
                "blob_backed": SourceSpec(
                    plugin="csv",
                    on_success="out",
                    options={
                        "path": "/private/blob-backed.csv",
                        "blob_ref": "98b1357d-5aab-4fb3-85b4-5ad643912e84",
                        "mode": "bind_source",
                        "schema": {"mode": "observed"},
                    },
                    on_validation_failure="discard",
                ),
                "explicit_null": SourceSpec(
                    plugin="csv",
                    on_success="out",
                    options={
                        "path": "/private/explicit-null.csv",
                        "blob_ref": None,
                        "schema": {"mode": "observed"},
                    },
                    on_validation_failure="discard",
                ),
                "path_only": SourceSpec(
                    plugin="csv",
                    on_success="out",
                    options={
                        "file": "/private/path-only.csv",
                        SOURCE_AUTHORING_KEY: {
                            "path": "/private/nested.csv",
                            "blob_ref": "20b944e3-fd46-434f-b9a2-4fb508db30f0",
                        },
                        "custody": {
                            "persist_directory": "/private/source-index",
                            "blob_id": "30b944e3-fd46-434f-b9a2-4fb508db30f0",
                        },
                        "schema": {"mode": "observed"},
                    },
                    on_validation_failure="discard",
                ),
            },
            nodes=(
                NodeSpec(
                    id="pass",
                    node_type="transform",
                    plugin="llm",
                    input="out",
                    on_success="out",
                    on_error="discard",
                    options={
                        "profile": "operator-owned-alias",
                        "prompt_template": "{{ lookup.path }} {{ lookup.file }} {{ lookup.mode }}",
                        "lookup": {
                            "path": "north",
                            "file": "case.txt",
                            "mode": "bind_source",
                            "safe": "kept",
                        },
                        "provider_config": {
                            "persist_directory": "/private/vector-index",
                            "nested": {"path": "/private/node-input.csv"},
                        },
                    },
                    condition=None,
                    routes=None,
                    fork_to=None,
                    branches=None,
                    policy=None,
                    merge=None,
                ),
            ),
            edges=(),
            outputs=(
                OutputSpec(
                    name="out",
                    plugin="csv",
                    options={"path": "/private/output.csv"},
                    on_write_failure="discard",
                ),
            ),
            metadata=PipelineMetadata(),
            version=1,
        )

        public_dict = generate_public_pipeline_dict(state)
        public_yaml = generate_public_yaml(state)
        serialized = yaml.safe_dump(public_dict)

        assert public_dict == yaml.safe_load(public_yaml)
        assert all(value not in serialized for value in private_values)
        assert "blob_ref" not in serialized
        assert "blob_id" not in serialized
        assert SOURCE_AUTHORING_KEY not in serialized
        assert set(public_dict["sources"]) == {"blob_backed", "explicit_null", "path_only"}
        assert all(source["plugin"] == "csv" for source in public_dict["sources"].values())
        assert public_dict["transforms"][0]["options"]["lookup"] == {
            "path": "north",
            "file": "case.txt",
            "mode": "bind_source",
            "safe": "kept",
        }

    def test_public_projection_preserves_semantic_option_keys_ending_in_blob_id(self) -> None:
        """Plugin-owned field names are data, not web blob custody."""
        state = CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="out",
                options={
                    "path": "/private/input.csv",
                    "field_mapping": {"customer_blob_id": "customer_id"},
                    "schema": {"mode": "observed"},
                },
                on_validation_failure="discard",
            ),
            nodes=(),
            edges=(),
            outputs=(OutputSpec(name="out", plugin="csv", options={}, on_write_failure="discard"),),
            metadata=PipelineMetadata(),
            version=1,
        )

        public_options = generate_public_pipeline_dict(state)["sources"]["source"]["options"]

        assert public_options["field_mapping"] == {"customer_blob_id": "customer_id"}

    def test_mode_retained_when_not_bind_source_marker(self) -> None:
        """A plugin-meaningful ``mode`` option (no blob-bind marker) is engine
        config and must survive into the YAML — the strip only fires for the
        blob_ref + ``mode == 'bind_source'`` pair.
        """
        state = CompositionState(
            source=SourceSpec(
                plugin="text",
                on_success="out",
                options={"path": "/data/input.txt", "mode": "observed"},
                on_validation_failure="discard",
            ),
            nodes=(),
            edges=(),
            outputs=(OutputSpec(name="out", plugin="csv", options={}, on_write_failure="discard"),),
            metadata=PipelineMetadata(),
            version=1,
        )
        parsed = yaml.safe_load(generate_yaml(state))

        assert parsed["sources"]["source"]["options"]["mode"] == "observed"

    def test_on_error_emitted_when_set(self) -> None:
        state = CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="t1",
                options={},
                on_validation_failure="quarantine",
            ),
            nodes=(
                NodeSpec(
                    id="t1",
                    node_type="transform",
                    plugin="passthrough",
                    input="in",
                    on_success="out",
                    on_error="error_sink",
                    options={},
                    condition=None,
                    routes=None,
                    fork_to=None,
                    branches=None,
                    policy=None,
                    merge=None,
                ),
            ),
            edges=(),
            outputs=(
                OutputSpec(name="out", plugin="csv", options={}, on_write_failure="discard"),
                OutputSpec(name="error_sink", plugin="csv", options={}, on_write_failure="discard"),
            ),
            metadata=PipelineMetadata(),
            version=1,
        )
        yaml_str = generate_yaml(state)
        parsed = yaml.safe_load(yaml_str)
        assert parsed["transforms"][0]["on_error"] == "error_sink"

    def test_on_error_discard_emitted_for_transform(self) -> None:
        """on_error='discard' must appear in generated YAML, not be omitted."""
        state = CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="t1",
                options={},
                on_validation_failure="quarantine",
            ),
            nodes=(
                NodeSpec(
                    id="t1",
                    node_type="transform",
                    plugin="passthrough",
                    input="in",
                    on_success="out",
                    on_error="discard",
                    options={},
                    condition=None,
                    routes=None,
                    fork_to=None,
                    branches=None,
                    policy=None,
                    merge=None,
                ),
            ),
            edges=(),
            outputs=(OutputSpec(name="out", plugin="csv", options={}, on_write_failure="discard"),),
            metadata=PipelineMetadata(),
            version=1,
        )
        yaml_str = generate_yaml(state)
        parsed = yaml.safe_load(yaml_str)
        assert parsed["transforms"][0]["on_error"] == "discard"

    def test_on_error_discard_emitted_for_aggregation(self) -> None:
        """Aggregation on_error='discard' must appear in generated YAML."""
        state = CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="agg1",
                options={},
                on_validation_failure="quarantine",
            ),
            nodes=(
                NodeSpec(
                    id="agg1",
                    node_type="aggregation",
                    plugin="batch_counter",
                    input="in",
                    on_success="out",
                    on_error="discard",
                    options={"batch_size": 10},
                    condition=None,
                    routes=None,
                    fork_to=None,
                    branches=None,
                    policy=None,
                    merge=None,
                    trigger={"count": 5},
                ),
            ),
            edges=(),
            outputs=(OutputSpec(name="out", plugin="csv", options={}, on_write_failure="discard"),),
            metadata=PipelineMetadata(),
            version=1,
        )
        yaml_str = generate_yaml(state)
        parsed = yaml.safe_load(yaml_str)
        assert parsed["aggregations"][0]["on_error"] == "discard"

    def test_on_error_none_raises_for_transform(self) -> None:
        """on_error=None on a transform is a contract violation — generator must crash.

        The "discard" default belongs at the mutation boundary (upsert_node),
        not at the serialization layer. If on_error is still None here,
        upstream code has a bug.
        """
        state = CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="t1",
                options={},
                on_validation_failure="quarantine",
            ),
            nodes=(
                NodeSpec(
                    id="t1",
                    node_type="transform",
                    plugin="passthrough",
                    input="in",
                    on_success="out",
                    on_error=None,
                    options={},
                    condition=None,
                    routes=None,
                    fork_to=None,
                    branches=None,
                    policy=None,
                    merge=None,
                ),
            ),
            edges=(),
            outputs=(OutputSpec(name="out", plugin="csv", options={}, on_write_failure="discard"),),
            metadata=PipelineMetadata(),
            version=1,
        )
        with pytest.raises(ValueError, match="on_error=None"):
            generate_yaml(state)

    def test_on_error_none_raises_for_aggregation(self) -> None:
        """on_error=None on an aggregation is a contract violation — generator must crash."""
        state = CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="agg1",
                options={},
                on_validation_failure="quarantine",
            ),
            nodes=(
                NodeSpec(
                    id="agg1",
                    node_type="aggregation",
                    plugin="batch_counter",
                    input="in",
                    on_success="out",
                    on_error=None,
                    options={"batch_size": 10},
                    condition=None,
                    routes=None,
                    fork_to=None,
                    branches=None,
                    policy=None,
                    merge=None,
                    trigger={"count": 5},
                ),
            ),
            edges=(),
            outputs=(OutputSpec(name="out", plugin="csv", options={}, on_write_failure="discard"),),
            metadata=PipelineMetadata(),
            version=1,
        )
        with pytest.raises(ValueError, match="on_error=None"):
            generate_yaml(state)

    def test_aggregation_without_trigger_omits_key(self) -> None:
        """Aggregation with trigger=None must not crash yaml_generator."""
        state = CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="agg1",
                options={},
                on_validation_failure="quarantine",
            ),
            nodes=(
                NodeSpec(
                    id="agg1",
                    node_type="aggregation",
                    plugin="batch_counter",
                    input="in",
                    on_success="out",
                    on_error="discard",
                    options={},
                    condition=None,
                    routes=None,
                    fork_to=None,
                    branches=None,
                    policy=None,
                    merge=None,
                    trigger=None,
                ),
            ),
            edges=(),
            outputs=(OutputSpec(name="out", plugin="csv", options={}, on_write_failure="discard"),),
            metadata=PipelineMetadata(),
            version=1,
        )
        yaml_str = generate_yaml(state)
        parsed = yaml.safe_load(yaml_str)
        # trigger absent from YAML — runtime treats this as end-of-source-only.
        assert "trigger" not in parsed["aggregations"][0]

    def test_frozen_state_serializes_without_error(self) -> None:
        """generate_yaml() handles frozen state objects (MappingProxyType, tuple).

        AC #15: No RepresenterError from PyYAML on frozen containers.
        Verifies that generate_yaml() correctly calls state.to_dict()
        before yaml.dump().
        """
        state = _make_linear_pipeline()
        # State has been through freeze_fields() -- options are MappingProxyType
        yaml_str = generate_yaml(state)
        parsed = yaml.safe_load(yaml_str)
        assert parsed["sources"]["source"]["plugin"] == "csv"
        # Nested frozen options must serialize correctly
        assert parsed["sources"]["source"]["options"]["schema"]["fields"] == ["name", "age"]

    def test_empty_state_minimal_yaml(self) -> None:
        """Empty state produces minimal valid YAML (no source, no sinks)."""
        state = CompositionState(
            source=None,
            nodes=(),
            edges=(),
            outputs=(),
            metadata=PipelineMetadata(),
            version=1,
        )
        yaml_str = generate_yaml(state)
        parsed = yaml.safe_load(yaml_str)
        # Empty state should produce an empty YAML doc (no source, no sinks)
        assert parsed is None or parsed == {}


class TestGenerateRowUnionYaml:
    def test_row_unions_emit_exact_runtime_shape_in_declared_order(self) -> None:
        pipeline_dict = generate_pipeline_dict(_make_row_union_pipeline())

        assert pipeline_dict["row_unions"] == [
            {
                "name": "variants",
                "branches": {
                    "control_branch": "control_scored",
                    "treatment_branch": "treatment_scored",
                },
                "on_success": "compared",
                "timeout_seconds": 3.5,
            },
            {
                "name": "audit_variants",
                "branches": {
                    "audit_control_branch": "audit_control",
                    "audit_treatment_branch": "audit_treatment",
                },
                "on_success": "output",
            },
        ]

    def test_row_union_never_emits_synthetic_input_or_inapplicable_fields(self) -> None:
        row_union = generate_pipeline_dict(_make_row_union_pipeline())["row_unions"][0]

        assert set(row_union) == {"name", "branches", "on_success", "timeout_seconds"}
        assert not {"plugin", "options", "input", "policy", "merge"} & row_union.keys()

    def test_row_unions_are_in_canonical_section_order(self) -> None:
        keys = list(generate_pipeline_dict(_make_row_union_pipeline()))

        assert keys.index("sources") < keys.index("gates") < keys.index("row_unions") < keys.index("sinks")

    def test_coalesce_timeout_is_preserved(self) -> None:
        state = _make_fork_coalesce_pipeline()
        coalesce = replace(state.nodes[1], timeout_seconds=6.25)

        generated = generate_pipeline_dict(state.with_node(coalesce))

        assert generated["coalesce"][0]["timeout_seconds"] == 6.25

    def test_generated_row_union_yaml_reimports_to_equivalent_composer_state(self) -> None:
        original = _make_row_union_pipeline()

        reimported = composition_state_from_runtime_yaml(generate_yaml(original))

        assert reimported.to_dict() == original.to_dict()

    def test_imported_row_union_yaml_regenerates_equivalently(self) -> None:
        imported = composition_state_from_runtime_yaml(
            """
row_unions:
  - name: variants
    branches:
      control_branch: control_scored
      treatment_branch: treatment_scored
    on_success: compared
    timeout_seconds: 8.5
"""
        )

        assert yaml.safe_load(generate_yaml(imported))["row_unions"] == [
            {
                "name": "variants",
                "branches": {
                    "control_branch": "control_scored",
                    "treatment_branch": "treatment_scored",
                },
                "on_success": "compared",
                "timeout_seconds": 8.5,
            }
        ]

    def test_generator_fails_closed_when_supported_node_lowering_drifts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.web.composer import yaml_generator

        # The lowering table is the guard's derived-from-CODE operand; a
        # lowering left behind by a removed kind is "obsolete".
        monkeypatch.setattr(
            yaml_generator,
            "_NODE_KIND_LOWERINGS",
            {**yaml_generator._NODE_KIND_LOWERINGS, "future_structural_node": lambda doc, *, state, state_dict: None},
        )

        with pytest.raises(RuntimeError, match=r"obsolete YAML lowering for \['future_structural_node'\]"):
            generate_pipeline_dict(_make_linear_pipeline())

    def test_a_kind_without_a_lowering_block_is_refused_not_silently_dropped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """elspeth-11d8cb0908 direction B: before the registry, adding a kind to
        the hand-written set and forgetting its block left the guard passing
        and the kind silently not lowered. The set is now the table's keys,
        so a kind with no lowering entry cannot claim to be lowered."""
        from elspeth.web.composer import yaml_generator

        without_collector = {kind: fn for kind, fn in yaml_generator._NODE_KIND_LOWERINGS.items() if kind != "collector"}
        monkeypatch.setattr(yaml_generator, "_NODE_KIND_LOWERINGS", without_collector)

        with pytest.raises(RuntimeError, match=r"missing YAML lowering for \['collector'\]"):
            generate_pipeline_dict(_make_linear_pipeline())


def _queue_node(*, description: str | None = None) -> NodeSpec:
    """Canonical structural queue NodeSpec (elspeth-a5b86149d4)."""
    return NodeSpec(
        id="inbound",
        node_type="queue",
        plugin=None,
        input="inbound",
        on_success=None,
        on_error=None,
        options={} if description is None else {"description": description},
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )


def _make_queue_pipeline(*, description: str | None = None) -> CompositionState:
    """Two sources fan into one queue, which feeds a single passthrough sink chain."""
    return CompositionState(
        source=None,
        sources={
            "orders": SourceSpec(
                plugin="csv",
                on_success="inbound",
                options={"schema": {"mode": "observed"}},
                on_validation_failure="discard",
            ),
            "refunds": SourceSpec(
                plugin="csv",
                on_success="inbound",
                options={"schema": {"mode": "observed"}},
                on_validation_failure="discard",
            ),
        },
        nodes=(
            _queue_node(description=description),
            NodeSpec(
                id="normalize",
                node_type="transform",
                plugin="passthrough",
                input="inbound",
                on_success="combined",
                on_error="discard",
                options={"schema": {"mode": "observed"}},
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(OutputSpec(name="combined", plugin="json", options={}, on_write_failure="discard"),),
        metadata=PipelineMetadata(),
        version=1,
    )


class TestGenerateQueueYaml:
    def test_queue_without_description_generates_empty_mapping(self) -> None:
        state = _make_queue_pipeline()
        parsed = yaml.safe_load(generate_yaml(state))

        assert parsed["queues"] == {"inbound": {}}
        assert parsed["queues"]["inbound"] == {}

    def test_queue_description_round_trips(self) -> None:
        state = _make_queue_pipeline(description="Orders and refunds interleave here")
        parsed = yaml.safe_load(generate_yaml(state))

        assert parsed["queues"] == {"inbound": {"description": "Orders and refunds interleave here"}}

    def test_queue_appears_only_under_top_level_queues_never_transforms(self) -> None:
        state = _make_queue_pipeline()
        parsed = yaml.safe_load(generate_yaml(state))

        assert "inbound" in parsed["queues"]
        transform_names = {t["name"] for t in parsed.get("transforms", [])}
        assert "inbound" not in transform_names
        # The queue is not smuggled into any executable node list.
        for section in ("transforms", "gates", "aggregations", "coalesce"):
            entries = parsed.get(section, [])
            assert all(entry.get("name") != "inbound" for entry in entries)

    def test_generate_pipeline_dict_places_queues_after_sources_before_transforms(self) -> None:
        state = _make_queue_pipeline()
        keys = list(generate_pipeline_dict(state))

        assert keys.index("sources") < keys.index("queues") < keys.index("transforms")

    def test_queue_free_snapshot_is_unchanged(self) -> None:
        """A queue-free pipeline emits no top-level ``queues`` key."""
        state = _make_linear_pipeline()
        parsed = yaml.safe_load(generate_yaml(state))

        assert "queues" not in parsed

    def test_generate_pipeline_dict_rejects_malformed_internal_queue(self) -> None:
        """The generator defends the canonical queue shape (single source of
        truth: queue_node_contract_error) rather than emitting a broken queue."""
        state = _make_queue_pipeline()
        broken_queue = replace(state.nodes[0], plugin="passthrough")
        state = state.with_node(broken_queue)

        with pytest.raises(ValueError, match="does not accept field"):
            generate_pipeline_dict(state)

    def test_import_generate_import_preserves_queue_state(self) -> None:
        """Export -> re-import is the queue contract's round-trip guarantee."""
        original = composition_state_from_runtime_yaml(
            """
sources:
  orders:
    plugin: csv
    on_success: inbound
    options:
      on_validation_failure: discard
      schema:
        mode: observed
  refunds:
    plugin: csv
    on_success: inbound
    options:
      on_validation_failure: discard
      schema:
        mode: observed
queues:
  inbound:
    description: interleave point
transforms:
- name: normalize
  plugin: passthrough
  input: inbound
  on_success: combined
  on_error: discard
  options:
    schema:
      mode: observed
sinks:
  combined:
    plugin: json
    options:
      path: outputs/combined.jsonl
    on_write_failure: discard
"""
        )
        reimported = composition_state_from_runtime_yaml(generate_yaml(original))

        original_queue = next(n for n in original.nodes if n.node_type == "queue")
        reimported_queue = next(n for n in reimported.nodes if n.node_type == "queue")
        assert reimported_queue.id == original_queue.id == "inbound"
        assert dict(reimported_queue.options) == {"description": "interleave point"}
        assert dict(reimported_queue.options) == dict(original_queue.options)
        assert [source.on_success for source in reimported.sources.values()] == ["inbound", "inbound"]


class TestConditionalKeyGuards:
    """Conditionally-emitted node keys are read through a guarded accessor.

    ``to_dict()`` emits ``condition``/``routes``/``branches``/``policy``/``merge``
    only when the NodeSpec field is not None, so a Stage-1-invalid state reaching
    the generator used to die on a bare ``KeyError`` naming only the key. The
    accessor raises ``PipelineLoweringError`` naming the node and the field, which
    the ``validate_pipeline`` seam converts into a red verdict the author can act
    on. The message keeps Stage 1's phrasing so the composer repair hints route.
    """

    def test_gate_missing_condition_raises_typed_lowering_error(self) -> None:
        base = _make_gate_pipeline()
        state = replace(base, nodes=(replace(base.nodes[0], condition=None),))

        with pytest.raises(PipelineLoweringError) as exc_info:
            generate_yaml(state)

        assert "quality_check" in str(exc_info.value)
        assert "condition" in str(exc_info.value)

    def test_gate_missing_routes_raises_typed_lowering_error(self) -> None:
        base = _make_gate_pipeline()
        state = replace(base, nodes=(replace(base.nodes[0], routes=None),))

        with pytest.raises(PipelineLoweringError) as exc_info:
            generate_yaml(state)

        assert "quality_check" in str(exc_info.value)
        assert "routes" in str(exc_info.value)
        # Exactly the typed class — a blanket rewrite back to bare ValueError
        # would re-widen the seam's catch to every builtin ValueError.
        assert type(exc_info.value) is PipelineLoweringError

    def test_row_union_missing_branches_raises_typed_lowering_error(self) -> None:
        base = _make_row_union_pipeline()
        state = replace(base, nodes=(base.nodes[0], replace(base.nodes[1], branches=None), base.nodes[2]))

        with pytest.raises(PipelineLoweringError) as exc_info:
            generate_yaml(state)

        assert "variants" in str(exc_info.value)
        assert "branches" in str(exc_info.value)

    def test_coalesce_missing_branches_raises_typed_lowering_error(self) -> None:
        base = _make_fork_coalesce_pipeline()
        state = replace(base, nodes=(base.nodes[0], replace(base.nodes[1], branches=None)))

        with pytest.raises(PipelineLoweringError) as exc_info:
            generate_yaml(state)

        assert "merge_point" in str(exc_info.value)
        assert "branches" in str(exc_info.value)

    def test_coalesce_options_raise_instead_of_disappearing_during_lowering(self) -> None:
        """A validation-bypassing caller still cannot silently erase authored options."""
        base = _make_fork_coalesce_pipeline()
        state = replace(
            base,
            nodes=(
                base.nodes[0],
                replace(base.nodes[1], options={"schema": {"mode": "observed"}}),
            ),
        )

        with pytest.raises(PipelineLoweringError) as exc_info:
            generate_yaml(state)

        assert "merge_point" in str(exc_info.value)
        assert "options" in str(exc_info.value)

    @pytest.mark.parametrize("field_name", ["merge", "policy"])
    def test_injected_state_dict_missing_coalesce_default_raises_typed_lowering_error(self, field_name: str) -> None:
        """The injected-state_dict entry point is the only path that can omit these.

        ``NodeSpec.__post_init__`` records the runtime defaults for merge and
        policy, so no NodeSpec-constructed state reaches these two guards.
        Defaulting here instead of raising would reopen the drift that
        normalisation closed — a second default site is a second thing to drift.
        """
        state = _make_fork_coalesce_pipeline()
        state_dict = state.to_dict()
        coalesce = next(node for node in state_dict["nodes"] if node["node_type"] == "coalesce")
        del coalesce[field_name]

        with pytest.raises(PipelineLoweringError) as exc_info:
            _generate_pipeline_dict(state, omit_source_paths=False, state_dict=state_dict)

        assert "merge_point" in str(exc_info.value)
        assert field_name in str(exc_info.value)

    def test_nodespec_path_cannot_produce_missing_merge_or_policy(self) -> None:
        """The construction boundary that keeps those two guards unreachable from real states.

        If either normalisation is removed, the corresponding generator guard
        becomes the only defence and this test says so.
        """
        node = NodeSpec(
            id="merge_point",
            node_type="coalesce",
            plugin=None,
            input="join",
            on_success="main_output",
            on_error=None,
            options={},
            condition=None,
            routes=None,
            fork_to=None,
            branches=("path_a", "path_b"),
            policy=None,
            merge=None,
        )

        assert node.merge == "union"
        assert node.policy == "require_all"

    def test_pipeline_lowering_error_is_a_value_error(self) -> None:
        """Compatibility contract the non-validation lowering callers depend on."""
        assert issubclass(PipelineLoweringError, ValueError)
        assert not issubclass(PipelineLoweringError, KeyError)


class TestProfileLoweringProvenanceStrip:
    """Scoped export strip for approved_prompt_artifact_hash (elspeth-b73666ac82).

    The batch/CLI loader's profile-lowering pass rejects any llm component
    that both selects a ``profile`` and carries a private profile field, so a
    profile-selecting export must not emit the hash. A plain provider-config
    llm node keeps it: there the hash is a declared, drift-validated LLMConfig
    field and the Landscape<->session-DB audit join anchor.
    """

    @staticmethod
    def _state_with_llm_nodes() -> CompositionState:
        prompt = "Summarize {{ row.text }}"
        return CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="profiled",
                options={"path": "/data/input.csv", "schema": {"mode": "observed"}},
                on_validation_failure="discard",
            ),
            nodes=(
                NodeSpec(
                    id="profiled",
                    node_type="transform",
                    plugin="llm",
                    input="source_out",
                    on_success="plain",
                    on_error="discard",
                    options={
                        "profile": "standard",
                        "prompt_template": prompt,
                        "approved_prompt_artifact_hash": "a" * 64,
                    },
                    condition=None,
                    routes=None,
                    fork_to=None,
                    branches=None,
                    policy=None,
                    merge=None,
                ),
                NodeSpec(
                    id="plain",
                    node_type="transform",
                    plugin="llm",
                    input="profiled",
                    on_success="main_output",
                    on_error="discard",
                    options={
                        "provider": "openrouter",
                        "prompt_template": prompt,
                        "approved_prompt_artifact_hash": "b" * 64,
                    },
                    condition=None,
                    routes=None,
                    fork_to=None,
                    branches=None,
                    policy=None,
                    merge=None,
                ),
            ),
            edges=(
                EdgeSpec(id="e1", from_node="source", to_node="profiled", edge_type="on_success", label=None),
                EdgeSpec(id="e2", from_node="profiled", to_node="plain", edge_type="on_success", label=None),
                EdgeSpec(id="e3", from_node="plain", to_node="main_output", edge_type="on_success", label=None),
            ),
            outputs=(
                OutputSpec(
                    name="main_output",
                    plugin="csv",
                    options={"path": "/data/output.csv"},
                    on_write_failure="quarantine",
                ),
            ),
            metadata=PipelineMetadata(name="Profiled", description="hash strip pin"),
            version=1,
        )

    def _transforms_by_name(self, doc: dict) -> dict[str, dict]:
        return {t["name"]: t for t in doc["transforms"]}

    def test_profile_selecting_llm_node_exports_without_the_hash(self) -> None:
        doc = generate_pipeline_dict(self._state_with_llm_nodes())
        transforms = self._transforms_by_name(doc)
        assert "approved_prompt_artifact_hash" not in transforms["profiled"]["options"]
        assert transforms["profiled"]["options"]["profile"] == "standard"

    def test_plain_provider_llm_node_keeps_the_hash(self) -> None:
        doc = generate_pipeline_dict(self._state_with_llm_nodes())
        transforms = self._transforms_by_name(doc)
        assert transforms["plain"]["options"]["approved_prompt_artifact_hash"] == "b" * 64

    def test_public_yaml_matches_the_scoped_strip(self) -> None:
        rendered = generate_public_yaml(self._state_with_llm_nodes())
        doc = yaml.safe_load(rendered)
        transforms = self._transforms_by_name(doc)
        assert "approved_prompt_artifact_hash" not in transforms["profiled"]["options"]
        assert transforms["plain"]["options"]["approved_prompt_artifact_hash"] == "b" * 64


class TestPublicExportRedactionMarker:
    """The public export can name its own redaction (elspeth-06f92da0d9).

    The custody scrub is deliberate and stays; what these tests pin is that
    the download boundary can say what was stripped instead of presenting the
    not-runnable YAML bare, and that the marker stays OUT of
    ``generate_public_yaml`` so the MCP / shareable-review / acceptance-import
    consumers keep bare bytes. Blob UUIDs never appear (scrub ruling
    2304d57fb).
    """

    @staticmethod
    def _redacted_state() -> CompositionState:
        return CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="out",
                options={
                    "path": "/data/blobs/session/20b944e3_input.csv",
                    "blob_ref": "20b944e3-fd46-434f-b9a2-4fb508db30f0",
                    "schema": {"mode": "observed"},
                },
                on_validation_failure="discard",
            ),
            nodes=(),
            edges=(),
            outputs=(
                OutputSpec(
                    name="out",
                    plugin="csv",
                    options={"path": "outputs/out.csv"},
                    on_write_failure="discard",
                ),
            ),
            metadata=PipelineMetadata(),
            version=1,
        )

    @staticmethod
    def _clean_state() -> CompositionState:
        return CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="out",
                options={"schema": {"mode": "observed"}},
                on_validation_failure="discard",
            ),
            nodes=(),
            edges=(),
            outputs=(OutputSpec(name="out", plugin="json", options={}, on_write_failure="discard"),),
            metadata=PipelineMetadata(),
            version=1,
        )

    def test_redaction_header_names_each_stripped_component(self) -> None:
        header = public_export_redaction_header(self._redacted_state())

        assert header.startswith(PUBLIC_EXPORT_REDACTION_HEADER)
        assert f"{PUBLIC_EXPORT_REDACTED_SOURCE_MARKER_PREFIX}source stripped=blob-linkage,local-path" in header
        assert f"{PUBLIC_EXPORT_REDACTED_OUTPUT_MARKER_PREFIX}out stripped=local-path" in header
        assert PUBLIC_EXPORT_REBIND_GUIDANCE in header
        # The marker names categories, never the stripped values themselves.
        assert "20b944e3" not in header
        assert "/data/blobs" not in header

    def test_marker_prose_uses_labels_not_raw_option_keys(self) -> None:
        """The category labels exist to keep custody-egress greps meaningful.

        Sibling consumers assert no literal blob-linkage key token appears in
        a serialised public artifact (``tests/unit/composer_mcp/test_server.py``,
        ``tests/unit/web/shareable_reviews/test_service.py``). The labels keep
        ``blob_ref`` out of the prose; ``blob_id`` survives only inside the
        ``source_blob_ids`` request-field name the user must actually type,
        which is the concrete reason this block cannot live in
        ``generate_public_yaml`` (see the fence test below).
        """
        header = public_export_redaction_header(self._redacted_state())

        assert "blob_ref" not in header
        assert "source_blob_ids" in header
        assert "blob_id" in header  # only as a substring of source_blob_ids
        assert "blob_id=" not in header

    def test_generate_public_yaml_stays_bare_for_sibling_consumers(self) -> None:
        """Fence: the marker must never migrate back into the shared generator.

        ``generate_public_yaml`` also feeds the MCP ``generate_yaml`` tool, the
        content-addressed shareable-review snapshot, and the ECS acceptance
        harness's ``POST /state/yaml`` round trip. Header bytes there break the
        custody-egress greps and make an exporter emit text the importer
        re-parses. Only ``GET /{session_id}/state/yaml`` composes the header.
        """
        rendered = generate_public_yaml(self._redacted_state())

        assert PUBLIC_EXPORT_REDACTION_HEADER not in rendered
        assert not rendered.startswith("#")
        assert "blob_ref" not in rendered
        assert "blob_id" not in rendered
        assert "source_blob_ids" not in rendered

    def test_header_is_comment_only_and_body_parses_unchanged(self) -> None:
        state = self._redacted_state()

        document = public_export_redaction_header(state) + generate_public_yaml(state)

        assert yaml.safe_load(document) == generate_public_pipeline_dict(state)
        # Deterministic for a given state: same bytes on every call.
        assert public_export_redaction_header(state) + generate_public_yaml(state) == document

    def test_clean_export_carries_no_marker(self) -> None:
        assert public_export_redaction_header(self._clean_state()) == ""

    def test_public_export_redaction_reports_stripped_keys_per_component(self) -> None:
        assert public_export_redaction(self._redacted_state()) == {
            "sources": {"source": ["blob_ref", "path"]},
            "nodes": {},
            "outputs": {"out": ["path"]},
        }
        assert public_export_redaction(self._clean_state()) == {"sources": {}, "nodes": {}, "outputs": {}}

    def test_marker_labels_cover_every_stripped_key(self) -> None:
        """A new storage/linkage key must not KeyError inside a user's export.

        ``_marker_labels`` indexes ``_MARKER_LABELS`` directly (house offensive
        style). This pins the label vocabulary against the same authorities
        ``public_export_redaction`` reports from, so widening either set fails
        here rather than 500-ing the export route.
        """
        assert set(_MARKER_LABELS) == _PUBLIC_STORAGE_OPTION_KEYS | _PUBLIC_SOURCE_LINKAGE_KEYS


_NODE_MARKER_BLOB_ID = "22222222-2222-4222-8222-222222222222"
_NODE_MARKER_SHA256 = "ab" * 32
_NODE_INLINE_MARKER = {
    "blob_ref": _NODE_MARKER_BLOB_ID,
    "mode": "inline_content",
    "sha256": _NODE_MARKER_SHA256,
    "encoding": "utf-8",
}


class TestPublicProjectionRemovesNodeBlobMarkers:
    """A transform's uploaded-file marker leaves the public projection whole.

    Transforms bind an uploaded file through a widened ``blob_ref`` marker
    nested anywhere in their options (``reference_join`` lookup tables,
    file-backed prompts). The recursive projection used to drop only the
    marker's ``blob_ref`` key, leaving a headless ``{mode, sha256, encoding}``
    fragment in share snapshots, library publications and exports: no longer
    a marker, still carrying the source file's digest, and accounted for
    nowhere in the redaction report.
    """

    @staticmethod
    def _state(node_options: dict[str, object]) -> CompositionState:
        return CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="lookup",
                options={"schema": {"mode": "observed"}},
                on_validation_failure="discard",
            ),
            nodes=(
                NodeSpec(
                    id="lookup",
                    node_type="transform",
                    plugin="reference_join",
                    input="source_out",
                    on_success="out",
                    on_error="discard",
                    options=node_options,
                    condition=None,
                    routes=None,
                    fork_to=None,
                    branches=None,
                    policy=None,
                    merge=None,
                ),
            ),
            edges=(),
            outputs=(OutputSpec(name="out", plugin="json", options={}, on_write_failure="discard"),),
            metadata=PipelineMetadata(),
            version=1,
        )

    def test_keyed_marker_is_removed_whole(self) -> None:
        state = self._state({"tables": {"t": {"reference_content": _NODE_INLINE_MARKER, "reference_format": "csv"}}})

        public = generate_public_composition_dict(state)

        assert public["nodes"][0]["options"] == {"tables": {"t": {"reference_format": "csv"}}}

    def test_marker_in_a_list_is_removed_whole(self) -> None:
        state = self._state({"parts": ["intro", _NODE_INLINE_MARKER, "outro"]})

        public = generate_public_composition_dict(state)

        assert public["nodes"][0]["options"] == {"parts": ["intro", None, "outro"]}

    def test_no_fragment_or_file_digest_reaches_public_yaml(self) -> None:
        state = self._state({"tables": {"t": {"reference_content": _NODE_INLINE_MARKER, "reference_format": "csv"}}})

        rendered = generate_public_yaml(state)

        assert _NODE_MARKER_SHA256 not in rendered
        assert "inline_content" not in rendered
        assert _NODE_MARKER_BLOB_ID not in rendered

    def test_ordinary_nested_option_mappings_survive(self) -> None:
        """Negative control: only blob-linkage mappings are removed."""
        options = {"tables": {"t": {"reference_content": "id,name\n1,a\n", "reference_format": "csv"}}, "schema": {"mode": "observed"}}

        public = generate_public_composition_dict(self._state(options))

        assert public["nodes"][0]["options"] == options

    def test_redaction_reports_each_removed_node_marker_by_option_path(self) -> None:
        state = self._state(
            {
                "tables": {"t": {"reference_content": _NODE_INLINE_MARKER, "reference_format": "csv"}},
                "parts": ["intro", _NODE_INLINE_MARKER],
            }
        )

        assert public_export_redaction(state)["nodes"] == {"lookup": ["parts[1]", "tables.t.reference_content"]}

    def test_redaction_header_names_the_node(self) -> None:
        state = self._state({"tables": {"t": {"reference_content": _NODE_INLINE_MARKER, "reference_format": "csv"}}})

        header = public_export_redaction_header(state)

        assert f'{PUBLIC_EXPORT_REDACTED_NODE_MARKER_PREFIX}lookup stripped=blob-linkage options=["tables.t.reference_content"]\n' in header
        assert _NODE_MARKER_BLOB_ID not in header
        assert _NODE_MARKER_SHA256 not in header

    def test_only_root_authoring_records_are_skipped(self) -> None:
        state = self._state({SOURCE_AUTHORING_KEY: {"draft": _NODE_INLINE_MARKER}, "lookup": {SOURCE_AUTHORING_KEY: _NODE_INLINE_MARKER}})
        assert uploaded_file_options(state) == {("step", "lookup"): ["lookup.source_authoring"]}
        assert public_export_redaction(state)["nodes"] == {"lookup": ["lookup.source_authoring"]}

    def test_a_source_prompt_and_a_sink_path_need_no_source_data(self) -> None:
        state = self._state({})
        source = replace(state.sources["source"], plugin="llm", options={"system_prompt": _NODE_INLINE_MARKER})
        output = replace(state.outputs[0], options={"path": "out.json"})
        header = public_export_redaction_header(replace(state, sources={"source": source}, outputs=(output,)))
        assert "inline_blob_bindings" in header and "sink_path_bindings" in header
        assert "source_blob_ids" not in header

    def test_a_field_named_blob_ref_is_not_a_file(self) -> None:
        state = self._state({"mapping": {"blob_ref": "document"}})
        assert uploaded_file_options(state) == {}
        assert public_export_redaction(state)["nodes"] == {}
        header = public_export_redaction_header(state)
        assert '["step:lookup.options.mapping"]' in header and "Enter these options again" in header
        assert "upload" not in header and "inline_blob_bindings" not in header

    def test_notice_names_only_the_options_missing_from_the_projection(self) -> None:
        state = self._state({})
        mapper = replace(state.nodes[0], plugin="field_mapper", options={"mapping": {"blob_id": "document", "x": "y"}, "select_only": True})
        source = replace(
            state.sources["source"],
            options={"path": "in.csv", "blob_ref": _NODE_MARKER_BLOB_ID, "mode": "bind_source", "field_mapping": {"blob_id": "id"}},
        )
        output = replace(state.outputs[0], options={"path": "out.json", "items": [{"custody": {"sample_blob_id": "removed"}}]})
        state = replace(state, sources={"source": source}, nodes=(mapper,), outputs=(output,))
        assert generate_public_composition_dict(state)["nodes"][0]["options"] == {"mapping": {"x": "y"}, "select_only": True}
        header = public_export_redaction_header(state)
        assert '"step:lookup.options.mapping.blob_id"' in header
        assert '"source:source.options.field_mapping.blob_id"' in header
        assert '"output:out.options.items[0].custody.sample_blob_id"' in header
        assert ".options.mode" not in header and ".mapping.x" not in header
        assert "inline_blob_bindings" not in header and "removed" not in header and ".options.path" not in header


_BLOB_ROWS_BLOB_ID = "33333333-3333-4333-8333-333333333333"
_BLOB_ROWS_PAYLOAD_REF = "ef" * 32


class TestPublicProjectionRemovesBlobRowsEntries:
    """A ``blob_rows`` source's file entries leave the public projection whole.

    Each entry carries the file's ``payload_ref`` (its sha256), filename, MIME
    type and size. Dropping only ``blob_id`` leaked all of that and reported
    nothing.
    """

    @staticmethod
    def _state() -> CompositionState:
        return CompositionState(
            source=SourceSpec(
                plugin="blob_rows",
                on_success="out",
                options={
                    "blobs": [
                        {
                            "blob_id": _BLOB_ROWS_BLOB_ID,
                            "payload_ref": _BLOB_ROWS_PAYLOAD_REF,
                            "filename": "a.csv",
                            "mime_type": "text/csv",
                            "size_bytes": 10,
                        }
                    ]
                },
                on_validation_failure="discard",
            ),
            nodes=(),
            edges=(),
            outputs=(OutputSpec(name="out", plugin="json", options={}, on_write_failure="discard"),),
            metadata=PipelineMetadata(),
            version=1,
        )

    def test_blob_rows_entries_are_removed_whole(self) -> None:
        public = generate_public_composition_dict(self._state())

        assert public["sources"]["source"]["options"] == {}

    def test_no_payload_ref_reaches_public_yaml(self) -> None:
        rendered = generate_public_yaml(self._state())

        assert _BLOB_ROWS_PAYLOAD_REF not in rendered
        assert "a.csv" not in rendered

    def test_redaction_reports_blobs_for_the_source(self) -> None:
        assert public_export_redaction(self._state())["sources"] == {"source": ["blobs"]}
