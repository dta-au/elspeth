"""A caller that lost its authority over a run is not a user who stopped it.

Both raise the same stop signal. A user's stop may decide a row (it failed as
cancelled) and the run (it ended as interrupted). A lost authority may decide
neither: the leader gives up its seat, the run stays RUNNING, and the worker
that holds the run now finishes the row.

The pipeline has two transforms. The authority is lost while the first one is
in its call, which is where a slow model call would be.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts import Determinism, PipelineRow, RunStatus
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.config import QueueSettings, RetrySettings, SourceSettings, TransformSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.core.dag.wiring import WiredTransform
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import node_states_table, token_outcomes_table, transform_errors_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.clock import MockClock
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig, processor_factory
from elspeth.plugins.infrastructure.results import TransformResult
from tests.e2e.recovery import harness
from tests.e2e.recovery.harness import (
    _DEFAULT_LEASE_SECONDS,
    _SOURCE_ROWS,
    _T0,
    _craft_crashed_lease,
    _CrashedRun,
    _duplicate_terminal_outcome_tokens,
    _InterruptibleSource,
    _PassthroughTransform,
    _run_to_interrupted_checkpoint,
)
from tests.fixtures.base_classes import as_sink, as_source, as_transform
from tests.fixtures.plugins import CollectSink

_PENDING_ROW = {"id": 3, "value": 30}


class _FirstTransform(_PassthroughTransform):
    """The transform whose call is in progress when the authority is lost."""

    name = "passthrough_first"
    determinism = Determinism.DETERMINISTIC

    def __init__(self) -> None:
        super().__init__()
        self.on_success = "second_stage"


class _SecondTransform(_PassthroughTransform):
    name = "passthrough_second"
    determinism = Determinism.DETERMINISTIC

    def __init__(self) -> None:
        super().__init__()
        self.input = "second_stage"


def _two_transform_pipeline(
    rows: list[dict[str, Any]],
    *,
    shutdown_event: threading.Event | None = None,
    interrupt_after: int | None = None,
) -> tuple[PipelineConfig, ExecutionGraph, CollectSink, _InterruptibleSource]:
    """The harness graph with a second transform: source -> queue -> first -> second -> sink."""
    source = _InterruptibleSource(rows, on_success="inbound", shutdown_event=shutdown_event, interrupt_after=interrupt_after)
    first, second = _FirstTransform(), _SecondTransform()
    sink = CollectSink("output")
    sources = {"primary": as_source(source)}
    wired = [
        WiredTransform(
            plugin=as_transform(first),
            settings=TransformSettings(
                name="first_0", plugin=first.name, input="inbound", on_success="second_stage", on_error="discard", options={}
            ),
        ),
        WiredTransform(
            plugin=as_transform(second),
            settings=TransformSettings(
                name="second_0", plugin=second.name, input="second_stage", on_success="output", on_error="discard", options={}
            ),
        ),
    ]
    graph = ExecutionGraph.from_plugin_instances(
        sources=sources,
        source_settings_map={"primary": SourceSettings(plugin=source.name, on_success="inbound", options={})},
        transforms=wired,
        sinks={"output": as_sink(sink)},
        queues={"inbound": QueueSettings(description="crash-resume fan-in")},
    )
    config = PipelineConfig(sources=sources, transforms=[as_transform(first), as_transform(second)], sinks={"output": as_sink(sink)})
    return config, graph, sink, source


@pytest.fixture
def crashed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _CrashedRun:
    """Three rows written, the source read to its end, and a fourth row that a dead worker had claimed."""
    monkeypatch.setattr(harness, "_build_pipeline", _two_transform_pipeline)
    clock = MockClock(start=_T0)
    run = _run_to_interrupted_checkpoint(tmp_path, clock)
    _craft_crashed_lease(run, ingest_sequence=3, lease_owner="crashed-worker-1", lease_seconds=_DEFAULT_LEASE_SECONDS)
    clock.advance(_DEFAULT_LEASE_SECONDS + 60)
    return run


@contextmanager
def _resuming(crashed: _CrashedRun) -> Iterator[tuple[Callable[..., RunStatus], CollectSink]]:
    """One resume of the run on a database handle of its own, as a new process would hold."""
    db = LandscapeDB.from_url(crashed.db.connection_string, create_tables=False)
    try:
        checkpoints = CheckpointManager(db)
        config, graph, sink, _source = _two_transform_pipeline(_SOURCE_ROWS)
        point = RecoveryManager(db, checkpoints).get_resume_point(crashed.run_id, graph)
        assert point is not None
        orchestrator = Orchestrator(db, checkpoint_manager=checkpoints, checkpoint_config=crashed.checkpoint_config, clock=crashed.clock)
        payload_store = FilesystemPayloadStore(crashed.payload_store.base_path)

        def resume(**arguments: Any) -> RunStatus:
            return orchestrator.resume(point, config, graph, payload_store=payload_store, **arguments).status

        yield resume, sink
    finally:
        db.close()


class _LeaseLost(Exception):
    """What a caller raises from its authority check once it no longer owns the run."""


class _Caller:
    """The service that started the run: its stop signal and its authority check."""

    def __init__(self, refusal: Exception | None = None) -> None:
        self.stop = threading.Event()
        self.lease_lost = False
        self.refusal = _LeaseLost() if refusal is None else refusal

    def lose_the_lease(self) -> None:
        """The service notices that its lease is gone, and tells its engine to stop."""
        self.lease_lost = True
        self.stop.set()

    def check_authority(self) -> None:
        if self.lease_lost:
            raise self.refusal


def _in_the_first_transforms_call(
    monkeypatch: pytest.MonkeyPatch,
    action: Callable[[], None],
    *,
    then_raise: BaseException | None = None,
    then_return: TransformResult | None = None,
) -> None:
    """Run ``action`` once inside the first transform's call, as something that happens while a slow call is out."""
    real = _FirstTransform.process
    pending = [action]

    def process(self: _FirstTransform, row: PipelineRow, ctx: Any) -> TransformResult:
        if pending:
            pending.pop()()
            if then_raise is not None:
                raise then_raise
            if then_return is not None:
                return then_return
        return real(self, row, ctx)

    monkeypatch.setattr(_FirstTransform, "process", process)


