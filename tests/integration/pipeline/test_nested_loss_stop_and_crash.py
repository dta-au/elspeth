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
import threading
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update

from elspeth.config_loading import load_settings_from_yaml_string
from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose, SinkEffectInputKind
from elspeth.core.checkpoint import CheckpointManager
from elspeth.core.config import CheckpointSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import group_losses_table, node_states_table, token_work_items_table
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
from elspeth.plugins.infrastructure.runtime_factory import instantiate_plugins_from_config
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.fixtures.passthrough_batch_plugins import passthrough_batch_plugins
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.pipeline.test_stop_probe_sweep import (
    Loses,
    _lose,
    _resume,
    _run,
    _signature,
    _status,
    _undecided_tokens,
    _writes,
    sweep_stops,
    tally,
)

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
}

_MERGES_WHAT_IT_HAS = ["coalesce-in-best-effort-coalesce", "collector-in-best-effort-coalesce"]
_OPEN_ENCLOSING_GROUP = ["coalesce-in-coalesce", "collector-in-coalesce", "collector-in-row-union", *_MERGES_WHAT_IT_HAS]
_SETTLED_AT_ONCE = [
    "coalesce-in-coalesce-settled-at-once",
    "collector-in-coalesce-settled-at-once",
    "collector-in-row-union-settled-at-once",
]

# An inner group that fails while it holds no member only parks its verdict in memory; a later
# intake pass writes the enclosing member's loss, and the end of input waits for that pass. A
# stop or a fault before it loses the parked verdict, and the resume check then refuses, naming
# the member that can never settle. That refusal is loud and is counted exactly here; every
# other point of the shape is compared.
_HELD_NOTHING = "coalesce-in-coalesce-losing-both"
_REFUSED_STOPS = {_HELD_NOTHING: 1}
_REFUSED_FAULTS = {_HELD_NOTHING: 5}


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
        self.reads += 1
        if self.reads == self._fault_at:
            raise _ProcessFault(f"fault at stop-signal read {self.reads}")
        return super().is_set()


@pytest.mark.parametrize("shape", [*_OPEN_ENCLOSING_GROUP, _HELD_NOTHING])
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
