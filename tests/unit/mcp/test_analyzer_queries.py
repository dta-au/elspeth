# tests/unit/mcp/test_analyzer_queries.py
"""Tests for MCP analyzer query and diagnostic functions.

Priority coverage:
  1. explain_token — most complex, critical for debugging
  2. get_failure_context — 150+ lines, primary incident debugging tool
  3. get_run_summary — basic summary with real DB data

All tests use in-memory SQLite with pre-populated audit data via the
real RecorderFactory (no mocks for DB interaction).

Bug focus: nodes table has composite PK (node_id, run_id). Queries joining
through nodes must use BOTH keys to avoid cross-run contamination.

Bug found: dataclass_to_dict does not handle tuples, only lists.
LineageResult stores collections as tuples (tuple[RoutingEvent, ...], etc.),
so explain_token crashes with TypeError when iterating routing_events.
Tests for explain_token that hit this path are marked xfail.
"""

from __future__ import annotations

import json
from typing import Any, cast, get_args

import pytest
from sqlalchemy import select

from elspeth.contracts import (
    CallStatus,
    CallType,
    NodeStateStatus,
    NodeType,
    RoutingMode,
    RunStatus,
    TerminalOutcome,
    TerminalPath,
)
from elspeth.contracts.audit import FIRST_NODE_ATTEMPT, NodeAttempt, TokenRef
from elspeth.contracts.call_data import LLMCallError, RawCallPayload
from elspeth.contracts.enums import CollectorGroupFailureReason, FrameKind
from elspeth.contracts.errors import AuditIntegrityError, ExecutionError, LimiterWaitExceeded, TransformErrorReason
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.sink_effects import SinkEffectAttemptAction, SinkEffectAttemptRequest
from elspeth.core.canonical import canonical_json
from elspeth.core.landscape.collector_group_failure_holds import collector_group_failure_hold_error
from elspeth.core.landscape.data_flow.serialization import record_transform_reason
from elspeth.core.landscape.lineage import explain
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import calls_table, node_states_table, transform_errors_table
from elspeth.mcp.analyzer import LandscapeAnalyzer
from elspeth.mcp.analyzers.diagnostics import get_failure_context
from elspeth.mcp.analyzers.queries import (
    explain_token,
    get_calls,
    get_operation_calls,
    get_sink_effect_history,
    get_token_children,
    list_artifacts,
    list_operations,
    list_rows,
    list_runs,
    list_tokens,
)
from elspeth.mcp.analyzers.reports import get_error_analysis, get_llm_usage_report, get_run_summary
from elspeth.mcp.types import CallStatusValue, CallTypeValue, ErrorResult
from tests.fixtures.landscape import (
    RecorderSetup,
    claim_test_work_item,
    leader_coordination_token,
    leader_member_token,
    make_factory,
    make_landscape_db,
    make_recorder_with_run,
    register_test_node,
)
from tests.unit.core.landscape.test_sink_effect_finalization import _prepared

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _assert_value_fingerprint(fingerprint: dict[str, Any], *, value_type: str) -> None:
    assert set(fingerprint) == {"value_hash", "value_type"}
    assert fingerprint["value_type"] == value_type
    assert isinstance(fingerprint["value_hash"], str)
    assert len(fingerprint["value_hash"]) == 64


def _build_linear_pipeline(
    *,
    run_id: str = "run-1",
    source_node_id: str = "source-1",
    transform_node_id: str = "transform-1",
    sink_node_id: str = "sink-1",
    row_data: dict[str, Any] | None = None,
    complete_run: bool = True,
    complete_token: bool = True,
    fail_transform: bool = False,
) -> dict[str, Any]:
    """Build a simple source -> transform -> sink pipeline with one row.

    Returns a dict with db, factory, run_id, and all entity IDs.
    """
    setup = make_recorder_with_run(
        run_id=run_id,
        source_node_id=source_node_id,
    )
    db = setup.db
    factory = setup.factory

    # Register transform and sink nodes
    register_test_node(
        factory.data_flow,
        run_id,
        transform_node_id,
        node_type=NodeType.TRANSFORM,
        plugin_name="field_mapper",
    )
    register_test_node(
        factory.data_flow,
        run_id,
        sink_node_id,
        node_type=NodeType.SINK,
        plugin_name="csv_sink",
    )

    # Register edges
    edge_1 = factory.data_flow.register_edge(
        source_node_id, transform_node_id, "continue", RoutingMode.MOVE, coordination_token=leader_coordination_token(factory, run_id)
    )
    edge_2 = factory.data_flow.register_edge(
        transform_node_id, sink_node_id, "on_success", RoutingMode.MOVE, coordination_token=leader_coordination_token(factory, run_id)
    )

    # Create row and token
    data = row_data or {"name": "Alice", "amount": 100}
    row, token = factory.data_flow.create_row_with_token(
        source_node_id,
        row_index=0,
        data=data,
        source_row_index=0,
        ingest_sequence=0,
        coordination_token=leader_coordination_token(factory, run_id),
    )

    # Process through transform
    ns = factory.execution.begin_node_state(
        token.token_id, transform_node_id, step_index=1, input_data=data, member_token=leader_coordination_token(factory, run_id).membership
    )

    if fail_transform:
        factory.execution.complete_node_state(
            ns.state_id,
            NodeStateStatus.FAILED,
            duration_ms=50.0,
            error=ExecutionError(exception="deliberately failed", exception_type="TestFailure"),
            member_token=leader_coordination_token(factory, run_id).membership,
        )
    else:
        factory.execution.complete_node_state(
            ns.state_id,
            NodeStateStatus.COMPLETED,
            output_data=data,
            duration_ms=50.0,
            member_token=leader_coordination_token(factory, run_id).membership,
        )
        # Record routing event for the transform->sink edge
        factory.execution.record_routing_event(
            ns.state_id, edge_2.edge_id, RoutingMode.MOVE, member_token=leader_coordination_token(factory, run_id).membership
        )

    if complete_token:
        outcome = TerminalOutcome.FAILURE if fail_transform else TerminalOutcome.SUCCESS
        path = TerminalPath.UNROUTED if fail_transform else TerminalPath.DEFAULT_FLOW
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token.token_id, run_id=run_id),
            outcome=outcome,
            path=path,
            sink_name=None if fail_transform else "csv_sink",
            error_hash="e" * 16 if fail_transform else None,
            coordination_token=leader_coordination_token(factory, run_id),
        )

    if complete_run:
        status = RunStatus.FAILED if fail_transform else RunStatus.COMPLETED
        factory.run_lifecycle.complete_run(status, coordination_token=leader_coordination_token(factory, run_id))

    return {
        "db": db,
        "factory": factory,
        "run_id": run_id,
        "source_node_id": source_node_id,
        "transform_node_id": transform_node_id,
        "sink_node_id": sink_node_id,
        "row": row,
        "token": token,
        "node_state": ns,
        "edge_1": edge_1,
        "edge_2": edge_2,
    }


# ===========================================================================
# list_operations tests
# ===========================================================================


class TestListOperations:
    """Tests for operation filters exposed through the MCP analyzer."""

    def test_operation_call_wire_literals_cover_the_loaded_enums(self) -> None:
        assert set(get_args(CallTypeValue)) == {kind.value for kind in CallType}
        assert set(get_args(CallStatusValue)) == {status.value for status in CallStatus}

    def test_operation_calls_keep_unmeasured_provider_latency_distinct_from_zero_wait(self) -> None:
        p = _build_linear_pipeline(complete_run=False)
        factory = p["factory"]
        leader = leader_coordination_token(factory, p["run_id"])
        operation = factory.execution.begin_operation(p["source_node_id"], "source_load", coordination_token=leader)
        factory.execution.record_operation_call(
            operation.operation_id,
            CallType.LLM,
            CallStatus.ERROR,
            RawCallPayload({"prompt": "test"}),
            error=LLMCallError.from_limiter_refusal(LimiterWaitExceeded("documents", 0.001)),
            latency_ms=None,
            limiter_wait_ms=0.0,
            coordination_token=leader,
        )
        [call] = get_operation_calls(p["db"], factory, operation.operation_id)
        assert (call["latency_ms"], call["limiter_wait_ms"]) == (None, 0.0)
        assert type(call["call_type"]) is str and call["call_type"] == "llm"
        assert type(call["status"]) is str and call["status"] == "error"
        assert "error_json" not in call and "request_ref" not in call and "response_ref" not in call

        report = get_llm_usage_report(p["db"], factory, p["run_id"])
        assert "llm_summary" in report
        [plugin] = report["by_plugin"].values()
        assert plugin["failed"] == 1
        for stats in (plugin, report["llm_summary"]):
            assert stats["total_calls"] == 1
            assert stats["total_latency_ms"] is None
            assert stats["avg_latency_ms"] is None
            assert stats["total_limiter_wait_ms"] == 0.0
            assert stats["avg_limiter_wait_ms"] == 0.0

    def test_llm_averages_use_each_measured_population_across_call_parents(self) -> None:
        p = _build_linear_pipeline(complete_run=False)
        factory, run_id, state = p["factory"], p["run_id"], p["node_state"]
        member = leader_member_token(factory, run_id)
        item = claim_test_work_item(
            factory, member_token=member, token_id=p["token"].token_id, node_id=state.node_id, step_index=state.step_index
        )
        for latency, wait in ((8.0, None), (0.0, 10.0)):
            index = factory.execution.allocate_call_index(state.state_id, member_token=member, work_item=item)
            factory.execution.record_call(
                state.state_id,
                index,
                CallType.LLM,
                CallStatus.SUCCESS,
                RawCallPayload({"prompt": "test"}),
                RawCallPayload({"response": "ok"}),
                latency_ms=latency,
                limiter_wait_ms=wait,
                member_token=member,
                work_item=item,
            )
        leader = leader_coordination_token(factory, run_id)
        operation = factory.execution.begin_operation(p["source_node_id"], "source_load", coordination_token=leader)
        factory.execution.record_operation_call(
            operation.operation_id,
            CallType.LLM,
            CallStatus.ERROR,
            RawCallPayload({"prompt": "test"}),
            error=LLMCallError.from_limiter_refusal(LimiterWaitExceeded("documents", 0.03)),
            limiter_wait_ms=30.0,
            coordination_token=leader,
        )
        report = get_llm_usage_report(p["db"], factory, run_id)
        assert "llm_summary" in report
        summary = report["llm_summary"]
        assert summary["total_calls"] == 3
        assert (summary["total_latency_ms"], summary["avg_latency_ms"]) == (8.0, 4.0)
        transform = report["by_plugin"]["field_mapper"]
        assert transform["successful"] == 2
        assert transform["avg_latency_ms"] == 4.0
        assert transform["avg_limiter_wait_ms"] == 10.0
        assert (summary["total_limiter_wait_ms"], summary["avg_limiter_wait_ms"]) == (40.0, 20.0)

    @pytest.mark.parametrize("parent", ["state", "operation"])
    @pytest.mark.parametrize("report", [False, True], ids=["details", "usage"])
    @pytest.mark.parametrize("invalid_wait", [float("inf"), "invalid-duration"])
    def test_call_readers_reject_invalid_stored_wait(self, parent: str, report: bool, invalid_wait: float | str) -> None:
        p = _build_linear_pipeline(complete_run=False)
        db, factory, run_id = p["db"], p["factory"], p["run_id"]
        operation = factory.execution.begin_operation(
            p["source_node_id"], "source_load", coordination_token=leader_coordination_token(factory, run_id)
        )
        state = p["node_state"]
        insert_call = calls_table.insert().values(
            effect_class="paid",
            settled_at=state.started_at,
            operation_id=operation.operation_id if parent == "operation" else None,
            state_id=state.state_id if parent == "state" else None,
            call_type="llm",
            status="success",
            request_hash="a" * 64,
            created_at=state.started_at,
            latency_ms=2.0,
        )
        with db.write_connection() as conn:
            conn.execute(insert_call.values(call_id="positive", call_index=0, limiter_wait_ms=10.0))
            conn.execute(insert_call.values(call_id="zero", call_index=1, limiter_wait_ms=0.0))
        control = get_llm_usage_report(db, factory, run_id)
        assert "llm_summary" in control and control["llm_summary"]["avg_limiter_wait_ms"] == 5.0

        # SQLite accepts positive infinity and can silently count text as zero in SUM.
        with db.write_connection() as conn:
            conn.exec_driver_sql("UPDATE calls SET limiter_wait_ms = ? WHERE call_id = ?", (invalid_wait, "zero"))
        with pytest.raises(AuditIntegrityError, match="limiter_wait_ms"):
            if report:
                get_llm_usage_report(db, factory, run_id)
            elif parent == "state":
                get_calls(db, factory, state.state_id)
            else:
                get_operation_calls(db, factory, operation.operation_id)

    def test_usage_rejects_nonfinite_sum_of_finite_waits(self) -> None:
        setup = make_recorder_with_run()
        operation = setup.execution.begin_operation(setup.source_node_id, "source_load", coordination_token=setup.coordination_token)
        for status in (CallStatus.SUCCESS, CallStatus.ERROR):
            setup.execution.record_operation_call(
                operation.operation_id,
                CallType.LLM,
                status,
                RawCallPayload({"prompt": "test"}),
                limiter_wait_ms=1e308,
                coordination_token=setup.coordination_token,
            )
        with pytest.raises(AuditIntegrityError, match="limiter_wait_ms"):
            get_llm_usage_report(setup.db, setup.factory, setup.run_id)

    def test_runtime_preflight_filter_returns_runtime_preflight_operations(self) -> None:
        """Runtime-written operation types must remain queryable through MCP."""
        p = _build_linear_pipeline(transform_node_id="llm-transform")
        operation = p["factory"].execution.begin_operation(
            "llm-transform", "runtime_preflight", coordination_token=leader_coordination_token(p["factory"], p["run_id"])
        )

        rows = list_operations(
            p["db"],
            p["factory"],
            p["run_id"],
            operation_type="runtime_preflight",
        )

        assert [row["operation_id"] for row in rows] == [operation.operation_id]
        assert rows[0]["operation_type"] == "runtime_preflight"
        assert rows[0]["sink_effect_id"] is None


def test_list_artifacts_maps_explicit_producer_and_publication_evidence() -> None:
    p = _build_linear_pipeline()
    with fenced_leader_transaction(
        p["db"].engine,
        token=leader_coordination_token(p["factory"], p["run_id"]),
        window_seconds=300,
        verb="seed_artifact_query",
    ) as conn:
        artifact = p["factory"].execution.artifacts.register_artifact(
            run_id=p["run_id"],
            state_id=p["node_state"].state_id,
            sink_node_id=p["sink_node_id"],
            artifact_type="file",
            path="/output/result.csv",
            content_hash="a" * 64,
            size_bytes=1,
            conn=conn,
        )

    rows = list_artifacts(p["db"], p["factory"], p["run_id"])

    assert rows == [
        {
            "artifact_id": artifact.artifact_id,
            "run_id": p["run_id"],
            "sink_node_id": p["sink_node_id"],
            "producer_kind": "node_state",
            "produced_by_state_id": p["node_state"].state_id,
            "sink_effect_id": None,
            "artifact_type": "file",
            "path_or_uri": "/output/result.csv",
            "content_hash": "a" * 64,
            "size_bytes": 1,
            "idempotency_key": None,
            "publication_performed": True,
            "publication_evidence_kind": "legacy_returned",
            "created_at": artifact.created_at.isoformat(),
        }
    ]


