# tests/unit/engine/orchestrator/test_pending_sink_grouping.py
"""Tests for SinkFlushCoordinator.write_pending_to_sinks grouping logic.

Bug: elspeth-1569caa900 — The grouping logic uses sort+groupby to separate
tokens by PendingOutcome. If pending_sort_key produces wrong grouping,
QUARANTINED tokens could be written with COMPLETED outcome metadata.

These tests drive the real coordinator and verify:
1. Tokens with a different outcome or path are written separately
2. The error reference does not split a write and travels per token
3. Tokens with None pending_outcome are written separately from those with outcomes
4. Sort stability — tokens of one write stay in intake order
5. OrchestrationInvariantError when sink_name is not in config.sinks
"""

from __future__ import annotations

from dataclasses import dataclass, field
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from elspeth.contracts import PendingOutcome, TokenInfo
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import TerminalOutcome, TerminalPath
from elspeth.contracts.errors import GracefulShutdownError, OrchestrationInvariantError
from elspeth.engine.admission import WorkPrevented
from elspeth.engine.orchestrator.sink_flush import SinkFlushCoordinator
from elspeth.engine.orchestrator.types import ExecutionCounters
from elspeth.engine.spans import SpanFactory
from elspeth.testing import make_token_info


@dataclass(frozen=True)
class _RecorderFactoryFake:
    execution: object
    data_flow: object
    query: object


@dataclass(frozen=True)
class _SinkFake:
    _on_write_failure: str | None = None


@dataclass(frozen=True)
class _PipelineConfigFake:
    sinks: dict[str, _SinkFake]
    sink_effect_modes: dict[str, str]
    sink_effect_bindings: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class _OpenWrites:
    """The writes that a cut left open, oldest first; each is the ids of its rows. A run that was not cut has none."""

    writes: tuple[tuple[str, ...], ...] = ()
    owners: tuple[str, ...] = ()

    def get_open_pipeline_effects(self, run_id: str) -> tuple[SimpleNamespace, ...]:
        return tuple(SimpleNamespace(effect_id=str(index), sink_node_id=owner) for index, owner in enumerate(self.owners))

    def get_members(self, effect_id: str) -> tuple[SimpleNamespace, ...]:
        return tuple(SimpleNamespace(token_id=token_id) for token_id in self.writes[int(effect_id)])


def _recorder_factory_fake(open_writes: tuple[tuple[str, ...], ...] = (), *, owners: tuple[str, ...] = ()) -> _RecorderFactoryFake:
    owners = owners or ("node-1",) * len(open_writes)
    assert len(owners) == len(open_writes)
    return _RecorderFactoryFake(
        execution=SimpleNamespace(sink_effects=_OpenWrites(open_writes, owners)),
        data_flow=object(),
        query=SimpleNamespace(
            get_rows_by_ids=lambda ids: [SimpleNamespace(row_id=key, ingest_sequence=i, run_id="test-run") for i, key in enumerate(ids)]
        ),
    )


# =============================================================================
# Helpers — drive the real write_pending_to_sinks and record each write() call
# =============================================================================


def _completed_pending() -> PendingOutcome:
    return PendingOutcome(outcome=TerminalOutcome.SUCCESS, path=TerminalPath.DEFAULT_FLOW)


def _routed_pending() -> PendingOutcome:
    return PendingOutcome(outcome=TerminalOutcome.SUCCESS, path=TerminalPath.GATE_ROUTED)


def _quarantined_pending(*, error_hash: str) -> PendingOutcome:
    return PendingOutcome(
        outcome=TerminalOutcome.FAILURE,
        path=TerminalPath.QUARANTINED_AT_SOURCE,
        error_hash=error_hash,
    )


def _on_error_pending(*, error_hash: str) -> PendingOutcome:
    return PendingOutcome(
        outcome=TerminalOutcome.FAILURE,
        path=TerminalPath.ON_ERROR_ROUTED,
        error_hash=error_hash,
    )


