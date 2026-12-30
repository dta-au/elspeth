# tests/unit/engine/orchestrator/test_graceful_shutdown.py
"""Unit tests for graceful shutdown contracts and signal handler context.

These tests don't need database access — they verify:
- GracefulShutdownError contract
- INTERRUPTED enum values
- Signal handler context manager (install/restore)
"""

from __future__ import annotations

import hashlib
import os
import signal
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from operator import attrgetter
from types import SimpleNamespace
from unittest.mock import create_autospec, patch

import pytest

from elspeth.contracts import RunStatus
from elspeth.contracts.barrier_scalars import BarrierScalars
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.coordination import StopCause
from elspeth.contracts.errors import GracefulShutdownError
from elspeth.contracts.events import RunCompletionStatus
from elspeth.core.checkpoint import CheckpointManager
from elspeth.engine.orchestrator.run_state import interrupted_run
from elspeth.engine.orchestrator.types import ExecutionCounters


@dataclass(slots=True)
class _BarrierScalarsProcessor:
    scalars: BarrierScalars
    terminalized_batches: list[tuple[str, ...]] = field(default_factory=list)

    def get_barrier_scalars(self) -> BarrierScalars:
        return self.scalars

    def mark_sink_bound_scheduler_terminal_many(self, token_ids: tuple[str, ...]) -> None:
        self.terminalized_batches.append(token_ids)


@dataclass(frozen=True, slots=True)
class _LoopContextSlice:
    processor: _BarrierScalarsProcessor
    pending_tokens: dict[str, list[object]]


@dataclass(frozen=True, slots=True)
class _SinkSlice:
    _on_write_failure: str | None = None


def _checkpoint_config(*, enabled: bool = True) -> RuntimeCheckpointConfig:
    return RuntimeCheckpointConfig(enabled=enabled, frequency=1, checkpoint_interval=None)


def _checkpoint_manager_mock() -> CheckpointManager:
    return create_autospec(CheckpointManager, instance=True)


class TestGracefulShutdownError:
    """Tests for GracefulShutdownError contract."""

    def test_error_attributes(self) -> None:
        """Error carries rows_processed and run_id."""
        err = GracefulShutdownError(rows_processed=42, run_id="run-abc")
        assert err.rows_processed == 42
        assert err.run_id == "run-abc"
        assert "42" in str(err)
        assert "run-abc" in str(err)

    def test_error_message_includes_resume_hint(self) -> None:
        """Message suggests the dry-run probe, not an --execute promise.

        elspeth-1f5b83cd28: the exception cannot see source lifecycle or the
        resume baseline, so it must not promise that ``--execute`` will
        succeed — the CLI handlers consult the shared gate for that.
        """
        err = GracefulShutdownError(rows_processed=10, run_id="run-xyz")
        assert "elspeth resume run-xyz" in str(err)
        assert "--execute" not in str(err)

    def test_error_is_exception(self) -> None:
        """GracefulShutdownError is an Exception subclass."""
        err = GracefulShutdownError(rows_processed=0, run_id="run-0")
        assert isinstance(err, Exception)

    def test_error_carries_outcome_counters(self) -> None:
        """GracefulShutdownError carries real outcome counters for RunSummary.

        Regression: The graceful-shutdown handler hard-coded succeeded/failed/
        quarantined/routed to 0 in RunSummary because GracefulShutdownError
        only carried rows_processed. Now it must carry full counters.
        """
        err = GracefulShutdownError(
            rows_processed=100,
            run_id="run-abc",
            rows_succeeded=80,
            rows_failed=10,
            rows_quarantined=5,
            rows_routed_success=5,
            rows_routed_failure=0,
            routed_destinations={"archive": 3, "review": 2},
        )
        assert err.rows_succeeded == 80
        assert err.rows_failed == 10
        assert err.rows_quarantined == 5
        assert err.rows_routed_success == 5
        assert err.rows_routed_failure == 0
        assert err.routed_destinations == {"archive": 3, "review": 2}

    def test_error_counters_default_to_zero(self) -> None:
        """Backwards-compatible: omitting counters defaults to zero."""
        err = GracefulShutdownError(rows_processed=42, run_id="run-xyz")
        assert err.rows_succeeded == 0
        assert err.rows_failed == 0
        assert err.rows_quarantined == 0
        assert err.rows_routed_success == 0
        assert err.rows_routed_failure == 0
        assert err.routed_destinations == {}


