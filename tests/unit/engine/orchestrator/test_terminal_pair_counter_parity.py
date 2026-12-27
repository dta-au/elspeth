# tests/unit/engine/orchestrator/test_terminal_pair_counter_parity.py
"""Terminal-pair counter effects: one table, three consumers (elspeth-feeb4482fc).

``TERMINAL_PAIR_COUNTER_EFFECTS`` is the single source of truth for how each
legal ``(TerminalOutcome, TerminalPath)`` pair moves ``ExecutionCounters``.
These tests pin the parity contract EXTENSIONALLY: for every pair, the live
accumulator (``accumulate_row_outcomes``), the sink-diversion reconciler
(``reconcile_sink_write_diversions``), and the audit derive
(``derive_terminal_status_from_audit``) must all agree with the table — so a
terminal-pair semantic change lands in exactly one place, and a new pair
added to ``contracts.enums._LEGAL_TERMINAL_PAIRS`` cannot reach one switch
without the others (the module's import-time lockstep guard plus these tests
fail first).
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from elspeth.contracts import PendingOutcome, TokenInfo
from elspeth.contracts.audit import TokenOutcome
from elspeth.contracts.enums import _LEGAL_TERMINAL_PAIRS, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError, OrchestrationInvariantError
from elspeth.contracts.results import FailureInfo
from elspeth.contracts.source_end import SourceCutShort
from elspeth.core.landscape.rejected_rows import RefusedFailedRows
from elspeth.engine.executors.sink import DiversionCounts
from elspeth.engine.orchestrator.counter_classification import (
    TERMINAL_PAIR_COUNTER_EFFECTS,
    TerminalPairCounterEffect,
    apply_counter_increments,
)
from elspeth.engine.orchestrator.outcomes import accumulate_row_outcomes, reconcile_sink_write_diversions
from elspeth.engine.orchestrator.run_status import derive_terminal_status_from_audit
from elspeth.engine.orchestrator.types import ExecutionCounters
from elspeth.testing import make_token_info

_RECORDED_AT = datetime(2026, 7, 3, 12, 0, 0, tzinfo=UTC)
_SINK = "output"

# Counter fields the table governs. rows_processed and structural failure counts
# are query-derived in the audit path (distinct source rows / FAILED coalesce
# node_states), never per-record increments, so they are outside the table. A
# source that was cut short is a fact of its lifecycle, not of any token.
_TABLE_GOVERNED_FIELDS = tuple(
    f.name
    for f in fields(ExecutionCounters)
    if f.name not in ("rows_processed", "rows_coalesce_failed", "collector_groups_failed", "routed_destinations", "sources_cut_short")
)


def _expected_counters(effect: TerminalPairCounterEffect) -> ExecutionCounters:
    expected = ExecutionCounters()
    apply_counter_increments(expected, effect)
    if effect.counts_routed_destination:
        expected.routed_destinations[_SINK] += 1
    return expected


def _governed_field_pairs(actual: ExecutionCounters, expected: ExecutionCounters) -> tuple[tuple[str, int, int], ...]:
    """Explicit ``(field, actual, expected)`` triples for the table-governed counters.

    Written out rather than reflected: a counters object missing a governed field
    raises ``AttributeError`` here instead of silently skipping the comparison.
    The assertion keeps the table pinned to ``_TABLE_GOVERNED_FIELDS``, which is
    still derived from the live ``ExecutionCounters`` dataclass.
    """
    pairs: tuple[tuple[str, int, int], ...] = (
        ("rows_succeeded", actual.rows_succeeded, expected.rows_succeeded),
        ("rows_failed", actual.rows_failed, expected.rows_failed),
        ("rows_routed_success", actual.rows_routed_success, expected.rows_routed_success),
        ("rows_routed_failure", actual.rows_routed_failure, expected.rows_routed_failure),
        ("rows_quarantined", actual.rows_quarantined, expected.rows_quarantined),
        ("rows_forked", actual.rows_forked, expected.rows_forked),
        ("rows_coalesced", actual.rows_coalesced, expected.rows_coalesced),
        ("rows_expanded", actual.rows_expanded, expected.rows_expanded),
        ("rows_buffered", actual.rows_buffered, expected.rows_buffered),
        ("rows_diverted", actual.rows_diverted, expected.rows_diverted),
        ("rows_sent_to_fallback", actual.rows_sent_to_fallback, expected.rows_sent_to_fallback),
    )
    covered = {name for name, _, _ in pairs}
    governed = set(_TABLE_GOVERNED_FIELDS)
    assert covered == governed, f"governed-counter table drifted: missing={governed - covered}, extra={covered - governed}"
    return pairs


def _assert_governed_fields_match(actual: ExecutionCounters, expected: ExecutionCounters, *, context: str) -> None:
    for field_name, actual_value, expected_value in _governed_field_pairs(actual, expected):
        assert actual_value == expected_value, f"{context}: {field_name} diverged from the counter-effect table"
    assert dict(actual.routed_destinations) == dict(expected.routed_destinations), f"{context}: routed_destinations diverged"


# ---------------------------------------------------------------------------
# Audit derive fakes (same shape as test_run_status.py)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _FakeQuery:
    outcomes: list[TokenOutcome]

    def get_all_token_outcomes_for_run(self, run_id: str) -> list[TokenOutcome]:
        return self.outcomes


@dataclass(frozen=True, slots=True)
class _FakeRunStatusProjection:
    outcomes: list[TokenOutcome]

    def count_distinct_source_rows_with_terminal_outcome(self, run_id: str) -> int:
        return len({o.token_id for o in self.outcomes if o.completed})

    def count_failed_coalesce_barrier_rows(self, run_id: str) -> int:
        return 0

    def count_failed_collector_groups(self, run_id: str) -> int:
        return 0

    def count_refused_failed_rows(self, run_id: str) -> RefusedFailedRows:
        return RefusedFailedRows(on_fallback=0, rejected_by_source=0)

    def sources_cut_short(self, run_id: str) -> tuple[SourceCutShort, ...]:
        return ()


@dataclass(frozen=True, slots=True)
class _FakeFactory:
    query: _FakeQuery
    run_status_projection: _FakeRunStatusProjection


def _fake_factory(outcomes: list[TokenOutcome]) -> _FakeFactory:
    return _FakeFactory(query=_FakeQuery(outcomes), run_status_projection=_FakeRunStatusProjection(outcomes))


def _token_outcome(
    outcome: TerminalOutcome | None,
    path: TerminalPath,
    *,
    sink_name: str | None,
    completed: bool = True,
) -> TokenOutcome:
    return TokenOutcome(
        outcome_id="oc-1",
        run_id="run-1",
        token_id="tok-1",
        outcome=outcome,
        path=path,
        completed=completed,
        recorded_at=_RECORDED_AT,
        sink_name=sink_name,
    )


# ---------------------------------------------------------------------------
# Live accumulator fakes (attribute-shape of RowResult; no mocks)
# ---------------------------------------------------------------------------


def _row_result(
    outcome: TerminalOutcome | None,
    path: TerminalPath,
    *,
    sink_name: str | None = None,
    error: FailureInfo | None = None,
    token: TokenInfo | None = None,
) -> Any:
    result_token = token or make_token_info()
    return SimpleNamespace(
        outcome=outcome,
        path=path,
        token=result_token,
        sink_name=sink_name,
        error=error,
        # A real sink-bound result always carries its durable handoff (_route_to_sink refuses one without).
        scheduler_pending_sink=True,
        authoritative_error_hash=None,
        join_group_id="join-1" if path is TerminalPath.COALESCED else None,
        counts_failed_barrier=False,
    )


def _accumulate_inputs_for(pair: tuple[TerminalOutcome | None, TerminalPath]) -> Any:
    outcome, path = pair
    effect = TERMINAL_PAIR_COUNTER_EFFECTS[pair]
    sink_bound = effect.sink_reconcilable and path is not TerminalPath.QUARANTINED_AT_SOURCE
    sink_name = _SINK if (sink_bound or effect.counts_routed_destination) else None
    error = FailureInfo(exception_type="ValueError", message="boom") if path is TerminalPath.ON_ERROR_ROUTED else None
    return _row_result(outcome, path, sink_name=sink_name, error=error)


_ALL_TABLE_PAIRS = sorted(TERMINAL_PAIR_COUNTER_EFFECTS, key=str)
_PROCESSING_PAIRS = [pair for pair in _ALL_TABLE_PAIRS if not TERMINAL_PAIR_COUNTER_EFFECTS[pair].forbidden_in_processing_results]
_FORBIDDEN_PAIRS = [pair for pair in _ALL_TABLE_PAIRS if TERMINAL_PAIR_COUNTER_EFFECTS[pair].forbidden_in_processing_results]
_RECONCILABLE_PAIRS = [pair for pair in _ALL_TABLE_PAIRS if TERMINAL_PAIR_COUNTER_EFFECTS[pair].sink_reconcilable]


class TestTableLockstep:
    """The table's key set tracks the contract layer exactly."""

    def test_terminal_keys_match_legal_pairs(self) -> None:
        assert frozenset(k for k in TERMINAL_PAIR_COUNTER_EFFECTS if k[0] is not None) == _LEGAL_TERMINAL_PAIRS

    def test_non_terminal_keys_are_buffered_and_abandoned(self) -> None:
        assert frozenset(k for k in TERMINAL_PAIR_COUNTER_EFFECTS if k[0] is None) == frozenset(
            {(None, TerminalPath.BUFFERED), (None, TerminalPath.ABANDONED)}
        )

    def test_increments_name_real_counter_fields(self) -> None:
        counter_fields = frozenset(f.name for f in fields(ExecutionCounters))
        for key, effect in TERMINAL_PAIR_COUNTER_EFFECTS.items():
            assert frozenset(effect.increments) <= counter_fields, key


