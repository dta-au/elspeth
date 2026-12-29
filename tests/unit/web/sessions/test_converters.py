"""Tests for state_from_record — DB record to domain object conversion.

Verifies:
- Round-trip: record → CompositionState preserves all fields
- Tier 1 crash: None metadata_ raises ValueError (database corruption)
- None nodes/edges/outputs → empty sequences (legitimate initial state)
- SQL NULL sources → empty sources mapping (no source configured yet)
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer.state import CompositionRestoreError, CompositionState, NodeSpec
from elspeth.web.interpretation_state import GATE_CONDITION_AUTHORED_USER_TERM, pipeline_decision_artifact_hash
from elspeth.web.sessions.converters import (
    pipeline_dict_from_record,
    require_copyable_state,
    state_from_committed_record,
    state_from_record,
)
from elspeth.web.sessions.pending_interpretation import StoredDraft, _pipeline_decision_artifact_hash_from_state_record
from elspeth.web.sessions.protocol import CompositionStateRecord
from elspeth.web.sessions.routes.workflow.reviews import review_payload_digest
from tests.helpers.composer_graphs import state_of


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
    "plural",
    [
        pytest.param("populated", id="named"),
        pytest.param("null", id="initial-null"),
        pytest.param("empty", id="explicit-empty"),
    ],
)
def test_state_from_record_loads_current_source_columns(plural: str) -> None:
    named = {"plugin": "csv", "on_success": "new", "options": {"path": "new.csv"}, "on_validation_failure": "discard"}
    sources = None if plural == "null" else {"primary": named} if plural == "populated" else {}
    metadata = {"name": "History", "description": ""}
    record = _make_record(
        version=3,
        sources=sources,
        nodes=None,
        edges=None,
        outputs=None,
        metadata_=metadata,
    )

    restored = state_from_record(record)
    written = restored.to_dict()
    assert written == {"version": 3, "metadata": metadata, "sources": sources or {}, "nodes": [], "edges": [], "outputs": []}
    assert CompositionState.from_dict(written) == restored


def test_current_record_review_digest_stays_byte_exact() -> None:
    assert review_payload_digest(_make_record()) == "sha256:cce2f6b09f62bbcd9ca14729536eaf3ca38a36f640595cb08940347922bb3b9c"


@pytest.mark.parametrize("field", ["nodes", "edges", "outputs"])
@pytest.mark.parametrize("malformed", [{}, ""], ids=["object", "text"])
def test_state_from_record_refuses_non_list_collection(field: str, malformed: object) -> None:
    with pytest.raises(ValueError, match=f"Composition state {field} must be a list"):
        state_from_record(_make_record(**{field: malformed}))


def test_state_from_record_keeps_current_node_values_and_branches() -> None:
    node = {
        "id": "join",
        "node_type": "row_union",
        "plugin": None,
        "input": "z",
        "on_success": "out",
        "on_error": None,
        "options": {"nested": [1, 1.0]},
        "fork_to": [],
        "branches": {"z": "z", "a": "a"},
        "trigger": {},
    }
    record = _make_record(nodes=[node])
    restored = state_from_record(record).to_dict()["nodes"][0]
    assert json.dumps(restored, sort_keys=True) == json.dumps(node, sort_keys=True)
    assert list(restored["branches"]) == ["z", "a"]

    with pytest.raises(ValueError, match=r"node\.id must be text"):
        state_from_record(_make_record(nodes=[{**node, "id": 5}]))


@pytest.mark.parametrize("status", ["pending", "resolved"])
def test_a_stored_unregistered_decision_review_never_runs(status: str) -> None:
    """Pins the readiness lane: the run gate's own outcome; run start refuses earlier with UnregisteredStoredDecisionReviewError."""
    from elspeth.web.composer.tools._common import _pending_interpretation_requirement
    from elspeth.web.interpretation_state import (
        InterpretationKind,
        InterpretationReviewIntegrityError,
        InterpretationReviewPending,
        UnregisteredStoredDecisionReviewError,
        materialize_state_for_execution,
    )
    from elspeth.web.sessions.converters import state_from_committed_record

    node = {
        "id": "control",
        "node_type": "transform",
        "plugin": "aws_bedrock_prompt_shield",
        "input": "rows",
        "on_success": "screened",
        "on_error": "discard",
        "options": {
            "interpretation_requirements": [
                {
                    **_pending_interpretation_requirement(
                        requirement_id="control_review",
                        kind=InterpretationKind.PIPELINE_DECISION,
                        user_term="unregistered_term",
                        draft="Review",
                    ),
                    "status": status,
                    "accepted_value": "Acknowledge" if status == "resolved" else None,
                }
            ]
        },
    }
    record = _make_record(nodes=[node])
    state = state_from_committed_record(record)
    with pytest.raises(UnregisteredStoredDecisionReviewError):
        require_copyable_state(record)
    if status == "resolved":
        with pytest.raises(InterpretationReviewIntegrityError):
            materialize_state_for_execution(state)
    else:
        blocked = materialize_state_for_execution(state)
        assert type(blocked) is InterpretationReviewPending
        assert [(site.component_id, site.user_term) for site in blocked.sites] == [("control", "unregistered_term")]

    node["options"] = {}
    clean = state_from_committed_record(_make_record(nodes=[node]))
    assert type(materialize_state_for_execution(clean)) is not InterpretationReviewPending


