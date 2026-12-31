"""Shared crashed-run harness for the e2e recovery suites.

Extracted VERBATIM from ``tests/e2e/recovery/test_concurrent_resume.py`` (the
crashed-mid-claim construction, the checkpoint-coupled resume seams, and the
durable-surface snapshot helpers) so the slice-2 coordination suites
(``test_suspended_winner_fences.py``, ``test_run_coordination_uniformity.py``)
reuse exactly the same production-writer state builders. Zero behavior
changes in the move; ``test_concurrent_resume.py`` imports everything back.

Construction note (kept honest, same technique as
test_eof_resume_proof.py): the crashed-mid-claim state cannot be reached
by a graceful shutdown — the engine finishes an operation already started and
hands back, undecided, a claim that has started none. So each test first runs the REAL pipeline (real
Orchestrator, real checkpoint writer, real scheduler journal) to an interrupted-but-
checkpointed state, then crafts the kill instant through the production
Tier-1 writers themselves: ``RecorderFactory.data_flow.create_row_with_token`` /
``create_token`` for the row the dead worker was carrying, and
``TokenSchedulerRepository.enqueue_ready`` + ``claim_ready`` for its LEASED
journal row — the exact rows the engine writes before a hard kill. Two
columns are flipped to the engine's own crash-classification values
(``run_sources.lifecycle_state='exhausted'`` — the completed-iteration value —
and ``runs.status=FAILED``). The resume side is then driven exclusively
through the public production path with an injected deterministic MockClock
(no sleeps, no monkeypatching of code under test).

The deterministic repository fixtures enter resume through today's
checkpoint-layer surface: ``RecoveryManager.get_resume_point`` and the Orchestrator's
``checkpoint_manager``/``checkpoint_config`` kwargs. That dependency is
confined to the construction/entry seams: :func:`_run_to_interrupted_checkpoint`,
:class:`_CrashedRun` (``resume_orchestrator``), :func:`_recovery_manager` /
:func:`_resume_point`, and :func:`_resume` (the fresh-database public-resume
path). When the checkpoint constructors/signatures change or disappear, the
edits land in those seams only; the assertions in the test files survive.

EPOCH-21 SEAT ASSUMPTION (slice 2, ADR-030 — pinned here per the test
campaign spec): ``begin_run`` now mints the ``run_coordination`` leader seat
at epoch 1 for the real run this harness drives, and the graceful/FAILED
teardown ceremonies RELEASE the seat — so the crafted crashed image presents
a VACANT seat at epoch 1, which ``acquire_run_leadership`` admits directly.
Even if a future ceremony change left the seat HELD, every consuming resume
test calls ``clock.advance(360)`` before resuming, which exceeds the 80 s
default liveness window — the takeover CAS admits vacant-OR-expired, so the
assumption is safe in both worlds.
"""

from __future__ import annotations

import inspect
import multiprocessing
import os
import signal
import threading
import traceback
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from multiprocessing.connection import Connection
from multiprocessing.connection import wait as wait_for_connection
from multiprocessing.process import BaseProcess
from pathlib import Path
from types import FunctionType
from typing import Any, ClassVar, NewType, Self

import pytest
from sqlalchemy import func, select, update

from elspeth.contracts import Determinism, NodeType, PipelineRow, PluginSchema, RunStatus
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken
from elspeth.contracts.errors import GracefulShutdownError
from elspeth.contracts.payload_identity import PayloadBinding
from elspeth.contracts.results import SourceRow
from elspeth.contracts.scheduler import SchedulerEventType
from elspeth.contracts.schema_contract import FieldContract, SchemaContract
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.config import CheckpointSettings, QueueSettings, SourceSettings, TransformSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.core.dag.wiring import WiredTransform
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.database import begin_write
from elspeth.core.landscape.database_clock import read_landscape_transaction_time
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
    checkpoints_table,
    node_states_table,
    rows_table,
    run_coordination_events_table,
    run_coordination_table,
    run_sources_table,
    run_workers_table,
    runs_table,
    scheduler_events_table,
    token_outcomes_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.member import member_payload_store
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.clock import MockClock
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.results import TransformResult
from tests.fixtures.base_classes import _TestSourceBase, as_sink, as_source, as_transform
from tests.fixtures.landscape import expire_leader_seat, expire_lease, leader_token_for, member_token_for
from tests.fixtures.plugins import CollectSink
from tests.helpers.process_diagnostics import ProcessDiagnostics, trace_child_process

# Deterministic epoch for the injected MockClock (UTC datetimes derive from it).
_T0 = 1_750_000_000.0

# The production default lease (processor.py scheduler_lease_seconds=300) —
# leases crafted at this value mirror what a real dead worker leaves behind.
_DEFAULT_LEASE_SECONDS = 300

_SOURCE_ROWS = [{"id": i, "value": i * 10} for i in range(3)]

_PROCESS_CLEANUP_JOIN_SECONDS = 2.0
_PROCESS_SEAM_MAX_BLOCK_SECONDS = 120.0

ProcessSeam = NewType("ProcessSeam", str)


