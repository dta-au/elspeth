# tests/unit/engine/orchestrator/test_outcomes.py
"""Tests for terminal-pair accumulation and coalesce handling functions.

outcomes.py was extracted from duplicated terminal classification switch blocks in
_execute_run() and _process_resumed_rows(). These tests verify that:
1. Every terminal pair is correctly accumulated
2. Coalesce timeouts trigger downstream processing
3. End-of-source coalesce flush handles all paths
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

import pytest

from elspeth.contracts import PendingOutcome, TokenInfo
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import FrameKind, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError, OrchestrationInvariantError
from elspeth.contracts.identity import LineageFrame
from elspeth.contracts.results import RowResult, failed_barrier_group_results
from elspeth.contracts.types import CoalesceName, NodeID
from elspeth.engine.executors.sink import DiversionCounts
from elspeth.engine.orchestrator.outcomes import (
    accumulate_row_outcomes,
    flush_coalesce_pending,
    flush_row_union_pending,
    handle_coalesce_timeouts,
    handle_row_union_timeouts,
    reconcile_sink_write_diversions,
)
from elspeth.engine.orchestrator.types import ExecutionCounters
from elspeth.engine.row_union_executor import RowUnionOutcome
from elspeth.testing import make_row, make_token_info
from tests.fixtures.landscape import RecorderSetup, leader_coordination_token, make_recorder_with_run

# =============================================================================
# Helpers
# =============================================================================


@dataclass(frozen=True)
class _FakeRowResult:
    outcome: TerminalOutcome | None
    path: TerminalPath
    token: TokenInfo
    sink_name: str | None = None
    error: Any | None = None
    # A real sink-bound result always carries its durable handoff (_route_to_sink refuses one without).
    scheduler_pending_sink: bool = True
    authoritative_error_hash: str | None = None
    join_group_id: str | None = None
    counts_failed_barrier: bool = False


@dataclass(frozen=True)
class _FakeCoalesceOutcome:
    merged_token: TokenInfo | None
    failure_reason: str | None
    failed_group_id: str | None = None
    coalesce_name: str | None = None
    consumed_tokens: tuple[TokenInfo, ...] = ()
    # A real outcome carries the merge's identity whenever it carries a merged token.
    join_group_id: str | None = "join-1"


@dataclass
class _FakeContext:
    run_id: str = "run-1"
    emitted_events: list[Any] = field(default_factory=list)
    setup: RecorderSetup = field(init=False)

    def __post_init__(self) -> None:
        self.setup = make_recorder_with_run(run_id=self.run_id)

    def require_coordination_token(self) -> CoordinationToken:
        return leader_coordination_token(self.setup.factory, self.run_id)

    def telemetry_emit(self, event: Any) -> None:
        self.emitted_events.append(event)


@dataclass
class _FakeCoalesceExecutor:
    registered_names: list[str] = field(default_factory=lambda: ["merge_1"])
    timed_out_outcomes: list[_FakeCoalesceOutcome] = field(default_factory=list)
    flush_outcomes: list[_FakeCoalesceOutcome] = field(default_factory=list)
    get_registered_names_call_count: int = 0
    check_timeouts_calls: list[str] = field(default_factory=list)
    flush_pending_call_count: int = 0

    def get_registered_names(self) -> list[str]:
        self.get_registered_names_call_count += 1
        return list(self.registered_names)

    def check_timeouts(self, *, coalesce_name: str, coordination_token: CoordinationToken) -> list[_FakeCoalesceOutcome]:
        assert isinstance(coordination_token, CoordinationToken)
        self.check_timeouts_calls.append(coalesce_name)
        return list(self.timed_out_outcomes)

    def flush_pending(self, *, coordination_token: CoordinationToken) -> list[_FakeCoalesceOutcome]:
        assert isinstance(coordination_token, CoordinationToken)
        self.flush_pending_call_count += 1
        return list(self.flush_outcomes)


@dataclass
class _FakeRowUnionExecutor:
    timed_out_outcomes: list[RowUnionOutcome] = field(default_factory=list)
    flush_outcomes: list[RowUnionOutcome] = field(default_factory=list)

    def get_registered_names(self) -> list[str]:
        return ["variant_union"]

    def check_timeouts(self, row_union_name: str, *, coordination_token: CoordinationToken) -> list[RowUnionOutcome]:
        assert isinstance(coordination_token, CoordinationToken)
        assert row_union_name == "variant_union"
        return list(self.timed_out_outcomes)

    def flush_pending(self, *, coordination_token: CoordinationToken) -> list[RowUnionOutcome]:
        assert isinstance(coordination_token, CoordinationToken)
        return list(self.flush_outcomes)


@dataclass
class _FakeProcessor:
    process_token_results: list[_FakeRowResult] = field(default_factory=list)
    complete_coalesce_merge_results: list[_FakeRowResult] = field(default_factory=list)
    complete_coalesce_merge_side_effect: BaseException | None = None
    mark_blocked_barrier_terminal_result: int = 1
    settle_cascaded_results: list[_FakeRowResult] = field(default_factory=list)
    process_token_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = field(default_factory=list)
    complete_coalesce_merge_calls: list[dict[str, Any]] = field(default_factory=list)
    mark_blocked_barrier_terminal_calls: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    mark_blocked_barrier_terminal_group_losses_calls: list[tuple[Any, ...]] = field(default_factory=list)
    settle_failed_coalesce_group_calls: list[dict[str, Any]] = field(default_factory=list)

    def process_token(self, *args: Any, **kwargs: Any) -> list[_FakeRowResult]:
        self.process_token_calls.append((args, kwargs))
        return list(self.process_token_results)

    def complete_coalesce_merge(
        self,
        *,
        coalesce_name: CoalesceName,
        consumed_tokens: tuple[TokenInfo, ...],
        merged_token: TokenInfo,
        join_group_id: str,
        coalesce_node_id: NodeID,
        ctx: _FakeContext,
    ) -> list[_FakeRowResult]:
        self.complete_coalesce_merge_calls.append(
            {
                "coalesce_name": coalesce_name,
                "consumed_tokens": consumed_tokens,
                "merged_token": merged_token,
                "coalesce_node_id": coalesce_node_id,
                "ctx": ctx,
            }
        )
        if self.complete_coalesce_merge_side_effect is not None:
            raise self.complete_coalesce_merge_side_effect
        return list(self.complete_coalesce_merge_results)

    def mark_blocked_barrier_terminal(
        self,
        barrier_key: str,
        token_ids: tuple[str, ...],
        *,
        group_losses: tuple[Any, ...] = (),
    ) -> int:
        self.mark_blocked_barrier_terminal_calls.append((barrier_key, token_ids))
        self.mark_blocked_barrier_terminal_group_losses_calls.append(group_losses)
        return self.mark_blocked_barrier_terminal_result

    def settle_failed_coalesce_group(
        self,
        consumed_tokens: tuple[TokenInfo, ...],
        *,
        coalesce_name: CoalesceName,
        group_id: str,
        failure_reason: str,
        child_items: list[Any],
        losses_ride_claim: bool,
    ) -> list[RowResult | _FakeRowResult]:
        """Stands in for RowProcessor.settle_failed_coalesce_group: records the
        call and surfaces what the real seam surfaces — one result per
        consumed token (one group marker), then any cascaded results."""
        self.settle_failed_coalesce_group_calls.append(
            {
                "consumed_tokens": consumed_tokens,
                "coalesce_name": coalesce_name,
                "group_id": group_id,
                "failure_reason": failure_reason,
                "losses_ride_claim": losses_ride_claim,
            }
        )
        return [
            *failed_barrier_group_results(consumed_tokens, exception_type="CoalesceFailure", failure_reason=failure_reason),
            *self.settle_cascaded_results,
        ]


@dataclass
class _FakeProcessorWithUndrainableChildItem(_FakeProcessor):
    """Test double whose settlement-channel call always reports a cascaded
    child_item — the shape `_terminalize_swept_coalesce_failure` has no
    drain seam for (Ruling 34)."""

    def settle_failed_coalesce_group(
        self,
        consumed_tokens: tuple[TokenInfo, ...],
        *,
        coalesce_name: CoalesceName,
        group_id: str,
        failure_reason: str,
        child_items: list[Any],
        losses_ride_claim: bool,
    ) -> list[RowResult | _FakeRowResult]:
        results = super().settle_failed_coalesce_group(
            consumed_tokens,
            coalesce_name=coalesce_name,
            group_id=group_id,
            failure_reason=failure_reason,
            child_items=child_items,
            losses_ride_claim=losses_ride_claim,
        )
        child_items.append(object())
        return results


def _assert_no_processor_work(processor: _FakeProcessor) -> None:
    assert processor.process_token_calls == []
    assert processor.complete_coalesce_merge_calls == []
    assert processor.mark_blocked_barrier_terminal_calls == []
    assert processor.settle_failed_coalesce_group_calls == []


def _make_result(
    outcome: TerminalOutcome | None,
    path: TerminalPath,
    *,
    token: TokenInfo | None = None,
    sink_name: str | None = None,
) -> _FakeRowResult:
    """Create a RowResult-shaped test value with the two-axis terminal pair."""
    result_token = token or make_token_info()
    return _FakeRowResult(
        outcome=outcome,
        path=path,
        token=result_token,
        sink_name=sink_name,
        join_group_id="join-1" if path == TerminalPath.COALESCED else None,
    )


def _make_counters() -> ExecutionCounters:
    return ExecutionCounters()


def _make_pending() -> dict[str, list[tuple[TokenInfo, PendingOutcome | None]]]:
    return {"output": [], "error_sink": []}


def _make_merged_coalesce_outcome(
    merged_token: TokenInfo,
    *,
    coalesce_name: str | None = None,
    consumed_tokens: tuple[TokenInfo, ...] | None = None,
) -> _FakeCoalesceOutcome:
    """Create a successful CoalesceOutcome-shaped test value."""
    return _FakeCoalesceOutcome(
        merged_token=merged_token,
        failure_reason=None,
        coalesce_name=coalesce_name,
        consumed_tokens=consumed_tokens if consumed_tokens is not None else (make_token_info(token_id="consumed-token-1"),),
    )


def _branch_token(token_id: str, *, row_id: str | None = None) -> TokenInfo:
    """A token held at a coalesce barrier carries its branch's FORK frame —
    the frame the settle seam closes (META-38: the caller hands the seam
    that group id, found by search, so a lineage-free fake no longer models
    the contract)."""
    frame = LineageFrame(kind=FrameKind.FORK, group_id="fg-outcomes-test", member_key=token_id)
    if row_id is None:
        return make_token_info(token_id=token_id, lineage_path=(frame,))
    return make_token_info(row_id=row_id, token_id=token_id, lineage_path=(frame,))


def _make_failed_coalesce_outcome(
    *,
    failure_reason: str | None,
    consumed_tokens: tuple[TokenInfo, ...] = (),
    coalesce_name: str | None = None,
) -> _FakeCoalesceOutcome:
    return _FakeCoalesceOutcome(
        merged_token=None,
        failure_reason=failure_reason,
        failed_group_id="fg-outcomes-test" if not consumed_tokens else None,
        coalesce_name=coalesce_name,
        consumed_tokens=consumed_tokens,
    )


# =============================================================================
# accumulate_row_outcomes — Individual outcome types
# =============================================================================


class TestAccumulateTerminalPairsCompleted:
    """Tests for COMPLETED outcome handling."""

    def test_completed_increments_succeeded(self) -> None:
        counters = _make_counters()
        pending = _make_pending()
        results = [_make_result(TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW, sink_name="output")]

        accumulate_row_outcomes(results, counters, pending)

        assert counters.rows_succeeded == 1

    def test_completed_appends_to_sink(self) -> None:
        counters = _make_counters()
        pending = _make_pending()
        results = [_make_result(TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW, sink_name="output")]

        accumulate_row_outcomes(results, counters, pending)

        assert len(pending["output"]) == 1
        pending_outcome = pending["output"][0][1]
        assert pending_outcome is not None
        assert pending_outcome.outcome == TerminalOutcome.SUCCESS
        assert pending_outcome.path == TerminalPath.DEFAULT_FLOW

    def test_completed_ignores_branch_name_and_uses_result_sink(self) -> None:
        """COMPLETED routing uses result.sink_name, not token.branch_name."""
        counters = _make_counters()
        pending: dict[str, list[tuple[TokenInfo, PendingOutcome | None]]] = {"output": [], "branch_a": []}
        token = TokenInfo(
            row_id="row-1",
            token_id="tok-1",
            row_data=make_row({}),
            lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-outcomes-test", member_key="branch_a"),),
        )
        results = [_make_result(TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW, token=token, sink_name="output")]

        accumulate_row_outcomes(results, counters, pending)

        assert len(pending["branch_a"]) == 0
        assert len(pending["output"]) == 1

    def test_completed_falls_back_to_sink_name_when_branch_not_in_sinks(self) -> None:
        """COMPLETED token with branch_name not in sinks uses result.sink_name."""
        counters = _make_counters()
        pending = _make_pending()
        token = TokenInfo(
            row_id="row-1",
            token_id="tok-1",
            row_data=make_row({}),
            lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-outcomes-test", member_key="nonexistent"),),
        )
        results = [_make_result(TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW, token=token, sink_name="output")]

        accumulate_row_outcomes(results, counters, pending)

        assert len(pending["output"]) == 1


class TestAccumulateTerminalPairsRouted:
    """Tests for ROUTED outcome handling."""

    def test_routed_increments_counter(self) -> None:
        counters = _make_counters()
        pending: dict[str, list[tuple[TokenInfo, PendingOutcome | None]]] = {"output": [], "risk_sink": []}
        results = [_make_result(TerminalOutcome.SUCCESS, TerminalPath.GATE_ROUTED, sink_name="risk_sink")]

        accumulate_row_outcomes(results, counters, pending)

        assert counters.rows_routed_success == 1
        assert counters.rows_succeeded == 1
        assert counters.rows_routed_failure == 0

    def test_routed_tracks_destination(self) -> None:
        counters = _make_counters()
        pending: dict[str, list[tuple[TokenInfo, PendingOutcome | None]]] = {"output": [], "risk_sink": []}
        results = [_make_result(TerminalOutcome.SUCCESS, TerminalPath.GATE_ROUTED, sink_name="risk_sink")]

        accumulate_row_outcomes(results, counters, pending)

        assert counters.routed_destinations["risk_sink"] == 1

    def test_routed_appends_to_named_sink(self) -> None:
        counters = _make_counters()
        pending: dict[str, list[tuple[TokenInfo, PendingOutcome | None]]] = {"output": [], "risk_sink": []}
        results = [_make_result(TerminalOutcome.SUCCESS, TerminalPath.GATE_ROUTED, sink_name="risk_sink")]

        accumulate_row_outcomes(results, counters, pending)

        assert len(pending["risk_sink"]) == 1
        pending_outcome = pending["risk_sink"][0][1]
        assert pending_outcome is not None
        assert pending_outcome.outcome == TerminalOutcome.SUCCESS
        assert pending_outcome.path == TerminalPath.GATE_ROUTED

    def test_routed_without_sink_name_crashes(self) -> None:
        """ROUTED outcome without sink_name is a contract violation."""
        from elspeth.contracts.errors import OrchestrationInvariantError

        counters = _make_counters()
        pending = _make_pending()
        results = [_make_result(TerminalOutcome.SUCCESS, TerminalPath.GATE_ROUTED, sink_name=None)]

        with pytest.raises(OrchestrationInvariantError, match="missing sink_name"):
            accumulate_row_outcomes(results, counters, pending)


class TestAccumulateTerminalPairsRoutedOnError:
    """Tests for ROUTED_ON_ERROR outcome handling — DIVERT path."""

    def _make_routed_on_error_result(
        self,
        *,
        sink_name: str = "error_sink",
        token: TokenInfo | None = None,
    ) -> _FakeRowResult:
        """ROUTED_ON_ERROR requires a real FailureInfo on .error."""
        from elspeth.contracts.results import FailureInfo

        return _FakeRowResult(
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.ON_ERROR_ROUTED,
            token=token or make_token_info(),
            sink_name=sink_name,
            error=FailureInfo(
                exception_type="ValueError",
                message="upstream transform raised",
            ),
        )

    def test_routed_on_error_increments_routed_failure_counter(self) -> None:
        """ROUTED_ON_ERROR increments rows_routed_failure (NOT rows_routed_success)."""
        counters = _make_counters()
        pending: dict[str, list[tuple[TokenInfo, PendingOutcome | None]]] = {
            "output": [],
            "error_sink": [],
        }
        results = [self._make_routed_on_error_result(sink_name="error_sink")]

        accumulate_row_outcomes(results, counters, pending)

        assert counters.rows_routed_failure == 1
        assert counters.rows_failed == 1
        assert counters.rows_routed_success == 0

    def test_routed_increments_routed_success_not_failure(self) -> None:
        """ROUTED (MOVE path) increments rows_routed_success (NOT rows_routed_failure)."""
        counters = _make_counters()
        pending: dict[str, list[tuple[TokenInfo, PendingOutcome | None]]] = {
            "output": [],
            "risk_sink": [],
        }
        results = [_make_result(TerminalOutcome.SUCCESS, TerminalPath.GATE_ROUTED, sink_name="risk_sink")]

        accumulate_row_outcomes(results, counters, pending)

        assert counters.rows_routed_success == 1
        assert counters.rows_succeeded == 1
        assert counters.rows_routed_failure == 0


class TestAccumulateAuthoritativeErrorHash:
    """Replayed pending sinks carry the PERSISTED error hash (elspeth-d74d19f901).

    Crash recovery rebuilds ON_ERROR_ROUTED results with a synthetic
    ``FailureInfo('ResumedPendingSink', <message>)``; recomputing the hash from
    that synthetic evidence diverges from the originally-audited hash whenever
    the original message was EMPTY (compute_error_hash falls back to the
    exception TYPE exactly then). The replay path therefore threads the stored
    ``pending_error_hash`` through ``RowResult.authoritative_error_hash`` and
    the accumulator must prefer it over recomputation.
    """

    def _routed_on_error_result(self, *, authoritative_error_hash: str | None, message: str, exception_type: str) -> Any:
        from types import SimpleNamespace

        from elspeth.contracts.results import FailureInfo

        return SimpleNamespace(
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.ON_ERROR_ROUTED,
            token=make_token_info(),
            sink_name="error_sink",
            error=FailureInfo(exception_type=exception_type, message=message),
            scheduler_pending_sink=True,
            authoritative_error_hash=authoritative_error_hash,
            join_group_id=None,
            counts_failed_barrier=False,
        )

    def test_replayed_pending_sink_prefers_persisted_hash(self) -> None:
        counters = _make_counters()
        pending = _make_pending()
        # Synthetic replay evidence with an EMPTY message — the exact class
        # where a recomputed hash diverges from the original.
        result = self._routed_on_error_result(authoritative_error_hash="deadbeefdeadbeef", message="", exception_type="ResumedPendingSink")

        accumulate_row_outcomes([result], counters, pending)

        pending_outcome = pending["error_sink"][0][1]
        assert pending_outcome is not None
        assert pending_outcome.error_hash == "deadbeefdeadbeef"

    def test_live_result_recomputes_hash_when_no_authoritative_hash(self) -> None:
        from elspeth.engine._error_hash import compute_error_hash

        counters = _make_counters()
        pending = _make_pending()
        result = self._routed_on_error_result(authoritative_error_hash=None, message="boom", exception_type="ValueError")

        accumulate_row_outcomes([result], counters, pending)

        pending_outcome = pending["error_sink"][0][1]
        assert pending_outcome is not None
        assert pending_outcome.error_hash == compute_error_hash("boom", exception_type="ValueError")


class TestAccumulateTerminalPairsTerminal:
    """Tests for terminal outcome types that only increment counters."""

    def test_failed_increments_counter(self) -> None:
        counters = _make_counters()
        pending = _make_pending()
        results = [_make_result(TerminalOutcome.FAILURE, TerminalPath.UNROUTED)]

        accumulate_row_outcomes(results, counters, pending)

        assert counters.rows_failed == 1
        assert len(pending["output"]) == 0

    def test_quarantined_increments_counter(self) -> None:
        counters = _make_counters()
        pending = _make_pending()
        results = [_make_result(TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)]

        accumulate_row_outcomes(results, counters, pending)

        assert counters.rows_quarantined == 1
        assert counters.rows_failed == 1

    def test_forked_increments_counter(self) -> None:
        counters = _make_counters()
        pending = _make_pending()
        results = [_make_result(TerminalOutcome.TRANSIENT, TerminalPath.FORK_PARENT)]

        accumulate_row_outcomes(results, counters, pending)

        assert counters.rows_forked == 1

    def test_expanded_increments_counter(self) -> None:
        counters = _make_counters()
        pending = _make_pending()
        results = [_make_result(TerminalOutcome.TRANSIENT, TerminalPath.EXPAND_PARENT)]

        accumulate_row_outcomes(results, counters, pending)

        assert counters.rows_expanded == 1

    def test_buffered_increments_counter(self) -> None:
        counters = _make_counters()
        pending = _make_pending()
        results = [_make_result(None, TerminalPath.BUFFERED)]

        accumulate_row_outcomes(results, counters, pending)

        assert counters.rows_buffered == 1

    def test_dropped_by_filter_counts_as_succeeded(self) -> None:
        counters = _make_counters()
        pending = _make_pending()
        results = [_make_result(TerminalOutcome.SUCCESS, TerminalPath.FILTER_DROPPED)]

        accumulate_row_outcomes(results, counters, pending)

        assert counters.rows_succeeded == 1
        assert len(pending["output"]) == 0

    def test_consumed_in_batch_is_noop(self) -> None:
        """CONSUMED_IN_BATCH doesn't increment any counter (counted on batch flush)."""
        counters = _make_counters()
        pending = _make_pending()
        results = [_make_result(TerminalOutcome.TRANSIENT, TerminalPath.BATCH_CONSUMED)]

        accumulate_row_outcomes(results, counters, pending)

        assert counters.rows_succeeded == 0
        assert counters.rows_failed == 0


