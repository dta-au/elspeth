"""A cancel that arrives after part of a row's work has run fails the row honestly.

The row is not handed back: resume would repeat the gate or transform that
already ran. It is diverted through ``on_error`` with a complete audit record
and its own reason, ``cancelled_after_partial_work``. A stop that reaches a
plugin's own worker pool keeps the pool's ``shutdown_requested`` reason
(pinned in ``tests/unit/plugins/llm/test_pooled_executor.py``).
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts import PipelineRow
from elspeth.contracts.enums import RoutingMode
from elspeth.contracts.errors import GracefulShutdownError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.core.landscape.schema import node_states_table, routing_events_table, transform_errors_table
from elspeth.engine.executors.gate import GateExecutor
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.integration.pipeline import test_barrier_hold_payload as pipeline_fixture

_SOURCE_AND_TWO_SINKS = """
sources:
  docs:
    plugin: json
    on_success: arrived
    options:
      path: {input_path}
      format: jsonl
      on_validation_failure: discard
      schema: {{mode: observed}}
concurrency:
  max_workers: 1
sinks:
  out:
    plugin: json
    on_write_failure: discard
    options:
      path: {output_path}
      format: jsonl
      schema: {{mode: observed}}
  errors:
    plugin: json
    on_write_failure: discard
    options:
      path: ERRORS_PATH
      format: jsonl
      schema: {{mode: observed}}
"""

_LAST = """
  - name: last
    plugin: value_transform
    input: INPUT
    on_success: out
    on_error: errors
    options:
      schema: {{mode: observed}}
      operations:
        - target: n
          expression: "row['id'] * 10"
"""

_TWO_TRANSFORMS = """
transforms:
  - name: first
    plugin: value_transform
    input: arrived
    on_success: stepped
    on_error: errors
    options:
      schema: {{mode: observed}}
      operations:
        - target: m
          expression: "row['id'] + 1"
""" + _LAST.replace("INPUT", "stepped")

_GATE_THEN_TRANSFORM = """
gates:
  - name: keep
    input: arrived
    condition: "row['id'] > 0"
    on_error: discard
    routes: {{"true": kept, "false": discard}}
transforms:
""" + _LAST.replace("INPUT", "kept")

_ONE_TRANSFORM = "\ntransforms:\n" + _LAST.replace("INPUT", "arrived")


def _run_cancelled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, event: threading.Event) -> dict[str, Any]:
    errors_path = tmp_path / "errors.jsonl"
    monkeypatch.setattr(pipeline_fixture, "_SOURCE_AND_SINK", _SOURCE_AND_TWO_SINKS.replace("ERRORS_PATH", str(errors_path)))
    env = pipeline_fixture.build_pipeline(tmp_path, body, [{"id": 1}, {"id": 2}])
    catalog_sha256, catalog_source = env["catalog"]
    with pytest.raises(GracefulShutdownError):
        env["orchestrator"].run(
            env["config"],
            graph=env["graph"],
            settings=env["settings"],
            payload_store=env["payload_store"],
            openrouter_catalog_sha256=catalog_sha256,
            openrouter_catalog_source=catalog_source,
            shutdown_event=event,
        )
    env["errors_path"] = errors_path
    return env


def _audit(env: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Recorded transform-error reasons, and the mode of every routing event on a failed node state."""
    with env["db"].connection() as conn:
        errors = [json.loads(details)["reason"] for (details,) in conn.execute(select(transform_errors_table.c.error_details_json))]
        failed = select(node_states_table.c.state_id).where(node_states_table.c.error_json.is_not(None))
        modes = [mode for (mode,) in conn.execute(select(routing_events_table.c.mode).where(routing_events_table.c.state_id.in_(failed)))]
    return errors, modes


@pytest.mark.parametrize("earlier", ["transform", "gate", "attempt"])
def test_cancel_after_an_earlier_operation_diverts_the_row_with_its_own_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, earlier: str
) -> None:
    event = threading.Event()
    original_process = ValueTransform.process
    original_gate = GateExecutor.execute_config_gate
    calls: list[str] = []

    def record(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        calls.append(self.name)
        if earlier == "attempt":
            event.set()
            raise ConnectionError("connection reset")
        result = original_process(self, row, ctx)
        if earlier == "transform":
            event.set()
        return result

    def gate_then_cancel(self: GateExecutor, *args: Any, **kwargs: Any) -> Any:
        outcome = original_gate(self, *args, **kwargs)
        event.set()
        return outcome

    monkeypatch.setattr(ValueTransform, "process", record)
    if earlier == "gate":
        monkeypatch.setattr(GateExecutor, "execute_config_gate", gate_then_cancel)
    body = {"transform": _TWO_TRANSFORMS, "gate": _GATE_THEN_TRANSFORM, "attempt": _ONE_TRANSFORM}[earlier]
    env = _run_cancelled(tmp_path, monkeypatch, body, event)

    errors, modes = _audit(env)
    assert errors == ["cancelled_after_partial_work"]
    assert modes == [RoutingMode.DIVERT.value]
    # Nothing ran again: the earlier operation ran once and the cancelled transform was not started after the stop.
    assert len(calls) == (0 if earlier == "gate" else 1)
    assert [json.loads(line)["id"] for line in env["errors_path"].read_text().splitlines()] == [1]
    assert not env["output_path"].exists()
