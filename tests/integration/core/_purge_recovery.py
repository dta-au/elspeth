"""Two real recovery points, during snapshot processing and during the final batch flush."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts import Determinism, PipelineRow, ResumePoint, RunStatus
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.run_result import RunResult
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.config import CheckpointSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import run_sources_table, runs_table, token_work_items_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.sources.json_source import JSONSource
from tests.fixtures.base_classes import _TestSchema, as_sink, as_source, as_transform
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink
from tests.integration.pipeline.test_eof_resume_proof import (
    _build_eof_aggregation_pipeline,
    _FailOnceEOFBatchTransform,
    _LoadCountingSource,
)


class _FailSecond(BaseTransform):
    name = "purge_fail_second"
    determinism = Determinism.DETERMINISTIC
    input_schema = _TestSchema
    output_schema = _TestSchema

    def __init__(self, *, fail: bool) -> None:
        super().__init__({"schema": {"mode": "observed"}})
        self._fail = fail
        self._seen = 0

    def process(self, row: PipelineRow, ctx: TransformContext) -> TransformResult:
        self._seen += 1
        if self._fail and self._seen == 2:
            raise RuntimeError("failure on the second row")
        return TransformResult.success(row, success_reason={"action": "passthrough"})


def _snapshot_pipeline(path: Path, *, fail: bool) -> tuple[PipelineConfig, ExecutionGraph, CollectSink]:
    source = JSONSource(
        {"path": str(path), "snapshot_for_resume": True, "schema": {"mode": "observed"}, "on_validation_failure": "discard"}
    )
    sink = CollectSink("output")
    config = PipelineConfig(
        sources={"primary": as_source(source)}, transforms=[as_transform(_FailSecond(fail=fail))], sinks={"output": as_sink(sink)}
    )
    return config, build_production_graph(config), sink


@dataclass(frozen=True)
class FailedPipeline:
    run_id: str
    recovery: RecoveryManager
    point: ResumePoint
    config: PipelineConfig
    graph: ExecutionGraph
    orchestrator: Orchestrator
    store: FilesystemPayloadStore
    sink: CollectSink

    def resume(self) -> RunResult:
        return self.orchestrator.resume(resume_point=self.point, config=self.config, graph=self.graph, payload_store=self.store)


def failed_pipeline(db: LandscapeDB, store: FilesystemPayloadStore, tmp_path: Path, *, eof_batch: bool) -> FailedPipeline:
    """Capture a valid point while the failed run's evidence is still intact."""
    checkpoints = CheckpointManager(db)
    checkpoint_config = RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row"))
    if eof_batch:
        source = _LoadCountingSource([{"value": 10}, {"value": 20}, {"value": 30}], on_success="batch_in")
        config, graph, sink = _build_eof_aggregation_pipeline(source, _FailOnceEOFBatchTransform())
        failure = "injected EOF flush crash"
    else:
        path = tmp_path / "in.jsonl"
        path.write_text("".join(json.dumps({"q": value}) + "\n" for value in ("A", "B", "C", "D")), encoding="utf-8")
        config, graph, sink = _snapshot_pipeline(path, fail=True)
        failure = "failure on the second row"
    with pytest.raises(RuntimeError, match=failure):
        Orchestrator(db=db, checkpoint_manager=checkpoints, checkpoint_config=checkpoint_config).run(
            config, graph=graph, payload_store=store
        )
    with db.write_connection() as conn:
        run_id = conn.execute(select(runs_table.c.run_id).where(runs_table.c.status == RunStatus.FAILED)).scalar_one()
        lifecycle = select(run_sources_table.c.lifecycle_state).where(run_sources_table.c.run_id == run_id)
        assert conn.execute(lifecycle).scalar_one() == "exhausted"
        work = select(token_work_items_table.c.status).where(token_work_items_table.c.run_id == run_id)
        assert sorted(conn.scalars(work)) == (["blocked"] * 3 if eof_batch else ["failed", "pending_sink"])
        assert not sink.results
        finished = read_landscape_decision_time(conn) - timedelta(days=100)
        conn.execute(
            runs_table.update()
            .where(runs_table.c.run_id == run_id)
            .values(started_at=finished - timedelta(seconds=1), completed_at=finished)
        )
    if not eof_batch:
        config, graph, sink = _snapshot_pipeline(path, fail=False)
    recovery = RecoveryManager(db, checkpoints)
    point = recovery.get_resume_point(run_id, graph)
    orchestrator = Orchestrator(db=db, checkpoint_manager=checkpoints, checkpoint_config=checkpoint_config)
    return FailedPipeline(run_id, recovery, point, config, graph, orchestrator, store, sink)