@dataclass(frozen=True)
class _Write:
    """What one SinkExecutor.write() call received from the coordinator."""

    pair: tuple[TerminalOutcome | None, TerminalPath] | None
    token_ids: list[str]
    error_hash_by_token: dict[str, str | None]
    join_group_id_by_token: dict[str, str | None]


def _writes_for(pairs: list[tuple[TokenInfo, PendingOutcome | None]], open_writes: tuple[tuple[str, ...], ...] = ()) -> list[_Write]:
    """Run the production coordinator over one sink's queue and return its write() calls in order."""
    from elspeth.engine.executors.sink import DiversionCounts

    coordinator = SinkFlushCoordinator(span_factory=SpanFactory(), checkpoints=object())
    config = _PipelineConfigFake(sinks={"output": _SinkFake()}, sink_effect_modes={"output": "write"})
    pending_tokens = {"output": list(pairs)}
    with patch("elspeth.engine.executors.sink.SinkExecutor", autospec=True) as sink_executor_cls:
        sink_executor_cls.return_value.write.return_value = (None, DiversionCounts())
        coordinator.write_pending_to_sinks(
            factory=_recorder_factory_fake(open_writes),
            run_id="test-run",
            config=config,
            ctx=SimpleNamespace(shutdown_event=None),
            counters=ExecutionCounters(),
            pending_tokens=pending_tokens,
            sink_id_map={"output": "node-1"},
            edge_map={},
            sink_step=5,
            declared_input_proof={},
        )
        calls = sink_executor_cls.return_value.write.call_args_list
    assert pending_tokens == {"output": []}
    writes = []
    for call in calls:
        pending = call.kwargs["pending_outcome"]
        writes.append(
            _Write(
                pair=None if pending is None else (pending.outcome, pending.path),
                token_ids=[token.token_id for token in call.kwargs["tokens"]],
                error_hash_by_token=dict(call.kwargs["error_hash_by_token"]),
                join_group_id_by_token=dict(call.kwargs["join_group_id_by_token"]),
            )
        )
    return writes


_QUARANTINED = (TerminalOutcome.FAILURE, TerminalPath.QUARANTINED_AT_SOURCE)
_ON_ERROR = (TerminalOutcome.FAILURE, TerminalPath.ON_ERROR_ROUTED)
_COMPLETED = (TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW)
_ROUTED = (TerminalOutcome.SUCCESS, TerminalPath.GATE_ROUTED)


# =============================================================================
# One write per (outcome, path); the error reference travels per token
# =============================================================================


class TestErrorReferenceDoesNotSplitAWrite:
    """Rows for one output are written together whatever their error messages are."""

    def test_distinct_error_references_share_one_write_and_each_row_keeps_its_own(self) -> None:
        count = 300
        hashes = [f"{index:016x}" for index in range(count)]
        # Reverse the references against intake order so that sorting by
        # reference (the previous grouping) would also reverse the rows.
        pairs: list[tuple[TokenInfo, PendingOutcome | None]] = [
            (make_token_info(token_id=f"tok-{index}"), _quarantined_pending(error_hash=hashes[count - 1 - index])) for index in range(count)
        ]

        writes = _writes_for(pairs)

        assert len(writes) == 1
        assert writes[0].pair == _QUARANTINED
        assert writes[0].token_ids == [f"tok-{index}" for index in range(count)]
        assert writes[0].error_hash_by_token == {f"tok-{index}": hashes[count - 1 - index] for index in range(count)}
        assert len(set(writes[0].error_hash_by_token.values())) == count

    def test_rows_sharing_a_reference_keep_it(self) -> None:
        pairs: list[tuple[TokenInfo, PendingOutcome | None]] = [
            (make_token_info(token_id="tok-1"), _quarantined_pending(error_hash="a" * 16)),
            (make_token_info(token_id="tok-2"), _quarantined_pending(error_hash="b" * 16)),
            (make_token_info(token_id="tok-3"), _quarantined_pending(error_hash="a" * 16)),
        ]

        writes = _writes_for(pairs)

        assert len(writes) == 1
        assert writes[0].token_ids == ["tok-1", "tok-2", "tok-3"]
        assert writes[0].error_hash_by_token == {"tok-1": "a" * 16, "tok-2": "b" * 16, "tok-3": "a" * 16}

    def test_rows_without_an_error_carry_no_reference(self) -> None:
        pairs: list[tuple[TokenInfo, PendingOutcome | None]] = [
            (make_token_info(token_id="tok-1"), _completed_pending()),
            (make_token_info(token_id="tok-2"), _completed_pending()),
        ]

        writes = _writes_for(pairs)

        assert len(writes) == 1
        assert writes[0].error_hash_by_token == {"tok-1": None, "tok-2": None}

    def test_two_failure_routes_into_one_output_make_two_writes(self) -> None:
        """Source rejects and transform on_error rows differ in path, so they stay separate writes."""
        pairs: list[tuple[TokenInfo, PendingOutcome | None]] = []
        for index in range(6):
            pending = _quarantined_pending(error_hash=f"{index:016x}") if index % 2 == 0 else _on_error_pending(error_hash=f"{index:016x}")
            pairs.append((make_token_info(token_id=f"tok-{index}"), pending))

        writes = _writes_for(pairs)

        assert [write.pair for write in writes] == [_ON_ERROR, _QUARANTINED]
        assert writes[0].token_ids == ["tok-1", "tok-3", "tok-5"]
        assert writes[1].token_ids == ["tok-0", "tok-2", "tok-4"]
        for write in writes:
            assert write.error_hash_by_token == {token_id: f"{int(token_id[4:]):016x}" for token_id in write.token_ids}


