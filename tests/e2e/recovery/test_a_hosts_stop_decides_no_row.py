"""A host that stops is not a user who stopped the run.

Both set the same stop signal. A user's stop decides the row it finds in the
middle of its work: the row fails as cancelled. A host's stop decides no row.
The run ends in order with its finished rows written, the row in work goes
back undecided, and whoever continues the run finishes it.

The pipeline has three transforms in one stretch. The host stops while the
second of four rows is in that stretch.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts import Determinism, PipelineRow, RunStatus
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.coordination import StopCause
from elspeth.contracts.errors import GracefulShutdownError, OrchestrationInvariantError, PluginContractViolation
from elspeth.contracts.run_result import RunResult
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.config import CheckpointSettings, RetrySettings
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import node_states_table, token_outcomes_table, transform_errors_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig, processor_factory
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.sources.json_source import JSONSource
from tests.e2e.recovery.harness import _duplicate_terminal_outcome_tokens, _rows_and_tokens_at, _work_items_by_token
from tests.fixtures.base_classes import _TestSchema, as_sink, as_source, as_transform
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink

_ROW_IDS = [0, 1, 2, 3]
_ROW_IN_WORK = 1

Hook = Callable[[], TransformResult | None]


class _Host:
    """The process that runs the run: its stop signal, and the cause it names for a stop."""

    def __init__(self) -> None:
        self.signal = threading.Event()
        self.asked = 0
        self._cause = StopCause.USER

    def stops(self) -> None:
        """The host is going down. It settles the cause before it sets the signal."""
        self._cause = StopCause.HOST
        self.signal.set()

    def its_user_stops_the_run(self) -> None:
        self.signal.set()

    def cause(self) -> StopCause:
        # The engine may ask only with the stop in hand.
        assert self.signal.is_set()
        self.asked += 1
        return self._cause


class _Step(BaseTransform):
    """One node of the stretch. It records the rows it was called for, and runs a hook once for one row."""

    name = "step_of_the_stretch"
    determinism = Determinism.DETERMINISTIC
    input_schema = _TestSchema
    output_schema = _TestSchema

    def __init__(self, calls: list[int], hook: tuple[int, Hook] | None) -> None:
        super().__init__({"schema": {"mode": "observed"}})
        self._calls = calls
        self._hook = hook

    def process(self, row: PipelineRow, ctx: Any) -> TransformResult:
        self._calls.append(row["id"])
        if self._hook is not None and self._hook[0] == row["id"]:
            hook, self._hook = self._hook[1], None
            returned = hook()
            if returned is not None:
                return returned
        return TransformResult.success(row, success_reason={"action": "pass"})


class _First(_Step):
    name = "first_of_the_stretch"
    determinism = Determinism.DETERMINISTIC


class _Second(_Step):
    name = "second_of_the_stretch"
    determinism = Determinism.DETERMINISTIC


class _Third(_Step):
    name = "third_of_the_stretch"
    determinism = Determinism.DETERMINISTIC


def _stopped_result() -> TransformResult:
    """What a model step returns when it sees the stop while its call is out."""
    return TransformResult.error({"reason": "shutdown_requested", "error": "stop seen while the call was out"}, retryable=False)


def _own_error_result() -> TransformResult:
    """What a step returns for an error of the row itself. It does not name the stop."""
    return TransformResult.error({"reason": "api_error", "error": "the provider refused the call"}, retryable=False)


@dataclass(frozen=True)
class _Place:
    """Where in the stretch the stop is seen, and what the engine recorded there for a user's stop."""

    node: str
    # Made anew for every call: the engine stamps what a call raises and records what it returns.
    then_raise: Callable[[], BaseException] | None = None
    then_return: Callable[[], TransformResult] | None = None
    max_attempts: int = 3
    users_stop_records: str = "cancelled_after_partial_work"