def test_get_sink_effect_history_exposes_recovery_state_without_provider_bodies() -> None:
    db = make_landscape_db()
    try:
        factory = make_factory(db)
        effect, _members, lease = _prepared(factory, count=1, replacing_target=True)
        attempt = factory.execution.sink_effects.begin_attempt(
            SinkEffectAttemptRequest(
                effect_id=effect.effect_id,
                member_ordinal=None,
                generation=lease.generation,
                action=SinkEffectAttemptAction.COMMIT,
                call_kind=CallType.FILESYSTEM,
                request_hash="f" * 64,
            ),
            coordination_token=leader_coordination_token(factory, effect.run_id),
        )
        lost = factory.execution.sink_effects.mark_response_lost(
            attempt.attempt_id, coordination_token=leader_coordination_token(factory, effect.run_id)
        )

        history = get_sink_effect_history(db, factory, effect.effect_id)

        assert history is not None
        assert history["effect"]["state"] == "in_flight"
        assert history["effect"]["lease_owner"] == lease.owner
        assert history["effect"]["predecessor_effect_id"] is None
        assert history["member_progress"] == {"prepared": 1}
        assert history["uncertain_member_ordinals"] == []
        assert history["response_lost_attempts"] == 1
        assert history["operator_guidance"].startswith("Do not retry publication speculatively")
        assert history["attempts"][0]["state"] == "response_lost"
        assert history["attempts"][0]["evidence_hash"] == lost.evidence_hash
        assert "evidence_json" not in history["attempts"][0]
        assert "target_json" not in history["effect"]
        assert "plan_json" not in history["effect"]
    finally:
        db.close()


# ===========================================================================
# explain_token tests — via underlying explain() function
# ===========================================================================


class TestListTokensLineagePath:
    """Pins list_tokens' lineage_path projection and derived legacy names (ruling 21)."""

    def test_forward_lineage_reports_siblings_in_emission_order(self) -> None:
        from elspeth.core.landscape.schema import token_parents_table

        setup = make_recorder_with_run()
        row, parent = setup.data_flow.create_row_with_token(
            setup.source_node_id, 0, {}, source_row_index=0, ingest_sequence=0, coordination_token=setup.coordination_token
        )
        for ordinal, token_id in enumerate(("z", "a", "m")):
            setup.data_flow.create_token(row.row_id, token_id=token_id, coordination_token=setup.coordination_token)
            with setup.db.engine.begin() as conn:
                conn.execute(
                    token_parents_table.insert().values(
                        run_id=setup.run_id, parent_token_id=parent.token_id, token_id=token_id, ordinal=ordinal
                    )
                )
        children = get_token_children(setup.db, setup.factory, parent.token_id)
        assert [(child["child_token_id"], child["ordinal"]) for child in children] == [("z", 0), ("a", 1), ("m", 2)]

    def test_list_tokens_projects_lineage_path_and_derived_names(self) -> None:
        setup = make_recorder_with_run(run_id="run-fork-lineage", source_node_id="src")
        db, factory, run_id = setup.db, setup.factory, setup.run_id

        row, _initial_token = factory.data_flow.create_row_with_token(
            "src",
            row_index=0,
            data={"x": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, run_id),
        )
        factory.data_flow.create_token(
            row.row_id,
            lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-1", member_key="path_a"),),
            coordination_token=leader_coordination_token(factory, run_id),
        )

        records = list_tokens(db, factory, run_id=run_id, row_id=None, limit=50)
        fork_children = [r for r in records if r["lineage_path"]]
        assert fork_children, "fork run must project frames"
        for record in fork_children:
            frame = record["lineage_path"][0]
            assert frame["depth"] == 0
            assert frame["kind"] == "fork"
            # ruling 21 (ratified): legacy names stay on the wire, DERIVED from the path.
            assert record["branch_name"] == frame["member_key"]
            assert record["fork_group_id"] == frame["group_id"]
            assert record["expand_group_id"] is None
            assert "join_group_id" in record


class TestExplainTokenLineage:
    """Tests for explain_token lineage via the underlying explain() function.

    The MCP explain_token() wrapper calls dataclass_to_dict() which has a bug:
    it does not convert tuples, only lists. Since LineageResult uses tuples
    for all collections, explain_token() crashes with TypeError on any result
    that has routing_events, node_states, etc.

    These tests exercise the underlying explain() to verify lineage correctness,
    and separately test explain_token() to document the conversion bug.
    """

    def test_explain_by_token_id_returns_lineage(self) -> None:
        """explain() returns LineageResult with correct token and source row."""
        p = _build_linear_pipeline()
        result = explain(p["factory"].query, p["factory"].data_flow, p["run_id"], token_id=p["token"].token_id)

        assert result is not None
        assert result.token.token_id == p["token"].token_id
        assert result.source_row.row_id == p["row"].row_id
        assert len(result.node_states) == 1
        assert result.node_states[0].status == NodeStateStatus.COMPLETED
        assert result.outcome is not None
        assert result.outcome.outcome == TerminalOutcome.SUCCESS
        assert result.outcome.path == TerminalPath.DEFAULT_FLOW

    def test_explain_by_row_id_resolves_token(self) -> None:
        """explain() resolves token from row_id when one terminal token exists."""
        p = _build_linear_pipeline()
        result = explain(p["factory"].query, p["factory"].data_flow, p["run_id"], row_id=p["row"].row_id)

        assert result is not None
        assert result.token.token_id == p["token"].token_id

    def test_explain_returns_none_for_nonexistent_token(self) -> None:
        """explain() returns None for a token_id that does not exist."""
        p = _build_linear_pipeline()
        result = explain(p["factory"].query, p["factory"].data_flow, p["run_id"], token_id="nonexistent-token")

        assert result is None

    def test_explain_returns_none_for_nonexistent_row(self) -> None:
        """explain() returns None for a row_id with no outcomes."""
        p = _build_linear_pipeline()
        result = explain(p["factory"].query, p["factory"].data_flow, p["run_id"], row_id="nonexistent-row")

        assert result is None

    def test_explain_includes_routing_events(self) -> None:
        """explain() includes routing events for the token."""
        p = _build_linear_pipeline()
        result = explain(p["factory"].query, p["factory"].data_flow, p["run_id"], token_id=p["token"].token_id)

        assert result is not None
        assert len(result.routing_events) == 1
        assert result.routing_events[0].mode == RoutingMode.MOVE

    def test_explain_includes_calls(self) -> None:
        """explain() includes external calls made during processing."""
        p = _build_linear_pipeline(complete_run=False)
        state_id = p["node_state"].state_id

        audit_member = leader_member_token(p["factory"], p["run_id"])
        audit_item = claim_test_work_item(
            p["factory"],
            member_token=audit_member,
            token_id=p["token"].token_id,
            node_id=p["node_state"].node_id,
            step_index=p["node_state"].step_index,
        )
        call_index = p["factory"].execution.allocate_call_index(state_id, member_token=audit_member, work_item=audit_item)
        p["factory"].execution.record_call(
            state_id,
            call_index,
            CallType.LLM,
            CallStatus.SUCCESS,
            RawCallPayload({"prompt": "test"}),
            RawCallPayload({"response": "ok"}),
            latency_ms=100.0,
            limiter_wait_ms=17.5,
            member_token=audit_member,
            work_item=audit_item,
        )
        p["factory"].scheduler.mark_terminal(
            member_token=audit_member, work_item_id=audit_item.work_item_id, expected_lease_owner=audit_member.worker_id
        )
        p["factory"].run_lifecycle.complete_run(
            RunStatus.COMPLETED, coordination_token=leader_coordination_token(p["factory"], p["run_id"])
        )

        result = explain(p["factory"].query, p["factory"].data_flow, p["run_id"], token_id=p["token"].token_id)

        assert result is not None
        assert len(result.calls) == 1
        assert result.calls[0].call_type == CallType.LLM
        assert result.calls[0].latency_ms == 100.0
        assert result.calls[0].limiter_wait_ms == 17.5
        [call] = get_calls(p["db"], p["factory"], state_id)
        assert (call["latency_ms"], call["limiter_wait_ms"]) == (100.0, 17.5)

    def test_explain_includes_transform_errors(self) -> None:
        """explain() includes transform errors for the token."""
        setup = make_recorder_with_run(run_id="run-terr", source_node_id="src")
        factory, run_id = setup.factory, setup.run_id

        register_test_node(factory.data_flow, run_id, "xform", node_type=NodeType.TRANSFORM, plugin_name="mapper")

        _row, token = factory.data_flow.create_row_with_token(
            "src",
            row_index=0,
            data={"x": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, run_id),
        )

        ns = factory.execution.begin_node_state(
            token.token_id, "xform", step_index=1, input_data={"x": 1}, member_token=leader_coordination_token(factory, run_id).membership
        )
        error_reason: TransformErrorReason = {"reason": "validation_failed", "message": "division by zero"}
        factory.execution.complete_node_state(
            ns.state_id,
            NodeStateStatus.FAILED,
            error=error_reason,
            duration_ms=5.0,
            member_token=leader_coordination_token(factory, run_id).membership,
        )

        error_member = leader_member_token(factory, run_id)
        error_item = claim_test_work_item(factory, member_token=error_member, token_id=token.token_id, node_id="xform")
        factory.data_flow.record_transform_error(
            ref=TokenRef(token_id=token.token_id, run_id=run_id),
            transform_id="xform",
            row_data={"x": 1},
            error_details=error_reason,
            destination="quarantine",
            member_token=error_member,
            work_item=error_item,
        )
        factory.scheduler.mark_terminal(
            member_token=error_member, work_item_id=error_item.work_item_id, expected_lease_owner=error_member.worker_id
        )
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token.token_id, run_id=run_id),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.QUARANTINED_AT_SOURCE,
            error_hash="b" * 16,
            coordination_token=leader_coordination_token(factory, run_id),
        )
        factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=leader_coordination_token(factory, run_id))

        result = explain(factory.query, factory.data_flow, run_id, token_id=token.token_id)

        assert result is not None
        assert len(result.transform_errors) == 1
        assert result.transform_errors[0].transform_id == "xform"

    def test_explain_raises_for_neither_token_nor_row(self) -> None:
        """explain() raises ValueError when neither token_id nor row_id given."""
        p = _build_linear_pipeline()
        with pytest.raises(ValueError, match="Must provide either token_id or row_id"):
            explain(p["factory"].query, p["factory"].data_flow, p["run_id"])


class TestExplainTokenMCPWrapper:
    """Tests for the explain_token() MCP wrapper function.

    BUG: dataclass_to_dict() in formatters.py does not handle tuples.
    LineageResult uses tuple[RoutingEvent, ...], tuple[NodeState, ...], etc.
    When routing_events is non-empty, explain_token crashes with TypeError
    because it tries event["mode"] on a RoutingEvent dataclass (not a dict).
    """

    def test_explain_token_returns_none_for_nonexistent_token(self) -> None:
        """explain_token returns None when token does not exist (no conversion)."""
        p = _build_linear_pipeline()
        result = explain_token(p["db"], p["factory"], p["run_id"], token_id="nonexistent")

        assert result is None

    def test_explain_token_returns_none_for_nonexistent_row(self) -> None:
        """explain_token returns None when row has no outcomes."""
        p = _build_linear_pipeline()
        result = explain_token(p["db"], p["factory"], p["run_id"], row_id="nonexistent")

        assert result is None

    def test_explain_token_with_routing_events(self) -> None:
        """explain_token converts tuple[RoutingEvent, ...] to list of dicts."""
        p = _build_linear_pipeline()
        result = explain_token(p["db"], p["factory"], p["run_id"], token_id=p["token"].token_id)

        assert result is not None
        assert isinstance(result["routing_events"], list)

    def test_explain_token_works_without_routing_events(self) -> None:
        """explain_token succeeds when routing_events is empty (no conversion needed).

        With no routing events, the tuple is empty so the iteration in
        explain_token's for loop body is never reached, avoiding the crash.
        """
        # Build pipeline where transform fails (no routing event recorded)
        p = _build_linear_pipeline(run_id="no-route-run", fail_transform=True)
        result = explain_token(p["db"], p["factory"], "no-route-run", token_id=p["token"].token_id)

        assert result is not None
        assert result["divert_summary"] is None


# ===========================================================================
# get_failure_context tests
# ===========================================================================


