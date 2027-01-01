"""A merge fired by a lost branch at a coalesce that feeds a sink writes the merged row.

Under policy ``best_effort`` a coalesce merges the branches it has once every
branch is accounted for. When the LAST branch to be accounted for is lost (its
row errors and is routed away), the loss itself fires the merge, inside that
branch's own claim. Where the coalesce's ``on_success`` names a sink, the merged
row must reach that sink and the run must complete exactly as it does when the
surviving branch's ARRIVAL fires the same merge.

Each case runs twice on the same graph shape:

- the subject: with one worker the first-declared branch, ``inner_a1``, is
  processed first, so the failing ``inner_a2`` row is accounted for last and its
  loss fires the merge;
- the control: the two branches swap places in the settings (each keeps its own
  name, marker and ``on_error`` route), so the failing branch is processed
  first and ``inner_a1``'s arrival fires the same merge.

Two instruments prove which path each run took, so the comparison cannot pass
by both runs taking the same path: the order the worker processed the branches
in, and a spy on ``CoalesceExecutor.notify_branch_lost`` that records whether
the loss fired the merge.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.config_loading import load_settings_from_yaml_string
from elspeth.contracts import PipelineRow
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose, SinkEffectInputKind
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import group_losses_table, runs_table, token_outcomes_table, token_work_items_table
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
from tests.e2e.recovery.test_resume_late_follower_sink import _park_remaining_row
from tests.helpers.count_group_followers import exercise_restricted_follower

_HEAD = """
sources:
  docs:
    plugin: json
    on_success: SOURCE_TARGET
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
    on_error: discard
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
    on_error: discard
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
    # The coalesce's fork is the only fork, and the coalesce writes to its sink.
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

_A2_ROUTE_ANCHOR = "    input: inner_a2\n    on_success: in_a2\n    on_error: discard\n"
_A1_ROUTE_ANCHOR = "    input: inner_a1\n    on_success: in_a1\n    on_error: out\n"
_POLICY_ANCHOR = "    policy: best_effort\n    timeout_seconds: 30\n"


def _replace_once(text: str, anchor: str, replacement: str) -> str:
    assert text.count(anchor) == 1, f"settings anchor not found exactly once: {anchor!r}"
    return text.replace(anchor, replacement)


def _swap_branch_places(text: str) -> str:
    """Swap the two inner branches' places in the settings; each keeps its own name, marker and on_error route."""
    swapped = text.replace("a1", "\0").replace("a2", "a1").replace("\0", "a2")
    swapped = _replace_once(swapped, _A2_ROUTE_ANCHOR.replace("on_error: discard", "on_error: out"), _A2_ROUTE_ANCHOR)
    return _replace_once(swapped, _A1_ROUTE_ANCHOR.replace("on_error: out", "on_error: discard"), _A1_ROUTE_ANCHOR)


def _edit(*, a2_route: str, loss_last: bool, policy: str = "best_effort") -> Callable[[str], str]:
    def edit(text: str) -> str:
        if not loss_last:
            text = _swap_branch_places(text)
        if a2_route == "sink":
            text = _replace_once(text, _A2_ROUTE_ANCHOR, _A2_ROUTE_ANCHOR.replace("on_error: discard", "on_error: out"))
        if policy == "require_all":
            text = _replace_once(text, _POLICY_ANCHOR, "    policy: require_all\n")
        return text

    return edit


def _build(tmp_path: Path, shape: str, settings_edit: Callable[[str], str]) -> dict[str, Any]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    input_path = tmp_path / "docs.jsonl"
    input_path.write_text(json.dumps({"id": 1, "value": 10}) + "\n")
    out_path = tmp_path / "out.jsonl"
    merged_path = tmp_path / "merged.jsonl"
    settings = load_settings_from_yaml_string(
        settings_edit(_SHAPES[shape]).format(input_path=input_path, out_path=out_path, merged_path=merged_path)
    )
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
    return {
        "db": db,
        "config": config,
        "graph": graph,
        "settings": settings,
        "orchestrator": Orchestrator(db),
        "payload_store": FilesystemPayloadStore(tmp_path / "payloads"),
        "out_path": out_path,
        "merged_path": merged_path,
    }


def _rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _sorted_rows(path: Path) -> list[str]:
    return sorted(json.dumps(row, sort_keys=True) for row in _rows(path))


