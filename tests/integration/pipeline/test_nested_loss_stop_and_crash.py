"""A group's failure that settles a member of an enclosing group, under a stop and under a fault.

An inner group that fails loses its enclosing group's member. The enclosing
closer is told of that loss in memory at the moment the inner group fails, and
the loss is committed as already applied. Two things follow and are measured
here at every point the engine reads the stop signal:

- a stop that finds nothing left to do must not end the run interrupted;
- a process that dies after that commit holds nothing in memory, so a resume
  with freshly built objects must rebuild the enclosing group from the durable
  record alone and end exactly as an uninterrupted run does.

The fault is an exception raised from the stop-signal read, and the resume uses
a newly opened database, a rebuilt graph and new plugin instances in the same
test process. It is not a killed operating-system process.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections import Counter
from collections.abc import Callable, Sequence
from contextlib import closing, suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from traceback import extract_stack
from typing import Any, NoReturn
from unittest.mock import patch

import pytest
from sqlalchemy import and_, delete, event, func, select, update

import elspeth.engine.orchestrator.resume as resume_module
from elspeth.config_loading import load_settings_from_yaml_string
from elspeth.contracts import PipelineRow
from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import CollectorGroupFailureReason, FrameKind, RunStatus
from elspeth.contracts.errors import AuditIntegrityError, GracefulShutdownError, OrchestrationInvariantError
from elspeth.contracts.group_binding_view import GroupBindingView
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose, SinkEffectInputKind
from elspeth.core.checkpoint import CheckpointManager
from elspeth.core.checkpoint.recovery import RecoveryManager, group_binding_view_from_graph
from elspeth.core.config import CheckpointSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.group_settlement import FailedGroup, GroupSettlementReads
from elspeth.core.landscape.scheduler import BarrierRestoreReadModel
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
    collector_group_failures_table,
    group_losses_table,
    group_records_table,
    node_states_table,
    run_sources_table,
    runs_table,
    token_lineage_frames_table,
    token_outcomes_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.engine.coalesce_executor import CoalesceExecutor, CoalesceOutcome
from elspeth.engine.executors.collector import CollectorExecutor, CollectorOutcome
from elspeth.engine.orchestrator import Orchestrator
from elspeth.engine.orchestrator.preflight import (
    assemble_and_validate_pipeline_config,
    execution_sink_bindings_for_runtime,
    execution_sinks_for_runtime,
    sink_effect_modes_from_runtime_bindings,
    validate_pipeline_sink_effect_capabilities,
)
from elspeth.engine.orchestrator.run_state import ResumeState
from elspeth.engine.orchestrator.run_status import assert_bound_groups_settled_from_audit
from elspeth.engine.processor import RowProcessor
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.infrastructure.runtime_factory import instantiate_plugins_from_config
from elspeth.plugins.transforms.json_explode import JSONExplode
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.fixtures.passthrough_batch_plugins import passthrough_batch_plugins
from tests.helpers.postgres_target import postgres_test_target
from tests.helpers.stop_reads import asked_by_a_write
from tests.integration.pipeline.test_stop_probe_sweep import (
    Loses,
    _lose,
    _resume,
    _run,
    _signature,
    _status,
    _StopAtRead,
    _undecided_tokens,
    _writes,
    _wrote_only_control_rows,
    sweep_stops,
    tally,
)
from tests.unit.core.landscape.test_scheduler_repository_group_losses import _capture_sqlite_reads, _replay_sqlite_read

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
sinks:
  out:
    plugin: json
    on_write_failure: discard
    options:
      path: {out_path}
      format: jsonl
      schema: {{mode: observed}}
aggregations:
  - name: eof_buffer
    plugin: test_passthrough_identity_batch
    input: buffered
    on_success: fork_input
    on_error: discard
    trigger: {{count: 100}}
    output_mode: passthrough
    options:
      schema: {{mode: observed}}
gates:
  - name: outer_fork
    input: fork_input
    condition: "True"
    on_error: discard
    routes: {{"true": fork, "false": discard}}
    fork_to: [outer_a, outer_b]
"""


def _mark(name: str, source: str, target: str, value: str) -> str:
    return f"""
  - name: {name}
    plugin: value_transform
    input: {source}
    on_success: {target}
    on_error: discard
    options:
      schema: {{{{mode: observed}}}}
      operations: [{{{{target: {name}, expression: "'{value}'"}}}}]"""


# The other outer branch runs through a collector group of its own, so it reaches the
# enclosing closer some passes after the first branch's group has failed.
_LATE_BRANCH = """
  - name: explode_b
    plugin: json_explode
    input: outer_b
    on_success: b_page_in
    on_error: discard
    options:
      array_field: more
      output_field: extra
      schema: {{mode: observed}}
  - name: lift_b
    plugin: value_transform
    input: b_page_in
    on_success: b_pages
    on_error: discard
    options:
      schema: {{mode: observed}}
      operations:
        - target: m
          expression: "row['extra'] * 10\""""

_LATE_CLOSER = """
  - name: stitch_b
    plugin: batch_stats
    input: b_pages
    on_success: b_out
    options:
      value_field: m
      schema: {{mode: observed}}"""

_LATE_SCOPE = """
  - name: late_pages
    opener: explode_b
    closer: stitch_b
    policy: require_all"""

_INNER_FORK = """
  - name: inner_fork
    input: outer_a
    condition: "True"
    on_error: discard
    routes: {{"true": fork, "false": discard}}
    fork_to: [inner_a1, inner_a2]
transforms:"""

_INNER_COALESCE = """
coalesce:
  - name: merge_inner
    branches: {{inner_a1: in_a1, inner_a2: in_a2}}
    policy: require_all
    merge: nested"""

_INNER_SCOPE = """
transforms:
  - name: explode
    plugin: json_explode
    input: outer_a
    on_success: page_in
    on_error: discard
    options:
      array_field: items
      output_field: item
      schema: {{mode: observed}}
  - name: lift
    plugin: value_transform
    input: page_in
    on_success: pages
    on_error: discard
    options:
      schema: {{mode: observed}}
      operations:
        - target: n
          expression: "row['item'] * 10\""""

_SCOPE_CLOSER = """
collectors:
  - name: stitch
    plugin: batch_stats
    input: pages
    on_success: stitched
    options:
      value_field: n
      schema: {{mode: observed}}"""

_INNER_SCOPE_DECLARED = """
scopes:
  - name: document_pages
    opener: explode
    closer: stitch
    policy: require_all"""

_OUTER_COALESCE = """
  - name: merge_outer
    branches: {{outer_a: INNER, outer_b: b_out}}
    policy: require_all
    merge: nested
    on_success: out
"""

_OUTER_ROW_UNION = """
row_unions:
  - name: union_ab
    branches: {{outer_a: stitched, outer_b: b_out}}
    on_success: union_release
"""


def _loses_item(lost: int) -> Loses:
    return lambda transform, row: transform._operations[0].expression == "row['item'] * 10" and row["item"] == lost


_DOCS = [{"id": 1, "value": 10, "items": [1, 2], "more": [7, 8]}]

# The other outer branch as two plain transforms: it reaches the enclosing closer early, so
# the enclosing group settles in the very step that records the first branch's loss.
_PROMPT_BRANCH = _mark("tail_b", "outer_b", "b_1", "b") + _mark("tail_b2", "b_1", "b_out", "b2")


def _nested_fork(*, late_sibling: bool) -> str:
    sibling = _LATE_BRANCH + "\ncollectors:" + _LATE_CLOSER + "\nscopes:" + _LATE_SCOPE if late_sibling else _PROMPT_BRANCH
    return (
        _HEAD.rstrip("\n")
        + _INNER_FORK
        + _mark("mark_a1", "inner_a1", "in_a1", "a1")
        + _mark("mark_a2", "inner_a2", "in_a2", "a2")
        + sibling
        + _INNER_COALESCE
        + _OUTER_COALESCE.replace("INNER", "merge_inner")
    )


def _nested_scope(*, late_sibling: bool, more_transforms: str = "") -> str:
    head = _HEAD.rstrip("\n") + _INNER_SCOPE
    if late_sibling:
        return head + _LATE_BRANCH + more_transforms + _SCOPE_CLOSER + _LATE_CLOSER + _INNER_SCOPE_DECLARED + _LATE_SCOPE
    return head + _PROMPT_BRANCH + more_transforms + _SCOPE_CLOSER + _INNER_SCOPE_DECLARED


def _both_inner_branches(transform: ValueTransform, _row: object) -> bool:
    return transform._operations[0].expression in {"'a1'", "'a2'"}


def _both_collector_items(transform: ValueTransform, row: Any) -> bool:
    return transform._operations[0].expression == "row['item'] * 10" and row["item"] in {1, 2}


def _both_outer_branches(transform: ValueTransform, row: Any) -> bool:
    return _both_inner_branches(transform, row) or transform._operations[0].expression == "'b'"


_FINALIZE = _mark("finalize", "union_release", "out", "done")
_OUTER_COALESCE_OVER_SCOPE = "\ncoalesce:" + _OUTER_COALESCE.replace("INNER", "stitched")


def _best_effort(settings: str) -> str:
    """The enclosing coalesce, declared last, merges the branches it has once every branch is accounted for."""
    before, policy, after = settings.rpartition("policy: require_all")
    return before + policy.replace("require_all", "best_effort") + "\n    timeout_seconds: 30" + after


# name -> (settings, the transform call that fails). In the first three the enclosing group
# is still open when the inner group fails; in the "-settled-at-once" three it settles in
# the same step, so nothing is left to do afterwards.
_SHAPES: dict[str, tuple[str, Loses]] = {
    # a failed inner coalesce loses a member of an enclosing coalesce
    "coalesce-in-coalesce": (_nested_fork(late_sibling=True), _writes("a2")),
    # the same under an enclosing coalesce that merges what it has: the merge records the lost branch
    "coalesce-in-best-effort-coalesce": (_best_effort(_nested_fork(late_sibling=True)), _writes("a2")),
    # a failed collector group loses a member of an enclosing coalesce
    "collector-in-coalesce": (_nested_scope(late_sibling=True) + _OUTER_COALESCE_OVER_SCOPE, _loses_item(2)),
    "collector-in-best-effort-coalesce": (
        _best_effort(_nested_scope(late_sibling=True) + _OUTER_COALESCE_OVER_SCOPE),
        _loses_item(2),
    ),
    # a failed collector group loses a member of an enclosing row union
    "collector-in-row-union": (_nested_scope(late_sibling=True, more_transforms=_FINALIZE) + _OUTER_ROW_UNION, _loses_item(2)),
    "coalesce-in-coalesce-settled-at-once": (_nested_fork(late_sibling=False), _writes("a2")),
    "collector-in-coalesce-settled-at-once": (_nested_scope(late_sibling=False) + _OUTER_COALESCE_OVER_SCOPE, _loses_item(2)),
    "collector-in-row-union-settled-at-once": (
        _nested_scope(late_sibling=False, more_transforms=_FINALIZE) + _OUTER_ROW_UNION,
        _loses_item(2),
    ),
    # every inner branch lost: the inner group fails holding no member
    "coalesce-in-coalesce-losing-both": (_nested_fork(late_sibling=True), _both_inner_branches),
    "coalesce-in-coalesce-losing-both-settled-at-once": (_nested_fork(late_sibling=False), _both_inner_branches),
    "coalesce-in-coalesce-losing-first": (_nested_fork(late_sibling=True), _writes("a1")),
    "collector-in-coalesce-losing-all": (_nested_scope(late_sibling=True) + _OUTER_COALESCE_OVER_SCOPE, _both_collector_items),
    "both-outer-branches-lost": (_nested_fork(late_sibling=False), _both_outer_branches),
}

_MERGES_WHAT_IT_HAS = ["coalesce-in-best-effort-coalesce", "collector-in-best-effort-coalesce"]
_OPEN_ENCLOSING_GROUP = ["coalesce-in-coalesce", "collector-in-coalesce", "collector-in-row-union", *_MERGES_WHAT_IT_HAS]
_SETTLED_AT_ONCE = [
    "coalesce-in-coalesce-settled-at-once",
    "collector-in-coalesce-settled-at-once",
    "collector-in-row-union-settled-at-once",
]

# A failed inner group can be rebuilt from durable member losses. Every stop and
# fault cut must either leave the source unread or resume to the control record.
_HELD_NOTHING = "coalesce-in-coalesce-losing-both"
_REFUSED_STOPS: dict[str, int] = {}
_REFUSED_FAULTS: dict[str, int] = {}


