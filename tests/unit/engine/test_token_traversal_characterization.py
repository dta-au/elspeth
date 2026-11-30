# tests/unit/engine/test_token_traversal_characterization.py
"""Characterization net for the RowProcessor DAG token-traversal state machine.

Pins the CURRENT observable behavior of ``_process_single_token`` and its
``_handle_*`` handler family at the RowProcessor surface BEFORE the
TokenTraversalEngine extraction (archived issue elspeth-c49f33d6e4, component 4).
Every test here must pass unchanged against both the pre-move and post-move
trees.

The moved cluster is a cohesive unit: ``_process_single_token`` is the
orchestration loop; ``_handle_transform_node`` /
``_handle_transform_error_status`` / ``_handle_gate_node`` /
``_handle_gate_fork`` / ``_handle_terminal_token`` /
``_validate_coalesce_ordering`` are its private handlers. The extraction moves
all seven (plus the ``_Transform*`` / ``_Gate*`` discriminated-union outcome
types) into ``engine/token_traversal.py`` behind a call-time host protocol,
leaving thin delegates on RowProcessor for the three names referenced from
outside the cluster: ``_process_single_token`` (the SchedulerDrainHost seam
plus 10+ tests patch it), ``_handle_transform_node`` and
``_handle_transform_error_status`` (test_processor.py calls them directly).

The observables asserted here are the *return contract* — the
``_TransformContinue`` / ``_TransformTerminal`` / ``_GateContinue`` /
``_GateTerminal`` outcome objects, the ``(RowResult | tuple | None,
child_items)`` pair from the orchestration loop, and the invariant raises —
NOT processor internals, so the net survives the extraction. The union types
are imported from ``elspeth.engine.processor`` on purpose: the post-move tree
must keep re-exporting them from there, so this import doubles as a
re-export smoke test.

Each branch of the moved region is covered exactly once; deep behavioral
coverage (audit recording, coalesce sibling propagation, deaggregation child
queueing) lives in test_processor.py and is exercised by the full-suite gate.
"""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from elspeth.contracts import FailureInfo, RowResult, TokenInfo, TransformResult
from elspeth.contracts.enums import FrameKind, RoutingMode, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import MaxRetriesExceeded, OrchestrationInvariantError
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.results import GateResult
from elspeth.contracts.routing import RoutingAction
from elspeth.contracts.types import BranchName, CoalesceName, NodeID
from elspeth.core.config import GateSettings
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.engine.executors import GateOutcome
from elspeth.engine.processor import (
    _TransformContinue,
    _TransformTerminal,
)
from elspeth.engine.scheduler_drain import UnstartedWorkInterrupted
from elspeth.testing import make_row, make_token_info
from tests.fixtures.factories import make_context
from tests.fixtures.landscape import leader_coordination_token
from tests.unit.engine.test_processor import (
    _make_contract,
    _make_factory,
    _make_mock_transform,
    _make_processor,
    _persist_token_for_scheduler,
)

# =============================================================================
# _process_single_token: orchestration-loop arms
# =============================================================================


def _claimed_context(factory: RecorderFactory, token: TokenInfo) -> PluginContext:
    """Use the durable source identity and a real terminal-work claim."""
    _persist_token_for_scheduler(factory, token)
    leader = leader_coordination_token(factory, "test-run")
    item = factory.scheduler.enqueue_ready_claimed(
        member_token=leader.membership,
        token_id=token.token_id,
        row_id=token.row_id,
        node_id=None,
        step_index=0,
        ingest_sequence=0,
        row_payload_json=factory.scheduler.serialize_row_payload(token.row_data),
        lineage_path=token.lineage_path,
        lease_owner=leader.worker_id,
        lease_seconds=60,
    )
    return make_context(
        landscape=factory.plugin_audit_writer(),
        token=token,
        coordination_token=leader,
        work_item=item,
    )