class TestAccumulateSharedQuarantinePair:
    """(FAILURE, QUARANTINED_AT_SOURCE) is SHARED: a sinkless discard and a sink-bound source quarantine.

    The counter table keeps ``routes_to_sink=False`` for the pair (the discard
    member is never routed); the accumulator's own source-quarantine arm routes
    the sink-carrying member with the error hash recorded at ingest. Mutations
    that flip the table flag or drop the arm turn these red (QR, C2).
    """

    def test_discard_member_is_counted_and_never_routed(self) -> None:
        counters = _make_counters()
        pending = _make_pending()
        discard = RowResult(
            token=make_token_info(),
            final_data=make_row({"x": 1}),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.QUARANTINED_AT_SOURCE,
        )

        accumulate_row_outcomes([discard], counters, pending)

        assert (counters.rows_failed, counters.rows_quarantined) == (1, 1)
        assert pending == {"output": [], "error_sink": []}

    def test_source_quarantine_member_routes_to_its_sink_with_the_ingest_hash(self) -> None:
        counters = _make_counters()
        pending = {"output": [], "bad": []}
        quarantined = RowResult(
            token=make_token_info(),
            final_data=make_row({"_raw": "x"}),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.QUARANTINED_AT_SOURCE,
            sink_name="bad",
            scheduler_pending_sink=True,
            authoritative_error_hash="0123456789abcdef",
        )

        accumulate_row_outcomes([quarantined], counters, pending)

        assert (counters.rows_failed, counters.rows_quarantined) == (1, 1)
        ((token, outcome),) = pending["bad"]
        assert token is quarantined.token
        assert outcome == PendingOutcome(
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.QUARANTINED_AT_SOURCE,
            error_hash="0123456789abcdef",
        )
        assert pending["output"] == []

    @pytest.mark.parametrize(
        ("outcome", "path"),
        [
            (TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW),
            (TerminalOutcome.SUCCESS, TerminalPath.COALESCED),
            (TerminalOutcome.SUCCESS, TerminalPath.GATE_ROUTED),
        ],
        ids=["default_flow", "coalesced", "gate_routed"],
    )
    def test_a_sink_bound_result_without_a_durable_handoff_is_refused(self, outcome: TerminalOutcome, path: TerminalPath) -> None:
        """Every written batch terminalizes its scheduler rows, so a sink-bound token must be parked first."""
        counters = _make_counters()
        pending = _make_pending()
        unparked = replace(_make_result(outcome, path, sink_name="output"), scheduler_pending_sink=False)

        with pytest.raises(OrchestrationInvariantError, match="no durable PENDING_SINK scheduler handoff"):
            accumulate_row_outcomes([unparked], counters, pending)
        assert pending["output"] == []
        assert counters == _make_counters()

    @pytest.mark.parametrize(
        ("sink_name", "scheduler_pending_sink", "authoritative_error_hash"),
        [
            ("bad", False, "0123456789abcdef"),
            ("bad", True, None),
            ("bad", True, " "),
            (None, True, None),
            (None, False, "0123456789abcdef"),
        ],
        ids=["sink_without_handoff", "sink_without_hash", "sink_with_blank_hash", "discard_with_handoff", "discard_with_hash"],
    )
    def test_the_shared_pair_refuses_a_mixed_shape(
        self, sink_name: str | None, scheduler_pending_sink: bool, authoritative_error_hash: str | None
    ) -> None:
        with pytest.raises(OrchestrationInvariantError):
            RowResult(
                token=make_token_info(),
                final_data=make_row({"x": 1}),
                outcome=TerminalOutcome.FAILURE,
                path=TerminalPath.QUARANTINED_AT_SOURCE,
                sink_name=sink_name,
                scheduler_pending_sink=scheduler_pending_sink,
                authoritative_error_hash=authoritative_error_hash,
            )