@dataclass(frozen=True)
class ProcessSeamReady:
    """Child-owned database connection has reached the named crash seam."""

    pid: int
    seam: str
    database_dialect: str


@dataclass(frozen=True)
class ProcessSeamFailure:
    """Bounded child failure reported before readiness."""

    exception_type: str
    message: str
    traceback_text: str


@dataclass(frozen=True)
class ProcessExitStatus:
    """Observed terminal status for a spawned state-engine child."""

    exitcode: int
    was_killed: bool


def _database_process_target(
    database_url: str,
    seam: ProcessSeam,
    action: Callable[..., None],
    action_args: tuple[object, ...],
    ready_writer: Connection,
    release_reader: Connection,
    diagnostic_path: str,
) -> None:
    with trace_child_process(diagnostic_path) as phase:
        _run_database_process_target(database_url, seam, action, action_args, ready_writer, release_reader, phase)


def _run_database_process_target(
    database_url: str,
    seam: ProcessSeam,
    action: Callable[..., None],
    action_args: tuple[object, ...],
    ready_writer: Connection,
    release_reader: Connection,
    phase: Callable[[str], None],
) -> None:
    """Spawn target: open a fresh DB, cross one action, then block at a seam."""
    database: LandscapeDB | None = None
    try:
        phase("opening landscape")
        database = LandscapeDB.from_url(database_url, create_tables=False)
        phase("running action")
        action(database, *action_args)
        phase("seam reached; waiting for release")
        ready_writer.send(
            ProcessSeamReady(
                pid=os.getpid(),
                seam=str(seam),
                database_dialect=database.engine.dialect.name,
            )
        )
        if not release_reader.poll(_PROCESS_SEAM_MAX_BLOCK_SECONDS):
            raise TimeoutError(f"child remained blocked at process seam {seam!s} beyond its harness bound")
        release_reader.recv_bytes()
    except BaseException as exc:
        with suppress(BrokenPipeError, EOFError, OSError):
            ready_writer.send(
                ProcessSeamFailure(
                    exception_type=type(exc).__name__,
                    message=str(exc),
                    traceback_text=traceback.format_exc(),
                )
            )
        raise
    finally:
        if database is not None:
            phase("closing landscape")
            database.close()
        ready_writer.close()
        release_reader.close()


def _pausable_database_process_target(
    database_url: str,
    seam: ProcessSeam,
    action: Callable[..., None],
    action_args: tuple[object, ...],
    ready_writer: Connection,
    release_reader: Connection,
    diagnostic_path: str,
) -> None:
    with trace_child_process(diagnostic_path) as phase:
        _run_pausable_database_process_target(database_url, seam, action, action_args, ready_writer, release_reader, phase)


def _run_pausable_database_process_target(
    database_url: str,
    seam: ProcessSeam,
    action: Callable[..., None],
    action_args: tuple[object, ...],
    ready_writer: Connection,
    release_reader: Connection,
    phase: Callable[[str], None],
) -> None:
    """Spawn target whose action pauses at its own exact in-operation seam."""
    database: LandscapeDB | None = None
    paused = False

    def pause() -> None:
        nonlocal paused
        if paused:
            raise RuntimeError(f"child reached process seam {seam!s} more than once")
        paused = True
        phase("seam reached; waiting for release")
        ready_writer.send(
            ProcessSeamReady(
                pid=os.getpid(),
                seam=str(seam),
                database_dialect=database.engine.dialect.name if database is not None else "unopened",
            )
        )
        if not release_reader.poll(_PROCESS_SEAM_MAX_BLOCK_SECONDS):
            raise TimeoutError(f"child remained blocked at process seam {seam!s} beyond its harness bound")
        release_reader.recv_bytes()

    try:
        phase("opening landscape")
        database = LandscapeDB.from_url(database_url, create_tables=False)
        phase("running action")
        action(database, pause, *action_args)
        phase("action completed")
        if not paused:
            raise RuntimeError(f"child action returned without reaching process seam {seam!s}")
    except BaseException as exc:
        if not paused:
            with suppress(BrokenPipeError, EOFError, OSError):
                ready_writer.send(
                    ProcessSeamFailure(
                        exception_type=type(exc).__name__,
                        message=str(exc),
                        traceback_text=traceback.format_exc(),
                    )
                )
        raise
    finally:
        if database is not None:
            phase("closing landscape")
            database.close()
        ready_writer.close()
        release_reader.close()