def test_a_stopped_run_reports_every_count_of_its_loop() -> None:
    counts = ExecutionCounters(
        rows_processed=21,
        rows_succeeded=8,
        rows_failed=1,
        rows_routed_success=2,
        rows_routed_failure=3,
        rows_quarantined=4,
        rows_sent_to_fallback=5,
        rows_forked=1,
        routed_destinations=Counter({"review": 2}),
    )
    stopped = interrupted_run("run", counts)
    reported = {name: value for name, value in vars(stopped).items() if name != "run_id"}
    assert reported == {name: attrgetter(name)(counts) for name in reported}
    assert (stopped.run_id, stopped.rows_split_or_combined) == ("run", True)


class TestRunStatusInterrupted:
    """Tests for INTERRUPTED enum values."""

    def test_run_status_has_interrupted(self) -> None:
        assert RunStatus.INTERRUPTED == RunStatus.INTERRUPTED
        assert RunStatus.INTERRUPTED.value == "interrupted"

    def test_run_completion_status_has_interrupted(self) -> None:
        assert RunCompletionStatus.INTERRUPTED == RunCompletionStatus.INTERRUPTED
        assert RunCompletionStatus.INTERRUPTED.value == "interrupted"


class TestShutdownHandlerContext:
    """Tests for shutdown_handler_context() signal handler management.

    The context manager is a standalone module function (no orchestrator
    state) — tests exercise it directly, which is also the production call
    path (``core.py`` invokes ``shutdown_handler_context()`` directly).
    """

    def test_handler_restores_original_signals(self) -> None:
        """After context exits, signal handlers are restored."""
        from elspeth.engine.orchestrator.shutdown import shutdown_handler_context

        original_sigint = signal.getsignal(signal.SIGINT)
        original_sigterm = signal.getsignal(signal.SIGTERM)

        with shutdown_handler_context() as (event, _cause):
            # Inside: handlers should be different from original
            current_sigint = signal.getsignal(signal.SIGINT)
            assert current_sigint != original_sigint
            assert not event.is_set()

        # After: handlers should be restored
        assert signal.getsignal(signal.SIGINT) == original_sigint
        assert signal.getsignal(signal.SIGTERM) == original_sigterm

    def test_context_yields_unset_event(self) -> None:
        """Context manager yields a threading.Event that starts unset."""
        from elspeth.engine.orchestrator.shutdown import shutdown_handler_context

        with shutdown_handler_context() as (event, _cause):
            assert isinstance(event, threading.Event)
            assert not event.is_set()

    def test_handler_sets_event_on_signal(self) -> None:
        """Signal handler sets the event when invoked."""
        from elspeth.engine.orchestrator.shutdown import shutdown_handler_context

        with shutdown_handler_context() as (event, _cause):
            assert not event.is_set()
            # Simulate signal by calling the handler directly
            handler = signal.getsignal(signal.SIGINT)
            assert callable(handler)
            handler(signal.SIGINT, None)
            assert event.is_set()

    @pytest.mark.parametrize("ends_a_wait", [False, True])
    def test_a_second_interrupt_ends_a_wait_or_the_process_and_a_third_one_the_process(self, ends_a_wait: bool) -> None:
        from elspeth.engine.orchestrator.shutdown import shutdown_handler_context

        asked: list[bool] = []

        def ends_waits() -> bool:
            asked.append(event.is_set())
            return ends_a_wait

        def interrupts() -> bool:
            try:
                signal.raise_signal(signal.SIGINT)
                time.sleep(0.5)  # An interrupt that is still on its way arrives here.
            except KeyboardInterrupt:
                return True
            return False

        with shutdown_handler_context(ends_waits=ends_waits) as (event, _cause):
            assert [interrupts(), interrupts(), interrupts()] == [False, not ends_a_wait, True]
        assert asked == [True]

    def test_two_signals_inside_one_call_are_two_signals(self) -> None:
        """No handler runs before the call returns. The second signal ends what the call waits for."""
        from elspeth.engine.orchestrator.shutdown import shutdown_handler_context

        held = threading.Lock()
        held.acquire()
        handler_ran: list[bool] = []

        def ends_waits() -> bool:
            handler_ran.append(signal.getsignal(signal.SIGINT) is not first)
            return True

        def send() -> None:
            for _ in range(2):
                time.sleep(0.2)
                os.kill(os.getpid(), signal.SIGINT)

        sender = threading.Thread(target=send)
        with shutdown_handler_context(ends_waits=ends_waits) as (event, _cause):
            first = signal.getsignal(signal.SIGINT)
            sender.start()
            # A call into C that no signal cuts short.
            hashlib.pbkdf2_hmac("sha512", b"", b"", 4_000_000)
            sender.join()
            assert event.wait(60)
        assert handler_ran == [False]

    def test_sigterm_signal_restores_default_sigterm_handler(self) -> None:
        """After first SIGTERM, a second SIGTERM must not re-enter graceful handling."""
        from elspeth.engine.orchestrator.shutdown import shutdown_handler_context

        with shutdown_handler_context() as (event, _cause):
            handler = signal.getsignal(signal.SIGTERM)
            assert callable(handler)
            handler(signal.SIGTERM, None)

            assert event.is_set()
            assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL

    @pytest.mark.parametrize("received", [signal.SIGTERM, signal.SIGINT])
    def test_either_signal_names_the_host_as_the_cause_of_the_stop(self, received: signal.Signals) -> None:
        """Both stop the process and not the run: a host that ends it, and the person at the terminal who pauses it."""
        from elspeth.engine.orchestrator.shutdown import shutdown_handler_context

        with shutdown_handler_context() as (event, named):
            handler = signal.getsignal(received)
            assert callable(handler)
            handler(received, None)

            assert event.is_set()
            assert named() is StopCause.HOST