def _build(
    root: Path,
    shape: str,
    *,
    purpose: SinkEffectExecutionPurpose = SinkEffectExecutionPurpose.FRESH,
    database_url: str | None = None,
    docs: list[dict[str, Any]] = _DOCS,
) -> dict[str, Any]:
    """Build the pipeline through the production path, with every object new."""
    settings_yaml, _loses = _SHAPES[shape]
    root.mkdir(parents=True, exist_ok=True)
    input_path = root / "docs.jsonl"
    if purpose is SinkEffectExecutionPurpose.FRESH:
        input_path.write_text("\n".join(json.dumps(doc) for doc in docs) + "\n")
    settings = load_settings_from_yaml_string(settings_yaml.format(input_path=input_path, out_path=root / "out.jsonl"))
    with passthrough_batch_plugins():
        bundle = instantiate_plugins_from_config(settings, preflight_mode=True, sink_effect_purpose=purpose)
    sinks = execution_sinks_for_runtime(settings, bundle.sinks)
    if purpose is SinkEffectExecutionPurpose.RESUME:
        for sink in sinks.values():
            sink.configure_for_resume()
    modes = sink_effect_modes_from_runtime_bindings(
        sinks,
        execution_sink_bindings_for_runtime(settings, bundle.sink_effect_bindings),
        purpose=purpose,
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
        coalesce_settings=list(settings.coalesce) if settings.coalesce else None,
        row_union_settings=list(settings.row_unions) if settings.row_unions else None,
        collectors=bundle.collectors,
        scope_settings=list(settings.scopes) if settings.scopes else None,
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
    db = LandscapeDB.from_url(database_url or f"sqlite:///{root / 'audit.db'}")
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
        "payload_store": FilesystemPayloadStore(root / "payloads"),
    }


def _builder(shape: str) -> Callable[[Path], dict[str, Any]]:
    return lambda root: _build(root, shape)


def _escalated_losses(env: dict[str, Any]) -> list[int | None]:
    """The adoption epoch of every loss that an inner group's failure recorded against an enclosing member."""
    with env["db"].connection() as conn:
        return [
            epoch
            for (epoch,) in conn.execute(
                select(group_losses_table.c.adopted_epoch).where(group_losses_table.c.reason == "group_failed")
            ).all()
        ]


def _lost_branches_in(value: object) -> list[tuple[tuple[str, str], ...]]:
    """Every ``branches_lost`` record inside one decoded audit context."""
    if isinstance(value, dict):
        found = [tuple(sorted(value["branches_lost"].items()))] if isinstance(value.get("branches_lost"), dict) else []
        return found + [inner for child in value.values() for inner in _lost_branches_in(child)]
    if isinstance(value, list):
        return [inner for child in value for inner in _lost_branches_in(child)]
    return []


def _record(env: dict[str, Any], root: Path, shape: str) -> tuple[Any, ...]:
    """The run as a reader sees it, with the lost branches each merge recorded and why each group failed.

    A merge that knew of a lost branch names it; one that did not know merges later and names none.
    """
    with env["db"].connection() as conn:
        contexts = [json.loads(text) for (text,) in conn.execute(select(node_states_table.c.context_after_json)).all() if text]
        errors = [json.loads(text) for (text,) in conn.execute(select(node_states_table.c.error_json)).all() if text]
    lost = Counter(record for context in contexts for record in _lost_branches_in(context))
    causes = Counter(
        (error["failure_reason"], tuple(sorted(error.get("branches_arrived", ()))))
        for error in errors
        if isinstance(error, dict) and "failure_reason" in error
    )
    return (*_signature(env, root), tuple(sorted(lost.items())), tuple(sorted(causes.items())))


def _leased_claims(env: dict[str, Any]) -> int:
    with env["db"].connection() as conn:
        return len(conn.execute(select(token_work_items_table.c.work_item_id).where(token_work_items_table.c.status == "leased")).all())


def test_an_inner_group_that_loses_every_branch_settles_its_enclosing_member(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shape = "coalesce-in-coalesce-losing-both-settled-at-once"
    monkeypatch.setattr(ValueTransform, "process", _lose(_SHAPES[shape][1], ValueTransform.process))
    env = _build(tmp_path, shape)

    _run(env, threading.Event())

    assert _status(env) == "completed_with_failures"
    assert _undecided_tokens(env) == []
    # The enclosing group failed because its member was lost, not because the end of input forced it.
    assert len(_escalated_losses(env)) == 1
    assert _record(env, tmp_path, shape)[-1] == ((("branch_lost:outer_a", ("outer_b",)), 1),)


def _loses_both_inner_branches_of(row_id: int) -> Loses:
    return lambda transform, row: _both_inner_branches(transform, row) and row["id"] == row_id


_TWO_DOCS = [*_DOCS, {"id": 2, "value": 20, "items": [3, 4], "more": [9, 10]}]

# A third bound level inside inner_a1: its own fork and require_all coalesce, which then
# stands as inner_a1's branch at merge_inner.
_THIRD_LEVEL = (
    _HEAD.rstrip("\n")
    + _INNER_FORK.replace("\ntransforms:", "")
    + """
  - name: deep_fork
    input: inner_a1
    condition: "True"
    on_error: discard
    routes: {{"true": fork, "false": discard}}
    fork_to: [deep_x1, deep_x2]
transforms:"""
    + _mark("mark_x1", "deep_x1", "in_x1", "x1")
    + _mark("mark_x2", "deep_x2", "in_x2", "x2")
    + _mark("mark_a2", "inner_a2", "in_a2", "a2")
    + _PROMPT_BRANCH
    + """
coalesce:
  - name: merge_deep
    branches: {{deep_x1: in_x1, deep_x2: in_x2}}
    policy: require_all
    merge: nested
  - name: merge_inner
    branches: {{inner_a1: merge_deep, inner_a2: in_a2}}
    policy: require_all
    merge: nested"""
    + _OUTER_COALESCE.replace("INNER", "merge_inner")
)


def _every_branch_below_outer_a(transform: ValueTransform, _row: object) -> bool:
    return transform._operations[0].expression in {"'x1'", "'x2'", "'a2'"}


_SHAPES["coalesce-depth-three-losing-all"] = (_THIRD_LEVEL, _every_branch_below_outer_a)
# The deepest row is the last to run, so its loss fails all three groups in one claim.
_SHAPES["coalesce-depth-three"] = (_THIRD_LEVEL, _writes("x2"))

# Both inner branches fork once more, so every branch merge_inner waits for is itself the
# member of a group: merge_inner has no loss of its own until a deeper failure reaches it.
_FOUR_LEAVES = (
    _HEAD.rstrip("\n")
    + _INNER_FORK.replace("\ntransforms:", "")
    + """
  - name: deep_fork_x
    input: inner_a1
    condition: "True"
    on_error: discard
    routes: {{"true": fork, "false": discard}}
    fork_to: [deep_x1, deep_x2]
  - name: deep_fork_y
    input: inner_a2
    condition: "True"
    on_error: discard
    routes: {{"true": fork, "false": discard}}
    fork_to: [deep_y1, deep_y2]
transforms:"""
    + _mark("mark_x1", "deep_x1", "in_x1", "x1")
    + _mark("mark_x2", "deep_x2", "in_x2", "x2")
    + _mark("mark_y1", "deep_y1", "in_y1", "y1")
    + _mark("mark_y2", "deep_y2", "in_y2", "y2")
    + _PROMPT_BRANCH
    + """
coalesce:
  - name: merge_deep_x
    branches: {{deep_x1: in_x1, deep_x2: in_x2}}
    policy: require_all
    merge: nested
  - name: merge_deep_y
    branches: {{deep_y1: in_y1, deep_y2: in_y2}}
    policy: require_all
    merge: nested
  - name: merge_inner
    branches: {{inner_a1: merge_deep_x, inner_a2: merge_deep_y}}
    policy: require_all
    merge: nested"""
    + _OUTER_COALESCE.replace("INNER", "merge_inner")
)


def _every_leaf(transform: ValueTransform, _row: object) -> bool:
    return transform._operations[0].expression in {"'x1'", "'x2'", "'y1'", "'y2'"}


_SHAPES["coalesce-depth-three-losing-every-leaf"] = (_FOUR_LEAVES, _every_leaf)


@pytest.mark.parametrize("losing_row", [1, 2], ids=["losing-row-released-first", "losing-row-released-last"])
def test_one_row_that_loses_every_inner_branch_fails_only_its_own_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, losing_row: int
) -> None:
    """The end-of-input batch releases both rows; the row that loses both inner branches fails alone, wherever it is released."""
    shape = "coalesce-in-coalesce-losing-both-settled-at-once"
    monkeypatch.setattr(ValueTransform, "process", _lose(_loses_both_inner_branches_of(losing_row), ValueTransform.process))
    env = _build(tmp_path, shape, docs=_TWO_DOCS)

    _run(env, threading.Event())

    assert _status(env) == "completed_with_failures"
    assert _undecided_tokens(env) == []
    assert len(_escalated_losses(env)) == 1
    assert _record(env, tmp_path, shape)[-1] == ((("branch_lost:outer_a", ("outer_b",)), 1),)
    written = [json.loads(line) for line in (tmp_path / "out.jsonl").read_text().splitlines()]
    assert [row["outer_b"]["id"] for row in written] == [3 - losing_row]


def test_a_failure_three_levels_deep_settles_the_outermost_member(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each level's failure reaches the next closer one intake pass after it is recorded, so the end of input waits for all of them."""
    shape = "coalesce-in-coalesce-in-coalesce-losing-every-branch"
    monkeypatch.setitem(_SHAPES, shape, (_THIRD_LEVEL, _every_branch_below_outer_a))
    monkeypatch.setattr(ValueTransform, "process", _lose(_every_branch_below_outer_a, ValueTransform.process))
    env = _build(tmp_path, shape)

    _run(env, threading.Event())

    assert _status(env) == "completed_with_failures"
    assert _undecided_tokens(env) == []
    # inner_a1 at merge_inner and outer_a at merge_outer, each escalated once
    assert len(_escalated_losses(env)) == 2
    assert ((("branch_lost:outer_a", ("outer_b",)), 1)) in _record(env, tmp_path, shape)[-1]


def _loses_in_row(expressions: frozenset[str], row_id: int) -> Loses:
    return lambda transform, row: transform._operations[0].expression in expressions and row["id"] == row_id


@pytest.mark.parametrize(
    ("lost", "verdicts"),
    [
        (frozenset({"'x1'", "'x2'", "'a2'"}), ((("branch_lost:outer_a", ("outer_b",)), 1),)),
        (
            frozenset({"'x1'", "'x2'"}),
            ((("branch_lost:inner_a1", ("inner_a2",)), 1), (("branch_lost:outer_a", ("outer_b",)), 1)),
        ),
    ],
    ids=["every-branch-below-outer_a", "both-deepest-branches"],
)
def test_a_failure_three_levels_deep_in_the_row_released_last_fails_only_that_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost: frozenset[str], verdicts: tuple[Any, ...]
) -> None:
    """The losing row is the last one the end-of-input batch releases, so its failures are still climbing when the batch ends.

    Each enclosing group fails because its member was lost, not because the end of input forced it, and
    every escalated loss has been told to its enclosing closer.
    """
    shape = "coalesce-in-coalesce-in-coalesce-losing-in-the-last-row"
    loses = _loses_in_row(lost, 2)
    monkeypatch.setitem(_SHAPES, shape, (_THIRD_LEVEL, loses))
    monkeypatch.setattr(ValueTransform, "process", _lose(loses, ValueTransform.process))
    env = _build(tmp_path, shape, docs=_TWO_DOCS)

    _run(env, threading.Event())

    assert _status(env) == "completed_with_failures"
    assert _undecided_tokens(env) == []
    escalated = _escalated_losses(env)
    assert len(escalated) == 2
    assert None not in escalated
    assert _record(env, tmp_path, shape)[-1] == verdicts
    written = [json.loads(line) for line in (tmp_path / "out.jsonl").read_text().splitlines()]
    assert [row["outer_b"]["id"] for row in written] == [1]


