"""Several workers of one run each stop on an error, and one resume puts right all that they left.

A single worker leaves at most one failed item. With several workers one resume
finds many at once, so every step of it that works on a set is tried here with
two rows, and with more rows than one statement may bind. Every run must end
with the record and the totals of a run that nothing stopped.

The scenarios take the database to run on; the PostgreSQL suite drives them too.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

from elspeth.contracts import PipelineRow, RowResult
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.core.landscape import bind_budget
from elspeth.core.landscape.data_flow.tokens import RowTokenRepository
from elspeth.core.landscape.scheduler import restore_read_model
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import group_losses_table, runs_table, token_work_items_table
from elspeth.engine.processor import RowProcessor
from elspeth.engine.work_items import WorkItem
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.json_explode import JSONExplode
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.integration.pipeline.test_follower_escalation_window_resume import (
    _ALL_LOST,
    _DOC,
    _FOUR_LEAVES,
    _FOUR_ROUTED_LEAVES,
    _build,
    _Cut,
    _lose,
    _mark,
    _record,
    _resume,
    _Run,
)
from tests.integration.pipeline.test_follower_stops_after_a_commit import _LINEAR, _bury, _keep_results, _totals

_EXPANDING = (
    _LINEAR.partition("transforms:")[0]
    + """transforms:
  - name: split
    plugin: json_explode
    input: first
    on_success: pieces
    on_error: discard
    options:
      schema: {{mode: observed}}
      array_field: items
      output_field: item"""
    + _mark("mark_piece", "pieces", "out", "piece")
)


@dataclass(frozen=True, slots=True)
class _Stop:
    """Where every follower stops: the pipeline, its lost marks, and the nodes whose ready items the followers take."""

    pipeline: str
    lost: frozenset[str]
    nodes: tuple[str, ...]
    # The step after which a follower stops: its class, its name and the method itself.
    patched: tuple[type, str, Callable[..., Any]]
    left: str


STOPS: Mapping[str, _Stop] = {
    "expansion-committed": _Stop(
        _EXPANDING, frozenset(), ("split",), (RowTokenRepository, "expand_token", RowTokenRepository.expand_token), "owed"
    ),
    "fork-committed": _Stop(
        _FOUR_LEAVES, frozenset(), ("outer_fork",), (RowTokenRepository, "fork_token", RowTokenRepository.fork_token), "owed"
    ),
    "loss-staged": _Stop(
        _FOUR_ROUTED_LEAVES,
        _ALL_LOST,
        ("mark_x1", "mark_x2", "mark_y1", "mark_y2"),
        (RowProcessor, "_settle_member_losses", RowProcessor._settle_member_losses),
        "owed",
    ),
    "row-finished": _Stop(
        _LINEAR,
        frozenset({"'x1'"}),
        ("mark_first",),
        (RowProcessor, "_process_single_token", RowProcessor._process_single_token),
        "finished",
    ),
}
# (rows, pieces of each expanded row, whether the bind budget is lowered so that the rows exceed it)
SIZES: Mapping[str, tuple[int, int, bool]] = {"two-rows": (2, 2, False), "more-rows-than-one-statement-binds": (13, 2, True)}
_LOWERED_BUDGET = 12


def _documents(rows: int, pieces: int) -> list[dict[str, Any]]:
    return [{**_DOC, "id": number, "items": list(range(pieces))} for number in range(1, rows + 1)]


def _node_ids(run: _Run, names: Sequence[str]) -> set[str]:
    nodes = {str(node) for node in (*run.graph.get_transform_id_map().values(), *run.graph.get_config_gate_id_map().values())}
    found = {node for node in nodes if any(f"_{name}_" in node for name in names)}
    assert len(found) == len(names), (names, nodes)
    return found


def _ready_nodes(run: _Run, run_id: str) -> list[str]:
    work = token_work_items_table.c
    with run.db.connection() as conn:
        found = conn.execute(select(work.node_id).where(work.run_id == run_id, work.status == TokenWorkStatus.READY.value)).scalars()
        return [str(node) for node in found]


def _count_plugin_calls(patch: pytest.MonkeyPatch) -> Counter[str]:
    calls: Counter[str] = Counter()
    for plugin in (ValueTransform, JSONExplode):

        def process(
            self: Any, row: PipelineRow, ctx: TransformContext, *, name: str = plugin.name, original: Callable[..., Any] = plugin.process
        ) -> TransformResult:
            calls[name] += 1
            result: TransformResult = original(self, row, ctx)
            return result

        patch.setattr(plugin, "process", process)
    return calls


def _then_fail(original: Callable[..., Any]) -> Callable[..., Any]:
    def call(*args: Any, **kwargs: Any) -> Any:
        original(*args, **kwargs)
        raise _Cut("after the step had its effect")

    return call


def scenario_many_followers_stop_on_an_error(
    tmp_path: Path, patch: pytest.MonkeyPatch, *, stop: _Stop, size: tuple[int, int, bool], leader_stops: bool, db_url: str | None = None
) -> None:
    rows, pieces, lowered = size
    if lowered:
        assert max(rows, pieces) > _LOWERED_BUDGET
        patch.setattr(bind_budget, "BIND_BUDGET_PER_STATEMENT", _LOWERED_BUDGET)
    docs = _documents(rows, pieces)
    patch.setattr(ValueTransform, "process", _lose(stop.lost, ValueTransform.process))
    results = _keep_results(patch)
    calls = _count_plugin_calls(patch)
    alone = _build(tmp_path / "alone", SinkEffectExecutionPurpose.FRESH, pipeline=stop.pipeline, docs=docs)
    try:
        alone.run()
        expected = _record(alone), _totals(results.pop())
    finally:
        alone.db.close()
    calls_alone = dict(calls)
    calls.clear()

    root = tmp_path / "stopped"
    run = _build(root, SinkEffectExecutionPurpose.FRESH, pipeline=stop.pipeline, docs=docs, db_url=db_url)
    offered = rows * len(stop.nodes)
    # The rows reach a first step together, but the leaves of a fork one row after another.
    at_once = rows if len(stop.nodes) == 1 else len(stop.nodes)
    nodes = _node_ids(run, stop.nodes)
    intake = RowProcessor._run_barrier_intake_pass
    owner, name, step = stop.patched
    run_ids: set[str] = set()
    followers: list[str] = []

    def hand_off(processor: RowProcessor, ctx: PluginContext) -> tuple[list[RowResult], list[WorkItem]]:
        # The class-wide patch is also entered by each follower's own drain.
        ready = [node for node in _ready_nodes(run, ctx.run_id) if node in nodes]
        if len(ready) != at_once or len(followers) == offered or len(followers) % at_once:
            return intake(processor, ctx)
        run_ids.add(ctx.run_id)
        with patch.context() as failing:
            failing.setattr(owner, name, _then_fail(step))
            for _ in range(at_once):
                followers.append(f"follower-{len(followers)}")
                with pytest.raises(_Cut):
                    run.drain_follower(ctx.run_id, worker=followers[-1], once=True)
        work = token_work_items_table.c
        with run.db.connection() as conn:
            failed = conn.execute(
                select(func.count()).where(work.run_id == ctx.run_id, work.status == TokenWorkStatus.FAILED.value)
            ).scalar_one()
        assert failed == len(followers)
        _bury(run, ctx.run_id)
        if leader_stops and failed == offered:
            raise _Cut("the leader stops after its followers")
        return intake(processor, ctx)

    raised: Exception | None = None
    try:
        with patch.context() as handing:
            handing.setattr(RowProcessor, "_run_barrier_intake_pass", hand_off)
            try:
                run.run()
            except AssertionError:
                raise
            except Exception as exc:
                raised = exc
        assert len(followers) == offered, raised
        [run_id] = run_ids
        assert (raised is not None) == (leader_stops or stop.left == "owed"), raised
        if raised is not None:
            run.db.close()
            run = _build(root, SinkEffectExecutionPurpose.RESUME, pipeline=stop.pipeline, db_url=db_url)
            assert _resume(run, run_id) == (True, None)
        assert (_record(run), _totals(results.pop())) == expected
        with run.db.connection() as conn:
            assert conn.execute(select(func.count()).where(group_losses_table.c.adopted_epoch.is_(None))).scalar_one() == 0
    finally:
        run.db.close()
    assert results == []
    # Only a claim that recorded nothing calls its plugin again.
    again = Counter(calls) - Counter(calls_alone)
    assert dict(again) == ({"value_transform": offered} if stop.patched[1] == "_settle_member_losses" else {})


@pytest.mark.parametrize("leader_stops", [False, True], ids=["leader-goes-on", "leader-stops"])
@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("stop", STOPS)
def test_many_followers_that_stop_on_an_error_change_no_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: str, size: str, leader_stops: bool
) -> None:
    scenario_many_followers_stop_on_an_error(tmp_path, monkeypatch, stop=STOPS[stop], size=SIZES[size], leader_stops=leader_stops)


@pytest.mark.parametrize("leader_stops", [False, True], ids=["leader-goes-on", "leader-stops"])
def test_an_expansion_of_more_rows_than_one_statement_binds_is_finished_from_its_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, leader_stops: bool
) -> None:
    scenario_many_followers_stop_on_an_error(
        tmp_path, monkeypatch, stop=STOPS["expansion-committed"], size=(1, _LOWERED_BUDGET + 1, True), leader_stops=leader_stops
    )


def scenario_each_resume_stops_at_the_next_failed_group(
    tmp_path: Path, patch: pytest.MonkeyPatch, *, rows: int, page: int | None, db_url: str | None = None
) -> None:
    """Every row's last leaf fails its groups, and the worker stops before that leaf's own loss is written.

    One worker leaves one such row, so the run is resumed once for each. Every resume restores the groups
    that failed before, and carries only the failure that the last stop left outwards.
    """
    if page is not None:
        assert rows > page
        patch.setattr(restore_read_model, "_FAILURE_CANDIDATE_PAGE_SIZE", page)
    docs = _documents(rows, 2)
    patch.setattr(ValueTransform, "process", _lose(frozenset({"'y2'"}), ValueTransform.process))
    results = _keep_results(patch)
    alone = _build(tmp_path / "alone", SinkEffectExecutionPurpose.FRESH, pipeline=_FOUR_ROUTED_LEAVES, docs=docs)
    try:
        alone.run()
        expected = _record(alone)
        results.pop()
    finally:
        alone.db.close()

    close_claim = TokenSchedulerRepository.mark_pending_sink
    stopped_tokens: set[str] = set()

    def stop_before_the_loss_commits(scheduler: TokenSchedulerRepository, **kwargs: Any) -> Any:
        if kwargs["group_losses"]:
            work = token_work_items_table.c
            with run.db.connection() as conn:
                token_id = str(conn.execute(select(work.token_id).where(work.work_item_id == kwargs["work_item_id"])).scalar_one())
            if token_id not in stopped_tokens:
                stopped_tokens.add(token_id)
                raise _Cut("before the claim closes")
        return close_claim(scheduler, **kwargs)

    root = tmp_path / "stopped"
    run = _build(root, SinkEffectExecutionPurpose.FRESH, pipeline=_FOUR_ROUTED_LEAVES, docs=docs, db_url=db_url)
    try:
        with patch.context() as stopping:
            stopping.setattr(TokenSchedulerRepository, "mark_pending_sink", stop_before_the_loss_commits)
            with pytest.raises(_Cut):
                run.run()
            with run.db.connection() as conn:
                run_id = str(conn.execute(select(runs_table.c.run_id)).scalar_one())
            for number in range(1, rows + 1):
                assert len(stopped_tokens) == number
                _bury(run, run_id)
                run.db.close()
                run = _build(root, SinkEffectExecutionPurpose.RESUME, pipeline=_FOUR_ROUTED_LEAVES, db_url=db_url)
                if number < rows:
                    with pytest.raises(_Cut):
                        _resume(run, run_id)
                else:
                    assert _resume(run, run_id) == (True, None)
        # The recorded causes can name one arrived member more after a restart; everything else is equal.
        assert _record(run)[:-1] == expected[:-1]
        losses = group_losses_table.c
        with run.db.connection() as conn:
            by_closer = Counter(conn.execute(select(losses.closer_name)).scalars())
            unadopted = conn.execute(select(func.count()).where(losses.adopted_epoch.is_(None))).scalar_one()
        assert by_closer == {"merge_deep_y": rows, "merge_inner": rows, "merge_outer": rows}
        assert unadopted == 0
    finally:
        run.db.close()


@pytest.mark.parametrize(("rows", "page"), [(2, None), (5, 2)], ids=["two-rows", "more-groups-than-one-page"])
def test_each_resume_carries_only_its_own_failed_group_outwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: int, page: int | None
) -> None:
    scenario_each_resume_stops_at_the_next_failed_group(tmp_path, monkeypatch, rows=rows, page=page)
