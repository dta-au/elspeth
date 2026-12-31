"""A joined follower can hold an outer sibling across end-of-input intake."""

from __future__ import annotations

import multiprocessing
import threading
from contextlib import nullcontext
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any, Literal

import pytest
from sqlalchemy import select

from elspeth.cli_payload import payload_policy
from elspeth.contracts import PipelineRow, RunStatus
from elspeth.contracts.config import RuntimeRetryConfig
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.core.config import resolve_config
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import batches_table, group_losses_table, rows_table, scheduler_events_table, token_work_items_table
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.member import member_payload_store
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.engine.admission import AdmissionPermit
from elspeth.engine.orchestrator.follower import FollowerProcessor, build_follower_processor
from elspeth.engine.processor import RowProcessor
from elspeth.engine.scheduler_drain import SchedulerDrainCoordinator
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.e2e.recovery import test_multi_worker_leader_finalize as plain
from tests.fixtures.landscape import expire_lease, leader_token_for
from tests.helpers.count_group_followers import allow_count_group_follower, at_source_end, exercise_restricted_follower
from tests.integration.pipeline.test_nested_loss_stop_and_crash import (
    _HEAD,
    _SHAPES,
    _TWO_DOCS,
    _both_inner_branches,
    _build,
    _mark,
    _record,
)
from tests.integration.pipeline.test_stop_probe_sweep import _lose, _run, _status

_SHAPE = "coalesce-in-coalesce-losing-both-settled-at-once"
_Schedule = Literal["during-flush", "before-flush", "two-batches"]
_SERIAL = (
    _HEAD.partition("gates:")[0]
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
)


def _pipeline(root: Path, schedule: _Schedule) -> dict[str, Any]:
    settings, loses = _SHAPES[_SHAPE]
    if schedule == "before-flush":
        settings = settings.replace("count: 100", "count: 1")
    else:
        settings = at_source_end(settings)
    with pytest.MonkeyPatch.context() as patch:
        if schedule == "two-batches":
            patch.setitem(_SHAPES, schedule, (at_source_end(_SERIAL), loses))
            return _build(root, schedule, docs=_TWO_DOCS)
        patch.setitem(_SHAPES, _SHAPE, (settings, loses))
        return _build(root, _SHAPE)


def join_as_follower(env: dict[str, Any], run_id: str, *, item_heartbeat_seconds: int = 60) -> tuple[FollowerProcessor, PluginContext]:
    """Join a run as ``elspeth join`` does, up to the point where the follower starts to work."""
    config, settings, graph = env["config"], env["settings"], env["graph"]
    binding = require_ready_payload_root(env["db"], env["payload_store"].base_path)
    member = env["orchestrator"].join_run(run_id, settings, config=config, graph=graph, payload_binding=binding)
    store = member_payload_store(
        env["db"],
        binding=binding,
        member_token=member,
        dependencies=PayloadDependencyPlan.from_graph(graph),
        policy=payload_policy(settings.payload_store, continuation=(env["db"], run_id)),
    )
    factory = RecorderFactory(env["db"], payload_store=store)
    processor = build_follower_processor(
        factory=factory,
        member_token=member,
        graph=graph,
        config=config,
        payload_store=store,
        retry_config=RuntimeRetryConfig.from_settings(settings.retry),
        scheduler_heartbeat_seconds=item_heartbeat_seconds,
    )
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
    return processor, ctx


def _joined_sibling(root: Path, pipe: Connection, schedule: _Schedule, lose: bool) -> None:
    env = _pipeline(root, schedule)
    pipe.send("ready")
    assert pipe.poll(60)
    admission = allow_count_group_follower() if schedule == "before-flush" else nullcontext()
    with exercise_restricted_follower() if schedule == "two-batches" else admission:
        processor, ctx = join_as_follower(env, pipe.recv())
    assert ctx.member_token is not None
    worker_id = ctx.member_token.worker_id
    original = ValueTransform.process
    drain = RowProcessor.drain_follower_ready_work
    claimed = False

    def hold(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        nonlocal claimed
        if self._operations[0].expression == "'b'":
            claimed = True
            pipe.send(worker_id)
            assert pipe.poll(60) and pipe.recv() == "release"
            if lose:
                return TransformResult.error({"reason": "deliberate_failure"}, retryable=False)
        return original(self, row, ctx)

    def announce_disposition(self: RowProcessor, *args: Any, **kwargs: Any) -> Any:
        nonlocal claimed
        results = drain(self, *args, **kwargs)
        if claimed:
            pipe.send("settled")
            claimed = False
        return results

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ValueTransform, "process", hold)
        patch.setattr(RowProcessor, "drain_follower_ready_work", announce_disposition)
        processor.run(ctx)
    env["db"].close()