class TestStopSignalContext:
    """Who names the cause of a stop: the caller for its own signal, the process's signals for themselves."""

    @staticmethod
    def _names_the_user() -> StopCause:
        return StopCause.USER

    @pytest.mark.parametrize("names_a_cause", [True, False])
    def test_a_callers_signal_comes_back_with_the_callers_cause_and_no_handler_is_installed(self, names_a_cause: bool) -> None:
        from elspeth.engine.orchestrator.shutdown import stop_signal_context

        callers = threading.Event()
        cause = self._names_the_user if names_a_cause else None
        handlers = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))

        with stop_signal_context(callers, cause) as (event, named):
            assert (event, named) == (callers, cause)
            assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == handlers

    def test_without_a_callers_signal_the_processs_signals_stop_the_run_and_name_the_cause(self) -> None:
        from elspeth.engine.orchestrator.shutdown import stop_signal_context

        with stop_signal_context(None, None) as (event, named):
            handler = signal.getsignal(signal.SIGTERM)
            assert callable(handler)
            handler(signal.SIGTERM, None)

            assert event.is_set()
            assert named is not None and named() is StopCause.HOST

    def test_a_cause_without_the_callers_signal_is_refused(self) -> None:
        from elspeth.contracts.errors import OrchestrationInvariantError
        from elspeth.engine.orchestrator.shutdown import stop_signal_context

        handlers = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))

        with pytest.raises(OrchestrationInvariantError, match="pass shutdown_event with it"):
            stop_signal_context(None, self._names_the_user)

        assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == handlers


