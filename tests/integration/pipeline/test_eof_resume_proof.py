# tests/integration/pipeline/test_eof_resume_proof.py
"""Exhausted-source EOF resume proof (elspeth-b2142988b4).

The claim under test: a crash AFTER source exhaustion but BEFORE the
end-of-input engine work (count/EOF-triggered aggregation flush) completes
leaves the run resumable as *source-exhausted engine work*:

- ``run_sources.lifecycle_state == 'exhausted'`` is durably recorded BEFORE
  the EOF flush runs (source_iteration.py finalize_source_iteration), so a
  flush crash is distinguishable from a mid-source interruption;
- the resume path accepts exhausted sources (resume.py
  ``SOURCE_COMPLETE_LIFECYCLE_STATES``) and drains the restored EOF
  aggregation work to the sink;
- the source plugin is NOT re-invoked on resume (rows replay from persisted
  payloads, never from the source — load() invocation count stays 1);
- an INTERRUPTED (non-exhausted) source still fails resume safely with
  ``IncompleteSourceResumeError`` instead of fabricating completion.

Two run paths are covered:

1. ``test_exhausted_source_eof_aggregation_resumes_without_source_replay`` —
   synthetic (interruption reshaped into the exhausted+crashed state via DB
   surgery) to prove the resume path accepts exhausted sources and drains the
   restored EOF work without source replay.

2. ``test_real_eof_flush_crash_resumes_from_journal`` — virgin run that
   really crashes DURING the EOF flush (F1/D4 sequence-0 checkpoint makes it
   resumable); asserts the dual-attempt audit trail: a crashed attempt-0
   (FAILED) node state AND a successful attempt-1 (COMPLETED) node state, both
   visible in the same run, confirming no UNIQUE violation and full audit
   provenance for the retry (elspeth-262911c26b acceptance criterion).

Everything below runs the production path: real Orchestrator.run, real
SQLite LandscapeDB, real CheckpointManager/RecoveryManager, real
``get_resume_point()`` + ``Orchestrator.resume()``. No resume seams are
mocked.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts import Determinism, PipelineRow, ResumePoint, RunStatus
from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.enums import TerminalPath
from elspeth.contracts.errors import GracefulShutdownError, IncompleteSourceResumeError
from elspeth.contracts.results import SourceRow
from elspeth.contracts.schema_contract import FieldContract, SchemaContract
from elspeth.contracts.types import AggregationName
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.checkpoint.recovery import NonResumableRunError
from elspeth.core.config import AggregationSettings, CheckpointSettings, SourceSettings, TriggerConfig
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import node_states_table, run_sources_table, runs_table, token_outcomes_table, token_work_items_table
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.results import TransformResult
from tests.fixtures.base_classes import _TestSchema, _TestSourceBase, as_sink, as_source, as_transform
from tests.fixtures.plugins import CollectSink, ListSource


class _LoadCountingSource(_TestSourceBase):
    """Source that counts load() invocations — the source-replay tripwire."""

    name = "load_counting_source"
    output_schema = ListSource.output_schema

    def __init__(
        self,
        rows: list[dict[str, int]],
        *,
        on_success: str,
        shutdown_event: threading.Event | None = None,
        interrupt_after: int | None = None,
        interrupt_before_yield: bool = False,
    ) -> None:
        super().__init__()
        self._rows = rows
        self.on_success = on_success
        self._event = shutdown_event
        self._interrupt_after = interrupt_after
        self._interrupt_before_yield = interrupt_before_yield
        self.load_invocations = 0

    def load(self, ctx: Any) -> Iterator[SourceRow]:
        self.load_invocations += 1
        for source_row_index, row in enumerate(self._rows):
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
            contract = SchemaContract(mode="OBSERVED", fields=fields, locked=True)
            self._schema_contract = contract
            interrupt = self._event is not None and self._interrupt_after is not None and source_row_index + 1 >= self._interrupt_after
            if interrupt and self._interrupt_before_yield:
                assert self._event is not None
                self._event.set()
            yield SourceRow.valid(row, contract=contract, source_row_index=source_row_index)
            # Stop after the requested row has reached the engine. Setting
            # the event before yielding would cancel its barrier admission.
            if interrupt:
                assert self._event is not None
                self._event.set()
                return


class _FailOnceEOFBatchTransform(BaseTransform):
    """Batch transform whose FIRST batch (the EOF flush) crashes.

    Single-row calls buffer (count trigger never fires below the threshold);
    the first list-shaped call — the end-of-input flush — raises, simulating
    a crash after source exhaustion but before EOF work completes. Subsequent
    batch calls (the resume's flush) succeed and emit the batch sum.
    """

    name = "fail_once_eof_batch"
    determinism = Determinism.DETERMINISTIC
    input_schema = _TestSchema
    output_schema = _TestSchema
    is_batch_aware = True
    on_success = "output"
    on_error = "discard"

    def __init__(self, *, fail_first_batch: bool = True) -> None:
        super().__init__({"schema": {"mode": "observed"}})
        self._fail_next_batch = fail_first_batch
        self.batch_calls = 0

    def process(self, row: PipelineRow | list[PipelineRow], ctx: Any) -> TransformResult:
        if isinstance(row, list):
            self.batch_calls += 1
            if self._fail_next_batch:
                self._fail_next_batch = False
                raise RuntimeError("injected EOF flush crash")
            total = sum(r.get("value", 0) for r in row)
            contract = SchemaContract(
                mode="OBSERVED",
                fields=(
                    FieldContract(normalized_name="value", original_name="value", python_type=int, required=False, source="inferred"),
                    FieldContract(normalized_name="count", original_name="count", python_type=int, required=False, source="inferred"),
                ),
                locked=True,
            )
            return TransformResult.success(
                PipelineRow({"value": total, "count": len(row)}, contract),
                success_reason={"action": "batch_sum"},
            )
        return TransformResult.success(row, success_reason={"action": "buffer"})


def _build_eof_aggregation_pipeline(
    source: Any,
    transform: _FailOnceEOFBatchTransform,
) -> tuple[PipelineConfig, ExecutionGraph, CollectSink]:
    """Count-triggered aggregation pipeline whose flush only fires at EOF."""
    output_sink = CollectSink("output")
    agg_settings = AggregationSettings(
        name="eof_sum",
        plugin=transform.name,
        input="batch_in",
        on_success="output",
        on_error="discard",
        trigger=TriggerConfig(count=100, timeout_seconds=3600),
        output_mode="transform",
    )

    graph = ExecutionGraph.from_plugin_instances(
        sources={"primary": as_source(source)},
        source_settings_map={"primary": SourceSettings(plugin=source.name, on_success="batch_in", options={})},
        transforms=[],
        sinks={"output": as_sink(output_sink)},
        aggregations={"eof_sum": (as_transform(transform), agg_settings)},
        gates=[],
    )
    agg_node_id = graph.get_aggregation_id_map()[AggregationName("eof_sum")]
    transform.node_id = agg_node_id

    config = PipelineConfig(
        sources={"primary": as_source(source)},
        transforms=[as_transform(transform)],
        sinks={"output": as_sink(output_sink)},
        aggregation_settings={agg_node_id: agg_settings},
    )
    return config, graph, output_sink


def _run_sources_states(db: LandscapeDB, run_id: str) -> dict[str, str]:
    with db.engine.connect() as conn:
        rows = conn.execute(
            select(run_sources_table.c.source_name, run_sources_table.c.lifecycle_state).where(run_sources_table.c.run_id == run_id)
        ).all()
    return {str(row.source_name): str(row.lifecycle_state) for row in rows}


def _single_run_id(db: LandscapeDB) -> str:
    with db.engine.connect() as conn:
        return str(conn.execute(select(runs_table.c.run_id)).scalar_one())


@pytest.mark.timeout(120)
class TestExhaustedSourceEOFResume:
    """elspeth-b2142988b4: real-path EOF resume after source exhaustion."""

    def test_shutdown_before_source_yield_preserves_unstarted_row_without_fabricating_exhaustion(self, tmp_path: Any) -> None:
        """A row emitted as the stop arrives is neither buffered nor failed: it is recorded abandoned."""
        from elspeth.core.payload_store import FilesystemPayloadStore

        db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
        payload_store = FilesystemPayloadStore(tmp_path / "payloads")
        checkpoint_mgr = CheckpointManager(db)
        checkpoint_config = RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row"))
        event = threading.Event()
        source = _LoadCountingSource(
            [{"value": 10}, {"value": 20}, {"value": 30}, {"value": 40}],
            on_success="batch_in",
            shutdown_event=event,
            interrupt_after=3,
            interrupt_before_yield=True,
        )
        transform = _FailOnceEOFBatchTransform(fail_first_batch=False)
        config, graph, output_sink = _build_eof_aggregation_pipeline(source, transform)
        orchestrator = Orchestrator(db=db, checkpoint_manager=checkpoint_mgr, checkpoint_config=checkpoint_config)

        with pytest.raises(GracefulShutdownError):
            orchestrator.run(config, graph=graph, payload_store=payload_store, shutdown_event=event)

        run_id = _single_run_id(db)
        with db.read_only_connection() as conn:
            work = conn.execute(
                select(token_work_items_table.c.token_id, token_work_items_table.c.status, token_work_items_table.c.row_payload_json)
                .where(token_work_items_table.c.run_id == run_id)
                .order_by(token_work_items_table.c.ingest_sequence)
            ).all()
            failures = conn.execute(
                select(token_outcomes_table.c.token_id).where(
                    token_outcomes_table.c.run_id == run_id, token_outcomes_table.c.outcome == "failure"
                )
            ).all()
            shutdown_failures = conn.execute(
                select(node_states_table.c.state_id).where(
                    node_states_table.c.run_id == run_id, node_states_table.c.error_json.like("%shutdown_requested%")
                )
            ).all()
            unstarted_outcomes = conn.execute(
                select(token_outcomes_table.c.outcome, token_outcomes_table.c.path, token_outcomes_table.c.completed).where(
                    token_outcomes_table.c.run_id == run_id, token_outcomes_table.c.token_id == work[-1].token_id
                )
            ).all()
            unstarted_aggregation = conn.execute(
                select(node_states_table.c.state_id).where(
                    node_states_table.c.run_id == run_id,
                    node_states_table.c.token_id == work[-1].token_id,
                    node_states_table.c.node_id == str(transform.node_id),
                )
            ).all()
        assert [item.status for item in work] == ["blocked", "blocked", "failed"]
        assert [json.loads(item.row_payload_json)["row"]["data"]["value"] for item in work] == [10, 20, 30]
        assert failures == shutdown_failures == []
        # The source was left incomplete, so the interrupt ceremony records the
        # undecided row abandoned: one record, no outcome, not completed. It
        # is never a completed or buffered decision.
        assert [(outcome, path, bool(completed)) for outcome, path, completed in unstarted_outcomes] == [
            (None, TerminalPath.ABANDONED.value, False)
        ]
        assert unstarted_aggregation == []
        assert _run_sources_states(db, run_id) == {"primary": "interrupted"}
        assert output_sink.results == []
        assert transform.batch_calls == 0
        recovery = RecoveryManager(db, checkpoint_mgr)
        assert recovery.can_resume(run_id, graph).can_resume is False
        checkpoint = checkpoint_mgr.get_latest_checkpoint(run_id)
        assert checkpoint is not None
        with pytest.raises(IncompleteSourceResumeError, match=r"primary.*interrupted"):
            orchestrator.resume(
                resume_point=ResumePoint(checkpoint=checkpoint, sequence_number=checkpoint.sequence_number),
                config=config,
                graph=graph,
                payload_store=payload_store,
            )
        assert source.load_invocations == 1
        assert output_sink.results == []
        assert transform.batch_calls == 0

    def test_exhausted_source_eof_aggregation_resumes_without_source_replay(self, tmp_path: Any) -> None:
        """A FAILED run with an exhausted source and pending EOF work resumes cleanly.

        Invariants proven:
        - ``lifecycle_state='exhausted'`` sources are ACCEPTED by the public
          resume path (resume.py ``SOURCE_COMPLETE_LIFECYCLE_STATES``) — the
          run resumes instead of raising IncompleteSourceResumeError;
        - the restored EOF aggregation work drains: the count-100 trigger
          never fired in-run, so the only flush is the resume's end-of-input
          flush, which must deliver exactly one batch covering ALL source
          rows to the sink;
        - NO source replay: the resume never invokes the source plugin
          (load_invocations stays at the original run's 1);
        - final sink/audit state is correct: one batch artifact, all durable
          scheduler work terminal, and the run finalized COMPLETED.

        Construction note (kept honest): every audit row here is written by
        the REAL production engine — the run executes with the real
        Orchestrator and is gracefully interrupted on its final source row,
        which is the production writer of buffered-aggregation checkpoints
        (``checkpoint_interrupted_progress``). Two columns are then flipped
        to the exact values the engine writes when it crashes DURING the EOF
        flush instead (source_iteration.py records 'exhausted' BEFORE the
        flush; the failure ceremony records FAILED): this synthetic path
        isolates the resume-path acceptance check from any crash-path
        checkpoint-writer changes; the corresponding virgin-run crash path
        is covered by test_real_eof_flush_crash_resumes_from_journal below.
        """
        from elspeth.core.payload_store import FilesystemPayloadStore

        db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
        payload_store = FilesystemPayloadStore(tmp_path / "payloads")
        checkpoint_mgr = CheckpointManager(db)
        checkpoint_config = RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row"))

        shutdown_event = threading.Event()
        source = _LoadCountingSource(
            [{"value": 10}, {"value": 20}, {"value": 30}],
            on_success="batch_in",
            shutdown_event=shutdown_event,
            interrupt_after=3,
        )
        transform = _FailOnceEOFBatchTransform(fail_first_batch=False)
        config, graph, output_sink = _build_eof_aggregation_pipeline(source, transform)

        orchestrator = Orchestrator(
            db=db,
            checkpoint_manager=checkpoint_mgr,
            checkpoint_config=checkpoint_config,
        )

        with pytest.raises(GracefulShutdownError):
            orchestrator.run(config, graph=graph, payload_store=payload_store, shutdown_event=shutdown_event)

        run_id = _single_run_id(db)
        assert source.load_invocations == 1
        assert transform.batch_calls == 0, "count-100 trigger must not fire in-run; EOF work stays buffered"
        assert output_sink.results == []

        # Production wrote a resumable checkpoint on shutdown; the buffered
        # payloads themselves live in journal BLOCKED rows (F1), not in a blob.
        checkpoint = checkpoint_mgr.get_latest_checkpoint(run_id)
        assert checkpoint is not None
        with db.connection() as conn:
            blocked_count = (
                conn.execute(
                    select(token_work_items_table.c.token_id).where(
                        token_work_items_table.c.run_id == run_id,
                        token_work_items_table.c.status == "blocked",
                    )
                )
                .scalars()
                .all()
            )
        assert len(blocked_count) == 3

        # Reshape the interruption into the exhausted-then-crashed-EOF-flush
        # state: 'exhausted' is exactly what finalize_source_iteration records
        # before the EOF flush runs; FAILED is what the failure ceremony
        # records when that flush crashes. The ADR-038 abandonment rows must
        # go too: the graceful interrupt above finalized with the source
        # still incomplete, so its fenced ceremony correctly recorded
        # (NULL, ABANDONED) — but the state being synthesized here (crash
        # AFTER exhaustion) is one where the sweep does not fire (see
        # test_aggregation_eof_flush_violation_leaves_genuinely_retryable_tokens),
        # so a faithful reshape carries no abandonment records.
        with db.engine.begin() as conn:
            conn.execute(
                run_sources_table.update()
                .where(run_sources_table.c.run_id == run_id, run_sources_table.c.source_name == "primary")
                .values(lifecycle_state="exhausted")
            )
            conn.execute(runs_table.update().where(runs_table.c.run_id == run_id).values(status=RunStatus.FAILED))
            conn.execute(
                token_outcomes_table.delete()
                .where(token_outcomes_table.c.run_id == run_id)
                .where(token_outcomes_table.c.path == TerminalPath.ABANDONED.value)
            )
        assert _run_sources_states(db, run_id) == {"primary": "exhausted"}

        recovery = RecoveryManager(db, checkpoint_mgr)
        check = recovery.can_resume(run_id, graph)
        assert check.can_resume, f"Expected resumable exhausted-source run, got: {check.reason}"
        resume_point = recovery.get_resume_point(run_id, graph)
        assert resume_point is not None

        result = orchestrator.resume(
            resume_point=resume_point,
            config=config,
            graph=graph,
            payload_store=payload_store,
        )

        # The resume drained the EOF work: exactly one batch of all 3 rows.
        assert result.status == RunStatus.COMPLETED
        assert output_sink.results == [{"value": 60, "count": 3}]
        assert transform.batch_calls == 1

        # No source replay: resume never re-invoked the source plugin.
        assert source.load_invocations == 1

        # All durable scheduler work is resolved and checkpoints are gone.
        with db.connection() as conn:
            work_statuses = (
                conn.execute(select(token_work_items_table.c.status).where(token_work_items_table.c.run_id == run_id)).scalars().all()
            )
        assert work_statuses
        assert set(work_statuses) <= {"terminal"}
        assert checkpoint_mgr.get_latest_checkpoint(run_id) is None

    def test_real_eof_flush_crash_resumes_from_journal(self, tmp_path: Any) -> None:
        """A virgin run crashing DURING the EOF flush resumes to completion.

        FLIPPED from the old not-yet-resumable characterization (its docstring
        demanded the flip once a checkpoint writer covered the gap): the
        sequence-0 run-start checkpoint (F1/D4) makes the crashed state
        resumable, and the journal (BLOCKED barrier rows + batch membership)
        carries the EOF work. The resume rebuilds the buffer from the journal,
        retries the FAILED batch, re-runs the flush (second batch call
        succeeds), and delivers the one batch covering ALL source rows —
        without re-invoking the source (see elspeth-b2142988b4).

        Acceptance criterion (elspeth-262911c26b): the audit trail shows BOTH
        flush attempts — attempt 0 (FAILED, the crash) and attempt 1
        (COMPLETED, the resume's retry) — for the same aggregation node and
        representative token, confirming no UNIQUE violation occurred and that
        the dual-attempt provenance is preserved.
        """
        from elspeth.core.landscape.schema import batch_members_table, batches_table, node_states_table
        from elspeth.core.payload_store import FilesystemPayloadStore

        db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
        payload_store = FilesystemPayloadStore(tmp_path / "payloads")
        checkpoint_mgr = CheckpointManager(db)
        checkpoint_config = RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row"))

        source = _LoadCountingSource([{"value": 10}, {"value": 20}, {"value": 30}], on_success="batch_in")
        transform = _FailOnceEOFBatchTransform(fail_first_batch=True)
        config, graph, output_sink = _build_eof_aggregation_pipeline(source, transform)

        orchestrator = Orchestrator(
            db=db,
            checkpoint_manager=checkpoint_mgr,
            checkpoint_config=checkpoint_config,
        )

        with pytest.raises(RuntimeError, match="injected EOF flush crash"):
            orchestrator.run(config, graph=graph, payload_store=payload_store)

        run_id = _single_run_id(db)
        assert output_sink.results == []

        # The engine classified the crash correctly: exhaustion was durably
        # recorded BEFORE the flush, and the EOF work is durably represented
        # (batch membership + BLOCKED barrier scheduler rows).
        assert _run_sources_states(db, run_id) == {"primary": "exhausted"}
        with db.connection() as conn:
            member_count = (
                conn.execute(
                    select(batch_members_table.c.token_id)
                    .join(batches_table, batch_members_table.c.batch_id == batches_table.c.batch_id)
                    .where(batches_table.c.run_id == run_id)
                )
                .scalars()
                .all()
            )
            blocked = (
                conn.execute(
                    select(token_work_items_table.c.status).where(
                        token_work_items_table.c.run_id == run_id,
                        token_work_items_table.c.status == "blocked",
                    )
                )
                .scalars()
                .all()
            )
        assert len(member_count) == 3
        assert len(blocked) == 3

        # The sequence-0 run-start checkpoint (F1/D4) makes this resumable.
        recovery = RecoveryManager(db, checkpoint_mgr)
        check = recovery.can_resume(run_id, graph)
        assert check.can_resume, f"Expected resumable EOF-flush-crashed run, got: {check.reason}"
        resume_point = recovery.get_resume_point(run_id, graph)
        assert resume_point is not None

        result = orchestrator.resume(
            resume_point=resume_point,
            config=config,
            graph=graph,
            payload_store=payload_store,
        )

        assert result.status == RunStatus.COMPLETED
        assert output_sink.results == [{"value": 60, "count": 3}]
        assert transform.batch_calls == 2, "the resume re-runs the crashed flush exactly once"
        assert source.load_invocations == 1, "resume must not re-invoke the source plugin"

        with db.connection() as conn:
            work_statuses = (
                conn.execute(select(token_work_items_table.c.status).where(token_work_items_table.c.run_id == run_id)).scalars().all()
            )
        assert work_statuses
        assert set(work_statuses) <= {"terminal"}

        # Dual-attempt audit assertion (elspeth-262911c26b acceptance criterion):
        # Both flush attempts must be visible in node_states — attempt 0 (the crash,
        # FAILED) and attempt 1 (the resume's retry, COMPLETED) — under the same
        # aggregation node_id and representative token (batch member with ordinal 0).
        # No UNIQUE violation means the (token_id, node_id, attempt) constraint was
        # correctly honoured across the run+resume boundary.
        with db.connection() as conn:
            # Identify the representative token: ordinal-0 batch member (first accepted).
            # There may be two batches (failed original + completed retry) sharing the same
            # members, so LIMIT 1 is correct — both point to the same token_id.
            rep_token_id = conn.execute(
                select(batch_members_table.c.token_id)
                .join(batches_table, batch_members_table.c.batch_id == batches_table.c.batch_id)
                .where(
                    batches_table.c.run_id == run_id,
                    batch_members_table.c.ordinal == 0,
                )
                .limit(1)
            ).scalar_one()

            # Query node_states for the aggregation node's flush executions,
            # ordered by attempt so the assertion is deterministic.
            flush_states = conn.execute(
                select(
                    node_states_table.c.attempt,
                    node_states_table.c.status,
                )
                .where(
                    node_states_table.c.run_id == run_id,
                    node_states_table.c.node_id == str(transform.node_id),
                    node_states_table.c.token_id == rep_token_id,
                )
                .order_by(node_states_table.c.attempt)
            ).all()

        assert len(flush_states) == 2, (
            f"Expected 2 node_states for the aggregation flush (attempt 0 + attempt 1), got {len(flush_states)}: {flush_states!r}"
        )
        crashed_attempt, resumed_attempt = flush_states
        assert crashed_attempt.attempt == 0, f"Attempt 0 missing or mis-ordered: {crashed_attempt!r}"
        assert crashed_attempt.status == "failed", f"Crashed flush (attempt 0) must be FAILED, got {crashed_attempt.status!r}"
        assert resumed_attempt.attempt == 1, f"Attempt 1 missing or mis-ordered: {resumed_attempt!r}"
        assert resumed_attempt.status == "completed", f"Resumed flush (attempt 1) must be COMPLETED, got {resumed_attempt.status!r}"

    def test_interrupted_source_still_fails_resume_safely(self, tmp_path: Any) -> None:
        """A non-exhausted (interrupted) source refuses resume with IncompleteSourceResumeError.

        Invariant proven: the exhausted-source acceptance above does NOT
        loosen the fail-safe — a graceful shutdown mid-source records
        lifecycle_state='interrupted', and the public resume path refuses
        rather than completing a run whose source never finished, leaving
        buffered work unflushed (the sink stays empty).
        """
        from elspeth.core.payload_store import FilesystemPayloadStore

        db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
        payload_store = FilesystemPayloadStore(tmp_path / "payloads")
        checkpoint_mgr = CheckpointManager(db)
        checkpoint_config = RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row"))

        shutdown_event = threading.Event()
        source = _LoadCountingSource(
            [{"value": 10}, {"value": 20}, {"value": 30}, {"value": 40}],
            on_success="batch_in",
            shutdown_event=shutdown_event,
            interrupt_after=2,
        )
        transform = _FailOnceEOFBatchTransform(fail_first_batch=False)
        config, graph, output_sink = _build_eof_aggregation_pipeline(source, transform)

        orchestrator = Orchestrator(
            db=db,
            checkpoint_manager=checkpoint_mgr,
            checkpoint_config=checkpoint_config,
        )

        with pytest.raises(GracefulShutdownError):
            orchestrator.run(config, graph=graph, payload_store=payload_store, shutdown_event=shutdown_event)

        run_id = _single_run_id(db)
        assert _run_sources_states(db, run_id) == {"primary": "interrupted"}
        assert output_sink.results == []

        # elspeth-1f5b83cd28: the advisory gate agrees with the enforcing
        # guard — no false green for a run every resume attempt would refuse.
        recovery = RecoveryManager(db, checkpoint_mgr)
        check = recovery.can_resume(run_id, graph)
        assert check.can_resume is False
        assert check.reason is not None
        assert "primary=interrupted" in check.reason
        with pytest.raises(NonResumableRunError) as exc_info:
            recovery.get_resume_point(run_id, graph)
        assert exc_info.value.cause is ResumeRefusalCause.SOURCE_NOT_EXHAUSTED

        # resume() is advisory-independent: a hand-built ResumePoint that
        # skips can_resume must still be refused by the enforcing guard.
        checkpoint = checkpoint_mgr.get_latest_checkpoint(run_id)
        assert checkpoint is not None
        resume_point = ResumePoint(checkpoint=checkpoint, sequence_number=checkpoint.sequence_number)

        with pytest.raises(IncompleteSourceResumeError, match=r"primary.*interrupted"):
            orchestrator.resume(
                resume_point=resume_point,
                config=config,
                graph=graph,
                payload_store=payload_store,
            )

        # The refusal did not fabricate output or flush buffered EOF work.
        assert output_sink.results == []
        assert transform.batch_calls == 0
        assert source.load_invocations == 1

    def test_completed_run_persists_exhausted_terminal_state(self, tmp_path: Any) -> None:
        """A naturally-completing run must persist lifecycle_state='exhausted', not 'loaded'.

        Regression for elspeth-5c5980d6c1 (exhausted-clobber): after
        finalize_source_iteration writes 'exhausted', the post-finalize
        record_run_source_lifecycle call must NOT overwrite it with 'loaded'
        when source_exhausted=True and interrupted_by_shutdown=False.

        Pre-fix: the ternary ``INTERRUPTED if interrupted_by_shutdown else
        LOADED`` always wrote LOADED on normal completion, clobbering the
        'exhausted' state that finalize_source_iteration had just written.

        Post-fix: the write is skipped entirely when source_exhausted=True
        (the EXHAUSTED record from finalize_source_iteration is the durable
        terminal state and must not be downgraded).
        """
        from elspeth.core.payload_store import FilesystemPayloadStore

        db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
        payload_store = FilesystemPayloadStore(tmp_path / "payloads")
        checkpoint_mgr = CheckpointManager(db)
        checkpoint_config = RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row"))

        # No shutdown_event or interrupt_after — source drains naturally to StopIteration.
        source = _LoadCountingSource(
            [{"value": 10}, {"value": 20}, {"value": 30}],
            on_success="batch_in",
        )
        # fail_first_batch=False so the EOF flush completes and the run finishes COMPLETED.
        transform = _FailOnceEOFBatchTransform(fail_first_batch=False)
        config, graph, _output_sink = _build_eof_aggregation_pipeline(source, transform)

        orchestrator = Orchestrator(
            db=db,
            checkpoint_manager=checkpoint_mgr,
            checkpoint_config=checkpoint_config,
        )

        result = orchestrator.run(config, graph=graph, payload_store=payload_store)

        assert result.status == RunStatus.COMPLETED, f"Expected COMPLETED run, got {result.status}"

        run_id = _single_run_id(db)

        # Core assertion: finalize_source_iteration wrote 'exhausted' and the
        # subsequent post-finalize call must NOT have clobbered it with 'loaded'.
        assert _run_sources_states(db, run_id) == {"primary": "exhausted"}, (
            "Expected lifecycle_state='exhausted' after natural source drain; "
            "got 'loaded' — post-finalize record_run_source_lifecycle unconditionally "
            "overwrote the terminal EXHAUSTED state (elspeth-5c5980d6c1)"
        )