class TestAccumulateTerminalPairsCoalesced:
    """Tests for COALESCED outcome handling."""

    def test_coalesced_increments_both_counters(self) -> None:
        """COALESCED increments both rows_coalesced AND rows_succeeded."""
        counters = _make_counters()
        pending = _make_pending()
        results = [_make_result(TerminalOutcome.SUCCESS, TerminalPath.COALESCED, sink_name="output")]

        accumulate_row_outcomes(results, counters, pending)

        assert counters.rows_coalesced == 1
        assert counters.rows_succeeded == 1

    def test_coalesced_routes_to_sink(self) -> None:
        counters = _make_counters()
        pending = _make_pending()
        results = [_make_result(TerminalOutcome.SUCCESS, TerminalPath.COALESCED, sink_name="output")]

        accumulate_row_outcomes(results, counters, pending)

        assert len(pending["output"]) == 1
        pending_outcome = pending["output"][0][1]
        assert pending_outcome is not None
        assert pending_outcome.outcome == TerminalOutcome.SUCCESS
        assert pending_outcome.path == TerminalPath.COALESCED


class TestAccumulateTerminalPairsExclusiveCounters:
    """Mutation-killing tests: each terminal pair increments only its counters.

    Asserting every counter field per terminal pair catches accidental
    fallthrough in the accumulator switch.
    """

    def _assert_counters(
        self,
        counters: ExecutionCounters,
        *,
        succeeded: int = 0,
        failed: int = 0,
        quarantined: int = 0,
        routed_success: int = 0,
        routed_failure: int = 0,
        forked: int = 0,
        coalesced: int = 0,
        expanded: int = 0,
        buffered: int = 0,
    ) -> None:
        """Assert ALL counter fields match expected values."""
        assert counters.rows_succeeded == succeeded, f"rows_succeeded: expected {succeeded}, got {counters.rows_succeeded}"
        assert counters.rows_failed == failed, f"rows_failed: expected {failed}, got {counters.rows_failed}"
        assert counters.rows_quarantined == quarantined, f"rows_quarantined: expected {quarantined}, got {counters.rows_quarantined}"
        assert counters.rows_routed_success == routed_success, (
            f"rows_routed_success: expected {routed_success}, got {counters.rows_routed_success}"
        )
        assert counters.rows_routed_failure == routed_failure, (
            f"rows_routed_failure: expected {routed_failure}, got {counters.rows_routed_failure}"
        )
        assert counters.rows_forked == forked, f"rows_forked: expected {forked}, got {counters.rows_forked}"
        assert counters.rows_coalesced == coalesced, f"rows_coalesced: expected {coalesced}, got {counters.rows_coalesced}"
        assert counters.rows_expanded == expanded, f"rows_expanded: expected {expanded}, got {counters.rows_expanded}"
        assert counters.rows_buffered == buffered, f"rows_buffered: expected {buffered}, got {counters.rows_buffered}"

    def test_completed_only_increments_succeeded(self) -> None:
        counters = _make_counters()
        pending = _make_pending()
        accumulate_row_outcomes(
            [_make_result(TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW, sink_name="output")],
            counters,
            pending,
        )
        self._assert_counters(counters, succeeded=1)
        assert len(pending["output"]) == 1

    def test_routed_increments_success_and_routed_success_only(self) -> None:
        """GATE_ROUTED is a success terminal with a reporting subset counter."""
        counters = _make_counters()
        pending: dict[str, list[tuple[TokenInfo, PendingOutcome | None]]] = {"output": [], "risk": []}
        accumulate_row_outcomes(
            [_make_result(TerminalOutcome.SUCCESS, TerminalPath.GATE_ROUTED, sink_name="risk")],
            counters,
            pending,
        )
        self._assert_counters(counters, succeeded=1, routed_success=1)
        assert counters.routed_destinations["risk"] == 1
        assert len(pending["risk"]) == 1
        assert len(pending["output"]) == 0

    def test_failed_only_increments_failed(self) -> None:
        counters = _make_counters()
        pending = _make_pending()
        accumulate_row_outcomes(
            [_make_result(TerminalOutcome.FAILURE, TerminalPath.UNROUTED)],
            counters,
            pending,
        )
        self._assert_counters(counters, failed=1)
        assert len(pending["output"]) == 0

    def test_quarantined_only_increments_quarantined(self) -> None:
        counters = _make_counters()
        pending = _make_pending()
        accumulate_row_outcomes(
            [_make_result(TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)],
            counters,
            pending,
        )
        self._assert_counters(counters, failed=1, quarantined=1)
        assert len(pending["output"]) == 0

    def test_forked_only_increments_forked(self) -> None:
        counters = _make_counters()
        pending = _make_pending()
        accumulate_row_outcomes(
            [_make_result(TerminalOutcome.TRANSIENT, TerminalPath.FORK_PARENT)],
            counters,
            pending,
        )
        self._assert_counters(counters, forked=1)
        assert len(pending["output"]) == 0

    def test_consumed_in_batch_increments_nothing(self) -> None:
        counters = _make_counters()
        pending = _make_pending()
        accumulate_row_outcomes(
            [_make_result(TerminalOutcome.TRANSIENT, TerminalPath.BATCH_CONSUMED)],
            counters,
            pending,
        )
        self._assert_counters(counters)  # all zeros
        assert len(pending["output"]) == 0

    def test_coalesced_increments_coalesced_and_succeeded_only(self) -> None:
        counters = _make_counters()
        pending = _make_pending()
        accumulate_row_outcomes(
            [_make_result(TerminalOutcome.SUCCESS, TerminalPath.COALESCED, sink_name="output")],
            counters,
            pending,
        )
        self._assert_counters(counters, coalesced=1, succeeded=1)
        assert len(pending["output"]) == 1

    def test_expanded_only_increments_expanded(self) -> None:
        counters = _make_counters()
        pending = _make_pending()
        accumulate_row_outcomes(
            [_make_result(TerminalOutcome.TRANSIENT, TerminalPath.EXPAND_PARENT)],
            counters,
            pending,
        )
        self._assert_counters(counters, expanded=1)
        assert len(pending["output"]) == 0

    def test_buffered_only_increments_buffered(self) -> None:
        counters = _make_counters()
        pending = _make_pending()
        accumulate_row_outcomes(
            [_make_result(None, TerminalPath.BUFFERED)],
            counters,
            pending,
        )
        self._assert_counters(counters, buffered=1)
        assert len(pending["output"]) == 0

    def test_completed_does_not_match_consumed_in_batch(self) -> None:
        """Guard against `== COMPLETED` -> `>= COMPLETED` catching CONSUMED_IN_BATCH.

        Alphabetically: "completed" < "consumed_in_batch", so `>= "completed"`
        would match "consumed_in_batch". This test sends CONSUMED_IN_BATCH and
        asserts rows_succeeded stays 0.
        """
        counters = _make_counters()
        pending = _make_pending()
        accumulate_row_outcomes(
            [_make_result(TerminalOutcome.TRANSIENT, TerminalPath.BATCH_CONSUMED)],
            counters,
            pending,
        )
        assert counters.rows_succeeded == 0
        assert len(pending["output"]) == 0

    def test_failed_does_not_match_forked(self) -> None:
        """Guard against `== FAILED` -> `>= FAILED` catching FORKED.

        Alphabetically: "failed" < "forked", so `>= "failed"` would match
        "forked". This test sends FORKED and asserts rows_failed stays 0.
        """
        counters = _make_counters()
        pending = _make_pending()
        accumulate_row_outcomes(
            [_make_result(TerminalOutcome.TRANSIENT, TerminalPath.FORK_PARENT)],
            counters,
            pending,
        )
        assert counters.rows_failed == 0
        assert counters.rows_forked == 1


