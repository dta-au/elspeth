"""Source admission and finite capture preserve incomplete input on cancellation."""

import threading
from inspect import GEN_CLOSED, getgeneratorstate
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts import ResumePoint, RunStatus
from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.errors import GracefulShutdownError, IncompleteSourceResumeError
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.config import CheckpointSettings
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import operations_table, rows_table, run_sources_table, runs_table, token_outcomes_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig, leader_drain
from elspeth.engine.orchestrator.source_iteration import SourceIterationDriver
from elspeth.plugins.sources.json_source import JSONSource
from tests.fixtures.base_classes import as_sink, as_source, as_transform
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink
from tests.integration.pipeline.test_file_source_midstream_resume import _StopAfterTwo


@pytest.mark.parametrize(
    "snapshot,preset,cancel_after,empty",
    [(False, True, None, False), (True, True, None, False), (False, False, 1, False), (True, False, 1, False), (True, False, 0, True)],
)
@pytest.mark.parametrize("idle_path", [False, True])
def test_source_cancellation_does_not_advance_or_seal_an_incomplete_input(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    snapshot: bool,
    preset: bool,
    cancel_after: int | None,
    idle_path: bool,
    empty: bool,
) -> None:
    source_path = tmp_path / "source.jsonl"
    source_path.write_text("" if empty else '{"query":"a"}\n{"query":"b"}\n{"query":"c"}\n')
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    request.addfinalizer(db.close)
    checkpoints = CheckpointManager(db)
    payloads = FilesystemPayloadStore(tmp_path / "payloads")
    snapshots: list[bytes] = []
    original_store = payloads.store

    def observe_store(content: bytes) -> str:
        if content.startswith(b'{"version": 1, "source_name":'):
            snapshots.append(content)
        return original_store(content)

    monkeypatch.setattr(payloads, "store", observe_store)
    event = threading.Event()
    # This controls only the driver's mechanical direct/idle fetch branch;
    # it is not evidence of aggregation timeout eligibility or timing.
    monkeypatch.setattr(SourceIterationDriver, "_requires_idle_aggregation_polling", lambda *args, **kwargs: idle_path)
    if preset:
        original_preflight = leader_drain.run_transform_runtime_preflights

        def stop_after_readiness(*args: Any, **kwargs: Any) -> None:
            original_preflight(*args, **kwargs)
            event.set()

        monkeypatch.setattr(leader_drain, "run_transform_runtime_preflights", stop_after_readiness)
    entered: list[str] = []
    advanced: list[int] = []
    exhausted: list[bool] = []
    original = JSONSource.load

    def counted(source: JSONSource, ctx: Any):
        entered.append(source.name)
        for index, row in enumerate(original(source, ctx)):
            assert row.source_row_index is not None
            advanced.append(row.source_row_index)
            if cancel_after == index + 1:
                event.set()
            yield row
            if event.is_set():
                return
        if cancel_after == 0:
            event.set()
        exhausted.append(True)

    opened_streams = []

    def track_stream(source: JSONSource, ctx: Any):
        stream = counted(source, ctx)
        opened_streams.append(stream)
        return stream

    monkeypatch.setattr(JSONSource, "load", track_stream)
    source = JSONSource(
        {"path": str(source_path), "snapshot_for_resume": snapshot, "schema": {"mode": "observed"}, "on_validation_failure": "discard"}
    )
    sink = CollectSink("output")
    config = PipelineConfig(
        sources={"primary": as_source(source)},
        transforms=[as_transform(_StopAfterTwo(event, stop_at=100))],
        sinks={"output": as_sink(sink)},
    )
    graph = build_production_graph(config)
    orchestrator = Orchestrator(
        db=db,
        checkpoint_manager=checkpoints,
        checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
    )
    cancelled = preset or cancel_after is not None
    if cancelled:
        with pytest.raises(GracefulShutdownError) as error:
            orchestrator.run(config, graph=graph, payload_store=payloads, shutdown_event=event)
        run_id = error.value.run_id
        assert [getgeneratorstate(stream) for stream in opened_streams] == [GEN_CLOSED] * len(entered)
        returned_ordinary_row = not snapshot and not preset
        assert error.value.rows_processed == int(returned_ordinary_row)
        assert len(entered) == (0 if preset else 1)
        assert advanced == ([] if preset else list(range(cancel_after)))
        assert exhausted == ([True] if cancel_after == 0 else [])
        assert snapshots == []
        assert sink.results == []
        with db.connection() as connection:
            assert connection.execute(select(runs_table.c.status)).scalar_one() == RunStatus.INTERRUPTED.value
            assert connection.execute(select(run_sources_table.c.lifecycle_state)).scalar_one() == "interrupted"
            retained_rows = connection.execute(select(rows_table.c.source_row_index)).scalars().all()
            assert retained_rows == ([0] if returned_ordinary_row else [])
            outcomes = connection.execute(
                select(
                    token_outcomes_table.c.outcome,
                    token_outcomes_table.c.path,
                    token_outcomes_table.c.completed,
                    token_outcomes_table.c.error_hash,
                )
            ).all()
            assert outcomes == ([(None, "abandoned", False, None)] if returned_ordinary_row else [])
            loads = connection.execute(
                select(operations_table.c.status, operations_table.c.output_data_ref).where(
                    operations_table.c.operation_type == "source_load"
                )
            ).all()
        if snapshot:
            assert loads == [("failed", None)]
        check = RecoveryManager(db, checkpoints).can_resume(run_id, graph)
        assert not check.can_resume
        assert check.cause is ResumeRefusalCause.SOURCE_NOT_EXHAUSTED
        checkpoint = checkpoints.get_latest_checkpoint(run_id)
        assert checkpoint is not None
        with pytest.raises(IncompleteSourceResumeError, match=r"primary.*interrupted"):
            orchestrator.resume(
                resume_point=ResumePoint(checkpoint=checkpoint, sequence_number=checkpoint.sequence_number),
                config=config,
                graph=graph,
                payload_store=payloads,
            )
    else:
        result = orchestrator.run(config, graph=graph, payload_store=payloads, shutdown_event=event)
        assert result.status is (RunStatus.EMPTY if empty else RunStatus.COMPLETED)
        assert len(entered) == 1
        assert advanced == ([] if empty else [0, 1, 2])
        assert exhausted == [True]
        assert [row["query"] for row in sink.results] == ([] if empty else ["a", "b", "c"])
        assert len(snapshots) == int(snapshot)