_PLACES = {
    # A call that waits for its answer notices the stop itself and gives up.
    "inside_the_second_nodes_call": _Place("second", then_raise=lambda: InterruptedError("stop seen while the call was waiting")),
    # The model step returns the stop as its result.
    "returned_by_the_second_node": _Place("second", then_return=_stopped_result, users_stop_records="shutdown_requested"),
    # The call failed in a way that is tried again, and the stop is seen in the wait before the next attempt.
    "in_the_wait_before_the_next_attempt": _Place("second", then_raise=lambda: ConnectionError("the provider hung up")),
    # The second node finished; the third is not started.
    "before_the_third_node": _Place("second"),
    # Nothing of the stretch had finished: the first node's call returns the stop.
    "returned_by_the_first_node": _Place("first", then_return=_stopped_result, users_stop_records="shutdown_requested"),
    # The row's own error arrives with the stop in hand, and no attempt is left.
    "with_the_last_attempts_own_error": _Place(
        "second", then_raise=lambda: ConnectionError("the provider hung up"), max_attempts=1, users_stop_records="retry_exhausted"
    ),
    "with_the_rows_own_contract_violation": _Place(
        "second", then_raise=lambda: PluginContractViolation("the plugin broke its contract"), users_stop_records="contract_violation"
    ),
    # The step returns an error of the row that does not name the stop. With the stop in hand it can still be the stop's doing.
    "with_the_rows_own_error_result": _Place("second", then_return=_own_error_result, users_stop_records="api_error"),
}


@dataclass
class _Run:
    """One run's store, input and output, shared by every process that works on it."""

    tmp_path: Path
    db: LandscapeDB
    checkpoints: CheckpointManager
    payload_store: FilesystemPayloadStore
    sink: CollectSink = field(default_factory=lambda: CollectSink("output"))
    calls: dict[str, list[int]] = field(default_factory=lambda: {"first": [], "second": [], "third": []})
    run_id: str | None = None

    def _pipeline(self, hooks: dict[str, tuple[int, Hook]]) -> PipelineConfig:
        source = JSONSource(
            {
                "path": str(self.tmp_path / "rows.jsonl"),
                "schema": {"mode": "observed"},
                "on_validation_failure": "discard",
                "snapshot_for_resume": True,
            }
        )
        steps = [
            step(self.calls[node], hooks[node] if node in hooks else None)
            for node, step in (("first", _First), ("second", _Second), ("third", _Third))
        ]
        return PipelineConfig(
            sources={"primary": as_source(source)},
            transforms=[as_transform(step) for step in steps],
            sinks={"output": as_sink(self.sink)},
        )

    def _orchestrator(self) -> Orchestrator:
        return Orchestrator(
            db=self.db,
            checkpoint_manager=self.checkpoints,
            checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
        )

    def work(self, hooks: dict[str, tuple[int, Hook]], **arguments: Any) -> RunResult | GracefulShutdownError:
        """Start the run, or continue it when it was started before; what a stop raises is returned."""
        config = self._pipeline(hooks)
        graph = build_production_graph(config)
        try:
            if self.run_id is None:
                try:
                    return self._orchestrator().run(config, graph=graph, payload_store=self.payload_store, **arguments)
                finally:
                    (run,) = RecorderFactory(self.db).run_lifecycle.list_runs()
                    self.run_id = run.run_id
            recovery = RecoveryManager(self.db, self.checkpoints)
            check = recovery.can_resume(self.run_id, graph)
            assert check.can_resume, check.reason
            return self._orchestrator().resume(
                resume_point=recovery.get_resume_point(self.run_id, graph),
                config=config,
                graph=graph,
                payload_store=self.payload_store,
                **arguments,
            )
        except GracefulShutdownError as stopped:
            return stopped

    def status(self) -> RunStatus:
        assert self.run_id is not None
        run = RecorderFactory(self.db).run_lifecycle.get_run(self.run_id)
        assert run is not None
        return run.status

    def written(self) -> list[int]:
        return [row["id"] for row in self.sink.results]

    def token_of_row(self, row_id: int) -> str:
        assert self.run_id is not None
        _rows, (token_id,) = _rows_and_tokens_at(self.db, self.run_id, row_id)
        return token_id

    def work_item_status(self, token_id: str) -> str:
        assert self.run_id is not None
        return str(_work_items_by_token(self.db, self.run_id)[token_id]["status"])

    def completed_outcomes(self) -> dict[str, int]:
        with self.db.engine.connect() as conn:
            tokens = conn.execute(
                select(token_outcomes_table.c.token_id).where(
                    token_outcomes_table.c.run_id == self.run_id, token_outcomes_table.c.completed == 1
                )
            ).scalars()
            counts: dict[str, int] = {}
            for token in tokens:
                counts[token] = counts.get(token, 0) + 1
            return counts

    def row_error_reasons(self) -> list[str]:
        with self.db.engine.connect() as conn:
            details = conn.execute(
                select(transform_errors_table.c.error_details_json).where(transform_errors_table.c.run_id == self.run_id)
            ).scalars()
            return [json.loads(detail)["reason"] for detail in details]

    def nodes_with_a_state(self, token_id: str) -> set[str]:
        """The nodes that hold a state of this token, whatever its status."""
        with self.db.engine.connect() as conn:
            nodes = conn.execute(
                select(node_states_table.c.node_id).where(
                    node_states_table.c.run_id == self.run_id, node_states_table.c.token_id == token_id
                )
            ).scalars()
            return set(nodes)