@pytest.mark.parametrize("trigger", [1, 100], ids=["released-per-row", "released-at-end-of-input"])
@pytest.mark.parametrize("outer_b", ["arrives", "lost"])
@pytest.mark.parametrize("policy", ["best_effort", "first"])
def test_an_inner_group_that_merges_early_and_loses_every_branch_settles_its_enclosing_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: str, outer_b: str, trigger: int
) -> None:
    """When an inner group that can merge early loses every branch, its failure is adopted as a member loss
    at the enclosing require_all closer.

    This holds whether the batch releases the row immediately or at end of input.
    """
    trigger_anchor = "trigger: {{count: 100}}"
    assert _HEAD.count(trigger_anchor) == 1, "Expected exactly one batch trigger in the template"
    head = _HEAD.replace(trigger_anchor, f"trigger: {{{{count: {trigger}}}}}")
    assert (head != _HEAD) == (trigger != 100)

    policy_anchor = "policy: require_all"
    assert _INNER_COALESCE.count(policy_anchor) == 1, "Expected exactly one inner coalesce policy in the template"
    inner = _INNER_COALESCE.replace(policy_anchor, f"policy: {policy}\n    timeout_seconds: 30")
    assert inner != _INNER_COALESCE
    settings = (
        head.rstrip("\n")
        + _INNER_FORK
        + _mark("mark_a1", "inner_a1", "in_a1", "a1")
        + _mark("mark_a2", "inner_a2", "in_a2", "a2")
        + _PROMPT_BRANCH
        + inner
        + _OUTER_COALESCE.replace("INNER", "merge_inner")
    )
    lost = frozenset({"'a1'", "'a2'"} | ({"'b'"} if outer_b == "lost" else set()))
    loses = _loses_in_row(lost, 1)
    shape = f"{policy}-coalesce-in-coalesce-losing-both"
    monkeypatch.setitem(_SHAPES, shape, (settings, loses))
    monkeypatch.setattr(ValueTransform, "process", _lose(loses, ValueTransform.process))
    forced: list[str | None] = []
    flush_pending = CoalesceExecutor.flush_pending

    def recording_flush_pending(self: CoalesceExecutor, *, coordination_token: CoordinationToken) -> list[CoalesceOutcome]:
        outcomes = flush_pending(self, coordination_token=coordination_token)
        forced.extend(outcome.failure_reason for outcome in outcomes)
        return outcomes

    monkeypatch.setattr(CoalesceExecutor, "flush_pending", recording_flush_pending)
    env = _build(tmp_path, shape)

    _run(env, threading.Event())

    assert _status(env) == "completed_with_failures"
    assert _undecided_tokens(env) == []
    with env["db"].connection() as conn:
        escalated = conn.execute(
            select(group_losses_table.c.closer_name, group_losses_table.c.member_key, group_losses_table.c.adopted_epoch).where(
                group_losses_table.c.reason == "group_failed"
            )
        ).all()
    # The ledger records one adopted loss against outer_a at merge_outer.
    assert [(closer, member) for closer, member, _epoch in escalated] == [("merge_outer", "outer_a")]
    assert None not in [epoch for _closer, _member, epoch in escalated]
    # The end of input did not force the enclosing group closed as incomplete.
    assert "incomplete_branches" not in forced
    verdicts = ((("branch_lost:outer_a", ("outer_b",)), 1),) if outer_b == "arrives" else ()
    assert _record(env, tmp_path, shape)[-1] == verdicts


@pytest.mark.parametrize("shape", [*_SETTLED_AT_ONCE, _HELD_NOTHING])
def test_a_stop_that_leaves_nothing_to_do_is_not_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record_property: Callable[[str, object], None], shape: str
) -> None:
    result = sweep_stops(tmp_path, monkeypatch, _builder(shape), _SHAPES[shape][1])

    print(tally(shape, result))
    for line in (*result.nothing_left, *result.silent, *result.refused_unsettled):
        print(line)
    record_property("tally", tally(shape, result))
    # The inner group failed and that failure was recorded against the enclosing member.
    assert "group_failed" in result.control_loss_reasons
    assert result.nothing_left == []
    assert result.silent == []
    assert result.refused_unsettled == []
    assert result.classes["resumed-equal"] > 0
    assert result.classes["refused-member-cannot-settle"] == _REFUSED_STOPS.get(shape, 0)


def _adopted_inner_losses(env: dict[str, Any]) -> set[str]:
    with env["db"].connection() as conn:
        return set(
            conn.execute(
                select(group_losses_table.c.member_key).where(
                    group_losses_table.c.closer_name == "merge_inner", group_losses_table.c.adopted_epoch.is_not(None)
                )
            )
            .scalars()
            .all()
        )


def _resume_with_stop_requested(env: dict[str, Any]) -> None:
    with env["db"].connection() as conn:
        run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
    recovery = RecoveryManager(env["db"], env["checkpoints"])
    stop = threading.Event()
    stop.set()
    # The generic preflight admission check would answer the stop before the
    # processing loop. This pipeline has no preflight hooks.
    assert not any(transform.requires_runtime_preflight for transform in env["config"].transforms)
    with patch.object(resume_module, "run_transform_runtime_preflights", autospec=True), pytest.raises(GracefulShutdownError):
        env["orchestrator"].resume(
            resume_point=recovery.get_resume_point(run_id, env["graph"]),
            config=env["config"],
            graph=env["graph"],
            settings=env["settings"],
            payload_store=env["payload_store"],
            shutdown_event=stop,
        )
    assert _status(env) == RunStatus.INTERRUPTED


def _matches_before_escalation_adoption(before: tuple[Any, ...], control: tuple[Any, ...]) -> bool:
    """Match the control except for status and adoption of the stopped run's escalations."""
    _, *before_facts, before_losses = before
    _, *control_facts, control_losses = control
    if before_facts != control_facts or len(before_losses) != len(control_losses):
        return False

    # The shared loss reader sorts by identity and reason before adoption.
    for before_loss, control_loss in zip(before_losses, control_losses, strict=True):
        *before_identity, before_reason, before_adopted = before_loss
        *control_identity, control_reason, control_adopted = control_loss
        if (before_identity, before_reason) != (control_identity, control_reason):
            return False
        if before_reason != "group_failed" and before_adopted != control_adopted:
            return False
    return True


def test_matching_stopped_losses_allows_pending_adoption_only_for_group_failures() -> None:
    opener_key = ("docs", 0, (False, 0), (), "")
    group_key = ("fork", False, opener_key)
    branch_a_key = ("docs", 0, (True, 1), (("fork", "branch_a"),), "")
    branch_b_key = ("docs", 0, (True, 1), (("fork", "branch_b"),), "")
    group_failed_identity = ("merge", group_key, "branch_a", branch_a_key)
    filtered_identity = ("merge", group_key, "branch_b", branch_b_key)

    pending_group_failure = (*group_failed_identity, "group_failed", False)
    adopted_group_failure = (*group_failed_identity, "group_failed", True)
    adopted_filter_loss = (*filtered_identity, "dropped_by_filter", True)
    control = (str(RunStatus.FAILED), (), (), (), (adopted_group_failure, adopted_filter_loss))
    stopped_facts = (str(RunStatus.INTERRUPTED), (), (), ())

    before = (*stopped_facts, (pending_group_failure, adopted_filter_loss))
    assert _matches_before_escalation_adoption(before, control)

    pending_filter_loss = (*filtered_identity, "dropped_by_filter", False)
    before_with_pending_filter_loss = (*stopped_facts, (pending_group_failure, pending_filter_loss))
    assert not _matches_before_escalation_adoption(before_with_pending_filter_loss, control)

    relabelled_group_failure = (*group_failed_identity, "dropped_by_filter", False)
    before_with_changed_reason = (*stopped_facts, (relabelled_group_failure, adopted_filter_loss))
    assert not _matches_before_escalation_adoption(before_with_changed_reason, control)


def test_a_stop_owing_only_a_parked_group_failure_is_interrupted_and_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record_property: Callable[[str, object], None]
) -> None:
    """Interrupted stops converge to the uninterrupted record once the source is exhausted.

    A stop may leave a parked verdict whose enclosing loss is still unwritten.
    A second stop at resume entry must preserve that work. An interruption can
    also have the control's final outcomes while an escalation awaits adoption.
    """
    shape = "both-outer-branches-lost"
    monkeypatch.setattr(ValueTransform, "process", _lose(_SHAPES[shape][1], ValueTransform.process))
    control_root = tmp_path / "control"
    control_env = _build(control_root, shape)
    counting = _StopAtRead()
    _run(control_env, counting)
    control = _signature(control_env, control_root)
    control_env["db"].close()
    statuses: Counter[str] = Counter()
    parked_only: list[int] = []
    interrupted_owing_a_loss: list[int] = []
    for stop_at in range(1, counting.reads):
        root = tmp_path / f"stop-{stop_at}"
        env = _build(root, shape)
        try:
            with suppress(GracefulShutdownError):
                _run(env, _StopAtRead(stop_at))
            status = _status(env)
            statuses[status] += 1
            if status != RunStatus.INTERRUPTED:
                continue
            before = _signature(env, root)
            escalated = _escalated_losses(env)
            parked = not escalated and _adopted_inner_losses(env) == {"inner_a1", "inner_a2"}
            if parked:
                parked_only.append(stop_at)
            elif _matches_before_escalation_adoption(before, control):
                assert None in escalated, f"stop {stop_at} interrupted with every escalation adopted"
                interrupted_owing_a_loss.append(stop_at)
        finally:
            env["db"].close()

        if parked:
            stopped_resume = _build(root, shape, purpose=SinkEffectExecutionPurpose.RESUME)
            try:
                _resume_with_stop_requested(stopped_resume)
                assert _escalated_losses(stopped_resume) == []
            finally:
                stopped_resume["db"].close()

        fresh = _build(root, shape, purpose=SinkEffectExecutionPurpose.RESUME)
        try:
            refused = _resume(fresh)
            if refused is ResumeRefusalCause.SOURCE_NOT_EXHAUSTED:
                assert not parked, f"stop {stop_at} parked a failure with a source still unread"
                assert _undecided_tokens(fresh) == [], f"stop {stop_at} left an undecided token"
                assert _wrote_only_control_rows(before, control), f"stop {stop_at} wrote a different sink row"
                continue
            assert refused is None, f"stop {stop_at} refused resume: {refused}"
            seen = _signature(fresh, root)
            assert seen == control, f"stop {stop_at} resumed to a different record"
        finally:
            fresh["db"].close()

    summary = (
        f"parked-failure stops [{shape}]: reads={counting.reads - 1} statuses={dict(sorted(statuses.items()))} "
        f"parked_only={parked_only} interrupted_owing_a_loss={len(interrupted_owing_a_loss)}"
    )
    print(summary)
    record_property("tally", summary)
    assert statuses["failed"] == 0
    # The last lost row's error result, seen beside the stop, and the two looks of the end-of-input flush after it.
    assert len(parked_only) == 3
    assert len(interrupted_owing_a_loss) == 13


@pytest.mark.parametrize("shape", [*_OPEN_ENCLOSING_GROUP, *_SETTLED_AT_ONCE])
def test_a_loss_recorded_as_the_enclosing_closer_is_told_is_never_replayed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    monkeypatch.setattr(ValueTransform, "process", _lose(_SHAPES[shape][1], ValueTransform.process))
    replayed: list[str] = []
    original_adopt = TokenSchedulerRepository.adopt_group_losses

    def recording_adopt(self: TokenSchedulerRepository, **kwargs: Any) -> Any:
        replayed.extend(kwargs["loss_ids"])
        return original_adopt(self, **kwargs)

    monkeypatch.setattr(TokenSchedulerRepository, "adopt_group_losses", recording_adopt)
    env = _build(tmp_path, shape)

    _run(env, threading.Event())

    with env["db"].connection() as conn:
        escalated = conn.execute(
            select(group_losses_table.c.loss_id, group_losses_table.c.adopted_epoch).where(group_losses_table.c.reason == "group_failed")
        ).all()
    assert len(escalated) == 1
    assert escalated[0].adopted_epoch is not None
    assert escalated[0].loss_id not in replayed


class _ProcessFault(RuntimeError):
    """Stands in for the process dying at a point where the engine reads the stop signal."""


