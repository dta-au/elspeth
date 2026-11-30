"""A terminal coalesce's merged row reaches the coalesce's own sink on every fire path.

A coalesce whose ``on_success`` names a sink can fire three ways: on a branch's
arrival, on a branch's loss, and out of a claim (a timeout sweep or the
end-of-input flush). The merged row must land in the coalesce's sink whichever
way the merge fired, and whether or not the coalesce sits inside a branch of an
outer fork that has no closer of its own.

The out-of-claim fire is driven the way a deployment meets it: a stop request
lands after one branch has arrived at the coalesce, the other branch's claim is
handed back, and the run is resumed after the coalesce's timeout has passed.
The resume's timeout sweep then merges the branch that did arrive. An
end-of-input buffer ahead of the fork lets the source finish first, which a
resume requires.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update

from elspeth.config_loading import load_settings_from_yaml_string
from elspeth.contracts import PipelineRow
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.errors import AuditIntegrityError, GracefulShutdownError, OrchestrationInvariantError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose, SinkEffectInputKind
from elspeth.core.checkpoint import CheckpointManager, RecoveryManager
from elspeth.core.config import CheckpointSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import group_losses_table, node_states_table, runs_table, token_outcomes_table, token_work_items_table
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.coalesce_executor import CoalesceExecutor, CoalesceOutcome
from elspeth.engine.orchestrator import Orchestrator
from elspeth.engine.orchestrator.preflight import (
    assemble_and_validate_pipeline_config,
    execution_sink_bindings_for_runtime,
    execution_sinks_for_runtime,
    sink_effect_modes_from_runtime_bindings,
    validate_pipeline_sink_effect_capabilities,
)
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.infrastructure.runtime_factory import instantiate_plugins_from_config
from elspeth.plugins.transforms.llm.model_catalog import read_openrouter_catalog_snapshot_id
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.fixtures.passthrough_batch_plugins import passthrough_batch_plugins

_TIMEOUT_SECONDS = 30

_HEAD = """
sources:
  docs:
    plugin: json
    on_success: buffered
    options:
      path: {input_path}
      format: jsonl
      on_validation_failure: discard
      schema: {{mode: observed}}
concurrency:
  max_workers: 1
aggregations:
  - name: eof_buffer
    plugin: test_passthrough_identity_batch
    input: buffered
    on_success: SOURCE_TARGET
    on_error: discard
    trigger: {{count: 100}}
    output_mode: passthrough
    options:
      schema: {{mode: observed}}
sinks:
  out:
    plugin: json
    on_write_failure: discard
    options:
      path: {out_path}
      format: jsonl
      schema: {{mode: observed}}
  merged:
    plugin: json
    on_write_failure: discard
    options:
      path: {merged_path}
      format: jsonl
      schema: {{mode: observed}}
"""

_INNER = """
  - name: inner_fork
    input: INNER_INPUT
    condition: "True"
    routes: {{"true": fork, "false": discard}}
    fork_to: [inner_a1, inner_a2]
transforms:
  - name: mark_a1
    plugin: value_transform
    input: inner_a1
    on_success: in_a1
    on_error: out
    options:
      schema: {{mode: observed}}
      operations: [{{target: marker, expression: "'a1'"}}]
  - name: mark_a2
    plugin: value_transform
    input: inner_a2
    on_success: in_a2
    on_error: discard
    options:
      schema: {{mode: observed}}
      operations: [{{target: marker, expression: "'a2'"}}]
OUTER_TAIL
coalesce:
  - name: merge_inner
    branches: {{inner_a1: in_a1, inner_a2: in_a2}}
    policy: best_effort
    timeout_seconds: 30
    merge: nested
COALESCE_SUCCESS
"""

_TERMINAL = "    on_success: merged"

# The merged row continues through an ordinary transform before its sink.
_AFTER_MERGE = """
  - name: after_merge
    plugin: value_transform
    input: merge_inner
    on_success: merged
    on_error: discard
    options:
      schema: {{mode: observed}}
      operations: [{{target: after, expression: "'merge'"}}]