class TestOutcomeAndPathSplitAWrite:
    """QUARANTINED tokens are never written with COMPLETED metadata (elspeth-1569caa900)."""

    def test_interleaved_completed_and_quarantined_are_separate_writes(self) -> None:
        pairs: list[tuple[TokenInfo, PendingOutcome | None]] = []
        for index in range(5):
            if index % 2 == 0:
                pairs.append((make_token_info(token_id=f"tok-c{index}"), _completed_pending()))
            else:
                pairs.append((make_token_info(token_id=f"tok-q{index}"), _quarantined_pending(error_hash=f"{index:016x}")))

        writes = _writes_for(pairs)

        assert [write.pair for write in writes] == [_QUARANTINED, _COMPLETED]
        assert writes[0].token_ids == ["tok-q1", "tok-q3"]
        assert writes[1].token_ids == ["tok-c0", "tok-c2", "tok-c4"]

    def test_three_distinct_pairs_make_three_writes(self) -> None:
        pairs: list[tuple[TokenInfo, PendingOutcome | None]] = [
            (make_token_info(token_id="tok-r"), _routed_pending()),
            (make_token_info(token_id="tok-c"), _completed_pending()),
            (make_token_info(token_id="tok-q"), _quarantined_pending(error_hash="f" * 16)),
        ]

        writes = _writes_for(pairs)

        assert {write.pair for write in writes} == {_COMPLETED, _ROUTED, _QUARANTINED}
        assert len(writes) == 3

    def test_missing_pending_outcome_is_a_separate_last_write(self) -> None:
        """A token without a pending outcome never borrows a neighbour's; SinkExecutor.write refuses it."""
        pairs: list[tuple[TokenInfo, PendingOutcome | None]] = [
            (make_token_info(token_id="tok-n1"), None),
            (make_token_info(token_id="tok-c"), _completed_pending()),
            (make_token_info(token_id="tok-n2"), None),
        ]

        writes = _writes_for(pairs)

        assert [write.pair for write in writes] == [_COMPLETED, None]
        assert writes[1].token_ids == ["tok-n1", "tok-n2"]

    def test_intake_order_is_kept_within_a_write(self) -> None:
        pairs: list[tuple[TokenInfo, PendingOutcome | None]] = [
            (make_token_info(token_id=f"tok-{index}"), _completed_pending()) for index in range(5)
        ]

        writes = _writes_for(pairs)

        assert len(writes) == 1
        assert writes[0].token_ids == [f"tok-{index}" for index in range(5)]

    def test_coalesced_tokens_of_different_merges_share_a_write(self) -> None:
        """The join_group_id travels per token, not in the grouping key."""
        pairs: list[tuple[TokenInfo, PendingOutcome | None]] = [
            (
                make_token_info(token_id="tok-a"),
                PendingOutcome(outcome=TerminalOutcome.SUCCESS, path=TerminalPath.COALESCED, join_group_id="join-1"),
            ),
            (
                make_token_info(token_id="tok-b"),
                PendingOutcome(outcome=TerminalOutcome.SUCCESS, path=TerminalPath.COALESCED, join_group_id="join-2"),
            ),
        ]

        writes = _writes_for(pairs)

        assert len(writes) == 1
        assert writes[0].join_group_id_by_token == {"tok-a": "join-1", "tok-b": "join-2"}

    def test_empty_queue_makes_no_write(self) -> None:
        assert _writes_for([]) == []