class TestCoalesceCountingOwnership:
    """Verify single-owner counting: accumulate_row_outcomes owns rows_coalesced.

    _process_merged_coalesce_outcome must NOT increment rows_coalesced.
    All counting happens in accumulate_row_outcomes based on the terminal
    terminal pair. This prevents double-counting for terminal coalesces and
    ensures non-terminal coalesces (which reach COMPLETED) are consistently
    not counted as COALESCED across all paths.
    """

    def test_terminal_timeout_coalesce_counted_exactly_once(self) -> None:
        """Terminal coalesce via timeout: COALESCED result counted by accumulate only."""
        merged_token = make_token_info()
        outcome = _make_merged_coalesce_outcome(merged_token)

        coalesce_executor = _FakeCoalesceExecutor(timed_out_outcomes=[outcome])
        processor = _FakeProcessor(
            complete_coalesce_merge_results=[
                _make_result(TerminalOutcome.SUCCESS, TerminalPath.COALESCED, token=merged_token, sink_name="output"),
            ]
        )

        counters = _make_counters()
        pending = _make_pending()
        node_map = {CoalesceName("merge_1"): NodeID("coalesce::merge_1")}

        handle_coalesce_timeouts(
            coalesce_executor=coalesce_executor,
            coalesce_node_map=node_map,
            processor=processor,
            ctx=_FakeContext(),
            counters=counters,
            pending_tokens=pending,
        )

        assert counters.rows_coalesced == 1, f"Expected 1, got {counters.rows_coalesced} — double-counting if 2"
        assert counters.rows_succeeded == 1

    def test_terminal_flush_coalesce_counted_exactly_once(self) -> None:
        """Terminal coalesce via flush: COALESCED result counted by accumulate only."""
        merged_token = make_token_info()
        outcome = _make_merged_coalesce_outcome(merged_token, coalesce_name="merge_1")

        coalesce_executor = _FakeCoalesceExecutor(flush_outcomes=[outcome])
        processor = _FakeProcessor(
            complete_coalesce_merge_results=[
                _make_result(TerminalOutcome.SUCCESS, TerminalPath.COALESCED, token=merged_token, sink_name="output"),
            ]
        )

        counters = _make_counters()
        pending = _make_pending()
        node_map = {CoalesceName("merge_1"): NodeID("coalesce::merge_1")}

        flush_coalesce_pending(
            coalesce_executor=coalesce_executor,
            coalesce_node_map=node_map,
            processor=processor,
            ctx=_FakeContext(),
            counters=counters,
            pending_tokens=pending,
        )

        assert counters.rows_coalesced == 1, f"Expected 1, got {counters.rows_coalesced} — double-counting if 2"
        assert counters.rows_succeeded == 1

    def test_non_terminal_timeout_coalesce_not_counted_as_coalesced(self) -> None:
        """Non-terminal coalesce via timeout: COMPLETED result, rows_coalesced stays 0."""
        merged_token = make_token_info()
        outcome = _make_merged_coalesce_outcome(merged_token)

        coalesce_executor = _FakeCoalesceExecutor(timed_out_outcomes=[outcome])
        processor = _FakeProcessor(
            complete_coalesce_merge_results=[
                _make_result(TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW, token=merged_token, sink_name="output"),
            ]
        )

        counters = _make_counters()
        pending = _make_pending()
        node_map = {CoalesceName("merge_1"): NodeID("coalesce::merge_1")}

        handle_coalesce_timeouts(
            coalesce_executor=coalesce_executor,
            coalesce_node_map=node_map,
            processor=processor,
            ctx=_FakeContext(),
            counters=counters,
            pending_tokens=pending,
        )

        assert counters.rows_coalesced == 0, "Non-terminal coalesce should not increment rows_coalesced"
        assert counters.rows_succeeded == 1

    def test_timeout_coalesce_raises_when_atomic_completion_refuses(self) -> None:
        """Coalesce live/durable drift must fail before counters accept the merge.

        The live-vs-durable membership cross-check lives inside the atomic
        ``complete_coalesce_merge`` verb (``complete_barrier``, F1 Task 2.3);
        the orchestrator must propagate its refusal without mutating counters
        or pending tokens.
        """
        merged_token = make_token_info(token_id="merged")
        consumed_tokens = (
            _branch_token("token-a"),
            _branch_token("token-b"),
            _branch_token("token-c"),
        )
        outcome = _make_merged_coalesce_outcome(merged_token, consumed_tokens=consumed_tokens)

        coalesce_executor = _FakeCoalesceExecutor(timed_out_outcomes=[outcome])
        processor = _FakeProcessor(
            complete_coalesce_merge_side_effect=AuditIntegrityError(
                "Scheduler barrier terminalization mismatch for run_id='test-run' barrier_key='merge_1': "
                "live consumed 3 token(s), but durable BLOCKED rows contained 2 matching token(s)."
            )
        )

        counters = _make_counters()
        pending = _make_pending()
        node_map = {CoalesceName("merge_1"): NodeID("coalesce::merge_1")}

        with pytest.raises(AuditIntegrityError, match=r"live consumed 3 token"):
            handle_coalesce_timeouts(
                coalesce_executor=coalesce_executor,
                coalesce_node_map=node_map,
                processor=processor,
                ctx=_FakeContext(),
                counters=counters,
                pending_tokens=pending,
            )

        assert counters.rows_coalesced == 0
        assert counters.rows_succeeded == 0
        assert pending == _make_pending()

    def test_timeout_coalesce_merge_is_one_atomic_verb_call(self) -> None:
        """The merged timeout arm delegates consumption AND continuation to ONE verb.

        F1/D6: there is no separate terminalize-then-enqueue hop the
        orchestrator could crash between — the consumed branches and the
        merged child transition inside ``complete_coalesce_merge``. A failure
        inside the verb propagates before any counter accepts the merge.
        """
        merged_token = make_token_info(token_id="merged")
        consumed_tokens = (
            _branch_token("token-a"),
            _branch_token("token-b"),
        )
        outcome = _make_merged_coalesce_outcome(merged_token, consumed_tokens=consumed_tokens)

        coalesce_executor = _FakeCoalesceExecutor(timed_out_outcomes=[outcome])
        processor = _FakeProcessor(complete_coalesce_merge_side_effect=RuntimeError("downstream transform failed"))

        counters = _make_counters()
        pending = _make_pending()
        ctx = _FakeContext()
        node_map = {CoalesceName("merge_1"): NodeID("coalesce::merge_1")}

        with pytest.raises(RuntimeError, match="downstream transform failed"):
            handle_coalesce_timeouts(
                coalesce_executor=coalesce_executor,
                coalesce_node_map=node_map,
                processor=processor,
                ctx=ctx,
                counters=counters,
                pending_tokens=pending,
            )

        assert processor.complete_coalesce_merge_calls == [
            {
                "coalesce_name": CoalesceName("merge_1"),
                "consumed_tokens": consumed_tokens,
                "merged_token": merged_token,
                "coalesce_node_id": NodeID("coalesce::merge_1"),
                "ctx": ctx,
            }
        ]
        assert processor.process_token_calls == []
        assert processor.mark_blocked_barrier_terminal_calls == []
        assert counters.rows_coalesced == 0
        assert counters.rows_succeeded == 0