"""

_OUTER_FORK = """
gates:
  - name: outer_fork
    input: fork_input
    condition: "True"
    routes: {{"true": fork, "false": discard}}
    fork_to: [outer_a, outer_b]
"""

_OUTER_TAIL = """
  - name: tail_b
    plugin: value_transform
    input: outer_b
    on_success: out
    on_error: discard
    options:
      schema: {{mode: observed}}
      operations: [{{target: marker, expression: "'b'"}}]
"""

_SHAPES = {
    # The coalesce's fork is the only fork: no frame remains after the merge.
    "flat": (
        _HEAD.replace("SOURCE_TARGET", "inner_input")
        + "gates:"
        + _INNER.replace("INNER_INPUT", "inner_input").replace("OUTER_TAIL", "").replace("COALESCE_SUCCESS", _TERMINAL)
    ),
    # The same fork, with a transform between the coalesce and its sink.
    "flat-continuing": (
        _HEAD.replace("SOURCE_TARGET", "inner_input")
        + "gates:"
        + _INNER.replace("INNER_INPUT", "inner_input").replace("OUTER_TAIL", _AFTER_MERGE.strip("\n")).replace("COALESCE_SUCCESS", "")
    ),
    # The coalesce sits in one branch of an outer fork that has no closer.
    "inside-open-fork": (
        _HEAD.replace("SOURCE_TARGET", "fork_input")
        + _OUTER_FORK.rstrip("\n")
        + _INNER.replace("INNER_INPUT", "outer_a").replace("OUTER_TAIL", _OUTER_TAIL.strip("\n")).replace("COALESCE_SUCCESS", _TERMINAL)
    ),
}


def _build(tmp_path: Path, shape: str, settings_edit: Callable[[str], str] = str) -> dict[str, Any]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    input_path = tmp_path / "docs.jsonl"
    input_path.write_text(json.dumps({"id": 1, "value": 10}) + "\n")
    out_path = tmp_path / "out.jsonl"
    merged_path = tmp_path / "merged.jsonl"
    settings = load_settings_from_yaml_string(
        settings_edit(_SHAPES[shape]).format(input_path=input_path, out_path=out_path, merged_path=merged_path)
    )
    with passthrough_batch_plugins():
        bundle = instantiate_plugins_from_config(settings, preflight_mode=True, sink_effect_purpose=SinkEffectExecutionPurpose.FRESH)
    sinks = execution_sinks_for_runtime(settings, bundle.sinks)
    modes = sink_effect_modes_from_runtime_bindings(
        sinks,
        execution_sink_bindings_for_runtime(settings, bundle.sink_effect_bindings),
        purpose=SinkEffectExecutionPurpose.FRESH,
        configured_options={name: settings.sinks[name].options for name in sinks},
    )
    admission = validate_pipeline_sink_effect_capabilities(
        sinks, configured_modes=modes, required_input_kind=SinkEffectInputKind.PIPELINE_MEMBERS
    )
    graph = ExecutionGraph.from_plugin_instances(
        sources=bundle.sources,
        source_settings_map=bundle.source_settings_map,
        transforms=bundle.transforms,
        sinks=sinks,
        aggregations=bundle.aggregations,
        gates=list(settings.gates),
        coalesce_settings=list(settings.coalesce),
        max_bound_region_depth=settings.max_bound_region_depth,
    )
    graph.validate()
    graph.validate_edge_compatibility()
    config = assemble_and_validate_pipeline_config(
        sources=bundle.sources,
        transforms=bundle.transforms,
        sinks=bundle.sinks,
        aggregations=bundle.aggregations,
        settings=settings,
        graph=graph,
        sink_effect_modes=modes,
        sink_effect_admission=admission,
    )
    db = LandscapeDB(f"sqlite:///{tmp_path / 'audit.db'}")
    checkpoints = CheckpointManager(db)
    return {
        "db": db,
        "config": config,
        "graph": graph,
        "settings": settings,
        "checkpoints": checkpoints,
        "orchestrator": Orchestrator(
            db,
            checkpoint_manager=checkpoints,
            checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
        ),
        "payload_store": FilesystemPayloadStore(tmp_path / "payloads"),
        "out_path": out_path,
        "merged_path": merged_path,
    }


def _run(env: dict[str, Any], event: threading.Event | None = None) -> Any:
    catalog_sha256, catalog_source = read_openrouter_catalog_snapshot_id()
    return env["orchestrator"].run(
        env["config"],
        graph=env["graph"],
        settings=env["settings"],
        payload_store=env["payload_store"],
        shutdown_event=event,
        openrouter_catalog_sha256=catalog_sha256,
        openrouter_catalog_source=catalog_source,
    )


def _resume(env: dict[str, Any]) -> Any:
    with env["db"].connection() as conn:
        run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
    recovery = RecoveryManager(env["db"], env["checkpoints"])
    check = recovery.can_resume(run_id, env["graph"])
    assert check.can_resume, check.reason
    return env["orchestrator"].resume(
        resume_point=recovery.get_resume_point(run_id, env["graph"]),
        config=env["config"],
        graph=env["graph"],
        settings=env["settings"],
        payload_store=env["payload_store"],
    )


def _rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.mark.parametrize("shape", sorted(_SHAPES))
def test_arrival_fired_merge_reaches_the_coalesce_sink(tmp_path: Path, shape: str) -> None:
    env = _build(tmp_path, shape)

    _run(env)

    merged = _rows(env["merged_path"])
    assert len(merged) == 1
    assert set(merged[0]) >= {"inner_a1", "inner_a2"}
    assert [row["marker"] for row in _rows(env["out_path"])] == (["b"] if shape == "inside-open-fork" else [])


# The loss of the second branch fires the merge inside that branch's own claim. Where the
# coalesce feeds a sink directly, the merged row is handed on with no durable record of its
# pending write: the run refuses it and fails, and a resume refuses the run because the
# merged row is unaccounted for. Both refusals are loud. Owned by the barrier work in 0.8.20.
_LOSS_FIRED_INTO_A_SINK = pytest.mark.xfail(
    strict=True,
    raises=OrchestrationInvariantError,
    reason="a merge fired by a lost branch at a coalesce that feeds a sink has no durable sink handoff; the run fails loudly",
)


@pytest.mark.parametrize(
    ("shape", "lost"),
    [
        ("flat", "a1"),
        pytest.param("flat", "a2", marks=_LOSS_FIRED_INTO_A_SINK),
        ("flat-continuing", "a1"),
        ("flat-continuing", "a2"),
        ("inside-open-fork", "a1"),
        pytest.param("inside-open-fork", "a2", marks=_LOSS_FIRED_INTO_A_SINK),
    ],
)
def test_merge_fired_by_a_lost_branch_reaches_the_coalesce_sink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str, lost: str
) -> None:
    """One inner branch fails. The coalesce merges the branch it has: fired by the surviving
    branch's arrival when the other was lost first, and by the loss itself when it comes second."""
    original_process = ValueTransform.process

    def process(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        result = original_process(self, row, ctx)
        if result.row is not None and "marker" in result.row and result.row["marker"] == lost:
            return TransformResult.error({"reason": "deliberate_failure"}, retryable=False)
        return result

    monkeypatch.setattr(ValueTransform, "process", process)
    env = _build(tmp_path, shape)

    _run(env)

    merged = _rows(env["merged_path"])
    assert len(merged) == 1
    assert set(merged[0]) & {"inner_a1", "inner_a2"} == {"inner_a2" if lost == "a1" else "inner_a1"}


@pytest.mark.parametrize("shape", ["flat", "inside-open-fork"])
def test_merge_fired_by_a_lost_branch_into_a_sink_is_refused_loudly_and_stays_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    """Until that merge has a durable sink handoff, the run must not end as if it had written the row."""
    original_process = ValueTransform.process

    def process(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        result = original_process(self, row, ctx)
        if result.row is not None and "marker" in result.row and result.row["marker"] == "a2":
            return TransformResult.error({"reason": "deliberate_failure"}, retryable=False)
        return result

    monkeypatch.setattr(ValueTransform, "process", process)
    env = _build(tmp_path, shape)

    def status() -> str:
        with env["db"].connection() as conn:
            return str(conn.execute(select(runs_table.c.status)).scalar_one())

    with pytest.raises(OrchestrationInvariantError, match="no durable PENDING_SINK"):
        _run(env)
    assert status() == "failed"
    for _attempt in range(2):
        with pytest.raises(AuditIntegrityError, match="no completed outcome, no durable scheduler work item"):
            _resume(env)
        assert status() == "failed"
    assert _rows(env["merged_path"]) == []


class _SecondBranchFault(RuntimeError):
    """An ordinary plugin fault in the branch that has not arrived yet."""


@pytest.mark.parametrize("cut", ["stop", "fault"])
@pytest.mark.parametrize("shape", sorted(_SHAPES))
def test_timeout_fired_merge_reaches_the_coalesce_sink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str, cut: str) -> None:
    env = _build(tmp_path, shape)
    event = threading.Event()
    original_process = ValueTransform.process
    original_accept = CoalesceExecutor.accept
    seen: list[str] = []

    def record_branch(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        result = original_process(self, row, ctx)
        marker = result.row["marker"] if result.row is not None else None
        if marker in {"a1", "a2"}:
            if cut == "fault" and seen:
                raise _SecondBranchFault("fault in the second inner branch")
            seen.append(marker)
        return result

    def stop_once_the_first_branch_is_held(self: CoalesceExecutor, *args: Any, **kwargs: Any) -> CoalesceOutcome:
        outcome = original_accept(self, *args, **kwargs)
        if cut == "stop":
            event.set()
        return outcome

    with monkeypatch.context() as patcher:
        patcher.setattr(ValueTransform, "process", record_branch)
        patcher.setattr(CoalesceExecutor, "accept", stop_once_the_first_branch_is_held)
        with pytest.raises(GracefulShutdownError if cut == "stop" else _SecondBranchFault):
            _run(env, event)

    # One inner branch arrived and the coalesce holds it; the other has not
    # finished (handed back by the stop, or cut by the fault).
    assert len(seen) == 1
    with env["db"].connection() as conn:
        statuses = sorted(conn.execute(select(token_work_items_table.c.status)).scalars().all())
    assert "blocked" in statuses
    assert {"ready", "failed"} & set(statuses)
    assert _rows(env["merged_path"]) == []

    # The downtime outlasts the coalesce's timeout: a restored hold's age is
    # read from its durable hold time.
    with env["db"].engine.begin() as conn:
        held_at = conn.execute(
            select(token_work_items_table.c.barrier_blocked_at).where(token_work_items_table.c.status == "blocked")
        ).scalar_one()
        conn.execute(
            update(token_work_items_table)
            .where(token_work_items_table.c.status == "blocked")
            .values(barrier_blocked_at=held_at - timedelta(seconds=_TIMEOUT_SECONDS * 4))
        )
    _resume(env)

    merged = _rows(env["merged_path"])
    out = _rows(env["out_path"])
    assert [row for row in out if "inner_a1" in row or "inner_a2" in row] == []
    assert len(merged) == 1
    assert len(set(merged[0]) & {"inner_a1", "inner_a2"}) == 1


_FAILURE_REASONS = ("scope_group_failed", "incomplete_branches", "late_arrival_after_merge", "deliberate_failure")


def _failure_reasons(env: dict[str, Any]) -> list[str]:
    """Every recorded failure reason, read from the node states and the token outcomes."""
    with env["db"].connection() as conn:
        texts = [text for (text,) in conn.execute(select(node_states_table.c.error_json)).all() if text]
        texts += [text for (text,) in conn.execute(select(token_outcomes_table.c.context_json)).all() if text]
    return sorted(reason for text in texts for reason in _FAILURE_REASONS if reason in text)


@pytest.mark.xfail(
    strict=True,
    reason="a restored coalesce group does not carry the failure its lost branch already caused; "
    "the late branch is decided at end of input with a different reason. Owned by the barrier-restore work in 0.8.20, after this cancellation stack lands.",
)
def test_branch_arriving_after_its_group_failed_is_decided_the_same_after_a_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A require_all group fails closed when its first branch is lost. The other branch then arrives at a
    group that has already failed; a resume between the two must decide that branch as an uncut run does."""
    original_process = ValueTransform.process

    def lose_first_then(second: str) -> Any:
        calls: list[str] = []

        def process(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
            result = original_process(self, row, ctx)
            marker = result.row["marker"] if result.row is not None else None
            if marker not in {"a1", "a2"}:
                return result
            calls.append(marker)
            if len(calls) == 1:
                return TransformResult.error({"reason": "deliberate_failure"}, retryable=False)
            if second == "fault" and len(calls) == 2:
                raise _SecondBranchFault("fault in the second inner branch")
            return result

        return process

    def build(root: Path) -> dict[str, Any]:
        return _build(root, "flat", settings_edit=lambda text: text.replace("policy: best_effort", "policy: require_all"))

    control_env = build(tmp_path / "control")
    with monkeypatch.context() as patcher:
        patcher.setattr(ValueTransform, "process", lose_first_then("arrive"))
        control = _run(control_env).to_dict()

    env = build(tmp_path / "cut")
    with monkeypatch.context() as patcher:
        patcher.setattr(ValueTransform, "process", lose_first_then("fault"))
        with pytest.raises(_SecondBranchFault):
            _run(env)
    resumed = _resume(env).to_dict()

    control.pop("run_id")
    resumed.pop("run_id")
    assert "deliberate_failure" in _failure_reasons(control_env)
    assert _failure_reasons(env) == _failure_reasons(control_env)
    assert resumed == control


def test_stop_inside_the_last_claim_that_loses_a_branch_stamps_the_derived_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One branch is held at a require_all coalesce; the other branch's claim is the run's last work and is
    error-routed. The loss is applied inside that claim, so a stop that lands during it prevents nothing."""
    original_process = ValueTransform.process

    def lose_the_second_branch(event: threading.Event | None) -> Any:
        calls: list[str] = []

        def process(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
            result = original_process(self, row, ctx)
            marker = result.row["marker"] if result.row is not None else None
            if marker not in {"a1", "a2"}:
                return result
            calls.append(marker)
            if len(calls) == 2:
                if event is not None:
                    event.set()
                return TransformResult.error({"reason": "deliberate_failure"}, retryable=False)
            return result

        return process

    def build(root: Path) -> dict[str, Any]:
        return _build(root, "flat", settings_edit=lambda text: text.replace("policy: best_effort", "policy: require_all"))

    control_env = build(tmp_path / "control")
    with monkeypatch.context() as patcher:
        patcher.setattr(ValueTransform, "process", lose_the_second_branch(None))
        control = _run(control_env).to_dict()

    env = build(tmp_path / "stopped")
    event = threading.Event()
    with monkeypatch.context() as patcher:
        patcher.setattr(ValueTransform, "process", lose_the_second_branch(event))
        stopped = _run(env, event).to_dict()

    assert event.is_set()
    control.pop("run_id")
    stopped.pop("run_id")
    assert stopped == control
    assert control["status"] == "completed_with_failures"
    assert _failure_reasons(env) == _failure_reasons(control_env)
    with env["db"].connection() as conn:
        assert conn.execute(select(runs_table.c.status)).scalar_one() == "completed_with_failures"
        # The coalesce was told of the loss inside the claim, so the loss is
        # committed already adopted and nothing is left for a replay.
        epochs = conn.execute(select(group_losses_table.c.adopted_epoch)).scalars().all()
        assert len(epochs) == 1
        assert None not in epochs