@pytest.fixture
def run(tmp_path: Path) -> _Run:
    (tmp_path / "rows.jsonl").write_text("".join(json.dumps({"id": row_id}) + "\n" for row_id in _ROW_IDS))
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    return _Run(tmp_path=tmp_path, db=db, checkpoints=CheckpointManager(db), payload_store=FilesystemPayloadStore(tmp_path / "payloads"))


def _retrying(monkeypatch: pytest.MonkeyPatch, place: _Place) -> None:
    monkeypatch.setattr(
        processor_factory,
        "RetrySettings",
        lambda: RetrySettings(max_attempts=place.max_attempts, initial_delay_seconds=0.01, max_delay_seconds=0.1),
    )


def _stop_at(place: _Place, stop: Callable[[], None]) -> dict[str, tuple[int, Hook]]:
    """Set the stop inside the place's node while the row in work is there, then end the call as the place says."""

    def hook() -> TransformResult | None:
        stop()
        if place.then_raise is not None:
            raise place.then_raise()
        return None if place.then_return is None else place.then_return()

    return {place.node: (_ROW_IN_WORK, hook)}


def _started_and_stopped_with_no_row_in_work(run: _Run) -> None:
    """An earlier process started the run and was stopped between two rows, so that the next one resumes it."""
    earlier = threading.Event()

    def after_the_first_row() -> None:
        earlier.set()

    stopped = run.work({"third": (0, after_the_first_row)}, shutdown_event=earlier)
    assert isinstance(stopped, GracefulShutdownError)
    assert run.written() == [0]
    assert run.status() is RunStatus.INTERRUPTED


@pytest.mark.parametrize("place_name", sorted(_PLACES))
@pytest.mark.parametrize("the_run_is", ["fresh", "resumed"])
def test_a_hosts_stop_hands_the_row_in_work_back_and_the_next_process_finishes_it(
    run: _Run, monkeypatch: pytest.MonkeyPatch, place_name: str, the_run_is: str
) -> None:
    place = _PLACES[place_name]
    _retrying(monkeypatch, place)
    host = _Host()
    if the_run_is == "resumed":
        _started_and_stopped_with_no_row_in_work(run)

    stopped = run.work(_stop_at(place, host.stops), shutdown_event=host.signal, stop_cause=host.cause)

    # The run ended in order: its finished row is written, and it can be resumed.
    assert isinstance(stopped, GracefulShutdownError)
    assert run.status() is RunStatus.INTERRUPTED
    assert run.written() == [0]
    # Nothing is decided for the row in work. The run counts it as taken from
    # the source, as neither succeeded nor failed.
    token_id = run.token_of_row(_ROW_IN_WORK)
    assert run.completed_outcomes() == {run.token_of_row(0): 1}
    assert run.row_error_reasons() == []
    assert run.work_item_status(token_id) == "failed"
    # A node that the row never entered holds no record of it.
    entered = run.nodes_with_a_state(token_id)
    assert [node for node in entered if "first_of_the_stretch" in node]
    assert [node for node in entered if "third_of_the_stretch" in node] == []
    if place.node == "first":
        assert [node for node in entered if "second_of_the_stretch" in node] == []
    assert host.asked > 0
    assert (stopped.rows_processed, stopped.rows_succeeded, stopped.rows_failed, stopped.rows_routed_failure) == (
        (2, 1, 0, 0) if the_run_is == "fresh" else (1, 0, 0, 0)
    )

    # The next process continues the run and finishes every row once.
    finished = run.work({})

    assert isinstance(finished, RunResult)
    assert finished.status is RunStatus.COMPLETED
    assert run.status() is RunStatus.COMPLETED
    assert sorted(run.written()) == _ROW_IDS
    assert run.row_error_reasons() == []
    assert (finished.rows_failed, finished.rows_routed_failure) == (0, 0)
    assert sorted(run.completed_outcomes().values()) == [1, 1, 1, 1]
    assert run.run_id is not None
    assert _duplicate_terminal_outcome_tokens(run.db, run.run_id) == []
    # Only the row that was in work is called again, and only in the stretch it was in.
    for node, calls in run.calls.items():
        assert sorted(row_id for row_id in calls if row_id != _ROW_IN_WORK) == [0, 2, 3], node
    assert run.calls["third"].count(_ROW_IN_WORK) == 1