def test_resumes_staged_loss_after_sibling_collector_releases_to_transform(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings, loses = _SHAPES[_HELD_NOTHING]
    shape = "transform-before-outer"
    settings = settings.replace(_LATE_BRANCH, _LATE_BRANCH + _mark("post_b", "b_intermediate", "b_out", "post"))
    settings = settings.replace(_LATE_CLOSER, _LATE_CLOSER.replace("on_success: b_out", "on_success: b_intermediate"))
    monkeypatch.setitem(_SHAPES, shape, (settings, loses))
    monkeypatch.setattr(ValueTransform, "process", _lose(loses, ValueTransform.process))
    control_root = tmp_path / "control"
    control = _build(control_root, shape)
    _run(control, threading.Event())
    expected = _record(control, control_root, shape)
    assert (("branch_lost:outer_a", ("outer_b",)), 1) in expected[-1]
    control["db"].close()
    stage = TokenSchedulerRepository.stage_escalation_loss

    def interrupt_after_stage(scheduler: TokenSchedulerRepository, **kwargs: Any) -> bool:
        assert stage(scheduler, **kwargs)
        raise _ProcessFault("enclosing loss committed")

    env = _build(tmp_path, shape)
    with monkeypatch.context() as patch:
        patch.setattr(TokenSchedulerRepository, "stage_escalation_loss", interrupt_after_stage)
        with pytest.raises(_ProcessFault, match="enclosing loss committed"):
            _run(env, threading.Event())
    db = env["db"]
    with db.connection() as conn:
        row = conn.execute(select(token_work_items_table).where(token_work_items_table.c.status == "ready")).one()
    scheduler = TokenSchedulerRepository(db.engine)
    (loss,) = scheduler.list_unadopted_group_losses(run_id=row.run_id)
    assert row.node_id != row.coalesce_node_id
    assert row.coalesce_node_id is not None
    assert scheduler.group_losses.has_pending_coalesce_sibling(loss, node_id=row.coalesce_node_id)
    db.close()
    fresh = _build(tmp_path, shape, purpose=SinkEffectExecutionPurpose.RESUME)
    try:
        assert _resume(fresh) is None
        assert _record(fresh, tmp_path, shape) == expected
        assert _undecided_tokens(fresh) == []
    finally:
        fresh["db"].close()


@pytest.mark.testcontainer
def test_postgres_resumes_after_staging_loss_with_sibling_queued_at_closer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ValueTransform, "process", _lose(_SHAPES[_HELD_NOTHING][1], ValueTransform.process))
    stage = TokenSchedulerRepository.stage_escalation_loss

    def interrupt_after_stage(scheduler: TokenSchedulerRepository, **kwargs: Any) -> bool:
        assert stage(scheduler, **kwargs)
        raise _ProcessFault("enclosing loss committed")

    with postgres_test_target(driver="psycopg") as url:
        env = _build(tmp_path, _HELD_NOTHING, database_url=url)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(TokenSchedulerRepository, "stage_escalation_loss", interrupt_after_stage)
                with pytest.raises(_ProcessFault, match="enclosing loss committed"):
                    _run(env, threading.Event())
            db = env["db"]
            with db.connection() as conn:
                run_id, node_id = conn.execute(
                    select(token_work_items_table.c.run_id, token_work_items_table.c.node_id).where(
                        token_work_items_table.c.status == "ready"
                    )
                ).one()
            scheduler = TokenSchedulerRepository(db.engine)
            (loss,) = scheduler.list_unadopted_group_losses(run_id=run_id)
            assert loss.member_key == "outer_a"
            has_sibling = scheduler.group_losses.has_pending_coalesce_sibling
            assert has_sibling(loss, node_id=node_id)
            assert not has_sibling(replace(loss, group_id="another-group"), node_id=node_id)
            assert not has_sibling(replace(loss, member_key="outer_b"), node_id=node_id)
            assert not has_sibling(loss, node_id="another-closer")
        finally:
            env["db"].close()

        fresh = _build(tmp_path, _HELD_NOTHING, purpose=SinkEffectExecutionPurpose.RESUME, database_url=url)
        try:
            assert _resume(fresh) is None
            failure_causes = _record(fresh, tmp_path, _HELD_NOTHING)[-1]
            assert (("branch_lost:outer_a", ("outer_b",)), 1) in failure_causes, failure_causes
            assert _undecided_tokens(fresh) == []
        finally:
            fresh["db"].close()


class _FaultAtRead(threading.Event):
    """A stop signal that is never set and raises at its n-th read; with no n it only counts."""

    def __init__(self, fault_at: int | None = None) -> None:
        super().__init__()
        self.reads = 0
        self._fault_at = fault_at

    def is_set(self) -> bool:
        if asked_by_a_write():
            return super().is_set()
        self.reads += 1
        if self.reads == self._fault_at:
            raise _ProcessFault(f"fault at stop-signal read {self.reads}")
        return super().is_set()


def test_entry_accepts_recoverable_group_while_terminal_refuses_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shape = _HELD_NOTHING
    monkeypatch.setattr(ValueTransform, "process", _lose(_SHAPES[shape][1], ValueTransform.process))
    env = _build(tmp_path, shape)
    with pytest.raises(_ProcessFault):
        # The first look at the stop signal after the verdict that leaves the enclosing group owed.
        _run(env, _FaultAtRead(121))
    with env["db"].connection() as conn:
        run_id = str(conn.execute(select(runs_table.c.run_id)).scalar_one())
    assert RecoveryManager(env["db"], env["checkpoints"]).can_resume(run_id, env["graph"]).can_resume
    with pytest.raises(OrchestrationInvariantError, match="never settled"):
        assert_bound_groups_settled_from_audit(env["db"], run_id, env["graph"])


def _outer_groups(env: dict[str, Any]) -> list[str]:
    """Every enclosing fork group, one per row."""
    with env["db"].connection() as conn:
        return sorted(
            str(group_id)
            for (group_id,) in conn.execute(
                select(token_lineage_frames_table.c.group_id).where(token_lineage_frames_table.c.member_key == "outer_a").distinct()
            ).all()
        )


def _forget_arrival(env: dict[str, Any], group_id: str) -> None:
    """Erase the hold that records outer_a of ``group_id`` arriving at merge_outer."""
    members = select(token_lineage_frames_table.c.token_id).where(
        token_lineage_frames_table.c.group_id == group_id, token_lineage_frames_table.c.member_key == "outer_a"
    )
    with env["db"].engine.begin() as conn:
        erased = conn.execute(
            update(token_work_items_table)
            .where(token_work_items_table.c.coalesce_name == "merge_outer", token_work_items_table.c.token_id.in_(members))
            .values(barrier_blocked_at=None)
        ).rowcount
    assert erased > 0


def _cut_at_last_read(tmp_path: Path, shape: str, *, docs: list[dict[str, Any]] = _DOCS) -> dict[str, Any]:
    """The run cut at its last stop-signal read: every row is done and its resume record is still kept."""
    counting = _FaultAtRead()
    control = _build(tmp_path / "control", shape, docs=docs)
    _run(control, counting)
    control["db"].close()
    env = _build(tmp_path / "cut", shape, docs=docs)
    with pytest.raises(_ProcessFault):
        _run(env, _FaultAtRead(counting.reads))
    return env


def _failed_groups(env: dict[str, Any], run_id: str) -> tuple[FailedGroup, ...]:
    factory = RecorderFactory(env["db"])
    return GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler).failed_groups(
        run_id=run_id, bindings=group_binding_view_from_graph(env["graph"]), restore=factory.barrier_restore
    )


def test_resume_after_empty_collector_verdict_preserves_filter_loss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty verdict can commit before the opener records its filter disposition or enclosing loss."""
    shape = "collector-in-coalesce-settled-at-once"

    def emit_empty(self: JSONExplode, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        return TransformResult.success_empty(success_reason={"action": "transformed"})

    monkeypatch.setattr(JSONExplode, "passes_through_input", True)
    monkeypatch.setattr(JSONExplode, "can_drop_rows", True)
    monkeypatch.setattr(JSONExplode, "process", emit_empty)
    docs = [dict(_DOCS[0], items=[])]
    control_root = tmp_path / "control"
    control = _build(control_root, shape, docs=docs)
    try:
        _run(control, threading.Event())
        expected = _record(control, control_root, shape)
        with control["db"].connection() as conn:
            control_loss_reason = conn.execute(
                select(group_losses_table.c.reason).where(
                    group_losses_table.c.closer_name == "merge_outer", group_losses_table.c.member_key == "outer_a"
                )
            ).scalar_one()
        assert control_loss_reason == "dropped_by_filter"
    finally:
        control["db"].close()

    notify_empty_group = CollectorExecutor.notify_empty_group

    def crash_after_verdict(self: CollectorExecutor, collector_name: str, group_id: str, ctx: PluginContext) -> CollectorOutcome:
        notify_empty_group(self, collector_name, group_id, ctx)
        raise _ProcessFault("empty collector verdict committed before opener disposition")

    crash_root = tmp_path / "crash"
    env = _build(crash_root, shape, docs=docs)
    try:
        with monkeypatch.context() as fault_patch:
            fault_patch.setattr(CollectorExecutor, "notify_empty_group", crash_after_verdict)
            with pytest.raises(_ProcessFault, match="empty collector verdict committed"):
                _run(env, threading.Event())
        with env["db"].connection() as conn:
            verdict = conn.execute(select(collector_group_failures_table)).one()
        assert verdict.failure_reason == "empty_expansion"
        factory = RecorderFactory(env["db"])
        record = factory.barrier_restore.get_group_record(run_id=verdict.run_id, group_id=verdict.group_id)
        assert record is not None and record.member_count == 0
        assert factory.execution.any_member_token_for_group(run_id=verdict.run_id, group_id=verdict.group_id) is None
        assert _failed_groups(env, verdict.run_id) == ()
        opener_path = factory.data_flow.load_lineage_paths(verdict.run_id, [record.opener_token_id])[record.opener_token_id]
        (enclosing,) = [frame for frame in opener_path if frame.kind is FrameKind.FORK and frame.member_key == "outer_a"]
    finally:
        env["db"].close()

    fresh = _build(crash_root, shape, purpose=SinkEffectExecutionPurpose.RESUME)
    try:
        assert _resume(fresh) is None
        losses = RecorderFactory(fresh["db"]).scheduler.list_group_losses(
            run_id=verdict.run_id, closer_names=frozenset({"merge_outer"}), group_id=enclosing.group_id
        )
        (loss,) = [loss for loss in losses if loss.member_key == "outer_a"]
        assert loss.reason == control_loss_reason
        assert loss.token_id == record.opener_token_id
        assert loss.adopted_epoch is not None
        assert _status(fresh) == RunStatus.COMPLETED_WITH_FAILURES
        assert _record(fresh, crash_root, shape) == expected
    finally:
        fresh["db"].close()


def test_resume_after_an_empty_openers_outcome_keeps_its_enclosing_loss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An opener with nothing to expand records its own outcome and its enclosing member's loss together."""
    shape = "collector-in-coalesce-settled-at-once"

    def emit_empty(self: JSONExplode, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        return TransformResult.success_empty(success_reason={"action": "transformed"})

    monkeypatch.setattr(JSONExplode, "passes_through_input", True)
    monkeypatch.setattr(JSONExplode, "can_drop_rows", True)
    monkeypatch.setattr(JSONExplode, "process", emit_empty)
    docs = [dict(_DOCS[0], items=[])]
    control_root = tmp_path / "control"
    control = _build(control_root, shape, docs=docs)
    try:
        _run(control, threading.Event())
        expected = _record(control, control_root, shape)
    finally:
        control["db"].close()

    record_filter_outcome = RowProcessor._record_dropped_by_filter_outcome

    def crash_after_outcome(self: RowProcessor, **kwargs: Any) -> None:
        record_filter_outcome(self, **kwargs)
        raise _ProcessFault("opener outcome committed")

    crash_root = tmp_path / "crash"
    env = _build(crash_root, shape, docs=docs)
    try:
        with monkeypatch.context() as fault_patch:
            fault_patch.setattr(RowProcessor, "_record_dropped_by_filter_outcome", crash_after_outcome)
            with pytest.raises(_ProcessFault, match="opener outcome committed"):
                _run(env, threading.Event())
        with env["db"].connection() as conn:
            verdict = conn.execute(select(collector_group_failures_table.c.failure_reason)).scalar_one()
            paths = conn.execute(select(token_outcomes_table.c.path).where(token_outcomes_table.c.completed == 1)).scalars().all()
        assert verdict == "empty_expansion"
        assert "filter_dropped" in paths
    finally:
        env["db"].close()

    fresh = _build(crash_root, shape, purpose=SinkEffectExecutionPurpose.RESUME, docs=docs)
    try:
        assert _resume(fresh) is None
        assert _record(fresh, crash_root, shape) == expected
    finally:
        fresh["db"].close()


def test_failed_groups_finds_only_failures_that_still_owe_an_enclosing_loss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shape = _HELD_NOTHING
    monkeypatch.setattr(ValueTransform, "process", _lose(_SHAPES[shape][1], ValueTransform.process))
    env = _cut_at_last_read(tmp_path, shape)
    try:
        escalated = _escalated_losses(env)
        assert escalated and None not in escalated
        with env["db"].connection() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()

        assert _failed_groups(env, run_id) == ()
        with env["db"].engine.begin() as conn:
            conn.execute(
                delete(group_losses_table).where(group_losses_table.c.run_id == run_id, group_losses_table.c.reason == "group_failed")
            )
        assert _failed_groups(env, run_id) != ()
    finally:
        env["db"].close()


def test_resume_skips_processing_when_every_enclosing_loss_is_already_adopted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shape = _HELD_NOTHING
    monkeypatch.setattr(ValueTransform, "process", _lose(_SHAPES[shape][1], ValueTransform.process))
    env = _cut_at_last_read(tmp_path, shape)
    try:
        escalated = _escalated_losses(env)
        assert escalated and None not in escalated
    finally:
        env["db"].close()

    fresh = _build(tmp_path / "cut", shape, purpose=SinkEffectExecutionPurpose.RESUME)
    try:
        coordinator = fresh["orchestrator"]._resume_coordinator
        with patch.object(coordinator, "process_resumed_rows", wraps=coordinator.process_resumed_rows) as process_resumed_rows:
            assert _resume(fresh) is None
        process_resumed_rows.assert_not_called()
        assert _status(fresh) == RunStatus.COMPLETED_WITH_FAILURES
    finally:
        fresh["db"].close()


@pytest.mark.parametrize("lineage", ["clean", "crossed-member", "frameless"])
def test_resume_work_decision_checks_unadopted_loss_lineage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lineage: str) -> None:
    shape = _HELD_NOTHING
    monkeypatch.setattr(ValueTransform, "process", _lose(_SHAPES[shape][1], ValueTransform.process))
    env = _cut_at_last_read(tmp_path, shape, docs=[_DOCS[0]])
    losses, frames = group_losses_table, token_lineage_frames_table
    try:
        with env["db"].connection() as conn:
            target = conn.execute(select(losses).where(losses.c.closer_name == "merge_outer", losses.c.reason == "group_failed")).one()
            assert target.adopted_epoch is not None
            if lineage == "crossed-member":
                token_id = conn.execute(
                    select(frames.c.token_id)
                    .where(
                        frames.c.run_id == target.run_id,
                        frames.c.group_id == target.group_id,
                        frames.c.member_key != target.member_key,
                        frames.c.kind == FrameKind.FORK.value,
                    )
                    .order_by(frames.c.token_id)
                    .limit(1)
                ).scalar_one()
            elif lineage == "frameless":
                token_id = conn.execute(
                    select(tokens_table.c.token_id)
                    .where(
                        tokens_table.c.run_id == target.run_id,
                        tokens_table.c.token_id.not_in(select(frames.c.token_id).where(frames.c.run_id == target.run_id)),
                    )
                    .order_by(tokens_table.c.token_id)
                    .limit(1)
                ).scalar_one()
            else:
                token_id = target.token_id
    finally:
        env["db"].close()

    fresh = _build(tmp_path / "cut", shape, purpose=SinkEffectExecutionPurpose.RESUME)
    db: LandscapeDB = fresh["db"]
    coordinator = fresh["orchestrator"]._resume_coordinator
    reconstruct = coordinator.reconstruct_resume_state
    read_losses = TokenSchedulerRepository.list_unadopted_group_losses
    at_decision = False
    decision_read = False
    decision_losses: list[str] | None = None

    def reconstruct_and_change_loss(*args: Any, **kwargs: Any) -> ResumeState:
        nonlocal at_decision
        state: ResumeState = reconstruct(*args, **kwargs)
        # The resume entry gates have run. The decision must verify the row it now reads.
        assert not state.has_restored_barrier_work
        assert state.factory.scheduler.count_active_work(run_id=target.run_id) == 0
        with db.engine.begin() as conn:
            changed = conn.execute(losses.update().where(losses.c.loss_id == target.loss_id).values(adopted_epoch=None, token_id=token_id))
            assert changed.rowcount == 1
        at_decision = True
        return state

    def observe_decision(repo: TokenSchedulerRepository, **kwargs: Any) -> Any:
        nonlocal decision_read, decision_losses
        if not at_decision or decision_read:
            return read_losses(repo, **kwargs)
        decision_read = True
        rows = read_losses(repo, **kwargs)
        decision_losses = [row.loss_id for row in rows]
        return rows

    def stop_at_processing(*_args: Any, **_kwargs: Any) -> NoReturn:
        raise _ProcessFault("clean loss reached processing")

    try:
        with monkeypatch.context() as observer:
            observer.setattr(coordinator, "reconstruct_resume_state", reconstruct_and_change_loss)
            observer.setattr(coordinator, "process_resumed_rows", stop_at_processing)
            observer.setattr(TokenSchedulerRepository, "list_unadopted_group_losses", observe_decision)
            if lineage == "clean":
                with pytest.raises(_ProcessFault, match="clean loss reached processing"):
                    _resume(fresh)
                assert decision_losses == [target.loss_id]
            else:
                with pytest.raises(AuditIntegrityError, match="carries no matching minted lineage frame") as failure:
                    _resume(fresh)
                assert repr(target.group_id) in str(failure.value) and repr(token_id) in str(failure.value)
                assert decision_losses is None
            assert decision_read
    finally:
        db.close()