class TestAuditDeriveMatchesTable:
    """derive_terminal_status_from_audit applies exactly the table's effects."""

    @pytest.mark.parametrize("pair", [p for p in _ALL_TABLE_PAIRS if p[0] is not None], ids=str)
    def test_terminal_pair_counters_match_table(self, pair: tuple[TerminalOutcome | None, TerminalPath]) -> None:
        effect = TERMINAL_PAIR_COUNTER_EFFECTS[pair]
        # COALESCED derive counts only the merged output (sink_name set);
        # routed pairs are contract-bound to carry sink_name.
        sink_name = _SINK if (effect.counts_routed_destination or pair[1] is TerminalPath.COALESCED) else None
        factory = _fake_factory([_token_outcome(pair[0], pair[1], sink_name=sink_name)])

        _status, counters = derive_terminal_status_from_audit(factory, "run-1")  # type: ignore[arg-type]

        _assert_governed_fields_match(counters, _expected_counters(effect), context=f"derive {pair!r}")

    def test_buffered_record_counts_rows_buffered(self) -> None:
        factory = _fake_factory([_token_outcome(None, TerminalPath.BUFFERED, sink_name=None, completed=False)])

        _status, counters = derive_terminal_status_from_audit(factory, "run-1")  # type: ignore[arg-type]

        expected = _expected_counters(TERMINAL_PAIR_COUNTER_EFFECTS[(None, TerminalPath.BUFFERED)])
        _assert_governed_fields_match(counters, expected, context="derive (None, BUFFERED)")

    def test_abandoned_record_crashes_the_derive(self) -> None:
        """ADR-038: an ABANDONED record on a run being re-derived is an audit
        contradiction — the record asserts no resume can ever run, yet the
        derive only executes inside a resume. Fail closed, never count."""
        factory = _fake_factory([_token_outcome(None, TerminalPath.ABANDONED, sink_name=None, completed=False)])

        with pytest.raises(AuditIntegrityError, match="ABANDONED"):
            derive_terminal_status_from_audit(factory, "run-1")  # type: ignore[arg-type]

    def test_coalesced_consumed_input_counts_nothing(self) -> None:
        """A consumed branch input (sink_name None) delegates to the merged token."""
        factory = _fake_factory([_token_outcome(TerminalOutcome.SUCCESS, TerminalPath.COALESCED, sink_name=None)])

        _status, counters = derive_terminal_status_from_audit(factory, "run-1")  # type: ignore[arg-type]

        _assert_governed_fields_match(counters, ExecutionCounters(), context="derive consumed COALESCED input")