def test_pending_interpretation_hash_reads_the_actual_frozen_node_row() -> None:
    gate = NodeSpec(
        id="score_gate",
        node_type="gate",
        plugin=None,
        input="incoming",
        on_success=None,
        on_error="discard",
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
                "on_error": "discard",
                "options": {},
                "condition": "row.score > 80",
                "routes": {"true": "approved", "false": "rejected"},
                "fork_to": ["fast_path", "slow_path"],
            }
        ]
    )
    assert type(record.nodes[0]) is MappingProxyType

    assert _pipeline_decision_artifact_hash_from_state_record(
        StoredDraft(record),
        affected_node_id=gate.id,
        user_term=GATE_CONDITION_AUTHORED_USER_TERM,
    ) == pipeline_decision_artifact_hash(gate, state_of(gate), user_term=GATE_CONDITION_AUTHORED_USER_TERM)


@pytest.mark.parametrize(("node", "first"), [({"node_type": "gate", "branches": None}, "id"), ({"branches": ["z", "a"]}, "node_type")])
def test_state_from_record_keeps_first_malformed_node_field(node: dict[str, Any], first: str) -> None:
    with pytest.raises(CompositionRestoreError) as error:
        state_from_record(_make_record(nodes=[{**node, "fork_to": 17}]))
    assert type(error.value.__cause__) is KeyError
    assert error.value.__cause__.args == (first,)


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
        """A null plural SQL column represents an empty sources mapping."""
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
        described = {**canonical, "id": "a", "label": "display"}
        record = _make_record(edges=[canonical, described])
        assert record.edges is not None
        assert type(record.edges[1]) is MappingProxyType

        written = state_from_record(record).to_dict()
        assert json.dumps(written["edges"], separators=(",", ":")) == json.dumps([canonical, described], separators=(",", ":"))
        assert json.dumps(CompositionState.from_dict(written).to_dict(), separators=(",", ":")) == json.dumps(
            written, separators=(",", ":")
        )

    def test_missing_edge_label_fails_before_later_entries_and_outputs(self) -> None:
        record = _make_record(edges=[{"id": "z", "from_node": "primary", "to_node": "output", "edge_type": "on_success"}, {}], outputs=[{}])
        with pytest.raises(CompositionRestoreError) as missing:
            state_from_record(record)
        assert type(missing.value.__cause__) is KeyError
        assert missing.value.__cause__.args == ("label",)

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
        plain = {"name": "plain", "plugin": "json", "options": {"nested": [1, 2]}, "on_write_failure": "discard"}
        record = _make_record(outputs=[canonical, plain])
        assert record.outputs is not None
        assert type(record.outputs[1]["options"]["nested"]) is tuple

        written = state_from_record(record).to_dict()
        assert json.dumps(written["outputs"], separators=(",", ":")) == json.dumps([canonical, plain], separators=(",", ":"))
        assert json.dumps(CompositionState.from_dict(written).to_dict(), separators=(",", ":")) == json.dumps(
            written, separators=(",", ":")
        )

    def test_missing_output_route_fails_before_later_entries_and_metadata_keys(self) -> None:
        record = _make_record(outputs=[{"name": "out", "plugin": "json", "options": {}}, {}], metadata_={})
        with pytest.raises(CompositionRestoreError) as missing:
            state_from_record(record)
        assert type(missing.value.__cause__) is KeyError
        assert missing.value.__cause__.args == ("on_write_failure",)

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
                    "on_error": "discard",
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