class TestGetFailureContext:
    """Tests for get_failure_context -- the primary incident debugging tool."""

    def test_returns_error_for_nonexistent_run(self) -> None:
        """get_failure_context returns error dict for unknown run_id."""
        setup = make_recorder_with_run(run_id="existing-run")
        result = get_failure_context(setup.db, setup.factory, "nonexistent-run")

        assert "error" in result
        error_result = cast(ErrorResult, result)
        assert "not found" in error_result["error"]

    def test_empty_failure_context_for_clean_run(self) -> None:
        """get_failure_context returns empty lists when run has no failures."""
        p = _build_linear_pipeline(run_id="clean-run")
        result = get_failure_context(p["db"], p["factory"], "clean-run")

        assert "error" not in result
        assert result["run_id"] == "clean-run"
        assert result["run_status"] == "completed"
        assert result["failed_node_states"] == []
        assert result["transform_errors"] == []
        assert result["validation_errors"] == []
        assert result["patterns"]["failure_count"] == 0
        assert result["patterns"]["has_retries"] is False

    def test_failure_context_with_failed_node_states(self) -> None:
        """get_failure_context returns failed node states with plugin info."""
        p = _build_linear_pipeline(run_id="fail-run", fail_transform=True)
        result = get_failure_context(p["db"], p["factory"], "fail-run")

        assert "error" not in result
        assert result["run_status"] == "failed"
        assert len(result["failed_node_states"]) == 1

        failed = result["failed_node_states"][0]
        assert failed["token_id"] == p["token"].token_id
        assert failed["plugin"] == "field_mapper"
        assert failed["type"] == "transform"
        assert failed["attempt"] == 0

    def test_failure_context_with_transform_errors(self) -> None:
        """get_failure_context includes transform error details with plugin name."""
        setup = make_recorder_with_run(run_id="terr-run", source_node_id="src")
        db, factory = setup.db, setup.factory

        register_test_node(factory.data_flow, "terr-run", "xform", node_type=NodeType.TRANSFORM, plugin_name="llm_classifier")

        _row, token = factory.data_flow.create_row_with_token(
            "src",
            row_index=0,
            data={"text": "hello"},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "terr-run"),
        )

        ns = factory.execution.begin_node_state(
            token.token_id,
            "xform",
            step_index=1,
            input_data={"text": "hello"},
            member_token=leader_coordination_token(factory, "terr-run").membership,
        )
        error_reason: TransformErrorReason = {"reason": "llm_call_failed", "error": "timeout"}
        factory.execution.complete_node_state(
            ns.state_id,
            NodeStateStatus.FAILED,
            error=error_reason,
            duration_ms=5000.0,
            member_token=leader_coordination_token(factory, "terr-run").membership,
        )

        error_member = leader_member_token(factory, "terr-run")
        error_item = claim_test_work_item(factory, member_token=error_member, token_id=token.token_id, node_id="xform")
        factory.data_flow.record_transform_error(
            ref=TokenRef(token_id=token.token_id, run_id="terr-run"),
            transform_id="xform",
            row_data={"text": "hello"},
            error_details=error_reason,
            destination="quarantine",
            member_token=error_member,
            work_item=error_item,
        )
        factory.scheduler.mark_terminal(
            member_token=error_member, work_item_id=error_item.work_item_id, expected_lease_owner=error_member.worker_id
        )
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token.token_id, run_id="terr-run"),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.QUARANTINED_AT_SOURCE,
            error_hash="c" * 16,
            coordination_token=leader_coordination_token(factory, "terr-run"),
        )
        factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=leader_coordination_token(factory, "terr-run"))

        result = get_failure_context(db, factory, "terr-run")

        assert "error" not in result
        assert len(result["transform_errors"]) == 1
        te = result["transform_errors"][0]
        assert te["plugin"] == "llm_classifier"
        assert te["details"] is not None
        assert te["details"]["reason"] == "llm_call_failed"
        assert result["patterns"]["transform_error_count"] == 1

    def test_failure_context_with_validation_errors(self) -> None:
        """get_failure_context includes validation errors with plugin name."""
        setup = make_recorder_with_run(run_id="verr-run", source_node_id="src")
        db, factory = setup.db, setup.factory

        factory.data_flow.record_validation_error(
            "src",
            {"bad_field": None},
            "required field missing",
            "observed",
            "quarantine",
            coordination_token=leader_coordination_token(factory, "verr-run"),
        )
        factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader_coordination_token(factory, "verr-run"))

        result = get_failure_context(db, factory, "verr-run")

        assert "error" not in result
        assert len(result["validation_errors"]) == 1
        ve = result["validation_errors"][0]
        assert ve["plugin"] == "source"
        assert ve["sample_data"] is not None
        assert result["patterns"]["validation_error_count"] == 1

    def test_failure_context_detects_retries(self) -> None:
        """get_failure_context sets has_retries=True when any attempt > 0."""
        setup = make_recorder_with_run(run_id="retry-run", source_node_id="src")
        db, factory = setup.db, setup.factory

        register_test_node(factory.data_flow, "retry-run", "xform", node_type=NodeType.TRANSFORM, plugin_name="flaky")

        _row, token = factory.data_flow.create_row_with_token(
            "src",
            row_index=0,
            data={"x": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "retry-run"),
        )

        # Attempt 0: failed (initial)
        ns0 = factory.execution.begin_node_state(
            token.token_id,
            "xform",
            step_index=1,
            input_data={"x": 1},
            attempt=FIRST_NODE_ATTEMPT,
            member_token=leader_coordination_token(factory, "retry-run").membership,
        )
        factory.execution.complete_node_state(
            ns0.state_id,
            NodeStateStatus.FAILED,
            duration_ms=10.0,
            error=ExecutionError(exception="test_failure", exception_type="TestFailure"),
            member_token=leader_coordination_token(factory, "retry-run").membership,
        )

        # Attempt 1: failed (first retry)
        ns1 = factory.execution.begin_node_state(
            token.token_id,
            "xform",
            step_index=1,
            input_data={"x": 1},
            attempt=NodeAttempt(number=1, claim_first=0),
            member_token=leader_coordination_token(factory, "retry-run").membership,
        )
        factory.execution.complete_node_state(
            ns1.state_id,
            NodeStateStatus.FAILED,
            duration_ms=10.0,
            error=ExecutionError(exception="test_failure", exception_type="TestFailure"),
            member_token=leader_coordination_token(factory, "retry-run").membership,
        )

        # Attempt 2: failed (second retry — triggers has_retries detection)
        ns2 = factory.execution.begin_node_state(
            token.token_id,
            "xform",
            step_index=1,
            input_data={"x": 1},
            attempt=NodeAttempt(number=2, claim_first=0),
            member_token=leader_coordination_token(factory, "retry-run").membership,
        )
        factory.execution.complete_node_state(
            ns2.state_id,
            NodeStateStatus.FAILED,
            duration_ms=10.0,
            error=ExecutionError(exception="test_failure", exception_type="TestFailure"),
            member_token=leader_coordination_token(factory, "retry-run").membership,
        )

        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token.token_id, run_id="retry-run"),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.UNROUTED,
            error_hash="d" * 16,
            coordination_token=leader_coordination_token(factory, "retry-run"),
        )
        factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=leader_coordination_token(factory, "retry-run"))

        result = get_failure_context(db, factory, "retry-run")

        assert "error" not in result
        assert [state["attempt"] for state in result["failed_node_states"]] == [2]
        assert result["patterns"]["has_retries"] is True  # FailureContextReport variant
        assert result["patterns"]["failure_count"] == 1

    def test_failure_context_drops_a_failure_replaced_by_a_successful_resume(self) -> None:
        p = _build_linear_pipeline(fail_transform=True, complete_token=False, complete_run=False)
        factory, run_id, token_id = p["factory"], p["run_id"], p["token"].token_id
        leader = leader_coordination_token(factory, run_id)
        resumed = factory.execution.begin_node_state(
            token_id,
            p["transform_node_id"],
            step_index=1,
            input_data={"name": "Alice", "amount": 100},
            attempt=NodeAttempt.begins_claim(1),
            member_token=leader.membership,
        )
        factory.execution.complete_node_state(
            resumed.state_id, NodeStateStatus.COMPLETED, output_data={"ok": True}, duration_ms=1.0, member_token=leader.membership
        )
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token_id, run_id=run_id),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="csv_sink",
            coordination_token=leader,
        )
        factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader)
        result = get_failure_context(p["db"], factory, run_id)
        assert "error" not in result
        assert result["failed_node_states"] == []
        assert result["patterns"]["failure_count"] == 0

    def test_failure_context_detects_first_retry(self) -> None:
        """has_retries is True when only the first retry (attempt=1) exists."""
        setup = make_recorder_with_run(run_id="first-retry-run", source_node_id="src")
        db, factory = setup.db, setup.factory

        register_test_node(factory.data_flow, "first-retry-run", "xform", node_type=NodeType.TRANSFORM, plugin_name="flaky")

        _row, token = factory.data_flow.create_row_with_token(
            "src",
            row_index=0,
            data={"x": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "first-retry-run"),
        )

        # Attempt 0: initial try
        ns0 = factory.execution.begin_node_state(
            token.token_id,
            "xform",
            step_index=1,
            input_data={"x": 1},
            attempt=FIRST_NODE_ATTEMPT,
            member_token=leader_coordination_token(factory, "first-retry-run").membership,
        )
        factory.execution.complete_node_state(
            ns0.state_id,
            NodeStateStatus.FAILED,
            duration_ms=10.0,
            error=ExecutionError(exception="test_failure", exception_type="TestFailure"),
            member_token=leader_coordination_token(factory, "first-retry-run").membership,
        )

        # Attempt 1: first retry — this alone should trigger has_retries
        ns1 = factory.execution.begin_node_state(
            token.token_id,
            "xform",
            step_index=1,
            input_data={"x": 1},
            attempt=NodeAttempt(number=1, claim_first=0),
            member_token=leader_coordination_token(factory, "first-retry-run").membership,
        )
        factory.execution.complete_node_state(
            ns1.state_id,
            NodeStateStatus.FAILED,
            duration_ms=10.0,
            error=ExecutionError(exception="test_failure", exception_type="TestFailure"),
            member_token=leader_coordination_token(factory, "first-retry-run").membership,
        )

        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token.token_id, run_id="first-retry-run"),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.UNROUTED,
            error_hash="e" * 16,
            coordination_token=leader_coordination_token(factory, "first-retry-run"),
        )
        factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=leader_coordination_token(factory, "first-retry-run"))

        result = get_failure_context(db, factory, "first-retry-run")

        assert result["patterns"]["has_retries"] is True  # type: ignore[typeddict-item]  # FailureContextReport variant

    def test_failure_context_has_retries_false_for_single_attempt(self) -> None:
        """has_retries is False when all failures are attempt 0 (no retries)."""
        p = _build_linear_pipeline(run_id="no-retry-run", fail_transform=True)
        result = get_failure_context(p["db"], p["factory"], "no-retry-run")

        assert "error" not in result
        assert result["patterns"]["has_retries"] is False

    def test_failure_context_uses_composite_key_for_nodes_join(self) -> None:
        """Verify get_failure_context joins nodes with BOTH (node_id, run_id).

        This is the critical composite PK test. We create two runs in the
        same DB with the same node_id but different plugin_names. If the
        join only uses node_id, the plugin_name could come from the wrong run.
        """
        # Create a shared DB with two runs
        setup = make_recorder_with_run(run_id="run-X", source_node_id="src")
        db, factory = setup.db, setup.factory

        # Run X: xform is "llm_classifier"
        register_test_node(factory.data_flow, "run-X", "xform", node_type=NodeType.TRANSFORM, plugin_name="llm_classifier")

        _row_x, token_x = factory.data_flow.create_row_with_token(
            "src",
            row_index=0,
            data={"x": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "run-X"),
        )

        ns_x = factory.execution.begin_node_state(
            token_x.token_id,
            "xform",
            step_index=1,
            input_data={"x": 1},
            member_token=leader_coordination_token(factory, "run-X").membership,
        )
        factory.execution.complete_node_state(
            ns_x.state_id,
            NodeStateStatus.FAILED,
            duration_ms=10.0,
            error=ExecutionError(exception="test_failure", exception_type="TestFailure"),
            member_token=leader_coordination_token(factory, "run-X").membership,
        )
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token_x.token_id, run_id="run-X"),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.UNROUTED,
            error_hash="e" * 16,
            coordination_token=leader_coordination_token(factory, "run-X"),
        )
        factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=leader_coordination_token(factory, "run-X"))

        # Run Y: same node_id "xform" but different plugin "field_mapper"
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-Y")
        register_test_node(factory.data_flow, "run-Y", "src", node_type=NodeType.SOURCE, plugin_name="source")
        register_test_node(factory.data_flow, "run-Y", "xform", node_type=NodeType.TRANSFORM, plugin_name="field_mapper")

        _row_y, token_y = factory.data_flow.create_row_with_token(
            "src",
            row_index=0,
            data={"y": 2},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "run-Y"),
        )

        ns_y = factory.execution.begin_node_state(
            token_y.token_id,
            "xform",
            step_index=1,
            input_data={"y": 2},
            member_token=leader_coordination_token(factory, "run-Y").membership,
        )
        factory.execution.complete_node_state(
            ns_y.state_id,
            NodeStateStatus.FAILED,
            duration_ms=20.0,
            error=ExecutionError(exception="test_failure", exception_type="TestFailure"),
            member_token=leader_coordination_token(factory, "run-Y").membership,
        )
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token_y.token_id, run_id="run-Y"),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.UNROUTED,
            error_hash="f" * 16,
            coordination_token=leader_coordination_token(factory, "run-Y"),
        )
        factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=leader_coordination_token(factory, "run-Y"))

        # Query run-X failure context
        result_x = get_failure_context(db, factory, "run-X")
        assert "error" not in result_x
        assert len(result_x["failed_node_states"]) == 1
        # The plugin name MUST be from run-X, not run-Y
        assert result_x["failed_node_states"][0]["plugin"] == "llm_classifier"

        # Query run-Y failure context
        result_y = get_failure_context(db, factory, "run-Y")
        assert "error" not in result_y
        assert len(result_y["failed_node_states"]) == 1
        assert result_y["failed_node_states"][0]["plugin"] == "field_mapper"

    def test_failure_context_composite_key_transform_errors(self) -> None:
        """Verify transform_errors join uses composite key (node_id, run_id).

        Same setup as composite key test for node_states, but verifying
        the transform_errors -> nodes outerjoin uses both keys.
        """
        setup = make_recorder_with_run(run_id="run-P", source_node_id="src")
        db, factory = setup.db, setup.factory

        # Run P: xform is "slow_transform"
        register_test_node(factory.data_flow, "run-P", "xform", node_type=NodeType.TRANSFORM, plugin_name="slow_transform")
        _row_p, token_p = factory.data_flow.create_row_with_token(
            "src",
            row_index=0,
            data={"p": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "run-P"),
        )
        error_reason: TransformErrorReason = {"reason": "retry_timeout"}
        error_member = leader_member_token(factory, "run-P")
        error_item = claim_test_work_item(factory, member_token=error_member, token_id=token_p.token_id, node_id="xform")
        factory.data_flow.record_transform_error(
            ref=TokenRef(token_id=token_p.token_id, run_id="run-P"),
            transform_id="xform",
            row_data={"p": 1},
            error_details=error_reason,
            destination="quarantine",
            member_token=error_member,
            work_item=error_item,
        )
        factory.scheduler.mark_terminal(
            member_token=error_member, work_item_id=error_item.work_item_id, expected_lease_owner=error_member.worker_id
        )
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token_p.token_id, run_id="run-P"),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.QUARANTINED_AT_SOURCE,
            error_hash="a" * 16,
            coordination_token=leader_coordination_token(factory, "run-P"),
        )
        factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=leader_coordination_token(factory, "run-P"))

        # Run Q: same node_id "xform" but "fast_transform"
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-Q")
        register_test_node(factory.data_flow, "run-Q", "src", node_type=NodeType.SOURCE, plugin_name="source")
        register_test_node(factory.data_flow, "run-Q", "xform", node_type=NodeType.TRANSFORM, plugin_name="fast_transform")
        _row_q, token_q = factory.data_flow.create_row_with_token(
            "src",
            row_index=0,
            data={"q": 2},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "run-Q"),
        )
        error_reason_q: TransformErrorReason = {"reason": "invalid_input"}
        error_member = leader_member_token(factory, "run-Q")
        error_item = claim_test_work_item(factory, member_token=error_member, token_id=token_q.token_id, node_id="xform")
        factory.data_flow.record_transform_error(
            ref=TokenRef(token_id=token_q.token_id, run_id="run-Q"),
            transform_id="xform",
            row_data={"q": 2},
            error_details=error_reason_q,
            destination="quarantine",
            member_token=error_member,
            work_item=error_item,
        )
        factory.scheduler.mark_terminal(
            member_token=error_member, work_item_id=error_item.work_item_id, expected_lease_owner=error_member.worker_id
        )
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token_q.token_id, run_id="run-Q"),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.QUARANTINED_AT_SOURCE,
            error_hash="b" * 16,
            coordination_token=leader_coordination_token(factory, "run-Q"),
        )
        factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=leader_coordination_token(factory, "run-Q"))

        result_p = get_failure_context(db, factory, "run-P")
        assert len(result_p["transform_errors"]) == 1  # type: ignore[typeddict-item]  # FailureContextReport variant
        assert result_p["transform_errors"][0]["plugin"] == "slow_transform"  # type: ignore[typeddict-item]  # FailureContextReport variant

        result_q = get_failure_context(db, factory, "run-Q")
        assert len(result_q["transform_errors"]) == 1  # type: ignore[typeddict-item]  # FailureContextReport variant
        assert result_q["transform_errors"][0]["plugin"] == "fast_transform"  # type: ignore[typeddict-item]  # FailureContextReport variant

    def test_failure_context_limit_parameter(self) -> None:
        """get_failure_context respects the limit parameter."""
        setup = make_recorder_with_run(run_id="limit-run", source_node_id="src")
        db, factory = setup.db, setup.factory

        register_test_node(factory.data_flow, "limit-run", "xform", node_type=NodeType.TRANSFORM, plugin_name="mapper")

        # Create 5 rows, all failing
        for i in range(5):
            _row, token = factory.data_flow.create_row_with_token(
                "src",
                row_index=i,
                data={"i": i},
                source_row_index=i,
                ingest_sequence=i,
                coordination_token=leader_coordination_token(factory, "limit-run"),
            )
            ns = factory.execution.begin_node_state(
                token.token_id,
                "xform",
                step_index=1,
                input_data={"i": i},
                member_token=leader_coordination_token(factory, "limit-run").membership,
            )
            factory.execution.complete_node_state(
                ns.state_id,
                NodeStateStatus.FAILED,
                duration_ms=10.0,
                error=ExecutionError(exception="test_failure", exception_type="TestFailure"),
                member_token=leader_coordination_token(factory, "limit-run").membership,
            )
            factory.data_flow.record_token_outcome_leader(
                ref=TokenRef(token_id=token.token_id, run_id="limit-run"),
                outcome=TerminalOutcome.FAILURE,
                path=TerminalPath.UNROUTED,
                error_hash="a" * 16,
                coordination_token=leader_coordination_token(factory, "limit-run"),
            )

        factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=leader_coordination_token(factory, "limit-run"))

        result = get_failure_context(db, factory, "limit-run", limit=2)

        assert "error" not in result
        assert len(result["failed_node_states"]) == 2
        assert result["patterns"]["failure_count"] == 2

    def test_failure_context_plugins_failing_pattern(self) -> None:
        """get_failure_context identifies which plugins are failing."""
        setup = make_recorder_with_run(run_id="pattern-run", source_node_id="src")
        db, factory = setup.db, setup.factory

        register_test_node(factory.data_flow, "pattern-run", "xform-a", node_type=NodeType.TRANSFORM, plugin_name="mapper")
        register_test_node(factory.data_flow, "pattern-run", "xform-b", node_type=NodeType.TRANSFORM, plugin_name="classifier")

        # Fail in xform-a
        _row0, token0 = factory.data_flow.create_row_with_token(
            "src",
            row_index=0,
            data={"i": 0},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "pattern-run"),
        )
        ns0 = factory.execution.begin_node_state(
            token0.token_id,
            "xform-a",
            step_index=1,
            input_data={"i": 0},
            member_token=leader_coordination_token(factory, "pattern-run").membership,
        )
        factory.execution.complete_node_state(
            ns0.state_id,
            NodeStateStatus.FAILED,
            duration_ms=10.0,
            error=ExecutionError(exception="test_failure", exception_type="TestFailure"),
            member_token=leader_coordination_token(factory, "pattern-run").membership,
        )
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token0.token_id, run_id="pattern-run"),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.UNROUTED,
            error_hash="a" * 16,
            coordination_token=leader_coordination_token(factory, "pattern-run"),
        )

        # Fail in xform-b
        _row1, token1 = factory.data_flow.create_row_with_token(
            "src",
            row_index=1,
            data={"i": 1},
            source_row_index=1,
            ingest_sequence=1,
            coordination_token=leader_coordination_token(factory, "pattern-run"),
        )
        ns1 = factory.execution.begin_node_state(
            token1.token_id,
            "xform-b",
            step_index=2,
            input_data={"i": 1},
            member_token=leader_coordination_token(factory, "pattern-run").membership,
        )
        factory.execution.complete_node_state(
            ns1.state_id,
            NodeStateStatus.FAILED,
            duration_ms=10.0,
            error=ExecutionError(exception="test_failure", exception_type="TestFailure"),
            member_token=leader_coordination_token(factory, "pattern-run").membership,
        )
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token1.token_id, run_id="pattern-run"),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.UNROUTED,
            error_hash="b" * 16,
            coordination_token=leader_coordination_token(factory, "pattern-run"),
        )

        factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=leader_coordination_token(factory, "pattern-run"))

        result = get_failure_context(db, factory, "pattern-run")

        assert "error" not in result
        assert result["patterns"]["failure_count"] == 2
        plugins = sorted(result["patterns"]["plugins_failing"])
        assert plugins == ["classifier", "mapper"]