# =============================================================================
# OrchestrationInvariantError — sink_name validation
# =============================================================================


class TestSinkNameValidation:
    """Tests for the OrchestrationInvariantError when sink_name is missing from config."""

    def _make_orchestrator(self) -> SinkFlushCoordinator:
        """Build a coordinator with inert dependencies for direct method tests."""
        return SinkFlushCoordinator(span_factory=object(), checkpoints=object())

    def test_missing_sink_name_raises_orchestration_invariant_error(self) -> None:
        """If pending_tokens references a sink not in config.sinks, raise OrchestrationInvariantError."""
        orchestrator = self._make_orchestrator()

        recorder = _recorder_factory_fake()
        config = _PipelineConfigFake(sinks={"output": _SinkFake()}, sink_effect_modes={"output": "write"})  # Only "output" exists
        ctx = SimpleNamespace(shutdown_event=None)

        tok = make_token_info(token_id="tok-1")
        pending_tokens = {
            "nonexistent_sink": [(tok, _completed_pending())],
        }

        with pytest.raises(OrchestrationInvariantError, match="nonexistent_sink"):
            orchestrator.write_pending_to_sinks(
                factory=recorder,
                run_id="test-run",
                config=config,
                ctx=ctx,
                counters=ExecutionCounters(),
                pending_tokens=pending_tokens,
                sink_id_map={"output": "node-1"},
                edge_map={},
                sink_step=5,
                declared_input_proof={},
            )

    def test_empty_token_list_skips_sink(self) -> None:
        """A sink with an empty token list should be skipped without error."""
        orchestrator = self._make_orchestrator()

        recorder = _recorder_factory_fake()
        # Even if the sink doesn't exist in config, empty list means we skip before checking
        config = _PipelineConfigFake(sinks={}, sink_effect_modes={})
        ctx = SimpleNamespace(shutdown_event=None)

        pending_tokens: dict[str, list[tuple[TokenInfo, PendingOutcome | None]]] = {
            "nonexistent_sink": [],
        }

        # Should not raise — empty list triggers `continue` before sink lookup
        orchestrator.write_pending_to_sinks(
            factory=recorder,
            run_id="test-run",
            config=config,
            ctx=ctx,
            counters=ExecutionCounters(),
            pending_tokens=pending_tokens,
            sink_id_map={},
            edge_map={},
            sink_step=5,
            declared_input_proof={},
        )


