"""A follower may claim any READY row, also one that arrives at a closer.

A second worker process claims every READY row of the run; the leader claims
none of them. The run must end as a run with one worker does, for a closer that
is the last step before the sink and for one that is not.
"""

from __future__ import annotations

import json
import multiprocessing
import threading
from contextlib import nullcontext
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

from elspeth.contracts.config import RuntimeRetryConfig
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.types import AggregationName
from elspeth.core.config import resolve_config
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import (
    batches_table,
    coalesce_effects_table,
    group_records_table,
    runs_table,
    scheduler_events_table,
    token_work_items_table,
)
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.member import member_payload_store
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.engine.admission import AdmissionPermit
from elspeth.engine.orchestrator.follower import build_follower_processor
from elspeth.engine.scheduler_drain import SchedulerDrainCoordinator
from tests.helpers.count_group_followers import at_source_end, exercise_restricted_follower
from tests.integration.pipeline.test_nested_loss_stop_and_crash import (
    _FINALIZE,
    _HEAD,
    _INNER_SCOPE,
    _INNER_SCOPE_DECLARED,
    _OUTER_COALESCE_OVER_SCOPE,
    _OUTER_ROW_UNION,
    _SCOPE_CLOSER,
    _build,
    _mark,
    _nested_fork,
    _nested_scope,
)
from tests.integration.pipeline.test_stop_probe_sweep import _run, _signature, _status

_DOCS = [
    {"id": 1, "value": 10, "items": [1, 2], "more": [7, 8]},
    {"id": 2, "value": 20, "items": [3, 4, 5], "more": [9]},
]
_BUFFERED = _HEAD.partition("gates:")[0].rstrip("\n")


def _coalesce(branches: str, *, on_success: str | None = "out") -> str:
    target = "" if on_success is None else f"\n    on_success: {on_success}"
    return f"""
coalesce:
  - name: merge_last
    branches: {{{{{branches}}}}}
    policy: require_all
    merge: nested{target}
"""


def _gate(name: str, source: str, target: str) -> str:
    return f"""
  - name: {name}
    input: {source}
    condition: "True"
    on_error: discard
    routes: {{{{"true": {target}, "false": discard}}}}"""


def _scope(*, gated: bool, on_success: str) -> str:
    """One document's items through a collector, with a gate between opener and closer or without one."""
    gates = "\ngates:" + _gate("page_gate", "page_in", "gated") if gated else ""
    transforms = _INNER_SCOPE.replace("input: outer_a", "input: fork_input")
    if gated:
        transforms = transforms.replace("input: page_in", "input: gated")
    return _BUFFERED + gates + transforms + _SCOPE_CLOSER.replace("on_success: stitched", f"on_success: {on_success}")


_FORK = _HEAD.rstrip("\n")
_BRANCH_A = _mark("tail_a", "outer_a", "a_out", "a")
_BRANCH_B = _mark("tail_b", "outer_b", "b_out", "b")
_PLAIN = "outer_a: a_out, outer_b: b_out"
_IDENTITY = "outer_a: outer_a, outer_b: b_out"

# Two last closers of one kind, each with its own sink: document 1 belongs in `out`, document 2 in `second`.
_TWO_SINKS = (
    _BUFFERED.replace(
        "\nsinks:\n",
        """
sinks:
  second:
    plugin: json
    on_write_failure: discard
    options:
      path: {out_path}.second.jsonl
      format: jsonl
      schema: {{mode: observed}}
""",
    )
    + """
gates:
  - name: which
    input: fork_input
    condition: "row['id'] == 1"
    on_error: discard
    routes: {{"true": one, "false": two}}"""
)


_FORK_OF_TWO = """
  - name: fork_NAME
    input: NAME
    condition: "True"
    on_error: discard
    routes: {{"true": fork, "false": discard}}
    fork_to: [NAME_a, NAME_b]"""
_MERGE_OF_TWO = """
  - name: merge_NAME
    branches: {{NAME_a: NAME_a, NAME_b: NAME_b_out}}
    policy: require_all
    merge: nested
    on_success: SINK"""
_EXPLODE = """
  - name: explode_NAME
    plugin: json_explode
    input: NAME
    on_success: NAME_pages
    on_error: discard
    options:
      array_field: items
      output_field: item
      schema: {{mode: observed}}"""
_STITCH = """
  - name: stitch_NAME
    plugin: batch_stats
    input: NAME_pages
    on_success: SINK
    options:
      value_field: item
      schema: {{mode: observed}}"""
_PAGES = """
  - name: pages_NAME
    opener: explode_NAME
    closer: stitch_NAME
    policy: require_all"""


def _for_both(entry: str) -> str:
    return "".join(entry.replace("NAME", name).replace("SINK", sink) for name, sink in (("one", "out"), ("two", "second")))