# ===========================================================================
# get_run_summary tests
# ===========================================================================


class TestGetRunSummary:
    """Tests for get_run_summary -- summary statistics for a run."""

    def test_summary_for_completed_run(self) -> None:
        """get_run_summary returns correct counts for a completed run."""
        p = _build_linear_pipeline(run_id="summary-run")
        result = get_run_summary(p["db"], p["factory"], "summary-run")

        assert "error" not in result
        assert result["run_id"] == "summary-run"
        assert result["status"] == "completed"
        assert result["counts"]["rows"] == 1
        assert result["counts"]["tokens"] == 1
        assert result["counts"]["nodes"] == 3  # source + transform + sink
        assert result["counts"]["node_states"] == 1
        assert result["errors"]["validation"] == 0
        assert result["errors"]["transform"] == 0
        assert result["errors"]["total"] == 0
        assert result["counts"]["collector_groups_failed"] == 0
        distribution = {(entry["outcome"], entry["path"], entry["completed"]): entry["count"] for entry in result["outcome_distribution"]}
        assert distribution[(TerminalOutcome.SUCCESS.value, TerminalPath.DEFAULT_FLOW.value, True)] == 1

    def test_summary_counts_structural_collector_failure_separately_from_row_errors(self) -> None:
        """A failed group with no arrived members is visible without inflating row errors."""
        setup = make_recorder_with_run(run_id="collector-summary-run", source_node_id="collector-summary-source")
        register_test_node(
            setup.factory.data_flow,
            setup.run_id,
            "collector-summary-node",
            node_type=NodeType.COLLECTOR,
            plugin_name="collector",
        )
        _row, token = setup.factory.data_flow.create_row_with_token(
            setup.source_node_id,
            row_index=0,
            data={"value": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=setup.coordination_token,
        )
        group_id = setup.factory.data_flow.record_empty_expansion(
            TokenRef(token_id=token.token_id, run_id=setup.run_id),
            member_token=setup.coordination_token.membership,
        )
        setup.factory.execution.complete_collector_failure(
            coordination_token=setup.coordination_token,
            group_id=group_id,
            collector_node_id="collector-summary-node",
            failure_reason=CollectorGroupFailureReason.EMPTY_EXPANSION,
            flush_state_id=None,
            flush_error=None,
            flush_duration_ms=None,
            member_holds=(),
            hold_error=collector_group_failure_hold_error(
                group_id=group_id, failure_reason=CollectorGroupFailureReason.EMPTY_EXPANSION, lost_members=()
            ),
        )

        result = get_run_summary(setup.db, setup.factory, setup.run_id)

        assert "error" not in result
        assert result["counts"]["collector_groups_failed"] == 1
        # G counts groups; no member token failed, so no error total moves.
        assert result["errors"]["collector_group"] == 0
        assert result["errors"]["total"] == 0

    def test_summary_token_count_is_run_scoped(self) -> None:
        """Tokens owned by another run must not be counted in the target run."""
        p = _build_linear_pipeline(run_id="summary-target-run")
        db = p["db"]
        factory = p["factory"]
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="summary-other-run")
        register_test_node(
            factory.data_flow,
            "summary-other-run",
            "other-source",
            node_type=NodeType.SOURCE,
            plugin_name="other-source",
        )
        _other_row, _initial_token = factory.data_flow.create_row_with_token(
            "other-source",
            row_index=0,
            data={"name": "Bob"},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "summary-other-run"),
        )

        result = get_run_summary(db, factory, "summary-target-run")

        assert "error" not in result
        assert result["counts"]["tokens"] == 1

    def test_summary_counts_runtime_preflight_operations(self) -> None:
        """Runtime preflight operations must appear in the summary breakdown."""
        setup = _build_linear_pipeline(
            run_id="summary-preflight-run",
            source_node_id="source-0",
            transform_node_id="llm-transform",
            sink_node_id="sink-0",
        )
        setup["factory"].execution.begin_operation(
            "source-0", "source_load", coordination_token=leader_coordination_token(setup["factory"], "summary-preflight-run")
        )
        setup["factory"].execution.begin_operation(
            "sink-0", "sink_write", coordination_token=leader_coordination_token(setup["factory"], "summary-preflight-run")
        )
        setup["factory"].execution.begin_operation(
            "llm-transform", "runtime_preflight", coordination_token=leader_coordination_token(setup["factory"], "summary-preflight-run")
        )

        result = get_run_summary(setup["db"], setup["factory"], "summary-preflight-run")

        assert "error" not in result
        assert result["counts"]["operations"] == 3
        assert result["counts"]["source_loads"] == 1
        assert result["counts"]["sink_writes"] == 1
        assert result["counts"]["runtime_preflights"] == 1

    def test_summary_for_nonexistent_run(self) -> None:
        """get_run_summary returns error for unknown run_id."""
        setup = make_recorder_with_run()
        result = get_run_summary(setup.db, setup.factory, "nonexistent")

        assert "error" in result

    def test_summary_counts_errors_correctly(self) -> None:
        """get_run_summary counts both validation and transform errors."""
        setup = make_recorder_with_run(run_id="err-run", source_node_id="src")
        db, factory = setup.db, setup.factory

        register_test_node(factory.data_flow, "err-run", "xform", node_type=NodeType.TRANSFORM, plugin_name="mapper")

        # Record a validation error
        factory.data_flow.record_validation_error(
            "src",
            {"bad": "data"},
            "missing field",
            "observed",
            "quarantine",
            coordination_token=leader_coordination_token(factory, "err-run"),
        )

        # Record a transform error
        _row, token = factory.data_flow.create_row_with_token(
            "src",
            row_index=0,
            data={"x": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "err-run"),
        )
        error_reason: TransformErrorReason = {"reason": "api_error"}
        error_member = leader_member_token(factory, "err-run")
        error_item = claim_test_work_item(factory, member_token=error_member, token_id=token.token_id, node_id="xform")
        factory.data_flow.record_transform_error(
            ref=TokenRef(token_id=token.token_id, run_id="err-run"),
            transform_id="xform",
            row_data={"x": 1},
            error_details=error_reason,
            destination="quarantine",
            member_token=error_member,
            work_item=error_item,
        )
        factory.scheduler.mark_terminal(
            member_token=error_member, work_item_id=error_item.work_item_id, expected_lease_owner=error_member.worker_id
        )
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token.token_id, run_id="err-run"),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.QUARANTINED_AT_SOURCE,
            error_hash="a" * 16,
            coordination_token=leader_coordination_token(factory, "err-run"),
        )
        factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader_coordination_token(factory, "err-run"))

        result = get_run_summary(db, factory, "err-run")

        assert "error" not in result
        assert result["errors"]["validation"] == 1
        assert result["errors"]["transform"] == 1
        assert result["errors"]["total"] == 2

    def test_summary_counts_a_token_once_when_a_resumed_attempt_rewrote_its_error(self) -> None:
        """Two attempts' rows for N tokens count N transform errors, not 2N."""
        db, factory = _record_two_attempts_per_token("two-attempt-summary-run", tokens=3)

        result = get_run_summary(db, factory, "two-attempt-summary-run")

        assert "error" not in result
        assert result["errors"]["transform"] == 3
        assert result["errors"]["total"] == 3

    def test_list_rows_exposes_source_local_and_ingest_identity(self) -> None:
        setup = make_recorder_with_run(run_id="multi-source-rows", source_node_id="orders")
        db = setup.db
        factory = setup.factory
        register_test_node(factory.data_flow, "multi-source-rows", "refunds", node_type=NodeType.SOURCE, plugin_name="csv")

        factory.data_flow.create_row_with_token(
            "refunds",
            row_index=0,
            data={"kind": "refund"},
            row_id="row-refunds",
            source_row_index=0,
            ingest_sequence=1,
            coordination_token=leader_coordination_token(factory, "multi-source-rows"),
        )
        factory.data_flow.create_row_with_token(
            "orders",
            row_index=0,
            data={"kind": "order"},
            row_id="row-orders",
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "multi-source-rows"),
        )

        rows = list_rows(db, factory, "multi-source-rows")

        assert [row["row_id"] for row in rows] == ["row-orders", "row-refunds"]
        assert rows[0]["source_node_id"] == "orders"
        assert rows[0]["row_index"] == 0
        assert rows[0]["source_row_index"] == 0
        assert rows[0]["ingest_sequence"] == 0
        assert rows[1]["source_node_id"] == "refunds"
        assert rows[1]["row_index"] == 0
        assert rows[1]["source_row_index"] == 0
        assert rows[1]["ingest_sequence"] == 1

    def test_list_operations_accepts_runtime_preflight_filter(self) -> None:
        setup = make_recorder_with_run(run_id="preflight-ops", source_node_id="source-0")
        operation = setup.factory.execution.begin_operation(
            "source-0", "runtime_preflight", coordination_token=leader_coordination_token(setup.factory, "preflight-ops")
        )

        rows = list_operations(setup.db, setup.factory, "preflight-ops", operation_type="runtime_preflight")

        assert [row["operation_id"] for row in rows] == [operation.operation_id]
        assert rows[0]["operation_type"] == "runtime_preflight"

    def test_summary_outcome_distribution(self) -> None:
        """get_run_summary returns correct outcome distribution for mixed outcomes."""
        setup = make_recorder_with_run(run_id="dist-run", source_node_id="src")
        db, factory = setup.db, setup.factory

        register_test_node(factory.data_flow, "dist-run", "xform", node_type=NodeType.TRANSFORM, plugin_name="mapper")
        register_test_node(factory.data_flow, "dist-run", "sink", node_type=NodeType.SINK, plugin_name="csv_sink")

        # Row 0: completed
        _row0, token0 = factory.data_flow.create_row_with_token(
            "src",
            row_index=0,
            data={"i": 0},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "dist-run"),
        )
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token0.token_id, run_id="dist-run"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="csv_sink",
            coordination_token=leader_coordination_token(factory, "dist-run"),
        )

        # Row 1: quarantined
        _row1, token1 = factory.data_flow.create_row_with_token(
            "src",
            row_index=1,
            data={"i": 1},
            source_row_index=1,
            ingest_sequence=1,
            coordination_token=leader_coordination_token(factory, "dist-run"),
        )
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token1.token_id, run_id="dist-run"),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.QUARANTINED_AT_SOURCE,
            error_hash="b" * 16,
            coordination_token=leader_coordination_token(factory, "dist-run"),
        )

        # Row 2: completed
        _row2, token2 = factory.data_flow.create_row_with_token(
            "src",
            row_index=2,
            data={"i": 2},
            source_row_index=2,
            ingest_sequence=2,
            coordination_token=leader_coordination_token(factory, "dist-run"),
        )
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token2.token_id, run_id="dist-run"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="csv_sink",
            coordination_token=leader_coordination_token(factory, "dist-run"),
        )

        # Row 3: routed_on_error (DIVERT path) — elspeth-5069612f3c new outcome.
        # MCP must surface ROUTED_ON_ERROR as its own outcome_distribution
        # bucket; it does not collapse into the legacy "routed" bucket.
        _row3, token3 = factory.data_flow.create_row_with_token(
            "src",
            row_index=3,
            data={"i": 3},
            source_row_index=3,
            ingest_sequence=3,
            coordination_token=leader_coordination_token(factory, "dist-run"),
        )
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token3.token_id, run_id="dist-run"),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.ON_ERROR_ROUTED,
            sink_name="csv_sink",
            error_hash="c" * 16,
            coordination_token=leader_coordination_token(factory, "dist-run"),
        )

        factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader_coordination_token(factory, "dist-run"))

        result = get_run_summary(db, factory, "dist-run")

        assert "error" not in result
        distribution = {(entry["outcome"], entry["path"], entry["completed"]): entry["count"] for entry in result["outcome_distribution"]}
        assert distribution[(TerminalOutcome.SUCCESS.value, TerminalPath.DEFAULT_FLOW.value, True)] == 2
        assert distribution[(TerminalOutcome.FAILURE.value, TerminalPath.QUARANTINED_AT_SOURCE.value, True)] == 1
        # MCP surfaces the full ADR-019 pair rather than collapsing routing
        # provenance into a legacy single-axis bucket.
        assert distribution[(TerminalOutcome.FAILURE.value, TerminalPath.ON_ERROR_ROUTED.value, True)] == 1

    def test_summary_avg_state_duration(self) -> None:
        """get_run_summary returns average node state duration."""
        p = _build_linear_pipeline(run_id="dur-run")
        result = get_run_summary(p["db"], p["factory"], "dur-run")

        assert "error" not in result
        # Pipeline has one node state with duration_ms=50.0
        assert result["avg_state_duration_ms"] == 50.0