def test_resume_owed_failure_query_count_is_independent_of_settled_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shape = _HELD_NOTHING
    monkeypatch.setattr(ValueTransform, "process", _lose(_SHAPES[shape][1], ValueTransform.process))

    def decision_counts(history_size: int) -> tuple[int, int]:
        root = tmp_path / str(history_size)
        docs = [dict(_DOCS[0], id=index) for index in range(1, history_size + 2)]
        env = _cut_at_last_read(root, shape, docs=docs)
        try:
            with env["db"].engine.begin() as conn:
                delivered = (
                    conn.execute(
                        select(group_losses_table.c.loss_id)
                        .join(
                            group_records_table,
                            (group_records_table.c.run_id == group_losses_table.c.run_id)
                            & (group_records_table.c.opener_token_id == group_losses_table.c.token_id),
                        )
                        .where(
                            group_losses_table.c.closer_name == "merge_outer",
                            group_losses_table.c.reason == "group_failed",
                            group_losses_table.c.adopted_epoch.is_not(None),
                            group_records_table.c.kind == FrameKind.FORK.value,
                        )
                        .order_by(group_records_table.c.group_id.desc())
                    )
                    .scalars()
                    .all()
                )
                assert len(delivered) == history_size + 1
                # Leave the last candidate in search order outstanding so an
                # unpruned scan must inspect the whole settled prefix.
                conn.execute(delete(group_losses_table).where(group_losses_table.c.loss_id == delivered[0]))
        finally:
            env["db"].close()

        fresh = _build(root / "cut", shape, purpose=SinkEffectExecutionPurpose.RESUME)
        engine = fresh["db"].engine
        statement_count = 0
        row_count = 0

        def count_sql(*_args: object) -> None:
            nonlocal statement_count
            statement_count += 1

        def count_row(_cursor: sqlite3.Cursor, row: tuple[object, ...]) -> tuple[object, ...]:
            nonlocal row_count
            row_count += 1
            return row

        def observe_rows(_connection: object, cursor: sqlite3.Cursor, *_args: object) -> None:
            # SQLite calls the row factory for each fetched row, including
            # the entire candidate page even when the search stops early.
            assert cursor.row_factory is None
            cursor.row_factory = count_row

        def measure_decision(decide: Callable[[], bool]) -> NoReturn:
            event.listen(engine, "before_cursor_execute", count_sql)
            event.listen(engine, "after_cursor_execute", observe_rows)
            try:
                assert decide(), "the resume decision must find the outstanding failure"
            finally:
                event.remove(engine, "after_cursor_execute", observe_rows)
                event.remove(engine, "before_cursor_execute", count_sql)
            raise _ProcessFault("observed resume decision")

        class ObservedSettlementReads(GroupSettlementReads):
            def failed_groups(
                self, *, run_id: str, bindings: GroupBindingView, restore: BarrierRestoreReadModel
            ) -> tuple[FailedGroup, ...]:
                project = super().failed_groups
                return measure_decision(lambda: bool(project(run_id=run_id, bindings=bindings, restore=restore)))

            def has_owed_group_failure(self, *, run_id: str, bindings: GroupBindingView, restore: BarrierRestoreReadModel) -> bool:
                decide = super().has_owed_group_failure
                return measure_decision(lambda: decide(run_id=run_id, bindings=bindings, restore=restore))

        try:
            with monkeypatch.context() as observer:
                observer.setattr(resume_module, "GroupSettlementReads", ObservedSettlementReads)
                with pytest.raises(_ProcessFault, match="observed resume decision"):
                    _resume(fresh)
            assert statement_count > 0, "the SQL listener must see the resume decision"
            assert row_count > 0, "the row counter must see the resume decision fetch results"
            return statement_count, row_count
        finally:
            fresh["db"].close()

    small_statements, small_rows = decision_counts(5)
    large_statements, large_rows = decision_counts(50)
    assert large_statements == small_statements, {
        "statements": (small_statements, large_statements),
        "rows": (small_rows, large_rows),
    }
    assert large_rows == small_rows, (small_rows, large_rows)