_SHAPES: dict[str, str] = {
    # The closer is the last step: its output is a sink.
    "last-coalesce": _FORK + "\ntransforms:" + _BRANCH_A + _BRANCH_B + _coalesce(_PLAIN),
    "last-coalesce-branch-without-a-step": _FORK + "\ntransforms:" + _BRANCH_B + _coalesce(_IDENTITY),
    "last-coalesce-gate-in-a-branch": (
        _FORK
        + _gate("branch_gate", "outer_a", "gated")
        + "\ntransforms:"
        + _mark("tail_a", "gated", "a_out", "a")
        + _BRANCH_B
        + _coalesce(_PLAIN)
    ),
    "last-coalesce-after-a-coalesce": _nested_fork(late_sibling=True),
    "last-coalesce-after-a-collector": _nested_scope(late_sibling=True) + _OUTER_COALESCE_OVER_SCOPE,
    "last-collector": _scope(gated=False, on_success="out") + _INNER_SCOPE_DECLARED,
    "last-collector-gate-in-the-scope": _scope(gated=True, on_success="out") + _INNER_SCOPE_DECLARED,
    "two-last-coalesces-two-sinks": (
        _TWO_SINKS
        + _for_both(_FORK_OF_TWO)
        + "\ntransforms:"
        + _for_both(_mark("tail_NAME", "NAME_b", "NAME_b_out", "b"))
        + "\ncoalesce:"
        + _for_both(_MERGE_OF_TWO)
    ),
    "two-last-collectors-two-sinks": (
        _TWO_SINKS + "\ntransforms:" + _for_both(_EXPLODE) + "\ncollectors:" + _for_both(_STITCH) + "\nscopes:" + _for_both(_PAGES)
    ),
    # One more step follows the closer.
    "coalesce-then-a-step": (
        _FORK
        + _gate("branch_gate", "outer_a", "gated")
        + "\ntransforms:"
        + _mark("tail_a", "gated", "a_out", "a")
        + _mark("last", "merge_last", "out", "z")
        + _coalesce("outer_a: a_out, outer_b: outer_b", on_success=None)
    ),
    # A gate behind the closer sends one document on to a step and the other to the sink.
    "coalesce-then-a-gate": (
        _FORK
        + _gate("choose", "merge_last", "chosen").replace('"True"', "\"row['outer_a']['id'] == 1\"").replace("discard", "out")
        + "\ntransforms:"
        + _BRANCH_A
        + _BRANCH_B
        + _mark("last", "chosen", "out", "z")
        + _coalesce(_PLAIN, on_success=None)
    ),
    "collector-then-a-step": (
        _scope(gated=True, on_success="stitched").replace("\ncollectors:", _mark("last", "stitched", "out", "z") + "\ncollectors:")
        + _INNER_SCOPE_DECLARED
    ),
    "row-union-then-a-step": _nested_scope(late_sibling=True, more_transforms=_FINALIZE) + _OUTER_ROW_UNION,
    # A released batch is claimed by the follower and held again at the next aggregation, the last step.
    "last-aggregation": (
        _BUFFERED
        + """
  - name: second_buffer
    plugin: test_passthrough_identity_batch
    input: marked
    on_success: out
    on_error: discard
    trigger: {{count: 100}}
    output_mode: passthrough
    options:
      schema: {{mode: observed}}
transforms:"""
        + _mark("mark", "fork_input", "marked", "b")
    ),
    # The second document has three items: its expansion is refused and the document fails.
    "expansion-over-the-width-limit": (_scope(gated=False, on_success="out") + _INNER_SCOPE_DECLARED + "\nmax_expand_group_width: 2\n"),
}
_FAILS_A_ROW = {"expansion-over-the-width-limit"}
# What `out` and `second` must hold: a merged row's document id, a collector row's sum of its document's items.
# A wrong sink is wrong with one worker too, so comparing the two runs cannot show it.
_WRITES = {"two-last-coalesces-two-sinks": ([1], [2]), "two-last-collectors-two-sinks": ([3], [12])}


def _written(sink_file: Path) -> list[int]:
    rows = [json.loads(line) for line in sink_file.read_text().splitlines()]
    return [row["sum"] if "sum" in row else next(iter(row.values()))["id"] for row in rows]


def _pipeline(root: Path, shape: str) -> dict[str, Any]:
    with pytest.MonkeyPatch.context() as patch:
        settings = at_source_end(_SHAPES[shape])
        patch.setattr("tests.integration.pipeline.test_nested_loss_stop_and_crash._SHAPES", {shape: (settings, lambda *_: False)})
        return _build(root, shape, docs=_DOCS)