class TestCheckpointInterruptedProgress:
    """Tests for checkpoint_interrupted_progress shutdown-checkpoint behavior."""

    def test_creates_checkpoint_even_with_no_buffered_state(self) -> None:
        """Shutdown always writes a recovery checkpoint; no state → NULL scalars.

        With the token anchor deleted (F2) and blob state retired (F1), a
        shutdown with no in-flight barrier state still produces a resumable
        checkpoint row, and the empty BarrierScalars from the live executors
        (``has_state`` False) persists ``barrier_scalars_json IS NULL``.
        """
        from sqlalchemy import select

        from elspeth.contracts.barrier_scalars import BarrierScalars
        from elspeth.core.checkpoint import CheckpointManager
        from elspeth.core.landscape.schema import checkpoints_table
        from elspeth.engine.orchestrator.checkpointing import CheckpointCoordinator
        from tests.fixtures.factories import make_graph_linear
        from tests.fixtures.landscape import leader_coordination_token, make_recorder_with_run

        setup = make_recorder_with_run(run_id="run-test-123")
        try:
            coordinator = CheckpointCoordinator(
                checkpoint_manager=CheckpointManager(setup.db),
                checkpoint_config=_checkpoint_config(),
            )
            coordinator.set_active_graph(make_graph_linear())

            # Live executors with no latched triggers / no recorded losses
            # compose an empty BarrierScalars.
            processor = _BarrierScalarsProcessor(BarrierScalars(aggregation={}, coalesce={}))

            loop_ctx = _LoopContextSlice(
                processor=processor,
                pending_tokens={"default": []},  # No pending tokens
            )

            # The shutdown checkpoint is leader-fenced (ADR-048 §3): the seat
            # begin_run minted travels in as a parameter, read back (§5).
            coordinator.checkpoint_interrupted_progress(
                loop_ctx,
                coordination_token=leader_coordination_token(setup.factory, "run-test-123"),
            )

            with setup.db.engine.connect() as conn:
                rows = conn.execute(select(checkpoints_table)).fetchall()
            assert len(rows) == 1
            assert rows[0].run_id == "run-test-123"
            assert rows[0].sequence_number == 1
            assert rows[0].barrier_scalars_json is None  # empty scalars → NULL
        finally:
            setup.db.close()

    def test_latched_count_trigger_persists_count_fire_offset(self) -> None:
        """A latched count trigger writes count_fire_offset into the scalars.

        Companion to the NULL case: when the live aggregation executor reports
        a latched count trigger, the shutdown checkpoint row carries the fire
        offset — and ONLY the trigger latches. Counters are NOT in the scalars;
        they derive from audit tables at restore (design D3).
        """
        import json

        from sqlalchemy import select

        from elspeth.contracts.barrier_scalars import AggregationNodeScalars, BarrierScalars
        from elspeth.core.checkpoint import CheckpointManager
        from elspeth.core.landscape.schema import checkpoints_table
        from elspeth.engine.orchestrator.checkpointing import CheckpointCoordinator
        from tests.fixtures.factories import make_graph_linear
        from tests.fixtures.landscape import leader_coordination_token, make_recorder_with_run

        setup = make_recorder_with_run(run_id="run-latched")
        try:
            coordinator = CheckpointCoordinator(
                checkpoint_manager=CheckpointManager(setup.db),
                checkpoint_config=_checkpoint_config(),
            )
            coordinator.set_active_graph(make_graph_linear())

            processor = _BarrierScalarsProcessor(
                BarrierScalars(
                    aggregation={"agg-1": AggregationNodeScalars(count_fire_offset=2.5, condition_fire_offset=None)},
                    coalesce={},
                )
            )

            loop_ctx = _LoopContextSlice(processor=processor, pending_tokens={"default": []})

            coordinator.checkpoint_interrupted_progress(
                loop_ctx,
                coordination_token=leader_coordination_token(setup.factory, "run-latched"),
            )

            with setup.db.engine.connect() as conn:
                rows = conn.execute(select(checkpoints_table)).fetchall()
            assert len(rows) == 1
            assert rows[0].barrier_scalars_json is not None
            persisted = json.loads(rows[0].barrier_scalars_json)
            node_entry = persisted["aggregation"]["agg-1"]
            assert node_entry["count_fire_offset"] == 2.5
            assert node_entry["condition_fire_offset"] is None
            # D3: trigger latches ONLY — no counters in the persisted scalars.
            assert set(node_entry) == {"_version", "count_fire_offset", "condition_fire_offset"}
        finally:
            setup.db.close()

    def test_sink_factory_passes_live_barrier_scalars(self) -> None:
        """The checkpoint-PROGRESS callback hands live executor scalars through.

        The progress callback reads barrier_scalars_source.get_barrier_scalars()
        (single composed accessor, F1 Task 2.4) and passes the BarrierScalars
        verbatim to create_checkpoint — including coalesce lost-branch records.
        Scheduler terminalization is a SEPARATE callback composed in sink_flush
        (elspeth-107a29d02e); this progress callback must NOT terminalize. That
        split is covered by
        test_pending_sink_terminalization_uses_per_token_scheduler_handoff.
        """
        from elspeth.contracts.barrier_scalars import BarrierScalars, CoalescePendingScalars
        from elspeth.contracts.identity import TokenInfo
        from elspeth.engine.orchestrator import Orchestrator
        from elspeth.testing import make_row
        from tests.fixtures.factories import make_graph_linear
        from tests.fixtures.landscape import make_landscape_db

        db = make_landscape_db()
        try:
            orchestrator = Orchestrator(db=db)
            orchestrator._checkpoints._checkpoint_config = _checkpoint_config()
            orchestrator._checkpoints._checkpoint_manager = _checkpoint_manager_mock()
            orchestrator._checkpoints._active_graph = make_graph_linear()
            orchestrator._checkpoints._sequence_number = 0
            from elspeth.contracts.coordination import CoordinationToken

            scalars = BarrierScalars(
                aggregation={},
                coalesce={("merge_1", "row-1"): CoalescePendingScalars(lost_branches={"branch_b": "transform_failed"})},
            )

            processor = _BarrierScalarsProcessor(scalars)

            # The manager is a mock (no seat to read back); the factory captures
            # the token the drain hands it, by value (ADR-048 §3).
            factory = orchestrator._checkpoints.make_checkpoint_after_sink_factory(
                processor,
                coordination_token=CoordinationToken(run_id="run-x", worker_id="test-leader", leader_epoch=1),
            )
            callback = factory("sink_0")

            token = TokenInfo(row_id="row-1", token_id="tok-1", row_data=make_row({"value": 1}))
            callback(token)
            callback.flush()

            orchestrator._checkpoints._checkpoint_manager.create_checkpoint.assert_called_once()
            call_kwargs = orchestrator._checkpoints._checkpoint_manager.create_checkpoint.call_args.kwargs
            assert call_kwargs["draft"].barrier_scalars is scalars
            # Scheduler terminalization is no longer this callback's concern
            # (elspeth-107a29d02e): the progress callback only checkpoints.
            assert processor.terminalized_batches == []
        finally:
            db.close()

    def test_every_written_sink_batch_terminalizes_its_scheduler_handoffs(self) -> None:
        """Every sink-bound token has a durable PENDING_SINK handoff, so every written batch terminalizes.

        ``_route_to_sink`` refuses a sink-bound result without a handoff (QR:
        the drain, barrier completions — coalesce merges included — and the
        fenced source-quarantine ingest all park first), so
        write_pending_to_sinks composes the scheduler-terminalization callback
        for every group with a pending outcome; the caller supplies the
        scheduler_terminalizer. Two tokens of one grouped batch are both closed.
        """
        from elspeth.contracts import PendingOutcome, TokenInfo
        from elspeth.contracts.barrier_scalars import BarrierScalars
        from elspeth.contracts.enums import TerminalOutcome, TerminalPath
        from elspeth.engine.executors.sink import DiversionCounts
        from elspeth.engine.orchestrator import Orchestrator
        from elspeth.engine.orchestrator.types import ExecutionCounters
        from elspeth.testing import make_row
        from tests.fixtures.landscape import make_landscape_db

        db = make_landscape_db()
        try:
            orchestrator = Orchestrator(db=db)
            orchestrator._checkpoints._checkpoint_config = _checkpoint_config(enabled=False)

            sink = _SinkSlice()
            config = SimpleNamespace(sinks={"output": sink}, sink_effect_modes={"output": "write"}, sink_effect_bindings={})

            processor = _BarrierScalarsProcessor(BarrierScalars(aggregation={}, coalesce={}))
            from elspeth.contracts.coordination import CoordinationToken

            on_token_written_factory = orchestrator._checkpoints.make_checkpoint_after_sink_factory(
                processor,
                coordination_token=CoordinationToken(run_id="run-x", worker_id="test-leader", leader_epoch=1),
            )

            first_token = TokenInfo(row_id="row-1", token_id="tok-a", row_data=make_row({"value": 1}))
            second_token = TokenInfo(row_id="row-2", token_id="tok-b", row_data=make_row({"value": 2}))
            pending_tokens = {
                "output": [
                    (
                        first_token,
                        PendingOutcome(outcome=TerminalOutcome.SUCCESS, path=TerminalPath.COALESCED, join_group_id="join-1"),
                    ),
                    (
                        second_token,
                        PendingOutcome(outcome=TerminalOutcome.SUCCESS, path=TerminalPath.COALESCED, join_group_id="join-1"),
                    ),
                ]
            }

            def write_side_effect(*, tokens, on_token_written, **_kwargs):
                for token in tokens:
                    on_token_written(token)
                return None, DiversionCounts()

            with patch("elspeth.engine.executors.sink.SinkExecutor", autospec=True) as sink_executor_cls:
                sink_executor_cls.return_value.write.side_effect = write_side_effect

                orchestrator._sink_flush.write_pending_to_sinks(
                    # No output write is open: the run was not cut.
                    factory=SimpleNamespace(
                        execution=SimpleNamespace(sink_effects=SimpleNamespace(get_open_pipeline_effects=lambda _run_id: ())),
                        data_flow=object(),
                    ),
                    run_id="run-x",
                    config=config,
                    ctx=SimpleNamespace(shutdown_event=None),
                    counters=ExecutionCounters(),
                    pending_tokens=pending_tokens,
                    sink_id_map={"output": "sink-output"},
                    edge_map={},
                    sink_step=1,
                    declared_input_proof={},
                    on_token_written_factory=on_token_written_factory,
                    scheduler_terminalizer=processor,
                )

            assert sorted(token_id for batch in processor.terminalized_batches for token_id in batch) == ["tok-a", "tok-b"]
        finally:
            db.close()

    def test_shutdown_passes_coalesce_lost_branch_scalars_through(self) -> None:
        """Shutdown hands the composed BarrierScalars through verbatim.

        checkpoint_interrupted_progress reads processor.get_barrier_scalars()
        (single composed accessor, F1 Task 2.4) and passes the result
        unconditionally to create_checkpoint — coalesce lost-branch records
        included. (The blob-era completed_keys concept is gone: late-arrival
        detection derives from audit tables at restore, design D3.)
        """
        from elspeth.contracts.barrier_scalars import BarrierScalars, CoalescePendingScalars
        from elspeth.engine.orchestrator import Orchestrator
        from tests.fixtures.factories import make_graph_linear
        from tests.fixtures.landscape import make_landscape_db

        db = make_landscape_db()
        try:
            orchestrator = Orchestrator(db=db)
            orchestrator._checkpoints._checkpoint_config = _checkpoint_config()
            orchestrator._checkpoints._checkpoint_manager = _checkpoint_manager_mock()
            orchestrator._checkpoints._active_graph = make_graph_linear()
            orchestrator._checkpoints._sequence_number = 0
            from elspeth.contracts.coordination import CoordinationToken

            scalars = BarrierScalars(
                aggregation={},
                coalesce={
                    ("merge_1", "row-1"): CoalescePendingScalars(lost_branches={"branch_b": "gate_routed_away"}),
                    ("merge_2", "row-2"): CoalescePendingScalars(lost_branches={"branch_c": "transform_failed"}),
                },
            )

            processor = _BarrierScalarsProcessor(scalars)

            loop_ctx = _LoopContextSlice(processor=processor, pending_tokens={"default": []})

            orchestrator._checkpoints.checkpoint_interrupted_progress(
                loop_ctx,
                coordination_token=CoordinationToken(run_id="run-lost-branches", worker_id="test-leader", leader_epoch=1),
            )

            orchestrator._checkpoints._checkpoint_manager.create_checkpoint.assert_called_once()
            call_kwargs = orchestrator._checkpoints._checkpoint_manager.create_checkpoint.call_args.kwargs
            assert call_kwargs["draft"].barrier_scalars is scalars
            assert set(call_kwargs["draft"].barrier_scalars.coalesce) == {("merge_1", "row-1"), ("merge_2", "row-2")}
        finally:
            db.close()