class SpawnedProcessAtSeam:
    """Bounded readiness, SIGKILL, exit, and cleanup oracle for one child."""

    def __init__(
        self,
        *,
        process: BaseProcess,
        ready_reader: Connection,
        release_writer: Connection,
        seam: ProcessSeam,
        diagnostics: ProcessDiagnostics,
    ) -> None:
        self._process = process
        self._ready_reader = ready_reader
        self._release_writer = release_writer
        self._seam = seam
        self._diagnostics = diagnostics
        self._ready: ProcessSeamReady | None = None
        self._released = False
        self._closed = False

    @property
    def pid(self) -> int:
        pid = self._process.pid
        if pid is None:
            raise RuntimeError("state-engine child has not started")
        return pid

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def is_alive(self) -> bool:
        return False if self._closed else self._process.is_alive()

    def diagnostic_snapshot(self) -> str:
        """Capture the child's current phase and stack before caller cleanup."""
        if self._closed:
            raise RuntimeError("state-engine child handle is closed")
        return self._diagnostics.snapshot(self._process)

    def wait_until_ready(self, *, timeout: float) -> ProcessSeamReady:
        """Wait for the exact named seam or fail on timeout/early child exit."""
        if timeout <= 0:
            raise ValueError("readiness timeout must be positive")
        if self._ready is not None:
            return self._ready

        available = wait_for_connection([self._ready_reader, self._process.sentinel], timeout=timeout)
        if self._ready_reader in available:
            try:
                message = self._ready_reader.recv()
            except EOFError as exc:
                self.close()
                raise AssertionError(f"child exited before reaching process seam {self._seam!s}") from exc
            if isinstance(message, ProcessSeamFailure):
                self.close()
                raise AssertionError(
                    f"child failed before process seam {self._seam!s}: "
                    f"{message.exception_type}: {message.message}\n{message.traceback_text}"
                )
            if not isinstance(message, ProcessSeamReady):
                self.close()
                raise AssertionError(f"child sent invalid readiness message at process seam {self._seam!s}")
            if message.seam != self._seam:
                self.close()
                raise AssertionError(f"child reached process seam {message.seam!r}, expected {str(self._seam)!r}")
            self._ready = message
            return message

        if self._process.sentinel in available:
            self._process.join(timeout=0)
            exitcode = self._process.exitcode
            self.close()
            raise AssertionError(f"child exited with code {exitcode} before reaching process seam {self._seam!s}")

        evidence = self._diagnostics.snapshot(self._process)
        readiness_failure = AssertionError(f"child did not reach process seam {self._seam!s} within {timeout:.3f}s\n{evidence}")
        try:
            self.close()
        except AssertionError as cleanup_failure:
            # A child that outlives the cleanup ladder must not replace the
            # readiness evidence captured above: that snapshot is the only
            # record of where the child was when the wait expired.
            readiness_failure.add_note(str(cleanup_failure))
        raise readiness_failure

    def kill(self) -> None:
        """Abruptly terminate the child (SIGKILL on POSIX)."""
        if self._closed:
            raise RuntimeError("state-engine child handle is closed")
        if self._process.is_alive():
            self._process.kill()

    def release(self) -> None:
        """Cooperatively release a ready child from its named seam."""
        if self._closed:
            raise RuntimeError("state-engine child handle is closed")
        if self._released:
            return
        if not self._process.is_alive():
            raise RuntimeError("state-engine child exited before its process seam was released")
        self._release_writer.send_bytes(b"release")
        self._released = True

    def wait_for_exit(self, *, timeout: float) -> ProcessExitStatus:
        """Observe a bounded child exit and classify a Process.kill outcome."""
        if timeout <= 0:
            raise ValueError("exit timeout must be positive")
        self._process.join(timeout=timeout)
        if self._process.is_alive():
            evidence = self._diagnostics.snapshot(self._process)
            self.close()
            raise AssertionError(f"child did not exit from process seam {self._seam!s} within {timeout:.3f}s\n{evidence}")
        exitcode = self._process.exitcode
        if exitcode is None:
            raise AssertionError("child exit code remained unavailable after bounded join")
        was_killed = exitcode == -signal.SIGKILL if os.name == "posix" else exitcode != 0
        return ProcessExitStatus(exitcode=exitcode, was_killed=was_killed)

    def close(self) -> None:
        """Release or force-stop the child through a strictly bounded ladder."""
        if self._closed:
            return
        if self._process.is_alive() and not self._released:
            with suppress(BrokenPipeError, EOFError, OSError):
                self.release()
        self._process.join(timeout=_PROCESS_CLEANUP_JOIN_SECONDS)
        if self._process.is_alive():
            self._process.terminate()
            self._process.join(timeout=_PROCESS_CLEANUP_JOIN_SECONDS)
        if self._process.is_alive():
            self._process.kill()
            self._process.join(timeout=_PROCESS_CLEANUP_JOIN_SECONDS)
        if self._process.is_alive():
            try:
                evidence = self._diagnostics.snapshot(self._process)
            except OSError as snapshot_failure:
                # Evidence is best effort: it must never displace the failure.
                evidence = f"snapshot unavailable: {snapshot_failure!r}"
            raise AssertionError(f"could not clean up child at process seam {self._seam!s}\n{evidence}")
        self._ready_reader.close()
        self._release_writer.close()
        self._process.close()
        self._diagnostics.close()
        self._closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        self.close()


