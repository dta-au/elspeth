"""A run gives a collector's plugin the lifecycle that every transform gets."""

from __future__ import annotations

from pathlib import Path
from typing import Any, ClassVar

import pytest

from elspeth.contracts import Determinism
from elspeth.contracts.contexts import LifecycleContext
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.results import TransformResult
from tests.fixtures.plugins import _TestSchema
from tests.integration.pipeline.payload_reference_harness import OBSERVED, PayloadPipeline, install_transform


class RecordHooks(BaseTransform):
    """A batch step that needs what the run hands over at its start."""

    name = "record_hooks"
    determinism = Determinism.DETERMINISTIC
    plugin_version = "1.0.0"
    input_schema = _TestSchema
    output_schema = _TestSchema
    is_batch_aware = True
    requires_runtime_preflight = True
    seen: ClassVar[list[tuple[str, str | None]]] = []

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__({"schema": config["schema"]})
        self._started_run: str | None = None

    def on_start(self, ctx: LifecycleContext) -> None:
        super().on_start(ctx)
        assert ctx.payload_store is not None
        self._started_run = ctx.run_id
        self.seen.append(("on_start", ctx.node_id))

    def runtime_preflight(self, ctx: LifecycleContext) -> None:
        assert ctx.operation_id is not None
        self.seen.append(("runtime_preflight", ctx.node_id))

    def process(self, rows: Any, ctx: Any) -> TransformResult:
        assert self._started_run == ctx.run_id
        self.seen.append(("process", ctx.node_id))
        if rows[0]["fail"] == "raise":
            raise ValueError("the step is broken")
        kept = [PipelineRow(row.to_dict(), rows[0].contract) for row in rows]
        return TransformResult.success_multi(kept, success_reason={"action": "kept"})

    def on_complete(self, ctx: LifecycleContext) -> None:
        super().on_complete(ctx)
        self.seen.append(("on_complete", ctx.node_id))

    def close(self) -> None:
        self.seen.append(("close", self.node_id))


def _pipeline(root: Path, *, groups: int = 1, fail: str = "no") -> PayloadPipeline:
    pipeline = PayloadPipeline.create(root)
    pipeline.source_rows(*({"items": [1, 2], "fail": fail} for _ in range(groups)))
    pipeline.transform("explode", "json_explode", source="rows", on_success="items", array_field="items", output_field="item")
    pipeline.config["collectors"] = [
        {"name": "gather", "plugin": "record_hooks", "input": "items", "on_success": "out", "options": OBSERVED}
    ]
    pipeline.config["scopes"] = [{"name": "group", "opener": "explode", "closer": "gather", "policy": "require_all"}]
    return pipeline


@pytest.fixture(autouse=True)
def _recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    install_transform(monkeypatch, RecordHooks)
    monkeypatch.setattr(RecordHooks, "seen", [])


def _hooks() -> list[str]:
    """Every hook must name the collector's own node."""
    (node_id,) = {node_id for _, node_id in RecordHooks.seen}
    assert node_id is not None and node_id.startswith("collector_gather_")
    return [hook for hook, _ in RecordHooks.seen]


def test_run_starts_and_closes_a_collector_plugin_once(tmp_path: Path) -> None:
    pipeline = _pipeline(tmp_path, groups=2)
    result = pipeline.run()
    assert result.exit_code == 0, (result.output, result.exception)
    assert len(pipeline.rows()) == 4
    assert _hooks() == ["on_start", "runtime_preflight", "process", "process", "on_complete", "close"]


def test_failed_run_still_closes_a_collector_plugin(tmp_path: Path) -> None:
    pipeline = _pipeline(tmp_path, fail="raise")
    assert pipeline.run().exit_code != 0
    assert _hooks() == ["on_start", "runtime_preflight", "process", "on_complete", "close"]


def test_resume_starts_a_collector_plugin_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pipeline = _pipeline(tmp_path)
    run_id = pipeline.crash_in(monkeypatch, RecordHooks)
    RecordHooks.seen.clear()
    result = pipeline.resume(run_id)
    assert result.exit_code == 0, (result.output, result.exception)
    assert _hooks() == ["on_start", "runtime_preflight", "process", "on_complete", "close"]


@pytest.mark.parametrize(("hook", "closed"), [("on_start", []), ("runtime_preflight", ["on_complete", "close"])])
def test_collector_plugin_that_cannot_start_stops_the_run_before_any_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hook: str, closed: list[str]
) -> None:
    def refuse(self: RecordHooks, ctx: LifecycleContext) -> None:
        self.seen.append(("refused", ctx.node_id))
        raise ValueError("not ready")

    monkeypatch.setattr(RecordHooks, hook, refuse)
    pipeline = _pipeline(tmp_path)
    assert pipeline.run().exit_code != 0
    assert pipeline.rows() == []
    assert [seen for seen in _hooks() if seen != "on_start"] == ["refused", *closed]


def test_resume_closes_a_collector_plugin_that_is_not_ready(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pipeline = _pipeline(tmp_path)
    run_id = pipeline.crash_in(monkeypatch, RecordHooks)
    RecordHooks.seen.clear()

    def refuse(self: RecordHooks, ctx: LifecycleContext) -> None:
        raise ValueError("not ready")

    monkeypatch.setattr(RecordHooks, "runtime_preflight", refuse)
    assert pipeline.resume(run_id).exit_code != 0
    assert _hooks() == ["on_start", "on_complete", "close"]