class TestLiveAccumulatorMatchesTable:
    """accumulate_row_outcomes applies exactly the table's effects."""

    @pytest.mark.parametrize("pair", _PROCESSING_PAIRS, ids=str)
    def test_processing_pair_counters_match_table(self, pair: tuple[TerminalOutcome | None, TerminalPath]) -> None:
        counters = ExecutionCounters()
        pending_tokens: dict[str, list[Any]] = {_SINK: []}

        accumulate_row_outcomes([_accumulate_inputs_for(pair)], counters, pending_tokens)

        _assert_governed_fields_match(counters, _expected_counters(TERMINAL_PAIR_COUNTER_EFFECTS[pair]), context=f"accumulate {pair!r}")

    @pytest.mark.parametrize("pair", _FORBIDDEN_PAIRS, ids=str)
    def test_diversion_pairs_are_forbidden_in_processing_results(self, pair: tuple[TerminalOutcome | None, TerminalPath]) -> None:
        counters = ExecutionCounters()
        with pytest.raises(OrchestrationInvariantError, match="forbidden in processing results"):
            accumulate_row_outcomes([_row_result(pair[0], pair[1], sink_name=_SINK)], counters, {_SINK: []})


class TestReconcileMatchesTable:
    """reconcile_sink_write_diversions subtracts exactly the table's effects."""

    @pytest.mark.parametrize("pair", _RECONCILABLE_PAIRS, ids=str)
    def test_reconcile_inverts_table_increments(self, pair: tuple[TerminalOutcome | None, TerminalPath]) -> None:
        effect = TERMINAL_PAIR_COUNTER_EFFECTS[pair]
        counters = ExecutionCounters()
        for _ in range(3):
            apply_counter_increments(counters, effect)
            if effect.counts_routed_destination:
                counters.routed_destinations[_SINK] += 1
        error_hash = "a" * 64 if pair[1] in PendingOutcome._REQUIRES_ERROR_HASH_PATHS else None
        pending = PendingOutcome(
            outcome=pair[0], path=pair[1], error_hash=error_hash, join_group_id=("join-1" if pair[1] is TerminalPath.COALESCED else None)
        )

        # A row that had failed before stays failed on a fallback, and a discard brings its own failure.
        # What its source found stays too. Every other row that a fallback took is in no count but that one.
        expected = {
            (TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE): ExecutionCounters(rows_failed=2, rows_quarantined=3),
            (TerminalOutcome.FAILURE, TerminalPath.ON_ERROR_ROUTED): ExecutionCounters(rows_failed=2),
        }.get(pair, ExecutionCounters(rows_sent_to_fallback=2))
        diversions = DiversionCounts(discard_mode=1, failsink_mode=2)

        reconcile_sink_write_diversions(counters, sink_name=_SINK, pending_outcome=pending, diversions=diversions)

        _assert_governed_fields_match(counters, expected, context=f"reconcile {pair!r}")

    @pytest.mark.parametrize(
        "pair", [p for p in _ALL_TABLE_PAIRS if not TERMINAL_PAIR_COUNTER_EFFECTS[p].sink_reconcilable and p[0] is not None], ids=str
    )
    def test_non_reconcilable_pairs_are_rejected(self, pair: tuple[TerminalOutcome | None, TerminalPath]) -> None:
        error_hash = "a" * 64 if pair[1] in PendingOutcome._REQUIRES_ERROR_HASH_PATHS else None
        pending = PendingOutcome(
            outcome=pair[0], path=pair[1], error_hash=error_hash, join_group_id=("join-1" if pair[1] is TerminalPath.COALESCED else None)
        )
        with pytest.raises(OrchestrationInvariantError, match="Unexpected sink-bound pending pair"):
            reconcile_sink_write_diversions(
                ExecutionCounters(), sink_name=_SINK, pending_outcome=pending, diversions=DiversionCounts(discard_mode=1)
            )

    @pytest.mark.parametrize("pair", _RECONCILABLE_PAIRS, ids=str)
    def test_underflow_fails_closed(self, pair: tuple[TerminalOutcome | None, TerminalPath]) -> None:
        error_hash = "a" * 64 if pair[1] in PendingOutcome._REQUIRES_ERROR_HASH_PATHS else None
        pending = PendingOutcome(
            outcome=pair[0], path=pair[1], error_hash=error_hash, join_group_id=("join-1" if pair[1] is TerminalPath.COALESCED else None)
        )
        with pytest.raises(OrchestrationInvariantError, match="Cannot subtract"):
            reconcile_sink_write_diversions(
                ExecutionCounters(), sink_name=_SINK, pending_outcome=pending, diversions=DiversionCounts(discard_mode=1)
            )