def spawn_database_process_at_seam(
    *,
    database_url: str,
    seam: str,
    action: Callable[..., None],
    action_args: tuple[object, ...] = (),
) -> SpawnedProcessAtSeam:
    """Spawn a child with its own connection and pause after a named action.

    ``action`` must be a module-level function so the spawn start method can
    import it in a fresh interpreter.  No live engine, connection, factory, or
    plugin object crosses the process boundary.
    """
    if not seam.strip():
        raise ValueError("process seam name must not be empty")
    if not isinstance(action, FunctionType) or inspect.iscoroutinefunction(action) or "<locals>" in action.__qualname__:
        raise TypeError("process seam action must be a synchronous module-level picklable callable")

    context = multiprocessing.get_context("spawn")
    ready_reader, ready_writer = context.Pipe(duplex=False)
    release_reader, release_writer = context.Pipe(duplex=False)
    diagnostics = ProcessDiagnostics()
    process = context.Process(
        target=_database_process_target,
        args=(database_url, ProcessSeam(seam), action, action_args, ready_writer, release_reader, diagnostics.path),
        name=f"state-engine:{seam}",
    )
    try:
        process.start()
    except BaseException:
        ready_reader.close()
        ready_writer.close()
        release_reader.close()
        release_writer.close()
        process.close()
        diagnostics.close()
        raise
    ready_writer.close()
    release_reader.close()
    return SpawnedProcessAtSeam(
        process=process,
        ready_reader=ready_reader,
        release_writer=release_writer,
        seam=ProcessSeam(seam),
        diagnostics=diagnostics,
    )


def spawn_database_process_with_pause(
    *,
    database_url: str,
    seam: str,
    action: Callable[..., None],
    action_args: tuple[object, ...] = (),
) -> SpawnedProcessAtSeam:
    """Spawn an action that invokes a supplied callback at its exact crash seam."""
    if not seam.strip():
        raise ValueError("process seam name must not be empty")
    if not isinstance(action, FunctionType) or inspect.iscoroutinefunction(action) or "<locals>" in action.__qualname__:
        raise TypeError("process seam action must be a synchronous module-level picklable callable")

    context = multiprocessing.get_context("spawn")
    ready_reader, ready_writer = context.Pipe(duplex=False)
    release_reader, release_writer = context.Pipe(duplex=False)
    diagnostics = ProcessDiagnostics()
    process = context.Process(
        target=_pausable_database_process_target,
        args=(database_url, ProcessSeam(seam), action, action_args, ready_writer, release_reader, diagnostics.path),
        name=f"state-engine:{seam}",
    )
    try:
        process.start()
    except BaseException:
        ready_reader.close()
        ready_writer.close()
        release_reader.close()
        release_writer.close()
        process.close()
        diagnostics.close()
        raise
    ready_writer.close()
    release_reader.close()
    return SpawnedProcessAtSeam(
        process=process,
        ready_reader=ready_reader,
        release_writer=release_writer,
        seam=ProcessSeam(seam),
        diagnostics=diagnostics,
    )


class _CrashRowSchema(PluginSchema):
    """Typed row schema — resume reconstruction requires non-empty fields."""

    id: int
    value: int


class _InterruptibleSource(_TestSourceBase):
    """Source that requests graceful shutdown while yielding its final row.

    Also counts ``load()`` invocations: the scheduler-drain resume path must
    never replay the source (rows travel via the durable journal payload).
    """

    name = "interruptible_source"
    output_schema = _CrashRowSchema
    determinism = Determinism.IO_READ

    def __init__(
        self,
        rows: list[dict[str, Any]],
        *,
        on_success: str,
        shutdown_event: threading.Event | None = None,
        interrupt_after: int | None = None,
    ) -> None:
        super().__init__()
        self._rows = rows
        self.on_success = on_success
        self._event = shutdown_event
        self._interrupt_after = interrupt_after
        self.load_invocations = 0

    def load(self, ctx: Any) -> Iterator[SourceRow]:
        self.load_invocations += 1
        for source_row_index, row in enumerate(self._rows):
            contract = _observed_contract(row)
            self._schema_contract = contract
            yield SourceRow.valid(row, contract=contract, source_row_index=source_row_index)
            # Request the stop once the row has been processed. A stop
            # requested before the yield would hand the row back undecided.
            if self._event is not None and self._interrupt_after is not None and source_row_index + 1 >= self._interrupt_after:
                self._event.set()
                return


class _PassthroughTransform(BaseTransform):
    """Identity transform so the pipeline has a real mid-DAG node."""

    name = "passthrough"
    determinism = Determinism.DETERMINISTIC
    input_schema: ClassVar[type[PluginSchema]] = _CrashRowSchema
    output_schema: ClassVar[type[PluginSchema]] = _CrashRowSchema
    on_error = "discard"

    def __init__(self) -> None:
        super().__init__({"schema": {"mode": "observed"}})
        self.on_success = "output"
        self.input = "inbound"

    def process(self, row: PipelineRow, ctx: Any) -> TransformResult:
        return TransformResult.success(row, success_reason={"action": "pass"})


def _observed_contract(row: dict[str, Any]) -> SchemaContract:
    fields = tuple(
        FieldContract(
            normalized_name=key,
            original_name=key,
            python_type=object,
            required=False,
            source="inferred",
        )
        for key in row
    )
    return SchemaContract(mode="OBSERVED", fields=fields, locked=True)