def test_resume_runs_group_failure_page_once_per_caller(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shape = _HELD_NOTHING
    monkeypatch.setattr(ValueTransform, "process", _lose(_SHAPES[shape][1], ValueTransform.process))
    env = _cut_at_last_read(tmp_path, shape, docs=[_DOCS[0]])
    try:
        with env["db"].engine.begin() as conn:
            losses = group_losses_table
            delivered = conn.execute(
                select(losses.c.loss_id).where(
                    losses.c.closer_name == "merge_outer", losses.c.reason == "group_failed", losses.c.adopted_epoch.is_not(None)
                )
            ).scalar_one()
            removed = conn.execute(delete(losses).where(losses.c.loss_id == delivered))
            assert removed.rowcount == 1
    finally:
        env["db"].close()

    fresh = _build(tmp_path / "cut", shape, purpose=SinkEffectExecutionPurpose.RESUME)
    engine = fresh["db"].engine
    calls: Counter[str] = Counter()

    def count_candidate_page(
        _connection: object, _cursor: object, statement: str, _parameters: object, _context: object, _executemany: bool
    ) -> None:
        if "AS failure_witness" not in statement or "AS member_path" not in statement:
            return
        frames = extract_stack()
        callers = {"has_owed_group_failure", "_repark_restored_group_failures", "can_resume"}
        (caller,) = [frame.name for frame in frames if frame.name in callers]
        calls[caller] += 1

    try:
        event.listen(engine, "before_cursor_execute", count_candidate_page)
        try:
            assert _resume(fresh) is None
        finally:
            event.remove(engine, "before_cursor_execute", count_candidate_page)
        assert _status(fresh) == RunStatus.COMPLETED_WITH_FAILURES
        # The entry work decision scans once. The first intake disarms the
        # restore repark before it scans, so later intake passes cannot repeat
        # it. Advisory can_resume uses the per-member satisfiability gate.
        #
        # A scan reads each closer of the graph separately, so its pages follow the closers
        # and not the history. The decision stops at merge_inner, whose group owes the loss.
        # The repark also reads stitch_b.
        closers = group_binding_view_from_graph(fresh["graph"]).escalation_candidate_closers()
        assert set(closers) == {"merge_inner", "stitch_b"}
        assert calls == {"has_owed_group_failure": 1, "_repark_restored_group_failures": len(closers)}
    finally:
        fresh["db"].close()


# Measured on SQLite 3.46.1 over 4, 12 and 36 rows: the fixed tree's second-to-first
# secant ratio is 1.0005 at width 2 and 0.9945 at width 8; with the arrival read driven
# from the run's work items it is 2.3719 and 2.2702. The bound sits between the two.
_SETTLED_RESUME_MAX_SECANT_RATIO = 1.5


def _settled_resume_shape(width: int) -> tuple[str, Loses]:
    branches = range(1, width + 1)
    fork = _INNER_FORK.replace("fork_to: [inner_a1, inner_a2]", "fork_to: [" + ", ".join(f"inner_a{i}" for i in branches) + "]")
    coalesce = _INNER_COALESCE.replace(
        "branches: {{inner_a1: in_a1, inner_a2: in_a2}}",
        "branches: {{" + ", ".join(f"inner_a{i}: in_a{i}" for i in branches) + "}}",
    )
    marks = "".join(_mark(f"mark_a{i}", f"inner_a{i}", f"in_a{i}", f"a{i}") for i in branches)
    sibling = _LATE_BRANCH + "\ncollectors:" + _LATE_CLOSER + "\nscopes:" + _LATE_SCOPE
    settings = _HEAD.rstrip("\n") + fork + marks + sibling + coalesce + _OUTER_COALESCE.replace("INNER", "merge_inner")
    lost = frozenset(repr(f"a{i}") for i in branches)
    return settings, lambda transform, _row: transform._operations[0].expression in lost


def _settled_carrier_frames(db: LandscapeDB, *, rows: int, width: int) -> int:
    frames = token_lineage_frames_table.c
    groups = group_records_table.c
    losses = group_losses_table.c
    with db.connection() as conn:
        delivered = conn.execute(
            select(func.count(func.distinct(frames.member_key)), func.count())
            .select_from(
                token_lineage_frames_table.join(
                    group_records_table, and_(frames.run_id == groups.run_id, frames.group_id == groups.group_id)
                ).join(group_losses_table, and_(groups.run_id == losses.run_id, groups.opener_token_id == losses.token_id))
            )
            .where(
                groups.kind == FrameKind.FORK.value,
                losses.closer_name == "merge_outer",
                losses.reason == "group_failed",
                losses.adopted_epoch.is_not(None),
            )
            .group_by(frames.run_id, frames.group_id)
        ).all()
        undelivered = conn.execute(select(func.count()).select_from(group_losses_table).where(losses.adopted_epoch.is_(None))).scalar_one()
    assert len(delivered) == rows
    assert all(members == width for members, _ in delivered)
    assert undelivered == 0
    return sum(count for _, count in delivered)


def _plan_reads_a_table(conn: sqlite3.Connection, read: tuple[str, tuple[object, ...]]) -> bool:
    statement, parameters = read
    plan = conn.execute(f"EXPLAIN QUERY PLAN {statement}", parameters).fetchall()
    return any(str(row[3]).startswith(("SCAN ", "SEARCH ")) and str(row[3]) != "SCAN CONSTANT ROW" for row in plan)


def _vm_steps_once(conn: sqlite3.Connection, read: tuple[str, tuple[object, ...]]) -> int:
    statement, parameters = read
    steps = 0

    def tick() -> int:
        nonlocal steps
        steps += 1
        return 0

    conn.execute(statement, parameters).fetchall()  # Warm the statement before counting.
    conn.set_progress_handler(tick, 1)
    try:
        conn.execute(statement, parameters).fetchall()
    finally:
        conn.set_progress_handler(None, 1)
    return steps


@pytest.mark.parametrize("width", [2, 8])
def test_whole_resume_vm_steps_scale_with_settled_carrier_frames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record_property: Callable[[str, object], None], width: int
) -> None:
    shape = f"settled-width-{width}"
    settings, loses = _settled_resume_shape(width)
    if width == 2:
        assert settings == _SHAPES[_HELD_NOTHING][0]
    monkeypatch.setitem(_SHAPES, shape, (settings, loses))
    monkeypatch.setattr(ValueTransform, "process", _lose(loses, ValueTransform.process))

    samples: list[tuple[int, int]] = []
    for rows in (4, 12, 36):
        root = tmp_path / str(rows)
        docs = [dict(_DOCS[0], id=index) for index in range(1, rows + 1)]
        cut = _cut_at_last_read(root, shape, docs=docs)
        try:
            frame_count = _settled_carrier_frames(cut["db"], rows=rows, width=width)
        finally:
            cut["db"].close()

        cut_root = root / "cut"
        # Replay on the pre-resume snapshot so writes during resume cannot
        # hide the cost of reads over the original history.
        with closing(sqlite3.connect(":memory:")) as snapshot:
            with closing(sqlite3.connect((cut_root / "audit.db").as_uri() + "?mode=ro", uri=True)) as disk:
                disk.backup(snapshot)
            snapshot.execute("PRAGMA query_only = ON")
            fresh = _build(cut_root, shape, purpose=SinkEffectExecutionPurpose.RESUME, docs=docs)
            try:
                with _capture_sqlite_reads(fresh["db"]) as reads:
                    assert _resume(fresh) is None
                assert _status(fresh) == RunStatus.COMPLETED_WITH_FAILURES
                assert _undecided_tokens(fresh) == []
            finally:
                fresh["db"].close()
            # One read for each closer that can owe a loss, whatever the number of settled rows.
            closers = group_binding_view_from_graph(fresh["graph"]).escalation_candidate_closers()
            assert set(closers) == {"merge_inner", "stitch_b"}
            assert sum("AS failure_witness" in sql and "AS member_path" in sql for sql, _ in reads) == len(closers)
            assert sum("barrier_blocked_at IS NOT NULL" in sql and "token_lineage_frames" in sql for sql, _ in reads) >= rows
            record_property(
                f"pending_sibling_reads_at_{rows}",
                sum("barrier_adopted_epoch IS NULL" in sql and "token_lineage_frames" in sql for sql, _ in reads),
            )
            # Every read is counted. Reads whose plan touches a table are also run
            # twice and must agree; a read with no table in its plan, such as the
            # database clock, can return a different value each time it runs, so it
            # is only counted.
            table_reads: list[tuple[str, tuple[object, ...]]] = []
            other_reads: list[tuple[str, tuple[object, ...]]] = []
            for statement, parameters in reads:
                (table_reads if _plan_reads_a_table(snapshot, (statement, parameters)) else other_reads).append((statement, parameters))
            record_property(f"reads_without_a_table_in_plan_at_{rows}", len(other_reads))
            assert sum("barrier_blocked_at IS NOT NULL" in sql and "token_lineage_frames" in sql for sql, _ in table_reads) >= rows
            replayed = sum(_replay_sqlite_read(snapshot, read)[1] for read in table_reads)
            counted = sum(_vm_steps_once(snapshot, read) for read in other_reads)
            samples.append((frame_count, replayed + counted))

    (frames1, vm1), (frames2, vm2), (frames3, vm3) = samples
    assert frames1 < frames2 < frames3 and vm1 < vm2 < vm3, samples
    first_secant = (vm2 - vm1) / (frames2 - frames1)
    second_secant = (vm3 - vm2) / (frames3 - frames2)
    ratio = second_secant / first_secant
    record_property("settled_resume_vm_samples", samples)
    record_property("settled_resume_secant_ratio", ratio)
    assert ratio <= _SETTLED_RESUME_MAX_SECANT_RATIO, (width, samples, ratio)


def _count_settlement_reads(db: LandscapeDB, read: Callable[[], bool]) -> tuple[bool, int, int]:
    statements = 0
    rows = 0

    def count_sql(*_args: object) -> None:
        nonlocal statements
        statements += 1

    def count_row(_cursor: sqlite3.Cursor, row: tuple[object, ...]) -> tuple[object, ...]:
        nonlocal rows
        rows += 1
        return row

    def observe_rows(_connection: object, cursor: sqlite3.Cursor, *_args: object) -> None:
        assert cursor.row_factory is None
        cursor.row_factory = count_row

    event.listen(db.engine, "before_cursor_execute", count_sql)
    event.listen(db.engine, "after_cursor_execute", observe_rows)
    try:
        result = read()
    finally:
        event.remove(db.engine, "after_cursor_execute", observe_rows)
        event.remove(db.engine, "before_cursor_execute", count_sql)
    assert statements > 0
    return result, statements, rows


def _install_partial_inner_merge(monkeypatch: pytest.MonkeyPatch) -> str:
    shape = "partial-inner-merge"
    inner = _INNER_COALESCE.replace("policy: require_all", "policy: best_effort\n    timeout_seconds: 30")
    settings = _nested_fork(late_sibling=False).replace(_INNER_COALESCE, inner)
    loses = _writes("a2")
    monkeypatch.setitem(_SHAPES, shape, (settings, loses))
    monkeypatch.setattr(ValueTransform, "process", _lose(loses, ValueTransform.process))
    return shape


def _install_empty_require_all(monkeypatch: pytest.MonkeyPatch) -> str:
    def emit_empty(self: JSONExplode, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        return TransformResult.success_empty(success_reason={"action": "transformed"})

    monkeypatch.setattr(JSONExplode, "passes_through_input", True)
    monkeypatch.setattr(JSONExplode, "can_drop_rows", True)
    monkeypatch.setattr(JSONExplode, "process", emit_empty)
    return "collector-in-coalesce-settled-at-once"


@pytest.mark.parametrize(
    ("shape", "closer_name", "kind"),
    [
        pytest.param("coalesce-in-coalesce-settled-at-once", "merge_inner", FrameKind.FORK, id="coalesce"),
        pytest.param("collector-in-row-union-settled-at-once", "union_ab", FrameKind.FORK, id="row-union"),
        pytest.param("collector-in-coalesce-settled-at-once", "stitch", FrameKind.EXPAND, id="collector"),
    ],
)
def test_binding_view_preserves_the_configured_closer_frame_kind(tmp_path: Path, shape: str, closer_name: str, kind: FrameKind) -> None:
    env = _build(tmp_path, shape)
    try:
        view = group_binding_view_from_graph(env["graph"])
        assert view.closer_frame_kinds[closer_name] is kind
    finally:
        env["db"].close()


@pytest.mark.parametrize("history", ["partial-releases", "empty-verdicts", "best-effort-deliveries"])
def test_owed_failure_reads_are_flat_for_settled_histories(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, history: str) -> None:
    if history == "best-effort-deliveries":
        shape = _install_best_effort_scope(monkeypatch, late_sibling=False, loses=_both_collector_items)
    else:
        shape = _install_partial_inner_merge(monkeypatch) if history == "partial-releases" else _install_empty_require_all(monkeypatch)

    def measure(size: int) -> tuple[bool, int, int]:
        items = [1, 2] if history == "best-effort-deliveries" else []
        docs = [dict(_DOCS[0], id=index, items=items) for index in range(1, size + 1)]
        env = _cut_at_last_read(tmp_path / str(size), shape, docs=docs)
        db: LandscapeDB = env["db"]
        try:
            bindings = group_binding_view_from_graph(env["graph"])
            factory = RecorderFactory(db)
            reads = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)
            with db.connection() as conn:
                run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
                if history == "best-effort-deliveries":
                    groups = (
                        conn.execute(select(group_losses_table.c.group_id).where(group_losses_table.c.reason == "all_members_lost"))
                        .scalars()
                        .all()
                    )
                elif history == "partial-releases":
                    groups = (
                        conn.execute(
                            select(group_losses_table.c.group_id).where(group_losses_table.c.closer_name == "merge_inner").distinct()
                        )
                        .scalars()
                        .all()
                    )
                else:
                    groups = (
                        conn.execute(
                            select(collector_group_failures_table.c.group_id).where(
                                collector_group_failures_table.c.failure_reason == CollectorGroupFailureReason.EMPTY_EXPANSION.value
                            )
                        )
                        .scalars()
                        .all()
                    )
            assert len(groups) == size
            return _count_settlement_reads(
                db, lambda: reads.has_owed_group_failure(run_id=run_id, bindings=bindings, restore=factory.barrier_restore)
            )
        finally:
            db.close()

    small = measure(3)
    large = measure(70)
    assert not small[0] and not large[0]
    assert (large[1], large[2]) == (small[1], small[2]), {"statements": (small[1], large[1]), "rows": (small[2], large[2])}