class TestProcessSingleTokenOrchestration:
    """Characterize the traversal loop's branch structure and invariant raises."""

    def test_null_current_node_without_sink_context_raises(self) -> None:
        """current_node_id=None with no inherited/branch sink is an invariant violation."""
        _db, factory = _make_factory()
        processor = _make_processor(factory, source_on_success="source_sink")
        token = make_token_info(data={"value": 1})

        with pytest.raises(OrchestrationInvariantError, match="current_node_id=None"):
            processor._process_single_token(token=token, ctx=_claimed_context(factory, token), current_node_id=None, attempt_offset=0)

    def test_null_current_node_with_inherited_sink_completes_default_flow(self) -> None:
        """Explicit on_success_sink lets a nodeless terminal token complete."""
        _db, factory = _make_factory()
        processor = _make_processor(factory, source_on_success="source_sink")
        token = make_token_info(data={"value": 1})

        result, child_items = processor._process_single_token(
            token=token,
            ctx=_claimed_context(factory, token),
            current_node_id=None,
            on_success_sink="terminal_sink",
            attempt_offset=0,
        )

        assert isinstance(result, RowResult)
        assert (result.outcome, result.path) == (TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW)
        assert result.sink_name == "terminal_sink"
        assert child_items == []

    def test_null_current_node_with_branch_sink_completes_via_branch_map(self) -> None:
        """branch_to_sink takes precedence over inherited sink for terminal routing."""
        _db, factory = _make_factory()
        processor = _make_processor(
            factory,
            source_on_success="source_sink",
            branch_to_sink={BranchName("path_a"): "branch_sink"},
        )
        token = TokenInfo(
            row_id="row-1",
            token_id="tok-1",
            row_data=make_row({"value": 1}),
            lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-path_a", member_key="path_a"),),
        )

        result, _child_items = processor._process_single_token(
            token=token,
            ctx=_claimed_context(factory, token),
            current_node_id=None,
            on_success_sink="ignored_sink",
            attempt_offset=0,
        )

        assert isinstance(result, RowResult)
        assert (result.outcome, result.path) == (TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW)
        assert result.sink_name == "branch_sink"

    def test_structural_node_is_traversed_but_not_executed(self) -> None:
        """A node with no plugin (structural) advances to the next node without executing."""
        _db, factory = _make_factory()
        source_node = NodeID("source-0")
        structural = NodeID("structural-1")
        processor = _make_processor(
            factory,
            source_on_success="terminal_sink",
            node_step_map={source_node: 0, structural: 1},
            node_to_next={source_node: structural, structural: None},
            node_to_plugin={},  # structural has no plugin
            structural_node_ids=frozenset({source_node, structural}),
        )
        token = make_token_info(data={"value": 1})

        result, child_items = processor._process_single_token(
            token=token,
            ctx=_claimed_context(factory, token),
            current_node_id=structural,
            attempt_offset=0,
        )

        assert isinstance(result, RowResult)
        assert (result.outcome, result.path) == (TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW)
        assert result.sink_name == "terminal_sink"
        assert child_items == []

    def test_inner_cycle_guard_raises_on_node_to_next_loop(self) -> None:
        """A self-referential node_to_next trips the inner-iteration cycle guard."""
        _db, factory = _make_factory()
        source_node = NodeID("source-0")
        looping = NodeID("loop-1")
        processor = _make_processor(
            factory,
            node_step_map={source_node: 0, looping: 1},
            node_to_next={source_node: looping, looping: looping},  # cycle
            node_to_plugin={},  # structural → pure traversal, never executes
            structural_node_ids=frozenset({source_node, looping}),
        )
        token = make_token_info(data={"value": 1})

        with pytest.raises(OrchestrationInvariantError, match="Inner traversal exceeded"):
            processor._process_single_token(token=token, ctx=_claimed_context(factory, token), current_node_id=looping, attempt_offset=0)

    def test_non_gate_plugin_dispatches_as_transform(self) -> None:
        """Every non-GateSettings plugin takes the transform arm (negative nominal dispatch).

        elspeth-8783933d99: node_to_plugin is closed by construction
        (graph_wiring), so dispatch keys nominally on GateSettings and treats
        everything else as a transform — protocol conformance is not
        re-measured. A transform-shaped object missing a TransformProtocol
        member must reach the transform handler, not die in dispatch with
        ``TypeError: Unknown transform type`` (the ef5e6e593 regression).
        """
        from elspeth.contracts import TransformProtocol
        from tests.fixtures.nonconforming_transform import NonConformingTransform

        _db, factory = _make_factory()
        source_node = NodeID("source-0")
        node = NodeID("nonconforming-1")
        transform = NonConformingTransform(node_id=str(node), on_success="terminal_sink")
        assert not isinstance(transform, TransformProtocol)  # precondition, not the pin
        processor = _make_processor(
            factory,
            source_on_success="terminal_sink",
            node_step_map={source_node: 0, node: 1},
            node_to_next={source_node: node, node: None},
            node_to_plugin={node: transform},
        )
        token = make_token_info(data={"value": 1})
        dispatched: list[object] = []
        success = TransformResult.success(make_row({"value": 2}), success_reason={"action": "mapped"})

        def _exec(transform, token, ctx, attempt_offset=0, allow_unstarted_shutdown=False):
            dispatched.append(transform)
            return success, token, None

        processor._execute_transform_with_retry = _exec  # type: ignore[method-assign]
        result, _child_items = processor._process_single_token(
            token=token, ctx=_claimed_context(factory, token), current_node_id=node, attempt_offset=0
        )

        assert dispatched == [transform], "dispatch must hand the non-conforming plugin to the transform arm"
        assert isinstance(result, RowResult)
        assert (result.outcome, result.path) == (TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW)

    def test_gate_route_to_sink_returns_gate_routed_terminal(self) -> None:
        """A gate that routes to a sink terminates the token with GATE_ROUTED."""
        _db, factory = _make_factory()
        source_node = NodeID("source-0")
        gate_node = NodeID("gate-1")
        gate_config = GateSettings(name="router", input="default", condition="True", routes={"true": "error_sink", "false": "default"})
        processor = _make_processor(
            factory,
            node_step_map={source_node: 0, gate_node: 1},
            node_to_next={source_node: gate_node, gate_node: None},
            node_to_plugin={gate_node: gate_config},
        )
        token = make_token_info(row_id="row-1", token_id="tok-1", data={"value": 1})
        sink_outcome = GateOutcome(
            result=GateResult(row={"value": 1}, action=RoutingAction.route("true"), contract=_make_contract()),
            updated_token=token,
            sink_name="error_sink",
        )

        def _route(gate_config, node_id, token, ctx, token_manager=None, *, attempt_offset=0):
            return sink_outcome

        processor._gate_executor.execute_config_gate = _route  # type: ignore[method-assign]
        result, _child_items = processor._process_single_token(
            token=token, ctx=_claimed_context(factory, token), current_node_id=gate_node, attempt_offset=0
        )

        assert isinstance(result, RowResult)
        assert (result.outcome, result.path) == (TerminalOutcome.SUCCESS, TerminalPath.GATE_ROUTED)
        assert result.sink_name == "error_sink"

    def test_gate_first_in_an_unstarted_claim_is_not_evaluated_after_shutdown(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A stop that arrives before the claim's first node leaves the claim unstarted, gate included."""
        _db, factory = _make_factory()
        source_node = NodeID("source-0")
        gate_node = NodeID("gate-1")
        gate_config = GateSettings(name="router", input="default", condition="True", routes={"true": "error_sink", "false": "default"})
        processor = _make_processor(
            factory,
            node_step_map={source_node: 0, gate_node: 1},
            node_to_next={source_node: gate_node, gate_node: None},
            node_to_plugin={gate_node: gate_config},
        )
        token = make_token_info(row_id="row-1", token_id="tok-1", data={"value": 1})
        evaluated: list[str] = []

        def _route(gate_config, node_id, token, ctx, token_manager=None, *, attempt_offset=0):
            evaluated.append(node_id)
            raise AssertionError("the gate must not be evaluated")

        monkeypatch.setattr(processor._gate_executor, "execute_config_gate", _route)
        ctx = _claimed_context(factory, token)
        ctx.shutdown_event = threading.Event()
        ctx.shutdown_event.set()
        with pytest.raises(UnstartedWorkInterrupted):
            processor._process_single_token(token=token, ctx=ctx, current_node_id=gate_node, attempt_offset=0)
        assert evaluated == []

    def test_gate_continue_advances_to_terminal(self) -> None:
        """A CONTINUE gate outcome advances the token to the next node then terminates."""
        _db, factory = _make_factory()
        source_node = NodeID("source-0")
        gate_node = NodeID("gate-1")
        gate_config = GateSettings(name="passgate", input="default", condition="True", routes={"true": "default", "false": "default"})
        processor = _make_processor(
            factory,
            source_on_success="terminal_sink",
            node_step_map={source_node: 0, gate_node: 1},
            node_to_next={source_node: gate_node, gate_node: None},
            node_to_plugin={gate_node: gate_config},
        )
        token = make_token_info(row_id="row-1", token_id="tok-1", data={"value": 1})
        continue_outcome = GateOutcome(
            result=GateResult(row={"value": 1}, action=RoutingAction.continue_(), contract=_make_contract()),
            updated_token=token,
        )

        def _continue(gate_config, node_id, token, ctx, token_manager=None, *, attempt_offset=0):
            return continue_outcome

        processor._gate_executor.execute_config_gate = _continue  # type: ignore[method-assign]
        result, _child_items = processor._process_single_token(
            token=token, ctx=_claimed_context(factory, token), current_node_id=gate_node, attempt_offset=0
        )

        assert isinstance(result, RowResult)
        assert (result.outcome, result.path) == (TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW)
        assert result.sink_name == "terminal_sink"

    def test_gate_error_discard_records_and_emits_gate_specific_failure_path(self) -> None:
        """A gate-error discard owns a distinct audit and telemetry provenance path."""
        _db, factory = _make_factory()
        source_node = NodeID("source-0")
        gate_node = NodeID("gate-1")
        gate_config = GateSettings(
            name="threshold",
            input="default",
            condition="row['amount'] > 500",
            routes={"true": "high", "false": "standard"},
            on_error="discard",
        )
        processor = _make_processor(
            factory,
            node_step_map={source_node: 0, gate_node: 1},
            node_to_next={source_node: gate_node, gate_node: None},
            node_to_plugin={gate_node: gate_config},
        )
        token = make_token_info(row_id="row-1", token_id="tok-1", data={"amount": "bad"})
        failure = FailureInfo(exception_type="ExpressionEvaluationError", message="cannot compare str and int")
        gate_outcome = GateOutcome(
            result=GateResult(
                row={"amount": "bad"},
                action=RoutingAction.route(
                    "__error_threshold__",
                    mode=RoutingMode.DIVERT,
                    reason={
                        "condition": "row['amount'] > 500",
                        "error_type": "ExpressionEvaluationError",
                        "error": "cannot compare str and int",
                    },
                ),
                contract=_make_contract(),
            ),
            updated_token=token,
            discarded=True,
            error=failure,
        )
        recorded: list[dict[str, object]] = []
        emitted: list[tuple[TerminalOutcome, TerminalPath]] = []

        def _discard(gate_config, node_id, token, ctx, token_manager=None, *, attempt_offset=0):
            return gate_outcome

        processor._gate_executor.execute_config_gate = _discard  # type: ignore[method-assign]
        processor._data_flow.record_token_outcome = lambda **kwargs: recorded.append(kwargs)  # type: ignore[method-assign, assignment]
        processor._emit_token_completed = (  # type: ignore[method-assign]
            lambda _token, *, outcome, path: emitted.append((outcome, path))
        )

        result, _child_items = processor._process_single_token(
            token=token, ctx=_claimed_context(factory, token), current_node_id=gate_node, attempt_offset=0
        )

        assert isinstance(result, RowResult)
        assert (result.outcome, result.path) == (TerminalOutcome.FAILURE, TerminalPath.GATE_ERROR_DISCARDED)
        assert recorded[0]["outcome"] == TerminalOutcome.FAILURE
        assert recorded[0]["path"] == TerminalPath.GATE_ERROR_DISCARDED
        assert recorded[0]["error_hash"] is not None
        assert emitted == [(TerminalOutcome.FAILURE, TerminalPath.GATE_ERROR_DISCARDED)]

    def test_gate_error_discard_telemetry_failure_does_not_replace_handled_row_result(self) -> None:
        """Telemetry is best-effort after the durable gate-error outcome exists."""
        _db, factory = _make_factory()
        processor = _make_processor(factory)
        token = make_token_info(row_id="row-1", token_id="tok-1", data={"amount": "bad"})
        failure = FailureInfo(exception_type="ExpressionEvaluationError", message="gate expression evaluation failed")
        gate_outcome = GateOutcome(
            result=GateResult(
                row={"amount": "bad"},
                action=RoutingAction.route(
                    "__error_threshold__",
                    mode=RoutingMode.DIVERT,
                    reason={
                        "condition": "row['amount'] > 500",
                        "error_type": "ExpressionEvaluationError",
                        "error": "gate expression evaluation failed",
                    },
                ),
                contract=_make_contract(),
            ),
            updated_token=token,
            discarded=True,
            error=failure,
        )
        recorded: list[dict[str, object]] = []
        processor._data_flow.record_token_outcome = lambda **kwargs: recorded.append(kwargs)  # type: ignore[method-assign, assignment]

        def _telemetry_failure(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("telemetry exporter unavailable")

        processor._emit_token_completed = _telemetry_failure  # type: ignore[method-assign]

        terminal = processor._token_traversal.handle_gate_error_outcome(gate_outcome, token, [], ctx=_claimed_context(factory, token))

        assert isinstance(terminal.result, RowResult)
        assert (terminal.result.outcome, terminal.result.path) == (
            TerminalOutcome.FAILURE,
            TerminalPath.GATE_ERROR_DISCARDED,
        )
        assert recorded[0]["path"] == TerminalPath.GATE_ERROR_DISCARDED

    @pytest.mark.parametrize(
        ("on_error", "discarded", "sink_name", "expected_path"),
        [
            ("discard", True, None, TerminalPath.GATE_ERROR_DISCARDED),
            ("gate_errors", False, "gate_errors", TerminalPath.ON_ERROR_ROUTED),
        ],
    )
    def test_gate_error_outcome_survives_gate_evaluated_telemetry_failure_at_process_call_site(
        self,
        on_error: str,
        discarded: bool,
        sink_name: str | None,
        expected_path: TerminalPath,
    ) -> None:
        """GateEvaluated export cannot replace either handled row-error outcome."""
        _db, factory = _make_factory()
        source_node = NodeID("source-0")
        gate_node = NodeID("gate-1")
        gate_config = GateSettings(
            name="threshold",
            input="default",
            condition="row['amount'] > 500",
            routes={"true": "high", "false": "standard"},
            on_error=on_error,
        )
        processor = _make_processor(
            factory,
            node_step_map={source_node: 0, gate_node: 1},
            node_to_next={source_node: gate_node, gate_node: None},
            node_to_plugin={gate_node: gate_config},
        )
        token = make_token_info(row_id="row-1", token_id="tok-1", data={"amount": "bad"})
        failure = FailureInfo(
            exception_type="ExpressionEvaluationError",
            message="gate expression evaluation failed: incompatible runtime types",
        )
        gate_outcome = GateOutcome(
            result=GateResult(
                row={"amount": "bad"},
                action=RoutingAction.route(
                    "__error_threshold__",
                    mode=RoutingMode.DIVERT,
                    reason={
                        "condition": "row['amount'] > 500",
                        "error_type": "ExpressionEvaluationError",
                        "error": failure.message,
                    },
                ),
                contract=_make_contract(),
            ),
            updated_token=token,
            sink_name=sink_name,
            discarded=discarded,
            error=failure,
        )
        recorded: list[dict[str, object]] = []

        def _gate_error(gate_config, node_id, token, ctx, token_manager=None, *, attempt_offset=0):
            return gate_outcome

        def _telemetry_failure(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("gate telemetry exporter unavailable")

        processor._gate_executor.execute_config_gate = _gate_error  # type: ignore[method-assign]
        processor._emit_gate_evaluated = _telemetry_failure  # type: ignore[method-assign]
        processor._data_flow.record_token_outcome = lambda **kwargs: recorded.append(kwargs)  # type: ignore[method-assign, assignment]

        result, child_items = processor._process_single_token(
            token=token, ctx=_claimed_context(factory, token), current_node_id=gate_node, attempt_offset=0
        )

        assert isinstance(result, RowResult)
        assert (result.outcome, result.path) == (TerminalOutcome.FAILURE, expected_path)
        assert result.sink_name == sink_name
        assert result.error == (None if discarded else failure)
        assert child_items == []
        assert [entry["path"] for entry in recorded] == ([TerminalPath.GATE_ERROR_DISCARDED] if discarded else [])

    def test_gate_jump_to_node_absent_from_step_map_raises(self) -> None:
        """A gate jump to a node not in the DAG step map is an invariant violation."""
        _db, factory = _make_factory()
        source_node = NodeID("source-0")
        gate_node = NodeID("gate-1")
        gate_config = GateSettings(name="jumper", input="default", condition="True", routes={"true": "default", "false": "default"})
        processor = _make_processor(
            factory,
            node_step_map={source_node: 0, gate_node: 1},
            node_to_next={source_node: gate_node, gate_node: None},
            node_to_plugin={gate_node: gate_config},
        )
        token = make_token_info(row_id="row-1", token_id="tok-1", data={"value": 1})
        jump_outcome = GateOutcome(
            result=GateResult(row={"value": 1}, action=RoutingAction.route("ghost"), contract=_make_contract()),
            updated_token=token,
            next_node_id=NodeID("ghost-node"),
        )

        def _jump(gate_config, node_id, token, ctx, token_manager=None, *, attempt_offset=0):
            return jump_outcome

        processor._gate_executor.execute_config_gate = _jump  # type: ignore[method-assign]
        with pytest.raises(OrchestrationInvariantError, match="not in the DAG step map"):
            processor._process_single_token(token=token, ctx=_claimed_context(factory, token), current_node_id=gate_node, attempt_offset=0)


# =============================================================================
# _handle_transform_node: transform arms (delegate kept on RowProcessor)
# =============================================================================


class TestHandleTransformNode:
    """Characterize the transform handler's outcome contract."""

    def test_single_row_success_returns_continue_with_on_success_sink(self) -> None:
        """A single-row success advances (Continue) and adopts transform.on_success as the sink."""
        _db, factory = _make_factory()
        processor = _make_processor(factory)
        transform = _make_mock_transform(node_id="t-1", name="mapper", on_success="next_sink")
        token = make_token_info(row_id="row-1", token_id="tok-1", data={"value": 1})
        success = TransformResult.success(make_row({"value": 2}), success_reason={"action": "mapped"})

        def _exec(transform, token, ctx, attempt_offset=0, allow_unstarted_shutdown=False):
            return success, token, None

        processor._execute_transform_with_retry = _exec  # type: ignore[method-assign]
        outcome = processor._handle_transform_node(
            transform=transform,
            current_token=token,
            ctx=_claimed_context(factory, token),
            node_id=NodeID("t-1"),
            child_items=[],
            coalesce_node_id=None,
            coalesce_name=None,
            current_on_success_sink="default",
            attempt_offset=0,
        )

        assert isinstance(outcome, _TransformContinue)
        assert outcome.updated_sink == "next_sink"

    def test_multi_row_without_creates_tokens_raises(self) -> None:
        """A multi-row emission from a transform declaring creates_tokens=False is a config bug."""
        _db, factory = _make_factory()
        processor = _make_processor(factory)
        transform = _make_mock_transform(node_id="t-1", name="splitter", creates_tokens=False)
        token = make_token_info(row_id="row-1", token_id="tok-1", data={"value": 1})
        contract = _make_contract()
        multi = TransformResult.success_multi(
            [make_row({"value": 2}, contract=contract), make_row({"value": 3}, contract=contract)],
            success_reason={"action": "split"},
        )

        def _exec(transform, token, ctx, attempt_offset=0, allow_unstarted_shutdown=False):
            return multi, token, None

        processor._execute_transform_with_retry = _exec  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="creates_tokens=False"):
            processor._handle_transform_node(
                transform=transform,
                current_token=token,
                ctx=_claimed_context(factory, token),
                node_id=NodeID("t-1"),
                child_items=[],
                coalesce_node_id=None,
                coalesce_name=None,
                current_on_success_sink="default",
                attempt_offset=0,
            )

    def test_multi_row_empty_returns_filter_dropped_terminal(self) -> None:
        """An explicit zero-row emission terminates the token as FILTER_DROPPED."""
        _db, factory = _make_factory()
        processor = _make_processor(factory)
        transform = _make_mock_transform(node_id="t-1", name="filter")
        token = make_token_info(row_id="row-1", token_id="tok-1", data={"value": 1})
        empty = TransformResult.success_empty(success_reason={"action": "filtered"})
        recorded: list[dict[str, object]] = []

        def _exec(transform, token, ctx, attempt_offset=0, allow_unstarted_shutdown=False):
            return empty, token, None

        processor._execute_transform_with_retry = _exec  # type: ignore[method-assign]
        processor._data_flow.record_token_outcome = lambda **kwargs: recorded.append(kwargs)  # type: ignore[method-assign, assignment]
        outcome = processor._handle_transform_node(
            transform=transform,
            current_token=token,
            ctx=_claimed_context(factory, token),
            node_id=NodeID("t-1"),
            child_items=[],
            coalesce_node_id=None,
            coalesce_name=None,
            current_on_success_sink="default",
            attempt_offset=0,
        )

        assert isinstance(outcome, _TransformTerminal)
        assert isinstance(outcome.result, RowResult)
        assert (outcome.result.outcome, outcome.result.path) == (TerminalOutcome.SUCCESS, TerminalPath.FILTER_DROPPED)

        # Spec §4.3 (2026-08-22 synthesis correction): the empty-expansion
        # group_records mint is GATED on creates_tokens — the transform here
        # is a plain filter (creates_tokens=False, the _make_mock_transform
        # default), so no group_records row is minted for the dropped token.
        from sqlalchemy import select

        from elspeth.core.landscape.schema import group_records_table

        with _db.engine.connect() as conn:
            rows = conn.execute(select(group_records_table).where(group_records_table.c.run_id == "test-run")).all()
        assert rows == []

    def test_multi_row_empty_with_creates_tokens_mints_empty_group_record(self) -> None:
        """Spec §4.3: an empty expansion from a token-creating (creates_tokens=True)
        transform mints a durable member_count=0 group_records row — the referent a
        bound require_all empty-group failure needs. The GATE is the contract, not
        just the mint: this is the twin of
        test_multi_row_empty_returns_filter_dropped_terminal's creates_tokens=False
        no-mint assertion above."""
        db, factory = _make_factory()
        processor = _make_processor(factory)
        transform = _make_mock_transform(node_id="t-1", name="multi-row-filter", creates_tokens=True)
        token = make_token_info(row_id="row-1", token_id="tok-1", data={"value": 1})
        empty = TransformResult.success_empty(success_reason={"action": "filtered"})

        def _exec(transform, token, ctx, attempt_offset=0, allow_unstarted_shutdown=False):
            return empty, token, None

        processor._execute_transform_with_retry = _exec  # type: ignore[method-assign]
        outcome = processor._handle_transform_node(
            transform=transform,
            current_token=token,
            ctx=_claimed_context(factory, token),
            node_id=NodeID("t-1"),
            child_items=[],
            coalesce_node_id=None,
            coalesce_name=None,
            current_on_success_sink="default",
            attempt_offset=0,
        )

        assert isinstance(outcome, _TransformTerminal)
        assert isinstance(outcome.result, RowResult)
        assert (outcome.result.outcome, outcome.result.path) == (TerminalOutcome.SUCCESS, TerminalPath.FILTER_DROPPED)

        from sqlalchemy import select

        from elspeth.core.landscape.schema import group_records_table

        with db.engine.connect() as conn:
            rows = conn.execute(
                select(group_records_table.c.kind, group_records_table.c.opener_token_id, group_records_table.c.member_count).where(
                    group_records_table.c.run_id == "test-run"
                )
            ).all()
        assert [(r.kind, r.opener_token_id, r.member_count) for r in rows] == [("expand", "tok-1", 0)]

    def test_max_retries_exceeded_returns_unrouted_failure(self) -> None:
        """Exhausted retries terminate the token as an UNROUTED FAILURE."""
        _db, factory = _make_factory()
        processor = _make_processor(factory)
        transform = _make_mock_transform(node_id="t-1", name="flaky")
        token = make_token_info(row_id="row-1", token_id="tok-1", data={"value": 1})
        recorded: list[dict[str, object]] = []

        def _exec(transform, token, ctx, attempt_offset=0, allow_unstarted_shutdown=False):
            raise MaxRetriesExceeded(3, ValueError("boom"))

        processor._execute_transform_with_retry = _exec  # type: ignore[method-assign]
        processor._data_flow.record_token_outcome = lambda **kwargs: recorded.append(kwargs)  # type: ignore[method-assign, assignment]
        outcome = processor._handle_transform_node(
            transform=transform,
            current_token=token,
            ctx=_claimed_context(factory, token),
            node_id=NodeID("t-1"),
            child_items=[],
            coalesce_node_id=None,
            coalesce_name=None,
            current_on_success_sink="default",
            attempt_offset=0,
        )

        assert isinstance(outcome, _TransformTerminal)
        assert isinstance(outcome.result, RowResult)
        assert (outcome.result.outcome, outcome.result.path) == (TerminalOutcome.FAILURE, TerminalPath.UNROUTED)
        assert len(recorded) == 1

    def test_retry_exhaustion_keeps_branch_loss_audit_reason_bounded(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Secret-bearing retry failures must not reach branch-loss audit text."""
        from dataclasses import replace

        from elspeth.core.landscape.scheduler.group_losses import record_group_loss

        db, factory = _make_factory()
        coalesce_name = CoalesceName("merge")
        processor = _make_processor(
            factory,
            coalesce_node_ids={coalesce_name: NodeID("coalesce::merge")},
            branch_to_coalesce={BranchName("path_a"): coalesce_name},
        )
        transform = _make_mock_transform(node_id="t-1", name="flaky")
        token = TokenInfo(
            row_id="row-1",
            token_id="tok-1",
            row_data=make_row({"value": 1}),
            lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-path_a", member_key="path_a"),),
        )
        _persist_token_for_scheduler(factory, token)
        raw_secret = "https://blob.example/path?sig=ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"

        def _exec(transform, token, ctx, attempt_offset=0, allow_unstarted_shutdown=False):
            raise MaxRetriesExceeded(3, ConnectionError(f"provider failed: {raw_secret}"))

        processor._execute_transform_with_retry = _exec  # type: ignore[method-assign]
        outcome = processor._handle_transform_node(
            transform=transform,
            current_token=token,
            ctx=_claimed_context(factory, token),
            node_id=NodeID("t-1"),
            child_items=[],
            coalesce_node_id=NodeID("coalesce::merge"),
            coalesce_name=coalesce_name,
            current_on_success_sink="default",
            attempt_offset=0,
        )

        assert isinstance(outcome, _TransformTerminal)
        assert isinstance(outcome.result, RowResult)
        assert outcome.result.error is not None
        group_loss = processor._pending_group_losses.pop()
        with db.write_connection() as conn:
            assert record_group_loss(
                conn,
                run_id="test-run",
                spec=group_loss,
                recorded_by="worker-1",
                now=datetime.now(UTC),
            )
        with (
            caplog.at_level(logging.WARNING, logger="elspeth.core.landscape.scheduler.group_losses"),
            db.write_connection() as conn,
        ):
            assert not record_group_loss(
                conn,
                run_id="test-run",
                spec=replace(group_loss, reason="max_retries_exceeded_replay"),
                recorded_by="worker-1",
                now=datetime.now(UTC),
            )

        [durable_loss] = factory.scheduler.list_group_losses(run_id="test-run")
        assert outcome.result.error.message == "<redacted-secret>"
        assert outcome.result.error.last_error == "<redacted-secret>"
        assert durable_loss.reason == "max_retries_exceeded"
        assert raw_secret not in caplog.text


# =============================================================================
# _handle_transform_error_status: quarantine vs route (delegate kept)
# =============================================================================


class TestHandleTransformErrorStatus:
    """Characterize the error-status handler's discard/route/invariant arms."""

    def test_discard_returns_quarantined_terminal(self) -> None:
        """error_sink='discard' quarantines the token (FAILURE / QUARANTINED_AT_SOURCE)."""
        _db, factory = _make_factory()
        processor = _make_processor(factory)
        token = make_token_info(row_id="row-1", token_id="tok-1", data={"value": 1})
        transform_result = TransformResult.error(reason={"reason": "invalid_input"})
        recorded: list[dict[str, object]] = []
        processor._data_flow.record_token_outcome = lambda **kwargs: recorded.append(kwargs)  # type: ignore[method-assign, assignment]

        outcome = processor._handle_transform_error_status(
            ctx=_claimed_context(factory, token),
            transform_result=transform_result,
            current_token=token,
            error_sink="discard",
            child_items=[],
        )

        assert isinstance(outcome, _TransformTerminal)
        assert isinstance(outcome.result, RowResult)
        assert (outcome.result.outcome, outcome.result.path) == (
            TerminalOutcome.FAILURE,
            TerminalPath.QUARANTINED_AT_SOURCE,
        )
        assert len(recorded) == 1

    def test_route_with_reason_returns_on_error_routed_terminal(self) -> None:
        """A named error_sink with a reason routes (ON_ERROR_ROUTED) and defers recording to the sink."""
        _db, factory = _make_factory()
        processor = _make_processor(factory)
        token = make_token_info(row_id="row-1", token_id="tok-1", data={"value": 1})
        transform_result = TransformResult.error(reason={"reason": "validation_failed"})

        outcome = processor._handle_transform_error_status(
            ctx=_claimed_context(factory, token),
            transform_result=transform_result,
            current_token=token,
            error_sink="error_sink",
            child_items=[],
        )

        assert isinstance(outcome, _TransformTerminal)
        assert isinstance(outcome.result, RowResult)
        assert (outcome.result.outcome, outcome.result.path) == (
            TerminalOutcome.FAILURE,
            TerminalPath.ON_ERROR_ROUTED,
        )
        assert outcome.result.sink_name == "error_sink"
        assert outcome.result.error is not None

    def test_quarantine_branch_loss_reason_is_bounded_category_token(self) -> None:
        """A quarantined branch records the bare 'quarantined' token, not the reason dict.

        Regression for elspeth-74b795208f (battery round 7, Aurora): the
        quarantine arm inlined the full reason-dict repr into the durable
        branch-loss reason (``quarantined:{'reason': 'type_mismatch', ...}``,
        150 chars), overflowing the String(64) category column. SQLite does
        not enforce VARCHAR lengths, so only real PostgreSQL rejected the
        INSERT — and the audit write killed the run it existed to explain.
        The detail travels via compute_error_hash on the token outcome; the
        column carries only the category token.
        """
        from elspeth.core.landscape.scheduler.group_losses import record_group_loss

        db, factory = _make_factory()
        coalesce_name = CoalesceName("merge")
        processor = _make_processor(
            factory,
            coalesce_node_ids={coalesce_name: NodeID("coalesce::merge")},
            branch_to_coalesce={BranchName("path_a"): coalesce_name},
        )
        token = TokenInfo(
            row_id="row-1",
            token_id="tok-1",
            row_data=make_row({"value": 1}),
            lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-path_a", member_key="path_a"),),
        )
        _persist_token_for_scheduler(factory, token)
        # The observed battery-round-7 payload: 138 chars of dict repr.
        battery_reason = {
            "reason": "type_mismatch",
            "field": "price",
            "expected": "int",
            "actual": "float",
            "message": "float 29.99 has fractional part",
        }
        transform_result = TransformResult.error(reason=battery_reason)

        outcome = processor._handle_transform_error_status(
            ctx=_claimed_context(factory, token),
            transform_result=transform_result,
            current_token=token,
            error_sink="discard",
            child_items=[],
        )

        assert isinstance(outcome, _TransformTerminal)
        group_loss = processor._pending_group_losses.pop()
        assert group_loss.reason == "quarantined"
        with db.write_connection() as conn:
            assert record_group_loss(
                conn,
                run_id="test-run",
                spec=group_loss,
                recorded_by="worker-1",
                now=datetime.now(UTC),
            )
        [durable_loss] = factory.scheduler.list_group_losses(run_id="test-run")
        assert durable_loss.reason == "quarantined"

    def test_error_routed_branch_loss_reason_is_bounded_category_token(self) -> None:
        """A routed error branch records the bare 'error_routed' token (elspeth-74b795208f).

        Same defect class as the quarantine arm: the routed arm inlined the
        reason-dict repr as ``error_routed:{...}``. The detail already rides
        the RowResult's FailureInfo (hashed by the accumulator); the durable
        branch-loss column carries only the category token.
        """
        _db, factory = _make_factory()
        coalesce_name = CoalesceName("merge")
        processor = _make_processor(
            factory,
            coalesce_node_ids={coalesce_name: NodeID("coalesce::merge")},
            branch_to_coalesce={BranchName("path_a"): coalesce_name},
        )
        token = TokenInfo(
            row_id="row-1",
            token_id="tok-1",
            row_data=make_row({"value": 1}),
            lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-path_a", member_key="path_a"),),
        )
        _persist_token_for_scheduler(factory, token)
        battery_reason = {
            "reason": "type_mismatch",
            "field": "price",
            "expected": "int",
            "actual": "float",
            "message": "float 29.99 has fractional part",
        }
        transform_result = TransformResult.error(reason=battery_reason)

        outcome = processor._handle_transform_error_status(
            ctx=_claimed_context(factory, token),
            transform_result=transform_result,
            current_token=token,
            error_sink="error_sink",
            child_items=[],
        )

        assert isinstance(outcome, _TransformTerminal)
        group_loss = processor._pending_group_losses.pop()
        assert group_loss.reason == "error_routed"
        # The detail is preserved on the routed result, not in the reason column.
        assert isinstance(outcome.result, RowResult)
        assert outcome.result.error is not None
        assert "type_mismatch" in outcome.result.error.message

    def test_route_without_reason_refuses_to_fabricate_audit_data(self) -> None:
        """A routed error with a falsy reason is refused rather than fabricating an error hash."""
        _db, factory = _make_factory()
        processor = _make_processor(factory)
        token = make_token_info(row_id="row-1", token_id="tok-1", data={"value": 1})
        transform_result = SimpleNamespace(reason=None)

        with pytest.raises(OrchestrationInvariantError, match="ROUTED_ON_ERROR requires transform_result"):
            processor._handle_transform_error_status(
                ctx=_claimed_context(factory, token),
                transform_result=transform_result,  # type: ignore[arg-type]
                current_token=token,
                error_sink="error_sink",
                child_items=[],
            )