def _build_pipeline(
    rows: list[dict[str, Any]],
    *,
    shutdown_event: threading.Event | None = None,
    interrupt_after: int | None = None,
    output: CollectSink | None = None,
) -> tuple[PipelineConfig, ExecutionGraph, CollectSink, _InterruptibleSource]:
    """Real production graph: source -> queue 'inbound' -> transform -> sink.

    ``output`` is an output that an earlier process of the run wrote to. It
    outlives that process as a file does.
    """
    source = _InterruptibleSource(rows, on_success="inbound", shutdown_event=shutdown_event, interrupt_after=interrupt_after)
    transform = _PassthroughTransform()
    sink = CollectSink("output") if output is None else output
    sources = {"primary": as_source(source)}
    wired = WiredTransform(
        plugin=as_transform(transform),
        settings=TransformSettings(
            name="passthrough_0",
            plugin=transform.name,
            input="inbound",
            on_success="output",
            on_error="discard",
            options={},
        ),
    )
    graph = ExecutionGraph.from_plugin_instances(
        sources=sources,
        source_settings_map={"primary": SourceSettings(plugin=source.name, on_success="inbound", options={})},
        transforms=[wired],
        sinks={"output": as_sink(sink)},
        queues={"inbound": QueueSettings(description="crash-resume fan-in")},
    )
    config = PipelineConfig(sources=sources, transforms=[as_transform(transform)], sinks={"output": as_sink(sink)})
    return config, graph, sink, source


@dataclass
class _CrashedRun:
    """Handles to a run reshaped into the crashed-mid-claim state."""

    db: LandscapeDB
    payload_store: FilesystemPayloadStore
    checkpoint_mgr: CheckpointManager
    checkpoint_config: RuntimeCheckpointConfig
    clock: MockClock
    run_id: str
    graph: ExecutionGraph
    repo: TokenSchedulerRepository
    factory: RecorderFactory
    source_node_id: str
    journal_node_id: str
    journal_step_index: int
    crashed_token_ids: dict[int, str]  # ingest_sequence -> token_id

    @property
    def binding(self) -> PayloadBinding:
        return require_ready_payload_root(self.db, self.payload_store.base_path)

    def leader_factory(self, token: CoordinationToken) -> RecorderFactory:
        """Use the instant's real seat for the leader's source and recovery work."""
        store = RunPayloadStore.resume(
            self.db, binding=self.binding, token=token, dependencies=PayloadDependencyPlan.from_graph(self.graph)
        )
        return RecorderFactory(self.db, payload_store=store)

    def scheduler_for(self, worker_id: str, *, barrier_key: str | None = None) -> TokenSchedulerRepository:
        """Bind a worker's scheduler to its own current run membership."""
        member = member_token_for(self.db.engine, run_id=self.run_id, worker_id=worker_id)
        graph = self.graph
        if barrier_key is not None:
            # The direct barrier tests add a hold after the passthrough cursor.
            # Give their hand-driven scheduler the corresponding graph edge.
            graph = ExecutionGraph()
            graph.add_node(self.journal_node_id, node_type=NodeType.TRANSFORM, plugin_name="passthrough")
            graph.add_node(barrier_key, node_type=NodeType.AGGREGATION, plugin_name="aggregate")
            graph.add_edge(self.journal_node_id, barrier_key, label="on_success")
        store = member_payload_store(
            self.db, binding=self.binding, member_token=member, dependencies=PayloadDependencyPlan.from_graph(graph)
        )
        return TokenSchedulerRepository(self.db.engine, payload_store=store)

    def resume_orchestrator(self) -> Orchestrator:
        return Orchestrator(
            self.db,
            checkpoint_manager=self.checkpoint_mgr,
            checkpoint_config=self.checkpoint_config,
            clock=self.clock,
        )


def _recovery_manager(crashed: _CrashedRun) -> RecoveryManager:
    """SINGLE construction seam for the checkpoint-coupled recovery entry.

    Today's RecoveryManager constructor takes a CheckpointManager; when the
    durability unification (F1) reshapes resume entry around the scheduler
    journal, this helper (plus :func:`_resume_point` below) is the only
    place in this file that changes.
    """
    return RecoveryManager(crashed.db, crashed.checkpoint_mgr)


def _resume_point(crashed: _CrashedRun) -> Any:
    """Fetch an OPAQUE resume point via the public recovery API.

    Every resume entry in the consuming files funnels through here. Callers
    never dereference the returned handle — they only pass it back to
    ``Orchestrator.resume()`` — so its shape is free to change under F1.
    """
    return _recovery_manager(crashed).get_resume_point(crashed.run_id, crashed.graph)