def test_mixed_collector_history_uses_bounded_activity_probes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unrelated successful attempt must not be scanned per settled failure."""
    shape = _install_best_effort_scope(monkeypatch, late_sibling=False, loses=_both_collector_items)

    def measure(size: int) -> tuple[int, int]:
        root = tmp_path / str(size)
        docs = [dict(_DOCS[0], id=i, items=[3, 4] if i % 2 else [1, 2]) for i in range(size)]
        env = _build(root, shape, docs=docs)
        db: LandscapeDB = env["db"]
        try:
            _run(env, threading.Event())
            assert _status(env) == "completed_with_failures"
            assert not _undecided_tokens(env)
            bindings = group_binding_view_from_graph(env["graph"])
            node = bindings.collector_closer_nodes["stitch"]
            factory = RecorderFactory(db)
            restore = factory.barrier_restore
            settlement = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)
            losses, groups = group_losses_table.c, group_records_table.c
            with db.connection() as conn:
                run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
                lost = conn.execute(select(losses.group_id).where(losses.closer_name == "stitch").distinct()).scalars().all()
                released = conn.execute(select(groups.closes_group_id).where(groups.closes_group_id.is_not(None))).scalars().all()
                assert len(lost) == len(released) == size // 2
                assert set(lost).isdisjoint(released)
                opener = conn.execute(select(groups.opener_token_id).where(groups.group_id == lost[0])).scalar_one()
            with _capture_sqlite_reads(db) as reads:
                assert not settlement.has_owed_group_failure(run_id=run_id, bindings=bindings, restore=restore)
                assert not restore.has_collector_activity(run_id=run_id, group_id=lost[0], node_id=node, opener_token_id=opener)
            page, point = reads
            with closing(sqlite3.connect(root / "audit.db")) as snapshot:
                return _replay_sqlite_read(snapshot, page)[1], _replay_sqlite_read(snapshot, point)[1]
        finally:
            db.close()

    small, large = measure(8), measure(48)
    # Allow plan and bytecode variation but no repeated run-wide miss.
    assert large[0] <= 2 * 6 * small[0], (small, large)
    assert large[1] <= 2 * small[1], (small, large)


@pytest.mark.parametrize("history", ["partial-release", "empty-verdict"])
def test_failure_candidate_prune_agrees_with_its_point_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, history: str) -> None:
    is_release = history == "partial-release"
    shape = _install_partial_inner_merge(monkeypatch) if is_release else _install_empty_require_all(monkeypatch)
    env = _cut_at_last_read(tmp_path, shape, docs=[dict(_DOCS[0], items=[])])
    db: LandscapeDB = env["db"]
    try:
        bindings = group_binding_view_from_graph(env["graph"])
        factory = RecorderFactory(db)
        read_model = factory.barrier_restore
        settlement = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)
        with db.connection() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
            if is_release:
                closer_name = "merge_inner"
                group_id = conn.execute(
                    select(group_losses_table.c.group_id).where(group_losses_table.c.closer_name == closer_name)
                ).scalar_one()
                node = bindings.coalesce_closer_nodes[closer_name]
            else:
                verdict = conn.execute(select(collector_group_failures_table)).one()
                group_id, node = verdict.group_id, verdict.collector_node_id
                closer_name = next(name for name, node_id in bindings.collector_closer_nodes.items() if node_id == node)

        candidates = tuple(
            read_model.group_failure_candidates(
                run_id=run_id,
                coalesce_closer_nodes={closer_name: node} if is_release else {},
                collector_by_node={} if is_release else {node: closer_name},
                empty_collector_by_opener={
                    opener: node
                    for opener, name in bindings.scope_opener_closers.items()
                    if name == closer_name and name in bindings.require_all_collectors
                },
                scope_opener_nodes=tuple(bindings.scope_opener_closers),
                fork_branch_closers=bindings.fork_branch_closers,
                enclosing_fork_closers=None,
                check_group_lineage=lambda group_id: settlement._check_group_lineage(run_id=run_id, group_id=group_id),
            )
        )
        point_read = read_model.has_released_group_for_node if is_release else read_model.has_empty_collector_verdict
        assert (point_read(run_id=run_id, node_id=node, group_id=group_id), (closer_name, group_id) not in candidates) == (True, True)
    finally:
        db.close()


def test_owed_failure_search_stops_early_but_reparking_reads_every_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shape = _HELD_NOTHING
    monkeypatch.setattr(ValueTransform, "process", _lose(_SHAPES[shape][1], ValueTransform.process))
    docs = [dict(_DOCS[0], id=index) for index in range(1, 71)]
    env = _cut_at_last_read(tmp_path, shape, docs=docs)
    db: LandscapeDB = env["db"]
    try:
        losses = group_losses_table
        records = group_records_table
        bindings = group_binding_view_from_graph(env["graph"])
        factory = RecorderFactory(db)
        reads = GroupSettlementReads(execution=factory.execution, data_flow=factory.data_flow, scheduler=factory.scheduler)
        with db.engine.begin() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
            delivered = conn.execute(
                select(losses.c.loss_id, records.c.group_id)
                .join_from(losses, records, (records.c.run_id == losses.c.run_id) & (records.c.opener_token_id == losses.c.token_id))
                .where(
                    losses.c.run_id == run_id,
                    losses.c.closer_name == "merge_outer",
                    losses.c.reason == "group_failed",
                    losses.c.adopted_epoch.is_not(None),
                    records.c.kind == FrameKind.FORK.value,
                )
                .order_by(records.c.group_id)
            ).all()
            assert len(delivered) == 70
            conn.execute(delete(losses).where(losses.c.loss_id == delivered[0].loss_id))

        one = _count_settlement_reads(
            db, lambda: reads.has_owed_group_failure(run_id=run_id, bindings=bindings, restore=factory.barrier_restore)
        )
        with db.engine.begin() as conn:
            conn.execute(delete(losses).where(losses.c.loss_id.in_([row.loss_id for row in delivered[1:]])))
        many = _count_settlement_reads(
            db, lambda: reads.has_owed_group_failure(run_id=run_id, bindings=bindings, restore=factory.barrier_restore)
        )

        assert one[0] and many[0]
        assert one[2] > 0, "the row counter must see the owed key and its evidence"
        assert one[1] == many[1], {"statements": (one[1], many[1]), "rows": (one[2], many[2])}
        assert [group.group_id for group in _failed_groups(env, run_id)] == [row.group_id for row in delivered]
    finally:
        db.close()


def test_empty_verdict_with_a_nonzero_member_count_still_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shape = _install_empty_require_all(monkeypatch)
    env = _cut_at_last_read(tmp_path, shape, docs=[dict(_DOCS[0], items=[])])
    db: LandscapeDB = env["db"]
    try:
        with db.engine.begin() as conn:
            verdict = conn.execute(select(collector_group_failures_table)).one()
            assert verdict.failure_reason == CollectorGroupFailureReason.EMPTY_EXPANSION.value
            conn.execute(
                update(group_records_table)
                .where(group_records_table.c.run_id == verdict.run_id, group_records_table.c.group_id == verdict.group_id)
                .values(member_count=1)
            )
        with pytest.raises(AuditIntegrityError, match=r"member_count=1 but 0 distinct member frames"):
            _failed_groups(env, verdict.run_id)
    finally:
        db.close()


def _entry_check(env: dict[str, Any]) -> Any:
    """The resume check on the run once it is recorded as failed."""
    with env["db"].engine.begin() as conn:
        conn.execute(update(runs_table).values(status="failed"))
        run_id = str(conn.execute(select(runs_table.c.run_id)).scalar_one())
    return RecoveryManager(env["db"], env["checkpoints"]).can_resume(run_id, env["graph"])


def test_a_failed_group_in_another_row_does_not_vouch_for_a_member(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Row 1's inner group failed and its loss is not written yet; row 2's outer_a merged inside but never reached merge_outer.

    The resume accepts row 1's member, which the resumed run settles, and refuses row 2's, which nothing can settle.
    """
    shape = "coalesce-in-coalesce-losing-both-settled-at-once"
    monkeypatch.setattr(ValueTransform, "process", _lose(_loses_both_inner_branches_of(1), ValueTransform.process))
    env = _cut_at_last_read(tmp_path, shape, docs=_TWO_DOCS)
    with env["db"].engine.begin() as conn:
        (failed_group,) = conn.execute(select(group_losses_table.c.group_id).where(group_losses_table.c.reason == "group_failed")).all()
        conn.execute(delete(group_losses_table).where(group_losses_table.c.reason == "group_failed"))
    (merged_group,) = [group for group in _outer_groups(env) if group != failed_group.group_id]
    _forget_arrival(env, merged_group)

    check = _entry_check(env)

    assert check.cause is ResumeRefusalCause.GROUP_UNSATISFIABLE
    assert check.reason.startswith("1 bound-group member(s)"), check.reason
    assert f"group {merged_group!r} member 'outer_a'" in check.reason