class TestPendingTokenConsumption:
    """Tests for consuming pending sink groups after durable writes."""

    def _make_orchestrator(self) -> SinkFlushCoordinator:
        """Build a coordinator with inert dependencies for direct method tests."""
        return SinkFlushCoordinator(span_factory=SpanFactory(), checkpoints=object())

    def test_successful_write_consumes_live_pending_tokens(self) -> None:
        """Successfully written groups are removed from the live pending map."""
        from elspeth.engine.executors.sink import DiversionCounts

        orchestrator = self._make_orchestrator()
        recorder = _recorder_factory_fake()
        config = _PipelineConfigFake(sinks={"output": _SinkFake()}, sink_effect_modes={"output": "write"})
        ctx = SimpleNamespace(shutdown_event=None)
        tok_1 = make_token_info(token_id="tok-1")
        tok_2 = make_token_info(token_id="tok-2")
        pending_tokens = {
            "output": [
                (tok_1, _completed_pending()),
                (tok_2, _completed_pending()),
            ],
        }

        with patch("elspeth.engine.executors.sink.SinkExecutor", autospec=True) as sink_executor_cls:
            sink_executor_cls.return_value.write.return_value = (None, DiversionCounts())

            orchestrator.write_pending_to_sinks(
                factory=recorder,
                run_id="test-run",
                config=config,
                ctx=ctx,
                counters=ExecutionCounters(),
                pending_tokens=pending_tokens,
                sink_id_map={"output": "node-1"},
                edge_map={},
                sink_step=5,
                declared_input_proof={},
            )

        assert pending_tokens == {"output": []}

    @pytest.mark.parametrize("prior_group_written", [False, True])
    def test_callback_flush_failure_keeps_group_pending(self, prior_group_written: bool) -> None:
        """Groups are retained when post-sink callback flush fails."""
        from elspeth.engine.executors.sink import DiversionCounts

        flushes = 0

        class _FailingFlushCallback:
            def __call__(self, _token: TokenInfo) -> None:
                return None

            def flush(self) -> None:
                nonlocal flushes
                flushes += 1
                if prior_group_written and flushes == 1:
                    return
                raise RuntimeError("checkpoint flush failed")

        orchestrator = self._make_orchestrator()
        recorder = _recorder_factory_fake()
        config = _PipelineConfigFake(sinks={"output": _SinkFake()}, sink_effect_modes={"output": "write"})
        ctx = SimpleNamespace(shutdown_event=None)
        tok = make_token_info(token_id="tok-1")
        pending_pair = (tok, _completed_pending())
        pending_tokens = {"output": [pending_pair]}
        if prior_group_written:
            # FAILURE sorts before SUCCESS despite its later intake position.
            pending_tokens["output"].append((make_token_info(token_id="tok-2"), _quarantined_pending(error_hash="first")))

        def write_side_effect(*, tokens, on_token_written, **_kwargs):
            assert on_token_written is not None
            for token in tokens:
                on_token_written(token)
            return None, DiversionCounts()

        with patch("elspeth.engine.executors.sink.SinkExecutor", autospec=True) as sink_executor_cls:
            sink_executor_cls.return_value.write.side_effect = write_side_effect

            with pytest.raises(RuntimeError, match="checkpoint flush failed"):
                orchestrator.write_pending_to_sinks(
                    factory=recorder,
                    run_id="test-run",
                    config=config,
                    ctx=ctx,
                    counters=ExecutionCounters(),
                    pending_tokens=pending_tokens,
                    sink_id_map={"output": "node-1"},
                    edge_map={},
                    sink_step=5,
                    declared_input_proof={},
                    on_token_written_factory=lambda _sink_node_id: _FailingFlushCallback(),
                )

        assert pending_tokens == {"output": [pending_pair]}
        assert flushes == 1 + int(prior_group_written)


@pytest.mark.parametrize(
    ("sinks", "effect_modes"),
    [
        ({"output": _SinkFake()}, {}),
        (
            {
                "output": _SinkFake(_on_write_failure="failsink"),
                "failsink": _SinkFake(),
            },
            {"output": "write"},
        ),
    ],
    ids=["missing-primary-mode", "missing-failsink-mode"],
)
def test_sink_effect_mode_partition_must_cover_runtime_sinks_before_executor_construction(
    sinks: dict[str, _SinkFake],
    effect_modes: dict[str, str],
) -> None:
    from elspeth.engine.executors.sink import DiversionCounts

    coordinator = SinkFlushCoordinator(span_factory=object(), checkpoints=object())
    token = make_token_info(token_id="tok-1")
    edge_map = {("node-output", "__failsink__"): "edge-failsink"} if "failsink" in sinks else {}

    with (
        patch("elspeth.engine.executors.sink.SinkExecutor", autospec=True) as sink_executor_cls,
        pytest.raises(OrchestrationInvariantError, match="effect modes"),
    ):
        sink_executor_cls.return_value.write.return_value = (None, DiversionCounts())
        coordinator.write_pending_to_sinks(
            factory=_recorder_factory_fake(),
            run_id="run-1",
            config=_PipelineConfigFake(sinks=sinks, sink_effect_modes=effect_modes),
            ctx=SimpleNamespace(shutdown_event=None),
            counters=ExecutionCounters(),
            pending_tokens={"output": [(token, _completed_pending())]},
            sink_id_map={"output": "node-output", "failsink": "node-failsink"},
            edge_map=edge_map,
            sink_step=5,
            declared_input_proof={},
        )

    sink_executor_cls.assert_not_called()