def _run_and_observe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str, settings_edit: Callable[[str], str]) -> dict[str, Any]:
    """Run one graph in which the inner_a2 row errors; return what the run wrote and which path fired the merge."""
    original_process = ValueTransform.process
    original_notify = CoalesceExecutor.notify_branch_lost
    loss_fired_merges: list[bool] = []
    branch_order: list[str] = []

    def process(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        result = original_process(self, row, ctx)
        if result.row is not None and "marker" in result.row and result.row["marker"] in {"a1", "a2"}:
            branch_order.append(result.row["marker"])
        if result.row is not None and "marker" in result.row and result.row["marker"] == "a2":
            return TransformResult.error({"reason": "deliberate_failure"}, retryable=False)
        return result

    def notify(self: CoalesceExecutor, *args: Any, **kwargs: Any) -> CoalesceOutcome | None:
        outcome = original_notify(self, *args, **kwargs)
        loss_fired_merges.append(outcome is not None and outcome.merged_token is not None)
        return outcome

    env = _build(tmp_path, shape, settings_edit)
    catalog_sha256, catalog_source = read_openrouter_catalog_snapshot_id()
    with monkeypatch.context() as patcher:
        patcher.setattr(ValueTransform, "process", process)
        patcher.setattr(CoalesceExecutor, "notify_branch_lost", notify)
        result = env["orchestrator"].run(
            env["config"],
            graph=env["graph"],
            settings=env["settings"],
            payload_store=env["payload_store"],
            openrouter_catalog_sha256=catalog_sha256,
            openrouter_catalog_source=catalog_source,
        )
    summary = result.to_dict()
    summary.pop("run_id")
    with env["db"].connection() as conn:
        status = str(conn.execute(select(runs_table.c.status)).scalar_one())
        outcomes = sorted(
            (str(o), str(p), str(s), int(c))
            for o, p, s, c in conn.execute(
                select(
                    token_outcomes_table.c.outcome,
                    token_outcomes_table.c.path,
                    token_outcomes_table.c.sink_name,
                    token_outcomes_table.c.completed,
                )
            ).all()
        )
        work_statuses = sorted(str(s) for s in conn.execute(select(token_work_items_table.c.status)).scalars().all())
    return {
        "summary": summary,
        "status": status,
        "outcomes": outcomes,
        "work_statuses": work_statuses,
        "merged": _sorted_rows(env["merged_path"]),
        "merged_rows": _rows(env["merged_path"]),
        "out": _sorted_rows(env["out_path"]),
        "loss_fired_merge": any(loss_fired_merges),
        "branch_order": branch_order,
    }


# Every work item a finished run leaves behind is settled: nothing ready, leased, held or waiting for a sink write.
_SETTLED = {TokenWorkStatus.TERMINAL.value, TokenWorkStatus.FAILED.value}


def _assert_same_as_arrival_fired(subject: dict[str, Any], control: dict[str, Any]) -> None:
    # The instrument: each run took the path it is meant to take.
    assert subject["branch_order"] == ["a1", "a2"], subject["branch_order"]
    assert control["branch_order"] == ["a2", "a1"], control["branch_order"]
    assert subject["loss_fired_merge"] is True, "subject: the lost branch's notification did not fire the merge"
    assert control["loss_fired_merge"] is False, "control: the merge was not fired by the surviving branch's arrival"
    # The control is itself a completed run that wrote the merged row of the surviving branch and left no work behind.
    assert control["status"] == "completed_with_failures"
    assert set(control["work_statuses"]) <= _SETTLED, control["work_statuses"]
    assert len(control["merged_rows"]) == 1
    assert set(control["merged_rows"][0]) & {"inner_a1", "inner_a2"} == {"inner_a1"}
    # The loss-fired merge writes and records exactly what the arrival-fired merge does.
    assert subject["merged"] == control["merged"]
    assert subject["out"] == control["out"]
    assert subject["status"] == control["status"]
    assert subject["summary"] == control["summary"]
    assert subject["outcomes"] == control["outcomes"]
    assert subject["work_statuses"] == control["work_statuses"]


@pytest.mark.parametrize("a2_route", ["discard", "sink"])
@pytest.mark.parametrize("shape", ["flat", "inside-open-fork"])
def test_merge_fired_by_the_last_lost_branch_reaches_the_coalesce_sink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str, a2_route: str
) -> None:
    """The coalesce writes straight to its sink: the loss-fired merge must be written and the run must complete."""
    subject = _run_and_observe(tmp_path / "loss", monkeypatch, shape, _edit(a2_route=a2_route, loss_last=True))
    control = _run_and_observe(tmp_path / "arrival", monkeypatch, shape, _edit(a2_route=a2_route, loss_last=False))

    _assert_same_as_arrival_fired(subject, control)