# ===========================================================================
# list_runs tests (basic query coverage)
# ===========================================================================


class TestListRuns:
    """Tests for list_runs -- basic run listing."""

    def test_list_runs_returns_all(self) -> None:
        """list_runs returns runs in the database."""
        setup = make_recorder_with_run(run_id="list-run-1")
        factory = setup.factory
        factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader_coordination_token(factory, "list-run-1"))

        result = list_runs(setup.db, factory)

        assert len(result) == 1
        assert result[0]["run_id"] == "list-run-1"
        assert result[0]["status"] == "completed"

    def test_list_runs_filters_by_status(self) -> None:
        """list_runs filters by status when provided."""
        setup = make_recorder_with_run(run_id="filter-run")
        factory = setup.factory
        factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=leader_coordination_token(factory, "filter-run"))

        # Should find it with "failed" filter
        result = list_runs(setup.db, factory, status="failed")
        assert len(result) == 1

        # Should not find it with "completed" filter
        result = list_runs(setup.db, factory, status="completed")
        assert len(result) == 0

    def test_list_runs_invalid_status_raises(self) -> None:
        """list_runs raises ValueError for invalid status."""
        setup = make_recorder_with_run()

        with pytest.raises(ValueError, match="Invalid status"):
            list_runs(setup.db, setup.factory, status="bogus")


# ===========================================================================
# Tier 1 corruption guard tests
# ===========================================================================


def _delete_node(db: Any, run_id: str, node_id: str) -> None:
    """Directly delete a node row to simulate Tier 1 audit corruption.

    Disables FK enforcement temporarily — real corruption doesn't follow FK
    rules. Operates at the raw driver level: ``PRAGMA foreign_keys`` is a
    silent no-op inside a transaction, and under the write-intent begin
    discipline every ``db.connection()`` transaction begins explicitly, so the
    toggle must run in driver autocommit.
    """
    raw = db.engine.raw_connection()
    try:
        driver = raw.driver_connection
        assert driver is not None
        driver.execute("PRAGMA foreign_keys = OFF")
        try:
            driver.execute("DELETE FROM nodes WHERE node_id = ? AND run_id = ?", (node_id, run_id))
            driver.commit()
        finally:
            driver.execute("PRAGMA foreign_keys = ON")
    finally:
        raw.close()


class TestFailureContextCorruptionGuards:
    """Tier 1 corruption guards in get_failure_context.

    These tests simulate audit database corruption by deleting node rows
    after creating valid pipeline data. The analyzer must raise
    AuditIntegrityError instead of silently producing degraded reports.

    Bugs: elspeth-2da5ab21dc, elspeth-b3556eb237
    """

    def test_missing_node_for_failed_state_raises(self) -> None:
        """Failed node_state referencing a deleted node must raise, not silently drop."""
        p = _build_linear_pipeline(run_id="corrupt-ns", fail_transform=True)
        _delete_node(p["db"], "corrupt-ns", p["transform_node_id"])

        with pytest.raises(AuditIntegrityError, match=r"Tier-1 corruption.*node_states"):
            get_failure_context(p["db"], p["factory"], "corrupt-ns")

    def test_missing_node_for_transform_error_raises(self) -> None:
        """Transform error referencing a deleted node must raise, not emit plugin=None."""
        setup = make_recorder_with_run(run_id="corrupt-te", source_node_id="src")
        db, factory = setup.db, setup.factory

        register_test_node(factory.data_flow, "corrupt-te", "xform", node_type=NodeType.TRANSFORM, plugin_name="mapper")

        _row, token = factory.data_flow.create_row_with_token(
            "src",
            row_index=0,
            data={"x": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "corrupt-te"),
        )
        error_reason: TransformErrorReason = {"reason": "test_error"}
        error_member = leader_member_token(factory, "corrupt-te")
        error_item = claim_test_work_item(factory, member_token=error_member, token_id=token.token_id, node_id="xform")
        factory.data_flow.record_transform_error(
            ref=TokenRef(token_id=token.token_id, run_id="corrupt-te"),
            transform_id="xform",
            row_data={"x": 1},
            error_details=error_reason,
            destination="quarantine",
            member_token=error_member,
            work_item=error_item,
        )
        factory.scheduler.mark_terminal(
            member_token=error_member, work_item_id=error_item.work_item_id, expected_lease_owner=error_member.worker_id
        )
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token.token_id, run_id="corrupt-te"),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.QUARANTINED_AT_SOURCE,
            error_hash="a" * 16,
            coordination_token=leader_coordination_token(factory, "corrupt-te"),
        )
        factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=leader_coordination_token(factory, "corrupt-te"))

        _delete_node(db, "corrupt-te", "xform")

        with pytest.raises(AuditIntegrityError, match=r"Tier-1 corruption.*transform_errors"):
            get_failure_context(db, factory, "corrupt-te")

    def test_missing_node_for_validation_error_raises(self) -> None:
        """Validation error with node_id but deleted node must raise."""
        setup = make_recorder_with_run(run_id="corrupt-ve", source_node_id="src")
        db, factory = setup.db, setup.factory

        factory.data_flow.record_validation_error(
            "src",
            {"bad": "data"},
            "missing field",
            "observed",
            "quarantine",
            coordination_token=leader_coordination_token(factory, "corrupt-ve"),
        )
        factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader_coordination_token(factory, "corrupt-ve"))

        _delete_node(db, "corrupt-ve", "src")

        with pytest.raises(AuditIntegrityError, match=r"Tier-1 corruption.*validation_errors"):
            get_failure_context(db, factory, "corrupt-ve")

    def test_clean_run_still_works(self) -> None:
        """Corruption guards don't break normal operation."""
        p = _build_linear_pipeline(run_id="clean-guard", fail_transform=True)
        result = get_failure_context(p["db"], p["factory"], "clean-guard")

        assert "error" not in result
        assert result["patterns"]["failure_count"] == 1
        assert result["failed_node_states"][0]["plugin"] == "field_mapper"


class TestErrorAnalysisCorruptionGuard:
    """Tier 1 corruption guard in get_error_analysis.

    Bug: elspeth-71f25623b2
    """

    def test_missing_node_for_transform_error_raises(self) -> None:
        """Transform error grouped with plugin=None must raise, not emit None bucket."""
        setup = make_recorder_with_run(run_id="corrupt-ea", source_node_id="src")
        db, factory = setup.db, setup.factory

        register_test_node(factory.data_flow, "corrupt-ea", "xform", node_type=NodeType.TRANSFORM, plugin_name="mapper")

        _row, token = factory.data_flow.create_row_with_token(
            "src",
            row_index=0,
            data={"x": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "corrupt-ea"),
        )
        error_reason: TransformErrorReason = {"reason": "test_error"}
        error_member = leader_member_token(factory, "corrupt-ea")
        error_item = claim_test_work_item(factory, member_token=error_member, token_id=token.token_id, node_id="xform")
        factory.data_flow.record_transform_error(
            ref=TokenRef(token_id=token.token_id, run_id="corrupt-ea"),
            transform_id="xform",
            row_data={"x": 1},
            error_details=error_reason,
            destination="quarantine",
            member_token=error_member,
            work_item=error_item,
        )
        factory.scheduler.mark_terminal(
            member_token=error_member, work_item_id=error_item.work_item_id, expected_lease_owner=error_member.worker_id
        )
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token.token_id, run_id="corrupt-ea"),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.QUARANTINED_AT_SOURCE,
            error_hash="a" * 16,
            coordination_token=leader_coordination_token(factory, "corrupt-ea"),
        )
        factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=leader_coordination_token(factory, "corrupt-ea"))

        _delete_node(db, "corrupt-ea", "xform")

        # The guard's count is COUNT(DISTINCT token_id), so it names tokens, not rows.
        with pytest.raises(AuditIntegrityError, match=r"Tier-1 corruption: transform_errors for 1 token\(s\) reference"):
            get_error_analysis(db, factory, "corrupt-ea")

    def test_missing_node_raises_even_when_its_token_did_not_fail(self) -> None:
        """The guard reads EVERY transform_errors row, not only the ones the count keeps.

        The counts keep only the error that decided a terminally failed token.
        An orphaned row whose token was delivered after a resumed retry is
        still Tier-1 corruption, and gating the guard on the count would let it
        vanish silently.
        """
        setup = make_recorder_with_run(run_id="corrupt-delivered", source_node_id="src")
        db, factory = setup.db, setup.factory
        register_test_node(factory.data_flow, "corrupt-delivered", "xform", node_type=NodeType.TRANSFORM, plugin_name="mapper")
        _row, token = factory.data_flow.create_row_with_token(
            "src",
            row_index=0,
            data={"x": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "corrupt-delivered"),
        )
        error_reason: TransformErrorReason = {"reason": "test_error"}
        error_member = leader_member_token(factory, "corrupt-delivered")
        error_item = claim_test_work_item(factory, member_token=error_member, token_id=token.token_id, node_id="xform")
        factory.data_flow.record_transform_error(
            ref=TokenRef(token_id=token.token_id, run_id="corrupt-delivered"),
            transform_id="xform",
            row_data={"x": 1},
            error_details=error_reason,
            destination="discard",
            member_token=error_member,
            work_item=error_item,
        )
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token.token_id, run_id="corrupt-delivered"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="output",
            coordination_token=leader_coordination_token(factory, "corrupt-delivered"),
        )
        control = get_error_analysis(db, factory, "corrupt-delivered")
        assert "error" not in control
        assert control["transform_errors"]["total"] == 0, "control: the delivered token is not a failure"

        _delete_node(db, "corrupt-delivered", "xform")

        with pytest.raises(AuditIntegrityError, match=r"Tier-1 corruption: transform_errors for 1 token\(s\) reference"):
            get_error_analysis(db, factory, "corrupt-delivered")

    def test_an_orphan_in_another_run_does_not_fail_this_runs_analysis(self) -> None:
        """The guard scans the analysed run's transform_errors only.

        One audit database holds many runs. An orphaned row in one run is that
        run's corruption. It must not make every other run's error analysis
        raise.
        """
        corrupt = make_recorder_with_run(run_id="orphan-run", source_node_id="src")
        clean = make_recorder_with_run(run_id="clean-neighbour-run", source_node_id="src", db=corrupt.db)
        for setup in (corrupt, clean):
            run_id, factory = setup.run_id, setup.factory
            register_test_node(factory.data_flow, run_id, "xform", node_type=NodeType.TRANSFORM, plugin_name="mapper")
            _row, token = factory.data_flow.create_row_with_token(
                "src",
                row_index=0,
                data={"x": 1},
                source_row_index=0,
                ingest_sequence=0,
                coordination_token=leader_coordination_token(factory, run_id),
            )
            error_reason: TransformErrorReason = {"reason": "test_error"}
            error_member = leader_member_token(factory, run_id)
            error_item = claim_test_work_item(factory, member_token=error_member, token_id=token.token_id, node_id="xform")
            factory.data_flow.record_transform_error(
                ref=TokenRef(token_id=token.token_id, run_id=run_id),
                transform_id="xform",
                row_data={"x": 1},
                error_details=error_reason,
                destination="discard",
                member_token=error_member,
                work_item=error_item,
            )
            factory.data_flow.record_token_outcome_leader(
                ref=TokenRef(token_id=token.token_id, run_id=run_id),
                outcome=TerminalOutcome.FAILURE,
                path=TerminalPath.QUARANTINED_AT_SOURCE,
                error_hash="a" * 16,
                coordination_token=leader_coordination_token(factory, run_id),
            )

        _delete_node(corrupt.db, "orphan-run", "xform")
        with pytest.raises(AuditIntegrityError, match=r"Tier-1 corruption: transform_errors for 1 token\(s\) reference"):
            get_error_analysis(corrupt.db, corrupt.factory, "orphan-run")

        result = get_error_analysis(clean.db, clean.factory, "clean-neighbour-run")

        assert "error" not in result
        assert result["transform_errors"]["total"] == 1
        assert result["transform_errors"]["by_transform"] == [{"transform_plugin": "mapper", "count": 1}]

    def test_clean_error_analysis_still_works(self) -> None:
        """Corruption guard doesn't break normal error analysis."""
        setup = make_recorder_with_run(run_id="clean-ea", source_node_id="src")
        db, factory = setup.db, setup.factory

        register_test_node(factory.data_flow, "clean-ea", "xform", node_type=NodeType.TRANSFORM, plugin_name="mapper")

        _row, token = factory.data_flow.create_row_with_token(
            "src",
            row_index=0,
            data={"x": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "clean-ea"),
        )
        error_reason: TransformErrorReason = {"reason": "test_error"}
        error_member = leader_member_token(factory, "clean-ea")
        error_item = claim_test_work_item(factory, member_token=error_member, token_id=token.token_id, node_id="xform")
        factory.data_flow.record_transform_error(
            ref=TokenRef(token_id=token.token_id, run_id="clean-ea"),
            transform_id="xform",
            row_data={"x": 1},
            error_details=error_reason,
            destination="quarantine",
            member_token=error_member,
            work_item=error_item,
        )
        factory.scheduler.mark_terminal(
            member_token=error_member, work_item_id=error_item.work_item_id, expected_lease_owner=error_member.worker_id
        )
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token.token_id, run_id="clean-ea"),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.QUARANTINED_AT_SOURCE,
            error_hash="a" * 16,
            coordination_token=leader_coordination_token(factory, "clean-ea"),
        )
        factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=leader_coordination_token(factory, "clean-ea"))

        result = get_error_analysis(db, factory, "clean-ea")

        assert "error" not in result
        assert result["transform_errors"]["total"] == 1
        assert result["transform_errors"]["by_transform"][0]["transform_plugin"] == "mapper"

    def test_error_analysis_counts_a_token_once_when_a_resumed_attempt_rewrote_its_error(self) -> None:
        """Two attempts' rows for N tokens count N per transform and in the total, not 2N."""
        db, factory = _record_two_attempts_per_token("two-attempt-ea-run", tokens=3)

        result = get_error_analysis(db, factory, "two-attempt-ea-run")

        assert "error" not in result
        assert result["transform_errors"]["total"] == 3
        assert result["transform_errors"]["by_transform"] == [{"transform_plugin": "mapper", "count": 3}]