def test_flush_threads_live_coordination_worker_into_sink_effects() -> None:

    coordinator = SinkFlushCoordinator(span_factory=object(), checkpoints=object())
    processor = SimpleNamespace(
        coordination_token=SimpleNamespace(worker_id="worker:run-1:process-unique"),
        declared_input_proof={},
        resolve_sink_step=lambda: 5,
        work_prevented=WorkPrevented(),
    )
    loop_ctx = SimpleNamespace(
        counters=ExecutionCounters(),
        config=_PipelineConfigFake(sinks={}, sink_effect_modes={}),
        ctx=SimpleNamespace(shutdown_event=None),
        pending_tokens={},
        processor=processor,
    )

    with patch.object(coordinator, "write_pending_to_sinks") as write_pending:
        coordinator.flush_and_write_sinks(
            factory=_recorder_factory_fake(),  # type: ignore[arg-type]
            run_id="run-1",
            loop_ctx=loop_ctx,
            sink_id_map={},
            edge_map={},
            interrupted_by_shutdown=False,
            coordination_token=CoordinationToken(run_id="run-1", worker_id="worker:run-1:process-unique", leader_epoch=1),
        )

    assert write_pending.call_args.kwargs["worker_id"] == "worker:run-1:process-unique"


def test_writes_that_a_cut_left_open_go_first_and_oldest_first() -> None:
    """Each with exactly its own rows: a later write to an output waits for the one before it."""
    pairs: list[tuple[TokenInfo, PendingOutcome | None]] = [
        (make_token_info(token_id=f"tok-{index}"), _completed_pending()) for index in range(5)
    ]

    writes = _writes_for(pairs, open_writes=(("tok-3", "tok-1"), ("tok-0",)))

    assert [write.token_ids for write in writes] == [["tok-1", "tok-3"], ["tok-0"], ["tok-2", "tok-4"]]


def test_a_write_cannot_put_an_unrelated_output_on_hold() -> None:
    from elspeth.contracts.sink_effects import UncertainWrite
    from elspeth.engine.executors.sink_effects import SinkEffectUnknownError

    pending = {"out": [(make_token_info(token_id="token"), _completed_pending())]}
    coordinator = SinkFlushCoordinator(span_factory=SpanFactory(), checkpoints=object())
    config = _PipelineConfigFake(sinks={"out": _SinkFake()}, sink_effect_modes={"out": "write"})
    with patch("elspeth.engine.executors.sink.SinkExecutor", autospec=True) as executor:
        executor.return_value.write.side_effect = SinkEffectUnknownError((UncertainWrite("one", "other", "other.csv", "row 1"),))
        with pytest.raises(OrchestrationInvariantError, match="unrelated output"):
            coordinator.write_pending_to_sinks(
                factory=_recorder_factory_fake(),
                run_id="test-run",
                config=config,
                ctx=SimpleNamespace(shutdown_event=None),
                counters=ExecutionCounters(),
                pending_tokens=pending,
                sink_id_map={"out": "node"},
                edge_map={},
                sink_step=5,
                declared_input_proof={},
            )