class TestAccumulateTerminalPairsMixed:
    """Tests for multiple results in a single call."""

    def test_multiple_results_accumulated(self) -> None:
        """All results in the iterable are processed."""
        counters = _make_counters()
        pending = _make_pending()
        results = [
            _make_result(TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW, sink_name="output"),
            _make_result(TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW, sink_name="output"),
            _make_result(TerminalOutcome.FAILURE, TerminalPath.UNROUTED),
            _make_result(TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE),
        ]

        accumulate_row_outcomes(results, counters, pending)

        assert counters.rows_succeeded == 2
        assert counters.rows_failed == 2
        assert counters.rows_quarantined == 1
        assert len(pending["output"]) == 2

    def test_empty_results_is_noop(self) -> None:
        """Empty results list changes nothing."""
        counters = _make_counters()
        pending = _make_pending()

        accumulate_row_outcomes([], counters, pending)

        assert counters.rows_succeeded == 0
        assert counters.rows_failed == 0


class TestReconcileSinkWriteDiversions:
    """Tests for post-sink durable counter reconciliation."""

    def test_routed_diversion_decrements_routed_counters(self) -> None:
        """A routed-success sink diversion decrements success and routed subsets."""
        counters = _make_counters()
        counters.rows_succeeded = 7
        counters.rows_routed_success = 1
        counters.routed_destinations["risk_sink"] = 1

        reconcile_sink_write_diversions(
            counters,
            sink_name="risk_sink",
            pending_outcome=PendingOutcome(outcome=TerminalOutcome.SUCCESS, path=TerminalPath.GATE_ROUTED),
            diversions=DiversionCounts(failsink_mode=1),
        )

        assert counters.rows_succeeded == 6
        assert counters.rows_routed_success == 0
        assert counters.rows_routed_failure == 0
        assert counters.routed_destinations == {}

    def test_terminal_coalesced_diversion_decrements_coalesced_and_success(self) -> None:
        counters = _make_counters()
        pending = _make_pending()
        accumulate_row_outcomes(
            [_make_result(TerminalOutcome.SUCCESS, TerminalPath.COALESCED, sink_name="output")],
            counters,
            pending,
        )

        reconcile_sink_write_diversions(
            counters,
            sink_name="output",
            pending_outcome=PendingOutcome(outcome=TerminalOutcome.SUCCESS, path=TerminalPath.COALESCED, join_group_id="join-1"),
            diversions=DiversionCounts(failsink_mode=1),
        )

        assert counters.rows_coalesced == 0
        assert counters.rows_succeeded == 0


# =============================================================================
# handle_coalesce_timeouts
# =============================================================================