def _run_to_interrupted_checkpoint(tmp_path: Path, clock: MockClock, *, db: LandscapeDB | None = None) -> _CrashedRun:
    """Run the REAL pipeline to an interrupted, checkpointed state.

    The source requests the graceful shutdown once its final row has been
    processed, so all three rows are fully processed (terminal outcomes + sink writes +
    post-sink checkpoints) and the run lands FAILED-with-checkpoint — the
    production precondition for resume. The crash instant is then crafted on
    top via :func:`_craft_crashed_lease`.

    Without ``db`` the run gets a SQLite audit database under ``tmp_path``.
    """
    if db is None:
        db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    payload_store = FilesystemPayloadStore(tmp_path / "payloads")
    checkpoint_mgr = CheckpointManager(db)
    checkpoint_config = RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row"))

    shutdown_event = threading.Event()
    config, graph, _sink, _source = _build_pipeline(
        _SOURCE_ROWS,
        shutdown_event=shutdown_event,
        interrupt_after=len(_SOURCE_ROWS),
    )
    orchestrator = Orchestrator(db, checkpoint_manager=checkpoint_mgr, checkpoint_config=checkpoint_config, clock=clock)
    with pytest.raises(GracefulShutdownError) as exc_info:
        orchestrator.run(config, graph=graph, payload_store=payload_store, shutdown_event=shutdown_event)
    run_id = exc_info.value.run_id
    assert run_id is not None

    # The engine recorded 'interrupted' for the source because the shutdown
    # was requested before the iterator reported StopIteration. At the simulated
    # kill instant the source HAD fully completed iteration, so flip the one
    # column to the engine's own completed-iteration value ('exhausted' — the
    # same value finalize_source_iteration records, and the value resume.py's
    # SOURCE_DELIVERS_NO_MORE_STATES accepts). FAILED is what the failure
    # ceremony records when the process dies abnormally.
    with db.engine.begin() as conn:
        conn.execute(
            run_sources_table.update()
            .where(run_sources_table.c.run_id == run_id, run_sources_table.c.source_name == "primary")
            .values(lifecycle_state="exhausted")
        )
        conn.execute(runs_table.update().where(runs_table.c.run_id == run_id).values(status=RunStatus.FAILED))

    # Mirror the journal shape the real run wrote (node_id is the queue node,
    # step_index its DAG step) instead of hardcoding hash-suffixed node IDs.
    with db.engine.connect() as conn:
        sample = conn.execute(select(token_work_items_table).where(token_work_items_table.c.run_id == run_id).limit(1)).mappings().one()
        source_node_id = conn.execute(select(rows_table.c.source_node_id).where(rows_table.c.run_id == run_id).limit(1)).scalar_one()

    crashed = _CrashedRun(
        db=db,
        payload_store=payload_store,
        checkpoint_mgr=checkpoint_mgr,
        checkpoint_config=checkpoint_config,
        clock=clock,
        run_id=run_id,
        graph=graph,
        repo=TokenSchedulerRepository(db.engine),
        factory=RecorderFactory(db, payload_store=payload_store),
        source_node_id=str(source_node_id),
        journal_node_id=str(sample["node_id"]),
        journal_step_index=int(sample["step_index"]),
        crashed_token_ids={},
    )
    # Setup precondition via the PUBLIC recovery API (not a direct
    # checkpoint-store read): the reshaped run must be resumable.
    assert _resume_point(crashed) is not None
    return crashed