def _record_two_attempts_per_token(run_id: str, *, tokens: int) -> tuple[Any, Any]:
    """A run whose ``tokens`` tokens each own TWO transform_errors rows at one node.

    That is what a crash after the error write followed by a resumed attempt
    leaves (elspeth-5887fb7928 E8): ``transform_errors`` has no
    ``(token_id, transform_id)`` uniqueness.
    """
    setup = make_recorder_with_run(run_id=run_id, source_node_id="src")
    db, factory = setup.db, setup.factory
    register_test_node(factory.data_flow, run_id, "xform", node_type=NodeType.TRANSFORM, plugin_name="mapper")
    member = leader_member_token(factory, run_id)
    error_reason: TransformErrorReason = {"reason": "api_error"}
    for index in range(tokens):
        _row, token = factory.data_flow.create_row_with_token(
            "src",
            row_index=index,
            data={"x": index},
            source_row_index=index,
            ingest_sequence=index,
            coordination_token=leader_coordination_token(factory, run_id),
        )
        work_item = claim_test_work_item(factory, member_token=member, token_id=token.token_id, node_id="xform")
        for _attempt in range(2):
            factory.data_flow.record_transform_error(
                ref=TokenRef(token_id=token.token_id, run_id=run_id),
                transform_id="xform",
                row_data={"x": index},
                error_details=error_reason,
                destination="quarantine",
                member_token=member,
                work_item=work_item,
            )
        # The second attempt failed too and routed the token to its on_error sink.
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token.token_id, run_id=run_id),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.ON_ERROR_ROUTED,
            sink_name="quarantine",
            error_hash="a" * 16,
            coordination_token=leader_coordination_token(factory, run_id),
        )
    factory.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=leader_coordination_token(factory, run_id))
    with db.connection() as conn:
        rows = conn.execute(select(transform_errors_table.c.error_id).where(transform_errors_table.c.run_id == run_id)).all()
    assert len(rows) == 2 * tokens, "control: both attempts' rows are in the audit trail"
    return db, factory


class TestExplainTokenErrorHandling:
    """LandscapeAnalyzer.explain_token input validation and error handling.

    Bug: elspeth-4e410d1fbf
    """

    def test_neither_token_nor_row_returns_error(self) -> None:
        """explain_token returns ErrorResult when neither token_id nor row_id given."""
        setup = make_recorder_with_run(run_id="et-err")
        factory = setup.factory
        factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader_coordination_token(factory, "et-err"))

        # Use the analyzer facade directly (not the underlying function)
        analyzer = LandscapeAnalyzer.__new__(LandscapeAnalyzer)
        analyzer._db = setup.db
        analyzer._factory = factory

        result = analyzer.explain_token("et-err")

        assert "error" in result
        error_result = cast(ErrorResult, result)
        assert "Must provide either token_id or row_id" in error_result["error"]

    def test_ambiguous_row_returns_error(self) -> None:
        """explain_token returns ErrorResult for row with multiple terminal tokens."""
        setup = make_recorder_with_run(run_id="et-ambig", source_node_id="src")
        db, factory = setup.db, setup.factory

        register_test_node(factory.data_flow, "et-ambig", "sink-a", node_type=NodeType.SINK, plugin_name="sink_a")
        register_test_node(factory.data_flow, "et-ambig", "sink-b", node_type=NodeType.SINK, plugin_name="sink_b")

        row, token_a = factory.data_flow.create_row_with_token(
            "src",
            row_index=0,
            data={"x": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "et-ambig"),
        )
        token_b = factory.data_flow.create_token(row.row_id, coordination_token=leader_coordination_token(factory, "et-ambig"))
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token_a.token_id, run_id="et-ambig"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="sink_a",
            coordination_token=leader_coordination_token(factory, "et-ambig"),
        )
        factory.data_flow.record_token_outcome_leader(
            ref=TokenRef(token_id=token_b.token_id, run_id="et-ambig"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="sink_b",
            coordination_token=leader_coordination_token(factory, "et-ambig"),
        )
        factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader_coordination_token(factory, "et-ambig"))

        analyzer = LandscapeAnalyzer.__new__(LandscapeAnalyzer)
        analyzer._db = db
        analyzer._factory = factory

        result = analyzer.explain_token("et-ambig", row_id=row.row_id)

        assert "error" in result


class TestQueryDuplicateColumns:
    """Regression test for elspeth-fc7e25384c: query() silently drops duplicate columns."""

    def test_duplicate_column_names_rejected(self) -> None:
        """query() must reject SQL that produces duplicate column names.

        dict(zip(columns, values)) silently drops earlier values for
        duplicate keys — silent data loss in the audit surface.
        """
        from elspeth.mcp.analyzers.queries import query

        setup = make_recorder_with_run(run_id="dup-col")
        factory = setup.factory
        factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader_coordination_token(factory, "dup-col"))

        # Self-join produces duplicate column names (e.g., run_id, run_id)
        sql = "SELECT a.run_id, b.run_id FROM runs a, runs b WHERE a.run_id = b.run_id"

        with pytest.raises(ValueError, match="duplicate column names"):
            query(setup.db, factory, sql)

    def test_aliased_columns_work(self) -> None:
        """Aliased columns (no duplicates) should work fine."""
        from elspeth.mcp.analyzers.queries import query

        setup = make_recorder_with_run(run_id="alias-col")
        factory = setup.factory
        factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader_coordination_token(factory, "alias-col"))

        sql = "SELECT a.run_id AS a_run_id, b.run_id AS b_run_id FROM runs a, runs b WHERE a.run_id = b.run_id"
        results = query(setup.db, factory, sql)
        assert len(results) == 1
        assert "a_run_id" in results[0]
        assert "b_run_id" in results[0]


class TestQueryResultLimit:
    """Regression coverage for bounded raw MCP query results."""

    def test_query_rejects_non_integer_limit(self) -> None:
        """Tier-3 boundary: a caller-controlled non-int limit is rejected before any DB work."""
        from elspeth.mcp.analyzers.queries import query

        setup = make_recorder_with_run(run_id="bad-limit")
        with pytest.raises(TypeError, match="query limit must be integer"):
            query(setup.db, setup.factory, "SELECT 1", limit="50")  # type: ignore[arg-type]

    def test_query_uses_fetchmany_not_fetchall(self) -> None:
        """Raw query must not materialize every selected row before limiting."""
        from elspeth.mcp.analyzers.queries import query

        closed: list[bool] = []

        class FakeResult:
            def keys(self) -> list[str]:
                return ["value"]

            def fetchall(self) -> list[tuple[int]]:
                raise AssertionError("query() must use fetchmany(limit), not fetchall()")

            def fetchmany(self, size: int) -> list[tuple[int]]:
                assert size == 2
                return [(1,), (2,)]

            def close(self) -> None:
                closed.append(True)

        class FakeConnection:
            from types import SimpleNamespace

            dialect = SimpleNamespace(name="sqlite")

            def __enter__(self) -> FakeConnection:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def execute(self, _statement: object, _params: dict[str, object]) -> FakeResult:
                return FakeResult()

        class FakeDB:
            def read_only_connection(self) -> FakeConnection:
                return FakeConnection()

        results = query(cast(Any, FakeDB()), cast(Any, object()), "SELECT value FROM rows", limit=2)

        assert results == [{"value": 1}, {"value": 2}]
        assert closed == [True]


# ===========================================================================
# get_node_states include_context tests
# ===========================================================================


def _record_non_canonical_transform_failure() -> tuple[RecorderSetup, dict[str, object]]:
    setup = make_recorder_with_run()
    transform_id = register_test_node(setup.data_flow, setup.run_id, "batch")
    leader = setup.coordination_token
    member = leader.membership
    data = {"x": 1}
    _, token = setup.data_flow.create_row_with_token(
        setup.source_node_id, 0, data, source_row_index=0, ingest_sequence=0, coordination_token=leader
    )
    item = claim_test_work_item(setup.factory, member_token=member, token_id=token.token_id, node_id=transform_id, step_index=1)
    state = setup.execution.begin_node_state(token.token_id, transform_id, 1, data, member_token=member)
    recorded = record_transform_reason({"reason": "batch_failed", "elapsed_seconds": float("nan")})
    envelope = json.loads(recorded.text)
    assert set(envelope) == {"__non_canonical__", "representation", "serialization_error", "reason"}
    assert envelope["reason"] == "batch_failed"

    setup.execution.complete_node_state(
        state.state_id, NodeStateStatus.FAILED, duration_ms=1.0, error=recorded.reason, recorded_reason=recorded, member_token=member
    )
    ref = TokenRef(token_id=token.token_id, run_id=setup.run_id)
    setup.data_flow.record_transform_error(
        ref=ref,
        transform_id=transform_id,
        row_data=data,
        error_details=recorded.reason,
        recorded_reason=recorded,
        destination="discard",
        member_token=member,
        work_item=item,
    )
    setup.factory.scheduler.mark_terminal(member_token=member, work_item_id=item.work_item_id, expected_lease_owner=member.worker_id)
    setup.data_flow.record_token_outcome_leader(
        ref=ref,
        outcome=TerminalOutcome.FAILURE,
        path=TerminalPath.QUARANTINED_AT_SOURCE,
        error_hash=recorded.digest[:16],
        coordination_token=leader,
    )
    setup.run_lifecycle.complete_run(RunStatus.FAILED, coordination_token=leader)
    return setup, envelope


class TestNonCanonicalTransformFailure:
    @pytest.mark.parametrize("reader", ["errors", "failure_context", "analysis", "node_states"])
    @pytest.mark.parametrize(
        "damaged",
        [
            '{"reason":"batch_failed","__non_canonical__":true,"representation":"private evidence"}',
            '{"reason":"batch_failed","detail":{"__evidence_redacted__":"depth","path":"$.other"}}',
            '{"reason":"batch_failed","reason":"api_error"}',
            '{"reason":"unknown_verdict"}',
            '{"reason":"batch_failed","elapsed_seconds":1.0}',
            "",
            None,
        ],
        ids=["envelope", "marker-path", "duplicate", "category", "number", "empty", "null"],
    )
    def test_refuses_corrupt_recorded_failure(self, reader: str, damaged: str | None) -> None:
        from elspeth.mcp.analyzers.queries import get_errors, get_node_states

        setup, _ = _record_non_canonical_transform_failure()
        if reader == "node_states":
            update = node_states_table.update().where(node_states_table.c.run_id == setup.run_id).values(error_json=damaged)
        else:
            update = (
                transform_errors_table.update().where(transform_errors_table.c.run_id == setup.run_id).values(error_details_json=damaged)
            )
        with setup.db.write_connection() as conn:
            assert conn.execute(update).rowcount == 1

        with pytest.raises(AuditIntegrityError) as refused:
            if reader == "node_states":
                get_node_states(setup.db, setup.factory, setup.run_id, include_context=True)
            elif reader == "errors":
                get_errors(setup.db, setup.factory, setup.run_id, error_type="transform")
            elif reader == "failure_context":
                get_failure_context(setup.db, setup.factory, setup.run_id)
            else:
                get_error_analysis(setup.db, setup.factory, setup.run_id)
        assert "private evidence" not in str(refused.value)

    def test_execution_error_context_is_not_a_transform_verdict(self) -> None:
        from elspeth.mcp.analyzers.queries import get_node_states

        setup, _ = _record_non_canonical_transform_failure()
        error = ExecutionError("failed", "ValueError", context={"reason": "unexpected", "__evidence_redacted__": "user value"}).to_dict()
        with setup.db.write_connection() as conn:
            update = node_states_table.update().where(node_states_table.c.run_id == setup.run_id).values(error_json=canonical_json(error))
            assert conn.execute(update).rowcount == 1
        (state,) = get_node_states(setup.db, setup.factory, setup.run_id, include_context=True)
        assert state["error"] == error

    def test_completed_node_cannot_supply_a_failure(self) -> None:
        from elspeth.mcp.analyzers.queries import get_node_states

        pipeline = _build_linear_pipeline(run_id="ctx-contradiction")
        db, factory = pipeline["db"], pipeline["factory"]
        before = get_node_states(db, factory, "ctx-contradiction", include_context=True)
        assert before and all(state["error"] is None for state in before)
        with db.write_connection() as conn:
            conn.execute(
                node_states_table.update()
                .where(node_states_table.c.state_id == before[0]["state_id"])
                .values(error_json='{"reason":"api_error"}')
            )
        with pytest.raises(AuditIntegrityError, match="error_json"):
            get_node_states(db, factory, "ctx-contradiction", include_context=True)

    def test_get_errors_preserves_envelope(self) -> None:
        from elspeth.mcp.analyzers.queries import get_errors

        setup, envelope = _record_non_canonical_transform_failure()
        result = get_errors(setup.db, setup.factory, setup.run_id, error_type="transform")
        (error,) = result["transform_errors"]
        assert error["error_details"] == envelope

    def test_get_node_states_preserves_envelope_with_context(self) -> None:
        from elspeth.mcp.analyzers.queries import get_node_states

        setup, envelope = _record_non_canonical_transform_failure()
        (state,) = get_node_states(setup.db, setup.factory, setup.run_id, include_context=True)
        assert state["error"] == envelope

    def test_get_failure_context_preserves_envelope(self) -> None:
        setup, envelope = _record_non_canonical_transform_failure()
        result = get_failure_context(setup.db, setup.factory, setup.run_id)
        assert "error" not in result
        (error,) = result["transform_errors"]
        assert error["details"] == envelope

    def test_get_error_analysis_preserves_sample_envelope(self) -> None:
        setup, envelope = _record_non_canonical_transform_failure()
        result = get_error_analysis(setup.db, setup.factory, setup.run_id)
        assert "error" not in result
        assert result["transform_errors"]["sample_details"] == [envelope]


class TestGetNodeStatesIncludeContext:
    """Tests for get_node_states with include_context parameter."""

    def test_include_context_false_omits_json_fields(self) -> None:
        """Default include_context=False omits context_after, error, success_reason."""
        from elspeth.mcp.analyzers.queries import get_node_states

        p = _build_linear_pipeline(run_id="ctx-false")
        results = get_node_states(p["db"], p["factory"], "ctx-false", include_context=False)

        assert len(results) > 0
        for r in results:
            assert "context_after" not in r
            assert "error" not in r
            assert "success_reason" not in r

    def test_include_context_true_includes_json_fields(self) -> None:
        """include_context=True adds context_after, error, success_reason fields."""
        from elspeth.mcp.analyzers.queries import get_node_states

        p = _build_linear_pipeline(run_id="ctx-true")
        results = get_node_states(p["db"], p["factory"], "ctx-true", include_context=True)

        assert len(results) > 0
        # All records should have the optional fields (even if None)
        for r in results:
            assert "context_after" in r
            assert "error" in r
            assert "success_reason" in r


class TestGetErrorsCanonicalDoubles:
    """get_errors reads stored error rows back with the canonical decoder."""

    def test_validation_row_double_beyond_2_53_reads_back_as_the_double(self) -> None:
        from elspeth.mcp.analyzers.queries import get_errors

        setup = make_recorder_with_run(run_id="err-double", source_node_id="src")
        db, factory = setup.db, setup.factory
        factory.data_flow.record_validation_error(
            "src",
            {"amount": float(2**60)},
            "amount out of range",
            "observed",
            "quarantine",
            coordination_token=leader_coordination_token(factory, "err-double"),
        )

        result = get_errors(db, factory, "err-double", error_type="validation")

        (error,) = result["validation_errors"]
        assert error["row_data"] == {"amount": float(2**60)}
        assert type(error["row_data"]["amount"]) is float