def _status(crashed: _CrashedRun) -> RunStatus:
    run = RecorderFactory(crashed.db).run_lifecycle.get_run(crashed.run_id)
    assert run is not None
    return run.status


def _pending_token(crashed: _CrashedRun) -> str:
    (token_id,) = [token for token in harness._work_items_by_token(crashed.db, crashed.run_id).values() if token["ingest_sequence"] == 3]
    return str(token_id["token_id"])


def _outcomes(crashed: _CrashedRun, token_id: str) -> list[dict[str, Any]]:
    with crashed.db.engine.connect() as conn:
        return [
            dict(row)
            for row in conn.execute(
                select(token_outcomes_table).where(
                    token_outcomes_table.c.run_id == crashed.run_id, token_outcomes_table.c.token_id == token_id
                )
            ).mappings()
        ]


def _failed_node_states(crashed: _CrashedRun, token_id: str) -> list[dict[str, Any]]:
    with crashed.db.engine.connect() as conn:
        return [
            dict(row)
            for row in conn.execute(
                select(node_states_table).where(
                    node_states_table.c.run_id == crashed.run_id,
                    node_states_table.c.token_id == token_id,
                    node_states_table.c.status == "failed",
                )
            ).mappings()
        ]


def _row_error_reasons(crashed: _CrashedRun, token_id: str) -> list[str]:
    with crashed.db.engine.connect() as conn:
        details = conn.execute(
            select(transform_errors_table.c.error_details_json).where(
                transform_errors_table.c.run_id == crashed.run_id, transform_errors_table.c.token_id == token_id
            )
        ).scalars()
        return [json.loads(detail)["reason"] for detail in details]