@pytest.mark.parametrize("place_name", sorted(_PLACES))
@pytest.mark.parametrize("the_caller", ["names_no_cause", "names_its_user"])
def test_a_users_stop_at_the_same_place_still_decides_the_row(
    run: _Run, monkeypatch: pytest.MonkeyPatch, place_name: str, the_caller: str
) -> None:
    """The control: the same stop from the run's user fails the row as it always did."""
    place = _PLACES[place_name]
    _retrying(monkeypatch, place)
    host = _Host()
    cause = {"stop_cause": host.cause} if the_caller == "names_its_user" else {}

    stopped = run.work(_stop_at(place, host.its_user_stops_the_run), shutdown_event=host.signal, **cause)

    assert isinstance(stopped, GracefulShutdownError)
    assert run.status() is RunStatus.INTERRUPTED
    assert run.row_error_reasons() == [place.users_stop_records]
    assert run.completed_outcomes() == {run.token_of_row(0): 1, run.token_of_row(_ROW_IN_WORK): 1}
    assert run.written() == [0]
    assert host.asked == 0 or the_caller == "names_its_user"


def _names_the_host() -> StopCause:
    return StopCause.HOST


@pytest.mark.parametrize("the_run_is", ["fresh", "resumed"])
def test_a_cause_without_the_callers_own_stop_signal_is_refused_before_anything_is_done(run: _Run, the_run_is: str) -> None:
    """Without a signal of the caller's the process's signals stop the run, and they name their cause themselves."""
    if the_run_is == "resumed":
        _started_and_stopped_with_no_row_in_work(run)
        with pytest.raises(OrchestrationInvariantError, match="pass shutdown_event with it"):
            run.work({}, stop_cause=_names_the_host)
        assert run.status() is RunStatus.INTERRUPTED
        return

    config = run._pipeline({})
    with pytest.raises(OrchestrationInvariantError, match="pass shutdown_event with it"):
        run._orchestrator().run(config, graph=build_production_graph(config), payload_store=run.payload_store, stop_cause=_names_the_host)
    assert RecorderFactory(run.db).run_lifecycle.list_runs() == []


class _AuthorityLost(Exception):
    """What a caller raises from its authority check once the run is no longer its own."""


@pytest.mark.parametrize(
    "place_name",
    [
        "inside_the_second_nodes_call",
        "returned_by_the_second_node",
        "with_the_last_attempts_own_error",
        "with_the_rows_own_contract_violation",
        "with_the_rows_own_error_result",
    ],
)
def test_a_caller_without_authority_is_refused_before_its_cause_counts(run: _Run, monkeypatch: pytest.MonkeyPatch, place_name: str) -> None:
    """A host that lost the run as well may not end it in order: the run stays with whoever holds it now."""
    place = _PLACES[place_name]
    _retrying(monkeypatch, place)
    host = _Host()
    refusal = _AuthorityLost()

    def check_authority() -> None:
        if host.signal.is_set():
            raise refusal

    with pytest.raises(_AuthorityLost) as raised:
        run.work(_stop_at(place, host.stops), shutdown_event=host.signal, stop_cause=host.cause, check_coordination_latch=check_authority)

    assert raised.value is refusal
    assert host.asked == 0
    assert run.status() is RunStatus.RUNNING
    assert run.row_error_reasons() == []
    # Not even the finished row is written: that is for whoever holds the run now.
    assert run.written() == []
    assert run.completed_outcomes() == {}
