"""Tests for state_from_record — DB record to domain object conversion.

Verifies:
- Round-trip: record → CompositionState preserves all fields
- Tier 1 crash: None metadata_ raises ValueError (database corruption)
- None nodes/edges/outputs → empty sequences (legitimate initial state)
- Missing sources/source → empty sources mapping (no source configured yet)
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any
from uuid import uuid4

import pytest

from elspeth.web.composer.state import CompositionState, NodeSpec
from elspeth.web.interpretation_state import GATE_CONDITION_AUTHORED_USER_TERM, pipeline_decision_artifact_hash
from elspeth.web.sessions.converters import pipeline_dict_from_record, state_from_record
from elspeth.web.sessions.pending_interpretation import _pipeline_decision_artifact_hash_from_state_record
from elspeth.web.sessions.protocol import CompositionStateRecord


def _make_record(**overrides: Any) -> CompositionStateRecord:
    """Build a CompositionStateRecord with sensible defaults."""
    defaults: dict[str, Any] = {
        "id": uuid4(),
        "session_id": uuid4(),
        "version": 1,
        "sources": {
            "primary": {
                "plugin": "csv",
                "on_success": "output",
                "options": {"path": "test.csv", "schema": {"mode": "observed"}},
                "on_validation_failure": "quarantine",
            }
        },
        "nodes": [],
        "edges": [],
        "outputs": [
            {
                "name": "output",
                "plugin": "csv",
                "options": {"path": "out.csv", "schema": {"mode": "observed"}},
                "on_write_failure": "discard",
            }
        ],
        "metadata_": {"name": "Test Pipeline", "description": "A test"},
        "is_valid": True,
        "validation_errors": None,
        "created_at": datetime.now(UTC),
        "derived_from_state_id": None,
    }
    defaults.update(overrides)
    return CompositionStateRecord(**defaults)


@pytest.mark.parametrize(
    ("plural", "has_legacy", "direct_names", "record_names"),
    [
        pytest.param("populated", False, ("primary",), ("primary",), id="plural-only"),
        pytest.param("omitted", False, (), (), id="neither"),
        pytest.param("omitted", True, ("source",), ("source",), id="legacy-only"),
        pytest.param("null", True, ("source",), ("source",), id="null-plural-with-legacy"),
        pytest.param("empty", True, ("source",), (), id="empty-plural-with-legacy"),
        pytest.param("populated", True, ("primary",), ("primary",), id="conflicting-nonempty"),
    ],
)
def test_state_readers_keep_their_own_plural_and_legacy_precedence(plural, has_legacy, direct_names, record_names) -> None:
    legacy = {"plugin": "csv", "on_success": "old", "options": {"path": "old.csv"}, "on_validation_failure": "discard"}
    named = {**legacy, "on_success": "new", "options": {"path": "new.csv"}}
    sources = None if plural in ("omitted", "null") else {"primary": named} if plural == "populated" else {}
    raw = {"version": 3, "nodes": [], "edges": [], "outputs": [], "metadata": {"name": "History", "description": ""}}
    if plural != "omitted":
        raw["sources"] = sources
    if has_legacy:
        raw["source"] = legacy
    record = _make_record(
        version=3,
        sources=sources,
        source=legacy if has_legacy else None,
        nodes=None,
        edges=None,
        outputs=None,
        metadata_=raw["metadata"],
    )

    for restored, names in ((CompositionState.from_dict(raw), direct_names), (state_from_record(record), record_names)):
        written = restored.to_dict()
        expected_sources = {name: legacy if name == "source" else named for name in names}
        assert tuple(written["sources"]) == names
        assert written == {
            "version": 3,
            "metadata": {"name": "History", "description": ""},
            "sources": expected_sources,
            "nodes": [],
            "edges": [],
            "outputs": [],
        }
        assert CompositionState.from_dict(written) == restored


def test_state_from_record_does_not_rescue_a_malformed_winning_source_with_legacy() -> None:
    legacy = {"plugin": "csv", "on_success": "old", "options": {}, "on_validation_failure": "discard"}
    record = _make_record(sources={"primary": {"plugin": None, "options": None}}, source=legacy, nodes=[None])

    with pytest.raises(KeyError) as error:
        state_from_record(record)
    assert error.value.args == ("on_success",)


def test_state_from_record_preserves_node_normalization_and_opaque_leaves() -> None:
    node = {
        "id": 5,
        "node_type": "row_union",
        "plugin": None,
        "input": 8,
        "on_success": 9,
        "on_error": None,
        "options": 10,
        "routes": False,
        "fork_to": [12, {"branch": True}],
        "branches": ["z", "a"],
        "trigger": 14,
        "description": None,
        "extra": 17,
    }
    record = _make_record(nodes=[node])

    restored = state_from_record(record).to_dict()["nodes"][0]

    assert restored == {
        **{key: value for key, value in node.items() if key not in {"description", "extra"}},
        "branches": {"z": "z", "a": "a"},
    }
    assert list(restored["branches"]) == ["z", "a"]


def test_pending_interpretation_hash_reads_the_actual_frozen_node_row() -> None:
    gate = NodeSpec(
        id="score_gate",
        node_type="gate",
        plugin=None,
        input="incoming",
        on_success=None,
        on_error=None,
        options={},
        condition="row.score > 80",
        routes={"true": "approved", "false": "rejected"},
        fork_to=("fast_path", "slow_path"),
        branches=None,
        policy=None,
        merge=None,
    )
    record = _make_record(
        nodes=[
            {
                "id": gate.id,
                "node_type": "gate",
                "plugin": None,
                "input": "incoming",
                "on_success": None,
                "on_error": None,
                "options": {},
                "condition": "row.score > 80",
                "routes": {"true": "approved", "false": "rejected"},
                "fork_to": ["fast_path", "slow_path"],
            }
        ]
    )
    assert type(record.nodes[0]) is MappingProxyType

    assert _pipeline_decision_artifact_hash_from_state_record(
        record,
        affected_node_id=gate.id,
        user_term=GATE_CONDITION_AUTHORED_USER_TERM,
    ) == pipeline_decision_artifact_hash(gate, (gate,), user_term=GATE_CONDITION_AUTHORED_USER_TERM)


@pytest.mark.parametrize(("branches", "first"), [(None, "id"), (["z", "a"], "node_type")])
def test_state_from_record_keeps_first_malformed_node_field(branches: object, first: str) -> None:
    with pytest.raises(KeyError) as error:
        state_from_record(_make_record(nodes=[{"branches": branches, "fork_to": 17}]))
    assert error.value.args == (first,)


class TestStateFromRecord:
    """Round-trip conversion preserves domain semantics."""

    def test_basic_roundtrip(self) -> None:
        """Record with all fields populated converts cleanly."""
        record = _make_record()
        state = state_from_record(record)

        assert state.sources["primary"].plugin == "csv"
        assert state.sources["primary"].on_success == "output"
        assert state.version == 1
        assert state.metadata.name == "Test Pipeline"

    def test_missing_sources_becomes_empty_mapping(self) -> None:
        """Missing plural and legacy source columns → empty sources mapping."""
        record = _make_record(sources=None, source=None)
        state = state_from_record(record)
        assert state.sources == {}

    def test_none_nodes_becomes_empty_tuple(self) -> None:
        """None nodes → empty tuple (legitimate initial state)."""
        record = _make_record(nodes=None)
        state = state_from_record(record)
        assert state.nodes == ()

    def test_none_edges_becomes_empty_tuple(self) -> None:
        """None edges → empty tuple."""
        record = _make_record(edges=None)
        state = state_from_record(record)
        assert state.edges == ()

    def test_edge_values_thaw_and_emit_in_writer_order(self) -> None:
        canonical = {"id": "z", "from_node": "primary", "to_node": "output", "edge_type": "on_success", "label": None}
        unchecked = {"id": 7, "from_node": False, "to_node": None, "edge_type": "legacy", "label": ["display"]}
        record = _make_record(edges=[canonical, {**unchecked, "undeclared": 9}])
        assert record.edges is not None
        assert type(record.edges[1]["label"]) is tuple

        written = state_from_record(record).to_dict()
        assert json.dumps(written["edges"], separators=(",", ":")) == json.dumps([canonical, unchecked], separators=(",", ":"))
        assert json.dumps(CompositionState.from_dict(written).to_dict(), separators=(",", ":")) == json.dumps(
            written, separators=(",", ":")
        )

    def test_missing_edge_label_fails_before_later_entries_and_outputs(self) -> None:
        record = _make_record(edges=[{"id": None, "from_node": None, "to_node": None, "edge_type": None}, {}], outputs=[{}])
        with pytest.raises(KeyError) as missing:
            state_from_record(record)
        assert missing.value.args == ("label",)

    def test_none_outputs_becomes_empty_tuple(self) -> None:
        """None outputs → empty tuple."""
        record = _make_record(outputs=None)
        state = state_from_record(record)
        assert state.outputs == ()

    def test_output_values_thaw_and_emit_in_writer_order(self) -> None:
        canonical = {
            "name": "output",
            "plugin": "json",
            "options": {"nested": [1, {"item": 2}]},
            "on_write_failure": " fallback ",
            "description": "Write rows",
        }
        historical = {"name": 17, "plugin": False, "options": [1, 2], "on_write_failure": None}
        record = _make_record(outputs=[canonical, {**historical, "description": None, "undeclared": 3}])
        assert record.outputs is not None
        assert type(record.outputs[1]["options"]) is tuple

        written = state_from_record(record).to_dict()
        assert json.dumps(written["outputs"], separators=(",", ":")) == json.dumps([canonical, historical], separators=(",", ":"))
        assert json.dumps(CompositionState.from_dict(written).to_dict(), separators=(",", ":")) == json.dumps(
            written, separators=(",", ":")
        )

    def test_missing_output_route_fails_before_later_entries_and_metadata_keys(self) -> None:
        record = _make_record(outputs=[{"name": None, "plugin": None, "options": None}, {}], metadata_={})
        with pytest.raises(KeyError) as missing:
            state_from_record(record)
        assert missing.value.args == ("on_write_failure",)

    def test_all_collections_none(self) -> None:
        """All optional collections None → valid empty state."""
        record = _make_record(sources=None, source=None, nodes=None, edges=None, outputs=None)
        state = state_from_record(record)
        assert state.sources == {}
        assert state.nodes == ()
        assert state.edges == ()
        assert state.outputs == ()

    def test_version_preserved(self) -> None:
        record = _make_record(version=42)
        state = state_from_record(record)
        assert state.version == 42

    def test_frozen_fields_thawed_for_from_dict(self) -> None:
        """Frozen MappingProxyType fields are thawed before from_dict."""
        # CompositionStateRecord freezes its container fields. The converter
        # must deep_thaw them before passing to CompositionState.from_dict().
        record = _make_record()
        # Verify the record's fields are actually frozen
        assert isinstance(record.metadata_, MappingProxyType)
        # Conversion should still work despite frozen fields
        state = state_from_record(record)
        assert state.metadata.name == "Test Pipeline"

    def test_pipeline_dict_from_record_uses_yaml_shape(self) -> None:
        """DB flat nodes/outputs are converted through the canonical YAML shape."""
        record = _make_record(
            nodes=[
                {
                    "id": "classify",
                    "node_type": "transform",
                    "plugin": "llm",
                    "input": "source_out",
                    "on_success": "output",
                    "on_error": "discard",
                    "options": {"system_prompt": "Classify the row."},
                },
                {
                    "id": "choose",
                    "node_type": "gate",
                    "plugin": None,
                    "input": "classify",
                    "on_success": None,
                    "on_error": None,
                    "options": {},
                    "condition": "row.score > 0.5",
                    "routes": {"true": "output", "false": "discard"},
                },
            ]
        )

        pipeline_dict = pipeline_dict_from_record(record)

        assert "nodes" not in pipeline_dict
        assert "outputs" not in pipeline_dict
        assert pipeline_dict["transforms"][0]["name"] == "classify"
        assert pipeline_dict["gates"][0]["name"] == "choose"
        assert pipeline_dict["sinks"]["output"]["plugin"] == "csv"


class TestTier1MetadataCrash:
    """Tier 1: None metadata_ is database corruption — crash immediately."""

    def test_none_metadata_raises_valueerror(self) -> None:
        record = _make_record(metadata_=None)
        with pytest.raises(ValueError, match="None metadata_"):
            state_from_record(record)

    def test_missing_metadata_field_keeps_the_reader_failure(self) -> None:
        with pytest.raises(KeyError) as caught:
            state_from_record(_make_record(metadata_={"name": "Missing description"}))

        assert caught.value.args == ("description",)

    def test_present_metadata_values_are_not_coerced_by_the_reader(self) -> None:
        record = _make_record(metadata_={"name": 123, "description": None})

        assert state_from_record(record).to_dict()["metadata"] == {"name": 123, "description": None}

    def test_present_source_values_are_not_coerced_by_the_reader(self) -> None:
        sources = {42: {"plugin": 17, "on_success": False, "options": 2, "on_validation_failure": 3}}
        record = _make_record(sources=sources, metadata_={"name": 123, "description": None})

        restored = state_from_record(record).to_dict()
        assert restored["sources"] == sources
        assert restored["metadata"] == {"name": 123, "description": None}