def _a_successor_finishes_the_row(crashed: _CrashedRun, token_id: str) -> None:
    crashed.clock.advance(_DEFAULT_LEASE_SECONDS + 60)
    with _resuming(crashed) as (resume, sink):
        assert resume() is RunStatus.COMPLETED
        assert sink.results == [_PENDING_ROW]
    assert _status(crashed) is RunStatus.COMPLETED
    assert [outcome["completed"] for outcome in _outcomes(crashed, token_id)] == [1]
    assert _duplicate_terminal_outcome_tokens(crashed.db, crashed.run_id) == []


def _stopped_result() -> TransformResult:
    """What a model step returns when it sees the stop between two of its own calls."""
    return TransformResult.error({"reason": "shutdown_requested", "error": "stop seen between two calls"}, retryable=False)


@pytest.mark.parametrize("stop_seen", ["before_the_next_transform", "inside_the_call", "returned_as_an_error_result"])
def test_a_lease_lost_during_a_call_decides_neither_the_row_nor_the_run(
    crashed: _CrashedRun, monkeypatch: pytest.MonkeyPatch, stop_seen: str
) -> None:
    caller = _Caller()
    token_id = _pending_token(crashed)
    # A call that waits on a result notices the stop signal itself and gives up from inside.
    gives_up = InterruptedError("stop seen while the call was waiting") if stop_seen == "inside_the_call" else None
    returned = _stopped_result() if stop_seen == "returned_as_an_error_result" else None
    _in_the_first_transforms_call(monkeypatch, caller.lose_the_lease, then_raise=gives_up, then_return=returned)

    with _resuming(crashed) as (resume, sink), pytest.raises(_LeaseLost):
        resume(shutdown_event=caller.stop, check_coordination_latch=caller.check_authority)

    assert sink.results == []
    assert _outcomes(crashed, token_id) == []
    assert _row_error_reasons(crashed, token_id) == []
    assert _status(crashed) is RunStatus.RUNNING
    assert RecorderFactory(crashed.db).run_coordination.seat_holder(run_id=crashed.run_id) is None
    # The attempt in progress did end, and is recorded with what ended it.
    # That decides nothing for the row: the successor makes a new attempt.
    assert [json.loads(state["error_json"]) for state in _failed_node_states(crashed, token_id)] == {
        "before_the_next_transform": [],
        "inside_the_call": [{"exception": "stop seen while the call was waiting", "type": "InterruptedError"}],
        "returned_as_an_error_result": [{"exception": "_LeaseLost", "phase": "transform_execution", "type": "_LeaseLost"}],
    }[stop_seen]

    _a_successor_finishes_the_row(crashed, token_id)


class _LeaseTimedOut(TimeoutError):
    """A caller's refusal of a class that the retry rule counts for a plugin's error."""


class _LeaseStoreGone(ConnectionError):
    """The same, for the other counted class."""


@pytest.mark.parametrize("last_call", ["returns_the_stop", "fails_by_itself"])
@pytest.mark.parametrize("max_attempts", [1, 3])
@pytest.mark.parametrize("refusal", [_LeaseTimedOut, _LeaseStoreGone])
def test_a_lease_lost_in_the_last_attempt_is_no_exhausted_retry(
    crashed: _CrashedRun, monkeypatch: pytest.MonkeyPatch, refusal: type[Exception], max_attempts: int, last_call: str
) -> None:
    """No attempt follows that would ask the caller again, so the row error itself has to wait for the answer."""
    caller = _Caller(refusal("the lease could not be renewed"))
    token_id = _pending_token(crashed)
    monkeypatch.setattr(
        processor_factory,
        "RetrySettings",
        lambda: RetrySettings(max_attempts=max_attempts, initial_delay_seconds=0.01, max_delay_seconds=0.1),
    )
    calls: list[int] = []

    def process(self: _FirstTransform, row: PipelineRow, ctx: Any) -> TransformResult:
        calls.append(len(calls) + 1)
        if calls[-1] < max_attempts:
            raise ConnectionError("the provider hung up")
        caller.lose_the_lease()
        if last_call == "fails_by_itself":
            raise ConnectionError("the provider hung up")
        return _stopped_result()

    with monkeypatch.context() as patched:
        patched.setattr(_FirstTransform, "process", process)
        with _resuming(crashed) as (resume, sink), pytest.raises(refusal) as raised:
            resume(shutdown_event=caller.stop, check_coordination_latch=caller.check_authority)

    assert raised.value is caller.refusal
    assert len(calls) == max_attempts
    assert sink.results == []
    assert _outcomes(crashed, token_id) == []
    assert _row_error_reasons(crashed, token_id) == []
    assert _status(crashed) is RunStatus.RUNNING

    _a_successor_finishes_the_row(crashed, token_id)