def test_an_inner_group_that_merged_does_not_vouch_for_its_enclosing_member(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The inner coalesce merges what it has after losing one branch; a loss alone is not a failure."""
    shape = "coalesce-in-best-effort-inner-coalesce"
    settings = _nested_fork(late_sibling=False)
    settings = settings.replace(
        _INNER_COALESCE, _INNER_COALESCE.replace("policy: require_all", "policy: best_effort\n    timeout_seconds: 30")
    )
    monkeypatch.setitem(_SHAPES, shape, (settings, _writes("a2")))
    monkeypatch.setattr(ValueTransform, "process", _lose(_writes("a2"), ValueTransform.process))
    env = _cut_at_last_read(tmp_path, shape)
    (group,) = _outer_groups(env)
    _forget_arrival(env, group)

    check = _entry_check(env)

    assert check.cause is ResumeRefusalCause.GROUP_UNSATISFIABLE
    assert f"group {group!r} member 'outer_a'" in check.reason


def _install_best_effort_scope(monkeypatch: pytest.MonkeyPatch, *, late_sibling: bool, loses: Loses) -> str:
    shape = "best-effort-collector-in-coalesce"
    settings = _nested_scope(late_sibling=late_sibling) + _OUTER_COALESCE_OVER_SCOPE
    settings = settings.replace(_INNER_SCOPE_DECLARED, _INNER_SCOPE_DECLARED.replace("require_all", "best_effort"))
    monkeypatch.setitem(_SHAPES, shape, (settings, loses))
    monkeypatch.setattr(ValueTransform, "process", _lose(loses, ValueTransform.process))
    return shape


@pytest.mark.parametrize("lost", [1, 2])
def test_best_effort_collector_releases_the_survivor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost: int) -> None:
    shape = _install_best_effort_scope(monkeypatch, late_sibling=False, loses=_loses_item(lost))
    env = _build(tmp_path, shape)
    try:
        _run(env, threading.Event())
        assert _status(env) == "completed_with_failures"
        assert _undecided_tokens(env) == []
        (written,) = (tmp_path / "out.jsonl").read_text().splitlines()
        assert json.loads(written)["outer_a"]["sum"] == (3 - lost) * 10
        with env["db"].connection() as conn:
            assert conn.execute(select(group_losses_table.c.closer_name)).scalars().all() == ["stitch"]
            assert conn.execute(select(collector_group_failures_table)).first() is None
    finally:
        env["db"].close()


def _assert_best_effort_outer_loss(env: dict[str, Any], root: Path, shape: str, *, late_sibling: bool) -> None:
    assert _status(env) == "completed_with_failures"
    assert _undecided_tokens(env) == []
    stitch = group_binding_view_from_graph(env["graph"]).collector_closer_nodes["stitch"]
    with env["db"].connection() as conn:
        run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
        terminal = conn.execute(select(token_outcomes_table.c.token_id).where(token_outcomes_table.c.completed == 1)).scalars().all()
        assert len(terminal) == len(set(terminal))
        assert conn.execute(select(collector_group_failures_table)).first() is None
        losses = conn.execute(select(group_losses_table)).all()
        assert all(loss.adopted_epoch is not None for loss in losses)
        assert Counter((loss.closer_name, loss.reason) for loss in losses) == {
            ("stitch", "quarantined"): 2,
            ("merge_outer", "all_members_lost"): 1,
        }
        (inner,) = {loss.group_id for loss in losses if loss.closer_name == "stitch"}
        (outer,) = (loss for loss in losses if loss.closer_name == "merge_outer")
        assert outer.member_key == "outer_a"
        opener = conn.execute(select(group_records_table.c.opener_token_id).where(group_records_table.c.group_id == inner)).scalar_one()
        assert outer.token_id == opener
        # A collector flush attempt would leave a node state on the opener.
        attempts = select(node_states_table).where(node_states_table.c.token_id == opener, node_states_table.c.node_id == stitch)
        assert conn.execute(attempts).first() is None
    assert _failed_groups(env, run_id) == ()
    # A sibling that arrives after the require_all failure records the straggler disposition.
    cause = ("scope_group_failed", ()) if late_sibling else ("branch_lost:outer_a", ("outer_b",))
    assert _record(env, root, shape)[-1] == ((cause, 1),)


@pytest.mark.parametrize("late_sibling", [False, True], ids=["prompt", "late"])
def test_best_effort_collector_losing_every_item_settles_only_its_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late_sibling: bool
) -> None:
    shape = _install_best_effort_scope(monkeypatch, late_sibling=late_sibling, loses=_both_collector_items)
    env = _build(tmp_path, shape, docs=_TWO_DOCS)
    try:
        _run(env, threading.Event())
        _assert_best_effort_outer_loss(env, tmp_path, shape, late_sibling=late_sibling)
        (written,) = (tmp_path / "out.jsonl").read_text().splitlines()
        row = json.loads(written)
        assert row["outer_a"]["sum"] == 70
        assert row["outer_b"]["sum"] == 190 if late_sibling else row["outer_b"]["id"] == 2
    finally:
        env["db"].close()


@pytest.mark.parametrize("cut", ["before-first", "after-first", "before-final", "after-final", "staged", "outer-adopted"])
def test_best_effort_collector_recovers_enclosing_loss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str) -> None:
    _recover_best_effort_collector(tmp_path, monkeypatch, cut, database_url=None)


@pytest.mark.testcontainer
def test_postgres_recovers_best_effort_collector_after_final_adoption(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with postgres_test_target(driver="psycopg") as url:
        _recover_best_effort_collector(tmp_path, monkeypatch, "after-final", database_url=url)


def _recover_best_effort_collector(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str, *, database_url: str | None) -> None:
    late_sibling = cut == "staged"
    shape = _install_best_effort_scope(monkeypatch, late_sibling=late_sibling, loses=_both_collector_items)
    adopt = TokenSchedulerRepository.adopt_group_losses
    stage = TokenSchedulerRepository.stage_escalation_loss

    def cut_at_adoption(scheduler: TokenSchedulerRepository, *, loss_ids: Sequence[str], coordination_token: CoordinationToken) -> int:
        losses = scheduler.list_group_losses(run_id=coordination_token.run_id, closer_names=frozenset({"stitch", "merge_outer"}))
        (loss,) = (item for item in losses if item.loss_id in loss_ids)
        point = "first" if len(losses) == 1 else "final"
        if loss.closer_name == "stitch" and cut == f"before-{point}":
            raise _ProcessFault(cut)
        marked = adopt(scheduler, loss_ids=loss_ids, coordination_token=coordination_token)
        if cut == ("outer-adopted" if loss.closer_name == "merge_outer" else f"after-{point}"):
            raise _ProcessFault(cut)
        return marked

    def cut_after_stage(scheduler: TokenSchedulerRepository, **kwargs: Any) -> bool:
        assert stage(scheduler, **kwargs)
        raise _ProcessFault(cut)

    env = _build(tmp_path, shape, database_url=database_url)
    try:
        with monkeypatch.context() as fault:
            fault.setattr(TokenSchedulerRepository, "adopt_group_losses", cut_at_adoption)
            if cut == "staged":
                fault.setattr(TokenSchedulerRepository, "stage_escalation_loss", cut_after_stage)
            with pytest.raises(_ProcessFault, match=cut):
                _run(env, threading.Event())
        assert _status(env) == "failed"
        with env["db"].connection() as conn:
            losses = conn.execute(select(group_losses_table)).all()
            children = [loss for loss in losses if loss.closer_name == "stitch"]
            assert len(children) == (1 if cut.endswith("first") else 2)
            assert sum(loss.adopted_epoch is None for loss in children) == int(cut.startswith("before"))
            assert [loss.adopted_epoch is not None for loss in losses if loss.closer_name == "merge_outer"] == (
                [cut == "outer-adopted"] if cut in {"staged", "outer-adopted"} else []
            )
    finally:
        env["db"].close()

    fresh = _build(tmp_path, shape, purpose=SinkEffectExecutionPurpose.RESUME, database_url=database_url)
    try:
        assert _resume(fresh) is None
        _assert_best_effort_outer_loss(fresh, tmp_path, shape, late_sibling=late_sibling)
    finally:
        fresh["db"].close()


def test_best_effort_collector_does_not_redeliver_a_settled_loss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shape = _install_best_effort_scope(monkeypatch, late_sibling=False, loses=_both_collector_items)
    root = tmp_path / "cut"
    env = _cut_at_last_read(tmp_path, shape)
    try:
        before = _record(env, root, shape)
        assert before[-1] == ((("branch_lost:outer_a", ("outer_b",)), 1),)
        assert _undecided_tokens(env) == []
    finally:
        env["db"].close()

    fresh = _build(root, shape, purpose=SinkEffectExecutionPurpose.RESUME)
    try:
        assert _resume(fresh) is None
        _assert_best_effort_outer_loss(fresh, root, shape, late_sibling=False)
        assert _record(fresh, root, shape)[1:] == before[1:]
    finally:
        fresh["db"].close()


@pytest.mark.parametrize(
    ("items", "adopted"),
    [
        pytest.param([1], 0, id="before-first-adoption"),
        pytest.param([1, 2], 2, id="after-final-adoption"),
    ],
)
def test_resumes_all_lost_collector_before_its_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, items: list[int], adopted: int
) -> None:
    """Cut around the fenced adoption write while the enclosing member still needs a loss."""
    shape = "collector-in-coalesce-losing-all"
    docs = [{**_DOCS[0], "items": items}]
    monkeypatch.setattr(ValueTransform, "process", _lose(_SHAPES[shape][1], ValueTransform.process))
    control_root = tmp_path / "control"
    control = _build(control_root, shape, docs=docs)
    try:
        _run(control, threading.Event())
        expected = _record(control, control_root, shape)
        assert expected[2] == ("collector_missing_members",)
        assert len(_escalated_losses(control)) == 1
    finally:
        control["db"].close()

    adopt = TokenSchedulerRepository.adopt_group_losses

    def cut_at_adoption(scheduler: TokenSchedulerRepository, *, loss_ids: Sequence[str], coordination_token: CoordinationToken) -> int:
        losses = scheduler.list_group_losses(run_id=coordination_token.run_id, closer_names=frozenset({"stitch"}))
        adopting_stitch = any(loss.loss_id in loss_ids for loss in losses)
        if adopting_stitch and adopted == 0:
            raise _ProcessFault("collector adoption cut")
        marked = adopt(scheduler, loss_ids=loss_ids, coordination_token=coordination_token)
        if adopting_stitch and sum(loss.adopted_epoch is not None for loss in losses) + marked == adopted:
            raise _ProcessFault("collector adoption cut")
        return marked

    env = _build(tmp_path, shape, docs=docs)
    try:
        with monkeypatch.context() as fault_patch:
            fault_patch.setattr(TokenSchedulerRepository, "adopt_group_losses", cut_at_adoption)
            with pytest.raises(_ProcessFault, match="collector adoption cut"):
                _run(env, threading.Event())
        assert _status(env) == "failed"
        assert _escalated_losses(env) == []
        with env["db"].connection() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
            assert conn.execute(select(run_sources_table.c.lifecycle_state)).scalars().all() == ["exhausted"]
            losses = conn.execute(
                select(group_losses_table.c.group_id, group_losses_table.c.member_key, group_losses_table.c.adopted_epoch).where(
                    group_losses_table.c.closer_name == "stitch"
                )
            ).all()
            (group_id,) = {loss.group_id for loss in losses}
            declared = conn.execute(
                select(group_records_table.c.member_count).where(group_records_table.c.group_id == group_id)
            ).scalar_one()
            minted = set(
                conn.execute(
                    select(token_lineage_frames_table.c.member_key).where(token_lineage_frames_table.c.group_id == group_id)
                ).scalars()
            )
            assert declared == len(minted) == len(losses) == len(items)
            assert {loss.member_key for loss in losses} == minted
            assert sum(loss.adopted_epoch is not None for loss in losses) == adopted
            assert (
                conn.execute(
                    select(collector_group_failures_table.c.group_id).where(collector_group_failures_table.c.group_id == group_id)
                ).first()
                is None
            )
        restore = RecorderFactory(env["db"]).barrier_restore
        collector_node = group_binding_view_from_graph(env["graph"]).collector_closer_nodes["stitch"]
        assert not restore.has_completed_group_for_node(run_id=run_id, node_id=collector_node, group_id=group_id)
        with pytest.raises(OrchestrationInvariantError, match="member 'outer_a' at closer 'merge_outer'"):
            assert_bound_groups_settled_from_audit(env["db"], run_id, env["graph"])
    finally:
        env["db"].close()

    fresh = _build(tmp_path, shape, purpose=SinkEffectExecutionPurpose.RESUME, docs=docs)
    try:
        assert _resume(fresh) is None
        assert _record(fresh, tmp_path, shape) == expected
        assert _undecided_tokens(fresh) == []
    finally:
        fresh["db"].close()


@pytest.mark.parametrize(
    "shape",
    [
        *_OPEN_ENCLOSING_GROUP,
        _HELD_NOTHING,
        "coalesce-in-coalesce-losing-first",
        "collector-in-coalesce-losing-all",
        "coalesce-depth-three-losing-all",
        "coalesce-depth-three-losing-every-leaf",
    ],
)
def test_a_fault_at_any_read_resumes_with_new_objects_to_the_uninterrupted_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record_property: Callable[[str, object], None], shape: str
) -> None:
    monkeypatch.setattr(ValueTransform, "process", _lose(_SHAPES[shape][1], ValueTransform.process))
    control_root = tmp_path / "control"
    control_env = _build(control_root, shape)
    counting = _FaultAtRead()
    _run(control_env, counting)
    reads = counting.reads
    control = _record(control_env, control_root, shape)
    if shape == _HELD_NOTHING:
        assert (("branch_lost:outer_a", ("outer_b",)), 1) in control[-1]
    assert bool(control[-2]) == (shape in _MERGES_WHAT_IT_HAS), "a merge of what arrived must name the lost branch"
    control_escalated = _escalated_losses(control_env)

    classes: Counter[str] = Counter()
    different: list[tuple[int, str]] = []
    # Faults that left the enclosing loss committed as applied with rows still undecided:
    # the state a resume can only rebuild from the durable record.
    applied_with_work_left = 0
    leased_at_fault = 0
    recorded_with_work_left = 0
    for fault_at in range(1, reads + 1):
        root = tmp_path / f"fault-{fault_at}"
        env = _build(root, shape)
        raised = "none"
        try:
            _run(env, _FaultAtRead(fault_at))
        except Exception as exc:
            raised = type(exc).__name__
        first_status = _status(env)
        escalated = _escalated_losses(env)
        loss_recorded_with_work_left = bool(escalated) and bool(_undecided_tokens(env))
        recorded_with_work_left += loss_recorded_with_work_left
        if loss_recorded_with_work_left and all(epoch is not None for epoch in escalated):
            applied_with_work_left += 1
        in_flight = _leased_claims(env)
        env["db"].close()
        if first_status not in {"failed", "interrupted"}:
            fresh = _build(root, shape, purpose=SinkEffectExecutionPurpose.RESUME)
            seen = _record(fresh, root, shape)
            classes["not-cut"] += 1
            if seen != control:
                different.append((fault_at, f"status {first_status} after {raised}; saw {seen}; control {control}"))
            fresh["db"].close()
            continue
        fresh = _build(root, shape, purpose=SinkEffectExecutionPurpose.RESUME)
        if in_flight:
            # The fault landed inside a claim, which is left leased by a worker that is gone.
            # A restarted process meets it after the lease has run out.
            leased_at_fault += 1
            with fresh["db"].engine.begin() as conn:
                conn.execute(
                    update(token_work_items_table)
                    .where(token_work_items_table.c.status == "leased")
                    .values(lease_expires_at=datetime.now(UTC) - timedelta(hours=1))
                )
        try:
            refused = _resume(fresh)
            if refused is ResumeRefusalCause.SOURCE_NOT_EXHAUSTED:
                classes["source-unread"] += 1
                continue
            if refused is not None:
                classes["refused-member-cannot-settle"] += 1
                continue
            seen = _record(fresh, root, shape)
        except Exception as exc:
            classes["resume-raised"] += 1
            different.append((fault_at, f"{first_status} after {raised}; the resume raised {type(exc).__name__}: {exc}"))
            continue
        finally:
            fresh["db"].close()
        classes["resumed-equal" if seen == control else "resumed-different"] += 1
        if seen != control:
            different.append((fault_at, f"{first_status} after {raised}; saw {seen}; control {control}"))

    summary = f"fault sweep [{shape}]: reads={reads} classes={dict(sorted(classes.items()))} applied_with_work_left={applied_with_work_left} leased_at_fault={leased_at_fault} recorded_with_work_left={recorded_with_work_left}"
    print(summary)
    for line in different:
        print(line)
    record_property("tally", summary)
    assert control_escalated
    assert different == []
    assert classes["resumed-equal"] > 0
    assert classes["refused-member-cannot-settle"] == _REFUSED_FAULTS.get(shape, 0)
    assert leased_at_fault > 0
    if shape == _HELD_NOTHING:
        assert recorded_with_work_left > 0
    if shape in _OPEN_ENCLOSING_GROUP:
        assert all(epoch is not None for epoch in control_escalated)
        assert applied_with_work_left > 0