# ===========================================================================
# list_collisions tests
# ===========================================================================


class TestListCollisions:
    """Tests for list_collisions — coalesce merge conflict surfacing."""

    def test_returns_empty_for_run_without_collisions(self) -> None:
        """list_collisions returns empty list when no collisions exist."""
        from elspeth.mcp.analyzers.queries import list_collisions

        # Simple linear pipeline has no coalesce node
        p = _build_linear_pipeline(run_id="no-collisions")
        results = list_collisions(p["db"], p["factory"], "no-collisions")

        assert results == []

    def test_returns_empty_for_nonexistent_run(self) -> None:
        """list_collisions returns empty list for unknown run_id."""
        from elspeth.mcp.analyzers.queries import list_collisions

        setup = make_recorder_with_run(run_id="existing")
        results = list_collisions(setup.db, setup.factory, "nonexistent-run")

        assert results == []

    def test_branch_only_collision_records_remain_queryable_without_value_material(self) -> None:
        """New collision records expose branches and winner, never value fingerprints."""
        from sqlalchemy import text

        from elspeth.mcp.analyzers.queries import list_collisions

        setup = make_recorder_with_run(run_id="branch-only")
        register_test_node(
            setup.factory.data_flow,
            "branch-only",
            "coalesce-node",
            node_type=NodeType.COALESCE,
            plugin_name="coalesce:merge",
        )
        _row, token = setup.factory.data_flow.create_row_with_token(
            setup.source_node_id,
            row_index=0,
            data={"x": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(setup.factory, "branch-only"),
        )
        state = setup.factory.execution.begin_node_state(
            token.token_id,
            "coalesce-node",
            step_index=1,
            input_data={"x": 1},
            member_token=leader_coordination_token(setup.factory, "branch-only").membership,
        )
        context_json = json.dumps(
            {
                "union_field_collisions": {"score": ["branch1", "branch2"]},
                "union_field_origins": {"score": "branch2"},
            }
        )
        with setup.db.write_connection() as conn:
            conn.execute(
                text(
                    """
                    UPDATE node_states
                    SET status = :status,
                        completed_at = datetime('now'),
                        context_after_json = :context_after
                    WHERE state_id = :state_id
                    """
                ),
                {
                    "state_id": state.state_id,
                    "status": NodeStateStatus.COMPLETED.value,
                    "context_after": context_json,
                },
            )

        results = list_collisions(setup.db, setup.factory, "branch-only")

        assert len(results) == 1
        [field] = results[0]["collision_fields"]
        assert field == {
            "field": "score",
            "contributing_branches": ["branch1", "branch2"],
            "winner_branch": "branch2",
            "winner_value_fingerprint": None,
            "competing_value_fingerprints": [],
        }
        serialized = json.dumps(results, sort_keys=True)
        assert "value_hash" not in serialized
        assert "value_type" not in serialized

    def test_matches_plain_coalesce_plugin_name(self) -> None:
        """list_collisions must find collisions with plain 'coalesce' plugin_name.

        Regression: The query used plugin_name.like('coalesce:%') which only
        matched named coalesce nodes like 'coalesce:merge_results'. Plain 'coalesce'
        from older/manual runs was silently ignored, returning [] even when
        context_after_json contained union_field_collision_values.
        """
        from sqlalchemy import text

        from elspeth.mcp.analyzers.queries import list_collisions

        setup = make_recorder_with_run(run_id="plain-coalesce")
        db = setup.db
        factory = setup.factory

        # Register a coalesce node with plain 'coalesce' plugin_name
        # (simulating older/manual runs before named coalesce was standard)
        register_test_node(
            factory.data_flow,
            "plain-coalesce",
            "coalesce-node",
            node_type=NodeType.COALESCE,
            plugin_name="coalesce",  # Plain name, not "coalesce:name"
        )

        # Create a row and token to satisfy FK constraints
        _row, token = factory.data_flow.create_row_with_token(
            setup.source_node_id,
            row_index=0,
            data={"x": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "plain-coalesce"),
        )

        # Record a node state with collision data in context_after
        ns = factory.execution.begin_node_state(
            token.token_id,
            "coalesce-node",
            step_index=1,
            input_data={"x": 1},
            member_token=leader_coordination_token(factory, "plain-coalesce").membership,
        )

        # Use raw SQL to update context_after_json with collision data
        # (the complete_node_state API doesn't directly support arbitrary JSON)
        with db.write_connection() as conn:
            conn.execute(
                text(
                    """
                    UPDATE node_states
                    SET status = 'COALESCED',
                        completed_at = datetime('now'),
                        context_after_json = :context_after
                    WHERE state_id = :state_id
                    """
                ),
                {
                    "state_id": ns.state_id,
                    "context_after": '{"union_field_collision_values": {"status": [["branch1", "active"], ["branch2", "inactive"]]}}',
                },
            )

        results = list_collisions(db, factory, "plain-coalesce")

        # Should find the collision even with plain 'coalesce' plugin_name
        assert len(results) == 1, f"Expected 1 collision record for plain 'coalesce' plugin_name, got {len(results)}"
        assert results[0]["token_id"] == token.token_id
        result_json = json.dumps(results, sort_keys=True)
        assert "active" not in result_json
        assert "inactive" not in result_json

    def test_legacy_collision_double_beyond_2_53_is_fingerprinted_as_the_double(self) -> None:
        """A raw legacy value stored as a canonical double is fingerprinted as that float, not as an int."""
        from sqlalchemy import text

        from elspeth.mcp.analyzers.queries import list_collisions

        setup = make_recorder_with_run(run_id="large-double")
        db = setup.db
        factory = setup.factory
        register_test_node(factory.data_flow, "large-double", "coalesce-node", node_type=NodeType.COALESCE, plugin_name="coalesce:merge")
        _row, token = factory.data_flow.create_row_with_token(
            setup.source_node_id,
            row_index=0,
            data={"x": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "large-double"),
        )
        ns = factory.execution.begin_node_state(
            token.token_id,
            "coalesce-node",
            step_index=1,
            input_data={"x": 1},
            member_token=leader_coordination_token(factory, "large-double").membership,
        )
        context_after = canonical_json(
            {
                "union_field_collision_values": {"amount": [["branch1", float(2**60)], ["branch2", "small"]]},
                "union_field_origins": {"amount": "branch1"},
            }
        )
        with db.write_connection() as conn:
            conn.execute(
                text(
                    """
                    UPDATE node_states
                    SET status = 'COALESCED',
                        completed_at = datetime('now'),
                        context_after_json = :context_after
                    WHERE state_id = :state_id
                    """
                ),
                {"state_id": ns.state_id, "context_after": context_after},
            )

        results = list_collisions(db, factory, "large-double")

        assert len(results) == 1
        (field,) = results[0]["collision_fields"]
        expected = {"value_hash": stable_hash(float(2**60)), "value_type": "float"}
        assert field["winner_branch"] == "branch1"
        assert field["winner_value_fingerprint"] == expected
        assert field["competing_value_fingerprints"][0] == ("branch1", expected)

    def test_legacy_collision_container_holding_a_double_beyond_2_53_gets_the_canonical_hash(self) -> None:
        """A raw legacy container holding a canonical double is fingerprinted with the canonical hash of that container."""
        from sqlalchemy import text

        from elspeth.mcp.analyzers.queries import list_collisions

        setup = make_recorder_with_run(run_id="nested-double")
        db = setup.db
        factory = setup.factory
        register_test_node(factory.data_flow, "nested-double", "coalesce-node", node_type=NodeType.COALESCE, plugin_name="coalesce:merge")
        _row, token = factory.data_flow.create_row_with_token(
            setup.source_node_id,
            row_index=0,
            data={"x": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "nested-double"),
        )
        ns = factory.execution.begin_node_state(
            token.token_id,
            "coalesce-node",
            step_index=1,
            input_data={"x": 1},
            member_token=leader_coordination_token(factory, "nested-double").membership,
        )
        nested = {"amount": float(2**60)}
        context_after = canonical_json(
            {
                "union_field_collision_values": {"detail": [["branch1", nested], ["branch2", "small"]]},
                "union_field_origins": {"detail": "branch1"},
            }
        )
        with db.write_connection() as conn:
            conn.execute(
                text(
                    """
                    UPDATE node_states
                    SET status = 'COALESCED',
                        completed_at = datetime('now'),
                        context_after_json = :context_after
                    WHERE state_id = :state_id
                    """
                ),
                {"state_id": ns.state_id, "context_after": context_after},
            )

        results = list_collisions(db, factory, "nested-double")

        assert len(results) == 1
        (field,) = results[0]["collision_fields"]
        assert field["winner_branch"] == "branch1"
        winner = field["winner_value_fingerprint"]
        assert winner is not None
        assert winner["value_type"] == "dict"
        assert winner["value_hash"] == stable_hash({"amount": float(2**60)})
        assert field["competing_value_fingerprints"][0] == ("branch1", winner)

    def test_filters_out_overlap_only_fields(self) -> None:
        """list_collisions filters fields where all branches have identical values.

        Regression: union_field_collision_values contains ALL overlapping fields,
        even when values are the same. Without filtering, common pass-through fields
        like 'id' drown out actual conflicts.
        """
        from sqlalchemy import text

        from elspeth.mcp.analyzers.queries import list_collisions

        setup = make_recorder_with_run(run_id="overlap-only")
        db = setup.db
        factory = setup.factory

        register_test_node(
            factory.data_flow,
            "overlap-only",
            "coalesce-node",
            node_type=NodeType.COALESCE,
            plugin_name="coalesce:merge",
        )

        _row, token = factory.data_flow.create_row_with_token(
            setup.source_node_id,
            row_index=0,
            data={"x": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "overlap-only"),
        )

        ns = factory.execution.begin_node_state(
            token.token_id,
            "coalesce-node",
            step_index=1,
            input_data={"x": 1},
            member_token=leader_coordination_token(factory, "overlap-only").membership,
        )

        # Set up overlap-only collision values — all branches have same value
        context_json = json.dumps(
            {
                "union_field_collision_values": {
                    "id": [["branch1", 42], ["branch2", 42]],  # Same value — NOT a collision
                },
                "union_field_origins": {"id": "branch1"},
            }
        )

        with db.write_connection() as conn:
            conn.execute(
                text(
                    """
                    UPDATE node_states
                    SET status = 'COALESCED',
                        completed_at = datetime('now'),
                        context_after_json = :context_after
                    WHERE state_id = :state_id
                    """
                ),
                {"state_id": ns.state_id, "context_after": context_json},
            )

        results = list_collisions(db, factory, "overlap-only")

        # Should return empty — overlap-only fields are not real collisions
        assert results == [], f"Expected no collisions for overlap-only fields, got {results}"

    def test_respects_first_wins_policy(self) -> None:
        """list_collisions uses union_field_origins to determine winner, not entry order.

        Regression: The code hard-coded entries[-1] as winner, which is only correct
        for last_wins policy. For first_wins, the actual winner is in union_field_origins.
        """
        from sqlalchemy import text

        from elspeth.mcp.analyzers.queries import list_collisions

        setup = make_recorder_with_run(run_id="first-wins")
        db = setup.db
        factory = setup.factory

        register_test_node(
            factory.data_flow,
            "first-wins",
            "coalesce-node",
            node_type=NodeType.COALESCE,
            plugin_name="coalesce:merge",
        )

        _row, token = factory.data_flow.create_row_with_token(
            setup.source_node_id,
            row_index=0,
            data={"x": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "first-wins"),
        )

        ns = factory.execution.begin_node_state(
            token.token_id,
            "coalesce-node",
            step_index=1,
            input_data={"x": 1},
            member_token=leader_coordination_token(factory, "first-wins").membership,
        )

        # Simulate first_wins: branch1 wins even though branch2 comes last in merge order
        context_json = json.dumps(
            {
                "union_field_collision_values": {
                    "score": [["branch1", 10], ["branch2", 99]],  # branch1 first, branch2 last
                },
                "union_field_origins": {"score": "branch1"},  # first_wins → branch1 won
            }
        )

        with db.write_connection() as conn:
            conn.execute(
                text(
                    """
                    UPDATE node_states
                    SET status = 'COALESCED',
                        completed_at = datetime('now'),
                        context_after_json = :context_after
                    WHERE state_id = :state_id
                    """
                ),
                {"state_id": ns.state_id, "context_after": context_json},
            )

        results = list_collisions(db, factory, "first-wins")

        assert len(results) == 1
        collision_fields = results[0]["collision_fields"]
        assert len(collision_fields) == 1
        score_field = collision_fields[0]

        # Winner should be branch1 (from union_field_origins), NOT branch2 (last entry)
        assert score_field["winner_branch"] == "branch1", (
            f"Expected winner_branch='branch1' (from union_field_origins), got '{score_field['winner_branch']}'"
        )
        winner_fingerprint = score_field["winner_value_fingerprint"]
        assert winner_fingerprint is not None
        _assert_value_fingerprint(winner_fingerprint, value_type="int")
        competing = score_field["competing_value_fingerprints"]
        assert score_field["contributing_branches"] == ["branch1", "branch2"]
        assert [branch for branch, _fingerprint in competing] == ["branch1", "branch2"]
        assert competing[0][1]["value_hash"] != competing[1][1]["value_hash"]

    def test_failed_merge_reports_no_winner(self) -> None:
        """list_collisions reports no winner when merge failed (union_collision_policy='fail').

        Regression: When status is 'failed' (NodeStateStatus.FAILED.value), the code
        compared against uppercase "FAILED" which never matched. This caused failed
        merges to incorrectly populate winner_branch/winner_value_fingerprint from
        the pre-failure union_field_origins, making it appear a winner was selected
        when no merge happened.
        """
        from sqlalchemy import text

        from elspeth.contracts import NodeStateStatus
        from elspeth.mcp.analyzers.queries import list_collisions

        setup = make_recorder_with_run(run_id="failed-merge")
        db = setup.db
        factory = setup.factory

        register_test_node(
            factory.data_flow,
            "failed-merge",
            "coalesce-node",
            node_type=NodeType.COALESCE,
            plugin_name="coalesce:strict_merge",
        )

        _row, token = factory.data_flow.create_row_with_token(
            setup.source_node_id,
            row_index=0,
            data={"x": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "failed-merge"),
        )

        ns = factory.execution.begin_node_state(
            token.token_id,
            "coalesce-node",
            step_index=1,
            input_data={"x": 1},
            member_token=leader_coordination_token(factory, "failed-merge").membership,
        )

        # Simulate a failed merge: status='failed' but union_field_origins still
        # contains data from before the failure. With union_collision_policy='fail',
        # the merge aborts when ANY collision is detected, but the origins metadata
        # may still be present from partial processing.
        context_json = json.dumps(
            {
                "union_field_collision_values": {
                    "score": [["branch1", 100], ["branch2", 200]],
                },
                # This would normally indicate branch1 won, but since status is 'failed',
                # no winner should be reported — the merge was aborted.
                "union_field_origins": {"score": "branch1"},
            }
        )

        with db.write_connection() as conn:
            conn.execute(
                text(
                    """
                    UPDATE node_states
                    SET status = :status,
                        completed_at = datetime('now'),
                        context_after_json = :context_after
                    WHERE state_id = :state_id
                    """
                ),
                {
                    "state_id": ns.state_id,
                    "status": NodeStateStatus.FAILED.value,  # lowercase 'failed'
                    "context_after": context_json,
                },
            )

        results = list_collisions(db, factory, "failed-merge")

        assert len(results) == 1
        collision_fields = results[0]["collision_fields"]
        assert len(collision_fields) == 1
        score_field = collision_fields[0]

        # Winner should be None for failed merges — no winner was selected
        assert score_field["winner_branch"] is None, f"Expected winner_branch=None for failed merge, got '{score_field['winner_branch']}'"
        assert score_field["winner_value_fingerprint"] is None, (
            f"Expected winner_value_fingerprint=None for failed merge, got '{score_field['winner_value_fingerprint']}'"
        )

    def test_returns_separate_records_for_each_node_state(self) -> None:
        """list_collisions returns one record per node_states row with real collisions.

        Each coalesce merge creates one node_states row per consumed branch token.
        This function intentionally does NOT deduplicate — each row is a distinct
        event representing a token being processed. Callers who want unique collision
        patterns can aggregate the results themselves.

        This is important for production debugging: if the same collision happens
        100 times, the caller should see 100 records to understand the frequency.
        """
        from sqlalchemy import text

        from elspeth.mcp.analyzers.queries import list_collisions

        setup = make_recorder_with_run(run_id="no-dedup-test")
        db = setup.db
        factory = setup.factory

        register_test_node(
            factory.data_flow,
            "no-dedup-test",
            "coalesce-node",
            node_type=NodeType.COALESCE,
            plugin_name="coalesce:merge",
        )

        # Create two rows and tokens — simulating two consumed branches
        _row1, token1 = factory.data_flow.create_row_with_token(
            setup.source_node_id,
            row_index=0,
            data={"x": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "no-dedup-test"),
        )
        _row2, token2 = factory.data_flow.create_row_with_token(
            setup.source_node_id,
            row_index=1,
            data={"x": 2},
            source_row_index=1,
            ingest_sequence=1,
            coordination_token=leader_coordination_token(factory, "no-dedup-test"),
        )

        # Both tokens get node_states with identical context_after_json (same collision pattern)
        context_json = json.dumps(
            {
                "union_field_collision_values": {
                    "status": [["branch1", "active"], ["branch2", "inactive"]],
                },
                "union_field_origins": {"status": "branch2"},
            }
        )

        ns1 = factory.execution.begin_node_state(
            token1.token_id,
            "coalesce-node",
            step_index=1,
            input_data={"x": 1},
            member_token=leader_coordination_token(factory, "no-dedup-test").membership,
        )
        ns2 = factory.execution.begin_node_state(
            token2.token_id,
            "coalesce-node",
            step_index=1,
            input_data={"x": 2},
            member_token=leader_coordination_token(factory, "no-dedup-test").membership,
        )

        with db.write_connection() as conn:
            for ns in [ns1, ns2]:
                conn.execute(
                    text(
                        """
                        UPDATE node_states
                        SET status = 'COALESCED',
                            completed_at = datetime('now'),
                            context_after_json = :context_after
                        WHERE state_id = :state_id
                        """
                    ),
                    {"state_id": ns.state_id, "context_after": context_json},
                )

        results = list_collisions(db, factory, "no-dedup-test")

        # Should return TWO records — one per node_states row (no deduplication)
        assert len(results) == 2, f"Expected 2 collision records (no deduplication), got {len(results)}"
        # Both should have the same collision data
        for r in results:
            assert len(r["collision_fields"]) == 1
            assert r["collision_fields"][0]["field"] == "status"

    def test_limit_applied_after_filtering_overlap_only(self) -> None:
        """list_collisions applies limit AFTER filtering overlap-only rows.

        Regression: If SQL LIMIT is applied before Python filters out overlap-only
        fields, a run with many recent overlap-only merges could return fewer than
        `limit` real collisions even when more exist in the database.
        """
        from sqlalchemy import text

        from elspeth.mcp.analyzers.queries import list_collisions

        setup = make_recorder_with_run(run_id="limit-after-filter")
        db = setup.db
        factory = setup.factory

        register_test_node(
            factory.data_flow,
            "limit-after-filter",
            "coalesce-node",
            node_type=NodeType.COALESCE,
            plugin_name="coalesce:merge",
        )

        # Create 3 rows: first 2 are overlap-only (same values), third is a real collision
        rows_and_tokens = []
        for i in range(3):
            row, token = factory.data_flow.create_row_with_token(
                setup.source_node_id,
                row_index=i,
                data={"x": i},
                source_row_index=i,
                ingest_sequence=i,
                coordination_token=leader_coordination_token(factory, "limit-after-filter"),
            )
            rows_and_tokens.append((row, token))

        # Create node_states: first 2 with overlap-only data (more recent), third with real collision (older).
        # begin_node_state opens its own write transaction — it must run BEFORE
        # the db.connection() block (nesting a repo write inside an open
        # write connection on the in-memory StaticPool nests transactions under the
        # write-intent begin discipline).
        node_states = [
            factory.execution.begin_node_state(
                token.token_id,
                "coalesce-node",
                step_index=1,
                input_data={"x": i},
                member_token=leader_coordination_token(factory, "limit-after-filter").membership,
            )
            for i, (_row, token) in enumerate(rows_and_tokens)
        ]
        with db.write_connection() as conn:
            for i, ns in enumerate(node_states):
                if i < 2:
                    # Overlap-only: same value on both branches (NOT a real collision)
                    context = json.dumps(
                        {
                            "union_field_collision_values": {
                                "id": [["branch1", 42], ["branch2", 42]],
                            },
                            "union_field_origins": {"id": "branch1"},
                        }
                    )
                    # More recent timestamp
                    completed_at = f"datetime('now', '+{10 - i} minutes')"
                else:
                    # Real collision: different values
                    context = json.dumps(
                        {
                            "union_field_collision_values": {
                                "status": [["branch1", "active"], ["branch2", "inactive"]],
                            },
                            "union_field_origins": {"status": "branch2"},
                        }
                    )
                    # Older timestamp
                    completed_at = "datetime('now', '-10 minutes')"

                conn.execute(
                    text(
                        f"""
                        UPDATE node_states
                        SET status = 'COALESCED',
                            completed_at = {completed_at},
                            context_after_json = :context_after
                        WHERE state_id = :state_id
                        """
                    ),
                    {"state_id": ns.state_id, "context_after": context},
                )

        # With limit=2, if LIMIT was in SQL, we'd only get the 2 overlap-only rows
        # and filter them out, returning 0 results. With limit after filter, we
        # should get the real collision even though it's older.
        results = list_collisions(db, factory, "limit-after-filter", limit=2)

        assert len(results) >= 1, (
            f"Expected at least 1 real collision even with limit=2 and 2 newer overlap-only rows. Got {len(results)} results."
        )
        # Verify we got the real collision, not overlap-only
        assert any(r["collision_fields"][0]["field"] == "status" for r in results), "Expected to find the 'status' field collision"

    def test_canonical_comparison_for_nested_values(self) -> None:
        """list_collisions uses canonical comparison for structurally equal nested values.

        Regression: Using repr() for equality misclassifies structurally equal dicts
        with different key ordering as different, creating false collision reports.
        """
        from sqlalchemy import text

        from elspeth.mcp.analyzers.queries import list_collisions

        setup = make_recorder_with_run(run_id="canonical-test")
        db = setup.db
        factory = setup.factory

        register_test_node(
            factory.data_flow,
            "canonical-test",
            "coalesce-node",
            node_type=NodeType.COALESCE,
            plugin_name="coalesce:merge",
        )

        _row, token = factory.data_flow.create_row_with_token(
            setup.source_node_id,
            row_index=0,
            data={"x": 1},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, "canonical-test"),
        )

        ns = factory.execution.begin_node_state(
            token.token_id,
            "coalesce-node",
            step_index=1,
            input_data={"x": 1},
            member_token=leader_coordination_token(factory, "canonical-test").membership,
        )

        # Two dicts that are structurally equal but may have different repr()
        # due to key ordering. They should NOT be reported as a collision.
        # Note: In Python 3.7+ dicts preserve insertion order, but JSON
        # serialization and deserialization may not preserve it.
        context_json = json.dumps(
            {
                "union_field_collision_values": {
                    "metadata": [
                        ["branch1", {"name": "Alice", "age": 30}],
                        ["branch2", {"age": 30, "name": "Alice"}],  # Same content, different key order
                    ],
                },
                "union_field_origins": {"metadata": "branch1"},
            }
        )

        with db.write_connection() as conn:
            conn.execute(
                text(
                    """
                    UPDATE node_states
                    SET status = 'COALESCED',
                        completed_at = datetime('now'),
                        context_after_json = :context_after
                    WHERE state_id = :state_id
                    """
                ),
                {"state_id": ns.state_id, "context_after": context_json},
            )

        results = list_collisions(db, factory, "canonical-test")

        # Should return EMPTY — the dicts are structurally equal, so no real collision
        assert results == [], f"Expected no collisions for structurally equal nested dicts, got {len(results)} records"

    def test_pagination_stability_with_same_timestamp(self) -> None:
        """Pagination must return stable results when completed_at timestamps collide.

        Regression: list_collisions() used ORDER BY completed_at DESC only, without
        a tie-breaker. When multiple rows share the same timestamp, their relative
        order is undefined and can change between batch fetches, causing LIMIT/OFFSET
        pagination to skip or duplicate rows.

        Fix: Add state_id as a secondary sort column for deterministic ordering.
        """
        from sqlalchemy import text

        from elspeth.mcp.analyzers.queries import list_collisions

        setup = make_recorder_with_run(run_id="pagination-stability")
        db = setup.db
        factory = setup.factory

        register_test_node(
            factory.data_flow,
            "pagination-stability",
            "coalesce-node",
            node_type=NodeType.COALESCE,
            plugin_name="coalesce:merge",
        )

        # Create 5 collision records with IDENTICAL completed_at timestamps
        # This triggers the instability: without a tie-breaker, ORDER BY completed_at
        # can return these in any order between batch queries.
        token_ids = []
        fixed_timestamp = "2024-01-15 12:00:00"

        for i in range(5):
            _row, token = factory.data_flow.create_row_with_token(
                setup.source_node_id,
                row_index=i,
                data={"x": i},
                source_row_index=i,
                ingest_sequence=i,
                coordination_token=leader_coordination_token(factory, "pagination-stability"),
            )
            token_ids.append(token.token_id)
            ns = factory.execution.begin_node_state(
                token.token_id,
                "coalesce-node",
                step_index=1,
                input_data={"x": i},
                member_token=leader_coordination_token(factory, "pagination-stability").membership,
            )

            # All records get the SAME timestamp — this is the trigger for instability
            context_json = json.dumps(
                {
                    "union_field_collision_values": {
                        "status": [["branch1", "active"], ["branch2", "inactive"]],
                    },
                    "union_field_origins": {"status": "branch1"},
                }
            )

            with db.write_connection() as conn:
                conn.execute(
                    text(
                        """
                        UPDATE node_states
                        SET status = 'COALESCED',
                            completed_at = :timestamp,
                            context_after_json = :context_after
                        WHERE state_id = :state_id
                        """
                    ),
                    {"state_id": ns.state_id, "timestamp": fixed_timestamp, "context_after": context_json},
                )

        # Fetch with limit=5 — with unstable ordering, rows can shift between
        # batches causing skips/duplicates when the internal batch_size kicks in
        results = list_collisions(db, factory, "pagination-stability", limit=5)

        # Verify all 5 unique token_ids are returned (no skips or duplicates)
        result_token_ids = [r["token_id"] for r in results]
        assert len(result_token_ids) == 5, f"Expected 5 results, got {len(result_token_ids)}"
        assert len(set(result_token_ids)) == 5, f"Expected 5 unique token_ids, got duplicates: {result_token_ids}"
        assert set(result_token_ids) == set(token_ids), f"Missing or extra token_ids: expected {token_ids}, got {result_token_ids}"