def test_no_number_of_lost_leases_uses_up_a_rows_attempts(crashed: _CrashedRun, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every restart of the service costs the row one attempt. None of them counts towards the retry limit of three."""
    token_id = _pending_token(crashed)
    interruptions = 4
    for _ in range(interruptions):
        caller = _Caller(_LeaseTimedOut("the service is stopping"))
        with monkeypatch.context() as patched:
            _in_the_first_transforms_call(patched, caller.lose_the_lease, then_return=_stopped_result())
            with _resuming(crashed) as (resume, sink), pytest.raises(_LeaseTimedOut):
                resume(shutdown_event=caller.stop, check_coordination_latch=caller.check_authority)
        assert sink.results == []
        assert _status(crashed) is RunStatus.RUNNING

    assert len(_failed_node_states(crashed, token_id)) == interruptions
    assert _row_error_reasons(crashed, token_id) == []
    _a_successor_finishes_the_row(crashed, token_id)


def test_a_lease_lost_during_a_fresh_run_decides_nothing_either(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The run that starts here reaches the transform on another way than a resumed one."""
    caller = _Caller()
    _in_the_first_transforms_call(monkeypatch, caller.lose_the_lease, then_return=_stopped_result())
    config, graph, sink, _source = _two_transform_pipeline(_SOURCE_ROWS[:1])
    with LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}") as db:
        orchestrator = Orchestrator(db, clock=MockClock(start=_T0))
        with pytest.raises(_LeaseLost):
            orchestrator.run(
                config,
                graph=graph,
                payload_store=FilesystemPayloadStore(tmp_path / "payloads"),
                shutdown_event=caller.stop,
                check_coordination_latch=caller.check_authority,
            )
        (run,) = RecorderFactory(db).run_lifecycle.list_runs()
        with db.engine.connect() as conn:
            decided = [conn.execute(select(table)).all() for table in (token_outcomes_table, transform_errors_table)]

    assert run.status is RunStatus.RUNNING
    assert decided == [[], []]
    assert sink.results == []


def test_a_users_stop_during_a_call_still_cancels_the_row(crashed: _CrashedRun, monkeypatch: pytest.MonkeyPatch) -> None:
    """The control: with the authority intact, the same stop is a user's stop and decides the row as it always did."""
    caller = _Caller()
    token_id = _pending_token(crashed)
    _in_the_first_transforms_call(monkeypatch, caller.stop.set)

    with _resuming(crashed) as (resume, sink):
        resume(shutdown_event=caller.stop, check_coordination_latch=caller.check_authority)

    assert sink.results == []
    assert _status(crashed) is not RunStatus.RUNNING
    assert [outcome["completed"] for outcome in _outcomes(crashed, token_id)] == [1]
    assert _row_error_reasons(crashed, token_id) == ["cancelled_after_partial_work"]


def test_a_users_stop_returned_as_an_error_result_is_still_this_rows_error(crashed: _CrashedRun, monkeypatch: pytest.MonkeyPatch) -> None:
    """The control for the error result: with the authority intact it is recorded as it always was."""
    caller = _Caller()
    token_id = _pending_token(crashed)
    _in_the_first_transforms_call(monkeypatch, caller.stop.set, then_return=_stopped_result())

    with _resuming(crashed) as (resume, _sink):
        resume(shutdown_event=caller.stop, check_coordination_latch=caller.check_authority)

    assert _row_error_reasons(crashed, token_id) == ["shutdown_requested"]
    assert [outcome["completed"] for outcome in _outcomes(crashed, token_id)] == [1]
