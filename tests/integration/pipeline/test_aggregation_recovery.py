# tests/integration/pipeline/test_aggregation_recovery.py
"""Integration tests for aggregation crash recovery — journal era (F1).

The recovery SCENARIOS predate F1 and are preserved; the SURFACES are the
scheduler journal (token_work_items BLOCKED/PENDING_SINK rows) instead of the
deleted checkpoint aggregation-state blob:

1. A flush output crash window (sink write fails AFTER the flush consumed its
   inputs) leaves the output journal-durable — the F1/D6 atomic
   ``complete_barrier`` guarantee — and resume delivers it WITHOUT re-running
   the batch transform or the source.
2. Crash-during-flush machinery: incomplete batches are found, EXECUTING
   batches fail-then-retry, member ordinals survive retry, and only failed
   batches may be retried.
3. Trigger-timeout SLA preservation (Bug #6): the journal restore derives
   batch age from ``barrier_blocked_at`` of the oldest BLOCKED row, so a
   60s-timeout batch that crashed 30s in fires after 30 more seconds, not 60.

NOTE: Manual node registration (raw SQL) is intentional in the synthetic
batch-machinery tests. The real-path tests use ``from_plugin_instances``.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, update

from elspeth.contracts import (
    Determinism,
    PipelineRow,
    RestrictedSinkEffectContext,
    RunStatus,
    SinkEffectCommitResult,
    SinkEffectPlan,
)
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.enums import BatchStatus, NodeType
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.hashing import CANONICAL_VERSION
from elspeth.contracts.results import SourceRow
from elspeth.contracts.schema_contract import FieldContract, SchemaContract
from elspeth.contracts.types import AggregationName, NodeID
from elspeth.core.canonical import canonical_json
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.config import AggregationSettings, CheckpointSettings, SourceSettings, TriggerConfig
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.execution.batches import add_batch_member_guarded
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import (
    aggregation_result_members_table,
    aggregation_result_outputs_table,
    aggregation_results_table,
    batch_members_table,
    batches_table,
    sink_effects_table,
    token_lineage_frames_table,
    token_outcomes_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.results import TransformResult
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.base_classes import _TestSchema, _TestSourceBase, as_sink, as_source, as_transform
from tests.fixtures.factories import wire_transforms
from tests.fixtures.landscape import age_barrier_hold, leader_coordination_token, leader_token_for, make_factory, member_token_for
from tests.fixtures.plugins import CollectSink, ListSource
from tests.helpers.checkpoint import create_checkpoint


def _create_test_schema_contract() -> SchemaContract:
    """Create a minimal schema contract for test run creation."""
    field_contracts = (
        FieldContract(
            normalized_name="test_field",
            original_name="test_field",
            python_type=str,
            required=True,
            source="declared",
        ),
    )
    return SchemaContract(fields=field_contracts, mode="FIXED", locked=True)


# =============================================================================
# Real-path fixtures (crash-window proof)
# =============================================================================


class _LoadCountingSource(_TestSourceBase):
    """Source that counts load() invocations — the source-replay tripwire."""

    name = "load_counting_source"
    output_schema = ListSource.output_schema

    def __init__(self, rows: list[dict[str, Any]], *, on_success: str) -> None:
        super().__init__()
        self._rows = rows
        self.on_success = on_success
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
            yield SourceRow.valid(row, contract=contract, source_row_index=source_row_index)


class _SumBatchTransform(BaseTransform):
    """Batch transform that sums its EOF batch; counts batch invocations."""

    name = "sum_batch"
    determinism = Determinism.DETERMINISTIC
    input_schema = _TestSchema
    output_schema = _TestSchema
    is_batch_aware = True
    on_success = "output"
    on_error = "discard"

    def __init__(self) -> None:
        super().__init__({"schema": {"mode": "observed"}})
        self.batch_calls = 0

    def process(self, row: PipelineRow | list[PipelineRow], ctx: Any) -> TransformResult:
        if isinstance(row, list):
            self.batch_calls += 1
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


class _EmptyBatchTransform(_SumBatchTransform):
    """Batch transform whose committed success intentionally emits no rows."""

    name = "empty_batch"
    determinism = Determinism.DETERMINISTIC
    passes_through_input = True
    can_drop_rows = True

    def process(self, row: PipelineRow | list[PipelineRow], ctx: Any) -> TransformResult:
        if isinstance(row, list):
            self.batch_calls += 1
            return TransformResult.success_empty(success_reason={"action": "drop_batch"})
        return TransformResult.success(row, success_reason={"action": "buffer"})


class _MixedEmptyBatchTransform(_EmptyBatchTransform):
    """Empty transform that explicitly quarantines its second member."""

    name = "mixed_empty_batch"
    determinism = Determinism.DETERMINISTIC

    def process(self, row: PipelineRow | list[PipelineRow], ctx: Any) -> TransformResult:
        if isinstance(row, list):
            self.batch_calls += 1
            return TransformResult.success_empty(success_reason={"action": "drop_batch", "metadata": {"quarantined_indices": [1]}})
        return TransformResult.success(row, success_reason={"action": "buffer"})


class _EnrichingPassthroughBatchTransform(_SumBatchTransform):
    """Passthrough transform whose persisted rows differ from its inputs."""

    name = "enriching_passthrough_batch"
    determinism = Determinism.DETERMINISTIC

    def process(self, row: PipelineRow | list[PipelineRow], ctx: Any) -> TransformResult:
        if isinstance(row, list):
            self.batch_calls += 1
            contract = SchemaContract(
                mode="OBSERVED",
                fields=(
                    FieldContract(normalized_name="value", original_name="value", python_type=int, required=False, source="inferred"),
                    FieldContract(
                        normalized_name="batch_enriched",
                        original_name="batch_enriched",
                        python_type=bool,
                        required=False,
                        source="inferred",
                    ),
                ),
                locked=True,
            )
            return TransformResult.success_multi(
                tuple(PipelineRow({**item.to_dict(), "batch_enriched": True}, contract) for item in row),
                success_reason={"action": "enrich_batch"},
            )
        return TransformResult.success(row, success_reason={"action": "buffer"})


class _FailOnceSink(CollectSink):
    """Sink whose first effect commit crashes in the post-flush window.

    The crash is injected in the SINK (not a repository mock): the aggregation
    flush has fully completed and consumed its inputs by the time write() runs,
    so the raise lands exactly in the out-of-claim flush crash window (NOT the
    accept-then-crash-before-mark_blocked window — D7 guard).
    """

    def __init__(self, name: str = "output") -> None:
        super().__init__(name)
        self._fail_next_write = True

    def write(self, rows: Any, ctx: Any) -> Any:
        if self._fail_next_write:
            self._fail_next_write = False
            raise RuntimeError("injected sink write crash")
        return super().write(rows, ctx)

    def commit_effect(
        self,
        plan: SinkEffectPlan,
        ctx: RestrictedSinkEffectContext,
    ) -> SinkEffectCommitResult:
        if self._fail_next_write:
            self._fail_next_write = False
            raise RuntimeError("injected sink write crash")
        return super().commit_effect(plan, ctx)


class _CountingPassTransform(BaseTransform):
    """Downstream transform whose call count proves continuation exactness."""

    name = "counting_pass"
    determinism = Determinism.DETERMINISTIC
    input_schema = _TestSchema
    output_schema = _TestSchema
    on_success = "output"
    on_error = "discard"

    def __init__(self) -> None:
        super().__init__({"schema": {"mode": "observed"}})
        self.process_calls = 0

    def process(self, row: PipelineRow, ctx: Any) -> TransformResult:
        self.process_calls += 1
        return TransformResult.success(row, success_reason={"action": "counted_passthrough"})


def _build_eof_aggregation_pipeline(
    source: Any,
    transform: BaseTransform,
    output_sink: CollectSink,
    downstream: _CountingPassTransform | None = None,
    *,
    output_mode: str = "transform",
    error_sink: CollectSink | None = None,
    eof_only: bool = False,
) -> tuple[PipelineConfig, ExecutionGraph]:
    """Count-triggered transform-mode aggregation whose flush only fires at EOF.

    ``error_sink`` names the aggregation's on_error sink; without it failed
    batches are discarded.
    """
    aggregation_output = "aggregate_ready" if downstream is not None else "output"
    transform.on_success = aggregation_output
    transform.on_error = error_sink.name if error_sink is not None else "discard"
    sinks = {"output": as_sink(output_sink)}
    if error_sink is not None:
        sinks[error_sink.name] = as_sink(error_sink)
    agg_settings = AggregationSettings(
        name="eof_sum",
        plugin=transform.name,
        input="batch_in",
        on_success=aggregation_output,
        on_error=error_sink.name if error_sink is not None else "discard",
        trigger=TriggerConfig() if eof_only else TriggerConfig(count=100, timeout_seconds=3600),
        output_mode=output_mode,
    )
    wired_transforms = (
        []
        if downstream is None
        else wire_transforms(
            [as_transform(downstream)],
            source_connection=aggregation_output,
            final_sink="output",
            names=[downstream.name],
        )
    )

    graph = ExecutionGraph.from_plugin_instances(
        sources={"primary": as_source(source)},
        source_settings_map={"primary": SourceSettings(plugin=source.name, on_success="batch_in", options={})},
        transforms=wired_transforms,
        sinks=sinks,
        aggregations={"eof_sum": (as_transform(transform), agg_settings)},
        gates=[],
    )
    agg_node_id = graph.get_aggregation_id_map()[AggregationName("eof_sum")]
    transform.node_id = agg_node_id

    config = PipelineConfig(
        sources={"primary": as_source(source)},
        # Regular transforms must retain their graph sequence before the
        # graph-confirmed aggregation plugin, whose node_id is pre-assigned.
        transforms=([as_transform(downstream)] if downstream is not None else []) + [as_transform(transform)],
        sinks=sinks,
        aggregation_settings={agg_node_id: agg_settings},
    )
    return config, graph


@pytest.mark.timeout(120)
class TestFlushOutputJournalDurability:
    """F1/D6: the out-of-claim flush output is journal-durable before the sink write."""

    def test_timeout_flush_output_is_journal_durable_before_sink_write(self, tmp_path: Any) -> None:
        """A timeout/EOF flush output survives a sink-write crash via its PENDING_SINK row.

        Drives the out-of-claim flush arm (``handle_timeout_flush``, trigger
        END_OF_SOURCE — the same arm TIMEOUT flushes take) through a sink
        write that crashes. The atomic ``complete_barrier`` transition must
        have left, in ONE journal transaction:

        - every consumed input token's BLOCKED row TERMINAL, and
        - the emitted aggregate token's PENDING_SINK row on the node_id-NULL
          terminal lane, under the emitted token's REAL token_id —

        so there is no observable state where the inputs are consumed and the
        output is absent. Resume then delivers the output from the journal
        WITHOUT re-running the batch transform or re-invoking the source.
        """
        from elspeth.core.payload_store import FilesystemPayloadStore

        db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
        payload_store = FilesystemPayloadStore(tmp_path / "payloads")
        checkpoint_mgr = CheckpointManager(db)
        checkpoint_config = RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row"))

        source = _LoadCountingSource([{"value": 10}, {"value": 20}, {"value": 30}], on_success="batch_in")
        transform = _SumBatchTransform()
        output_sink = _FailOnceSink("output")
        config, graph = _build_eof_aggregation_pipeline(source, transform, output_sink)

        orchestrator = Orchestrator(
            db=db,
            checkpoint_manager=checkpoint_mgr,
            checkpoint_config=checkpoint_config,
        )

        with pytest.raises(RuntimeError, match="injected sink write crash"):
            orchestrator.run(config, graph=graph, payload_store=payload_store)

        # The flush ran exactly once and nothing reached the sink.
        assert transform.batch_calls == 1
        assert output_sink.results == []

        with db.connection() as conn:
            run_id = str(conn.execute(select(batches_table.c.run_id)).scalars().first())
            consumed_token_ids = set(
                conn.execute(
                    select(batch_members_table.c.token_id)
                    .join(batches_table, batch_members_table.c.batch_id == batches_table.c.batch_id)
                    .where(batches_table.c.run_id == run_id)
                )
                .scalars()
                .all()
            )
            journal = conn.execute(
                select(
                    token_work_items_table.c.token_id,
                    token_work_items_table.c.status,
                    token_work_items_table.c.node_id,
                    token_work_items_table.c.pending_sink_name,
                ).where(token_work_items_table.c.run_id == run_id)
            ).all()

        assert len(consumed_token_ids) == 3
        statuses_by_token = {row.token_id: row.status for row in journal}

        # Consumed inputs: TERMINAL — and emphatically NOT still blocked.
        for token_id in consumed_token_ids:
            assert statuses_by_token[token_id] == "terminal", f"consumed input {token_id} is {statuses_by_token[token_id]!r}"

        # The emitted aggregate: exactly one PENDING_SINK row, node_id-NULL
        # terminal lane, real (new) token_id, sink-handoff metadata present.
        pending_rows = [row for row in journal if row.status == "pending_sink"]
        assert len(pending_rows) == 1, f"expected exactly one durable flush output, got {pending_rows!r}"
        emitted = pending_rows[0]
        assert emitted.node_id is None
        assert emitted.pending_sink_name == "output"
        assert emitted.token_id not in consumed_token_ids

        # No state where inputs are consumed and the output is absent:
        # nothing remains blocked at the barrier.
        assert not [row for row in journal if row.status == "blocked"]

        # A real replacement process may take over an external-effect lease
        # only after the crashed worker's lease expires.  The injected
        # RuntimeError unwinds in-process, so advance that crash-recovery
        # boundary explicitly instead of making resume steal a live lease.
        expired_at = datetime.now(UTC) - timedelta(seconds=1)
        with db.write_connection() as conn:
            expired = conn.execute(
                update(sink_effects_table)
                .where(
                    sink_effects_table.c.run_id == run_id,
                    sink_effects_table.c.state == "in_flight",
                )
                .values(
                    lease_heartbeat_at=expired_at - timedelta(seconds=1),
                    lease_expires_at=expired_at,
                )
            )
        assert expired.rowcount == 1

        # ── Resume: the journal-durable output reaches the sink without
        # re-running the transform or the source.
        recovery = RecoveryManager(db, checkpoint_mgr)
        check = recovery.can_resume(run_id, graph)
        assert check.can_resume, f"Expected resumable run, got: {check.reason}"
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
        assert transform.batch_calls == 1, "resume must deliver the journal-durable output, not re-run the flush"
        assert source.load_invocations == 1, "resume must not re-invoke the source plugin"

        with db.connection() as conn:
            work_statuses = (
                conn.execute(select(token_work_items_table.c.status).where(token_work_items_table.c.run_id == run_id)).scalars().all()
            )
        assert work_statuses
        assert set(work_statuses) <= {"terminal"}

    def test_non_sink_flush_atomic_ready_child_reconciles_in_process(self, tmp_path: Any) -> None:
        """The live continuation loop reconciles the READY row instead of duplicating it."""
        from elspeth.core.payload_store import FilesystemPayloadStore

        db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
        source = _LoadCountingSource([{"value": 10}, {"value": 20}, {"value": 30}], on_success="batch_in")
        batch_transform = _SumBatchTransform()
        downstream = _CountingPassTransform()
        output_sink = CollectSink("output")
        config, graph = _build_eof_aggregation_pipeline(source, batch_transform, output_sink, downstream)
        downstream_node_id = graph.get_transform_id_map()[0]

        result = Orchestrator(db).run(
            config,
            graph=graph,
            payload_store=FilesystemPayloadStore(tmp_path / "payloads"),
        )

        assert result.status == RunStatus.COMPLETED
        assert output_sink.results == [{"value": 60, "count": 3}]
        assert downstream.process_calls == 1
        assert batch_transform.batch_calls == 1
        assert source.load_invocations == 1

        with db.connection() as conn:
            journal = conn.execute(
                select(
                    token_work_items_table.c.node_id,
                    token_work_items_table.c.status,
                ).where(token_work_items_table.c.run_id == result.run_id)
            ).all()
        assert len([row for row in journal if row.node_id == downstream_node_id]) == 1
        assert {row.status for row in journal} <= {"terminal"}

    def test_non_sink_flush_crash_after_barrier_completion_resumes_child_exactly_once(
        self,
        tmp_path: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A crash after TS-15 cannot lose a non-sink aggregation continuation."""
        import elspeth.engine.orchestrator.aggregation as aggregation_runtime
        from elspeth.core.payload_store import FilesystemPayloadStore

        db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
        payload_store = FilesystemPayloadStore(tmp_path / "payloads")
        checkpoint_mgr = CheckpointManager(db)
        checkpoint_config = RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row"))

        source = _LoadCountingSource([{"value": 10}, {"value": 20}, {"value": 30}], on_success="batch_in")
        batch_transform = _SumBatchTransform()
        downstream = _CountingPassTransform()
        output_sink = CollectSink("output")
        config, graph = _build_eof_aggregation_pipeline(source, batch_transform, output_sink, downstream)
        downstream_node_id = graph.get_transform_id_map()[0]

        orchestrator = Orchestrator(
            db=db,
            checkpoint_manager=checkpoint_mgr,
            checkpoint_config=checkpoint_config,
        )

        real_process_flush_results = aggregation_runtime._process_flush_results

        def crash_before_continuation(*args: Any, **kwargs: Any) -> None:
            work_items = args[1]
            assert len(work_items) == 1
            assert work_items[0].current_node_id == downstream_node_id
            raise RuntimeError("injected crash after aggregation barrier completion")

        monkeypatch.setattr(aggregation_runtime, "_process_flush_results", crash_before_continuation)
        with pytest.raises(RuntimeError, match="injected crash after aggregation barrier completion"):
            orchestrator.run(config, graph=graph, payload_store=payload_store)
        monkeypatch.setattr(aggregation_runtime, "_process_flush_results", real_process_flush_results)

        assert source.load_invocations == 1
        assert batch_transform.batch_calls == 1
        assert downstream.process_calls == 0
        assert output_sink.results == []

        with db.connection() as conn:
            run_id = str(conn.execute(select(batches_table.c.run_id)).scalars().first())
            journal = conn.execute(
                select(
                    token_work_items_table.c.token_id,
                    token_work_items_table.c.node_id,
                    token_work_items_table.c.status,
                ).where(token_work_items_table.c.run_id == run_id)
            ).all()

        ready_rows = [row for row in journal if row.status == "ready"]
        assert len(ready_rows) == 1
        assert ready_rows[0].node_id == downstream_node_id
        assert len([row for row in journal if row.status == "terminal"]) == 3
        assert not [row for row in journal if row.status == "blocked"]

        recovery = RecoveryManager(db, checkpoint_mgr)
        check = recovery.can_resume(run_id, graph)
        assert check.can_resume, f"Expected resumable run, got: {check.reason}"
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
        assert downstream.process_calls == 1
        assert batch_transform.batch_calls == 1, "resume must not re-run the completed aggregation flush"
        assert source.load_invocations == 1, "resume must not re-invoke the source plugin"

        with db.connection() as conn:
            work_statuses = (
                conn.execute(select(token_work_items_table.c.status).where(token_work_items_table.c.run_id == run_id)).scalars().all()
            )
        assert work_statuses
        assert set(work_statuses) <= {"terminal"}

    def test_committed_transform_result_before_barrier_completion_resumes_without_replay(
        self,
        tmp_path: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A committed aggregate child closes its stranded BLOCKED inputs on resume.

        This is the residual crash image between transform-mode output routing
        and ``complete_barrier``: the batch/node result, expanded child token,
        and BATCH_CONSUMED input outcomes are durable, while every scheduler
        input remains BLOCKED and no READY/PENDING_SINK continuation exists.
        Resume must continue from the persisted child payload without invoking
        the aggregation transform again.
        """
        from elspeth.core.payload_store import FilesystemPayloadStore
        from elspeth.engine.processor import RowProcessor

        db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
        payload_store = FilesystemPayloadStore(tmp_path / "payloads")
        checkpoint_mgr = CheckpointManager(db)
        checkpoint_config = RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row"))

        source = _LoadCountingSource([{"value": 10}, {"value": 20}, {"value": 30}], on_success="batch_in")
        transform = _SumBatchTransform()
        output_sink = CollectSink("output")
        config, graph = _build_eof_aggregation_pipeline(source, transform, output_sink)

        real_complete_aggregation_flush = RowProcessor._complete_aggregation_flush

        def crash_before_barrier_completion(
            self: RowProcessor,
            node_id: NodeID,
            results: tuple[Any, ...],
            buffered_tokens: list[Any],
            child_items: list[Any],
            *,
            batch_id: str,
            members_terminate: bool,
        ) -> tuple[tuple[Any, ...], frozenset[str]]:
            del self, node_id, results, buffered_tokens, child_items, batch_id, members_terminate
            raise RuntimeError("injected crash before aggregation barrier completion")

        monkeypatch.setattr(RowProcessor, "_complete_aggregation_flush", crash_before_barrier_completion)
        orchestrator = Orchestrator(
            db=db,
            checkpoint_manager=checkpoint_mgr,
            checkpoint_config=checkpoint_config,
        )

        with pytest.raises(RuntimeError, match="injected crash before aggregation barrier completion"):
            orchestrator.run(config, graph=graph, payload_store=payload_store)
        monkeypatch.setattr(RowProcessor, "_complete_aggregation_flush", real_complete_aggregation_flush)

        assert transform.batch_calls == 1
        assert output_sink.results == []

        with db.connection() as conn:
            run_id = str(conn.execute(select(batches_table.c.run_id)).scalars().one())
            batch = conn.execute(select(batches_table.c.batch_id, batches_table.c.status).where(batches_table.c.run_id == run_id)).one()
            consumed_ids = set(
                conn.execute(
                    select(token_outcomes_table.c.token_id)
                    .where(token_outcomes_table.c.run_id == run_id)
                    .where(token_outcomes_table.c.path == "batch_consumed")
                    .where(token_outcomes_table.c.completed == 1)
                )
                .scalars()
                .all()
            )
            blocked_ids = set(
                conn.execute(
                    select(token_work_items_table.c.token_id)
                    .where(token_work_items_table.c.run_id == run_id)
                    .where(token_work_items_table.c.status == "blocked")
                )
                .scalars()
                .all()
            )
            expanded_children = conn.execute(
                select(tokens_table.c.token_id, tokens_table.c.token_data_ref)
                .where(tokens_table.c.run_id == run_id)
                .where(
                    tokens_table.c.token_id.in_(
                        select(token_lineage_frames_table.c.token_id)
                        .where(token_lineage_frames_table.c.run_id == run_id)
                        .where(token_lineage_frames_table.c.kind == "expand")
                    )
                )
            ).all()
            continuations = conn.execute(
                select(token_work_items_table.c.token_id)
                .where(token_work_items_table.c.run_id == run_id)
                .where(token_work_items_table.c.status.in_(("ready", "pending_sink")))
            ).all()

        assert batch.status == "completed"
        assert len(consumed_ids) == 3
        assert blocked_ids == consumed_ids
        assert len(expanded_children) == 1
        assert expanded_children[0].token_data_ref is not None
        assert continuations == []

        recovery = RecoveryManager(db, checkpoint_mgr)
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
        assert transform.batch_calls == 1, "resume must use the committed aggregate child, not replay the transform"
        assert source.load_invocations == 1

        with db.connection() as conn:
            remaining_statuses = conn.execute(
                select(token_work_items_table.c.status).where(token_work_items_table.c.run_id == run_id)
            ).scalars()
        assert set(remaining_statuses) <= {"terminal"}

    def test_committed_result_before_expansion_resumes_without_plugin_replay(
        self,
        tmp_path: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A durable result receipt closes death after node/batch completion.

        The injected failure runs after ``execute_flush`` has completed the
        aggregation node and batch but before transform-mode routing creates
        any expanded child. Resume must materialize the persisted output and
        complete the barrier without invoking either source or plugin again.
        """
        from elspeth.core.payload_store import FilesystemPayloadStore
        from elspeth.engine.executors.aggregation import AggregationExecutor

        db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
        payload_store = FilesystemPayloadStore(tmp_path / "payloads")
        checkpoint_mgr = CheckpointManager(db)
        checkpoint_config = RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row"))
        source = _LoadCountingSource([{"value": 10}, {"value": 20}, {"value": 30}], on_success="batch_in")
        transform = _SumBatchTransform()
        output_sink = CollectSink("output")
        config, graph = _build_eof_aggregation_pipeline(source, transform, output_sink)
        orchestrator = Orchestrator(db=db, checkpoint_manager=checkpoint_mgr, checkpoint_config=checkpoint_config)

        real_execute_flush = AggregationExecutor.execute_flush

        def crash_before_output_routing(self: AggregationExecutor, *args: Any, **kwargs: Any) -> None:
            real_execute_flush(self, *args, **kwargs)
            raise RuntimeError("injected crash before aggregation output routing")

        monkeypatch.setattr(AggregationExecutor, "execute_flush", crash_before_output_routing)
        with pytest.raises(RuntimeError, match="injected crash before aggregation output routing"):
            orchestrator.run(config, graph=graph, payload_store=payload_store)
        monkeypatch.setattr(AggregationExecutor, "execute_flush", real_execute_flush)

        with db.connection() as conn:
            run_id = str(conn.execute(select(batches_table.c.run_id)).scalars().one())
            assert conn.execute(select(batches_table.c.status)).scalar_one() == "completed"
            assert (
                conn.execute(
                    select(token_lineage_frames_table.c.token_id)
                    .where(token_lineage_frames_table.c.run_id == run_id)
                    .where(token_lineage_frames_table.c.kind == "expand")
                ).all()
                == []
            )

        recovery = RecoveryManager(db, checkpoint_mgr)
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
        assert transform.batch_calls == 1
        assert source.load_invocations == 1

    @pytest.mark.parametrize(
        ("output_mode", "mixed_quarantine"),
        [("transform", False), ("transform", True), ("passthrough", False)],
    )
    def test_committed_empty_result_before_routing_resumes_without_plugin_replay(
        self,
        tmp_path: Any,
        monkeypatch: pytest.MonkeyPatch,
        output_mode: str,
        mixed_quarantine: bool,
    ) -> None:
        """An intentional zero-row result is durable in both output modes."""
        from elspeth.core.payload_store import FilesystemPayloadStore
        from elspeth.engine.executors.aggregation import AggregationExecutor

        db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
        payload_store = FilesystemPayloadStore(tmp_path / "payloads")
        checkpoint_mgr = CheckpointManager(db)
        source = _LoadCountingSource([{"value": 10}, {"value": 20}], on_success="batch_in")
        transform = _MixedEmptyBatchTransform() if mixed_quarantine else _EmptyBatchTransform()
        output_sink = CollectSink("output")
        config, graph = _build_eof_aggregation_pipeline(source, transform, output_sink, output_mode=output_mode)
        orchestrator = Orchestrator(
            db=db,
            checkpoint_manager=checkpoint_mgr,
            checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
        )
        real_execute_flush = AggregationExecutor.execute_flush

        def crash_before_output_routing(self: AggregationExecutor, *args: Any, **kwargs: Any) -> None:
            real_execute_flush(self, *args, **kwargs)
            raise RuntimeError("injected crash before empty aggregation routing")

        monkeypatch.setattr(AggregationExecutor, "execute_flush", crash_before_output_routing)
        with pytest.raises(RuntimeError, match="injected crash before empty aggregation routing"):
            orchestrator.run(config, graph=graph, payload_store=payload_store)
        monkeypatch.setattr(AggregationExecutor, "execute_flush", real_execute_flush)

        with db.connection() as conn:
            run_id = str(conn.execute(select(batches_table.c.run_id)).scalars().one())
            receipt = conn.execute(select(aggregation_results_table)).mappings().one()
            member_actions = tuple(
                conn.execute(
                    select(aggregation_result_members_table.c.action).order_by(aggregation_result_members_table.c.ordinal)
                ).scalars()
            )
            output_refs = tuple(conn.execute(select(aggregation_result_outputs_table.c.token_data_ref)).scalars())
        assert receipt["output_mode"] == output_mode
        assert receipt["output_shape"] == "empty"
        assert receipt["expansion_parent_token_id"] is None
        assert member_actions == (("drop_filtered", "quarantine") if mixed_quarantine else ("drop_filtered", "drop_filtered"))
        assert output_refs == ()

        resume_point = RecoveryManager(db, checkpoint_mgr).get_resume_point(run_id, graph)
        assert resume_point is not None
        resumed = orchestrator.resume(
            resume_point=resume_point,
            config=config,
            graph=graph,
            payload_store=payload_store,
        )

        assert resumed.status is (RunStatus.COMPLETED_WITH_FAILURES if mixed_quarantine else RunStatus.COMPLETED)
        assert output_sink.results == []
        assert transform.batch_calls == 1
        assert source.load_invocations == 1
        with db.connection() as conn:
            terminal_pairs = set(
                conn.execute(
                    select(token_outcomes_table.c.outcome, token_outcomes_table.c.path)
                    .where(token_outcomes_table.c.run_id == run_id)
                    .where(token_outcomes_table.c.completed == 1)
                ).all()
            )
        assert terminal_pairs == (
            {("success", "filter_dropped"), ("failure", "quarantined_at_source")} if mixed_quarantine else {("success", "filter_dropped")}
        )

    @pytest.mark.parametrize("duplicate_annotation", [False, True], ids=["enrichment", "duplicate-admission"])
    def test_committed_passthrough_result_before_routing_resumes_without_plugin_replay(
        self,
        tmp_path: Any,
        monkeypatch: pytest.MonkeyPatch,
        duplicate_annotation: bool,
    ) -> None:
        """Passthrough rows and same-token continuation survive pre-routing death."""
        from elspeth.core.payload_store import FilesystemPayloadStore
        from elspeth.engine.executors.aggregation import AggregationExecutor
        from elspeth.plugins.transforms.batch_duplicate_annotator import BatchDuplicateAnnotator

        db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
        payload_store = FilesystemPayloadStore(tmp_path / "payloads")
        checkpoint_mgr = CheckpointManager(db)
        source_rows = (
            [{"value": "same"}, {"value": "same"}, {"value": "unrelated"}] if duplicate_annotation else [{"value": 10}, {"value": 20}]
        )
        source = _LoadCountingSource(source_rows, on_success="batch_in")
        transform = (
            BatchDuplicateAnnotator({"schema": {"mode": "observed"}, "rules": [{"name": "repeated", "cells": [{"field": "value"}]}]})
            if duplicate_annotation
            else _EnrichingPassthroughBatchTransform()
        )
        batch_calls = []
        real_process = transform.process

        def count_real_process(*args: Any, **kwargs: Any) -> TransformResult:
            batch_calls.append(True)
            return real_process(*args, **kwargs)

        monkeypatch.setattr(transform, "process", count_real_process)
        output_sink = CollectSink("output")
        config, graph = _build_eof_aggregation_pipeline(
            source, transform, output_sink, output_mode="passthrough", eof_only=duplicate_annotation
        )
        orchestrator = Orchestrator(
            db=db,
            checkpoint_manager=checkpoint_mgr,
            checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
        )
        real_execute_flush = AggregationExecutor.execute_flush

        def crash_before_output_routing(self: AggregationExecutor, *args: Any, **kwargs: Any) -> None:
            real_execute_flush(self, *args, **kwargs)
            raise RuntimeError("injected crash before passthrough aggregation routing")

        monkeypatch.setattr(AggregationExecutor, "execute_flush", crash_before_output_routing)
        with pytest.raises(RuntimeError, match="injected crash before passthrough aggregation routing"):
            orchestrator.run(config, graph=graph, payload_store=payload_store)
        monkeypatch.setattr(AggregationExecutor, "execute_flush", real_execute_flush)

        with db.connection() as conn:
            run_id = str(conn.execute(select(batches_table.c.run_id)).scalars().one())
            input_token_ids = tuple(
                conn.execute(
                    select(batch_members_table.c.token_id)
                    .join(batches_table, batch_members_table.c.batch_id == batches_table.c.batch_id)
                    .where(batches_table.c.run_id == run_id)
                    .order_by(batch_members_table.c.ordinal)
                ).scalars()
            )
            receipt = conn.execute(select(aggregation_results_table)).mappings().one()
            member_actions = tuple(
                conn.execute(
                    select(aggregation_result_members_table.c.action).order_by(aggregation_result_members_table.c.ordinal)
                ).scalars()
            )
            output_refs = tuple(
                conn.execute(
                    select(aggregation_result_outputs_table.c.token_data_ref).order_by(aggregation_result_outputs_table.c.ordinal)
                ).scalars()
            )
        assert receipt["output_mode"] == "passthrough"
        assert receipt["output_shape"] == "multi"
        assert receipt["expansion_parent_token_id"] is None
        assert member_actions == ("continue_passthrough",) * len(source_rows)
        assert len(output_refs) == len(source_rows)

        resume_point = RecoveryManager(db, checkpoint_mgr).get_resume_point(run_id, graph)
        assert resume_point is not None
        resumed = orchestrator.resume(
            resume_point=resume_point,
            config=config,
            graph=graph,
            payload_store=payload_store,
        )

        assert resumed.status is RunStatus.COMPLETED
        if duplicate_annotation:
            cause = '[{"rule":"repeated","field":"value","category":"duplicate"}]'
            assert output_sink.results == [
                {"value": "same", "duplicates_valid": False, "duplicates_causes": cause},
                {"value": "same", "duplicates_valid": False, "duplicates_causes": cause},
                {"value": "unrelated", "duplicates_valid": True, "duplicates_causes": "[]"},
            ]
        else:
            assert output_sink.results == [
                {"value": 10, "batch_enriched": True},
                {"value": 20, "batch_enriched": True},
            ]
        assert len(batch_calls) == 1
        assert source.load_invocations == 1
        with db.connection() as conn:
            sink_token_ids = tuple(
                conn.execute(
                    select(token_work_items_table.c.token_id)
                    .where(token_work_items_table.c.run_id == run_id)
                    .where(token_work_items_table.c.pending_sink_name == "output")
                    .order_by(token_work_items_table.c.token_id)
                ).scalars()
            )
        assert sink_token_ids == tuple(sorted(input_token_ids))


class _QuarantiningCopyBatchTransform(_SumBatchTransform):
    """Pass-through TRANSFORM-mode batch: copies each row, quarantines rows with ``n == 0``.

    ``drop_field`` makes it strip that field from every copy — a plugin bug the
    flush cross-check must catch when every emitting input carried the field.
    """

    name = "quarantining_copy_batch"
    determinism = Determinism.DETERMINISTIC
    passes_through_input = True

    def __init__(self, *, drop_field: str | None = None) -> None:
        super().__init__()
        self._drop_field = drop_field

    def process(self, row: PipelineRow | list[PipelineRow], ctx: Any) -> TransformResult:
        if isinstance(row, list):
            self.batch_calls += 1
            quarantined = [index for index, item in enumerate(row) if item.get("n") == 0]
            contract = SchemaContract(
                mode="OBSERVED",
                fields=tuple(
                    FieldContract(normalized_name=name, original_name=name, python_type=object, required=False, source="inferred")
                    for name in ("id", "tag")
                ),
                locked=True,
            )
            copies = tuple(
                PipelineRow({key: value for key, value in item.to_dict().items() if key != self._drop_field}, contract)
                for index, item in enumerate(row)
                if index not in quarantined
            )
            return TransformResult.success_multi(
                copies,
                success_reason={"action": "copy_batch", "metadata": {"quarantined_indices": quarantined}},
            )
        return TransformResult.success(row, success_reason={"action": "buffer"})


@pytest.mark.timeout(120)
class TestCommittedOutputResumeExcludesInBatchQuarantine:
    """The resume re-check of a committed aggregation output applies the live rule.

    ``_prepare_committed_aggregation_output`` rebuilds the result's
    ``quarantined_indices`` from the receipt's QUARANTINE members and re-runs
    ``_cross_check_flush_output``: the TRANSFORM intersection excludes inputs
    quarantined in-batch, so a quarantined row lacking ``tag`` neither excuses a
    receipt whose outputs dropped ``tag`` nor trips an honest one (ADR-009
    2026-09-26 note).
    """

    def _crash_after_committed_output(
        self,
        tmp_path: Any,
        monkeypatch: pytest.MonkeyPatch,
        transform: _QuarantiningCopyBatchTransform,
        *,
        bypass_live_check: bool,
    ) -> tuple[LandscapeDB, CheckpointManager, Orchestrator, PipelineConfig, ExecutionGraph, CollectSink, Any, str]:
        from elspeth.core.payload_store import FilesystemPayloadStore
        from elspeth.engine.executors.aggregation import AggregationExecutor
        from elspeth.engine.processor import RowProcessor

        db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
        payload_store = FilesystemPayloadStore(tmp_path / "payloads")
        checkpoint_mgr = CheckpointManager(db)
        # Row 3 is quarantined in-batch (n == 0) and lacks 'tag'.
        source = _LoadCountingSource([{"id": 1, "tag": "x"}, {"id": 2, "tag": "y"}, {"id": 3, "n": 0}], on_success="batch_in")
        output_sink = CollectSink("output")
        config, graph = _build_eof_aggregation_pipeline(source, transform, output_sink)
        orchestrator = Orchestrator(
            db=db,
            checkpoint_manager=checkpoint_mgr,
            checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
        )
        real_execute_flush = AggregationExecutor.execute_flush
        real_cross_check = RowProcessor._cross_check_flush_output

        def crash_before_output_routing(self: AggregationExecutor, *args: Any, **kwargs: Any) -> None:
            real_execute_flush(self, *args, **kwargs)
            raise RuntimeError("injected crash before aggregation output routing")

        monkeypatch.setattr(AggregationExecutor, "execute_flush", crash_before_output_routing)
        if bypass_live_check:
            # Simulates a receipt the live check did not refuse — e.g. one
            # committed by the pre-fix engine, whose all-token intersection
            # ({id}) accepted the dropped 'tag'. The run crashes before routing,
            # so the returned set is never consumed.
            monkeypatch.setattr(RowProcessor, "_cross_check_flush_output", lambda self, fctx, result, **kwargs: frozenset())
        with pytest.raises(RuntimeError, match="injected crash before aggregation output routing"):
            orchestrator.run(config, graph=graph, payload_store=payload_store)
        monkeypatch.setattr(AggregationExecutor, "execute_flush", real_execute_flush)
        monkeypatch.setattr(RowProcessor, "_cross_check_flush_output", real_cross_check)

        with db.connection() as conn:
            run_id = str(conn.execute(select(batches_table.c.run_id)).scalars().one())
            member_actions = tuple(
                conn.execute(
                    select(aggregation_result_members_table.c.action).order_by(aggregation_result_members_table.c.ordinal)
                ).scalars()
            )
        assert member_actions == ("consume_batch", "consume_batch", "quarantine")
        return db, checkpoint_mgr, orchestrator, config, graph, output_sink, payload_store, run_id

    def test_honest_committed_output_with_a_quarantined_non_carrier_resumes(self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        transform = _QuarantiningCopyBatchTransform()
        db, checkpoint_mgr, orchestrator, config, graph, output_sink, payload_store, run_id = self._crash_after_committed_output(
            tmp_path, monkeypatch, transform, bypass_live_check=False
        )

        resume_point = RecoveryManager(db, checkpoint_mgr).get_resume_point(run_id, graph)
        assert resume_point is not None
        resumed = orchestrator.resume(resume_point=resume_point, config=config, graph=graph, payload_store=payload_store)

        assert resumed.status is RunStatus.COMPLETED_WITH_FAILURES
        assert output_sink.results == [{"id": 1, "tag": "x"}, {"id": 2, "tag": "y"}]
        assert transform.batch_calls == 1
        with db.connection() as conn:
            terminal_counts = dict(
                conn.execute(
                    select(token_outcomes_table.c.path, func.count())
                    .where(token_outcomes_table.c.run_id == run_id)
                    .where(token_outcomes_table.c.completed == 1)
                    .group_by(token_outcomes_table.c.path)
                ).all()
            )
            token_ids = set(conn.execute(select(tokens_table.c.token_id).where(tokens_table.c.run_id == run_id)).scalars())
            terminal_token_ids = list(
                conn.execute(
                    select(token_outcomes_table.c.token_id)
                    .where(token_outcomes_table.c.run_id == run_id)
                    .where(token_outcomes_table.c.completed == 1)
                ).scalars()
            )
        assert terminal_counts == {"quarantined_at_source": 1, "batch_consumed": 2, "default_flow": 2}
        assert sorted(terminal_token_ids) == sorted(token_ids), "every token reaches exactly one terminal outcome"

    def test_committed_output_that_dropped_a_field_every_emitting_input_carried_is_refused_on_resume(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from elspeth.contracts.errors import PassThroughContractViolation

        transform = _QuarantiningCopyBatchTransform(drop_field="tag")
        db, checkpoint_mgr, orchestrator, config, graph, output_sink, payload_store, run_id = self._crash_after_committed_output(
            tmp_path, monkeypatch, transform, bypass_live_check=True
        )

        resume_point = RecoveryManager(db, checkpoint_mgr).get_resume_point(run_id, graph)
        assert resume_point is not None
        with pytest.raises(PassThroughContractViolation) as exc_info:
            orchestrator.resume(resume_point=resume_point, config=config, graph=graph, payload_store=payload_store)

        assert exc_info.value.divergence_set == frozenset({"tag"})
        assert output_sink.results == []
        assert transform.batch_calls == 1, "resume re-checks the committed output; it never replays the plugin"


class _FailBatchTransform(BaseTransform):
    """Batch transform that FAILS its EOF flush by returning an error-status result.

    Returning (not raising) an error TransformResult drives the failure arm of
    ``handle_timeout_flush`` (processor.py: ``result.status != "success"``),
    which applies the aggregation's on_error: every member discarded
    (QUARANTINED_AT_SOURCE, written inside ``complete_barrier``) or handed to
    the named sink (PENDING_SINK, same transaction).
    """

    name = "fail_batch"
    determinism = Determinism.DETERMINISTIC
    input_schema = _TestSchema
    output_schema = _TestSchema
    is_batch_aware = True
    on_success = "output"
    on_error = "discard"

    def __init__(self) -> None:
        super().__init__({"schema": {"mode": "observed"}})
        self.batch_calls = 0

    def process(self, row: PipelineRow | list[PipelineRow], ctx: Any) -> TransformResult:
        if isinstance(row, list):
            self.batch_calls += 1
            return TransformResult.error({"reason": "batch_failed", "error": "injected batch flush failure"})
        return TransformResult.success(row, success_reason={"action": "buffer"})


@pytest.mark.timeout(120)
class TestFailedFlushReconcile:
    """ADR-030 §E.3a (aggregation mirror, elspeth-55546a6fd6), re-derived for
    operator ruling B3.

    A flush can leave durable BLOCKED rows behind tokens that already hold a
    terminal (FAILURE, UNROUTED) outcome in exactly one way now: a Tier-1
    declaration-contract violation caught by the flush cross-check.
    ``_record_flush_violation`` writes the per-member terminals and the
    violation is re-raised, so the run dies before any journal release. The
    restore reconcile must journal-release those rows rather than brick every
    resume.

    The failed-flush arm no longer has such a window: a discarded batch's
    terminals ride the SAME ``complete_barrier`` transaction that consumes its
    BLOCKED rows (proved below), and a routed batch writes no processor-side
    terminal at all. That is why the reconcile stays scoped to (FAILURE,
    UNROUTED) and never needs the discard pair.
    """

    def test_failed_flush_crash_between_terminal_write_and_release_resumes(self, tmp_path: Any) -> None:
        """The surviving producer: terminals committed, BLOCKED rows leaked, run
        crashed. Resume reconciles instead of refusing, and completes."""
        from elspeth.contracts.errors import PassThroughContractViolation
        from elspeth.core.landscape.schema import token_outcomes_table
        from elspeth.core.payload_store import FilesystemPayloadStore
        from tests.integration.pipeline.orchestrator.test_pass_through_flush import _MisannotatedBatchDropper

        db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
        payload_store = FilesystemPayloadStore(tmp_path / "payloads")
        checkpoint_mgr = CheckpointManager(db)
        checkpoint_config = RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row"))

        source = _LoadCountingSource(
            [{"value": 10, "to_drop": 1}, {"value": 20, "to_drop": 2}, {"value": 30, "to_drop": 3}], on_success="batch_in"
        )
        transform = _MisannotatedBatchDropper()
        output_sink = CollectSink("output")
        config, graph = _build_eof_aggregation_pipeline(source, transform, output_sink)
        orchestrator = Orchestrator(db=db, checkpoint_manager=checkpoint_mgr, checkpoint_config=checkpoint_config)

        with pytest.raises(PassThroughContractViolation):
            orchestrator.run(config, graph=graph, payload_store=payload_store)

        with db.connection() as conn:
            run_id = str(conn.execute(select(token_outcomes_table.c.run_id)).scalars().first())
            terminal_failures = (
                conn.execute(
                    select(token_outcomes_table.c.token_id)
                    .where(token_outcomes_table.c.run_id == run_id)
                    .where(token_outcomes_table.c.completed == 1)
                    .where(token_outcomes_table.c.path == "unrouted")
                )
                .scalars()
                .all()
            )
            blocked_tokens = (
                conn.execute(
                    select(token_work_items_table.c.token_id)
                    .where(token_work_items_table.c.run_id == run_id)
                    .where(token_work_items_table.c.status == "blocked")
                )
                .scalars()
                .all()
            )

        assert len(terminal_failures) == 3, "the violation must terminally fail every buffered token before the crash"
        assert set(blocked_tokens) == set(terminal_failures), "the failed tokens' BLOCKED scheduler rows must have leaked"

        recovery = RecoveryManager(db, checkpoint_mgr)
        check = recovery.can_resume(run_id, graph)
        assert check.can_resume, f"Expected resumable run, got: {check.reason}"
        resume_point = recovery.get_resume_point(run_id, graph)
        assert resume_point is not None

        result = orchestrator.resume(resume_point=resume_point, config=config, graph=graph, payload_store=payload_store)

        assert result.status == RunStatus.FAILED
        assert result.rows_failed == 3
        assert output_sink.results == []
        with db.connection() as conn:
            work_statuses = (
                conn.execute(select(token_work_items_table.c.status).where(token_work_items_table.c.run_id == run_id)).scalars().all()
            )
        assert work_statuses
        assert set(work_statuses) <= {"terminal"}, f"expected all-terminal journal, got {set(work_statuses)!r}"

    def test_discarded_batch_terminals_and_release_are_one_transaction(self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        """B3: a failure INSIDE ``complete_barrier`` while it writes the discard
        terminals rolls back the BLOCKED-row release with them — there is no
        state where a member is terminal but still BLOCKED (the window the
        reconcile above exists for). The batch's FAILED verdict had already
        committed, so resume completes it without re-running the batch, and
        every member is quarantined exactly once."""
        import elspeth.core.landscape.scheduler.barrier as barrier_module
        from elspeth.core.landscape.schema import token_outcomes_table
        from elspeth.core.payload_store import FilesystemPayloadStore

        db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
        payload_store = FilesystemPayloadStore(tmp_path / "payloads")
        checkpoint_mgr = CheckpointManager(db)
        checkpoint_config = RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row"))
        source = _LoadCountingSource([{"value": 10}, {"value": 20}, {"value": 30}], on_success="batch_in")
        transform = _FailBatchTransform()
        output_sink = CollectSink("output")
        config, graph = _build_eof_aggregation_pipeline(source, transform, output_sink)
        orchestrator = Orchestrator(db=db, checkpoint_manager=checkpoint_mgr, checkpoint_config=checkpoint_config)

        real_record = barrier_module.record_terminal_outcomes_guarded
        crashed: list[bool] = []

        def _crash_once(*args: Any, **kwargs: Any) -> Any:
            if kwargs["outcomes"] and not crashed:
                crashed.append(True)
                raise RuntimeError("injected crash while writing discard terminals")
            return real_record(*args, **kwargs)

        monkeypatch.setattr(barrier_module, "record_terminal_outcomes_guarded", _crash_once)

        with pytest.raises(RuntimeError, match="injected crash while writing discard terminals"):
            orchestrator.run(config, graph=graph, payload_store=payload_store)

        with db.connection() as conn:
            run_id = str(conn.execute(select(batches_table.c.run_id)).scalars().first())
            terminals = conn.execute(
                select(token_outcomes_table.c.token_id)
                .where(token_outcomes_table.c.run_id == run_id)
                .where(token_outcomes_table.c.completed == 1)
            ).all()
            statuses = set(conn.execute(select(token_work_items_table.c.status).where(token_work_items_table.c.run_id == run_id)).scalars())
        assert terminals == [], "the rolled-back barrier must leave no terminal behind"
        assert statuses == {"blocked"}, "the rolled-back barrier must leave every member BLOCKED"

        recovery = RecoveryManager(db, checkpoint_mgr)
        resume_point = recovery.get_resume_point(run_id, graph)
        assert resume_point is not None
        result = orchestrator.resume(resume_point=resume_point, config=config, graph=graph, payload_store=payload_store)

        assert result.status == RunStatus.COMPLETED_WITH_FAILURES
        assert (result.rows_failed, result.rows_quarantined) == (3, 3)
        assert transform.batch_calls == 1, "the recorded verdict is completed, never re-run"
        with db.connection() as conn:
            assert list(conn.execute(select(batches_table.c.status).where(batches_table.c.run_id == run_id)).scalars()) == ["failed"]
            quarantined = conn.execute(
                select(token_outcomes_table.c.token_id, token_outcomes_table.c.path)
                .where(token_outcomes_table.c.run_id == run_id)
                .where(token_outcomes_table.c.completed == 1)
            ).all()
            final_statuses = set(
                conn.execute(select(token_work_items_table.c.status).where(token_work_items_table.c.run_id == run_id)).scalars()
            )
        assert len(quarantined) == len({token_id for token_id, _path in quarantined}) == 3
        assert {path for _token_id, path in quarantined} == {"quarantined_at_source"}
        assert final_statuses == {"terminal"}


@pytest.mark.timeout(120)
class TestFailedFlushRoutedToErrorSinkResume:
    """elspeth-d2e3f29d10: a failed batch routed to its on_error sink survives
    a crash in either window without routing any member twice.

    The routed arm writes (1) the batch's FAILED verdict in ONE transaction —
    per-member transform_errors, ONE DIVERT routing_event, node_state FAILED,
    batch FAILED — then (2) ONE ``complete_barrier`` handing every member
    BLOCKED -> PENDING_SINK, then (3) the sink write, which records each
    member's single terminal. The verdict is final once (1) commits: resume
    completes it and never re-runs the batch (operator ruling 2026-09-23).
    """

    @staticmethod
    def _run_until_crash(tmp_path: Any, error_sink: CollectSink) -> tuple[Any, ...]:
        from elspeth.core.payload_store import FilesystemPayloadStore

        db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
        payload_store = FilesystemPayloadStore(tmp_path / "payloads")
        checkpoint_mgr = CheckpointManager(db)
        checkpoint_config = RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row"))
        source = _LoadCountingSource([{"value": 10}, {"value": 20}, {"value": 30}], on_success="batch_in")
        transform = _FailBatchTransform()
        output_sink = CollectSink("output")
        config, graph = _build_eof_aggregation_pipeline(source, transform, output_sink, error_sink=error_sink)
        orchestrator = Orchestrator(db=db, checkpoint_manager=checkpoint_mgr, checkpoint_config=checkpoint_config)
        return db, payload_store, checkpoint_mgr, source, transform, output_sink, config, graph, orchestrator

    @staticmethod
    def _resume(db: LandscapeDB, checkpoint_mgr: CheckpointManager, orchestrator: Orchestrator, run_id: str, **kwargs: Any) -> Any:
        recovery = RecoveryManager(db, checkpoint_mgr)
        check = recovery.can_resume(run_id, kwargs["graph"])
        assert check.can_resume, f"Expected resumable run, got: {check.reason}"
        resume_point = recovery.get_resume_point(run_id, kwargs["graph"])
        assert resume_point is not None
        return orchestrator.resume(resume_point=resume_point, **kwargs)

    @staticmethod
    def _routed_audit(db: LandscapeDB, run_id: str) -> dict[str, Any]:
        from elspeth.core.landscape.schema import node_states_table, routing_events_table, transform_errors_table

        with db.connection() as conn:
            return {
                "terminals": conn.execute(
                    select(token_outcomes_table.c.token_id, token_outcomes_table.c.path, token_outcomes_table.c.sink_name)
                    .where(token_outcomes_table.c.run_id == run_id)
                    .where(token_outcomes_table.c.completed == 1)
                ).all(),
                "failed_flush_states": set(
                    conn.execute(
                        select(node_states_table.c.state_id)
                        .where(node_states_table.c.run_id == run_id)
                        .where(node_states_table.c.status == "failed")
                    ).scalars()
                ),
                "routing_state_ids": list(
                    conn.execute(select(routing_events_table.c.state_id).where(routing_events_table.c.run_id == run_id)).scalars()
                ),
                "transform_error_count": len(
                    conn.execute(select(transform_errors_table.c.error_id).where(transform_errors_table.c.run_id == run_id)).all()
                ),
                "batches": conn.execute(
                    select(batches_table.c.batch_id, batches_table.c.status).where(batches_table.c.run_id == run_id)
                ).all(),
                "work_statuses": set(
                    conn.execute(select(token_work_items_table.c.status).where(token_work_items_table.c.run_id == run_id)).scalars()
                ),
            }

    def test_crash_before_the_barrier_handoff_resumes_and_routes_each_member_once(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Crash after the executor recorded the FAILED verdict, before
        ``complete_barrier``: the members are still BLOCKED with live BUFFERED
        outcomes and no terminal. Resume completes the recorded verdict — no
        second flush, no second DIVERT, no second transform_errors row, no
        retry batch — and every member reaches the sink exactly once."""
        from elspeth.engine.processor import RowProcessor

        error_sink = CollectSink("quarantine")
        db, payload_store, checkpoint_mgr, _source, transform, output_sink, config, graph, orchestrator = self._run_until_crash(
            tmp_path, error_sink
        )
        real_complete = RowProcessor._complete_aggregation_flush
        crashed: list[bool] = []

        def _crash_once(self: RowProcessor, *args: Any, **kwargs: Any) -> Any:
            if not crashed:
                crashed.append(True)
                raise RuntimeError("injected crash before barrier handoff")
            return real_complete(self, *args, **kwargs)

        monkeypatch.setattr(RowProcessor, "_complete_aggregation_flush", _crash_once)

        with pytest.raises(RuntimeError, match="injected crash before barrier handoff"):
            orchestrator.run(config, graph=graph, payload_store=payload_store)

        with db.connection() as conn:
            run_id = str(conn.execute(select(batches_table.c.run_id)).scalars().first())
        before = self._routed_audit(db, run_id)
        assert before["terminals"] == []
        assert before["work_statuses"] == {"blocked"}
        assert len(before["routing_state_ids"]) == 1
        assert before["transform_error_count"] == 3
        assert error_sink.results == []

        result = self._resume(db, checkpoint_mgr, orchestrator, run_id, config=config, graph=graph, payload_store=payload_store)

        assert result.status == RunStatus.FAILED
        assert result.rows_routed_failure == 3
        assert transform.batch_calls == 1, "the recorded verdict is completed, never re-run"
        assert error_sink.results == [{"value": 10}, {"value": 20}, {"value": 30}], "every member written exactly once"
        assert output_sink.results == []
        after = self._routed_audit(db, run_id)
        assert sorted(after["terminals"]) == sorted((token_id, "on_error_routed", "quarantine") for token_id, _p, _s in after["terminals"])
        assert len(after["terminals"]) == len({token_id for token_id, _p, _s in after["terminals"]}) == 3
        # The one verdict's one DIVERT, on its flush state.
        assert after["routing_state_ids"] == before["routing_state_ids"]
        assert set(after["routing_state_ids"]) <= after["failed_flush_states"]
        # The verdict is final: no retry batch was ever minted for it.
        assert [status for _batch_id, status in after["batches"]] == ["failed"]
        assert after["transform_error_count"] == 3
        assert after["work_statuses"] == {"terminal"}

    def test_crash_after_the_barrier_handoff_delivers_the_pending_rows_without_replay(self, tmp_path: Any) -> None:
        """Crash in the sink write after ``complete_barrier``: every member is a
        durable PENDING_SINK handoff carrying the batch reason's hash. Resume
        delivers them from the journal with the ORIGINAL error hash, never
        re-runs the flush, and the FAILED batch's resume retry stays inert."""
        from elspeth.engine._error_hash import compute_error_hash

        error_sink = _FailOnceSink("quarantine")
        db, payload_store, checkpoint_mgr, _source, transform, output_sink, config, graph, orchestrator = self._run_until_crash(
            tmp_path, error_sink
        )

        with pytest.raises(RuntimeError, match="injected sink write crash"):
            orchestrator.run(config, graph=graph, payload_store=payload_store)

        with db.connection() as conn:
            run_id = str(conn.execute(select(batches_table.c.run_id)).scalars().first())
            pending = conn.execute(
                select(token_work_items_table.c.pending_path, token_work_items_table.c.pending_error_hash)
                .where(token_work_items_table.c.run_id == run_id)
                .where(token_work_items_table.c.status == "pending_sink")
            ).all()
        expected_hash = compute_error_hash(
            canonical_json({"reason": "batch_failed", "error": "injected batch flush failure"}), exception_type="TransformError"
        )
        assert pending == [("on_error_routed", expected_hash)] * 3
        assert transform.batch_calls == 1

        expired_at = datetime.now(UTC) - timedelta(seconds=1)
        with db.write_connection() as conn:
            expired = conn.execute(
                update(sink_effects_table)
                .where(sink_effects_table.c.run_id == run_id, sink_effects_table.c.state == "in_flight")
                .values(lease_heartbeat_at=expired_at - timedelta(seconds=1), lease_expires_at=expired_at)
            )
        assert expired.rowcount == 1

        result = self._resume(db, checkpoint_mgr, orchestrator, run_id, config=config, graph=graph, payload_store=payload_store)

        assert result.status == RunStatus.FAILED
        assert transform.batch_calls == 1, "resume must deliver the journal-durable handoffs, not re-run the flush"
        assert error_sink.results == [{"value": 10}, {"value": 20}, {"value": 30}]
        assert output_sink.results == []
        after = self._routed_audit(db, run_id)
        assert len(after["terminals"]) == len({token_id for token_id, _p, _s in after["terminals"]}) == 3
        assert {(path, sink) for _t, path, sink in after["terminals"]} == {("on_error_routed", "quarantine")}
        # A recorded FAILED verdict is final, so handle_incomplete_batches never
        # retries it: no inert DRAFT retry batch is minted on resume (it was,
        # before the C4 unit of elspeth-5887fb7928; that DRAFT was once
        # attributed here to elspeth-35d03f1f28, whose subject is instead a
        # copied-membership mismatch after a partial failed terminalisation).
        assert [status for _batch_id, status in after["batches"]] == ["failed"]
        assert len(after["routing_state_ids"]) == 1, "no second flush attempt, so no second DIVERT"
        assert after["transform_error_count"] == 3
        assert after["work_statuses"] == {"terminal"}
        with db.connection() as conn:
            outcome_hashes = set(
                conn.execute(
                    select(token_outcomes_table.c.error_hash)
                    .where(token_outcomes_table.c.run_id == run_id)
                    .where(token_outcomes_table.c.completed == 1)
                ).scalars()
            )
        assert outcome_hashes == {expected_hash}


# =============================================================================
# Batch-machinery recovery (synthetic, journal-era signatures)
# =============================================================================


class TestAggregationRecoveryIntegration:
    """Crash-recovery batch machinery: find, fail, retry, preserve order."""

    @pytest.fixture
    def test_env(self, tmp_path: Path) -> dict[str, Any]:
        """Set up complete test environment."""
        db = LandscapeDB(f"sqlite:///{tmp_path}/test.db")
        checkpoint_mgr = CheckpointManager(db)
        recovery_mgr = RecoveryManager(db, checkpoint_mgr)
        factory = make_factory(db)

        return {
            "db": db,
            "checkpoint_manager": checkpoint_mgr,
            "recovery_manager": recovery_mgr,
            "factory": factory,
        }

    @pytest.fixture
    def mock_graph(self) -> ExecutionGraph:
        """Create a minimal mock graph for aggregation recovery tests."""
        graph = ExecutionGraph()
        schema_config = {"schema": {"mode": "observed"}}
        agg_config = {
            "trigger": {"count": 1},
            "output_mode": "transform",
            "options": {"schema": {"mode": "observed"}},
            "schema": {"mode": "observed"},
        }
        graph.add_node("source", node_type=NodeType.SOURCE, plugin_name="test", config=schema_config)
        graph.add_node("sum_aggregator", node_type=NodeType.AGGREGATION, plugin_name="test", config=agg_config)
        graph.add_node("count_aggregator", node_type=NodeType.AGGREGATION, plugin_name="count_agg", config=agg_config)
        return graph

    def test_full_recovery_cycle(self, test_env: dict[str, Any], mock_graph: ExecutionGraph) -> None:
        """Simulate crash during flush and verify recovery works.

        Journal era: the checkpoint row carries NO aggregation blob — buffered
        token payloads live in journal BLOCKED rows and batch membership in
        the audit tables. This test pins the batch-machinery half of recovery:
        the interrupted EXECUTING batch is found, failed, and retried with its
        members intact, and the run is resumable from the (blob-free)
        checkpoint row.
        """
        db = test_env["db"]
        checkpoint_mgr = test_env["checkpoint_manager"]
        recovery_mgr = test_env["recovery_manager"]
        factory: RecorderFactory = test_env["factory"]

        # === PHASE 1: Normal execution until crash ===

        run = factory.run_lifecycle.begin_run(
            config={"aggregation": {"trigger": {"count": 3}}},
            canonical_version=CANONICAL_VERSION,
        )

        # Register nodes using raw SQL to avoid schema_config requirement
        self._register_nodes_raw(db, run.run_id)

        # Record source rows and create tokens
        tokens = []
        for i in range(3):
            _row, token = factory.data_flow.create_row_with_token(
                source_node_id="source",
                row_index=i,
                data={"id": i, "value": i * 100},
                source_row_index=i,
                ingest_sequence=i,
                coordination_token=leader_coordination_token(factory, run.run_id),
            )
            tokens.append(token)

        # Create batch and add members
        batch = factory.execution.create_batch(
            aggregation_node_id="sum_aggregator", coordination_token=leader_coordination_token(factory, run.run_id)
        )
        for i, token in enumerate(tokens):
            with fenced_leader_transaction(
                db.engine, token=leader_coordination_token(factory, run.run_id), window_seconds=80, verb="seed_batch_member"
            ) as conn:
                add_batch_member_guarded(conn, batch_id=batch.batch_id, token_id=token.token_id, ordinal=i, expected_run_id=run.run_id)

        # Checkpoint before flush — journal era: scalar-only checkpoint row
        # (buffered payloads live in journal BLOCKED rows, not in a blob).
        create_checkpoint(
            checkpoint_mgr,
            run_id=run.run_id,
            sequence_number=2,
            barrier_scalars=None,
            graph=mock_graph,
        )

        # Simulate crash during flush
        factory.execution.update_batch_status(
            batch.batch_id, BatchStatus.EXECUTING, coordination_token=leader_coordination_token(factory, run.run_id)
        )
        factory.run_lifecycle.complete_run(status=RunStatus.FAILED, coordination_token=leader_coordination_token(factory, run.run_id))

        # === PHASE 2: Verify recovery is possible ===

        check = recovery_mgr.can_resume(run.run_id, mock_graph)
        assert check.can_resume is True, f"Cannot resume: {check.reason}"

        resume_point = recovery_mgr.get_resume_point(run.run_id, mock_graph)
        assert resume_point is not None
        assert resume_point.checkpoint.sequence_number == 2

        # === PHASE 3: Execute recovery steps ===

        # Find incomplete batches
        incomplete = factory.execution.get_incomplete_batches(run.run_id)
        assert len(incomplete) == 1
        assert incomplete[0].batch_id == batch.batch_id
        assert incomplete[0].status == BatchStatus.EXECUTING

        # Mark executing as failed (crash interrupted)
        factory.execution.complete_batch(
            batch.batch_id,
            BatchStatus.FAILED,
            coordination_token=leader_token_for(factory._db, run.run_id),
        )

        # Retry the batch
        retry_batch = factory.execution.retry_batch(batch.batch_id, coordination_token=leader_coordination_token(factory, run.run_id))
        assert retry_batch.attempt == 1
        assert retry_batch.status == BatchStatus.DRAFT

        # Verify members were copied
        retry_members = factory.execution.get_batch_members(retry_batch.batch_id)
        assert len(retry_members) == 3

        # === PHASE 4: Verify final state ===

        # Original batch is failed
        original_batch = factory.execution.get_batch(batch.batch_id)
        assert original_batch is not None
        assert original_batch.status == BatchStatus.FAILED

        # Retry batch exists
        all_batches = factory.execution.get_batches(run.run_id, node_id="sum_aggregator")
        assert len(all_batches) == 2  # Original + retry

        # Verify attempt progression
        attempts = sorted([b.attempt for b in all_batches])
        assert attempts == [0, 1]

    def test_recovery_with_multiple_aggregations(self, test_env: dict[str, Any], mock_graph: ExecutionGraph) -> None:
        """Verify recovery handles multiple aggregation nodes independently."""
        db = test_env["db"]
        checkpoint_mgr = test_env["checkpoint_manager"]
        recovery_mgr = test_env["recovery_manager"]
        factory: RecorderFactory = test_env["factory"]

        run = factory.run_lifecycle.begin_run(
            config={"aggregations": ["sum", "count"]},
            canonical_version=CANONICAL_VERSION,
        )

        # Register multiple aggregation nodes
        self._register_nodes_raw(
            db,
            run.run_id,
            extra_nodes=[
                ("count_aggregator", "count_agg", NodeType.AGGREGATION),
            ],
        )

        # Create rows and tokens
        tokens = []
        for i in range(4):
            _row, token = factory.data_flow.create_row_with_token(
                source_node_id="source",
                row_index=i,
                data={"id": i, "value": i * 10},
                source_row_index=i,
                ingest_sequence=i,
                coordination_token=leader_coordination_token(factory, run.run_id),
            )
            tokens.append(token)

        # Create batch for sum_aggregator (completed successfully)
        sum_batch = factory.execution.create_batch(
            aggregation_node_id="sum_aggregator", coordination_token=leader_coordination_token(factory, run.run_id)
        )
        for i, token in enumerate(tokens[:2]):
            with fenced_leader_transaction(
                db.engine, token=leader_coordination_token(factory, run.run_id), window_seconds=80, verb="seed_batch_member"
            ) as conn:
                add_batch_member_guarded(conn, batch_id=sum_batch.batch_id, token_id=token.token_id, ordinal=i, expected_run_id=run.run_id)
        factory.execution.complete_batch(
            sum_batch.batch_id,
            BatchStatus.COMPLETED,
            coordination_token=leader_token_for(factory._db, run.run_id),
        )

        # Create batch for count_aggregator (crashed during execution)
        count_batch = factory.execution.create_batch(
            aggregation_node_id="count_aggregator", coordination_token=leader_coordination_token(factory, run.run_id)
        )
        for i, token in enumerate(tokens[2:]):
            with fenced_leader_transaction(
                db.engine, token=leader_coordination_token(factory, run.run_id), window_seconds=80, verb="seed_batch_member"
            ) as conn:
                add_batch_member_guarded(
                    conn, batch_id=count_batch.batch_id, token_id=token.token_id, ordinal=i, expected_run_id=run.run_id
                )
        factory.execution.update_batch_status(
            count_batch.batch_id, BatchStatus.EXECUTING, coordination_token=leader_coordination_token(factory, run.run_id)
        )

        # Checkpoint at last processed token — journal era: scalar-only row.
        create_checkpoint(
            checkpoint_mgr,
            run_id=run.run_id,
            sequence_number=3,
            barrier_scalars=None,
            graph=mock_graph,
        )

        factory.run_lifecycle.complete_run(status=RunStatus.FAILED, coordination_token=leader_coordination_token(factory, run.run_id))

        # Verify recovery
        check = recovery_mgr.can_resume(run.run_id, mock_graph)
        assert check.can_resume is True

        # Only count_aggregator batch should be incomplete
        incomplete = factory.execution.get_incomplete_batches(run.run_id)
        assert len(incomplete) == 1
        assert incomplete[0].aggregation_node_id == "count_aggregator"
        assert incomplete[0].status == BatchStatus.EXECUTING

    def test_recovery_preserves_batch_member_order(self, test_env: dict[str, Any], mock_graph: ExecutionGraph) -> None:
        """Verify batch member ordinals are preserved through retry."""
        db = test_env["db"]
        checkpoint_mgr = test_env["checkpoint_manager"]
        factory: RecorderFactory = test_env["factory"]

        run = factory.run_lifecycle.begin_run(
            config={"test": "order_preservation"},
            canonical_version=CANONICAL_VERSION,
        )

        self._register_nodes_raw(db, run.run_id)

        # Create 5 rows with specific order
        tokens = []
        for i in range(5):
            _row, token = factory.data_flow.create_row_with_token(
                source_node_id="source",
                row_index=i,
                data={"seq": i, "data": f"item_{i}"},
                source_row_index=i,
                ingest_sequence=i,
                coordination_token=leader_coordination_token(factory, run.run_id),
            )
            tokens.append(token)

        # Create batch with specific member ordering
        batch = factory.execution.create_batch(
            aggregation_node_id="sum_aggregator", coordination_token=leader_coordination_token(factory, run.run_id)
        )
        # Add in reverse order to test ordinal preservation
        for i, token in enumerate(reversed(tokens)):
            with fenced_leader_transaction(
                db.engine, token=leader_coordination_token(factory, run.run_id), window_seconds=80, verb="seed_batch_member"
            ) as conn:
                add_batch_member_guarded(conn, batch_id=batch.batch_id, token_id=token.token_id, ordinal=i, expected_run_id=run.run_id)

        # Mark as failed for retry
        factory.execution.complete_batch(
            batch.batch_id,
            BatchStatus.FAILED,
            coordination_token=leader_token_for(factory._db, run.run_id),
        )

        # Checkpoint (journal era: scalar-only row)
        create_checkpoint(
            checkpoint_mgr,
            run_id=run.run_id,
            sequence_number=4,
            barrier_scalars=None,
            graph=mock_graph,
        )

        # Retry
        retry_batch = factory.execution.retry_batch(batch.batch_id, coordination_token=leader_coordination_token(factory, run.run_id))

        # Verify member order is preserved
        original_members = factory.execution.get_batch_members(batch.batch_id)
        retry_members = factory.execution.get_batch_members(retry_batch.batch_id)

        assert len(retry_members) == len(original_members)
        for orig, retry in zip(original_members, retry_members, strict=False):
            assert orig.token_id == retry.token_id
            assert orig.ordinal == retry.ordinal

    def test_recovery_cannot_retry_non_failed_batch(self, test_env: dict[str, Any]) -> None:
        """Verify retry_batch only works on failed batches."""
        db = test_env["db"]
        factory: RecorderFactory = test_env["factory"]

        run = factory.run_lifecycle.begin_run(
            config={"test": "retry_validation"},
            canonical_version=CANONICAL_VERSION,
        )

        self._register_nodes_raw(db, run.run_id)

        _row, token = factory.data_flow.create_row_with_token(
            source_node_id="source",
            row_index=0,
            data={"id": 0},
            source_row_index=0,
            ingest_sequence=0,
            coordination_token=leader_coordination_token(factory, run.run_id),
        )

        batch = factory.execution.create_batch(
            aggregation_node_id="sum_aggregator", coordination_token=leader_coordination_token(factory, run.run_id)
        )
        with fenced_leader_transaction(
            db.engine, token=leader_coordination_token(factory, run.run_id), window_seconds=80, verb="seed_batch_member"
        ) as conn:
            add_batch_member_guarded(conn, batch_id=batch.batch_id, token_id=token.token_id, ordinal=0, expected_run_id=run.run_id)

        # Test with draft status
        with pytest.raises(AuditIntegrityError, match="can only retry failed batches"):
            factory.execution.retry_batch(batch.batch_id, coordination_token=leader_coordination_token(factory, run.run_id))

        # Test with executing status
        factory.execution.update_batch_status(
            batch.batch_id, BatchStatus.EXECUTING, coordination_token=leader_coordination_token(factory, run.run_id)
        )
        with pytest.raises(AuditIntegrityError, match="can only retry failed batches"):
            factory.execution.retry_batch(batch.batch_id, coordination_token=leader_coordination_token(factory, run.run_id))

        # Test with completed status
        factory.execution.complete_batch(
            batch.batch_id,
            BatchStatus.COMPLETED,
            coordination_token=leader_token_for(factory._db, run.run_id),
        )
        with pytest.raises(AuditIntegrityError, match="can only retry failed batches"):
            factory.execution.retry_batch(batch.batch_id, coordination_token=leader_coordination_token(factory, run.run_id))

    def _register_nodes_raw(
        self,
        db: LandscapeDB,
        run_id: str,
        *,
        extra_nodes: list[tuple[str, str, NodeType]] | None = None,
    ) -> None:
        """Register nodes using raw SQL to avoid schema_config requirement.

        Args:
            db: LandscapeDB instance
            run_id: Run to register nodes for
            extra_nodes: Optional list of (node_id, plugin_name, node_type) tuples
        """
        from elspeth.contracts.contract_records import ContractAuditRecord
        from elspeth.core.landscape.schema import nodes_table, run_sources_table

        now = datetime.now(UTC)

        with db.engine.connect() as conn:
            # Source node
            conn.execute(
                nodes_table.insert().values(
                    node_id="source",
                    run_id=run_id,
                    plugin_name="test_source",
                    node_type=NodeType.SOURCE,
                    plugin_version="1.0",
                    determinism=Determinism.DETERMINISTIC,
                    config_hash=fake_sha256("test"),
                    config_json="{}",
                    registered_at=now,
                )
            )

            # ADR-025 §3 Decision 5: verify_contract_integrity reads from
            # run_sources, so each test source must carry its contract there.
            contract = _create_test_schema_contract()
            audit_record = ContractAuditRecord.from_contract(contract)
            conn.execute(
                run_sources_table.insert().values(
                    run_id=run_id,
                    source_node_id="source",
                    source_name="source",
                    plugin_name="test_source",
                    lifecycle_state="exhausted",
                    config_hash=fake_sha256("test"),
                    schema_json="{}",
                    schema_contract_json=audit_record.to_json(),
                    schema_contract_hash=contract.version_hash(),
                    field_resolution_json=None,
                    recorded_at=now,
                )
            )

            # Sum aggregator node
            conn.execute(
                nodes_table.insert().values(
                    node_id="sum_aggregator",
                    run_id=run_id,
                    plugin_name="sum_agg",
                    node_type=NodeType.AGGREGATION,
                    plugin_version="1.0",
                    determinism=Determinism.DETERMINISTIC,
                    config_hash=fake_sha256("test"),
                    config_json="{}",
                    registered_at=now,
                )
            )

            # Extra nodes
            if extra_nodes:
                for node_id, plugin_name, node_type in extra_nodes:
                    conn.execute(
                        nodes_table.insert().values(
                            node_id=node_id,
                            run_id=run_id,
                            plugin_name=plugin_name,
                            node_type=node_type,
                            plugin_version="1.0",
                            determinism=Determinism.DETERMINISTIC,
                            config_hash=fake_sha256("test"),
                            config_json="{}",
                            registered_at=now,
                        )
                    )

            conn.commit()

    def test_timeout_preservation_on_resume(self, test_env: dict[str, Any]) -> None:
        """Verify aggregation timeout window doesn't reset on resume (Bug #6).

        Journal era: the restore derives batch age from the absolute
        ``barrier_blocked_at`` stamp of the OLDEST BLOCKED journal row —
        ``restore_from_journal(now=...)`` computes ``now - min(blocked_at)``.

        Scenario (SLA preserved across resume):
        1. 60s-timeout aggregation; 3 rows blocked at the barrier, the oldest
           30 seconds before the crash.
        2. Crash and resume: journal restore rebuilds the buffer.
        3. The restored trigger thinks ~30s have already elapsed — it must NOT
           fire immediately, and it must fire after 30 MORE seconds (60s
           total), not after a fresh 60s window.
        """
        import time

        from elspeth.contracts.barrier_scalars import AggregationNodeScalars
        from elspeth.core.config import TriggerConfig
        from elspeth.engine.executors import AggregationExecutor
        from elspeth.engine.spans import SpanFactory

        db = test_env["db"]
        factory: RecorderFactory = test_env["factory"]

        # === PHASE 1: Original run with timeout trigger ===

        run = factory.run_lifecycle.begin_run(
            config={"aggregation": {"trigger": {"timeout_seconds": 60}}},
            canonical_version=CANONICAL_VERSION,
            leader_worker_id="seeder",
        )

        self._register_nodes_raw(db, run.run_id)

        now = datetime.now(UTC)

        # 3 rows accepted into one in-progress batch; their tokens are
        # BLOCKED at the barrier through the production scheduler verbs
        # (mark_blocked stamps barrier_blocked_at from Landscape database time
        # — the restore's age source, ADR-047 — so the age is written into the
        # database's past rather than handed to the verb).
        tokens = []
        batch = factory.execution.create_batch(
            aggregation_node_id="sum_aggregator", coordination_token=leader_coordination_token(factory, run.run_id)
        )
        for i in range(3):
            _row_obj, token = factory.data_flow.create_row_with_token(
                source_node_id="source",
                row_index=i,
                data={"id": i, "value": i * 100},
                source_row_index=i,
                ingest_sequence=i,
                coordination_token=leader_coordination_token(factory, run.run_id),
            )
            tokens.append(token)
            with fenced_leader_transaction(
                db.engine, token=leader_coordination_token(factory, run.run_id), window_seconds=80, verb="seed_batch_member"
            ) as conn:
                add_batch_member_guarded(conn, batch_id=batch.batch_id, token_id=token.token_id, ordinal=i, expected_run_id=run.run_id)
            payload = PipelineRow({"id": i, "value": i * 100}, _create_test_schema_contract())
            factory.scheduler.enqueue_ready(
                token_id=token.token_id,
                row_id=token.row_id,
                node_id="sum_aggregator",
                step_index=1,
                ingest_sequence=i,
                row_payload_json=factory.scheduler.serialize_row_payload(payload),
                member_token=leader_token_for(factory._db, run.run_id).membership,
            )
            claimed = factory.scheduler.claim_ready(
                lease_owner="seeder",
                lease_seconds=60,
                member_token=member_token_for(factory._db.engine, run_id=run.run_id, worker_id="seeder"),
            )
            assert claimed is not None and claimed.token_id == token.token_id
            factory.scheduler.mark_blocked(
                work_item_id=claimed.work_item_id,
                row_payload_json=claimed.row_payload_json,
                queue_key=None,
                barrier_key="sum_aggregator",
                expected_lease_owner="seeder",
                member_token=member_token_for(factory._db.engine, run_id=run.run_id, worker_id="seeder"),
            )
            age_barrier_hold(db.engine, claimed.work_item_id, seconds_ago=30.0 - i)  # oldest row anchors the age
        factory.run_lifecycle.complete_run(status=RunStatus.FAILED, coordination_token=leader_coordination_token(factory, run.run_id))

        # === PHASE 2: Resume and verify timeout preservation ===

        trigger_config = TriggerConfig(timeout_seconds=60.0)
        span_factory = SpanFactory()  # No tracer = no-op spans

        agg_settings = {
            NodeID("sum_aggregator"): AggregationSettings(
                name="sum_aggregator",
                plugin="test_aggregation",
                input="source_out",
                on_error="discard",
                trigger=trigger_config,
                output_mode="transform",
                options={},
            )
        }

        executor = AggregationExecutor(
            execution=factory.execution,
            span_factory=span_factory,
            step_resolver=lambda node_id: 1,
            run_id=run.run_id,
            aggregation_settings=agg_settings,
        )

        items = factory.scheduler.list_blocked_barrier_items(run_id=run.run_id)
        assert len(items) == 3
        executor.restore_from_journal(
            node_id=NodeID("sum_aggregator"),
            items=items,
            member_order=[t.token_id for t in tokens],
            batch_id=batch.batch_id,
            accepted_count_total=3,
            completed_flush_count=0,
            scalars=AggregationNodeScalars(None, None),
            attempt_offsets={t.token_id: 0 for t in tokens},
            resume_checkpoint_id="ckpt-resume-1",
            now=now,
        )

        # Verify buffer was restored
        assert executor.get_buffer_count(NodeID("sum_aggregator")) == 3

        # Get the restored evaluator
        node_state = executor._nodes.get(NodeID("sum_aggregator"))
        assert node_state is not None
        restored_evaluator = node_state.trigger

        # Verify batch count was restored
        assert restored_evaluator.batch_count == 3

        # Verify timeout age was restored from barrier_blocked_at (Bug #6 fix):
        # the restored evaluator should think ~30s have already elapsed.
        restored_age = restored_evaluator.batch_age_seconds
        assert 29.0 <= restored_age <= 31.0, f"Expected ~30s, got {restored_age}s"

        # Should NOT trigger immediately (need 30 more seconds)
        assert restored_evaluator.should_trigger() is False

        # Simulate 30 more seconds passing (total 60s)
        restored_evaluator._first_accept_time = time.monotonic() - 60.0

        # NOW it should trigger (60s total elapsed)
        assert restored_evaluator.should_trigger() is True
        assert restored_evaluator.which_triggered() == "timeout"

        # Verify it triggers at ~60s, not at ~90s (which would be 30s stored + 60s new timeout)
        final_age = restored_evaluator.batch_age_seconds
        assert 59.0 <= final_age <= 61.0, f"Timeout should trigger at ~60s, got {final_age}s"
