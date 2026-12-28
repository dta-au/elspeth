# tests/unit/engine/test_executors.py
"""Transform executor, batch dispatch, pass-through, and re-raise guard tests.

The dedicated test_gate_executor, test_aggregation_executor, and
test_node_state_guard modules cover their respective executor responsibilities.
Shared construction helpers live in tests.fixtures.executors; transform tests
use a mock RecorderFactory and a real no-op SpanFactory.

Error Routing Decision Tree (exd audit)
========================================

Every error follows one of these paths through the executor layer:

Transform Error (TransformResult.error):
  on_error is REQUIRED  (enforced by TransformSettings at config time — None no longer possible)
  on_error="discard"   → node_state=FAILED + transform_error recorded (NO routing_event)
                         → token outcome: QUARANTINED (recorded at sink write time)
  on_error=<sink_name> → node_state=FAILED + transform_error + DIVERT routing_event
                         → token outcome: ROUTED to error sink

Transform Exception (plugin crash):
  → node_state=FAILED (always recorded before re-raise)
  → exception propagates → pipeline CRASH

Gate Error:
  Expression exception + no policy → node_state=FAILED + re-raise → pipeline CRASH
  Expression exception + on_error  → node_state=FAILED + per-row DIVERT/discard
  Unknown route label    → node_state=FAILED + ValueError → pipeline CRASH
  Non-string/bool result → node_state=FAILED + TypeError → pipeline CRASH (no coercion/lookup)
  Missing edge           → node_state=FAILED + MissingEdgeError → pipeline CRASH

Aggregation Error:
  Flush exception        → node_state=FAILED, batch=FAILED → pipeline CRASH
  Flush error result     → node_state=FAILED, batch=FAILED, tokens=CONSUMED_IN_BATCH
  BatchPending           → node_state=PENDING (control flow, not error)

Sink Error:
  Write exception        → all node_states=FAILED → pipeline CRASH (no outcomes recorded)
  Flush exception        → all node_states=FAILED → pipeline CRASH (no outcomes recorded)

Source Quarantine:
  Validation failure     → quarantine token → DIVERT routing_event → sink write
                         → token outcome: QUARANTINED

Invariant: Every error records node_state=FAILED before any exception propagates.
Invariant: DIVERT routing_event only for non-discard error routing (audit accuracy).
Invariant: Token outcomes only recorded after sink durability (crash recovery safe).
"""

from __future__ import annotations

import threading
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from elspeth.contracts import (
    PendingOutcome,
    TokenInfo,
    TransformResult,
)
from elspeth.contracts.audit import FIRST_NODE_ATTEMPT, NodeAttempt
from elspeth.contracts.data import PluginSchema as _PermissiveSchema
from elspeth.contracts.diversion import SinkWriteResult
from elspeth.contracts.enums import (
    NodeStateStatus,
    RoutingMode,
    TerminalOutcome,
    TerminalPath,
)
from elspeth.contracts.errors import (
    TIER_1_ERRORS,
    DeclarationContractViolation,
    DeclaredInputFieldAbsentViolation,
    DeclaredRequiredInputFieldsViolation,
    FrameworkBugError,
    OrchestrationInvariantError,
    PassThroughContractViolation,
    PluginContractViolation,
    SchedulerLeaseLostError,
    TransformErrorReason,
    ZeroEmissionSuccessContractViolation,
)
from elspeth.contracts.events import EngineSpanCompleted, EngineSpanName, EngineSpanStatus
from elspeth.contracts.limiter_wait import LimiterWaitClock
from elspeth.contracts.pending_decision import PendingDecisionKind, PendingDecisionRef
from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.schema_contract import OutputFieldDeclaration, PipelineRow, SchemaContract
from elspeth.contracts.types import NodeID
from elspeth.engine.executors import (
    TransformExecutor,
)
from elspeth.engine.executors.state_guard import stamped_node_state_id
from elspeth.engine.spans import SpanFactory
from elspeth.testing import make_field, make_row
from tests.fixtures.audit_hashing import assert_stable_hash
from tests.fixtures.executors import (
    _CallRecorder,
    _make_contract,
    _make_factory,
    _make_span_factory,
    _make_token,
    _make_transform,
    _single_complete_node_state_kwargs,
)
from tests.fixtures.factories import make_context
from tests.unit.engine.conftest import make_test_step_resolver as _make_step_resolver


def _make_output_contract() -> SchemaContract:
    """Create a contract for transform output (different from input)."""
    return SchemaContract(
        fields=(
            make_field(
                "value",
                python_type=str,
                original_name="value",
                required=True,
                source="declared",
            ),
            make_field(
                "processed",
                python_type=bool,
                original_name="processed",
                required=True,
                source="declared",
            ),
        ),
        mode="FLEXIBLE",
        locked=True,
    )


class _SinkDouble:
    def __init__(self, *, name: str, node_id: str | None) -> None:
        self.name = name
        self.node_id = node_id
        self.input_schema = _PermissiveSchema
        self.declared_guaranteed_fields = frozenset()
        self.declared_required_fields = frozenset()
        self._on_write_failure = "discard"
        self._reset_diversion_log = _CallRecorder()
        self.write = _CallRecorder(
            return_value=SinkWriteResult(
                artifact=ArtifactDescriptor(
                    artifact_type="file",
                    path_or_uri="file:///output/test.csv",
                    content_hash="abc123",
                    size_bytes=100,
                )
            )
        )
        self.flush = _CallRecorder()


def _make_sink(
    name: str = "test_sink",
    node_id: str | None = "sink_1",
) -> _SinkDouble:
    """Create an explicit sink test double."""
    return _SinkDouble(name=name, node_id=node_id)


class _BatchWaiterDouble:
    def __init__(self, *, return_value: Any = None, side_effect: Any = None) -> None:
        self.wait = _CallRecorder(return_value=return_value, side_effect=side_effect)


class _BatchAdapterDouble:
    def __init__(self, waiter: _BatchWaiterDouble) -> None:
        self.register = _CallRecorder(return_value=waiter)


def _install_batch_adapter(executor: TransformExecutor, adapter: _BatchAdapterDouble) -> None:
    executor._get_batch_adapter = lambda _transform: adapter  # type: ignore[method-assign]


def _default_pending() -> PendingOutcome:
    return PendingOutcome(outcome=TerminalOutcome.SUCCESS, path=TerminalPath.DEFAULT_FLOW)


# =============================================================================
# TestTransformExecutor
# =============================================================================


