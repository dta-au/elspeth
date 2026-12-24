"""Tests for node detail panel widget."""

from typing import cast

import pytest

from elspeth.contracts.errors import AuditIntegrityError, RowUnionFailureReason
from elspeth.core.canonical import canonical_json
from elspeth.tui.types import NodeStateInfo


class TestNodeDetailPanel:
    """Tests for NodeDetailPanel widget."""

    def test_display_transform_state(self) -> None:
        """Display details for a transform node state."""
        from elspeth.tui.widgets.node_detail import NodeDetailPanel

        node_state = cast(
            NodeStateInfo,
            {
                "state_id": "state-001",
                "node_id": "node-001",
                "token_id": "token-001",
                "plugin_name": "filter",
                "node_type": "transform",
                "status": "completed",
                "input_hash": "abc123",
                "output_hash": "def456",
                "duration_ms": 12.5,
                "started_at": "2024-01-01T10:00:00Z",
                "completed_at": "2024-01-01T10:00:00.012Z",
                "error_json": None,
            },
        )

        panel = NodeDetailPanel(node_state)
        content = panel.render_content()

        assert "filter" in content
        assert "completed" in content
        assert "abc123" in content
        assert "12.5" in content

    def test_display_success_reason_and_context_after(self) -> None:
        """Display success provenance and post-execution context."""
        from elspeth.tui.widgets.node_detail import NodeDetailPanel

        node_state = cast(
            NodeStateInfo,
            {
                "state_id": "state-success",
                "node_id": "node-001",
                "token_id": "token-001",
                "plugin_name": "mapper",
                "node_type": "transform",
                "status": "completed",
                "input_hash": "abc123",
                "output_hash": "def456",
                "duration_ms": 12.5,
                "started_at": "2024-01-01T10:00:00Z",
                "completed_at": "2024-01-01T10:00:00.012Z",
                "success_reason_json": '{"action": "mapped", "fields_added": ["normalized_name"], "metadata": {"strategy": "trim"}}',
                "context_after_json": '{"route_label": "accepted", "condition": "score > 0.8", "result": "True"}',
            },
        )

        panel = NodeDetailPanel(node_state)
        content = panel.render_content()

        assert "Success Reason:" in content
        assert "mapped" in content
        assert "normalized_name" in content
        assert "Context After:" in content
        assert "route_label" in content
        assert "accepted" in content

    def test_display_failed_state_execution_error(self) -> None:
        """Display details for a failed node state with ExecutionError."""
        from elspeth.tui.widgets.node_detail import NodeDetailPanel

        # ExecutionError schema: type (class name) + exception (message)
        node_state = cast(
            NodeStateInfo,
            {
                "state_id": "state-002",
                "node_id": "node-001",
                "token_id": "token-001",
                "plugin_name": "transform",
                "node_type": "transform",
                "status": "failed",
                "input_hash": "abc123",
                "output_hash": None,
                "duration_ms": 5.2,
                "started_at": "2024-01-01T10:00:00Z",
                "completed_at": "2024-01-01T10:00:00.005Z",
                "error_json": '{"type": "ValueError", "exception": "Invalid input"}',
            },
        )

        panel = NodeDetailPanel(node_state)
        content = panel.render_content()

        assert "failed" in content.lower()
        assert "ValueError" in content
        assert "Invalid input" in content

    def test_display_failed_state_transform_error(self) -> None:
        """Display details for a failed node state with TransformErrorReason."""
        from elspeth.tui.widgets.node_detail import NodeDetailPanel

        # TransformErrorReason schema: reason (category) + optional error/message
        node_state = cast(
            NodeStateInfo,
            {
                "state_id": "state-002b",
                "node_id": "node-001",
                "token_id": "token-001",
                "plugin_name": "llm_transform",
                "node_type": "transform",
                "status": "failed",
                "input_hash": "abc123",
                "output_hash": None,
                "duration_ms": 5.2,
                "started_at": "2024-01-01T10:00:00Z",
                "completed_at": "2024-01-01T10:00:00.005Z",
                "error_json": '{"reason": "api_error", "error": "Connection refused"}',
            },
        )

        panel = NodeDetailPanel(node_state)
        content = panel.render_content()

        assert "failed" in content.lower()
        assert "api_error" in content
        assert "Connection refused" in content

    def test_display_non_canonical_transform_reason(self) -> None:
        import json

        from elspeth.core.landscape.data_flow.serialization import canonical_or_recorded_error_details_json
        from elspeth.tui.widgets.node_detail import NodeDetailPanel

        error_json = canonical_or_recorded_error_details_json({"reason": "batch_failed", "elapsed_seconds": float("nan")})
        envelope = json.loads(error_json)
        assert set(envelope) == {"__non_canonical__", "representation", "serialization_error", "reason"}
        assert envelope["reason"] == "batch_failed"

        panel = NodeDetailPanel(
            {
                "node_id": "batch",
                "plugin_name": "llm_transform",
                "node_type": "transform",
                "status": "failed",
                "error_json": error_json,
            }
        )
        assert "  Reason:  batch_failed" in panel.render_content().splitlines()

    def test_display_source_state(self) -> None:
        """Display details for a source node."""
        from elspeth.tui.widgets.node_detail import NodeDetailPanel

        node_state = cast(
            NodeStateInfo,
            {
                "state_id": "state-003",
                "node_id": "source-001",
                "token_id": "token-001",
                "plugin_name": "csv_source",
                "node_type": "source",
                "status": "completed",
                "input_hash": None,  # Sources have no input
                "output_hash": "xyz789",
                "duration_ms": 100.0,
                "started_at": "2024-01-01T10:00:00Z",
                "completed_at": "2024-01-01T10:00:00.100Z",
                "error_json": None,
            },
        )

        panel = NodeDetailPanel(node_state)
        content = panel.render_content()

        assert "csv_source" in content
        assert "source" in content.lower()

    def test_display_sink_state(self) -> None:
        """Display details for a sink node."""
        from elspeth.tui.widgets.node_detail import NodeDetailPanel

        node_state = cast(
            NodeStateInfo,
            {
                "state_id": "state-004",
                "node_id": "sink-001",
                "token_id": "token-001",
                "plugin_name": "csv_sink",
                "node_type": "sink",
                "status": "completed",
                "input_hash": "final123",
                "output_hash": None,  # Sinks produce artifacts, not output_hash
                "duration_ms": 25.0,
                "started_at": "2024-01-01T10:00:00Z",
                "completed_at": "2024-01-01T10:00:00.025Z",
                "error_json": None,
                "artifact": {
                    "artifact_id": "artifact-001",
                    "path_or_uri": "/output/result.csv",
                    "content_hash": "artifact_hash_789",
                    "size_bytes": 1024,
                },
            },
        )

        panel = NodeDetailPanel(node_state)
        content = panel.render_content()

        assert "csv_sink" in content
        assert "artifact" in content.lower()
        assert "/output/result.csv" in content

    def test_empty_state(self) -> None:
        """Handle empty/null state gracefully."""
        from elspeth.tui.widgets.node_detail import NodeDetailPanel

        panel = NodeDetailPanel(None)
        content = panel.render_content()

        assert "No node selected" in content or "Select a node" in content

    def test_update_state(self) -> None:
        """Can update displayed state."""
        from elspeth.tui.widgets.node_detail import NodeDetailPanel

        panel = NodeDetailPanel(None)
        assert "No node selected" in panel.render_content()

        panel.update_state(
            {
                "node_id": "node-001",  # Required field
                "state_id": "state-001",
                "plugin_name": "filter",
                "node_type": "transform",
                "status": "completed",
            }
        )
        content = panel.render_content()
        assert "filter" in content

    def test_format_size_bytes(self) -> None:
        """Formats file sizes correctly."""
        from elspeth.tui.widgets.node_detail import NodeDetailPanel

        panel = NodeDetailPanel(
            {
                "node_id": "sink-001",  # Required field
                "state_id": "state-001",
                "plugin_name": "sink",
                "node_type": "sink",
                "status": "completed",
                "artifact": {
                    "artifact_id": "a-001",
                    "path_or_uri": "/out.csv",
                    "content_hash": "hash",
                    "size_bytes": 1536,  # 1.5 KB
                },
            }
        )
        content = panel.render_content()
        assert "1.5 KB" in content

    def test_outcome_detail_shows_sink_and_artifact_evidence(self) -> None:
        """Outcome detail rows show final destination and artifact hash/path."""
        from elspeth.tui.widgets.node_detail import NodeDetailPanel

        panel = NodeDetailPanel(
            {
                "detail_kind": "outcome",
                "title": "Outcome: success",
                "run_id": "run-1",
                "token_id": "token-1",
                "row_id": "row-1",
                "state_id": "state-sink",
                "outcome": "success",
                "outcome_path": "default_flow",
                "completed": True,
                "sink": "json_sink",
                "artifact_id": "artifact-1",
                "artifact_type": "json",
                "artifact_path_or_uri": "/tmp/out.json",
                "artifact_hash": "sha256:abc",
                "artifact_size_bytes": 1536,
            }
        )

        content = panel.render_content()

        assert "Outcome:   success" in content
        assert "Path:      default_flow" in content
        assert "Sink:      json_sink" in content
        assert "ID:   artifact-1" in content
        assert "Path: /tmp/out.json" in content
        assert "Hash: sha256:abc" in content
        assert "Size: 1.5 KB" in content

    def test_zero_duration_displayed_not_masked(self) -> None:
        """Duration of 0 ms should be displayed, not treated as missing.

        Bug T3: `duration or 'N/A'` would mask 0.0 duration.
        The existing code uses `if duration is not None:` which is correct,
        but this test ensures the pattern isn't regressed.
        """
        from elspeth.tui.widgets.node_detail import NodeDetailPanel

        node_state = cast(
            NodeStateInfo,
            {
                "state_id": "state-zero",
                "node_id": "node-001",
                "token_id": "token-001",
                "plugin_name": "instant_transform",
                "node_type": "transform",
                "status": "completed",
                "input_hash": "abc123",
                "output_hash": "def456",
                "duration_ms": 0.0,  # Zero duration — valid value
                "started_at": "2024-01-01T10:00:00Z",
                "completed_at": "2024-01-01T10:00:00Z",
            },
        )

        panel = NodeDetailPanel(node_state)
        content = panel.render_content()

        # 0.0 duration must be displayed, not hidden
        assert "0.0 ms" in content or "0 ms" in content

    def test_optional_none_fields_display_na(self) -> None:
        """None optional fields should display 'N/A', not crash or show 'None'."""
        from elspeth.tui.widgets.node_detail import NodeDetailPanel

        node_state = cast(
            NodeStateInfo,
            {
                "node_id": "node-001",
                "plugin_name": "transform",
                "node_type": "transform",
                # All optional fields are None
            },
        )

        panel = NodeDetailPanel(node_state)
        content = panel.render_content()

        assert "N/A" in content
        # "None" string should NOT appear in rendered output
        assert "None" not in content

    def test_empty_string_status_not_masked_as_na(self) -> None:
        """Empty string status should render as empty, not masked as 'N/A'.

        Bug T3: `status or 'N/A'` treats "" the same as None.
        Empty string in Tier 1 audit data would be a bug signal — masking it
        as 'N/A' hides the corruption.
        """
        from elspeth.tui.widgets.node_detail import NodeDetailPanel

        node_state = cast(
            NodeStateInfo,
            {
                "state_id": "state-empty",
                "node_id": "node-001",
                "plugin_name": "transform",
                "node_type": "transform",
                "status": "",  # Empty string — should NOT become "N/A"
            },
        )

        panel = NodeDetailPanel(node_state)
        content = panel.render_content()

        # Find the indented status VALUE line (not the "Status:" section header)
        lines = content.split("\n")
        status_value_lines = [line for line in lines if line.strip().startswith("Status:") and line.startswith("  ")]
        assert len(status_value_lines) == 1
        # Empty string should be preserved, not masked as "N/A"
        assert "N/A" not in status_value_lines[0]

    @pytest.mark.parametrize(
        "malformed_json",
        [
            "not valid json {{{{",
            '{"reason":"batch_failed","__non_canonical__":true,"representation":"private evidence"}',
            '{"reason":"batch_failed","detail":{"__evidence_redacted__":"depth","path":"$.other"}}',
            '{"reason":"batch_failed","reason":"api_error"}',
            '{"reason":"unknown_verdict"}',
            '{"reason":"batch_failed","elapsed_seconds":1.0}',
            '{"type":"ValueError","exception":"private evidence","exception":"another error"}',
        ],
        ids=["invalid-json", "envelope", "marker-path", "duplicate", "category", "number", "execution-duplicate"],
    )
    def test_malformed_error_json_crashes(self, malformed_json: str) -> None:
        """Malformed error_json crashes - Tier 1 audit data must be pristine.

        Per docs/guides/data-trust-and-error-handling.md §The Three-Tier Trust
        Model: "Bad data in the audit trail = crash immediately."
        Graceful handling of corrupt audit data is forbidden bug-hiding.
        """
        from elspeth.tui.widgets.node_detail import NodeDetailPanel

        node_state = cast(
            NodeStateInfo,
            {
                "state_id": "state-005",
                "node_id": "node-001",
                "token_id": "token-001",
                "plugin_name": "transform",
                "node_type": "transform",
                "status": "failed",
                "input_hash": "abc123",
                "output_hash": None,
                "error_json": malformed_json,
            },
        )

        panel = NodeDetailPanel(node_state)

        with pytest.raises(AuditIntegrityError) as refused:
            panel.render_content()
        assert "private evidence" not in str(refused.value)

    @pytest.mark.parametrize("node_type", ["coalesce", "row_union"])
    @pytest.mark.parametrize("field", ["expected_branches", "branches_arrived"])
    @pytest.mark.parametrize("damaged", ["left", {"left": True}, ["left", 2], None], ids=["string", "mapping", "mixed-list", "null"])
    def test_barrier_branch_fields_require_string_lists(self, node_type: str, field: str, damaged: object) -> None:
        from elspeth.tui.widgets.node_detail import NodeDetailPanel

        error: dict[str, object] = {
            "failure_reason": "missing_branch",
            "expected_branches": ["left", "right"],
            "branches_arrived": ["left"],
        }
        if node_type == "coalesce":
            error["merge_policy"] = "nested"
        error[field] = damaged
        state: NodeStateInfo = {
            "node_id": "barrier",
            "plugin_name": node_type,
            "node_type": node_type,
            "status": "failed",
            "error_json": canonical_json(error),
        }
        with pytest.raises(AuditIntegrityError, match=field):
            NodeDetailPanel(state).render_content()

    def test_row_union_failure_has_no_merge_policy(self) -> None:
        from elspeth.tui.widgets.node_detail import NodeDetailPanel

        error = RowUnionFailureReason("row_union_timeout", ("left", "right"), ("left",), timeout_ms=100)
        state: NodeStateInfo = {
            "node_id": "union",
            "plugin_name": "union_rows",
            "node_type": "row_union",
            "status": "failed",
            "error_json": canonical_json(error.to_dict()),
        }
        content = NodeDetailPanel(state).render_content()
        assert "row_union_timeout" in content and "left, right" in content
        assert "100 ms" in content and "Policy:" not in content
        # This same shape still lacks a required discriminator for a coalesce node.
        state["node_type"] = "coalesce"
        with pytest.raises(AuditIntegrityError, match="merge_policy"):
            NodeDetailPanel(state).render_content()

    def test_display_failed_state_coalesce_error(self) -> None:
        """Display details for a failed node state with CoalesceFailureReason."""
        import json

        from elspeth.tui.widgets.node_detail import NodeDetailPanel

        error_dict = {
            "failure_reason": "quorum_not_met",
            "expected_branches": ["path_a", "path_b", "path_c"],
            "branches_arrived": ["path_a"],
            "merge_policy": "nested",
            "timeout_ms": 30000,
        }
        node_state = cast(
            NodeStateInfo,
            {
                "state_id": "state-coalesce",
                "node_id": "coalesce-001",
                "token_id": "token-001",
                "plugin_name": "coalesce",
                "node_type": "coalesce",
                "status": "failed",
                "input_hash": "abc123",
                "output_hash": None,
                "duration_ms": 30000.0,
                "started_at": "2024-01-01T10:00:00Z",
                "completed_at": "2024-01-01T10:00:30Z",
                "error_json": json.dumps(error_dict),
            },
        )

        panel = NodeDetailPanel(node_state)
        content = panel.render_content()

        assert "quorum_not_met" in content
        assert "nested" in content
        assert "path_a, path_b, path_c" in content
        assert "path_a" in content
        assert "30000" in content

    def test_display_coalesce_error_select_branch(self) -> None:
        """Display coalesce error with select_branch field."""
        import json

        from elspeth.tui.widgets.node_detail import NodeDetailPanel

        error_dict = {
            "failure_reason": "select_branch_not_arrived",
            "expected_branches": ["fast", "slow"],
            "branches_arrived": ["slow"],
            "merge_policy": "select",
            "select_branch": "fast",
        }
        node_state = cast(
            NodeStateInfo,
            {
                "state_id": "state-select",
                "node_id": "coalesce-002",
                "token_id": "token-002",
                "plugin_name": "coalesce",
                "node_type": "coalesce",
                "status": "failed",
                "input_hash": "abc123",
                "output_hash": None,
                "duration_ms": 5.0,
                "started_at": "2024-01-01T10:00:00Z",
                "completed_at": "2024-01-01T10:00:00.005Z",
                "error_json": json.dumps(error_dict),
            },
        )

        panel = NodeDetailPanel(node_state)
        content = panel.render_content()

        assert "select_branch_not_arrived" in content
        assert "select" in content
        assert "fast" in content

    def test_display_coalesce_error_minimal(self) -> None:
        """Display coalesce error with only required fields."""
        import json

        from elspeth.tui.widgets.node_detail import NodeDetailPanel

        error_dict = {
            "failure_reason": "late_arrival_after_merge",
            "expected_branches": ["a", "b"],
            "branches_arrived": [],
            "merge_policy": "union",
        }
        node_state = cast(
            NodeStateInfo,
            {
                "state_id": "state-late",
                "node_id": "coalesce-003",
                "token_id": "token-003",
                "plugin_name": "coalesce",
                "node_type": "coalesce",
                "status": "failed",
                "input_hash": "abc123",
                "output_hash": None,
                "duration_ms": 0.0,
                "started_at": "2024-01-01T10:00:00Z",
                "completed_at": "2024-01-01T10:00:00Z",
                "error_json": json.dumps(error_dict),
            },
        )

        panel = NodeDetailPanel(node_state)
        content = panel.render_content()

        assert "late_arrival_after_merge" in content
        assert "union" in content
        # No timeout or select_branch lines
        assert "Timeout" not in content
        assert "Select branch" not in content