def test_one_report_keeps_both_open_writes_pending_and_drains_the_independent_output() -> None:
    from elspeth.contracts.sink_effects import UncertainWrite
    from elspeth.engine.executors.sink import DiversionCounts
    from elspeth.engine.executors.sink_effects import SinkEffectUnknownError

    pending = {name: [(make_token_info(token_id=name), _completed_pending())] for name in ("first", "second", "third")}
    pending["first"].append((make_token_info(token_id="later"), _completed_pending()))
    config = _PipelineConfigFake(sinks={name: _SinkFake() for name in pending}, sink_effect_modes=dict.fromkeys(pending, "write"))
    writes = (UncertainWrite("one", "first", "first.csv", "row 1"), UncertainWrite("two", "second", "second.csv", "row 2"))
    coordinator = SinkFlushCoordinator(span_factory=SpanFactory(), checkpoints=object())
    with patch("elspeth.engine.executors.sink.SinkExecutor", autospec=True) as executor:
        executor.return_value.write.side_effect = [SinkEffectUnknownError((write,)) for write in writes] + [(None, DiversionCounts())]
        with pytest.raises(SinkEffectUnknownError) as caught:
            coordinator.write_pending_to_sinks(
                factory=_recorder_factory_fake((("first",), ("second",)), owners=("node-first", "node-second")),
                run_id="test-run",
                config=config,
                ctx=SimpleNamespace(shutdown_event=None),
                counters=ExecutionCounters(),
                pending_tokens=pending,
                sink_id_map={name: f"node-{name}" for name in pending},
                edge_map={},
                sink_step=5,
                declared_input_proof={},
            )
        assert [call.kwargs["sink_name"] for call in executor.return_value.write.call_args_list] == ["first", "second", "third"]
    assert caught.value.writes == writes
    assert str(caught.value).count("person must check") == 1
    assert "Waiting for output 'first' (1 row)" in str(caught.value)
    assert [token.token_id for pairs in pending.values() for token, _ in pairs] == ["first", "later", "second"]


@pytest.mark.parametrize("primary_first", [True, False])
def test_resuming_a_primary_can_divert_to_a_fallback_that_already_has_an_open_write(primary_first: bool) -> None:
    from elspeth.contracts.sink_effects import UncertainWrite
    from elspeth.engine.executors.sink import DiversionCounts
    from elspeth.engine.executors.sink_effects import SinkEffectUnknownError, SinkOutputHeldError

    open_writes = [("primary", "new-diversion"), ("aux", "old-diversion")]
    if not primary_first:
        open_writes.reverse()
    factory = _recorder_factory_fake(tuple((key,) for _, key in open_writes), owners=tuple(name for name, _ in open_writes))
    pending = {"primary": [(make_token_info(token_id=k), _completed_pending()) for k in ("new-diversion", "old-diversion", "later")]}
    config = _PipelineConfigFake(
        sinks={"primary": _SinkFake("aux"), "aux": _SinkFake("discard")}, sink_effect_modes={"primary": "write", "aux": "write"}
    )
    coordinator = SinkFlushCoordinator(span_factory=SpanFactory(), checkpoints=object())
    calls = []
    with patch("elspeth.engine.executors.sink.SinkExecutor", autospec=True) as executor:

        def publish(*, tokens, **kwargs):
            (token,) = tokens
            calls.append(token.token_id)
            if token.token_id == "old-diversion":
                raise SinkEffectUnknownError((UncertainWrite("ref", "aux", "file:///aux.csv", "row 2"),))
            if token.token_id == "new-diversion":
                assert "aux" in executor.call_args.kwargs["blocked_outputs"]
                raise SinkOutputHeldError("aux", [token.token_id])
            return None, DiversionCounts()

        executor.return_value.write.side_effect = publish
        with pytest.raises(SinkEffectUnknownError) as caught:
            coordinator.write_pending_to_sinks(
                factory=factory,
                run_id="test-run",
                config=config,
                ctx=SimpleNamespace(shutdown_event=None),
                counters=ExecutionCounters(),
                pending_tokens=pending,
                sink_id_map={"primary": "primary", "aux": "aux"},
                edge_map={("primary", "__failsink__"): "link"},
                sink_step=5,
                declared_input_proof={},
            )
    assert calls == ["old-diversion", "new-diversion", "later"]
    assert "Waiting for output 'aux' (1 row): row 1" in str(caught.value)
    assert "aux.csv', row 2" in str(caught.value)
    assert {token.token_id for token, _ in pending["primary"]} == {"new-diversion", "old-diversion"}