class TestHandleCoalesceTimeouts:
    """Tests for per-row coalesce timeout checks."""

    def _setup(
        self,
        *,
        timed_out_outcomes: list[_FakeCoalesceOutcome] | None = None,
        total_transforms: int = 2,
        coalesce_step: int = 1,
    ) -> tuple[
        _FakeCoalesceExecutor,
        _FakeProcessor,
        ExecutionCounters,
        dict[str, list[tuple[TokenInfo, PendingOutcome | None]]],
        dict[CoalesceName, NodeID],
    ]:
        _ = (total_transforms, coalesce_step)
        coalesce_executor = _FakeCoalesceExecutor(timed_out_outcomes=timed_out_outcomes or [])
        processor = _FakeProcessor()

        counters = _make_counters()
        pending = _make_pending()
        coalesce_node_map = {CoalesceName("merge_1"): NodeID("coalesce::merge_1")}

        return coalesce_executor, processor, counters, pending, coalesce_node_map

    def test_no_timeouts_is_noop(self) -> None:
        """No timed-out coalesces means nothing happens."""
        executor, processor, counters, pending, node_map = self._setup()

        handle_coalesce_timeouts(
            coalesce_executor=executor,
            coalesce_node_map=node_map,
            processor=processor,
            ctx=_FakeContext(),
            counters=counters,
            pending_tokens=pending,
        )

        assert counters.rows_coalesced == 0
        assert processor.process_token_calls == []

    def test_non_terminal_coalesce_counts_succeeded_not_coalesced(self) -> None:
        """Non-terminal coalesce: merged token continues through downstream transforms.

        The continuation returns COMPLETED (not COALESCED) because there are
        transforms after the coalesce. rows_coalesced is NOT incremented because
        the row's terminal state is COMPLETED, not COALESCED. Counting ownership
        for rows_coalesced belongs exclusively to accumulate_row_outcomes.
        """
        merged_token = make_token_info()
        outcome = _make_merged_coalesce_outcome(merged_token)

        executor, processor, counters, pending, node_map = self._setup(
            timed_out_outcomes=[outcome],
            total_transforms=3,
            coalesce_step=1,
        )
        # Non-terminal: downstream transforms produce COMPLETED
        processor.complete_coalesce_merge_results = [
            _make_result(TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW, token=merged_token, sink_name="output"),
        ]

        ctx = _FakeContext()
        handle_coalesce_timeouts(
            coalesce_executor=executor,
            coalesce_node_map=node_map,
            processor=processor,
            ctx=ctx,
            counters=counters,
            pending_tokens=pending,
        )

        assert counters.rows_coalesced == 0, "Non-terminal coalesce should not count as COALESCED"
        assert counters.rows_succeeded == 1
        assert processor.complete_coalesce_merge_calls == [
            {
                "coalesce_name": CoalesceName("merge_1"),
                "consumed_tokens": tuple(outcome.consumed_tokens),
                "merged_token": merged_token,
                "coalesce_node_id": NodeID("coalesce::merge_1"),
                "ctx": ctx,
            }
        ]

    def test_merged_timeout_missing_node_map_entry_crashes_before_continuation(self) -> None:
        """Merged timeout with graph-map drift raises a typed invariant error."""
        merged_token = make_token_info()
        outcome = _make_merged_coalesce_outcome(merged_token)

        executor, processor, counters, pending, _node_map = self._setup(timed_out_outcomes=[outcome])

        with pytest.raises(OrchestrationInvariantError, match="merge_1"):
            handle_coalesce_timeouts(
                coalesce_executor=executor,
                coalesce_node_map={},
                processor=processor,
                ctx=_FakeContext(),
                counters=counters,
                pending_tokens=pending,
            )

        assert processor.complete_coalesce_merge_calls == []
        assert processor.process_token_calls == []
        assert counters.rows_succeeded == 0
        assert counters.rows_coalesced == 0
        assert pending == _make_pending()

    def test_terminal_coalesce_counts_coalesced_and_succeeded(self) -> None:
        """Terminal coalesce: no downstream transforms, processor returns COALESCED."""
        merged_token = make_token_info()
        outcome = _make_merged_coalesce_outcome(merged_token)

        executor, processor, counters, pending, node_map = self._setup(
            timed_out_outcomes=[outcome],
            total_transforms=1,
            coalesce_step=1,
        )
        # Terminal: processor returns COALESCED (no downstream transforms)
        processor.complete_coalesce_merge_results = [
            _make_result(TerminalOutcome.SUCCESS, TerminalPath.COALESCED, token=merged_token, sink_name="output"),
        ]

        ctx = _FakeContext()
        handle_coalesce_timeouts(
            coalesce_executor=executor,
            coalesce_node_map=node_map,
            processor=processor,
            ctx=ctx,
            counters=counters,
            pending_tokens=pending,
        )

        assert counters.rows_coalesced == 1
        assert counters.rows_succeeded == 1
        assert len(pending["output"]) == 1
        assert processor.complete_coalesce_merge_calls == [
            {
                "coalesce_name": CoalesceName("merge_1"),
                "consumed_tokens": tuple(outcome.consumed_tokens),
                "merged_token": merged_token,
                "coalesce_node_id": NodeID("coalesce::merge_1"),
                "ctx": ctx,
            }
        ]

    def test_failure_increments_coalesce_failed(self) -> None:
        """Failed coalesce (missing branches) increments coalesce_failed and rows_failed.

        Regression: elspeth-045f60670c — rows_failed must reflect consumed tokens.
        """
        outcome = _make_failed_coalesce_outcome(
            failure_reason="quorum_not_met",
            consumed_tokens=(
                _branch_token("token-a"),
                _branch_token("token-b"),
                _branch_token("token-c"),
            ),
        )

        executor, processor, counters, pending, node_map = self._setup(
            timed_out_outcomes=[outcome],
        )

        handle_coalesce_timeouts(
            coalesce_executor=executor,
            coalesce_node_map=node_map,
            processor=processor,
            ctx=_FakeContext(),
            counters=counters,
            pending_tokens=pending,
        )

        assert counters.rows_coalesce_failed == 1
        assert counters.rows_failed == 3  # one per consumed token
        assert counters.rows_coalesced == 0
        assert [call["coalesce_name"] for call in processor.settle_failed_coalesce_group_calls] == ["merge_1"]

    def test_failed_timeout_terminalizes_every_consumed_member_exactly_once(self) -> None:
        """WS3 Task 6 (Ruling 33): the executor no longer records a timed-out
        group's consumed tokens' terminals itself — this sweep must hand EVERY
        consumed token, exactly once, to the one failed-group seam, out of
        claim (a staged escalation loss commits with the sweep's release).
        Set equality also catches consumed tokens missing from the writes."""
        tokens = (
            _branch_token("token-a"),
            _branch_token("token-b"),
            _branch_token("token-c"),
        )
        outcome = _make_failed_coalesce_outcome(failure_reason="quorum_not_met", consumed_tokens=tokens)

        executor, processor, counters, pending, node_map = self._setup(
            timed_out_outcomes=[outcome],
        )

        handle_coalesce_timeouts(
            coalesce_executor=executor,
            coalesce_node_map=node_map,
            processor=processor,
            ctx=_FakeContext(),
            counters=counters,
            pending_tokens=pending,
        )

        assert len(processor.settle_failed_coalesce_group_calls) == 1
        call = processor.settle_failed_coalesce_group_calls[0]
        assert {t.token_id for t in call["consumed_tokens"]} == {"token-a", "token-b", "token-c"}
        assert call["failure_reason"] == "quorum_not_met"
        assert call["group_id"] == "fg-outcomes-test"
        assert call["losses_ride_claim"] is False

    def test_failed_timeout_folds_cascaded_escalation_into_counters(self) -> None:
        """Ruling 34: a cascaded RowResult from the settlement channel's
        remaining-path walk folds into counters/pending_tokens through
        accumulate_row_outcomes — it must not be dropped on the floor."""
        outcome = _make_failed_coalesce_outcome(
            failure_reason="quorum_not_met",
            consumed_tokens=(_branch_token("token-a"),),
        )
        cascaded_token = make_token_info(token_id="outer-sibling")
        cascaded_result = _make_result(TerminalOutcome.FAILURE, TerminalPath.UNROUTED, token=cascaded_token)

        executor, processor, counters, pending, node_map = self._setup(
            timed_out_outcomes=[outcome],
        )
        processor.settle_cascaded_results = [cascaded_result]

        handle_coalesce_timeouts(
            coalesce_executor=executor,
            coalesce_node_map=node_map,
            processor=processor,
            ctx=_FakeContext(),
            counters=counters,
            pending_tokens=pending,
        )

        # The primary consumed token's own failure PLUS the cascaded one.
        assert counters.rows_failed == 2
        assert counters.rows_coalesce_failed == 1

    def test_failed_timeout_counts_an_enclosing_group_failed_by_escalation(self) -> None:
        """An ENCLOSING coalesce the escalation walk fails surfaces its own
        group marker through the same seam; the sweep counts it through the
        same accumulator (the retired M1 gap: it reached rows_failed but was
        never counted as a failed barrier)."""
        outcome = _make_failed_coalesce_outcome(
            failure_reason="quorum_not_met",
            consumed_tokens=(_branch_token("token-a"),),
        )
        outer_member = make_token_info(token_id="outer-sibling")

        executor, processor, counters, pending, node_map = self._setup(
            timed_out_outcomes=[outcome],
        )
        processor.settle_cascaded_results = list(
            failed_barrier_group_results((outer_member,), exception_type="CoalesceFailure", failure_reason="scope_group_failed")
        )

        handle_coalesce_timeouts(
            coalesce_executor=executor,
            coalesce_node_map=node_map,
            processor=processor,
            ctx=_FakeContext(),
            counters=counters,
            pending_tokens=pending,
        )

        assert counters.rows_failed == 2
        assert counters.rows_coalesce_failed == 2

    def test_failed_timeout_raises_if_escalation_yields_an_undrainable_child_item(self) -> None:
        """Ruling 34: a cascaded child_item (a continuation this sweep layer
        cannot drive through the traversal engine) has genuinely nowhere to
        go — fail loudly (NEEDS_CONTEXT-worthy), never a silent discard."""
        outcome = _make_failed_coalesce_outcome(
            failure_reason="quorum_not_met",
            consumed_tokens=(_branch_token("token-a"),),
        )

        executor, processor, counters, pending, node_map = self._setup(
            timed_out_outcomes=[outcome],
        )
        processor = _FakeProcessorWithUndrainableChildItem()

        with pytest.raises(OrchestrationInvariantError, match="no drain seam"):
            handle_coalesce_timeouts(
                coalesce_executor=executor,
                coalesce_node_map=node_map,
                processor=processor,
                ctx=_FakeContext(),
                counters=counters,
                pending_tokens=pending,
            )

    def test_failed_timeout_with_no_arrivals_does_not_terminalize_empty_barrier(self) -> None:
        """A zero-arrival timeout has no blocked scheduler rows to terminalize
        and writes no FAILED state at the barrier, so it is not counted HERE:
        the live rows_coalesce_failed uses the audit derive's evidence, and
        such a group is counted by its first straggler's late-arrival result
        (CoalesceOutcome.first_failure_evidence) if one ever arrives."""
        outcome = _make_failed_coalesce_outcome(failure_reason="best_effort_timeout_no_arrivals")

        executor, processor, counters, pending, node_map = self._setup(
            timed_out_outcomes=[outcome],
        )

        handle_coalesce_timeouts(
            coalesce_executor=executor,
            coalesce_node_map=node_map,
            processor=processor,
            ctx=_FakeContext(),
            counters=counters,
            pending_tokens=pending,
        )

        assert counters.rows_coalesce_failed == 0
        assert counters.rows_failed == 0
        assert counters.rows_coalesced == 0
        assert processor.mark_blocked_barrier_terminal_calls == []
        [call] = processor.settle_failed_coalesce_group_calls
        assert call["consumed_tokens"] == ()
        assert call["group_id"] == "fg-outcomes-test"
        assert call["failure_reason"] == "best_effort_timeout_no_arrivals"
        assert processor.process_token_calls == []