def _follow(root: Path, shape: str, pipe: Connection) -> None:
    """Join the run, claim until nothing is READY, say so, and wait to be told to look again."""
    env = _pipeline(root, shape)
    db, config, settings, graph = env["db"], env["config"], env["settings"], env["graph"]
    run_id = pipe.recv()
    binding = require_ready_payload_root(db, env["payload_store"].base_path)
    with exercise_restricted_follower() if settings.collectors or shape == "last-aggregation" else nullcontext():
        member = env["orchestrator"].join_run(run_id, settings, config=config, graph=graph, payload_binding=binding)
    store = member_payload_store(db, binding=binding, member_token=member, dependencies=PayloadDependencyPlan.from_graph(graph))
    factory = RecorderFactory(db, payload_store=store)
    follower = build_follower_processor(
        factory=factory,
        member_token=member,
        graph=graph,
        config=config,
        payload_store=store,
        retry_config=RuntimeRetryConfig.from_settings(settings.retry),
    )

    def idle(_seconds: float) -> None:
        pipe.send(member.worker_id)
        pipe.recv()

    follower._wait_fn = idle
    ctx = PluginContext(
        run_id=run_id,
        config=resolve_config(settings),
        landscape=factory.plugin_audit_writer(),
        payload_store=store,
        shutdown_event=threading.Event(),
        member_token=member,
    )
    for transform in config.transforms:
        transform.on_start(ctx)
    follower.run(ctx)
    db.close()


def _closed_groups(env: dict[str, Any]) -> tuple[int, ...]:
    """How many coalesces merged, collectors released, batches ran and barrier rows were consumed so far."""
    events = scheduler_events_table.c
    with env["db"].connection() as conn:
        return tuple(
            conn.execute(query).scalar_one()
            for query in (
                select(func.count()).select_from(coalesce_effects_table),
                select(func.count()).select_from(group_records_table).where(group_records_table.c.closes_group_id.is_not(None)),
                select(func.count()).select_from(batches_table).where(batches_table.c.status == "completed"),
                select(func.count()).select_from(scheduler_events_table).where(events.from_status == "blocked"),
            )
        )


def _run_with_a_follower(env: dict[str, Any], root: Path, shape: str, monkeypatch: pytest.MonkeyPatch) -> tuple[int | None, str | None]:
    """Run the pipeline while a second process takes every READY row. Returns its exit code and worker id."""
    db = env["db"]
    spawn = multiprocessing.get_context("spawn")
    ours, theirs = spawn.Pipe()
    child = spawn.Process(target=_follow, args=(root, shape, theirs))
    child.start()
    theirs.close()
    worker_id: str | None = None
    gone = False
    claim = SchedulerDrainCoordinator._claim_ready

    def let_the_follower_claim(self: SchedulerDrainCoordinator, permit: AdmissionPermit) -> TokenWorkItem | None:
        nonlocal worker_id, gone
        work = token_work_items_table.c
        with db.connection() as conn:
            ready = conn.execute(select(func.count()).select_from(token_work_items_table).where(work.status == "ready")).scalar_one()
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
        if ready and not gone:
            before = _closed_groups(env)
            try:
                ours.send(run_id)
                assert ours.poll(60), "the follower neither went idle nor ended"
                worker_id = ours.recv()
            except (EOFError, BrokenPipeError):
                gone = True  # the follower's process ended; the leader goes on alone
            # The follower only holds: complete groups wait for the leader.
            assert _closed_groups(env) == before
        return claim(self, permit)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(SchedulerDrainCoordinator, "_claim_ready", let_the_follower_claim)
            _run(env, threading.Event())
    finally:
        if not gone:
            ours.send("look again")
        child.join(60)
        ours.close()
        if child.is_alive():
            child.terminate()
            child.join(30)
    return child.exitcode, worker_id


@pytest.mark.parametrize("shape", _SHAPES)
def test_a_follower_that_claims_every_ready_row_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str) -> None:
    alone = _pipeline(tmp_path / "alone", shape)
    _run(alone, threading.Event())
    expected = _signature(alone, tmp_path / "alone")
    alone["db"].close()
    ending = "completed_with_failures" if shape in _FAILS_A_ROW else "completed"
    assert expected[0] == ending

    root = tmp_path / "shared"
    env = _pipeline(root, shape)
    try:
        exitcode, worker_id = _run_with_a_follower(env, root, shape, monkeypatch)
        assert exitcode == 0
        assert _status(env) == ending
        assert _signature(env, root) == expected
        if shape in _WRITES:
            assert (_written(root / "out.jsonl"), _written(root / "out.jsonl.second.jsonl")) == _WRITES[shape]
        # The leader claims a source row as it reads it, for the first buffer. Every later claim is the follower's.
        events = scheduler_events_table.c
        first_buffer = env["graph"].get_aggregation_id_map()[AggregationName("eof_buffer")]
        with env["db"].connection() as conn:
            claimed_ready = (
                conn.execute(
                    select(events.to_lease_owner).where(
                        events.from_status == "ready", events.to_status == "leased", events.node_id != first_buffer
                    )
                )
                .scalars()
                .all()
            )
        assert claimed_ready
        assert set(claimed_ready) == {worker_id}
    finally:
        env["db"].close()