@pytest.mark.parametrize("a2_route", ["discard", "sink"])
def test_merge_fired_by_the_last_lost_branch_continues_past_the_coalesce(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, a2_route: str
) -> None:
    """Control: with a transform after the coalesce, the loss-fired merge continues as a work item."""
    subject = _run_and_observe(tmp_path / "loss", monkeypatch, "flat-continuing", _edit(a2_route=a2_route, loss_last=True))
    control = _run_and_observe(tmp_path / "arrival", monkeypatch, "flat-continuing", _edit(a2_route=a2_route, loss_last=False))

    _assert_same_as_arrival_fired(subject, control)
    assert [row["after"] for row in subject["merged_rows"]] == ["merge"]


@pytest.mark.parametrize("a2_route", ["discard", "sink"])
def test_peer_parks_loss_fired_merge_before_parent_disposition(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, a2_route: str) -> None:
    edit = _edit(a2_route=a2_route, loss_last=True)
    shape = "flat-continuing"
    solo = _run_and_observe(tmp_path / "solo", monkeypatch, shape, edit)
    assert solo["loss_fired_merge"] and solo["branch_order"] == ["a1", "a2"]
    assert solo["status"] == "completed_with_failures"
    assert [row["after"] for row in solo["merged_rows"]] == ["merge"]
    root = tmp_path / "joined"
    peer = _build(root, shape, edit)
    db = peer["db"]
    work = token_work_items_table.c
    losses = group_losses_table.c
    complete = TokenSchedulerRepository.complete_barrier
    handoffs: list[tuple[str, str]] = []

    def after_release(self: TokenSchedulerRepository, **kwargs: Any) -> int:
        count = complete(self, **kwargs)
        if kwargs["barrier_key"] == "merge_inner":
            [child] = kwargs["emitted_ready"]
            with db.connection() as conn:
                ready = conn.execute(select(token_work_items_table).where(work.status == "ready")).one()
                parent = conn.execute(select(token_work_items_table).where(work.status == "leased")).one()
            assert ready.token_id == child.token_id
            assert parent.node_id == peer["graph"].get_transform_id_map()[1]
            with exercise_restricted_follower():
                owner = _park_remaining_row(peer, ready.run_id)
            with db.connection() as conn:
                row = conn.execute(select(token_work_items_table).where(work.work_item_id == ready.work_item_id)).one()
                assert (row.status, row.pending_sink_name, row.lease_owner) == ("pending_sink", "merged", owner)
                assert row.row_payload_json != ready.row_payload_json
                assert self.deserialize_row_payload(row.row_payload_json)["after"] == "merge"
                assert conn.execute(select(work.token_id).where(work.status == "leased")).scalar_one() == parent.token_id
                # A discarded row's loss commits with its outcome. No loss is applied until the parent's claim closes.
                recorded = conn.execute(select(losses.token_id, losses.reason, losses.adopted_epoch)).all()
                assert recorded == ([(parent.token_id, "quarantined", None)] if a2_route == "discard" else [])
            handoffs.append((parent.token_id, child.token_id))
        return count

    try:
        monkeypatch.setattr(TokenSchedulerRepository, "complete_barrier", after_release)
        joined = _run_and_observe(root, monkeypatch, shape, edit)
        [(parent, merged)] = handoffs
        with db.connection() as conn:
            assert conn.execute(select(work.status).where(work.token_id == merged)).scalar_one() == "terminal"
            loss = conn.execute(select(group_losses_table)).one()
            assert (loss.closer_name, loss.member_key, loss.token_id) == ("merge_inner", "inner_a2", parent)
            assert loss.reason == ("quarantined" if a2_route == "discard" else "error_routed")
            assert loss.adopted_epoch == 1
        assert joined == solo
    finally:
        db.close()


@pytest.mark.parametrize(
    ("shape", "a2_route"),
    [("flat", "discard"), ("inside-open-fork", "discard"), ("inside-open-fork", "sink")],
)
def test_require_all_loss_fails_the_group_without_failing_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str, a2_route: str
) -> None:
    """Control: under require_all a loss fails the group instead of merging; the run still completes."""
    observed = _run_and_observe(tmp_path, monkeypatch, shape, _edit(a2_route=a2_route, loss_last=True, policy="require_all"))

    assert observed["loss_fired_merge"] is False
    assert observed["status"] == "completed_with_failures"
    assert set(observed["work_statuses"]) <= _SETTLED, observed["work_statuses"]
    assert observed["merged"] == []