def _craft_crashed_lease(
    crashed: _CrashedRun,
    *,
    ingest_sequence: int,
    lease_owner: str,
    lease_seconds: int,
    expired: bool = True,
) -> str:
    """Write the rows a hard-killed worker leaves behind, via production writers.

    A current worker killed after claiming transform work has durably written
    the source row, token, exact source-COMPLETED witness, READY enqueue, and
    LEASED claim under its own ``lease_owner`` — but no transform node state or
    outcome. Audit and scheduler writes use the engine's Tier-1 production
    writers; fixture SQL ages the worker heartbeat and restores the crash status.
    The separate TS-02 compatibility test deliberately constructs the
    pre-fix image without this source witness.

    Epoch-21 (ADR-030 slice 4): ``claim_ready`` is now membership-fenced —
    the claimant must hold an active ``run_workers`` row.  The fictional
    crashed worker is registered as ACTIVE before the claim (matching the
    production lifecycle: every real worker registers before claiming) and
    left ACTIVE with an expired heartbeat — modelling a hard-kill before the
    graceful departure ceremony.

    Returns the crashed token_id.
    """
    coordination = crashed.factory.run_coordination
    owns_fixture_seat = coordination.seat_holder(run_id=crashed.run_id) is None
    with crashed.db.engine.connect() as conn:
        run = conn.execute(select(runs_table.c.status, runs_table.c.config_hash).where(runs_table.c.run_id == crashed.run_id)).one()
    if owns_fixture_seat:
        leader = coordination.acquire_run_leadership(
            run_id=crashed.run_id,
            worker_id=f"fixture-seeder:{lease_owner}",
            window_seconds=300,
            entry_point="resume",
        )
    else:
        leader = leader_token_for(crashed.db, crashed.run_id)
    member = coordination.admit_follower(
        run_id=crashed.run_id,
        worker_id=lease_owner,
        config_hash=run.config_hash,
        window_seconds=300,
        payload_binding=crashed.binding,
    )
    factory = crashed.leader_factory(leader)
    scheduler = crashed.scheduler_for(lease_owner)
    data = {"id": ingest_sequence, "value": ingest_sequence * 10}
    row, token = factory.data_flow.create_row_with_token(
        coordination_token=leader,
        source_node_id=crashed.source_node_id,
        row_index=ingest_sequence,
        data=data,
        source_row_index=ingest_sequence,
        ingest_sequence=ingest_sequence,
    )
    factory.execution.record_completed_node_state(
        token_id=token.token_id,
        node_id=crashed.source_node_id,
        coordination_token=leader,
        step_index=0,
        input_data=data,
        output_data=data,
        duration_ms=0,
    )
    scheduler.enqueue_ready(
        member_token=member,
        token_id=token.token_id,
        row_id=row.row_id,
        node_id=crashed.journal_node_id,
        step_index=crashed.journal_step_index,
        ingest_sequence=ingest_sequence,
        row_payload_json=TokenSchedulerRepository.serialize_row_payload(PipelineRow(data, _observed_contract(data))),
    )
    # Age the admitted fictional worker's heartbeat. Liveness uses the Landscape
    # database clock (ADR-047), so the heartbeat is written explicitly into
    # that clock's past, lapsed by more than the liveness grace window: the
    # worker is already DEAD to every sweep, and advancing the harness's
    # process MockClock neither ages nor revives it.
    with crashed.db.engine.begin() as conn:
        stale_heartbeat = read_landscape_transaction_time(conn) - timedelta(seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS + 1)
        conn.execute(
            run_workers_table.update().where(run_workers_table.c.worker_id == member.worker_id).values(heartbeat_expires_at=stale_heartbeat)
        )
    claimed = scheduler.claim_ready(
        member_token=member,
        lease_owner=lease_owner,
        lease_seconds=lease_seconds,
    )
    assert claimed is not None and claimed.token_id == token.token_id
    if expired:
        # A crashed worker's lease has lapsed on the database clock; a test
        # that needs the lease still live (``expired=False``) ages it itself
        # with ``expire_lease`` at the point its scenario says it lapses.
        expire_lease(crashed.db.engine, claimed.work_item_id)
    crashed.crashed_token_ids[ingest_sequence] = token.token_id
    if owns_fixture_seat:
        coordination.release_seat(token=leader)
        # Restore the preexisting crash status after the fixture's write ceremony.
        with crashed.db.engine.begin() as conn:
            conn.execute(runs_table.update().where(runs_table.c.run_id == crashed.run_id).values(status=run.status))
    return token.token_id


def _resume(crashed: _CrashedRun) -> tuple[Any, CollectSink, _InterruptibleSource]:
    """Drive public resume with a fresh DB handle and production objects."""
    fresh_db = LandscapeDB.from_url(crashed.db.connection_string, create_tables=False)
    fresh_payload_store = FilesystemPayloadStore(crashed.payload_store.base_path)
    fresh_checkpoint_manager = CheckpointManager(fresh_db)
    try:
        recovery_manager = RecoveryManager(fresh_db, fresh_checkpoint_manager)
        config, graph, sink, source = _build_pipeline(_SOURCE_ROWS)
        resume_point = recovery_manager.get_resume_point(crashed.run_id, graph)
        assert resume_point is not None
        orchestrator = Orchestrator(
            fresh_db,
            checkpoint_manager=fresh_checkpoint_manager,
            checkpoint_config=crashed.checkpoint_config,
            clock=crashed.clock,
        )
        result = orchestrator.resume(resume_point, config, graph, payload_store=fresh_payload_store)
        return result, sink, source
    finally:
        fresh_db.close()


# ---------------------------------------------------------------------------
# Durable-surface snapshot helpers (moved verbatim)
# ---------------------------------------------------------------------------


def _work_items_by_token(db: LandscapeDB, run_id: str) -> dict[str, dict[str, Any]]:
    with db.engine.connect() as conn:
        return {
            row["token_id"]: dict(row)
            for row in conn.execute(
                select(
                    token_work_items_table.c.token_id,
                    token_work_items_table.c.work_item_id,
                    token_work_items_table.c.status,
                    token_work_items_table.c.attempt,
                    token_work_items_table.c.lease_owner,
                    token_work_items_table.c.ingest_sequence,
                ).where(token_work_items_table.c.run_id == run_id)
            ).mappings()
        }


def _duplicate_terminal_outcome_tokens(db: LandscapeDB, run_id: str) -> list[str]:
    """Token IDs with more than one completed terminal outcome (must be [])."""
    with db.engine.connect() as conn:
        return list(
            conn.execute(
                select(token_outcomes_table.c.token_id)
                .where(token_outcomes_table.c.run_id == run_id, token_outcomes_table.c.completed == 1)
                .group_by(token_outcomes_table.c.token_id)
                .having(func.count() > 1)
            )
            .scalars()
            .all()
        )


def _completed_outcome_tokens(db: LandscapeDB, run_id: str) -> set[str]:
    with db.engine.connect() as conn:
        return set(
            conn.execute(
                select(token_outcomes_table.c.token_id).where(
                    token_outcomes_table.c.run_id == run_id, token_outcomes_table.c.completed == 1
                )
            )
            .scalars()
            .all()
        )