class TestResolvedPromptTemplateHashAcrossReadSurfaces:
    """elspeth-543ee35ed3: a recorded LLM-call approved_prompt_artifact_hash must
    survive every audit read/export surface — the CallLoader, MCP get_calls,
    MCP get_operation_calls, and the JSONL export — for both state-parented and
    operation-parented calls. Otherwise audit tooling cannot join runtime LLM
    calls back to session interpretation_events.
    """

    HASH = "a" * 64

    def test_hash_preserved_across_loader_mcp_and_export(self) -> None:
        from elspeth.core.landscape.exporter import LandscapeExporter

        p = _build_linear_pipeline(complete_run=False)
        db = p["db"]
        factory = p["factory"]
        run_id = p["run_id"]
        state_id = p["node_state"].state_id

        # State-parented LLM call carrying the cross-DB hash anchor.
        audit_member = leader_member_token(factory, p["run_id"])
        audit_item = claim_test_work_item(
            factory,
            member_token=audit_member,
            token_id=p["token"].token_id,
            node_id=p["node_state"].node_id,
            step_index=p["node_state"].step_index,
        )
        idx = factory.execution.allocate_call_index(state_id, member_token=audit_member, work_item=audit_item)
        factory.execution.record_call(
            state_id,
            idx,
            CallType.LLM,
            CallStatus.SUCCESS,
            RawCallPayload({"prompt": "p"}),
            RawCallPayload({"response": "r"}),
            approved_prompt_artifact_hash=self.HASH,
            member_token=audit_member,
            work_item=audit_item,
        )
        factory.scheduler.mark_terminal(
            member_token=audit_member, work_item_id=audit_item.work_item_id, expected_lease_owner=audit_member.worker_id
        )
        factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader_coordination_token(factory, p["run_id"]))

        # Operation-parented LLM call carrying the hash anchor.
        op = factory.execution.begin_operation("source-1", "source_load", coordination_token=leader_coordination_token(factory, run_id))
        factory.execution.record_operation_call(
            op.operation_id,
            CallType.LLM,
            CallStatus.SUCCESS,
            RawCallPayload({"prompt": "p2"}),
            approved_prompt_artifact_hash=self.HASH,
            coordination_token=leader_coordination_token(factory, run_id),
        )

        # 1. Loader — repository getters reconstruct Call via CallLoader.
        state_calls = factory.query.get_calls(state_id)
        assert state_calls[0].approved_prompt_artifact_hash == self.HASH
        loaded_op_calls = factory.execution.get_operation_calls(op.operation_id)
        assert loaded_op_calls[0].approved_prompt_artifact_hash == self.HASH

        # 2. MCP get_calls (state) and get_operation_calls (operation).
        mcp_state = get_calls(db, factory, state_id)
        assert mcp_state[0]["approved_prompt_artifact_hash"] == self.HASH
        mcp_op = get_operation_calls(db, factory, op.operation_id)
        assert mcp_op[0]["approved_prompt_artifact_hash"] == self.HASH

        # 3. Export records — both the state call and the operation call.
        call_records = [
            r for r in LandscapeExporter(db, compartment_id="test-compartment").export_run(run_id) if r.get("record_type") == "call"
        ]
        exported_hashes = [r.get("approved_prompt_artifact_hash") for r in call_records]
        assert exported_hashes.count(self.HASH) == 2