class TestOneRestoreRefusal:
    """Every stored-row restore failure is one owned type; the integrity mapping catches only that type."""

    @pytest.mark.parametrize(
        "overrides",
        [
            pytest.param({"metadata_": None}, id="null-metadata"),
            pytest.param({"nodes": {"not": "a list"}}, id="collection-not-list"),
            pytest.param({"sources": ["not", "a", "mapping"]}, id="sources-not-mapping"),
            pytest.param(
                {"outputs": [{"name": "o", "plugin": "csv", "options": {"x": float("nan")}, "on_write_failure": "discard"}]},
                id="non-finite",
            ),
            pytest.param({"edges": [{}]}, id="missing-field"),
            pytest.param({"nodes": [17]}, id="non-object-entry"),
        ],
    )
    def test_restore_failures_share_one_type_and_map_to_integrity(self, overrides: dict[str, Any]) -> None:
        record = _make_record(**overrides)
        with pytest.raises(CompositionRestoreError):
            state_from_record(record)
        with pytest.raises(AuditIntegrityError, match=r"^Saved composition state cannot be restored$") as committed:
            state_from_committed_record(record)
        assert isinstance(committed.value.__cause__, CompositionRestoreError)
        with pytest.raises(AuditIntegrityError, match=r"^Saved composition state cannot be copied$"):
            require_copyable_state(record)

    def test_stored_output_with_an_undeclared_key_is_refused(self) -> None:
        """A saved output row carrying a field the current writer never emits is not silently dropped."""
        output = {"name": "output", "plugin": "csv", "options": {}, "on_write_failure": "discard", "sink_name": "rows"}
        with pytest.raises(CompositionRestoreError, match=r"^output contains undeclared fields$"):
            state_from_record(_make_record(outputs=[output]))

    def test_a_failure_outside_restore_parsing_is_not_relabelled(self) -> None:
        record = _make_record()
        with (
            patch("elspeth.web.sessions.converters.CompositionState.from_dict", side_effect=TypeError("our own defect")),
            pytest.raises(TypeError, match="our own defect"),
        ):
            state_from_committed_record(record)


class TestTier1MetadataCrash:
    """Tier 1: None metadata_ is database corruption — crash immediately."""

    def test_none_metadata_is_a_restore_refusal(self) -> None:
        record = _make_record(metadata_=None)
        with pytest.raises(CompositionRestoreError, match="None metadata_"):
            state_from_record(record)

    def test_missing_metadata_field_is_a_restore_refusal_naming_the_field(self) -> None:
        with pytest.raises(CompositionRestoreError, match="'description'") as caught:
            state_from_record(_make_record(metadata_={"name": "Missing description"}))

        assert type(caught.value.__cause__) is KeyError
        assert caught.value.__cause__.args == ("description",)

    def test_metadata_non_text_is_refused_at_the_read_boundary(self) -> None:
        record = _make_record(metadata_={"name": 123, "description": None})
        with pytest.raises(ValueError, match=r"metadata\.name must be text"):
            state_from_record(record)

    def test_source_non_text_is_refused_at_the_read_boundary(self) -> None:
        sources = {"primary": {"plugin": 17, "on_success": False, "options": 2, "on_validation_failure": 3}}
        with pytest.raises(ValueError, match=r"source\.plugin must be text"):
            state_from_record(_make_record(sources=sources))

    def test_frozen_nested_unordered_items_are_not_reinterpreted_as_an_array(self) -> None:
        sources = {
            "primary": {
                "plugin": "csv",
                "on_success": "rows",
                "on_validation_failure": "discard",
                "options": {"custom": frozenset({"z", "a"})},
            }
        }
        with pytest.raises(ValueError, match=r"composition\.sources must contain only finite JSON values and text object keys"):
            state_from_record(_make_record(sources=sources))

    def test_sql_dto_frozen_arrays_keep_duplicate_values_order_and_numeric_types(self) -> None:
        options = {"z": ["z", "a", "z", {"number": [1, 1.0]}], "a": {}}
        sources = {"primary": {"plugin": "csv", "on_success": "rows", "on_validation_failure": "discard", "options": options}}
        restored = state_from_record(_make_record(sources=sources)).to_dict()
        assert json.dumps(restored["sources"]["primary"]["options"]) == json.dumps(options)