@pytest.mark.timing_sensitive
@pytest.mark.parametrize(
    ("schedule", "lose"),
    [("during-flush", False), ("before-flush", False), ("during-flush", True), ("before-flush", True), ("two-batches", False)],
    ids=["arrival-during-flush", "arrival-before-flush", "loss-during-flush", "loss-before-flush", "two-batches"],
)
def test_eof_waits_for_the_joined_peer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, schedule: _Schedule, lose: bool) -> None:
    env = _pipeline(tmp_path, schedule)
    db = env["db"]
    sibling_node = env["graph"].get_transform_id_map()[0 if schedule == "two-batches" else 2]
    spawn = multiprocessing.get_context("spawn")
    leader, follower = spawn.Pipe()
    child = spawn.Process(target=_joined_sibling, args=(tmp_path, follower, schedule, lose))
    claim = SchedulerDrainCoordinator._claim_ready
    active = RowProcessor.has_peer_active_leases
    owner: str | None = None
    released = False

    def offer_sibling(self: SchedulerDrainCoordinator, permit: AdmissionPermit) -> TokenWorkItem | None:
        nonlocal owner
        work = token_work_items_table.c
        if owner is None:
            with db.connection() as conn:
                first = conn.execute(
                    select(work.run_id, work.node_id)
                    .where(work.status == "ready")
                    .order_by(work.ingest_sequence, work.step_index, work.creation_seq)
                    .limit(1)
                ).first()
            if first and first.node_id == sibling_node:
                leader.send(first.run_id)
                assert leader.poll(60)
                owner = leader.recv()
                with db.connection() as conn:
                    assert (
                        conn.execute(select(work.lease_owner).where(work.node_id == sibling_node, work.status == "leased")).scalar_one()
                        == owner
                    )
        return claim(self, permit)

    def release_in_wait(self: RowProcessor) -> bool:
        nonlocal released
        leased = active(self)
        if leased and owner and not released:
            leader.send("release")
            assert leader.poll(60) and leader.recv() == "settled"
            released = True
        return leased

    monkeypatch.setattr(SchedulerDrainCoordinator, "_claim_ready", offer_sibling)
    monkeypatch.setattr(RowProcessor, "has_peer_active_leases", release_in_wait)
    monkeypatch.setattr(ValueTransform, "process", _lose(_both_inner_branches, ValueTransform.process))
    child.start()
    follower.close()
    try:
        assert leader.poll(60) and leader.recv() == "ready"
        _run(env, threading.Event())
        child.join(30)
        assert child.exitcode == 0
        assert owner and released
        if schedule == "two-batches":
            assert _status(env) == "completed"
            with db.connection() as conn:
                completed = (
                    conn.execute(select(batches_table.c.aggregation_node_id).where(batches_table.c.status == "completed")).scalars().all()
                )
            assert len(completed) == len(set(completed)) == 2
            return
        assert _status(env) == "completed_with_failures"
        events = scheduler_events_table.c
        losses = group_losses_table.c
        with db.connection() as conn:
            disposition = conn.execute(
                select(events.to_status).where(
                    events.node_id == sibling_node, events.from_lease_owner == owner, events.from_status == "leased"
                )
            ).scalar_one()
            outer = dict(
                conn.execute(select(losses.member_key, losses.adopted_epoch).where(losses.closer_name == "merge_outer")).tuples().all()
            )
        assert disposition == ("failed" if lose else "blocked")
        assert outer == ({"outer_a": 1, "outer_b": 1} if lose else {"outer_a": 1})
        if not lose:
            assert _record(env, tmp_path, _SHAPE)[-1] == ((("branch_lost:outer_a", ("outer_b",)), 1),)
    finally:
        leader.close()
        if child.is_alive():
            child.terminate()
            child.join(30)
        db.close()


@pytest.mark.parametrize("expired", [False, True], ids=["ready", "live-owner-expired-item"])
def test_no_barriers_finishes_peer_continuation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expired: bool) -> None:
    orch, db, store = plain._make_orch(tmp_path)
    work_id = ""
    polls = 0

    def seed(run_id: str) -> None:
        nonlocal work_id
        leader = plain._leader_payload(db, store, run_id, graph)
        factory = RecorderFactory(db, payload_store=leader)
        peer = plain._admit_peer(factory, run_id, leader.binding)
        follower = member_payload_store(db, binding=leader.binding, member_token=peer, dependencies=leader.dependencies)
        scheduler = TokenSchedulerRepository(db.engine, payload_store=follower)
        with db.connection() as conn:
            row_id, sequence = conn.execute(select(rows_table.c.row_id, rows_table.c.ingest_sequence)).one()
        token = factory.data_flow.create_token(row_id=row_id, coordination_token=leader_token_for(db, run_id))
        data = {"id": 2, "value": 20}
        item = scheduler.enqueue_ready(
            token_id=token.token_id,
            row_id=row_id,
            node_id=graph.get_transform_id_map()[0],
            step_index=1,
            ingest_sequence=sequence,
            row_payload_json=scheduler.serialize_row_payload(PipelineRow(data, plain._observed_contract(data))),
            member_token=peer,
        )
        work_id = item.work_item_id
        if expired:
            claimed = scheduler.claim_ready(member_token=peer, lease_owner=peer.worker_id, lease_seconds=300)
            assert claimed and claimed.work_item_id == work_id
            expire_lease(db.engine, work_id)

    def advance(seconds: float) -> None:
        nonlocal polls
        polls += 1
        assert polls <= 2
        if polls == 2:
            # The registry stays live, but this item now exceeds its stall allowance.
            expire_lease(db.engine, work_id, seconds_ago=10_000)

    config, graph, sink, _ = plain._build([{"id": 1, "value": 10}], seed)
    monkeypatch.setattr("elspeth.engine.orchestrator.leader_follower_drain.time.sleep", advance)
    try:
        result = orch.run(config, graph=graph, payload_store=store)
        assert result.status == RunStatus.COMPLETED
        assert polls == (2 if expired else 0)
        assert sorted(row["value"] for row in sink.results) == [10, 20]
    finally:
        db.close()