class TestTransformExecutor:
    """Tests for TransformExecutor covering success, error, and exception paths."""

    # --- Init / Validation ---

    def test_no_node_id_raises_orchestration_invariant_error(self) -> None:
        """Transform without node_id must raise OrchestrationInvariantError."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(node_id=None)
        token = _make_token()
        ctx = make_context()

        with pytest.raises(OrchestrationInvariantError, match="without node_id"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

    def test_ownership_loss_after_plugin_return_leaves_attempt_open(self) -> None:
        """A stale worker cannot terminalize node audit after its plugin returns."""

        factory = _make_factory()
        ownership_loss = SchedulerLeaseLostError(work_item_id="work-old", lease_owner="worker-old", run_id="run_1")

        def heartbeat_seam() -> None:
            """Spec target matching TransformExecutor's ``before_terminal_audit: Callable[[], None]``."""

        before_terminal_audit = MagicMock(spec=heartbeat_seam, side_effect=ownership_loss)
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            before_terminal_audit=before_terminal_audit,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(on_error="discard")
        transform.process.return_value = TransformResult.success(
            make_row({"value": "processed"}, contract=_make_contract()),
            success_reason={"action": "test"},
        )

        with pytest.raises(SchedulerLeaseLostError):
            executor.execute_transform(transform, _make_token(), make_context(run_id="run_1"), attempt=FIRST_NODE_ATTEMPT)

        before_terminal_audit.assert_called_once_with()
        factory.execution.begin_node_state.assert_called_once()
        factory.execution.complete_node_state.assert_not_called()

    def test_post_invocation_output_validation_failure_marks_transform_span_error(self) -> None:
        """The transform span covers validation and terminal audit after process()."""
        from elspeth.contracts import PluginSchema

        class StrictOutputSchema(PluginSchema):
            count: int

        events: list[EngineSpanCompleted] = []
        spans = SpanFactory(telemetry_emit=events.append)
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution, spans, _make_step_resolver(), data_flow=factory.data_flow, check_coordination_latch=None, stop_cause=None
        )
        transform = _make_transform()
        transform.output_schema = StrictOutputSchema
        transform.process.return_value = TransformResult.success(
            make_row({"count": "not-an-int"}, contract=_make_contract()),
            success_reason={"action": "test"},
        )

        with (
            spans.trace_scope("run_1", datetime.now(UTC)),
            pytest.raises(PluginContractViolation, match="output validation failed"),
        ):
            executor.execute_transform(transform, _make_token(), make_context(run_id="run_1"), attempt=FIRST_NODE_ATTEMPT)

        assert len(events) == 1
        assert events[0].name is EngineSpanName.TRANSFORM
        assert events[0].status is EngineSpanStatus.ERROR
        assert events[0].exception_type == "PluginContractViolation"

    def test_handled_transform_error_result_marks_transform_span_error(self) -> None:
        """A routed TransformResult.error remains a failed transform operation."""
        events: list[EngineSpanCompleted] = []
        spans = SpanFactory(telemetry_emit=events.append)
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution, spans, _make_step_resolver(), data_flow=factory.data_flow, check_coordination_latch=None, stop_cause=None
        )
        transform = _make_transform(on_error="discard")
        transform.process.return_value = TransformResult.error(reason={"reason": "invalid_input"})

        with spans.trace_scope("run_1", datetime.now(UTC)):
            result, _token, error_sink = executor.execute_transform(
                transform,
                _make_token(),
                make_context(run_id="run_1"),
                attempt=FIRST_NODE_ATTEMPT,
            )

        assert result.status == "error"
        assert error_sink == "discard"
        assert len(events) == 1
        assert events[0].status is EngineSpanStatus.ERROR
        assert events[0].exception_type == "TransformResultError"

    # --- Input validation (centralized) ---

    def test_unconditional_input_validation_rejects_wrong_type(self) -> None:
        """Executor rejects row that fails input schema validation (Tier 2)."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform()
        # Create a schema that expects int — give it a string
        from elspeth.contracts import PluginSchema

        class StrictSchema(PluginSchema):
            count: int

        transform.input_schema = StrictSchema
        token = _make_token(data={"count": "not_an_int"})
        ctx = make_context()

        with pytest.raises(PluginContractViolation, match="input validation failed"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        transform.process.assert_not_called()

    def test_input_validation_message_names_the_field_and_type_never_the_value(self) -> None:
        """The violation message is routed as the row's reason; it must not echo the value.

        ``str(ValidationError)`` carries ``input_value=...``; the executor renders
        the declared field and pydantic's type code only
        (``contracts.safe_validation_errors``).
        """
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform()
        from elspeth.contracts import PluginSchema

        class StrictSchema(PluginSchema):
            count: int

        transform.input_schema = StrictSchema
        sentinel = "SENTINEL-value-7f3a91"
        token = _make_token(data={"count": sentinel})

        with pytest.raises(PluginContractViolation) as excinfo:
            executor.execute_transform(transform, token, make_context(), attempt=FIRST_NODE_ATTEMPT)

        message = str(excinfo.value)
        assert message.startswith(f"Transform '{transform.name}' input validation failed: 1 validation error: count: ")
        assert "[int_type]" in message
        # The source may have promised nothing about the field, so the row is to blame and not a schema.
        assert "schema bug" not in message
        assert sentinel not in message

    def test_input_schema_validation_rejects_coercible_wrong_runtime_type(self) -> None:
        """Transform input validation must not coerce Tier 2 runtime row values."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform()

        from elspeth.contracts import PluginSchema

        class StrictInputSchema(PluginSchema):
            count: int

        transform.input_schema = StrictInputSchema
        token = _make_token(data={"count": "42"})
        transform.process.return_value = TransformResult.success(
            make_row({"value": "processed"}, contract=_make_contract()),
            success_reason={"action": "test"},
        )
        ctx = make_context()

        with pytest.raises(PluginContractViolation, match="input validation failed"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        transform.process.assert_not_called()

    def test_input_validation_contract_violation_leaves_the_outcome_to_the_router(self) -> None:
        """A Tier-2 input-validation failure is the ROUTER's token to terminalize.

        The violation still propagates out of the executor, but it no longer
        ends the run: ``RowProcessor._convert_contract_violation_to_error_result``
        converts it into a routable transform error, and the token's single
        ``token_outcomes`` row is written wherever ``on_error`` sends it
        (elspeth-181db83da7). The executor pre-recorded FAILURE/UNROUTED here
        while the violation was still terminal (elspeth-82d4c5146c); doing so
        now is a second write for the same token, which the audit store
        rejects. Tier-1 violations DO still crash and still record — see
        ``test_declared_input_fields_violation_precedes_generic_input_validation``
        directly below, which is the paired control.
        """
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform()

        from elspeth.contracts import PluginSchema

        class StrictSchema(PluginSchema):
            count: int

        transform.input_schema = StrictSchema
        token = _make_token(data={"count": "not_an_int"}, token_id="tok_input_violation")
        ctx = make_context()

        with pytest.raises(PluginContractViolation, match="input validation failed"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        factory.data_flow.record_token_outcome.assert_not_called()

    def test_declared_input_fields_violation_precedes_generic_input_validation(self) -> None:
        """A PROVEN declared field's miss surfaces as the Tier-1 ADR-013 violation before schema validation.

        The build proved ``customer_id`` present on every arriving row, so a
        row without it is our bug (ADR-013 Amendment 2026-09-27): the router
        falls through and the unchanged contract aborts.
        """
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            declared_input_proof={"node_1": frozenset({"customer_id"})},
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(declared_input_fields=frozenset({"customer_id"}))

        from elspeth.contracts import PluginSchema

        class StrictSchema(PluginSchema):
            customer_id: str

        transform.input_schema = StrictSchema
        token = TokenInfo(
            row_id="row_declared_required",
            token_id="tok_declared_required",
            row_data=make_row({"account_id": "acc-1"}),
        )
        ctx = make_context()

        with pytest.raises(DeclaredRequiredInputFieldsViolation, match=r"missing \['customer_id'\]"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        transform.process.assert_not_called()
        factory.data_flow.record_token_outcome.assert_called_once()
        kwargs = factory.data_flow.record_token_outcome.call_args.kwargs
        assert kwargs["ref"].token_id == "tok_declared_required"
        assert kwargs["outcome"] == TerminalOutcome.FAILURE
        assert kwargs["path"] == TerminalPath.UNROUTED
        assert kwargs["context"]["exception_type"] == "DeclaredRequiredInputFieldsViolation"

    def test_a_declaring_transform_without_a_proof_entry_is_refused_on_its_first_row(self) -> None:
        """A node the build's proof does not cover is a wiring defect, even on a row that misses nothing (architect T7).

        Read as "proves nothing" it would silently route every miss — including
        the proven ones that expose engine defects.
        """
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(declared_input_fields=frozenset({"customer_id"}))
        token = TokenInfo(row_id="row_proofless", token_id="tok_proofless", row_data=make_row({"customer_id": "c-1"}))

        with pytest.raises(OrchestrationInvariantError, match="proof has no entry"):
            executor.execute_transform(transform, token, make_context(), attempt=FIRST_NODE_ATTEMPT)

        transform.process.assert_not_called()

    def test_an_unproven_absent_declared_field_is_routed_before_process(self) -> None:
        """The routed half: an empty proof entry and a row without the field (ADR-013 Amendment 2026-09-27)."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            declared_input_proof={"node_1": frozenset()},
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(declared_input_fields=frozenset({"customer_id"}))
        token = TokenInfo(row_id="row_unproven", token_id="tok_unproven", row_data=make_row({"account_id": "acc-1"}))

        with pytest.raises(DeclaredInputFieldAbsentViolation, match=r"\['customer_id'\]") as excinfo:
            executor.execute_transform(transform, token, make_context(), attempt=FIRST_NODE_ATTEMPT)

        transform.process.assert_not_called()
        assert "acc-1" not in str(excinfo.value) and "account_id" not in str(excinfo.value)
        factory.data_flow.record_token_outcome.assert_not_called()

    def test_field_mapper_missing_mapping_source_never_reaches_process(self) -> None:
        """A derived mapping-source requirement closes the original silent-skip seam.

        The build did not prove the source (the proof entry is empty), so the
        miss is a fact about the row: refused before process() and left to the
        router (ADR-013 Amendment 2026-09-27), never a silent skip.
        """
        from elspeth.plugins.transforms.field_mapper import FieldMapper

        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            declared_input_proof={"tidy_output": frozenset()},
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = FieldMapper(
            {
                "schema": {"mode": "observed"},
                "mapping": {
                    "colour": "colour",
                    "complementary_colour": "recommended_pairing",
                },
            }
        )
        transform.node_id = "tidy_output"
        transform.on_error = "discard"
        token = _make_token(
            data={"colour": "blue"},
            contract=SchemaContract(
                mode="FLEXIBLE",
                fields=(
                    make_field(
                        "colour",
                        python_type=str,
                        original_name="colour",
                        required=True,
                        source="declared",
                    ),
                ),
                locked=True,
            ),
            token_id="tok_missing_mapping_source",
        )
        ctx = make_context()
        transform.on_start(ctx)

        with (
            patch.object(FieldMapper, "process", autospec=True) as process,
            pytest.raises(DeclaredInputFieldAbsentViolation, match=r"\['complementary_colour'\]") as excinfo,
        ):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        process.assert_not_called()
        assert excinfo.value.to_transform_error_reason()["reason"] == "missing_field"
        assert excinfo.value.to_transform_error_reason()["fields"] == ["complementary_colour"]
        # Routed, so the router — not the executor — writes the token's one terminal outcome.
        factory.data_flow.record_token_outcome.assert_not_called()

    def test_type_coerce_fixed_schema_accepts_pre_coercion_input_and_succeeds(self) -> None:
        """TypeCoerce must validate input before coercion and output after coercion."""
        from elspeth.plugins.transforms.type_coerce import TypeCoerce

        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            declared_input_proof={"type_coerce_1": frozenset({"quantity"})},
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = TypeCoerce(
            {
                "schema": {"mode": "fixed", "fields": ["quantity: str"]},
                "conversions": [{"field": "quantity", "to": "int"}],
            }
        )
        transform.node_id = "type_coerce_1"
        transform.on_error = "discard"
        token = _make_token(
            data={"quantity": "42"},
            contract=SchemaContract(
                mode="FIXED",
                fields=(
                    make_field(
                        "quantity",
                        python_type=str,
                        original_name="quantity",
                        required=True,
                        source="declared",
                    ),
                ),
                locked=True,
            ),
        )
        ctx = make_context()
        transform.on_start(ctx)

        result, updated_token, error_sink = executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        assert result.status == "success"
        assert error_sink is None
        assert updated_token.row_data["quantity"] == 42
        assert type(updated_token.row_data["quantity"]) is int

    # --- Success path ---

    def test_successful_transform_returns_result_token_none(self) -> None:
        """Successful transform returns (result, updated_token, None)."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        contract = _make_contract()
        token = _make_token(contract=contract)
        transform = _make_transform()
        transform.process.return_value = TransformResult.success(
            make_row({"value": "processed"}, contract=contract),
            success_reason={"action": "test"},
        )
        ctx = make_context()

        result, updated_token, error_sink = executor.execute_transform(
            transform,
            token,
            ctx,
            attempt=FIRST_NODE_ATTEMPT,
        )

        assert result.status == "success"
        assert error_sink is None
        assert updated_token.row_data["value"] == "processed"

    def test_begin_node_state_called_with_correct_args(self) -> None:
        """Node state creation carries the admitted member and row identity."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver({"node_1": 3}),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        contract = _make_contract()
        token = _make_token(contract=contract)
        transform = _make_transform()
        transform.process.return_value = TransformResult.success(
            make_row({"value": "out"}, contract=contract),
            success_reason={"action": "test"},
        )
        ctx = make_context()

        executor.execute_transform(transform, token, ctx, attempt=NodeAttempt(number=2, claim_first=0))

        factory.execution.begin_node_state.assert_called_once()
        kwargs = factory.execution.begin_node_state.call_args[1]
        assert kwargs["token_id"] == "tok_1"
        assert kwargs["node_id"] == "node_1"
        assert kwargs["member_token"] == ctx.require_member_token()
        assert kwargs["step_index"] == 3
        assert kwargs["attempt"] == NodeAttempt(number=2, claim_first=0)
        assert isinstance(kwargs["input_data"], dict)

    def test_the_resume_offset_of_a_token_raises_the_attempt_and_the_start_of_its_claim(self) -> None:
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        token = replace(_make_token(contract=_make_contract()), resume_attempt_offset=4, resume_checkpoint_id="checkpoint")

        transform = _make_transform()
        transform.process.return_value = TransformResult.success(
            make_row({"value": "out"}, contract=_make_contract()), success_reason={"action": "test"}
        )

        executor.execute_transform(transform, token, make_context(), attempt=NodeAttempt(number=3, claim_first=2))

        assert factory.execution.begin_node_state.call_args.kwargs["attempt"] == NodeAttempt(number=7, claim_first=6)

    def test_complete_node_state_called_completed_on_success(self) -> None:
        """On success, complete_node_state is called with COMPLETED status."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        contract = _make_contract()
        token = _make_token(contract=contract)
        transform = _make_transform()
        transform.process.return_value = TransformResult.success(
            make_row({"value": "out"}, contract=contract),
            success_reason={"action": "test"},
        )
        ctx = make_context()

        executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        factory.execution.complete_node_state.assert_called_once()
        kwargs = factory.execution.complete_node_state.call_args[1]
        assert kwargs["status"] == NodeStateStatus.COMPLETED
        assert kwargs["state_id"] == "state_001"

    def test_result_hashes_bind_to_input_and_output_payloads(self) -> None:
        """Result hashes bind to the exact input and output payloads."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        contract = _make_contract()
        token = _make_token(contract=contract)
        output_row = make_row({"value": "out"}, contract=contract)
        transform = _make_transform()
        transform.process.return_value = TransformResult.success(
            output_row,
            success_reason={"action": "test"},
        )
        ctx = make_context()

        result, _, _ = executor.execute_transform(
            transform,
            token,
            ctx,
            attempt=FIRST_NODE_ATTEMPT,
        )

        assert_stable_hash(result.input_hash, token.row_data.to_dict())
        assert_stable_hash(result.output_hash, output_row)
        assert result.duration_ms is not None
        assert result.duration_ms >= 0

    def test_updated_token_has_new_row_data(self) -> None:
        """Updated token has row_data from the result, preserving lineage."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        contract = _make_contract()
        token = _make_token(data={"value": "original"}, contract=contract)
        transform = _make_transform()
        transform.process.return_value = TransformResult.success(
            make_row({"value": "modified"}, contract=contract),
            success_reason={"action": "test"},
        )
        ctx = make_context()

        _, updated_token, _ = executor.execute_transform(
            transform,
            token,
            ctx,
            attempt=FIRST_NODE_ATTEMPT,
        )

        assert updated_token.row_data["value"] == "modified"
        # Lineage preserved
        assert updated_token.row_id == "row_1"
        assert updated_token.token_id == "tok_1"

    def test_ctx_state_id_set_for_external_call_recording(self) -> None:
        """ctx.state_id and ctx.node_id are set before transform.process()."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        contract = _make_contract()
        token = _make_token(contract=contract)

        captured_state_id = None
        captured_node_id = None

        def capturing_process(row_data, ctx):
            nonlocal captured_state_id, captured_node_id
            captured_state_id = ctx.state_id
            captured_node_id = ctx.node_id
            return TransformResult.success(
                make_row({"value": "out"}, contract=contract),
                success_reason={"action": "test"},
            )

        transform = _make_transform()
        transform.process = capturing_process
        ctx = make_context()

        executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        assert captured_state_id == "state_001"
        assert captured_node_id == "node_1"

    def test_output_schema_validation_rejects_success_row_before_completed(self) -> None:
        """Schema-invalid emitted rows must fail the producing transform node."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        token = _make_token()
        transform = _make_transform()

        from elspeth.contracts import PluginSchema

        class StrictOutputSchema(PluginSchema):
            processed: bool

        output_contract = _make_output_contract()
        transform.output_schema = StrictOutputSchema
        transform.process.return_value = TransformResult.success(
            make_row({"value": "out", "processed": "not-a-bool"}, contract=output_contract),
            success_reason={"action": "test"},
        )
        ctx = make_context()

        with pytest.raises(PluginContractViolation, match="output validation failed"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        factory.execution.complete_node_state.assert_called_once()
        kwargs = factory.execution.complete_node_state.call_args.kwargs
        assert kwargs["status"] == NodeStateStatus.FAILED
        assert kwargs["state_id"] == "state_001"
        assert kwargs["error"].exception_type == "PluginContractViolation"

        # The node state is the executor's to fail; the TOKEN outcome is not.
        # This Tier-2 violation reaches the transform's on_error, so the
        # routing path writes its single terminal row (elspeth-181db83da7).
        factory.data_flow.record_token_outcome.assert_not_called()

    def test_output_schema_validation_rejects_coercible_wrong_runtime_type_before_completed(self) -> None:
        """Transform output validation must reject coercible schema-wrong values before audit completion."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        token = _make_token()
        transform = _make_transform()

        from elspeth.contracts import PluginSchema

        class StrictOutputSchema(PluginSchema):
            count: int

        output_contract = _make_output_contract()
        transform.output_schema = StrictOutputSchema
        transform.process.return_value = TransformResult.success(
            make_row({"count": "42"}, contract=output_contract),
            success_reason={"action": "test"},
        )
        ctx = make_context()

        with pytest.raises(PluginContractViolation, match="output validation failed"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        factory.execution.complete_node_state.assert_called_once()
        kwargs = factory.execution.complete_node_state.call_args.kwargs
        assert kwargs["status"] == NodeStateStatus.FAILED
        assert kwargs["state_id"] == "state_001"
        assert kwargs["error"].exception_type == "PluginContractViolation"

    def test_output_validation_message_and_failed_state_never_carry_the_emitted_value(self) -> None:
        """An emitted row's value stays out of the violation and the FAILED node_state error."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        token = _make_token()
        transform = _make_transform()

        from elspeth.contracts import PluginSchema

        class StrictOutputSchema(PluginSchema):
            count: int

        sentinel = "SENTINEL-value-7f3a91"
        transform.output_schema = StrictOutputSchema
        transform.process.return_value = TransformResult.success(
            make_row({"count": sentinel}, contract=_make_output_contract()),
            success_reason={"action": "test"},
        )

        with pytest.raises(PluginContractViolation) as excinfo:
            executor.execute_transform(transform, token, make_context(), attempt=FIRST_NODE_ATTEMPT)

        message = str(excinfo.value)
        assert message.startswith(f"Transform '{transform.name}' output validation failed for emitted row 0: 1 validation error: count: ")
        assert "[int_type]" in message
        assert sentinel not in message
        recorded_error = factory.execution.complete_node_state.call_args.kwargs["error"]
        assert sentinel not in str(recorded_error.to_dict())

    # --- Error path (TransformResult.error) ---

    def test_error_result_with_on_error_sink_returns_error_sink(self) -> None:
        """Error result with on_error=sink_name returns that as error_sink."""
        factory = _make_factory()
        edge_ids = {NodeID("node_1"): "divert_edge_1"}
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            error_edge_ids=edge_ids,
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(on_error="quarantine_sink")
        transform.process.return_value = TransformResult.error(
            reason={"reason": "test_error"},
        )
        token = _make_token()
        ctx = make_context()
        ctx.landscape = factory.execution

        result, updated_token, error_sink = executor.execute_transform(
            transform,
            token,
            ctx,
            attempt=FIRST_NODE_ATTEMPT,
        )

        assert result.status == "error"
        assert error_sink == "quarantine_sink"
        assert result.pending_decision == PendingDecisionRef(PendingDecisionKind.TRANSFORM_ERROR, "error_001", "state_001")
        # Token is unchanged on error
        assert updated_token is token

    def test_error_result_with_on_error_discard_returns_discard(self) -> None:
        """Error result with on_error='discard' returns 'discard'."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(on_error="discard")
        transform.process.return_value = TransformResult.error(
            reason={"reason": "test_error"},
        )
        token = _make_token()
        ctx = make_context()
        ctx.landscape = factory.execution

        _, _, error_sink = executor.execute_transform(
            transform,
            token,
            ctx,
            attempt=FIRST_NODE_ATTEMPT,
        )

        assert error_sink == "discard"

    def test_error_path_records_failed_state(self) -> None:
        """Error result records FAILED node_state."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(on_error="discard")
        transform.process.return_value = TransformResult.error(
            reason={"reason": "test_error"},
        )
        token = _make_token()
        ctx = make_context()
        ctx.landscape = factory.execution

        executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        factory.execution.complete_node_state.assert_called_once()
        kwargs = factory.execution.complete_node_state.call_args[1]
        assert kwargs["status"] == NodeStateStatus.FAILED

    def test_error_path_records_transform_error(self) -> None:
        """Error result calls ctx.record_transform_error."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(on_error="discard")
        transform.process.return_value = TransformResult.error(
            reason={"reason": "test_error"},
        )
        token = _make_token()
        ctx = make_context()
        ctx.record_transform_error = _CallRecorder()  # type: ignore[method-assign]

        executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        ctx.record_transform_error.assert_called_once()

    def test_error_path_non_discard_records_divert_routing(self) -> None:
        """Non-discard error routing records a DIVERT routing_event."""
        factory = _make_factory()
        edge_ids = {NodeID("node_1"): "divert_edge_1"}
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            error_edge_ids=edge_ids,
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(on_error="quarantine_sink")
        transform.process.return_value = TransformResult.error(
            reason={"reason": "test_error"},
        )
        token = _make_token()
        ctx = make_context()
        ctx.landscape = factory.execution

        executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        factory.execution.record_routing_event.assert_called_once()
        kwargs = factory.execution.record_routing_event.call_args[1]
        assert kwargs["edge_id"] == "divert_edge_1"
        assert kwargs["mode"] == RoutingMode.DIVERT

    def test_error_path_missing_divert_edge_raises(self) -> None:
        """Non-discard error without DIVERT edge raises OrchestrationInvariantError."""
        factory = _make_factory()
        # No error_edge_ids registered
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(on_error="quarantine_sink")
        transform.process.return_value = TransformResult.error(
            reason={"reason": "test_error"},
        )
        token = _make_token()
        ctx = make_context()
        ctx.landscape = factory.execution

        with pytest.raises(OrchestrationInvariantError, match="DIVERT edge"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

    def test_error_path_records_audit_before_terminal_completion(self) -> None:
        """transform_error + DIVERT routing_event persist BEFORE the FAILED
        node_state write (record-before-complete, elspeth-2d65e04912) —
        matching the B1 doctrine already applied on the success path."""
        factory = _make_factory()
        edge_ids = {NodeID("node_1"): "divert_edge_1"}
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            error_edge_ids=edge_ids,
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(on_error="quarantine_sink")
        transform.process.return_value = TransformResult.error(
            reason={"reason": "test_error"},
        )
        token = _make_token()
        ctx = make_context()
        ctx.landscape = factory.execution

        order: list[str] = []

        def record_error(**kwargs: object) -> str:
            order.append("transform_error")
            return "error_001"

        factory.execution.record_transform_error.side_effect = record_error
        factory.execution.record_routing_event.side_effect = lambda **kwargs: order.append("routing_event")
        factory.execution.complete_node_state.side_effect = lambda **kwargs: order.append("complete_node_state")

        executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        assert order == ["transform_error", "routing_event", "complete_node_state"], (
            f"audit side-effects must precede terminal completion, got: {order}"
        )

    def test_error_path_audit_write_failure_fails_closed_via_guard(self) -> None:
        """A LandscapeRecordError from the error-audit write must land the
        node_state FAILED via the guard's auto-fail path (terminality intact)
        and still propagate — never completed-then-crashed."""
        from elspeth.core.landscape.errors import LandscapeRecordError

        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(on_error="discard")
        transform.process.return_value = TransformResult.error(
            reason={"reason": "test_error"},
        )
        token = _make_token()
        ctx = make_context()

        def _boom(**kwargs: object) -> None:
            raise LandscapeRecordError("transform_error write failed")

        ctx.record_transform_error = _boom  # type: ignore[method-assign]

        with pytest.raises(LandscapeRecordError):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        factory.execution.complete_node_state.assert_called_once()
        kwargs = factory.execution.complete_node_state.call_args[1]
        assert kwargs["status"] == NodeStateStatus.FAILED
        assert kwargs["error"].phase == "transform_execution"

    # --- Exception path ---

    def test_exception_from_process_records_failed_and_reraises(self) -> None:
        """Exception from transform.process() records FAILED and re-raises."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform()
        transform.process.side_effect = ValueError("plugin bug")
        token = _make_token()
        ctx = make_context()

        with pytest.raises(ValueError, match="plugin bug"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        factory.execution.complete_node_state.assert_called_once()
        kwargs = factory.execution.complete_node_state.call_args[1]
        assert kwargs["status"] == NodeStateStatus.FAILED
        assert "plugin bug" in kwargs["error"].exception

    def test_exception_from_process_scrubs_secret_message_in_failed_state(self) -> None:
        """Secret-bearing plugin exception text must not be persisted in audit errors."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform()
        secret = "sk-" + "a" * 20 + "T3Bl" + "bkFJ" + "A" * 20
        transform.process.side_effect = RuntimeError(f"Authorization: Bearer {secret}")
        token = _make_token()
        ctx = make_context()

        with pytest.raises(RuntimeError) as exc_info:
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        assert secret in str(exc_info.value)
        factory.execution.complete_node_state.assert_called_once()
        kwargs = factory.execution.complete_node_state.call_args[1]
        assert kwargs["status"] == NodeStateStatus.FAILED
        error = kwargs["error"]
        assert error.exception == "<redacted-secret>"
        assert secret not in str(error.to_dict())

    def test_exception_path_captures_duration(self) -> None:
        """Duration is captured even when exception is raised."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform()
        transform.process.side_effect = RuntimeError("crash")
        token = _make_token()
        ctx = make_context()

        with pytest.raises(RuntimeError):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        kwargs = factory.execution.complete_node_state.call_args[1]
        assert kwargs["duration_ms"] >= 0

    # --- Error routing edge cases (exd audit) ---

    def test_discard_error_does_not_record_divert_routing(self) -> None:
        """on_error='discard' must NOT create a DIVERT routing_event.

        Discard means quarantine silently — no routing decision was made,
        so recording a DIVERT event would misrepresent the audit trail.
        """
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(on_error="discard")
        transform.process.return_value = TransformResult.error(
            reason={"reason": "test_error"},
        )
        token = _make_token()
        ctx = make_context()
        ctx.landscape = factory.execution

        executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        factory.execution.record_routing_event.assert_not_called()

    def test_error_reason_propagated_to_node_state_error_field(self) -> None:
        """TransformResult.error() reason dict stored as node_state error."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(on_error="discard")
        error_reason: TransformErrorReason = {"reason": "content_filtered", "provider": "azure", "code": "CF-01"}  # type: ignore[typeddict-unknown-key]
        transform.process.return_value = TransformResult.error(reason=error_reason)
        token = _make_token()
        ctx = make_context()
        ctx.landscape = factory.execution

        executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        kwargs = factory.execution.complete_node_state.call_args[1]
        assert kwargs["error"] == error_reason

    def test_non_discard_error_records_both_transform_error_and_divert(self) -> None:
        """Non-discard error records transform_error AND DIVERT routing event.

        Both are required for audit completeness: the transform_error
        captures the error details, and the DIVERT records the routing
        decision for lineage tracing.
        """
        factory = _make_factory()
        edge_ids = {NodeID("node_1"): "divert_edge_1"}
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            error_edge_ids=edge_ids,
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(on_error="error_sink")
        transform.process.return_value = TransformResult.error(
            reason={"reason": "api_error"},
        )
        token = _make_token()
        ctx = make_context(token=token)
        ctx.landscape = factory.execution

        executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        # Both must be recorded
        factory.execution.record_transform_error.assert_called_once()
        factory.execution.record_routing_event.assert_called_once()
        assert factory.execution.record_routing_event.call_args[1]["mode"] == RoutingMode.DIVERT

    # --- Field collision enforcement ---

    def test_declared_output_fields_collision_raises_contract_violation(self) -> None:
        """Transform with declared_output_fields that collide with input raises PluginContractViolation.

        The executor checks declared_output_fields against input row keys BEFORE
        calling transform.process(), so no provider call is wasted on a row that
        cannot be emitted. The violation is Tier 2: it propagates out of the
        executor, but the collision is a per-row fact and the processor routes
        it through the transform's on_error rather than aborting the run
        (elspeth-181db83da7). The terminal token_outcome therefore belongs to
        the routing path, not here.
        """
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        # passes_through_input=True models the enricher class truthfully (the
        # real llm transform passes input through): the collision gate is
        # capability-keyed — it arms only for a transform whose write path
        # preserves the input row (elspeth-6ea3619737).
        transform = _make_transform(
            declared_output_fields=frozenset({"llm_response", "llm_response_model"}),
            passes_through_input=True,
        )
        # Input row already has "llm_response" — collision!
        token = _make_token(data={"value": "test", "llm_response": "pre-existing"}, token_id="tok_collision")
        ctx = make_context()

        with pytest.raises(PluginContractViolation, match="would overwrite existing input fields"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        transform.process.assert_not_called()
        factory.data_flow.record_token_outcome.assert_not_called()

    def test_fresh_row_transform_with_colliding_declaration_is_not_collision_checked(self) -> None:
        """A transform that does not preserve input fields cannot overwrite one.

        ``declared_output_fields`` is a GUARANTEE claim ("this field is on
        every successful output row"), not a write-path claim. A transform with
        ``passes_through_input=False`` and ``forwards_input_fields=False``
        builds its output from a fresh dict, so a declared name that is also on
        the input row is consumed-and-replaced, never overwritten — arming the
        gate there was the elspeth-6ea3619737 false positive (100% row loss on
        a select_only field_mapper).
        """
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        contract = SchemaContract(
            mode="OBSERVED",
            fields=(
                make_field("value", python_type=str, original_name="value", required=False, source="inferred"),
                make_field("llm_response", python_type=str, original_name="llm_response", required=False, source="inferred"),
            ),
            locked=True,
        )
        transform = _make_transform(
            declared_output_fields=frozenset({"llm_response"}),
            passes_through_input=False,
            forwards_input_fields=False,
        )
        transform.process.return_value = TransformResult.success(
            make_row({"llm_response": "fresh"}, contract=contract),
            success_reason={"action": "test"},
        )
        token = _make_token(data={"value": "test", "llm_response": "pre-existing"}, token_id="tok_fresh_row", contract=contract)
        ctx = make_context()

        result, _updated_token, error_sink = executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        assert result.status == "success"
        assert error_sink is None
        transform.process.assert_called_once()

    def test_forwarding_transform_collision_still_raises(self) -> None:
        """``forwards_input_fields`` alone arms the gate — the second limb.

        The open-branch field_mapper (and both explode transforms) declare
        ``passes_through_input=False`` but ``forwards_input_fields=True``: the
        input row survives onto the output, so a declared output name the row
        already carries IS a real overwrite. A capability key of
        ``passes_through_input`` alone would disarm those true positives; this
        pin kills that mutation.
        """
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(
            declared_output_fields=frozenset({"item"}),
            passes_through_input=False,
            forwards_input_fields=True,
        )
        token = _make_token(data={"item": "pre-existing", "items": "[1]"}, token_id="tok_forwarding")
        ctx = make_context()

        with pytest.raises(PluginContractViolation, match="would overwrite existing input fields"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        transform.process.assert_not_called()

    def test_select_only_field_mapper_rename_onto_occupied_name_survives_preflight(self) -> None:
        """End-to-end FP cure (elspeth-6ea3619737 family 1): select_only rename.

        ``select_only`` builds its output from a fresh ``{}`` — it CANNOT
        overwrite an input field; a rename onto a name the input also carries
        DROPS that input, which is what select_only means. The target is
        declared (an honest guarantee: the mapping requires its source), and before the
        capability key this armed the collision gate: 0/5 rows survived a real
        run, quarantined with "would overwrite existing input fields" — false
        by construction.
        """
        from elspeth.plugins.transforms.field_mapper import FieldMapper

        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            declared_input_proof={"fm_select_only": frozenset({"a"})},
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = FieldMapper(
            {
                "mapping": {"a": "tgt"},
                "select_only": True,
                "schema": {"mode": "observed"},
            }
        )
        transform.node_id = "fm_select_only"
        transform.on_error = "discard"
        contract = SchemaContract(
            mode="OBSERVED",
            fields=(
                make_field("a", python_type=str, original_name="a", required=False, source="inferred"),
                make_field("tgt", python_type=str, original_name="tgt", required=False, source="inferred"),
            ),
            locked=True,
        )
        token = _make_token(data={"a": "1", "tgt": "occupied"}, token_id="tok_select_only", contract=contract)
        ctx = make_context()
        transform.on_start(ctx)

        result, updated_token, error_sink = executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        assert result.status == "success"
        assert error_sink is None
        assert updated_token.row_data.to_dict() == {"tgt": "1"}

    def test_open_branch_field_mapper_fixed_schema_rename_onto_required_field_collides(self) -> None:
        """End-to-end FN cure (elspeth-0d1da6dc44): declaration-channel stability.

        Under ``select_only: false`` the mapper deep-copies the input row and
        then writes the target — a rename onto a field the schema guarantees
        DESTROYS that field's value on every row. Declaring the guarantee as
        ``mode: fixed`` required fields used to leave ``declared_output_fields``
        empty (abstain collapsed into explicit-zero), so all three collision
        gates slept while ``guaranteed_fields: [a, c]`` — the same promise in
        the other channel — was rejected. Same runtime behavior, opposite
        verdicts, keyed on spelling.
        """
        from elspeth.plugins.transforms.field_mapper import FieldMapper

        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = FieldMapper(
            {
                "mapping": {"a": "c"},
                "schema": {"mode": "fixed", "fields": ["a: str", "c: str"]},
            }
        )
        transform.node_id = "fm_open_fixed"
        transform.on_error = "discard"
        contract = SchemaContract(
            mode="FIXED",
            fields=(
                make_field("a", python_type=str, original_name="a", required=True, source="declared"),
                make_field("c", python_type=str, original_name="c", required=True, source="declared"),
            ),
            locked=True,
        )
        token = _make_token(data={"a": "1", "c": "2"}, token_id="tok_open_fixed", contract=contract)
        ctx = make_context()
        transform.on_start(ctx)

        with pytest.raises(PluginContractViolation, match="would overwrite existing input fields"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

    def test_open_branch_field_mapper_required_fields_rename_also_collides(self) -> None:
        """Third declaration channel (adversarial review of a7c783423): required_fields.

        ``schema.required_fields`` feeds the build-time edge contract, which
        fail-closes against every upstream that does not guarantee the field —
        so on any runnable graph the field is on every row, the same promise
        as ``guaranteed_fields``, and the same rename must get the same
        verdict.
        """
        from elspeth.plugins.transforms.field_mapper import FieldMapper

        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = FieldMapper(
            {
                "mapping": {"email": "username"},
                "schema": {"mode": "observed", "required_fields": ["email", "username"]},
            }
        )
        transform.node_id = "fm_open_required"
        transform.on_error = "discard"
        contract = SchemaContract(
            mode="OBSERVED",
            fields=(
                make_field("email", python_type=str, original_name="email", required=True, source="declared"),
                make_field("username", python_type=str, original_name="username", required=True, source="declared"),
            ),
            locked=True,
        )
        token = _make_token(data={"email": "a@b", "username": "u"}, token_id="tok_open_required", contract=contract)
        ctx = make_context()
        transform.on_start(ctx)

        with pytest.raises(PluginContractViolation, match="would overwrite existing input fields"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

    def test_open_branch_field_mapper_guaranteed_rename_still_collides(self) -> None:
        """Control: the explicit-``guaranteed_fields`` channel keeps its true positive.

        This is the shape that was ALREADY rejected before the capability key —
        the fix must equalize the two declaration channels by arming the fixed
        schema one, not by disarming this one.
        """
        from elspeth.plugins.transforms.field_mapper import FieldMapper

        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = FieldMapper(
            {
                "mapping": {"a": "c"},
                "schema": {"mode": "observed", "guaranteed_fields": ["a", "c"]},
            }
        )
        transform.node_id = "fm_open_guaranteed"
        transform.on_error = "discard"
        contract = SchemaContract(
            mode="OBSERVED",
            fields=(
                make_field("a", python_type=str, original_name="a", required=False, source="inferred"),
                make_field("c", python_type=str, original_name="c", required=False, source="inferred"),
            ),
            locked=True,
        )
        token = _make_token(data={"a": "1", "c": "2"}, token_id="tok_open_guaranteed", contract=contract)
        ctx = make_context()
        transform.on_start(ctx)

        with pytest.raises(PluginContractViolation, match="would overwrite existing input fields"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

    def test_open_branch_unresolved_original_header_collision_still_raises(self) -> None:
        """Removal-name abstention must not disarm the independent write gate.

        An original-header source is resolved only against row lineage, so the
        mapper cannot truthfully declare which input key it removes and leaves
        ``forwards_input_fields`` false. The open branch still deep-copies the
        row before writing ``full_name``; an existing target is therefore a
        real silent overwrite, not the fresh-dict behavior of ``select_only``.
        """
        from elspeth.plugins.transforms.field_mapper import FieldMapper

        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = FieldMapper(
            {
                "mapping": {"Name": "full_name"},
                "select_only": False,
                "schema": {"mode": "observed"},
            }
        )
        transform.node_id = "fm_open_original"
        transform.on_error = "discard"
        contract = SchemaContract(
            mode="OBSERVED",
            fields=(
                make_field("name", python_type=str, original_name="Name", required=False, source="inferred"),
                make_field("full_name", python_type=str, original_name="full_name", required=False, source="inferred"),
            ),
            locked=True,
        )
        token = _make_token(
            data={"name": "Ada", "full_name": "Existing"},
            token_id="tok_open_original",
            contract=contract,
        )
        ctx = make_context()
        transform.on_start(ctx)

        assert transform.forwards_input_fields is False
        with pytest.raises(PluginContractViolation, match="would overwrite existing input fields"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

    def test_field_mapper_mapping_source_is_dispatched_as_a_required_input(self) -> None:
        """The executor enforces d4's derived source before process(); an unproven miss routes."""
        from elspeth.plugins.transforms.field_mapper import FieldMapper

        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            declared_input_proof={"fm_required_source": frozenset()},
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = FieldMapper(
            {
                "mapping": {"maybe_field": "output"},
                "select_only": True,
                "schema": {"mode": "observed"},
            }
        )
        transform.node_id = "fm_required_source"
        transform.on_error = "discard"
        ctx = make_context()
        transform.on_start(ctx)

        missing_contract = SchemaContract(
            mode="OBSERVED",
            fields=(make_field("other", python_type=str, original_name="other", required=False, source="inferred"),),
            locked=True,
        )
        present_contract = SchemaContract(
            mode="OBSERVED",
            fields=(
                make_field(
                    "maybe_field",
                    python_type=str,
                    original_name="maybe_field",
                    required=False,
                    source="inferred",
                ),
            ),
            locked=True,
        )

        with pytest.raises(DeclaredInputFieldAbsentViolation, match="maybe_field"):
            executor.execute_transform(
                transform,
                _make_token(
                    data={"other": "value"},
                    token_id="tok_missing_mapping_source",
                    contract=missing_contract,
                ),
                ctx,
                attempt=FIRST_NODE_ATTEMPT,
            )

        result, updated_token, error_sink = executor.execute_transform(
            transform,
            _make_token(
                data={"maybe_field": "value"},
                token_id="tok_present_mapping_source",
                contract=present_contract,
            ),
            ctx,
            attempt=FIRST_NODE_ATTEMPT,
        )

        assert result.status == "success"
        assert error_sink is None
        assert updated_token.row_data.to_dict() == {"output": "value"}

    def test_empty_declared_output_fields_skips_collision_check(self) -> None:
        """Transform with empty declared_output_fields passes through without collision check.

        Transforms that don't add fields (e.g., passthrough, truncate) have
        declared_output_fields = frozenset(). The executor skips the check entirely.
        """
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        contract = _make_contract()
        transform = _make_transform(declared_output_fields=frozenset())
        transform.process.return_value = TransformResult.success(
            make_row({"value": "processed"}, contract=contract),
            success_reason={"action": "test"},
        )
        token = _make_token(contract=contract)
        ctx = make_context()

        result, updated_token, _error_sink = executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        assert result.status == "success"
        assert updated_token.row_data["value"] == "processed"

    def test_collision_raises_before_process_is_called(self) -> None:
        """Collision check runs BEFORE transform.process() — no wasted API calls.

        This is the key efficiency property: expensive external calls (LLM, HTTP)
        are never made when we already know the output will collide with the input.
        """
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(
            declared_output_fields=frozenset({"value"}),
            passes_through_input=True,
        )
        token = _make_token(data={"value": "test"})
        ctx = make_context()

        with pytest.raises(PluginContractViolation):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        # process() must NOT have been called
        transform.process.assert_not_called()

    def test_no_collision_when_declared_fields_disjoint_from_input(self) -> None:
        """No collision raised when declared output fields don't overlap with input."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        output_contract = SchemaContract(
            mode="FLEXIBLE",
            fields=(
                make_field("value", str, original_name="value", required=True, source="declared"),
                make_field("new_field", str, original_name="new_field", required=True, source="declared"),
                make_field("another_new", str, original_name="another_new", required=True, source="declared"),
            ),
            locked=True,
        )
        transform = _make_transform(
            declared_output_fields=frozenset({"new_field", "another_new"}),
        )
        transform.process.return_value = TransformResult.success(
            make_row(
                {"value": "test", "new_field": "added", "another_new": "also added"},
                contract=output_contract,
            ),
            success_reason={"action": "test"},
        )
        token = _make_token(contract=_make_contract())
        ctx = make_context()

        result, _, _ = executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        assert result.status == "success"
        transform.process.assert_called_once()

    # --- PipelineRow handling (merged from test_executor_pipeline_row.py) ---

    def test_passes_pipeline_row_to_plugin(self) -> None:
        """TransformExecutor should pass PipelineRow (not dict) to transform.process()."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        contract = _make_contract()
        transform = _make_transform()
        transform.process.return_value = TransformResult.success(
            make_row({"value": "processed"}, contract=contract),
            success_reason={"action": "test"},
        )
        token = _make_token(contract=contract)
        ctx = make_context()

        executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        transform.process.assert_called_once()
        passed_row = transform.process.call_args[0][0]
        assert isinstance(passed_row, PipelineRow), f"Expected PipelineRow, got {type(passed_row)}"
        assert passed_row["value"] == "test"

    def test_extracts_dict_for_landscape_recording(self) -> None:
        """Landscape recording should receive plain dict, not PipelineRow."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        contract = _make_contract()
        transform = _make_transform()
        transform.process.return_value = TransformResult.success(
            make_row({"value": "processed"}, contract=contract),
            success_reason={"action": "test"},
        )
        token = _make_token(contract=contract)
        ctx = make_context()

        executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        factory.execution.begin_node_state.assert_called_once()
        input_data = factory.execution.begin_node_state.call_args[1]["input_data"]
        assert isinstance(input_data, dict)
        assert type(input_data) is not PipelineRow  # type: ignore[comparison-overlap, unreachable]
        assert input_data == {"value": "test"}

    def test_sets_ctx_contract_from_token(self) -> None:
        """TransformExecutor should set ctx.contract from token.row_data.contract."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        contract = _make_contract()

        captured_contract = None

        def capture_ctx(row_data: Any, ctx: Any) -> TransformResult:
            nonlocal captured_contract
            captured_contract = ctx.contract
            return TransformResult.success(
                make_row({"value": "processed"}, contract=contract),
                success_reason={"action": "test"},
            )

        transform = _make_transform()
        transform.process = capture_ctx
        token = _make_token(contract=contract)
        ctx = make_context()
        assert ctx.contract is None

        executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        assert captured_contract is contract

    @pytest.mark.parametrize(("outer_state", "outer_operation"), [("previous_state", None), (None, "source_load")])
    def test_restores_ctx_execution_metadata_after_success(self, outer_state: str | None, outer_operation: str | None) -> None:
        """Per-token execution metadata must not leak after a successful transform."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        previous_contract = _make_output_contract()
        previous_token = _make_token(data={"value": "previous"}, token_id="tok_previous", contract=previous_contract)
        input_contract = _make_contract()
        token = _make_token(contract=input_contract)
        seen: dict[str, Any] = {}

        def capture_ctx(row_data: Any, call_ctx: Any) -> TransformResult:
            seen["state_id"] = call_ctx.state_id
            seen["operation_id"] = call_ctx.operation_id
            seen["node_id"] = call_ctx.node_id
            seen["contract"] = call_ctx.contract
            seen["token"] = call_ctx.token
            return TransformResult.success(
                make_row({"value": "processed"}, contract=input_contract),
                success_reason={"action": "test"},
            )

        transform = _make_transform()
        transform.process = capture_ctx
        ctx = make_context()
        ctx.state_id = outer_state
        ctx.operation_id = outer_operation
        ctx.node_id = "previous_node"
        ctx.contract = previous_contract
        ctx.token = previous_token

        executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        assert seen["state_id"] == "state_001"
        assert seen["operation_id"] is None
        assert seen["node_id"] == "node_1"
        assert seen["contract"] is input_contract
        assert seen["token"] is token
        assert ctx.state_id == outer_state
        assert ctx.operation_id == outer_operation
        assert ctx.node_id == "previous_node"
        assert ctx.contract is previous_contract
        assert ctx.token is previous_token

    def test_restores_ctx_execution_metadata_after_error_result(self) -> None:
        """Per-token execution metadata must not leak after TransformResult.error."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        previous_contract = _make_output_contract()
        previous_token = _make_token(data={"value": "previous"}, token_id="tok_previous", contract=previous_contract)
        input_contract = _make_contract()
        token = _make_token(contract=input_contract)
        transform = _make_transform(on_error="discard")
        transform.process.return_value = TransformResult.error(reason={"reason": "content_filtered"})
        ctx = make_context()
        ctx.landscape = factory.execution
        ctx.state_id = "previous_state"
        ctx.node_id = "previous_node"
        ctx.contract = previous_contract
        ctx.token = previous_token

        executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        assert ctx.state_id == "previous_state"
        assert ctx.node_id == "previous_node"
        assert ctx.contract is previous_contract
        assert ctx.token is previous_token

    def test_restores_ctx_execution_metadata_after_exception(self) -> None:
        """Per-token execution metadata must not leak when transform.process crashes."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        previous_contract = _make_output_contract()
        previous_token = _make_token(data={"value": "previous"}, token_id="tok_previous", contract=previous_contract)
        input_contract = _make_contract()
        token = _make_token(contract=input_contract)

        def crash(row_data: Any, call_ctx: Any) -> TransformResult:
            assert call_ctx.state_id == "state_001"
            assert call_ctx.node_id == "node_1"
            assert call_ctx.contract is input_contract
            assert call_ctx.token is token
            raise RuntimeError("plugin crash")

        transform = _make_transform()
        transform.process = crash
        ctx = make_context()
        ctx.state_id = "previous_state"
        ctx.node_id = "previous_node"
        ctx.contract = previous_contract
        ctx.token = previous_token

        with pytest.raises(RuntimeError, match="plugin crash"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        assert ctx.state_id == "previous_state"
        assert ctx.node_id == "previous_node"
        assert ctx.contract is previous_contract
        assert ctx.token is previous_token

    def test_exception_carries_failed_node_state_id(self) -> None:
        """A transform crash must carry the failed node-state id on the exception.

        ctx.state_id is scope-restored before the exception reaches the
        processor's retryable-error conversion, so the exception itself is the
        only channel that can attribute the DIVERT routing_event to the state
        that actually failed.
        """
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        token = _make_token(contract=_make_contract())

        def crash(row_data: Any, call_ctx: Any) -> TransformResult:
            raise ConnectionError("connection reset")

        transform = _make_transform()
        transform.process = crash
        ctx = make_context()

        with pytest.raises(ConnectionError) as exc_info:
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        assert stamped_node_state_id(exc_info.value) == "state_001"

    def test_stamped_node_state_id_does_not_invoke_dynamic_attribute(self) -> None:
        class _ForgedStampedException(Exception):
            @property
            def _elspeth_node_state_id(self) -> str:
                raise AssertionError("dynamic stamp property must not be invoked")

        assert stamped_node_state_id(_ForgedStampedException("boom")) is None

    def test_plugin_contract_violation_keeps_structured_failure_evidence(self) -> None:
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform()
        violation = PluginContractViolation("plugin rejected row")
        transform.process.side_effect = violation

        with pytest.raises(PluginContractViolation) as caught:
            executor.execute_transform(transform, _make_token(), make_context(), attempt=FIRST_NODE_ATTEMPT)

        assert caught.value is violation
        failure = _single_complete_node_state_kwargs(factory, status=NodeStateStatus.FAILED)["error"]
        assert failure.context == violation.to_audit_dict()

    def test_creates_pipeline_row_from_result(self) -> None:
        """Updated token should have PipelineRow with output contract."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        input_contract = _make_contract()
        output_contract = SchemaContract(
            fields=(
                make_field("value", python_type=str, original_name="'value'", required=True, source="declared"),
                make_field("processed", python_type=bool, original_name="'processed'", required=True, source="declared"),
            ),
            mode="FLEXIBLE",
            locked=True,
        )
        transform = _make_transform()
        transform.process.return_value = TransformResult.success(
            make_row({"value": "processed", "processed": True}, contract=output_contract),
            success_reason={"action": "test"},
        )
        token = _make_token(contract=input_contract)
        ctx = make_context()

        _result, updated_token, _error_sink = executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        assert isinstance(updated_token.row_data, PipelineRow)
        assert updated_token.row_data["value"] == "processed"
        assert updated_token.row_data["processed"] is True
        assert updated_token.row_data.contract is output_contract

    def test_error_preserves_original_token(self) -> None:
        """When transform returns error, token should be unchanged."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        contract = _make_contract()
        transform = _make_transform(on_error="discard")
        transform.process.return_value = TransformResult.error(
            reason={"reason": "test_error"},
        )
        token = _make_token(contract=contract)
        ctx = make_context()
        ctx.landscape = factory.execution

        _result, updated_token, _error_sink = executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        assert updated_token is token
        assert updated_token.row_data is token.row_data

    # --- Invariant guard tests (elspeth-8c9b58a679) ---

    def test_on_start_not_called_raises_orchestration_invariant_not_a_routable_violation(self) -> None:
        """The lifecycle guard is a RUN-scoped fault and must stay fatal.

        Every other preflight check is a function of the row, so routing it
        per-row through ``on_error`` is honest. This one is a function of the
        run: ``on_start()`` either ran for this transform or it did not,
        identically for every row. As a Tier-2 ``PluginContractViolation`` it
        became routable with elspeth-181db83da7, which quarantined the whole
        dataset and reported PARTIAL — the disposition ADR-008 §Alternative 3
        rejects. It is an ``OrchestrationInvariantError`` (TIER_1-registered)
        so the run crashes instead.
        """
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform()
        transform._on_start_called = False  # Simulate missing lifecycle call
        token = _make_token(token_id="tok_lifecycle")
        ctx = make_context()

        with pytest.raises(OrchestrationInvariantError, match="before on_start") as exc_info:
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        # The tier is the load-bearing property, not the class name: it is what
        # makes the processor re-raise instead of converting.
        assert isinstance(exc_info.value, TIER_1_ERRORS)
        assert not isinstance(exc_info.value, PluginContractViolation)
        factory.data_flow.record_token_outcome.assert_not_called()

    def test_on_error_none_raises_orchestration_invariant_error(self) -> None:
        """on_error=None invariant: last-line defense if config layer regresses."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(on_error=None)  # Simulate config regression
        transform.process.return_value = TransformResult.error(
            reason={"reason": "test_error"},
        )
        token = _make_token()
        ctx = make_context()
        ctx.landscape = factory.execution

        with pytest.raises(OrchestrationInvariantError, match="on_error=None"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

    def test_error_reason_none_raises_orchestration_invariant_error(self) -> None:
        """reason=None invariant: prevents incomplete audit records from error results."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(on_error="discard")
        # Construct a valid error result, then corrupt it to bypass __post_init__
        # This simulates a hypothetical bug in TransformResult construction.
        result = TransformResult.error(reason={"reason": "placeholder"})  # type: ignore[typeddict-item]  # throwaway; corrupted to None below
        object.__setattr__(result, "reason", None)
        transform.process.return_value = result
        token = _make_token()
        ctx = make_context()
        ctx.landscape = factory.execution

        with pytest.raises(OrchestrationInvariantError, match="reason is None"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

    def test_success_with_no_output_data_raises_runtime_error(self) -> None:
        """Success with no output data: prevents empty results entering audit trail."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform()
        # Construct a valid success result, then strip output to bypass __post_init__
        result = TransformResult.success(
            make_row({"value": "test"}, contract=_make_contract()),
            success_reason={"action": "test"},
        )
        object.__setattr__(result, "row", None)
        object.__setattr__(result, "rows", None)
        transform.process.return_value = result
        token = _make_token()
        ctx = make_context()

        with pytest.raises(RuntimeError, match="success but has no output data"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

    @pytest.mark.parametrize("can_drop_rows", [False, True])
    def test_success_empty_requires_pass_through_declaration(self, can_drop_rows: bool) -> None:
        """``success_empty()`` is reserved for pass-through filters only."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(passes_through_input=False, can_drop_rows=can_drop_rows)
        transform.process.return_value = TransformResult.success_empty(success_reason={"action": "filtered"})
        token = _make_token()
        ctx = make_context()

        with pytest.raises(ZeroEmissionSuccessContractViolation) as exc_info:
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        assert exc_info.value.passes_through_input is False
        assert exc_info.value.can_drop_rows is can_drop_rows
        # This class is Tier 2 and therefore ROUTED, so the on_error
        # destination — not the executor — writes the token's terminal outcome
        # (elspeth-181db83da7). The executor keeps it out of
        # ``_record_terminal_contract_failure`` via a dedicated ``except``
        # ahead of the recording clause. Folding that clause back into the
        # tuple below it is caught by mypy (the recording method's annotation
        # excludes this class), but NOT by any assertion — until this one.
        factory.data_flow.record_token_outcome.assert_not_called()


# =============================================================================
# Regression: B1 — TransformExecutor post-processing terminality
# =============================================================================


class TestRecordTransformErrorWithRouting:
    """Shared transform-error audit helper (elspeth-aeb0a8f756).

    Both the executor's error-result branch and the processor's
    retryable-exception conversion route through this one helper, so audit
    drift between the two paths can only come from their arguments. The one
    argument divergence — the executor passes a plain dict row, the
    processor a PipelineRow — is pinned canonically identical here.
    """

    def _call(
        self,
        *,
        on_error: str,
        state_id: str | None = "state-1",
        row: object | None = None,
    ) -> tuple[list[dict[str, object]], MagicMock]:
        from elspeth.engine.executors.transform import record_transform_error_with_routing

        factory = _make_factory()
        transform = _make_transform(on_error=on_error)
        token = _make_token()
        ctx = make_context(token=token)
        ctx.landscape = factory.execution

        record_transform_error_with_routing(
            decision_kind=PendingDecisionKind.TRANSFORM_ERROR,
            ctx=ctx,
            execution=factory.execution,
            error_edge_ids={NodeID("node_1"): "edge-err-1"},
            state_id=state_id,
            token=token,
            transform=transform,
            row=row if row is not None else {"field": "value"},
            error_details={"reason": "network_error", "error": "boom"},
            on_error=on_error,
        )
        return [call.kwargs for call in factory.execution.record_transform_error.call_args_list], factory.execution

    def test_dict_and_pipeline_row_rows_canonicalize_identically(self) -> None:
        """The executor passes a dict, the processor a PipelineRow — the
        persisted row_hash must be identical (canonicalization normalizes
        PipelineRow via .to_dict())."""
        from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
        from elspeth.core.canonical import stable_hash

        data = {"field": "value", "n": 42}
        contract = SchemaContract(mode="OBSERVED", fields=(), locked=False)
        assert stable_hash(data) == stable_hash(PipelineRow(dict(data), contract))

    def test_discard_records_error_but_skips_routing_event(self) -> None:
        recorded, execution = self._call(on_error="discard", state_id=None)

        assert len(recorded) == 1
        assert recorded[0]["destination"] == "discard"
        execution.record_routing_event.assert_not_called()

    def test_divert_records_routing_event_with_same_error_details(self) -> None:
        recorded, execution = self._call(on_error="error_sink")

        assert len(recorded) == 1
        execution.record_routing_event.assert_called_once()
        kwargs = execution.record_routing_event.call_args[1]
        assert kwargs["state_id"] == "state-1"
        assert kwargs["edge_id"] == "edge-err-1"
        assert kwargs["mode"] == RoutingMode.DIVERT
        assert kwargs["reason"] == recorded[0]["error_details"]

    def test_scrubs_freeform_error_payload_before_transform_error_and_divert_audit(self) -> None:
        from elspeth.engine.executors.transform import record_transform_error_with_routing

        factory = _make_factory()
        transform = _make_transform(on_error="error_sink")
        token = _make_token()
        ctx = make_context(token=token)
        ctx.landscape = factory.execution
        raw_secret = "https://blob.example/path?sig=ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"
        api_key = "FAKE_TOKEN_PLACEHOLDER"

        record_transform_error_with_routing(
            decision_kind=PendingDecisionKind.TRANSFORM_ERROR,
            ctx=ctx,
            execution=factory.execution,
            error_edge_ids={NodeID("node_1"): "edge-err-1"},
            state_id="state-1",
            token=token,
            transform=transform,
            row={"field": "value"},
            error_details={
                "reason": "api_error",
                "error": f"provider failed: {raw_secret}",
                "message": f"request failed for {raw_secret}",
                "provider": "azure",
                "response": {
                    "headers": {"authorization": f"Bearer {api_key}"},
                    "events": [{"message": f"attempt used {raw_secret}"}],
                },
            },
            on_error="error_sink",
        )

        factory.execution.record_transform_error.assert_called_once()
        transform_error_details = factory.execution.record_transform_error.call_args.kwargs["error_details"]
        routing_reason = factory.execution.record_routing_event.call_args.kwargs["reason"]
        assert transform_error_details == {
            "reason": "api_error",
            "error": "<redacted-secret>",
            "message": "<redacted-secret>",
            "provider": "azure",
            "response": {
                "headers": {"authorization": "<redacted-secret>"},
                "events": ({"message": "<redacted-secret>"},),
            },
        }
        assert routing_reason == transform_error_details
        assert raw_secret not in repr(transform_error_details)
        assert raw_secret not in repr(routing_reason)
        assert api_key not in repr(transform_error_details)
        assert api_key not in repr(routing_reason)

    def test_divert_without_state_id_raises_invariant(self) -> None:
        from elspeth.engine.executors.transform import record_transform_error_with_routing

        factory = _make_factory()
        transform = _make_transform(on_error="error_sink")
        token = _make_token()
        ctx = make_context()
        ctx.record_transform_error = MagicMock(spec=ctx.record_transform_error)  # type: ignore[method-assign]

        with pytest.raises(OrchestrationInvariantError, match="state_id is required"):
            record_transform_error_with_routing(
                decision_kind=PendingDecisionKind.TRANSFORM_ERROR,
                ctx=ctx,
                execution=factory.execution,
                error_edge_ids={NodeID("node_1"): "edge-err-1"},
                state_id=None,
                token=token,
                transform=transform,
                row={"field": "value"},
                error_details={"reason": "shutdown_requested", "error": "shutdown requested"},
                on_error="error_sink",
            )

        ctx.record_transform_error.assert_not_called()
        factory.execution.record_routing_event.assert_not_called()


class TestTransformExecutorTerminality:
    """Regression tests for B1: TransformExecutor post-processing failures.

    Before the NodeStateGuard fix, failures in output hashing or contract
    evolution occurred OUTSIDE the try/except block, leaving node_states
    permanently OPEN in the audit trail.

    These tests verify that post-processing failures are caught by the guard
    and result in FAILED node_states, not orphan OPEN states.
    """

    def test_output_hash_failure_marks_state_failed(self) -> None:
        """Output hash failure (non-canonical data) → state FAILED, not OPEN.

        Regression: B1 — stable_hash raises PluginContractViolation for
        NaN/Infinity output, but this happened after the old try/except,
        leaving the state OPEN.
        """
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform()

        # Make transform return a row that will fail hashing
        # (inject side effect: process succeeds but output_hash computation raises)
        contract = _make_contract()
        good_row = make_row({"value": "test"}, contract=contract)
        transform.process.return_value = TransformResult.success(
            good_row,
            success_reason={"action": "tested"},
        )

        token = _make_token()
        ctx = make_context()

        # Monkey-patch the executor's stable_hash to fail. The executor hashes
        # only the output: the input hash is the one begin_node_state()
        # recorded, read back from the guard's opened state.
        call_count = 0

        def failing_hash(data: Any) -> str:
            nonlocal call_count
            call_count += 1
            raise ValueError("NaN detected in output")

        import elspeth.engine.executors.transform as transform_mod

        original_ref = transform_mod.stable_hash  # type: ignore[attr-defined]
        transform_mod.stable_hash = failing_hash  # type: ignore[attr-defined, assignment]
        try:
            with pytest.raises(PluginContractViolation, match="non-canonical data"):
                executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)
        finally:
            transform_mod.stable_hash = original_ref  # type: ignore[attr-defined]

        assert call_count == 1  # output hash only; no executor-side input re-hash

        # State must be FAILED (auto-completed by guard), not OPEN
        factory.execution.complete_node_state.assert_called_once()
        kwargs = factory.execution.complete_node_state.call_args[1]
        assert kwargs["status"] == NodeStateStatus.FAILED
        assert kwargs["error"].phase == "transform_execution"

        # ...while the token's fate is decided one layer up. A canonicalization
        # violation is Tier 2, so the processor converts it into a routable
        # transform error and the on_error destination writes the token's single
        # terminal outcome (elspeth-181db83da7). Recording FAILURE/UNROUTED here
        # as well — which is what elspeth-82d4c5146c added while the violation
        # still aborted the run — is a duplicate the audit store rejects.
        factory.data_flow.record_token_outcome.assert_not_called()

    @pytest.mark.parametrize(
        ("declared", "invalid_name"),
        [(True, False), (False, False), (False, True)],
        ids=["declared-field", "undeclared-field", "invalid-key"],
    )
    def test_non_canonical_output_violation_names_no_emitted_value(self, declared: bool, invalid_name: bool) -> None:
        """An out-of-range integer is reported by type, row and declared field — never by value.

        ``rfc8785`` renders the value in its own error text; the violation is
        routed, so that text would reach transform_errors, the DIVERT reason
        and the failed state.
        """
        from elspeth.contracts import PluginSchema

        class DeclaredOutput(PluginSchema):
            value: int

        bigint = 2**60 + 12345
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform()
        if declared:
            transform.output_schema = DeclaredOutput
        emitted = {"\ud800": 1} if invalid_name else {"value": bigint}
        transform.process.return_value = TransformResult.success(
            make_row(emitted, contract=_make_contract()), success_reason={"action": "tested"}
        )

        with pytest.raises(PluginContractViolation) as excinfo:
            executor.execute_transform(transform, _make_token(), make_context(), attempt=FIRST_NODE_ATTEMPT)

        message = str(excinfo.value)
        assert str(bigint) not in message
        located = "emitted row 0 field 'value'" if declared else "emitted row 0, in a field its output schema does not declare"
        assert message.startswith(f"Transform 'test_transform' emitted non-canonical data at {located} (")
        assert "Error)" in message, "the exception type is reported"
        assert str(bigint) not in repr(factory.execution.complete_node_state.call_args.kwargs["error"])

    @pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")], ids=["nan", "inf", "-inf"])
    def test_non_finite_output_still_raises_routable_violation_with_one_executor_hash(self, bad_value: float) -> None:
        """NaN/Infinity output is a routed Tier-2 violation raised before guard.complete().

        Negative control for dropping the executor's input re-hash: the output
        hash stays in the executor because it is the canonicalization gate.
        The executor calls ``stable_hash`` exactly once per attempt (output);
        the input hash is the repository's, read from the opened state.
        """
        import elspeth.engine.executors.transform as transform_mod
        from elspeth.core.canonical import stable_hash as real_stable_hash

        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform()
        transform.process.return_value = TransformResult.success(
            make_row({"value": bad_value}, contract=_make_contract()), success_reason={"action": "test"}
        )
        executor_hash_calls = 0

        def counting_hash(data: Any) -> str:
            nonlocal executor_hash_calls
            executor_hash_calls += 1
            return real_stable_hash(data)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(transform_mod, "stable_hash", counting_hash)
            with pytest.raises(PluginContractViolation, match="non-canonical data") as excinfo:
                executor.execute_transform(transform, _make_token(), make_context(), attempt=FIRST_NODE_ATTEMPT)

        assert not isinstance(excinfo.value, TIER_1_ERRORS), "the violation must stay routable (Tier 2)"
        assert executor_hash_calls == 1
        kwargs = _single_complete_node_state_kwargs(factory, status=NodeStateStatus.FAILED)
        assert kwargs["error"].phase == "transform_execution"
        factory.data_flow.record_token_outcome.assert_not_called()

    def test_successful_attempt_hashes_only_output_in_executor(self) -> None:
        """One executor-side ``stable_hash`` per successful attempt; input hash comes from the opened state."""
        import elspeth.engine.executors.transform as transform_mod
        from elspeth.core.canonical import stable_hash as real_stable_hash

        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        contract = _make_contract()
        token = _make_token(contract=contract)
        output_row = make_row({"value": "out"}, contract=contract)
        transform = _make_transform()
        transform.process.return_value = TransformResult.success(output_row, success_reason={"action": "test"})
        hashed: list[Any] = []

        def counting_hash(data: Any) -> str:
            hashed.append(data)
            return real_stable_hash(data)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(transform_mod, "stable_hash", counting_hash)
            result, _, _ = executor.execute_transform(transform, token, make_context(), attempt=FIRST_NODE_ATTEMPT)

        assert hashed == [output_row]
        assert result.input_hash == factory.execution.begin_node_state.return_value.input_hash
        assert_stable_hash(result.input_hash, token.row_data.to_dict())

    def test_contract_evolution_failure_marks_state_failed(self) -> None:
        """Contract evolution failure → state FAILED, not COMPLETED-then-crash.

        Regression: B1 — before the fix, contract evolution happened AFTER
        complete(COMPLETED), so a failure left a misleading COMPLETED state.
        Now evolution happens BEFORE complete(), so the guard catches it.
        """
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform(declared_output_fields=frozenset({"new_field"}))

        output_contract = SchemaContract(
            mode="FLEXIBLE",
            fields=(
                make_field("value", str, original_name="value", required=True, source="declared"),
                make_field("new_field", str, original_name="new_field", required=True, source="declared"),
            ),
            locked=True,
        )
        # Return a row with a new field (triggers contract evolution)
        output_row = make_row({"value": "test", "new_field": "added"}, contract=output_contract)
        transform.process.return_value = TransformResult.success(
            output_row,
            success_reason={"action": "tested"},
        )

        token = _make_token()
        ctx = make_context()

        # Make contract propagation fail
        factory.data_flow.update_node_output_contract.side_effect = RuntimeError("contract evolution failed")

        with pytest.raises(RuntimeError, match="contract evolution failed"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        # State must be FAILED (guard auto-complete), NOT COMPLETED
        factory.execution.complete_node_state.assert_called_once()
        kwargs = factory.execution.complete_node_state.call_args[1]
        assert kwargs["status"] == NodeStateStatus.FAILED
        assert kwargs["error"].phase == "transform_execution"

    def test_successful_transform_still_completes_normally(self) -> None:
        """Sanity: guard does not interfere with normal success path."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = _make_transform()
        contract = _make_contract()
        transform.process.return_value = TransformResult.success(
            make_row({"value": "test"}, contract=contract),
            success_reason={"action": "tested"},
        )
        token = _make_token()
        ctx = make_context()

        result, _updated_token, error_sink = executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        assert result.status == "success"
        assert error_sink is None
        factory.execution.complete_node_state.assert_called_once()
        kwargs = factory.execution.complete_node_state.call_args[1]
        assert kwargs["status"] == NodeStateStatus.COMPLETED


# =============================================================================
# Structural: FrameworkBugError/AuditIntegrityError re-raise pattern
# =============================================================================


class TestReRaiseGuardPattern:
    """Structural test: no except (FrameworkBugError, AuditIntegrityError) swallows or substitutes.

    The re-raise pattern is a safety-critical invariant across the codebase:
    system-level exceptions must NEVER be caught and wrapped, logged-and-swallowed,
    or transformed into a different exception. Nearly every handler says that as a
    lone bare ``raise``, but a body that records the terminal outcome first and
    then re-raises the SAME exception is equally valid and is what
    ``post_guided_plan`` does — so the gate measures the invariant (never return,
    always end in a raise, never substitute) rather than the statement count.

    This test uses AST parsing to verify the pattern is applied consistently
    across all source files, catching drift when someone refactors a try/except
    and accidentally removes or modifies the re-raise guard.
    """

    # Files where the handler intentionally does MORE than bare re-raise.
    # cli.py is the outermost boundary — it formats errors and sets exit codes.
    # sink.py has best-effort cleanup of OPEN node_states before re-raise —
    # without this, a system error leaves states permanently OPEN (a Tier 1
    # violation worse than the original error). See _best_effort_cleanup().
    # heartbeat.py latches Tier-1 errors instead of raising on the beat
    # thread's own stack (raising there would silently kill the daemon
    # thread, NOT fail closed); check_and_raise() re-raises the latched
    # exception verbatim at the next drain boundary (elspeth-d0ce4e12af).
    _HANDLER_ALLOWLIST = frozenset({"cli.py", "sink.py", "heartbeat.py"})
    # Handlers that hand a Tier-1 failure across a process boundary, keyed by
    # (path under src/, enclosing function) so no other handler in the file
    # shares the exemption. The template render worker is a spawned child: an
    # exception escaping it cannot reach the parent's stack and is printed,
    # message and all, to the inherited stderr, where a message can quote row
    # data. So it replies ``render_tier1`` with the class name only, and the
    # parent (``_run_template_worker``) raises FrameworkBugError — heartbeat's
    # latch, across a pipe (elspeth-5887fb7928 S3).
    _PROCESS_BOUNDARY_LATCHES = frozenset({("elspeth/plugins/infrastructure/templates.py", "_serve_request")})

    def test_all_reraise_guards_have_bare_raise(self) -> None:
        """A TIER_1_ERRORS handler may never swallow or substitute the failure.

        ADR-008: a registered Tier-1 error bubbles typed and aborts. Most
        handlers say that as a lone bare ``raise``, and this gate used to
        require exactly that shape. Recording the terminal outcome first is
        also legitimate, and adjudicated: ``post_guided_plan`` has no
        enclosing lease guard to settle for it (unlike ``post_guided_start``,
        which delegates to ``lease_guard.finish_active_exception``), so its
        arm settles the operation row with its audit evidence, publishes the
        terminal progress event, and only then re-raises.

        What the shape is measured for is the invariant, not the statement
        count. No handler may:

        * ``return`` out of the handler, or end on any statement other than a
          ``raise`` — either way a path leaves the handler without the Tier-1
          failure and the caller reads a success or a lesser fault; or
        * ``raise`` some *other* exception, substituting for the integrity
          failure the caller must see.

        ``raise <caught name> from <secondary>`` is fine: the Tier-1 exception
        is still what escapes, with the secondary chained beneath it. A
        handler that binds no name (``except TIER_1_ERRORS:``) can therefore
        only re-raise bare. Nested ``def``/``lambda`` bodies are not this
        handler's control flow and are not inspected.

        Exception: the ``_HANDLER_ALLOWLIST`` files above are outermost
        boundaries that deliberately latch or format these errors rather than
        re-raising them in place.
        """
        import ast
        from pathlib import Path

        from tests.helpers.tree_gate import iter_gate_sources

        src_root = Path("src/elspeth")
        violations: list[str] = []
        latched: set[tuple[str, str]] = set()

        for parsed in iter_gate_sources(src_root):
            py_file = parsed.path
            if py_file.name in self._HANDLER_ALLOWLIST:
                continue
            # The innermost function around each handler: ast.walk visits an
            # outer function before the functions nested in it.
            enclosing: dict[int, str] = {}
            for function in ast.walk(parsed.tree):
                if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for inner in ast.walk(function):
                        if isinstance(inner, ast.ExceptHandler):
                            enclosing[id(inner)] = function.name

            for node in ast.walk(parsed.tree):
                if not isinstance(node, ast.ExceptHandler):
                    continue

                # Match: except TIER_1_ERRORS / except contract_errors.TIER_1_ERRORS
                if not _is_framework_audit_handler(node):
                    continue

                latch = (py_file.relative_to("src").as_posix(), enclosing.get(id(node), ""))
                if latch in self._PROCESS_BOUNDARY_LATCHES:
                    latched.add(latch)
                    continue

                where = f"{py_file.relative_to('src')}:{node.lineno}"
                owned = _handler_owned_nodes(node)

                for stmt in owned:
                    if isinstance(stmt, ast.Return):
                        violations.append(
                            f"{where}: except TIER_1_ERRORS handler returns at line {stmt.lineno} "
                            f"instead of re-raising — the Tier-1 failure is swallowed"
                        )

                # ``return`` is not the only way out. When the ``try`` sits in a
                # loop, a ``break``/``continue`` bound to THAT loop leaves the
                # handler while its last statement is still a ``raise``, so the
                # check below cannot see it.
                for stmt in _handler_escaping_jumps(node):
                    violations.append(
                        f"{where}: except TIER_1_ERRORS handler leaves via "
                        f"{type(stmt).__name__.lower()} at line {stmt.lineno} instead of "
                        f"re-raising — the Tier-1 failure is swallowed by the enclosing loop"
                    )

                # A handler whose last statement is not a raise has a path that
                # falls out of it, which swallows the failure just as quietly.
                last = node.body[-1]
                if not isinstance(last, ast.Raise):
                    violations.append(
                        f"{where}: except TIER_1_ERRORS handler ends on {type(last).__name__} "
                        f"at line {last.lineno} rather than a re-raise — a path falls out of "
                        f"the handler carrying no Tier-1 failure"
                    )

                for stmt in owned:
                    if not isinstance(stmt, ast.Raise) or stmt.exc is None:
                        continue  # a bare ``raise`` re-raises the caught exception
                    if node.name is not None and isinstance(stmt.exc, ast.Name) and stmt.exc.id == node.name:
                        continue  # ``raise <caught name> [from ...]`` keeps the Tier-1 primary
                    violations.append(
                        f"{where}: except TIER_1_ERRORS handler raises a substituted exception "
                        f"at line {stmt.lineno} instead of the caught Tier-1 failure"
                    )

                # ``raise <caught name>`` is a re-raise only while that name still
                # binds the caught exception, so any rebinding of it is refused
                # outright rather than tracked. The check asks the OVER-
                # approximating question — is this name bound anywhere under the
                # handler, by any binding form? — because enumerating the
                # spellings a reviewer thinks of is how the previous version let
                # ``match ... as exc`` and ``import x as exc`` through.
                if node.name is not None and node.name in _names_bound_anywhere_in(node):
                    violations.append(
                        f"{where}: except TIER_1_ERRORS handler rebinds its caught name "
                        f"'{node.name}' — a later `raise {node.name}` would no longer "
                        f"re-raise the Tier-1 failure (rename the inner binding)"
                    )

        assert not violations, f"Re-raise guard violations found ({len(violations)}):\n" + "\n".join(f"  - {v}" for v in violations)
        # A latch entry that no longer matches a handler is stale, not harmless.
        assert latched == set(self._PROCESS_BOUNDARY_LATCHES), (
            f"stale process-boundary latch entries: {set(self._PROCESS_BOUNDARY_LATCHES) - latched}"
        )

    def test_minimum_reraise_guard_count(self) -> None:
        """Verify the expected number of re-raise guards exist (drift detection).

        If this count drops, someone removed a guard.  If it increases, they
        added one (which is fine — update the expected count).
        """
        import ast
        from pathlib import Path

        from tests.helpers.tree_gate import iter_gate_sources

        src_root = Path("src/elspeth")
        count = 0

        for parsed in iter_gate_sources(src_root):
            for node in ast.walk(parsed.tree):
                if isinstance(node, ast.ExceptHandler) and _is_framework_audit_handler(node):
                    count += 1

        # Current floor: 70 explicit except-TIER_1_ERRORS handlers after the
        # retired authoring path was removed. Some explicit "except TIER_1_ERRORS:
        # raise" guards were replaced by narrowed exception clauses (e.g. "except
        # SQLAlchemyError") that provide the same protection implicitly — T1 errors
        # are not SQLAlchemyErrors, so they propagate naturally. This ratchet counts
        # the explicit pattern only; update the floor when a legitimate refactor changes it.
        assert count >= 70, (
            f"Expected at least 70 TIER_1_ERRORS re-raise guards, found {count}. A TIER_1_ERRORS guard may have been removed."
        )


# =============================================================================
# TestTransformExecutorBatchPath
# =============================================================================


class TestTransformExecutorBatchPath:
    """Tests for the row-pipelined batch runtime path in TransformExecutor.

    The executor has an entirely separate branch for transforms that inherit
    the nominal BatchTransformRuntime contract: adapter creation, register(),
    accept(), waiter.wait(), and timeout-eviction. These tests verify that
    branch at the executor level.
    """

    def test_transform_executor_uses_contract_class_not_plugin_mixin_import(self) -> None:
        source = Path("src/elspeth/engine/executors/transform.py").read_text(encoding="utf-8")

        assert "elspeth.plugins.infrastructure.batching.mixin" not in source
        assert "BatchTransformRuntime" in source

    def test_batch_transform_mixin_is_nominal_runtime_subclass(self) -> None:
        """Dispatch is nominal (ADR-032): the mixin inherits BatchTransformRuntime,
        and a structural look-alike that does NOT inherit it is refused."""
        from elspeth.contracts import BatchTransformRuntime
        from elspeth.plugins.infrastructure.batching.mixin import BatchTransformMixin

        assert issubclass(BatchTransformMixin, BatchTransformRuntime)

        class _ConcreteBatchTransform(BatchTransformMixin):
            def __init__(self) -> None:
                self.node_id = "node_batch"
                self._pool_size = 4
                self._batch_wait_timeout = 2.5

            def accept(self, row: PipelineRow, ctx: Any) -> None:
                pass

            def connect_output(self, output: Any, max_pending: int = 30) -> None:
                pass

        transform = _ConcreteBatchTransform()

        assert isinstance(transform, BatchTransformRuntime)
        assert transform.batch_pool_size == 4
        assert transform.batch_wait_timeout == 2.5

        class _StructuralImpostor:
            """Implements every member structurally without inheriting."""

            node_id = "node_batch"
            batch_runtime_enabled = True
            batch_pool_size = 4
            batch_wait_timeout = 2.5

            def accept(self, row: PipelineRow, ctx: Any) -> None:
                pass

            def connect_output(self, output: Any, max_pending: int = 30) -> None:
                pass

            def evict_submission(self, token_id: str, state_id: str) -> bool:
                return True

        assert not isinstance(_StructuralImpostor(), BatchTransformRuntime)

    # --- Helpers ---

    @staticmethod
    def _make_batch_transform(
        name: str = "batch_transform",
        node_id: str | None = "node_batch",
        on_error: str | None = None,
        pool_size: int = 5,
        batch_wait_timeout: float = 10.0,
    ) -> MagicMock:
        """Create a mock transform that inherits the nominal batch runtime contract.

        Built on a real mixin subclass so nominal isinstance dispatch succeeds
        while all methods remain mockable.
        """
        from elspeth.plugins.infrastructure.batching.mixin import BatchTransformMixin

        class _FakeBatchTransform(BatchTransformMixin):
            is_batch_aware = False

            @property
            def declared_read_fields(self) -> frozenset[str]:
                # TransformProtocol spelling surface: this fake declares only its declared_input_fields.
                return frozenset(self.declared_input_fields)

            @property
            def declared_created_fields(self) -> frozenset[str]:
                # TransformProtocol spelling surface: this fake creates only its declared_output_fields.
                return frozenset(self.declared_output_fields)

            def output_field_declarations(self) -> dict[str, OutputFieldDeclaration]:
                # TransformProtocol stamp table: this fake publishes no declared output types.
                return {}

            def carried_output_sources(self) -> dict[str, str]:
                return {}

            output_schema = _PermissiveSchema

            def __init__(self) -> None:
                self.name = name
                self.node_id = node_id
                self.on_error = on_error
                self.declared_output_fields = frozenset()
                self.declared_input_fields = frozenset()
                self.is_batch_aware = False
                self.input_schema = _PermissiveSchema  # Accepts any row — validation is a no-op
                self.output_schema = _PermissiveSchema  # Accepts any row — validation is a no-op
                self._on_start_called = True
                self._pool_size = pool_size
                self._batch_wait_timeout = batch_wait_timeout
                self.passes_through_input = False
                self.forwards_input_fields = False
                self.removed_input_fields = frozenset()
                self.can_drop_rows = False
                self._output_schema_config = None
                self.accept = _CallRecorder()
                self.connect_output = _CallRecorder()
                self.evict_submission = _CallRecorder(return_value=True)
                self.effective_static_contract = _CallRecorder(return_value=frozenset())

        t = _FakeBatchTransform()
        return t

    # --- Mixin detection ---

    def test_batch_path_invoked_for_mixin_transform(self) -> None:
        """When transform implements batch runtime protocol, accept() is called instead of process()."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        contract = _make_contract()
        transform = self._make_batch_transform()

        # Configure the adapter's waiter to return a successful result
        success_result = TransformResult.success(
            make_row({"value": "batch_out"}, contract=contract),
            success_reason={"action": "batched"},
        )

        # Mock _get_batch_adapter to return a controlled adapter
        mock_waiter = _BatchWaiterDouble(return_value=success_result)
        mock_adapter = _BatchAdapterDouble(mock_waiter)
        _install_batch_adapter(executor, mock_adapter)

        token = _make_token(contract=contract)
        ctx = make_context()

        result, _updated_token, error_sink = executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        # accept() called (batch path taken)
        transform.accept.assert_called_once()
        assert result.status == "success"
        assert error_sink is None

    def test_batch_transform_helper_declares_non_aggregation_batch_flag(self) -> None:
        """BatchTransformMixin helper mocks must satisfy declared-input role checks.

        The executor's mixin path is distinct from aggregation's
        ``is_batch_aware=True`` protocol. Declaration pre-checks now validate
        ``is_batch_aware`` on any transform exposing ``declared_input_fields``,
        so this helper must model the executor-path invariant explicitly.
        """
        transform = self._make_batch_transform()

        assert transform.is_batch_aware is False

    def test_timed_out_batch_keeps_original_claim_context(self) -> None:
        """Late batch work retains its claim after the scheduler restores ctx."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        contract = _make_contract()
        transform = self._make_batch_transform()
        waiter = _BatchWaiterDouble(side_effect=TimeoutError("timed out"))
        _install_batch_adapter(executor, _BatchAdapterDouble(waiter))
        token = _make_token(contract=contract)
        ctx = make_context(token=token)
        original_member = ctx.require_member_token()
        original_claim = ctx.require_work_item()

        with pytest.raises(TimeoutError, match="timed out"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        submitted_ctx = transform.accept.call_args[0][1]
        ctx.work_item = None
        ctx.member_token = None
        ctx.state_id = "next-attempt"

        assert submitted_ctx is not ctx
        assert submitted_ctx.require_work_item() is original_claim
        assert submitted_ctx.require_member_token() == original_member
        assert submitted_ctx.state_id == "state_001"

    def test_non_batch_transform_uses_process(self) -> None:
        """A regular transform (no batch runtime protocol) uses process(), not accept()."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        contract = _make_contract()
        transform = _make_transform()
        transform.process.return_value = TransformResult.success(
            make_row({"value": "sync_out"}, contract=contract),
            success_reason={"action": "synced"},
        )
        token = _make_token(contract=contract)
        ctx = make_context()

        result, _, _ = executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        transform.process.assert_called_once()
        assert result.status == "success"

    # --- Adapter creation and caching ---

    def test_get_batch_adapter_creates_and_caches(self) -> None:
        """_get_batch_adapter creates one adapter per node_id and reuses it."""
        from elspeth.engine.batch_adapter import SharedBatchAdapter

        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = self._make_batch_transform(node_id="node_A")

        adapter1 = executor._get_batch_adapter(transform)
        adapter2 = executor._get_batch_adapter(transform)

        assert isinstance(adapter1, SharedBatchAdapter)
        assert adapter1 is adapter2
        # connect_output called exactly once (on first creation)
        transform.connect_output.assert_called_once()

    def test_get_batch_adapter_separate_per_node_id(self) -> None:
        """Different node_ids get different adapters."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform_a = self._make_batch_transform(node_id="node_A")
        transform_b = self._make_batch_transform(node_id="node_B")

        adapter_a = executor._get_batch_adapter(transform_a)
        adapter_b = executor._get_batch_adapter(transform_b)

        assert adapter_a is not adapter_b

    def test_get_batch_adapter_raises_without_node_id(self) -> None:
        """_get_batch_adapter raises OrchestrationInvariantError if node_id is None."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = self._make_batch_transform(node_id=None)

        with pytest.raises(OrchestrationInvariantError, match="node_id must be set"):
            executor._get_batch_adapter(transform)

    def test_get_batch_adapter_caps_max_pending_to_max_workers(self) -> None:
        """When executor has max_workers, adapter max_pending is capped."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            max_workers=3,
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = self._make_batch_transform(pool_size=10)

        executor._get_batch_adapter(transform)

        # connect_output should receive min(pool_size=10, max_workers=3) = 3
        transform.connect_output.assert_called_once()
        call_kwargs = transform.connect_output.call_args
        assert call_kwargs[1]["max_pending"] == 3

    def test_get_batch_adapter_uses_pool_size_when_no_max_workers(self) -> None:
        """Without max_workers, adapter max_pending equals transform pool_size."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = self._make_batch_transform(pool_size=7)

        executor._get_batch_adapter(transform)

        call_kwargs = transform.connect_output.call_args
        assert call_kwargs[1]["max_pending"] == 7

    # --- Register / accept / wait flow ---

    def test_register_called_before_accept(self) -> None:
        """register() is called before accept() for correct waiter ordering."""
        from elspeth.contracts.plugin_context import PluginContext

        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        contract = _make_contract()
        transform = self._make_batch_transform()

        success_result = TransformResult.success(
            make_row({"value": "out"}, contract=contract),
            success_reason={"action": "test"},
        )
        mock_waiter = _BatchWaiterDouble(return_value=success_result)
        mock_adapter = _BatchAdapterDouble(mock_waiter)
        _install_batch_adapter(executor, mock_adapter)

        invocation_order: list[str] = []

        def register(token_id: str, state_id: str) -> _BatchWaiterDouble:
            invocation_order.append("register")
            return mock_waiter

        def accept(row: PipelineRow, context: PluginContext) -> None:
            invocation_order.append("accept")

        def wait(*, timeout: float, shutdown_event: threading.Event | None, waits: LimiterWaitClock) -> TransformResult:
            assert isinstance(waits, LimiterWaitClock)
            assert timeout == transform.batch_wait_timeout
            assert shutdown_event is None
            invocation_order.append("wait")
            return success_result

        mock_adapter.register.side_effect = register
        transform.accept.side_effect = accept
        mock_waiter.wait.side_effect = wait

        token = _make_token(contract=contract)
        ctx = make_context()

        executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        assert invocation_order == ["register", "accept", "wait"]
        mock_adapter.register.assert_called_once_with(token.token_id, "state_001")
        transform.accept.assert_called_once()
        mock_waiter.wait.assert_called_once()

    # --- Timeout and eviction ---

    @pytest.mark.parametrize("message", ["timed out", "", " "])
    def test_timeout_triggers_evict_submission(self, message: str) -> None:
        """TimeoutError from waiter.wait() calls evict_submission() on the batch runtime."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        contract = _make_contract()
        transform = self._make_batch_transform()

        timeout = TimeoutError(message)
        mock_waiter = _BatchWaiterDouble(side_effect=timeout)
        mock_adapter = _BatchAdapterDouble(mock_waiter)
        _install_batch_adapter(executor, mock_adapter)

        token = _make_token(contract=contract)
        ctx = make_context()

        with pytest.raises(TimeoutError) as caught:
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        assert caught.value is timeout
        # evict_submission called with (token_id, state_id)
        transform.evict_submission.assert_called_once_with(token.token_id, "state_001")

        # Node state recorded as FAILED before re-raise
        factory.execution.complete_node_state.assert_called_once()
        kwargs = factory.execution.complete_node_state.call_args[1]
        assert kwargs["status"] == NodeStateStatus.FAILED
        assert kwargs["error"].exception == (message if message.strip() else "TimeoutError")

    def test_eviction_failure_wraps_in_runtime_error(self) -> None:
        """If evict_submission() fails, the error is wrapped in RuntimeError."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        contract = _make_contract()
        transform = self._make_batch_transform()

        mock_waiter = _BatchWaiterDouble(side_effect=TimeoutError("timed out"))
        mock_adapter = _BatchAdapterDouble(mock_waiter)
        _install_batch_adapter(executor, mock_adapter)

        # Make evict_submission raise
        transform.evict_submission.side_effect = KeyError("buffer gone")

        token = _make_token(contract=contract)
        ctx = make_context()

        with pytest.raises(RuntimeError, match="Failed to evict timed-out submission"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)
        factory.execution.complete_node_state.assert_called_once()
        completion = factory.execution.complete_node_state.call_args.kwargs
        assert completion["status"] is NodeStateStatus.FAILED
        assert completion["error"].exception_type == "TimeoutError"
        assert completion["error"].phase is None

    def test_batch_waiter_deadline_refusal_keeps_open_attempt_and_submission(self) -> None:
        from elspeth.core.landscape.lease_deadlines import LeaseDeadlineExpiredError

        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = self._make_batch_transform()
        refusal = LeaseDeadlineExpiredError("completion reserve exhausted")
        _install_batch_adapter(executor, _BatchAdapterDouble(_BatchWaiterDouble(side_effect=refusal)))

        with pytest.raises(LeaseDeadlineExpiredError) as caught:
            executor.execute_transform(transform, _make_token(), make_context(), attempt=FIRST_NODE_ATTEMPT)

        assert caught.value is refusal
        transform.evict_submission.assert_not_called()
        factory.execution.complete_node_state.assert_not_called()

    def test_a_claim_lost_during_the_wait_releases_its_submission(self) -> None:
        """The worker goes on with other rows, so this one must not keep its FIFO slot."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = self._make_batch_transform()
        refusal = SchedulerLeaseLostError(work_item_id="item", lease_owner="worker", run_id="run")
        _install_batch_adapter(executor, _BatchAdapterDouble(_BatchWaiterDouble(side_effect=refusal)))

        with pytest.raises(SchedulerLeaseLostError) as caught:
            executor.execute_transform(transform, _make_token(), make_context(), attempt=FIRST_NODE_ATTEMPT)

        assert caught.value is refusal
        assert transform.evict_submission.call_count == 1
        factory.execution.complete_node_state.assert_not_called()

    def test_non_timeout_exception_does_not_evict(self) -> None:
        """Non-TimeoutError exceptions do NOT trigger eviction."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        contract = _make_contract()
        transform = self._make_batch_transform()

        mock_waiter = _BatchWaiterDouble(side_effect=ValueError("not a timeout"))
        mock_adapter = _BatchAdapterDouble(mock_waiter)
        _install_batch_adapter(executor, mock_adapter)

        token = _make_token(contract=contract)
        ctx = make_context()

        with pytest.raises(ValueError, match="not a timeout"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        transform.evict_submission.assert_not_called()

    # --- Error result path (batch) ---

    def test_batch_error_result_routes_to_error_sink(self) -> None:
        """Batch transform returning TransformResult.error() routes via on_error."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        transform = self._make_batch_transform(on_error="discard")

        error_result = TransformResult.error(reason={"reason": "batch_failed"})

        mock_waiter = _BatchWaiterDouble(return_value=error_result)
        mock_adapter = _BatchAdapterDouble(mock_waiter)
        _install_batch_adapter(executor, mock_adapter)

        token = _make_token()
        ctx = make_context()
        ctx.landscape = factory.execution

        _, _, error_sink = executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        assert error_sink == "discard"

    # --- Audit fields populated ---

    def test_batch_result_hashes_bind_to_input_and_output_payloads(self) -> None:
        """Batch transform hashes bind to the exact input batch and output payload."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )
        contract = _make_contract()
        transform = self._make_batch_transform()
        output_row = make_row({"value": "out"}, contract=contract)

        success_result = TransformResult.success(
            output_row,
            success_reason={"action": "batched"},
        )
        mock_waiter = _BatchWaiterDouble(return_value=success_result)
        mock_adapter = _BatchAdapterDouble(mock_waiter)
        _install_batch_adapter(executor, mock_adapter)

        token = _make_token(contract=contract)
        ctx = make_context()

        result, _, _ = executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        assert_stable_hash(result.input_hash, token.row_data.to_dict())
        assert_stable_hash(result.output_hash, output_row)
        assert result.duration_ms is not None
        assert result.duration_ms >= 0


def _is_framework_audit_handler(handler: object) -> bool:
    """Check if an except handler catches TIER_1_ERRORS."""
    import ast

    if not isinstance(handler, ast.ExceptHandler):
        return False

    if handler.type is None:
        return False

    # Match either the legacy bare name or the safer live-view module attribute:
    # ``except TIER_1_ERRORS`` or ``except contract_errors.TIER_1_ERRORS``.
    if isinstance(handler.type, ast.Name):
        return handler.type.id == "TIER_1_ERRORS"
    return isinstance(handler.type, ast.Attribute) and handler.type.attr == "TIER_1_ERRORS"


def _handler_owned_nodes(handler: object) -> list[object]:
    """Every node on an except handler's OWN path out, closures excluded.

    A ``return`` or ``raise`` inside a ``def``/``lambda`` the handler happens
    to declare belongs to that callable, not to the handler's control flow,
    so descending into one would report a violation the handler never commits.
    """
    import ast

    if not isinstance(handler, ast.ExceptHandler):
        return []

    nested = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
    owned: list[object] = []
    # The seed is filtered too: a ``def`` declared directly in the handler body
    # is as much someone else's control flow as one nested deeper, and skipping
    # it only on the recursive step would attribute a closure's ``return`` to
    # the handler that merely declares it.
    stack: list[ast.AST] = [stmt for stmt in handler.body if not isinstance(stmt, nested)]
    while stack:
        node = stack.pop()
        owned.append(node)
        for child in ast.iter_child_nodes(node):
            if isinstance(child, nested):
                continue
            stack.append(child)
    return owned


def _handler_escaping_jumps(handler: object) -> list[object]:
    """``break``/``continue`` statements that leave the handler without raising.

    A jump bound to a loop the handler ITSELF opens is ordinary control flow.
    One with no such loop around it binds to a loop outside the ``try``, so it
    carries the Tier-1 failure out of the handler silently — and because the
    handler can still END on a ``raise``, the last-statement check alone reads
    green. ``return`` is covered separately; these are the other two ways out.
    """
    import ast

    if not isinstance(handler, ast.ExceptHandler):
        return []

    nested = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
    loops = (ast.For, ast.AsyncFor, ast.While)
    escaping: list[object] = []
    # Each entry is (node, is a handler-internal loop already around it?).
    stack: list[tuple[ast.AST, bool]] = [(stmt, False) for stmt in handler.body if not isinstance(stmt, nested)]
    while stack:
        node, enclosed = stack.pop()
        if not enclosed and isinstance(node, (ast.Break, ast.Continue)):
            escaping.append(node)
        # Only a loop's BODY is covered by it. A jump in its ``else`` binds to
        # an outer loop just as one written before the loop does, so ``orelse``
        # (and the iterable/test) inherit the enclosing state unchanged.
        covered = {id(child) for child in node.body} if isinstance(node, loops) else frozenset()
        for child in ast.iter_child_nodes(node):
            if isinstance(child, nested):
                continue
            stack.append((child, enclosed or id(child) in covered))
    return escaping


def _names_bound_anywhere_in(handler: object) -> set[str]:
    """Every name bound by any binding form anywhere under the handler.

    Deliberately OVER-approximating: it descends into nested callables and
    comprehensions whose own scope could not really touch the caught name, and
    it enumerates binding FORMS rather than the two spellings that come to mind.
    A gate that trusts ``raise <name>`` is only as sound as this set is
    complete, and the cost of the two errors is not symmetric — an extra name
    here is a loud failure the author fixes by renaming, while a missing form
    is a silent escape (``match ... as exc`` and ``import x as exc`` both were).
    """
    import ast

    if not isinstance(handler, ast.ExceptHandler):
        return set()

    bound: set[str] = set()
    for node in ast.walk(handler):
        if node is handler:
            continue  # the ``except ... as exc`` clause is the binding we trust
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Store):
                bound.add(node.id)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
            if node.name:
                bound.add(node.name)
        elif isinstance(node, ast.MatchMapping):
            if node.rest:
                bound.add(node.rest)
        elif isinstance(node, ast.alias):
            # ``import a.b`` binds ``a``; ``import a.b as c`` binds ``c``.
            bound.add(node.asname or node.name.split(".")[0])
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            bound.update(node.names)
    return bound


# =============================================================================
# TestPassThroughCrossCheck (ADR-008 runtime cross-check)
# =============================================================================


def _make_passthrough_contract() -> SchemaContract:
    """Contract with input fields {value, extra}."""
    return SchemaContract(
        fields=(
            make_field("value", python_type=str, original_name="value", required=True, source="declared"),
            make_field("extra", python_type=str, original_name="extra", required=True, source="declared"),
        ),
        mode="FLEXIBLE",
        locked=True,
    )


def _make_superset_contract() -> SchemaContract:
    """Contract with input + added field {value, extra, copy_index}."""
    return SchemaContract(
        fields=(
            make_field("value", python_type=str, original_name="value", required=True, source="declared"),
            make_field("extra", python_type=str, original_name="extra", required=True, source="declared"),
            make_field("copy_index", python_type=int, original_name="copy_index", required=True, source="declared"),
        ),
        mode="FLEXIBLE",
        locked=True,
    )


def _make_dropping_contract() -> SchemaContract:
    """Contract that drops 'extra' from input."""
    return SchemaContract(
        fields=(make_field("value", python_type=str, original_name="value", required=True, source="declared"),),
        mode="FLEXIBLE",
        locked=True,
    )


class TestPassThroughCrossCheck:
    """Tests for TransformExecutor's pass-through runtime cross-check (ADR-008).

    Verifies that when transform.passes_through_input=True, every emitted row
    must contain all input fields. A violation raises PassThroughContractViolation
    (TIER_1), which the NodeStateGuard records as FAILED with the structured
    to_audit_dict() payload threaded into ExecutionError.context.
    """

    def test_cross_check_passes_when_output_superset_of_input(self) -> None:
        """Happy path: emitted row contract ⊇ input contract → no exception."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )

        input_contract = _make_passthrough_contract()
        output_contract = _make_superset_contract()
        transform = _make_transform(passes_through_input=True)
        transform.process.return_value = TransformResult.success(
            make_row({"value": "v", "extra": "e", "copy_index": 0}, contract=output_contract),
            success_reason={"action": "passthrough"},
        )
        token = _make_token({"value": "v", "extra": "e"}, contract=input_contract)
        ctx = make_context()

        # Should NOT raise.
        result, _, _ = executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)
        assert result.status == "success"

    def test_cross_check_raises_on_dropped_field(self) -> None:
        """Emitted row missing a field present on input → PassThroughContractViolation."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )

        input_contract = _make_passthrough_contract()
        dropping_contract = _make_dropping_contract()
        transform = _make_transform(passes_through_input=True, node_id="node_42")
        transform.process.return_value = TransformResult.success(
            make_row({"value": "v"}, contract=dropping_contract),
            success_reason={"action": "passthrough"},
        )
        token = _make_token({"value": "v", "extra": "e"}, contract=input_contract, row_id="row_7", token_id="tok_7")
        ctx = make_context(run_id="run_abc")

        with pytest.raises(PassThroughContractViolation) as excinfo:
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        violation = excinfo.value
        assert violation.divergence_set == frozenset({"extra"})
        assert violation.transform == "test_transform"
        assert violation.transform_node_id == "node_42"
        assert violation.run_id == "run_abc"
        assert violation.row_id == "row_7"
        assert violation.token_id == "tok_7"
        assert violation.runtime_observed == frozenset({"value"})
        factory.data_flow.record_token_outcome.assert_called_once()
        kwargs = factory.data_flow.record_token_outcome.call_args.kwargs
        assert kwargs["ref"].token_id == "tok_7"
        assert kwargs["outcome"] == TerminalOutcome.FAILURE
        assert kwargs["path"] == TerminalPath.UNROUTED
        assert kwargs["context"]["exception_type"] == "PassThroughContractViolation"

    def test_cross_check_raises_when_payload_drops_key_but_contract_unchanged(self) -> None:
        """Emitted row reuses input contract but drops a payload key → violation.

        Regression for the P1 gap where the cross-check read both sides from
        ``.contract.fields`` only. ``PipelineRow.__init__`` does not tie
        ``data.keys()`` to ``contract.fields``, so a buggy
        ``passes_through_input=True`` plugin that returns
        ``PipelineRow(reduced_dict, row.contract)`` had identical contract-sets
        on both sides — ``divergence_set`` stayed empty, the TIER_1 safeguard
        never fired, and the thin payload reached Landscape via
        ``result.row.to_dict()``.

        Runtime observation is the intersection of contract-set and payload-set:
        a field is "kept" iff the row both declares it in its contract and
        carries it in its data. Here contract={value, extra} but payload={value},
        so runtime_observed={value} and the dropped ``extra`` is the divergence.
        """
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )

        input_contract = _make_passthrough_contract()
        transform = _make_transform(passes_through_input=True, node_id="node_evil")
        transform.process.return_value = TransformResult.success(
            PipelineRow({"value": "v"}, input_contract),
            success_reason={"action": "passthrough"},
        )
        token = _make_token(
            {"value": "v", "extra": "e"},
            contract=input_contract,
            row_id="row_9",
            token_id="tok_9",
        )
        ctx = make_context(run_id="run_xyz")

        with pytest.raises(PassThroughContractViolation) as excinfo:
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

        violation = excinfo.value
        assert violation.divergence_set == frozenset({"extra"})
        assert violation.runtime_observed == frozenset({"value"})
        assert violation.transform == "test_transform"
        assert violation.transform_node_id == "node_evil"
        assert violation.row_id == "row_9"
        assert violation.token_id == "tok_9"

    def test_cross_check_is_tier_1_registered(self) -> None:
        """PassThroughContractViolation registration guards on_error bypass."""
        assert PassThroughContractViolation in TIER_1_ERRORS
        assert issubclass(PassThroughContractViolation, DeclarationContractViolation)
        assert not issubclass(PassThroughContractViolation, PluginContractViolation)

    def test_cross_check_crashes_when_emitted_row_contract_is_none(self) -> None:
        """Emitted row with contract=None is a framework invariant violation."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )

        input_contract = _make_passthrough_contract()
        transform = _make_transform(passes_through_input=True)
        # Emit a row whose contract is None — direct construction via PipelineRow.
        transform.process.return_value = TransformResult.success(
            PipelineRow({"value": "v"}, None),
            success_reason={"action": "passthrough"},
        )
        token = _make_token(contract=input_contract)
        ctx = make_context()

        with pytest.raises(FrameworkBugError, match=r"emitted row with no contract"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

    def test_cross_check_crashes_when_input_row_contract_is_none(self) -> None:
        """Input row with contract=None is a framework invariant violation."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )

        transform = _make_transform(passes_through_input=True)
        # Process wouldn't normally get called since we crash on the input check,
        # but wire it anyway for safety.
        transform.process.return_value = TransformResult.success(
            make_row({"value": "v"}, contract=_make_passthrough_contract()),
            success_reason={"action": "passthrough"},
        )
        # Construct TokenInfo with an input row whose contract is None.
        row_data = PipelineRow({"value": "v", "extra": "e"}, None)
        token = TokenInfo(row_id="row_1", token_id="tok_1", row_data=row_data)
        ctx = make_context()

        with pytest.raises(FrameworkBugError, match=r"input row has no contract"):
            executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

    def test_cross_check_skipped_for_non_pass_through_transforms(self) -> None:
        """passes_through_input=False → cross-check is bypassed even on field drops."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )

        input_contract = _make_passthrough_contract()
        dropping_contract = _make_dropping_contract()
        transform = _make_transform(passes_through_input=False)
        transform.process.return_value = TransformResult.success(
            make_row({"value": "v"}, contract=dropping_contract),
            success_reason={"action": "mapped"},
        )
        token = _make_token(contract=input_contract)
        ctx = make_context()

        # Should NOT raise — the drop is legal for a non-pass-through transform.
        result, _, _ = executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)
        assert result.status == "success"

    def test_cross_check_handles_empty_emission(self) -> None:
        """Transform returning no rows (filter semantics) is compatible with pass-through."""
        factory = _make_factory()
        executor = TransformExecutor(
            factory.execution,
            _make_span_factory(),
            _make_step_resolver(),
            data_flow=factory.data_flow,
            check_coordination_latch=None,
            stop_cause=None,
        )

        input_contract = _make_passthrough_contract()
        transform = _make_transform(
            passes_through_input=True,
            on_error="discard",
        )
        # Transform returns error status — cross-check is skipped because
        # it only applies to status=="success".
        transform.process.return_value = TransformResult.error(
            reason={"reason": "validation_failed"},
        )
        token = _make_token(contract=input_contract)
        ctx = make_context()

        # Cross-check is bypassed for non-success results.
        result, _, error_sink = executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)
        assert result.status == "error"
        assert error_sink == "discard"

    def test_cross_check_violation_to_audit_dict_has_all_nine_keys(self) -> None:
        """to_audit_dict returns the 9-key structured payload with sorted lists."""
        import json

        v = PassThroughContractViolation(
            transform="t",
            transform_node_id="n",
            run_id="r",
            row_id="row",
            token_id="tok",
            static_contract=frozenset({"a", "b"}),
            runtime_observed=frozenset({"a"}),
            divergence_set=frozenset({"b"}),
            message="test",
        )
        payload = v.to_audit_dict()
        assert set(payload.keys()) == {
            "exception_type",
            "message",
            "transform",
            "transform_node_id",
            "run_id",
            "row_id",
            "token_id",
            "static_contract",
            "runtime_observed",
            "divergence_set",
        }
        # Lists (not sets) for canonical JSON determinism.
        assert payload["static_contract"] == ["a", "b"]
        assert payload["runtime_observed"] == ["a"]
        assert payload["divergence_set"] == ["b"]
        # Round-trip serializes cleanly.
        assert json.loads(json.dumps(payload)) == payload

    def test_cross_check_increments_telemetry_counter_on_violation(self) -> None:
        """Violation increments pass_through_cross_check_violations_total{transform=...}.

        Uses direct counter injection (via monkeypatching pass_through._VIOLATIONS_COUNTER)
        rather than overriding the global OTel MeterProvider. After B1-r3, a real
        MeterProvider is set at app module-import time and OTel 1.41+ prohibits
        subsequent set_meter_provider calls.  The prior save/restore pattern was
        always semantically fragile — it relied on the provider being overridable, which
        OTel guarantees only for the NoOp → real transition (do_once semantics).
        Monkeypatching the module-level singleton is the correct post-B1-r3 approach.
        """
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import InMemoryMetricReader

        import elspeth.engine.executors.pass_through as pass_through_mod

        reader = InMemoryMetricReader()
        provider = MeterProvider(metric_readers=[reader])
        # Create the counter directly from a local provider — bypasses the global
        # OTel provider singleton so the test is hermetic regardless of what
        # app.py or other tests installed globally.
        injected_counter = provider.get_meter(pass_through_mod.__name__).create_counter(
            "pass_through_cross_check_violations_total",
            description="Count of passes_through_input=True transforms that dropped input fields at runtime",
        )

        saved = pass_through_mod._VIOLATIONS_COUNTER
        pass_through_mod._VIOLATIONS_COUNTER = injected_counter
        try:
            factory = _make_factory()
            executor = TransformExecutor(
                factory.execution,
                _make_span_factory(),
                _make_step_resolver(),
                data_flow=factory.data_flow,
                check_coordination_latch=None,
                stop_cause=None,
            )

            input_contract = _make_passthrough_contract()
            dropping_contract = _make_dropping_contract()
            transform = _make_transform(passes_through_input=True)
            transform.process.return_value = TransformResult.success(
                make_row({"value": "v"}, contract=dropping_contract),
                success_reason={"action": "passthrough"},
            )
            token = _make_token({"value": "test", "extra": "e"}, contract=input_contract)
            ctx = make_context()

            with pytest.raises(PassThroughContractViolation):
                executor.execute_transform(transform, token, ctx, attempt=FIRST_NODE_ATTEMPT)

            metrics_data = reader.get_metrics_data()
            found = False
            for resource_metric in metrics_data.resource_metrics:
                for scope_metric in resource_metric.scope_metrics:
                    for metric in scope_metric.metrics:
                        if metric.name == "pass_through_cross_check_violations_total":
                            for point in metric.data.data_points:
                                if dict(point.attributes).get("transform") == "test_transform":
                                    assert point.value >= 1
                                    found = True
            assert found, (
                "Expected pass_through_cross_check_violations_total counter to be incremented with transform=test_transform attribute."
            )
        finally:
            pass_through_mod._VIOLATIONS_COUNTER = saved
            reader.shutdown()