# =============================================================================
# flush_coalesce_pending
# =============================================================================


class TestFlushCoalescePending:
    """Tests for end-of-source coalesce flush."""

    def test_non_terminal_flush_counts_succeeded_not_coalesced(self) -> None:
        """Non-terminal flush: merged token continues through downstream transforms."""
        merged_token = make_token_info()
        outcome = _make_merged_coalesce_outcome(merged_token, coalesce_name="merge_1")

        coalesce_executor = _FakeCoalesceExecutor(flush_outcomes=[outcome])
        processor = _FakeProcessor(
            complete_coalesce_merge_results=[
                _make_result(TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW, token=merged_token, sink_name="output"),
            ]
        )

        counters = _make_counters()
        pending = _make_pending()
        node_map = {CoalesceName("merge_1"): NodeID("coalesce::merge_1")}

        ctx = _FakeContext()
        flush_coalesce_pending(
            coalesce_executor=coalesce_executor,
            coalesce_node_map=node_map,
            processor=processor,
            ctx=ctx,
            counters=counters,
            pending_tokens=pending,
        )

        assert counters.rows_coalesced == 0, "Non-terminal flush should not count as COALESCED"
        assert counters.rows_succeeded == 1
        assert processor.complete_coalesce_merge_calls == [
            {
                "coalesce_name": CoalesceName("merge_1"),
                "consumed_tokens": tuple(outcome.consumed_tokens),
                "merged_token": merged_token,
                "coalesce_node_id": NodeID("coalesce::merge_1"),
                "ctx": ctx,
            }
        ]

    def test_terminal_flush_counts_coalesced_and_succeeded(self) -> None:
        """Terminal flush: no downstream transforms, processor returns COALESCED."""
        merged_token = make_token_info()
        outcome = _make_merged_coalesce_outcome(merged_token, coalesce_name="merge_1")

        coalesce_executor = _FakeCoalesceExecutor(flush_outcomes=[outcome])
        processor = _FakeProcessor(
            complete_coalesce_merge_results=[
                _make_result(TerminalOutcome.SUCCESS, TerminalPath.COALESCED, token=merged_token, sink_name="output"),
            ]
        )
        counters = _make_counters()
        pending = _make_pending()
        node_map = {CoalesceName("merge_1"): NodeID("coalesce::merge_1")}

        ctx = _FakeContext()
        flush_coalesce_pending(
            coalesce_executor=coalesce_executor,
            coalesce_node_map=node_map,
            processor=processor,
            ctx=ctx,
            counters=counters,
            pending_tokens=pending,
        )

        assert counters.rows_coalesced == 1
        assert counters.rows_succeeded == 1
        assert len(pending["output"]) == 1
        assert processor.complete_coalesce_merge_calls == [
            {
                "coalesce_name": CoalesceName("merge_1"),
                "consumed_tokens": tuple(outcome.consumed_tokens),
                "merged_token": merged_token,
                "coalesce_node_id": NodeID("coalesce::merge_1"),
                "ctx": ctx,
            }
        ]

    def test_merged_flush_missing_node_map_entry_crashes_before_continuation(self) -> None:
        """Merged flush with graph-map drift raises a typed invariant error."""
        merged_token = make_token_info()
        outcome = _make_merged_coalesce_outcome(merged_token, coalesce_name="merge_1")

        coalesce_executor = _FakeCoalesceExecutor(flush_outcomes=[outcome])
        processor = _FakeProcessor(
            process_token_results=[
                _make_result(TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW, token=merged_token, sink_name="output"),
            ]
        )
        counters = _make_counters()
        pending = _make_pending()

        with pytest.raises(OrchestrationInvariantError, match="merge_1"):
            flush_coalesce_pending(
                coalesce_executor=coalesce_executor,
                coalesce_node_map={},
                processor=processor,
                ctx=_FakeContext(),
                counters=counters,
                pending_tokens=pending,
            )

        assert processor.complete_coalesce_merge_calls == []
        assert processor.process_token_calls == []
        assert counters.rows_succeeded == 0
        assert counters.rows_coalesced == 0
        assert pending == _make_pending()

    def test_failure_increments_coalesce_failed(self) -> None:
        """Failed flush outcomes increment coalesce_failed and rows_failed counters.

        Regression: elspeth-045f60670c — rows_failed must reflect consumed tokens.
        """
        outcome = _make_failed_coalesce_outcome(
            failure_reason="incomplete_branches",
            coalesce_name="merge_1",
            consumed_tokens=(
                _branch_token("token-a"),
                _branch_token("token-b"),
            ),
        )

        coalesce_executor = _FakeCoalesceExecutor(registered_names=[], flush_outcomes=[outcome])

        counters = _make_counters()
        pending = _make_pending()
        processor = _FakeProcessor()

        flush_coalesce_pending(
            coalesce_executor=coalesce_executor,
            coalesce_node_map={},
            processor=processor,
            ctx=_FakeContext(),
            counters=counters,
            pending_tokens=pending,
        )

        assert counters.rows_coalesce_failed == 1
        assert counters.rows_failed == 2
        assert [call["coalesce_name"] for call in processor.settle_failed_coalesce_group_calls] == ["merge_1"]

    def test_failed_flush_terminalizes_every_consumed_member_exactly_once(self) -> None:
        """WS3 Task 6 (Ruling 33): the executor no longer records a flushed
        group's consumed tokens' terminals itself — this sweep must, through
        the settlement channel, EVERY consumed token, exactly once.
        Completeness by set equality, not just no-duplicates."""
        tokens = (
            _branch_token("token-a"),
            _branch_token("token-b"),
        )
        outcome = _make_failed_coalesce_outcome(
            failure_reason="incomplete_branches",
            coalesce_name="merge_1",
            consumed_tokens=tokens,
        )

        coalesce_executor = _FakeCoalesceExecutor(registered_names=[], flush_outcomes=[outcome])

        counters = _make_counters()
        pending = _make_pending()
        processor = _FakeProcessor()

        flush_coalesce_pending(
            coalesce_executor=coalesce_executor,
            coalesce_node_map={},
            processor=processor,
            ctx=_FakeContext(),
            counters=counters,
            pending_tokens=pending,
        )

        assert len(processor.settle_failed_coalesce_group_calls) == 1
        call = processor.settle_failed_coalesce_group_calls[0]
        assert {t.token_id for t in call["consumed_tokens"]} == {"token-a", "token-b"}
        assert call["failure_reason"] == "incomplete_branches"
        assert call["losses_ride_claim"] is False
        assert counters.rows_failed == 2
        assert counters.rows_coalesce_failed == 1

    def test_failed_flush_requires_coalesce_name(self) -> None:
        """Failed flush outcomes need an explicit barrier key before counters move."""
        tokens = (make_token_info(token_id="token-1"),)
        outcome = _make_failed_coalesce_outcome(failure_reason="incomplete_branches", consumed_tokens=tokens)

        coalesce_executor = _FakeCoalesceExecutor(flush_outcomes=[outcome])

        counters = _make_counters()
        pending = _make_pending()
        processor = _FakeProcessor()

        with pytest.raises(AuditIntegrityError, match="carries no coalesce_name"):
            flush_coalesce_pending(
                coalesce_executor=coalesce_executor,
                coalesce_node_map={},
                processor=processor,
                ctx=_FakeContext(),
                counters=counters,
                pending_tokens=pending,
            )

        assert processor.mark_blocked_barrier_terminal_calls == []
        assert processor.settle_failed_coalesce_group_calls == []
        assert counters.rows_coalesce_failed == 0
        assert counters.rows_failed == 0

    def test_empty_flush_is_noop(self) -> None:
        """No pending coalesces means nothing happens."""
        coalesce_executor = _FakeCoalesceExecutor(flush_outcomes=[])

        counters = _make_counters()
        pending = _make_pending()
        processor = _FakeProcessor()

        flush_coalesce_pending(
            coalesce_executor=coalesce_executor,
            coalesce_node_map={},
            processor=processor,
            ctx=_FakeContext(),
            counters=counters,
            pending_tokens=pending,
        )

        assert counters.rows_coalesced == 0
        assert counters.rows_coalesce_failed == 0
        assert processor.mark_blocked_barrier_terminal_calls == []
        assert coalesce_executor.get_registered_names_call_count == 0

    def test_registered_barrier_without_live_outcome_does_not_terminalize_scheduler_work(self) -> None:
        """End-of-source sweep cannot turn durable BLOCKED rows terminal without live token evidence."""
        coalesce_executor = _FakeCoalesceExecutor(flush_outcomes=[])

        counters = _make_counters()
        pending = _make_pending()
        processor = _FakeProcessor()

        flush_coalesce_pending(
            coalesce_executor=coalesce_executor,
            coalesce_node_map={CoalesceName("merge_1"): NodeID("coalesce::merge_1")},
            processor=processor,
            ctx=_FakeContext(),
            counters=counters,
            pending_tokens=pending,
        )

        assert processor.mark_blocked_barrier_terminal_calls == []
        assert coalesce_executor.get_registered_names_call_count == 0


