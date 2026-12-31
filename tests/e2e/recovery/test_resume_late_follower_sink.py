"""A follower joins a resumed leader after its first pending-sink recovery."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal

import pytest
from sqlalchemy import select, update

from elspeth.contracts import RowResult, RunStatus
from elspeth.contracts.config import RuntimeRetryConfig
from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.errors import GracefulShutdownError
from elspeth.contracts.events import RunSummary
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.run_result import RunResult
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.core.checkpoint.recovery import RecoveryManager
from elspeth.core.config import resolve_config
from elspeth.core.landscape.database_clock import read_landscape_transaction_time
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import runs_table, scheduler_events_table, token_outcomes_table, token_work_items_table
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.member import member_payload_store
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.engine.admission import AdmissionPermit
from elspeth.engine.orchestrator.follower import build_follower_processor
from elspeth.engine.orchestrator.leader_follower_drain import LeaderFollowerDrain
from elspeth.engine.processor import RowProcessor
from elspeth.engine.scheduler_drain import SchedulerDrainCoordinator
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.helpers.count_group_followers import at_source_end
from tests.integration.pipeline.test_nested_loss_stop_and_crash import _HEAD, _SHAPES, _TWO_DOCS, _build, _mark, _ProcessFault
from tests.integration.pipeline.test_stop_probe_sweep import _lose, _run, _writes


def _join_peer(peer: dict[str, Any], run_id: str) -> tuple[WorkerMembershipToken, RunPayloadStore]:
    config, settings, graph = peer["config"], peer["settings"], peer["graph"]
    binding = require_ready_payload_root(peer["db"], peer["payload_store"].base_path)
    member = peer["orchestrator"].join_run(run_id, settings, config=config, graph=graph, payload_binding=binding)
    store = member_payload_store(peer["db"], binding=binding, member_token=member, dependencies=PayloadDependencyPlan.from_graph(graph))
    return member, store


def _park_remaining_row(peer: dict[str, Any], run_id: str) -> str:
    config, settings, graph = peer["config"], peer["settings"], peer["graph"]
    member, store = _join_peer(peer, run_id)
    factory = RecorderFactory(peer["db"], payload_store=store)
    follower = build_follower_processor(
        factory=factory,
        member_token=member,
        graph=graph,
        config=config,
        payload_store=store,
        retry_config=RuntimeRetryConfig.from_settings(settings.retry),
    )
    ctx = PluginContext(
        run_id=run_id,
        config=resolve_config(settings),
        landscape=factory.plugin_audit_writer(),
        payload_store=store,
        member_token=member,
    )
    try:
        for transform in config.transforms:
            transform.on_start(ctx)
        follower._processor.drain_follower_ready_work(ctx)
        return member.worker_id
    finally:
        factory.run_coordination.depart_worker(member_token=member)


@pytest.mark.parametrize("schedule", ["solo", "joined", "stop-before-drain"])
def test_resume_writes_local_and_late_follower_sinks_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, schedule: Literal["solo", "joined", "stop-before-drain"]
) -> None:
    shape = "resume-late-follower"
    settings = at_source_end(_HEAD).partition("gates:")[0] + "transforms:" + _mark("mark", "fork_input", "out", "b")
    monkeypatch.setitem(_SHAPES, shape, (settings, _writes("b")))
    fresh = _build(tmp_path, shape, docs=_TWO_DOCS)
    claim = SchedulerDrainCoordinator._claim_ready
    work = token_work_items_table.c

    def stop_between_rows(drain: SchedulerDrainCoordinator, permit: AdmissionPermit) -> TokenWorkItem | None:
        with fresh["db"].connection() as conn:
            statuses = sorted(conn.execute(select(work.status).where(work.status != "terminal")).scalars())
        if statuses == ["pending_sink", "ready"]:
            raise _ProcessFault("one sink parked")
        return claim(drain, permit)

    try:
        with monkeypatch.context() as crash:
            crash.setattr(SchedulerDrainCoordinator, "_claim_ready", stop_between_rows)
            with pytest.raises(_ProcessFault, match="one sink parked"):
                _run(fresh, threading.Event())
        with fresh["db"].connection() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
    finally:
        fresh["db"].close()

    resumed = _build(tmp_path, shape, purpose=SinkEffectExecutionPurpose.RESUME)
    peer = _build(tmp_path, shape, purpose=SinkEffectExecutionPurpose.RESUME)
    db = resumed["db"]
    initial_recovery = SchedulerDrainCoordinator._drain_preexisting_pending_sinks
    worker: str | None = None
    stop = threading.Event()

    def join_after_recovery(drain: SchedulerDrainCoordinator, results: list[RowResult]) -> None:
        nonlocal worker
        initial_recovery(drain, results)
        if schedule != "solo" and worker is None:
            assert len(results) == 1
            worker = _park_remaining_row(peer, run_id)
            events = scheduler_events_table.c
            with db.connection() as conn:
                assert (
                    conn.execute(
                        select(events.token_id).where(events.from_lease_owner == worker, events.to_status == "pending_sink")
                    ).scalar_one()
                    != results[0].token.token_id
                )

    drain_pending = LeaderFollowerDrain.drain_pending_sink_work

    def stop_before_drain(drain: LeaderFollowerDrain, callback: Callable[[], bool]) -> None:
        stop.set()
        drain_pending(drain, callback)

    def resume() -> RunResult:
        recovery = RecoveryManager(db, resumed["checkpoints"])
        result: RunResult = resumed["orchestrator"].resume(
            resume_point=recovery.get_resume_point(run_id, resumed["graph"]),
            config=resumed["config"],
            graph=resumed["graph"],
            settings=resumed["settings"],
            payload_store=resumed["payload_store"],
            shutdown_event=stop,
        )
        return result

    try:
        monkeypatch.setattr(SchedulerDrainCoordinator, "_drain_preexisting_pending_sinks", join_after_recovery)
        if schedule == "stop-before-drain":
            with monkeypatch.context() as stopping:
                stopping.setattr(LeaderFollowerDrain, "drain_pending_sink_work", stop_before_drain)
                with pytest.raises(GracefulShutdownError):
                    resume()
            with db.connection() as conn:
                assert conn.execute(select(runs_table.c.status)).scalar_one() == RunStatus.INTERRUPTED
                assert conn.execute(select(work.status).where(work.status != "terminal")).scalars().all() == ["pending_sink"]
            assert [json.loads(line)["id"] for line in (tmp_path / "out.jsonl").read_text().splitlines()] == [1]
            db.close()
            resumed = _build(tmp_path, shape, purpose=SinkEffectExecutionPurpose.RESUME)
            db = resumed["db"]
            stop.clear()

        result = resume()
        assert (worker is None) == (schedule == "solo")
        assert result.status == RunStatus.COMPLETED
        assert result.rows_processed == result.rows_succeeded == 2
        assert sorted(json.loads(line)["id"] for line in (tmp_path / "out.jsonl").read_text().splitlines()) == [1, 2]
        with db.connection() as conn:
            assert set(conn.execute(select(work.status)).scalars()) == {"terminal"}
            outcomes = token_outcomes_table.c
            completed = conn.execute(select(outcomes.token_id).where(outcomes.completed == 1)).scalars().all()
            assert len(completed) == len(set(completed)) == 2
    finally:
        peer["db"].close()
        db.close()


@pytest.mark.parametrize("schedule", ["fresh", "resume", "resume-local"])
def test_stop_counts_only_this_attempts_follower_decisions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, schedule: str) -> None:
    shape = "stop-during-peer-wait"
    settings = at_source_end(_HEAD).partition("gates:")[0] + "transforms:" + _mark("mark", "fork_input", "out", "b")
    docs = [*_TWO_DOCS, dict(_TWO_DOCS[1], id=3)]
    if schedule == "fresh":
        docs = docs[1:]
    monkeypatch.setitem(_SHAPES, shape, (settings, _writes("b")))
    monkeypatch.setattr(ValueTransform, "process", _lose(lambda transform, row: row["id"] < 3, ValueTransform.process))

    leader = _build(tmp_path, shape, docs=docs)
    peer = _build(tmp_path, shape, purpose=SinkEffectExecutionPurpose.RESUME)
    claim = SchedulerDrainCoordinator._claim_ready
    waiting = RowProcessor.has_peer_active_leases
    stop = threading.Event()
    summaries: list[RunSummary] = []
    work = token_work_items_table.c
    offered = False
    held: TokenWorkItem | None = None
    member: WorkerMembershipToken | None = None

    def offer_rows(drain: SchedulerDrainCoordinator, permit: AdmissionPermit) -> TokenWorkItem | None:
        nonlocal offered, held, member
        if not offered:
            with leader["db"].connection() as conn:
                ready = conn.execute(select(work.run_id).where(work.status == "ready")).scalars().all()
            if ready:
                offered = True
                run_id = ready[0]
                if len(ready) == 3:
                    _park_remaining_row(peer, run_id)
                    raise _ProcessFault("prior follower decision")
                if schedule == "resume-local" and len(ready) == 2:
                    offered = False
                    return claim(drain, permit)
                if schedule != "resume-local":
                    _park_remaining_row(peer, run_id)
                member, store = _join_peer(peer, run_id)
                factory = RecorderFactory(peer["db"], payload_store=store)
                held = factory.scheduler.claim_ready(member_token=member, lease_owner=member.worker_id, lease_seconds=60)
                assert held is not None
        return claim(drain, permit)

    def stop_in_wait(processor: RowProcessor) -> bool:
        active = waiting(processor)
        if active and held is not None:
            stop.set()
        return active

    def resume() -> RunResult:
        recovery = RecoveryManager(leader["db"], leader["checkpoints"])
        result: RunResult = leader["orchestrator"].resume(
            resume_point=recovery.get_resume_point(run_id, leader["graph"]),
            config=leader["config"],
            graph=leader["graph"],
            settings=leader["settings"],
            payload_store=leader["payload_store"],
            shutdown_event=stop,
        )
        return result

    try:
        with monkeypatch.context() as probe:
            probe.setattr(SchedulerDrainCoordinator, "_claim_ready", offer_rows)
            probe.setattr(RowProcessor, "has_peer_active_leases", stop_in_wait)
            if schedule != "fresh":
                with pytest.raises(_ProcessFault, match="prior follower decision"):
                    _run(leader, stop)
                with leader["db"].connection() as conn:
                    run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
                leader["db"].close()
                leader = _build(tmp_path, shape, purpose=SinkEffectExecutionPurpose.RESUME)
                offered = False
            probe.setattr(
                leader["orchestrator"]._events, "emit", lambda event: summaries.append(event) if isinstance(event, RunSummary) else None
            )
            with pytest.raises(GracefulShutdownError) as interrupted:
                if schedule == "fresh":
                    _run(leader, stop)
                else:
                    resume()
        assert held is not None and member is not None and stop.is_set()
        run_id = member.run_id
        (summary,) = summaries
        error = interrupted.value
        assert (error.rows_failed, error.rows_quarantined, summary.failed, summary.quarantined) == (1, 1, 1, 1)
        # Interruption ended membership. A later takeover meets the expired lease.
        with leader["db"].engine.begin() as conn:
            expired = read_landscape_transaction_time(conn) - timedelta(hours=1)
            assert (
                conn.execute(
                    update(token_work_items_table)
                    .where(work.work_item_id == held.work_item_id, work.lease_owner == member.worker_id, work.status == "leased")
                    .values(lease_expires_at=expired)
                ).rowcount
                == 1
            )
        stop.clear()
        leader["db"].close()
        leader = _build(tmp_path, shape, purpose=SinkEffectExecutionPurpose.RESUME)
        result = resume()
        assert result.status == RunStatus.COMPLETED_WITH_FAILURES
        assert result.rows_failed == result.rows_quarantined == len(docs) - 1
        assert result.rows_succeeded == 1
    finally:
        leader["db"].close()
        peer["db"].close()
