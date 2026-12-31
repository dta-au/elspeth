"""An oversized diagnostic fails its row, batch or group. Complete records are stored whole."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts import Determinism, PipelineRow, RunStatus
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.evidence_excerpt import MAX_EVIDENCE_BYTES
from elspeth.core.checkpoint import CheckpointManager
from elspeth.core.config import CheckpointSettings
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import node_states_table, transform_errors_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.engine.orchestrator.sink_flush import SinkFlushCoordinator
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.batch_stats import BatchStats
from elspeth.plugins.transforms.blob_csv_expand import BlobCSVExpand
from tests.fixtures.base_classes import as_sink, as_source, as_transform
from tests.fixtures.landscape import make_landscape_db
from tests.fixtures.pipeline import build_production_graph
from tests.fixtures.plugins import CollectSink
from tests.integration.pipeline.test_aggregation_recovery import _CountingPassTransform, _LoadCountingSource, _SumBatchTransform
from tests.integration.pipeline.test_batch_flush_recovery_and_redaction import (
    _VERDICT_WINDOWS,
    _crash_sequence,
    _pipeline,
    _resume,
    _run_id,
)
from tests.integration.pipeline.test_row_type_violation_routing import (
    _build_pipeline,
    _read_jsonl,
    _run_cli,
    _summing_collector_settings,
    _write_jsonl,
)

_ROWS = [{"value": 10}, {"value": 20}, {"value": 30}]
_SENTINEL = "sentinel-value"
_OVERSIZED = _SENTINEL * (MAX_EVIDENCE_BYTES // len(_SENTINEL) + 1)


def _expected(producer: str) -> dict[str, str]:
    return {
        "reason": "contract_violation",
        "error": f"{producer} returned a success reason above {MAX_EVIDENCE_BYTES} bytes, excluding complete records.",
    }


class _OversizedOnTwenty(_CountingPassTransform):
    name = "oversized_success"
    determinism = Determinism.DETERMINISTIC

    def process(self, row: PipelineRow, ctx: Any) -> TransformResult:
        self.process_calls += 1
        return TransformResult.success(
            row, success_reason={"action": "processed", "metadata": {"note": _OVERSIZED if row["value"] == 20 else "small"}}
        )


@pytest.mark.parametrize("resume", [False, True], ids=["live", "resume"])
def test_one_oversized_success_reason_fails_only_its_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resume: bool) -> None:
    transform = _OversizedOnTwenty()
    transform.on_error = "quarantine"
    output, quarantine = CollectSink("output"), CollectSink("quarantine")
    config = PipelineConfig(
        sources={"primary": as_source(_LoadCountingSource(_ROWS, on_success="source_out"))},
        transforms=[as_transform(transform)],
        sinks={"output": as_sink(output), "quarantine": as_sink(quarantine)},
    )
    graph = build_production_graph(config)
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    checkpoints = CheckpointManager(db)
    store = FilesystemPayloadStore(tmp_path / "payloads")
    orchestrator = Orchestrator(
        db=db,
        checkpoint_manager=checkpoints,
        checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
    )
    if resume:
        _crash_sequence(
            [(SinkFlushCoordinator, "flush_and_write_sinks", SinkFlushCoordinator.flush_and_write_sinks, False)], 1, monkeypatch
        )
        with pytest.raises(RuntimeError, match="injected crash"):
            orchestrator.run(config, graph=graph, payload_store=store)
        with db.connection() as conn:
            run_id = conn.execute(select(transform_errors_table.c.run_id)).scalar_one()
        env = {
            "db": db,
            "checkpoint_mgr": checkpoints,
            "graph": graph,
            "config": config,
            "payload_store": store,
            "orchestrator": orchestrator,
        }
        result = _resume(env, run_id)
    else:
        result = orchestrator.run(config, graph=graph, payload_store=store)
    assert transform.process_calls == 3
    assert result.status is RunStatus.COMPLETED_WITH_FAILURES
    assert output.results == [_ROWS[0], _ROWS[2]]
    assert quarantine.results == [_ROWS[1]]
    with db.connection() as conn:
        details = conn.execute(select(transform_errors_table.c.error_details_json)).scalar_one()
        states = conn.execute(select(node_states_table.c.success_reason_json, node_states_table.c.error_json)).all()
    assert json.loads(details) == _expected("Transform 'oversized_success'")
    assert not any(_SENTINEL in (cell or "") for state in states for cell in state)


class _OversizedBatch(_SumBatchTransform):
    name = "oversized_batch"
    determinism = Determinism.DETERMINISTIC

    def process(self, row: PipelineRow | list[PipelineRow], ctx: Any) -> TransformResult:
        result = super().process(row, ctx)
        if isinstance(row, list):
            result.success_reason = {"action": "processed", "metadata": {"note": _OVERSIZED}}
        return result


@pytest.mark.parametrize("resume", [False, True], ids=["live", "resume"])
def test_an_oversized_batch_success_fails_the_whole_batch_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resume: bool) -> None:
    transform = _OversizedBatch()
    quarantine = CollectSink("quarantine")
    env = _pipeline(tmp_path, transform, error_sink=quarantine)
    if resume:
        _crash_sequence(_VERDICT_WINDOWS[0].values[0], 1, monkeypatch)
        with pytest.raises(RuntimeError, match="injected crash"):
            env["orchestrator"].run(env["config"], graph=env["graph"], payload_store=env["payload_store"])
        result = _resume(env, _run_id(env["db"]))
    else:
        result = env["orchestrator"].run(env["config"], graph=env["graph"], payload_store=env["payload_store"])
    assert transform.batch_calls == 1
    assert result.rows_routed_failure == 3
    assert env["output_sink"].results == []
    assert quarantine.results == _ROWS
    with env["db"].connection() as conn:
        details = conn.execute(select(transform_errors_table.c.error_details_json)).scalars().all()
    assert [json.loads(text) for text in details] == [_expected("Aggregation transform 'oversized_batch'")] * 3


class _RejectedBatch(_SumBatchTransform):
    name = "rejected_batch"
    determinism = Determinism.DETERMINISTIC

    def process(self, row: PipelineRow | list[PipelineRow], ctx: Any) -> TransformResult:
        super().process(row, ctx)
        attempts = [{"call_id": f"{i:036d}", "reason": "json_parse_failed"} for i in range(20_000)]
        return TransformResult.error({"reason": "llm_call_failed", "error": "final attempt", "rejected_attempts": attempts})


@pytest.mark.parametrize("window", range(len(_VERDICT_WINDOWS)))
def test_a_complete_history_past_the_limit_survives_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, window: int) -> None:
    transform = _RejectedBatch()
    quarantine = CollectSink("quarantine")
    env = _pipeline(tmp_path, transform, error_sink=quarantine)
    _crash_sequence(_VERDICT_WINDOWS[window].values[0], 1, monkeypatch)
    with pytest.raises(RuntimeError, match="injected crash"):
        env["orchestrator"].run(env["config"], graph=env["graph"], payload_store=env["payload_store"])

    def stored() -> set[str]:
        with env["db"].connection() as conn:
            return set(conn.execute(select(transform_errors_table.c.error_details_json)).scalars())

    [before] = stored()
    result = _resume(env, _run_id(env["db"]))
    assert transform.batch_calls == 1
    assert result.rows_routed_failure == 3
    assert quarantine.results == _ROWS
    assert stored() == {before}
    assert len(before.encode()) > MAX_EVIDENCE_BYTES
    assert [entry["call_id"] for entry in json.loads(before)["rejected_attempts"]] == [f"{i:036d}" for i in range(20_000)]


class _Context:
    def __init__(self, note: Any) -> None:
        self.note = note

    def to_dict(self) -> dict[str, Any]:
        return {"note": self.note}


class _BatchWithContext(_SumBatchTransform):
    name = "batch_with_context"
    determinism = Determinism.DETERMINISTIC
    note: Any = None

    def process(self, row: PipelineRow | list[PipelineRow], ctx: Any) -> TransformResult:
        result = super().process(row, ctx)
        result.context_after = _Context(self.note)
        return result


@pytest.mark.parametrize("note", [_OVERSIZED, float("nan")], ids=["oversized", "non_finite"])
def test_a_batch_does_not_fail_for_a_context_that_is_not_stored(tmp_path: Path, note: Any) -> None:
    transform = _BatchWithContext()
    transform.note = note
    quarantine = CollectSink("quarantine")
    env = _pipeline(tmp_path, transform, error_sink=quarantine)
    result = env["orchestrator"].run(env["config"], graph=env["graph"], payload_store=env["payload_store"])
    assert result.status is RunStatus.COMPLETED
    assert quarantine.results == []
    assert env["output_sink"].results == [{"value": 60, "count": 3}]


def test_a_batch_success_reason_is_serialised_once_and_stored_as_serialised(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.core.landscape.execution import node_states

    rendered: list[Any] = []
    original = node_states.canonical_json

    def counting(value: Any) -> str:
        if value == {"action": "batch_sum"}:
            rendered.append(value)
        return original(value)

    monkeypatch.setattr(node_states, "canonical_json", counting)
    monkeypatch.setattr("elspeth.core.landscape.execution_repository.canonical_json", counting)
    env = _pipeline(tmp_path, _SumBatchTransform(), error_sink=None)
    assert env["orchestrator"].run(env["config"], graph=env["graph"], payload_store=env["payload_store"]).status is RunStatus.COMPLETED
    assert len(rendered) == 1
    with env["db"].connection() as conn:
        stored = conn.execute(select(node_states_table.c.success_reason_json)).scalars().all()
    assert stored.count('{"action":"batch_sum"}') == 1


class _FailedBatch(_SumBatchTransform):
    name = "failed_batch"
    determinism = Determinism.DETERMINISTIC

    def process(self, row: PipelineRow | list[PipelineRow], ctx: Any) -> TransformResult:
        super().process(row, ctx)
        attempts = [{"call_id": f"{i:036d}", "reason": "json_parse_failed"} for i in range(10)]
        return TransformResult.error(
            {"reason": "llm_call_failed", "error": "final attempt", "errors": ["x" * 2_700] * 400, "rejected_attempts": attempts},
            context_after=_Context(_OVERSIZED),
        )


def test_a_failed_batch_keeps_its_cause_and_history_beside_oversized_detail(tmp_path: Path) -> None:
    quarantine = CollectSink("quarantine")
    env = _pipeline(tmp_path, _FailedBatch(), error_sink=quarantine)
    env["orchestrator"].run(env["config"], graph=env["graph"], payload_store=env["payload_store"])
    assert quarantine.results == _ROWS
    with env["db"].connection() as conn:
        [stored] = set(conn.execute(select(transform_errors_table.c.error_details_json)).scalars())
    reason = json.loads(stored)
    assert (reason["reason"], reason["error"], len(reason["rejected_attempts"])) == ("llm_call_failed", "final attempt", 10)
    assert reason["errors"] == {"__evidence_redacted__": "budget", "path": "/errors"}


class _FailedRow(_CountingPassTransform):
    name = "failed_row"
    determinism = Determinism.DETERMINISTIC

    def process(self, row: PipelineRow, ctx: Any) -> TransformResult:
        return TransformResult.error({"reason": "api_error", "error": "HTTP 500"}, context_after=_Context(_OVERSIZED))


def test_a_failed_row_keeps_its_cause_beside_an_oversized_context(tmp_path: Path) -> None:
    transform = _FailedRow()
    transform.on_error = "quarantine"
    config = PipelineConfig(
        sources={"primary": as_source(_LoadCountingSource(_ROWS[:1], on_success="source_out"))},
        transforms=[as_transform(transform)],
        sinks={"output": as_sink(CollectSink("output")), "quarantine": as_sink(CollectSink("quarantine"))},
    )
    db = make_landscape_db()
    Orchestrator(db).run(config, graph=build_production_graph(config), payload_store=FilesystemPayloadStore(tmp_path / "payloads"))
    with db.engine.connect() as conn:
        assert json.loads(conn.execute(select(transform_errors_table.c.error_details_json)).scalar_one()) == {
            "reason": "api_error",
            "error": "HTTP 500",
        }
        [context] = conn.execute(
            select(node_states_table.c.context_after_json).where(node_states_table.c.context_after_json.like("%withheld%"))
        ).scalars()
    assert json.loads(context) == {"withheld": f"completion context above {MAX_EVIDENCE_BYTES} bytes"}


def test_an_oversized_collector_success_fails_only_its_group(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = BatchStats.process

    def oversized(self: BatchStats, rows: list[PipelineRow], ctx: Any) -> TransformResult:
        result = original(self, rows, ctx)
        if len(rows) == 3:
            assert result.success_reason is not None
            result.success_reason["metadata"] = {"note": _OVERSIZED}
        return result

    monkeypatch.setattr(BatchStats, "process", oversized)
    settings = _summing_collector_settings(tmp_path)
    _write_jsonl(tmp_path / "docs.jsonl", ({"doc_id": "DOC-1", "pages": [1, 2, 3]}, {"doc_id": "DOC-2", "pages": [4, 5]}))
    cli = _run_cli(tmp_path, settings)
    assert cli.exit_code == 1, cli.output
    assert "Traceback" not in cli.output
    assert [row["count"] for row in _read_jsonl(tmp_path / "out.jsonl")] == [2]
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    try:
        with db.connection() as conn:
            errors = [json.loads(text) for text in conn.execute(select(node_states_table.c.error_json)).scalars() if text is not None]
            assert not conn.execute(select(node_states_table.c.state_id).where(node_states_table.c.status == "open")).all()
    finally:
        db.close()
    [flush] = [error for error in errors if error["type"] == "PluginContractViolation"]
    assert flush["exception"] == _expected("Collector transform 'batch_stats'")["error"]
    assert _SENTINEL not in json.dumps(errors)


def test_every_added_csv_column_is_stored_past_the_diagnostic_limit(tmp_path: Path) -> None:
    headers = [f"column_{i:04d}_".ljust(1100, "x") for i in range(1000)]
    row = {"content": ",".join(headers) + "\n" + ",".join(["1"] * len(headers)) + "\n"}
    plugin = BlobCSVExpand({"schema": {"mode": "observed"}, "source": "field", "text_field": "content"})
    sinks, graph, settings, config = _build_pipeline(plugin, row, on_error="quarantine")
    db = make_landscape_db()
    run = Orchestrator(db).run(config, graph=graph, settings=settings, payload_store=FilesystemPayloadStore(tmp_path / "payloads"))
    assert run.status is RunStatus.COMPLETED
    assert len(sinks["output"].results) == 1
    with db.engine.connect() as conn:
        cells = conn.execute(
            select(node_states_table.c.success_reason_json).where(node_states_table.c.success_reason_json.is_not(None))
        ).scalars()
        [stored] = [text for text in cells if "expanded_blob" in text]
    assert len(stored.encode()) > MAX_EVIDENCE_BYTES
    assert json.loads(stored)["fields_added"] == sorted([*headers, "csv_row_index"])


def test_every_colliding_csv_column_is_recorded(tmp_path: Path) -> None:
    headers = [f"column_{i:04d}" for i in range(600)]
    row = {"Body": ",".join(headers) + "\n" + ",".join(["1"] * len(headers)) + "\n", **dict.fromkeys(headers, "existing")}
    plugin = BlobCSVExpand({"schema": {"mode": "observed"}, "source": "field", "text_field": "Body"})
    sinks, graph, settings, config = _build_pipeline(plugin, row, on_error="quarantine")
    db = make_landscape_db()
    Orchestrator(db).run(config, graph=graph, settings=settings, payload_store=FilesystemPayloadStore(tmp_path / "payloads"))
    assert sinks["quarantine"].results == [row]
    with db.engine.connect() as conn:
        reason = json.loads(conn.execute(select(transform_errors_table.c.error_details_json)).scalar_one())
    assert reason["reason"] == "field_collision"
    assert reason["fields"] == headers
