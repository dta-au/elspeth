"""A completed descendant collector is consistent with an open outer hold."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts import TokenInfo
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.core.checkpoint.recovery import group_binding_view_from_graph
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import node_states_table, token_lineage_frames_table, token_work_items_table
from elspeth.engine.executors.collector import CollectorExecutor, CollectorOutcome
from tests.integration.pipeline import test_nested_loss_stop_and_crash as nested
from tests.integration.pipeline.test_stop_probe_sweep import _resume, _run, _status

_PIPELINE = (
    nested._HEAD.partition("gates:")[0]
    + """
transforms:
  - name: documents
    plugin: json_explode
    input: fork_input
    on_success: outer_a
    on_error: discard
    options:
      array_field: more
      output_field: document
      index_field: document_index
      schema: {{mode: observed}}
"""
    + nested._INNER_SCOPE.partition("transforms:")[2]
    + nested._SCOPE_CLOSER
    + """
  - name: assemble
    plugin: batch_stats
    input: stitched
    on_success: out
    options:
      value_field: sum
      schema: {{mode: observed}}
"""
    + nested._INNER_SCOPE_DECLARED
    + """
  - name: all_documents
    opener: documents
    closer: assemble
    policy: require_all
"""
)


def test_collector_owner_check_requires_registered_bindings() -> None:
    with LandscapeDB.in_memory() as db:
        reads = RecorderFactory(db).barrier_restore
        with pytest.raises(ValueError, match="at least one collector binding"):
            reads.collector_member_completions(run_id="run", group_id="group", collector_nodes_by_opener={})


def test_outer_hold_survives_inner_collectors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shape = "nested-collector-hold"
    monkeypatch.setitem(nested._SHAPES, shape, (_PIPELINE, nested._both_collector_items))
    accept = CollectorExecutor.accept

    def cut(
        executor: CollectorExecutor, token: TokenInfo, collector_name: str, ctx: PluginContext, *, arrival_time: float | None = None
    ) -> CollectorOutcome:
        result = accept(executor, token, collector_name, ctx, arrival_time=arrival_time)
        if collector_name == "assemble":
            assert result.held
            raise nested._ProcessFault("outer hold")
        return result

    env = nested._build(tmp_path, shape)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(CollectorExecutor, "accept", cut)
            with pytest.raises(nested._ProcessFault, match="outer hold"):
                _run(env, threading.Event())
        bindings = group_binding_view_from_graph(env["graph"])
        inner = bindings.collector_closer_nodes["stitch"]
        outer = bindings.collector_closer_nodes["assemble"]
        bound_nodes = {opener: bindings.collector_closer_nodes[name] for opener, name in bindings.scope_opener_closers.items()}
        n = node_states_table.c
        w = token_work_items_table.c
        states = select(n.token_id, n.node_id, n.state_id, n.status).where(n.node_id.in_([inner, outer]))
        with env["db"].connection() as conn:
            before = conn.execute(states).all()
            held = conn.execute(
                select(w.token_id).where(w.collector_name == "assemble", w.status == "blocked", w.barrier_adopted_epoch.is_not(None))
            ).scalar_one()
            frames = token_lineage_frames_table.c
            run_id, group_id = conn.execute(select(frames.run_id, frames.group_id).where(frames.token_id == held, frames.depth == 0)).one()
        [pending] = [row for row in before if row.node_id == outer]
        assert pending.token_id == held and pending.status == "open"
        # Both inner groups completed two holds each and a flush guard on
        # the opener. Each guard token is also a direct outer member.
        assert [row.status for row in before if row.node_id == inner] == ["completed"] * 6
        reads = RecorderFactory(env["db"]).barrier_restore
        assert inner in reads.resolve_group_collector_node(run_id=run_id, group_id=group_id)
        assert not reads.collector_member_completions(run_id=run_id, group_id=group_id, collector_nodes_by_opener=bound_nodes)
        # Reversing the two bindings removes the proof that the completed
        # states on the openers are their own child flush guards.
        reversed_nodes = {opener: outer if node == inner else inner for opener, node in bound_nodes.items()}
        assert reads.collector_member_completions(run_id=run_id, group_id=group_id, collector_nodes_by_opener=reversed_nodes) == {inner}
    finally:
        env["db"].close()

    env = nested._build(tmp_path, shape, purpose=SinkEffectExecutionPurpose.RESUME)
    try:
        assert _resume(env) is None
        assert _status(env) == "completed"
        reads = RecorderFactory(env["db"]).barrier_restore
        assert reads.collector_member_completions(run_id=run_id, group_id=group_id, collector_nodes_by_opener=bound_nodes) == {outer}
        with env["db"].connection() as conn:
            after = conn.execute(states).all()
        assert all(row.status == "completed" for row in after)
        assert {(row.token_id, row.node_id, row.state_id) for row in before} <= {(row.token_id, row.node_id, row.state_id) for row in after}
        # Only the second outer hold and the final flush were added.
        assert len(after) == len(before) + 2
        assert {row.state_id for row in after if row.node_id == inner} == {row.state_id for row in before if row.node_id == inner}
        [row] = (tmp_path / "out.jsonl").read_text().splitlines()
        assert json.loads(row)["sum"] == 60
    finally:
        env["db"].close()