# =============================================================================
# CoalesceOutcome state validation
# BUG FIX: P1-2026-02-14 — invalid CoalesceOutcome states were silently
# ignored, potentially losing work or hiding bugs.
# =============================================================================


class TestCoalesceOutcomeValidation:
    """Tests that invalid CoalesceOutcome states crash instead of being silently ignored.

    BUG: handle_coalesce_timeouts and flush_coalesce_pending only checked
    two branches (merged_token / failure_reason) with no else clause.
    If a malformed outcome arrived (both None, or both set), it was silently
    dropped, violating fail-fast expectations.
    """

    def test_handle_coalesce_timeouts_rejects_both_none(self) -> None:
        """Outcome with both merged_token=None and failure_reason=None crashes."""
        from elspeth.contracts.errors import OrchestrationInvariantError

        outcome = _FakeCoalesceOutcome(merged_token=None, failure_reason=None)

        coalesce_executor = _FakeCoalesceExecutor(timed_out_outcomes=[outcome])

        counters = _make_counters()
        pending = _make_pending()
        node_map = {CoalesceName("merge_1"): NodeID("coalesce::merge_1")}

        with pytest.raises(OrchestrationInvariantError, match="Invalid CoalesceOutcome state"):
            handle_coalesce_timeouts(
                coalesce_executor=coalesce_executor,
                coalesce_node_map=node_map,
                processor=_FakeProcessor(),
                ctx=_FakeContext(),
                counters=counters,
                pending_tokens=pending,
            )

    def test_handle_coalesce_timeouts_rejects_both_set(self) -> None:
        """Outcome with both merged_token and failure_reason set crashes."""
        from elspeth.contracts.errors import OrchestrationInvariantError

        outcome = _FakeCoalesceOutcome(merged_token=make_token_info(), failure_reason="some_failure")

        coalesce_executor = _FakeCoalesceExecutor(timed_out_outcomes=[outcome])

        counters = _make_counters()
        pending = _make_pending()
        node_map = {CoalesceName("merge_1"): NodeID("coalesce::merge_1")}

        with pytest.raises(OrchestrationInvariantError, match="Invalid CoalesceOutcome state"):
            handle_coalesce_timeouts(
                coalesce_executor=coalesce_executor,
                coalesce_node_map=node_map,
                processor=_FakeProcessor(),
                ctx=_FakeContext(),
                counters=counters,
                pending_tokens=pending,
            )

    def test_flush_coalesce_pending_rejects_both_none(self) -> None:
        """flush_coalesce_pending crashes on outcome with both fields None."""
        from elspeth.contracts.errors import OrchestrationInvariantError

        outcome = _FakeCoalesceOutcome(merged_token=None, failure_reason=None)

        coalesce_executor = _FakeCoalesceExecutor(registered_names=[], flush_outcomes=[outcome])

        counters = _make_counters()
        pending = _make_pending()

        with pytest.raises(OrchestrationInvariantError, match="Invalid CoalesceOutcome state"):
            flush_coalesce_pending(
                coalesce_executor=coalesce_executor,
                coalesce_node_map={},
                processor=_FakeProcessor(),
                ctx=_FakeContext(),
                counters=counters,
                pending_tokens=pending,
            )

    def test_flush_coalesce_pending_rejects_both_set(self) -> None:
        """flush_coalesce_pending crashes on outcome with both fields set."""
        from elspeth.contracts.errors import OrchestrationInvariantError

        outcome = _FakeCoalesceOutcome(merged_token=make_token_info(), failure_reason="contradictory", coalesce_name="merge_1")

        coalesce_executor = _FakeCoalesceExecutor(flush_outcomes=[outcome])

        counters = _make_counters()
        pending = _make_pending()

        with pytest.raises(OrchestrationInvariantError, match="Invalid CoalesceOutcome state"):
            flush_coalesce_pending(
                coalesce_executor=coalesce_executor,
                coalesce_node_map={CoalesceName("merge_1"): NodeID("coalesce::merge_1")},
                processor=_FakeProcessor(),
                ctx=_FakeContext(),
                counters=counters,
                pending_tokens=pending,
            )

    def test_flush_coalesce_pending_rejects_missing_coalesce_name(self) -> None:
        """flush_coalesce_pending crashes if merged_token present but coalesce_name is None."""
        from elspeth.contracts.errors import OrchestrationInvariantError

        outcome = _FakeCoalesceOutcome(merged_token=make_token_info(), failure_reason=None, coalesce_name=None)

        coalesce_executor = _FakeCoalesceExecutor(registered_names=[], flush_outcomes=[outcome])

        counters = _make_counters()
        pending = _make_pending()

        with pytest.raises(OrchestrationInvariantError, match="coalesce_name is None"):
            flush_coalesce_pending(
                coalesce_executor=coalesce_executor,
                coalesce_node_map={},
                processor=_FakeProcessor(),
                ctx=_FakeContext(),
                counters=counters,
                pending_tokens=pending,
            )


class TestRowUnionFailureTelemetry:
    @staticmethod
    def _failed_outcome() -> RowUnionOutcome:
        return RowUnionOutcome(
            held=False,
            consumed_tokens=(
                make_token_info(row_id="row-1", token_id="token-1"),
                make_token_info(row_id="row-1", token_id="token-2"),
            ),
            failure_reason="row_union_timeout",
            row_union_name="variant_union",
            outcomes_recorded=True,
        )

    def test_timeout_emits_token_completed_for_every_consumed_token(self) -> None:
        executor = _FakeRowUnionExecutor(timed_out_outcomes=[self._failed_outcome()])
        processor = _FakeProcessor(mark_blocked_barrier_terminal_result=2)
        counters = _make_counters()
        ctx = _FakeContext()

        handle_row_union_timeouts(
            row_union_executor=executor,
            processor=processor,
            ctx=ctx,
            counters=counters,
        )

        assert [event.token_id for event in ctx.emitted_events] == ["token-1", "token-2"]
        assert all(event.outcome is TerminalOutcome.FAILURE for event in ctx.emitted_events)
        assert all(event.path is TerminalPath.UNROUTED for event in ctx.emitted_events)
        assert counters.rows_coalesce_failed == 1

    def test_end_of_source_flush_emits_token_completed_for_every_consumed_token(self) -> None:
        executor = _FakeRowUnionExecutor(flush_outcomes=[self._failed_outcome()])
        processor = _FakeProcessor(mark_blocked_barrier_terminal_result=2)
        counters = _make_counters()
        ctx = _FakeContext()

        flush_row_union_pending(
            row_union_executor=executor,
            processor=processor,
            ctx=ctx,
            counters=counters,
        )

        assert [event.token_id for event in ctx.emitted_events] == ["token-1", "token-2"]
        assert counters.rows_coalesce_failed == 1