def test_stop_signalled_during_a_held_flush_keeps_the_rows_and_the_stop() -> None:
    from elspeth.contracts.sink_effects import UncertainWrite
    from elspeth.engine.executors.sink import DiversionCounts
    from elspeth.engine.executors.sink_effects import SinkEffectUnknownError, output_notes

    stop = Event()
    prevented = WorkPrevented()
    pending = {n: [(make_token_info(token_id=n), _completed_pending())] for n in ("first", "other")}
    config = _PipelineConfigFake(sinks={n: _SinkFake() for n in pending}, sink_effect_modes=dict.fromkeys(pending, "write"))
    coordinator = SinkFlushCoordinator(span_factory=SpanFactory(), checkpoints=object())

    def publish(*, sink_name, **kwargs):
        if sink_name == "first":
            raise SinkEffectUnknownError((UncertainWrite("ref", "first", "file:///private/x.csv", "row 1"),))
        stop.set()
        return None, DiversionCounts()

    with patch("elspeth.engine.executors.sink.SinkExecutor", autospec=True) as executor:
        executor.return_value.write.side_effect = publish
        with pytest.raises(GracefulShutdownError) as caught:
            coordinator.write_pending_to_sinks(
                factory=_recorder_factory_fake(),
                run_id="test-run",
                config=config,
                ctx=SimpleNamespace(shutdown_event=stop),
                counters=ExecutionCounters(rows_processed=2),
                pending_tokens=pending,
                sink_id_map={n: f"node-{n}" for n in pending},
                edge_map={},
                sink_step=5,
                declared_input_proof={},
                work_prevented=prevented,
            )
    assert prevented.recorded and caught.value.rows_processed == 2
    assert pending["first"] and not pending["other"]
    assert "x.csv" in output_notes(caught.value) and "row 1" in output_notes(caught.value)


def test_a_stop_between_two_writes_counts_the_rows_that_the_first_one_discarded() -> None:
    """The report of a stop names a discarded row as failed, also when a later output was still to be written."""
    from elspeth.engine.executors.sink import DiversionCounts

    # Three rows for ``first``, one of them rejected by its source, and one for ``second``.
    counters = ExecutionCounters(rows_processed=4, rows_succeeded=3, rows_failed=1, rows_quarantined=1)
    pending_tokens = {
        "first": [
            (make_token_info(token_id="rejected"), _quarantined_pending(error_hash="refused")),
            (make_token_info(token_id="discarded"), _completed_pending()),
            (make_token_info(token_id="written"), _completed_pending()),
        ],
        "second": [(make_token_info(token_id="in-work"), _completed_pending())],
    }
    config = _PipelineConfigFake(
        sinks={"first": _SinkFake(), "second": _SinkFake()}, sink_effect_modes={"first": "write", "second": "write"}
    )
    coordinator = SinkFlushCoordinator(span_factory=SpanFactory(), checkpoints=object())
    with patch("elspeth.engine.executors.sink.SinkExecutor", autospec=True) as sink_executor_cls:

        def write(*, sink_name: str, **_kwargs: object) -> tuple[None, DiversionCounts]:
            if sink_name == "second":
                raise sink_executor_cls.call_args.kwargs["make_shutdown_error"]()
            return None, DiversionCounts(discard_mode=1)

        sink_executor_cls.return_value.write.side_effect = write
        with pytest.raises(GracefulShutdownError) as stopped:
            coordinator.write_pending_to_sinks(
                factory=_recorder_factory_fake(),
                run_id="test-run",
                config=config,
                ctx=SimpleNamespace(shutdown_event=None),
                counters=counters,
                pending_tokens=pending_tokens,
                sink_id_map={"first": "node-1", "second": "node-2"},
                edge_map={},
                sink_step=5,
                declared_input_proof={},
            )

    report = stopped.value
    # The row of ``second`` counts as succeeded until its write is known, as before.
    assert (report.rows_succeeded, report.rows_failed, report.rows_quarantined) == (2, 2, 1)
    assert report.rows_succeeded + report.rows_failed + report.rows_sent_to_fallback == report.rows_processed