def _node_state_identities(db: LandscapeDB, run_id: str) -> list[tuple[str, str, int]]:
    with db.engine.connect() as conn:
        return [
            (str(row.token_id), str(row.node_id), int(row.attempt))
            for row in conn.execute(
                select(node_states_table.c.token_id, node_states_table.c.node_id, node_states_table.c.attempt).where(
                    node_states_table.c.run_id == run_id
                )
            ).all()
        ]


def _recovery_events(db: LandscapeDB, run_id: str) -> list[dict[str, Any]]:
    """RECOVER_EXPIRED_LEASE events in durable insertion (rowid) order."""
    with db.engine.connect() as conn:
        return [
            dict(row)
            for row in conn.execute(
                select(scheduler_events_table)
                .where(scheduler_events_table.c.run_id == run_id)
                .where(scheduler_events_table.c.event_type == SchedulerEventType.RECOVER_EXPIRED_LEASE.value)
                .order_by(scheduler_events_table.c.seq)
            ).mappings()
        ]


# ---------------------------------------------------------------------------
# Epoch-21 coordination helpers (slice 2 — new with the test campaign)
# ---------------------------------------------------------------------------


def _coord(crashed: _CrashedRun) -> RunCoordinationRepository:
    """Coordination repository over the crashed run's own engine."""
    return RunCoordinationRepository(crashed.db.engine)


def _usurp_seat(
    db: LandscapeDB,
    run_id: str,
    *,
    usurper: str,
    now: datetime,
) -> int:
    """Replace the incumbent through the seat CAS, including the successor's membership.

    Writes with the slice-1 write-intent discipline (``begin_write``). The
    usurped seat's expiry is stamped at ``now`` — fence admissibility is
    identity+epoch only (NEVER expiry), and a low-water expiry keeps the
    verify-AND-EXTEND side effect observable for every clock domain the
    fenced verbs use (MockClock-driven scheduler verbs and wall-clock-driven
    lifecycle/checkpoint verbs alike).

    Returns the post-usurpation ``leader_epoch``.
    """
    expire_leader_seat(db, run_id)
    successor = RunCoordinationRepository(db.engine).acquire_run_leadership(
        run_id=run_id, worker_id=usurper, window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, entry_point="resume"
    )
    with begin_write(db.engine) as conn:
        conn.execute(
            update(run_coordination_table)
            .where(run_coordination_table.c.run_id == run_id, run_coordination_table.c.leader_epoch == successor.leader_epoch)
            .values(leader_heartbeat_expires_at=now, updated_at=now)
        )
    return successor.leader_epoch


def _coordination_row(db: LandscapeDB, run_id: str) -> dict[str, Any]:
    """The run_coordination seat row as a plain dict (byte-for-byte snapshots)."""
    with db.engine.connect() as conn:
        row = conn.execute(select(run_coordination_table).where(run_coordination_table.c.run_id == run_id)).mappings().one()
    return dict(row)


def _coordination_events(db: LandscapeDB, run_id: str, event_type: str | None = None) -> list[dict[str, Any]]:
    """run_coordination_events rows in ``seq`` (authoritative replay) order."""
    query = (
        select(run_coordination_events_table)
        .where(run_coordination_events_table.c.run_id == run_id)
        .order_by(run_coordination_events_table.c.seq)
    )
    if event_type is not None:
        query = query.where(run_coordination_events_table.c.event_type == event_type)
    with db.engine.connect() as conn:
        return [dict(row) for row in conn.execute(query).mappings()]


def _run_workers(db: LandscapeDB, run_id: str) -> list[dict[str, Any]]:
    """run_workers registry rows for the run, ordered by registration."""
    with db.engine.connect() as conn:
        return [
            dict(row)
            for row in conn.execute(
                select(run_workers_table).where(run_workers_table.c.run_id == run_id).order_by(run_workers_table.c.registered_at)
            ).mappings()
        ]


def _checkpoint_count_and_max_seq(db: LandscapeDB, run_id: str) -> tuple[int, int | None]:
    """(checkpoint count, MAX(sequence_number)) for the run."""
    with db.engine.connect() as conn:
        row = conn.execute(
            select(func.count(), func.max(checkpoints_table.c.sequence_number)).where(checkpoints_table.c.run_id == run_id)
        ).one()
    return int(row[0]), None if row[1] is None else int(row[1])


def _rows_and_tokens_at(db: LandscapeDB, run_id: str, ingest_sequence: int) -> tuple[list[str], list[str]]:
    """(row_ids, token_ids) durably present at one ingest_sequence slot."""
    with db.engine.connect() as conn:
        row_ids = [
            str(row_id)
            for row_id in conn.execute(
                select(rows_table.c.row_id).where(
                    rows_table.c.run_id == run_id,
                    rows_table.c.ingest_sequence == ingest_sequence,
                )
            ).scalars()
        ]
        token_ids = (
            [
                str(token_id)
                for token_id in conn.execute(select(tokens_table.c.token_id).where(tokens_table.c.row_id.in_(row_ids))).scalars()
            ]
            if row_ids
            else []
        )
    return row_ids, token_ids
