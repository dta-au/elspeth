"""A timeout publishes a READY continuation that a peer can immediately advance."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import select

from elspeth.config_loading import load_settings_from_yaml_string
from elspeth.contracts.config import RuntimeRetryConfig
from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import group_losses_table, node_states_table, scheduler_events_table, token_work_items_table
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.member import member_payload_store
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.engine.clock import MockClock
from elspeth.engine.coalesce_executor import CoalesceExecutor, CoalesceOutcome
from elspeth.engine.orchestrator import Orchestrator
from elspeth.engine.orchestrator.follower import build_follower_processor
from elspeth.engine.processor import RowProcessor
from tests.helpers.count_group_followers import exercise_restricted_follower
from tests.integration.pipeline import test_nearest_bound_continuation as nested


@pytest.mark.parametrize("peer_advances", [False, True], ids=["leader-claims-ready", "peer-reaches-collector"])
def test_timeout_merge_published_once_before_collector_intake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, peer_advances: bool) -> None:
    """Pause the leader after publication. Only the owner of the merged child varies."""
    path = tmp_path / "docs.jsonl"
    path.write_text(json.dumps({"id": 1, "items": [3]}) + "\n")
    raw = yaml.safe_load(nested._SETTINGS_YAML.format(input_path=path, output_path=tmp_path / "output.jsonl"))
    raw["coalesce"][0].update(policy="best_effort", timeout_seconds=60)
    raw["collectors"][0]["input"] = "scaled"
    raw["transforms"].append(
        {
            "name": "scale",
            "plugin": "value_transform",
            "input": "inner_merge",
            "on_success": "scaled",
            "on_error": "discard",
            "options": {"schema": {"mode": "observed"}, "operations": [{"target": "item", "expression": "row['item'] * 10"}]},
        }
    )
    settings = load_settings_from_yaml_string(yaml.safe_dump(raw))
    env = nested._build_pipeline(tmp_path, settings=settings)
    db = env["db"]
    clock = MockClock(start=1_750_000_000.0)
    orchestrator = Orchestrator(db, clock=clock)
    env["orchestrator"] = orchestrator
    graph = env["graph"]
    dependencies = PayloadDependencyPlan.from_graph(graph)
    right_node = graph.get_transform_id_map()[2]
    claim = TokenSchedulerRepository.claim_ready
    check = CoalesceExecutor.check_timeouts
    fire = RowProcessor._complete_coalesce_fire
    held: TokenWorkItem | None = None
    right: WorkerMembershipToken | None = None
    right_store: RunPayloadStore | None = None
    timed_out: list[str] = []
    work = token_work_items_table.c

    def join(run_id: str) -> tuple[WorkerMembershipToken, RunPayloadStore]:
        binding = require_ready_payload_root(db, env["payload_store"].base_path)
        with exercise_restricted_follower():
            member = orchestrator.join_run(run_id, settings, config=env["config"], graph=graph, payload_binding=binding)
        return member, member_payload_store(db, binding=binding, member_token=member, dependencies=dependencies)

    def drain(member: WorkerMembershipToken, store: RunPayloadStore) -> None:
        factory = RecorderFactory(db, payload_store=store)
        follower = build_follower_processor(
            factory=factory,
            member_token=member,
            graph=graph,
            config=env["config"],
            payload_store=store,
            retry_config=RuntimeRetryConfig.from_settings(settings.retry),
        )
        ctx = PluginContext(
            run_id=member.run_id, config={}, landscape=factory.plugin_audit_writer(), payload_store=store, member_token=member
        )
        try:
            follower._processor.drain_follower_ready_work(ctx)
        finally:
            factory.run_coordination.depart_worker(member_token=member)

    def interleave(self: TokenSchedulerRepository, **kwargs: Any) -> TokenWorkItem | None:
        nonlocal held, right, right_store
        if right is None:
            with db.connection() as conn:
                first = conn.execute(
                    select(work.run_id, work.node_id)
                    .where(work.status == "ready")
                    .order_by(work.ingest_sequence, work.step_index, work.creation_seq)
                    .limit(1)
                ).first()
            if first and first.node_id == right_node:
                right, right_store = join(first.run_id)
                scheduler = TokenSchedulerRepository(db.engine, payload_store=right_store)
                held = claim(scheduler, member_token=right, lease_owner=right.worker_id, lease_seconds=300)
                assert held is not None and held.node_id == right_node
        elif kwargs["member_token"] == right:
            if held is None:
                # Leave the merged continuation to the leader in the control.
                return None
            # Resume this follower at the return from its real claim, still under its original lease.
            item, held = held, None
            return item
        return claim(self, **kwargs)

    def expire(self: CoalesceExecutor, **kwargs: Any) -> list[CoalesceOutcome]:
        if kwargs["coalesce_name"] == "inner_merge" and held is not None:
            clock.advance(61)
        outcomes = check(self, **kwargs)
        timed_out.extend(outcome.merged_token.token_id for outcome in outcomes if outcome.merged_token is not None)
        return outcomes

    def publish(self: RowProcessor, **kwargs: Any) -> None:
        fire(self, **kwargs)
        if kwargs["coalesce_name"] != "inner_merge":
            return
        assert held is not None and right is not None and right_store is not None
        (ready,) = nested._inner_continuations(env)
        assert timed_out == [ready.token_id]
        assert ready.status == "ready" and TokenSchedulerRepository.deserialize_row_payload(ready.row_payload_json)["item"] == 3
        if peer_advances:
            peer, peer_store = join(ready.run_id)
            drain(peer, peer_store)
            (blocked,) = nested._inner_continuations(env)
            assert blocked.work_item_id == ready.work_item_id and blocked.status == "blocked"
            assert blocked.barrier_adopted_epoch is None and blocked.collector_name == "page_stitcher"
            assert TokenSchedulerRepository.deserialize_row_payload(blocked.row_payload_json)["item"] == 30
            events = scheduler_events_table.c
            with db.connection() as conn:
                assert (
                    conn.execute(
                        select(events.from_lease_owner).where(events.work_item_id == ready.work_item_id, events.to_status == "blocked")
                    ).scalar_one()
                    == peer.worker_id
                )
        drain(right, right_store)
        if not peer_advances:
            (untouched,) = nested._inner_continuations(env)
            assert untouched.status == "ready" and untouched.row_payload_json == ready.row_payload_json

    monkeypatch.setattr(TokenSchedulerRepository, "claim_ready", interleave)
    monkeypatch.setattr(CoalesceExecutor, "check_timeouts", expire)
    monkeypatch.setattr(RowProcessor, "_complete_coalesce_fire", publish)
    try:
        result = nested._run(env)
        assert result.status == RunStatus.COMPLETED_WITH_FAILURES
        (child,) = nested._inner_continuations(env)
        assert timed_out == [child.token_id] and held is None
        assert child.barrier_adopted_epoch is not None
        with db.connection() as conn:
            assert set(conn.execute(select(work.status)).scalars()) == {"terminal"}
            assert conn.execute(select(group_losses_table)).first() is None
            right_token = conn.execute(select(work.token_id).where(work.node_id == right_node)).scalar_one()
            states = node_states_table.c
            error = conn.execute(select(states.error_json).where(states.token_id == right_token, states.status == "failed")).scalar_one()
        assert json.loads(error)["member_disposition"] == "late_arrival_after_merge"
        (row,) = env["output_path"].read_text().splitlines()
        summary = json.loads(row)
        assert (summary["count"], summary["sum"]) == (1, 30)
    finally:
        db.close()
