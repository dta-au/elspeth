"""Restart after an inner collector mints its release, on either side of scheduler publication."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Insert, Update, select

from elspeth.contracts.enums import TerminalPath
from elspeth.contracts.errors import AuditIntegrityError, RunLeadershipLostError
from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.core.checkpoint.recovery import group_binding_view_from_graph
from elspeth.core.landscape.data_flow_repository import DataFlowRepository
from elspeth.core.landscape.execution.node_states import NodeStateRepository
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.scheduler.work_items import item_from_mapping
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
    group_records_table,
    node_states_table,
    scheduler_events_table,
    token_outcomes_table,
    token_parents_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.engine._error_hash import compute_error_hash
from elspeth.engine.processor import RowProcessor
from elspeth.engine.tokens import TokenManager
from elspeth.plugins.transforms.batch_replicate import BatchReplicate
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.pipeline import test_nested_loss_stop_and_crash as nested
from tests.integration.pipeline.test_collector_descendant_owner import _PIPELINE
from tests.integration.pipeline.test_collector_release_identity import _release_tokens
from tests.integration.pipeline.test_stop_probe_sweep import _resume, _run, _status, _undecided_tokens, _writes


def _interrupt_release(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    """Interrupt a successful collector flush or its recovery, outside the EOF aggregation."""
    collect = TokenManager.collect_tokens
    complete = TokenSchedulerRepository.complete_barrier
    record = DataFlowRepository.record_token_outcome_leader

    def after_mint(manager: TokenManager, **kwargs: Any) -> None:
        collect(manager, **kwargs)
        # Lose authority immediately after the release transaction returns.
        # The old leader must make no further decisions for these members.
        seat = kwargs["coordination_token"]
        raise RunLeadershipLostError(
            run_id=seat.run_id,
            worker_id=seat.worker_id,
            leader_epoch=seat.leader_epoch,
            verb="after collector mint",
        )

    def before_terminals(_processor: RowProcessor, *_args: Any, **kwargs: Any) -> None:
        assert kwargs["path"] is TerminalPath.COALESCED
        raise nested._ProcessFault("collector release")

    def after_first_terminal(repo: DataFlowRepository, *args: Any, **kwargs: Any) -> str:
        outcome_id = record(repo, *args, **kwargs)
        if kwargs.get("path") is TerminalPath.COALESCED:
            raise nested._ProcessFault("collector release")
        return outcome_id

    def cut(scheduler: TokenSchedulerRepository, **kwargs: Any) -> int:
        ready = kwargs["emitted_ready"]
        if len(ready) != 1 or ready[0].collector_name != "assemble":
            return complete(scheduler, **kwargs)
        if stage == "after-publication":
            complete(scheduler, **kwargs)
        raise nested._ProcessFault("collector release")

    with monkeypatch.context() as fault:
        if stage == "after-mint":
            fault.setattr(TokenManager, "collect_tokens", after_mint)
            with pytest.raises(RunLeadershipLostError, match="after collector mint"):
                _run(env, threading.Event())
            return
        if stage == "before-terminals":
            fault.setattr(RowProcessor, "record_group_member_terminals", before_terminals)
        elif stage in ("after-first-terminal", "during-retry"):
            fault.setattr(DataFlowRepository, "record_token_outcome_leader", after_first_terminal)
        else:
            fault.setattr(TokenSchedulerRepository, "complete_barrier", cut)
        with pytest.raises(nested._ProcessFault, match="collector release"):
            if stage == "during-retry":
                _resume(env)
            else:
                _run(env, threading.Event())


@pytest.mark.parametrize("stage", ["after-mint", "before-terminals", "after-first-terminal", "before-publication", "after-publication"])
def test_restart_preserves_inner_collector_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    _restart_inner_collector(tmp_path, monkeypatch, stage=stage, database_url=None)


@pytest.mark.testcontainer
def test_restart_preserves_inner_collector_release_on_postgres(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with postgres_test_target(driver="psycopg") as url:
        _restart_inner_collector(tmp_path, monkeypatch, stage="before-publication", database_url=url)


def _restart_inner_collector(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, stage: str, database_url: str | None) -> None:
    shape = "collector-release-restart"
    monkeypatch.setitem(nested._SHAPES, shape, (_PIPELINE, _writes("never")))
    # One document with two pages. Only stitch emits a continuation to assemble.
    env = nested._build(tmp_path, shape, docs=[dict(nested._DOCS[0], more=[7])], database_url=database_url)
    published = stage == "after-publication"
    work, outcomes, events = token_work_items_table.c, token_outcomes_table.c, scheduler_events_table.c
    try:
        _interrupt_release(env, monkeypatch, stage)
        inner = group_binding_view_from_graph(env["graph"]).collector_closer_nodes["stitch"]
        states = node_states_table.c
        with env["db"].connection() as conn:
            child = conn.execute(_release_tokens()).scalar_one()
            parents = select(work.token_id, work.status, work.barrier_adopted_epoch).where(work.collector_name == "stitch")
            members = conn.execute(parents).all()
            assert len(members) == 2
            assert all(member.status == (TokenWorkStatus.TERMINAL if published else TokenWorkStatus.BLOCKED) for member in members)
            if not published:
                assert all(member.barrier_adopted_epoch is not None for member in members)
            holds = select(states.status).where(states.node_id == inner)
            # Two member holds plus the flush guard on the opener.
            assert conn.execute(holds).scalars().all() == ["completed"] * 3
            terminals = select(outcomes.path).where(outcomes.token_id.in_([member.token_id for member in members]), outcomes.completed == 1)
            terminal_count = {"after-mint": 0, "before-terminals": 0, "after-first-terminal": 1}.get(stage, 2)
            assert conn.execute(terminals).scalars().all() == [TerminalPath.COALESCED] * terminal_count
            queued = conn.execute(select(work.status).where(work.token_id == child)).scalars().all()
            assert queued == ([TokenWorkStatus.READY] if published else [])
    finally:
        env["db"].close()

    env = nested._build(tmp_path, shape, purpose=SinkEffectExecutionPurpose.RESUME, database_url=database_url)
    try:
        assert _resume(env) is None
        assert _status(env) == "completed"
        assert _undecided_tokens(env) == []
        outer = group_binding_view_from_graph(env["graph"]).collector_closer_nodes["assemble"]
        with env["db"].connection() as conn:
            assert conn.execute(terminals).scalars().all() == [TerminalPath.COALESCED] * 2
            # Exactly the original release and the output minted by assemble.
            releases = conn.execute(_release_tokens()).scalars().all()
            assert len(releases) == 2 and child in releases
            enqueue = select(events.token_id).where(events.token_id == child, events.event_type == SchedulerEventType.ENQUEUE)
            assert conn.execute(enqueue).scalar_one() == child
            arrival = select(states.status).where(states.token_id == child, states.node_id == outer)
            assert conn.execute(arrival).scalar_one() == "completed"
            assert not conn.execute(select(work.token_id).where(work.status == TokenWorkStatus.BLOCKED)).all()
        (output,) = (tmp_path / "out.jsonl").read_text().splitlines()
        assert json.loads(output)["sum"] == 30
    finally:
        env["db"].close()


@pytest.mark.parametrize(
    "damage", ["flush_summary", "release_count", "missing_release", "hold_input", "child_ordinal", "child_payload", "abandoned_survivor"]
)
def test_restart_refuses_inconsistent_collector_release_before_any_new_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    _refuse_inconsistent_release(tmp_path, monkeypatch, damage=damage, database_url=None)


@pytest.mark.testcontainer
def test_restart_refuses_missing_collector_release_on_postgres(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with postgres_test_target(driver="psycopg") as url:
        _refuse_inconsistent_release(tmp_path, monkeypatch, damage="missing_release", database_url=url)


def _refuse_inconsistent_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, damage: str, database_url: str | None) -> None:
    shape = "collector-release-evidence"
    monkeypatch.setitem(nested._SHAPES, shape, (_PIPELINE, _writes("never")))
    env = nested._build(tmp_path, shape, docs=[dict(nested._DOCS[0], more=[7])], database_url=database_url)
    groups, states = group_records_table.c, node_states_table.c
    work, outcomes = token_work_items_table.c, token_outcomes_table.c
    try:
        _interrupt_release(env, monkeypatch, "before-terminals")
        inner = group_binding_view_from_graph(env["graph"]).collector_closer_nodes["stitch"]
        with env["db"].engine.begin() as conn:
            child = conn.execute(_release_tokens()).scalar_one()
            run_id, closed = conn.execute(select(groups.run_id, groups.closes_group_id).where(groups.closes_group_id.is_not(None))).one()
            change: Insert | Update
            if damage == "flush_summary":
                opener = conn.execute(select(groups.opener_token_id).where(groups.group_id == closed)).scalar_one()
                change = node_states_table.update().where(states.token_id == opener, states.node_id == inner).values(output_hash="0" * 64)
            elif damage == "hold_input":
                member = conn.execute(select(groups.opener_token_id).where(groups.closes_group_id == closed)).scalar_one()
                change = node_states_table.update().where(states.token_id == member, states.node_id == inner).values(input_hash="0" * 64)
            elif damage == "abandoned_survivor":
                # The second survivor must prevent settlement of even the first.
                first = select(groups.opener_token_id).where(groups.closes_group_id == closed).scalar_subquery()
                survivor = conn.execute(
                    select(work.token_id, work.barrier_blocked_at).where(work.collector_name == "stitch", work.token_id != first)
                ).one()
                change = token_outcomes_table.insert().values(
                    outcome_id="abandoned-survivor",
                    run_id=run_id,
                    token_id=survivor.token_id,
                    recorded_at=survivor.barrier_blocked_at,
                    path=TerminalPath.ABANDONED,
                    outcome=None,
                    completed=0,
                )
            elif damage == "child_ordinal":
                change = token_parents_table.update().where(token_parents_table.c.token_id == child).values(ordinal=1)
            elif damage == "child_payload":
                change = tokens_table.update().where(tokens_table.c.token_id == child).values(token_data_ref="0" * 64)
            elif damage == "missing_release":
                # Preserve the child and its lineage but remove the only link
                # proving which expansion the collector closed.
                change = group_records_table.update().where(groups.closes_group_id == closed).values(closes_group_id=None)
            else:
                change = group_records_table.update().where(groups.closes_group_id == closed).values(member_count=2)
            assert conn.execute(change).rowcount == 1
    finally:
        env["db"].close()

    env = nested._build(tmp_path, shape, purpose=SinkEffectExecutionPurpose.RESUME, database_url=database_url)
    try:
        expected = "no release record or recorded group failure" if damage == "missing_release" else r"(?i)collector"
        if damage == "abandoned_survivor":
            # Run-level status derivation rejects abandonment before restoring
            # barriers. Exercise the collector's own refusal independently.
            factory = RecorderFactory(env["db"], payload_store=env["payload_store"])
            with env["db"].connection() as conn:
                holds = select(token_work_items_table).where(work.run_id == run_id, work.collector_name == "stitch")
                blocked_items = [item_from_mapping(row) for row in conn.execute(holds).mappings()]
            with pytest.raises(AuditIntegrityError, match="Conflicting collector terminal"):
                factory.barrier_restore.get_committed_collector_residual(
                    run_id=run_id,
                    collector_node_id=inner,
                    collector_name="stitch",
                    group_id=closed,
                    items=blocked_items,
                )
            expected = "ABANDONED"
        with pytest.raises(AuditIntegrityError, match=expected):
            _resume(env)
        with env["db"].connection() as conn:
            blocked = select(work.token_id).where(work.collector_name == "stitch", work.status == TokenWorkStatus.BLOCKED)
            parents = conn.execute(blocked).scalars().all()
            assert len(parents) == 2
            assert not conn.execute(select(outcomes.token_id).where(outcomes.token_id.in_(parents), outcomes.completed == 1)).all()
            assert not conn.execute(select(work.token_id).where(work.token_id == child)).all()
    finally:
        env["db"].close()


def _quarantine_pipeline(monkeypatch: pytest.MonkeyPatch) -> str:
    shape = "collector-quarantine-restart"
    closer = nested._SCOPE_CLOSER.replace("batch_stats", "batch_replicate").replace("value_field: n", "copies_field: item")
    settings = (
        nested._HEAD.partition("gates:")[0]
        + nested._INNER_SCOPE.replace("input: outer_a", "input: fork_input")
        + closer.replace("on_success: stitched", "on_success: out")
        + nested._INNER_SCOPE_DECLARED
    )
    monkeypatch.setitem(nested._SHAPES, shape, (settings, _writes("never")))
    return shape


def test_late_collector_verdict_failure_rolls_back_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail after the flush guard write, while the release and both quarantines are still provisional."""
    shape = _quarantine_pipeline(monkeypatch)
    env = nested._build(tmp_path, shape, docs=[dict(nested._DOCS[0], items=[0, 1, 0, 2])])
    complete = NodeStateRepository.complete_node_state_on
    groups, outcomes, work = group_records_table.c, token_outcomes_table.c, token_work_items_table.c
    releases = select(groups.group_id).where(groups.closes_group_id.is_not(None))
    quarantines = select(outcomes.token_id).where(outcomes.path == TerminalPath.QUARANTINED_AT_SOURCE)
    children: list[str] = []

    def fail_flush(repo: NodeStateRepository, *args: Any, **kwargs: Any) -> Any:
        result = complete(repo, *args, **kwargs)
        output = kwargs.get("output_data")
        if isinstance(output, dict) and output.get("released_count") == 3 and output.get("member_count") == 4:
            conn = kwargs["conn"]
            children.extend(conn.execute(_release_tokens()).scalars())
            assert len(children) == 3
            assert len(conn.execute(quarantines).all()) == 2
            raise nested._ProcessFault("failed collector verdict")
        return result

    try:
        with monkeypatch.context() as fault:
            fault.setattr(NodeStateRepository, "complete_node_state_on", fail_flush)
            with pytest.raises(nested._ProcessFault, match="failed collector verdict"):
                _run(env, threading.Event())
        with env["db"].connection() as conn:
            assert not conn.execute(releases).all()
            assert not conn.execute(select(tokens_table.c.token_id).where(tokens_table.c.token_id.in_(children))).all()
            assert not conn.execute(quarantines).all()
            blocked = select(work.token_id).where(work.collector_name == "stitch", work.status == TokenWorkStatus.BLOCKED)
            assert len(conn.execute(blocked).all()) == 4
            assert not conn.execute(select(outcomes.token_id).where(outcomes.token_id.in_(blocked), outcomes.completed == 1)).all()
    finally:
        env["db"].close()


@pytest.mark.parametrize("stage", ["after-mint", "before-terminals", "during-retry"])
def test_restart_preserves_quarantine_and_sink_releases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    _restart_quarantine(tmp_path, monkeypatch, stage=stage, database_url=None)


@pytest.mark.testcontainer
def test_restart_preserves_ordered_quarantine_on_postgres(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with postgres_test_target(driver="psycopg") as url:
        _restart_quarantine(tmp_path, monkeypatch, stage="during-retry", database_url=url)


def _restart_quarantine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, stage: str, database_url: str | None) -> None:
    """First survivor owns the release even if the collector quarantines the first input."""
    shape = _quarantine_pipeline(monkeypatch)
    repeat = stage == "during-retry"
    items = [0, 1, 0, 2] if repeat else [1, 0, 2]
    env = nested._build(tmp_path, shape, docs=[dict(nested._DOCS[0], items=items)], database_url=database_url)
    parents, work, outcomes = token_parents_table.c, token_work_items_table.c, token_outcomes_table.c
    groups, events = group_records_table.c, scheduler_events_table.c
    try:
        _interrupt_release(env, monkeypatch, "before-terminals" if repeat else stage)
        with env["db"].connection() as conn:
            child_order = select(parents.token_id).where(parents.token_id.in_(_release_tokens())).order_by(parents.ordinal)
            children = conn.execute(child_order).scalars().all()
            assert len(set(children)) == len(children) == 3
            child_work = select(work.token_id).where(work.token_id.in_(children))
            assert not conn.execute(child_work).all()
            blocked = select(work.token_id).where(work.collector_name == "stitch", work.status == TokenWorkStatus.BLOCKED)
            member_order = select(parents.token_id).where(parents.token_id.in_(blocked)).order_by(parents.ordinal)
            members = conn.execute(member_order).scalars().all()
            assert len(members) == len(items)
            group_id, representative = conn.execute(
                select(groups.closes_group_id, groups.opener_token_id).where(groups.closes_group_id.is_not(None))
            ).one()
            first, last = [member for member, copies in zip(members, items, strict=True) if copies]
            assert representative == first
            assert set(conn.execute(select(parents.parent_token_id).where(parents.token_id.in_(children))).scalars()) == {first}
            opener = select(groups.opener_token_id).where(groups.group_id == group_id).scalar_subquery()
            node = group_binding_view_from_graph(env["graph"]).collector_closer_nodes["stitch"]
            states = node_states_table.c
            flush = select(states.success_reason_json).where(states.node_id == node, states.token_id == opener)
            excluded = [i for i, copies in enumerate(items) if not copies]
            assert json.loads(conn.execute(flush).scalar_one())["metadata"]["quarantined_indices"] == excluded
            quarantines = {
                (members[i], TerminalPath.QUARANTINED_AT_SOURCE, compute_error_hash(f"quarantined_in_group:{group_id}:{i}"))
                for i in excluded
            }
            decisions = select(outcomes.token_id, outcomes.path, outcomes.error_hash).where(
                outcomes.token_id.in_(members), outcomes.completed == 1
            )
            assert set(conn.execute(decisions)) == quarantines
    finally:
        env["db"].close()

    def no_replay(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("The collector already minted its outputs")

    monkeypatch.setattr(BatchReplicate, "process", no_replay)
    if repeat:
        env = nested._build(tmp_path, shape, purpose=SinkEffectExecutionPurpose.RESUME, database_url=database_url)
        try:
            _interrupt_release(env, monkeypatch, "during-retry")
            with env["db"].connection() as conn:
                assert conn.execute(child_order).scalars().all() == children
                assert not conn.execute(child_work).all()
                assert set(conn.execute(decisions)) == quarantines | {(first, TerminalPath.COALESCED, None)}
        finally:
            env["db"].close()

    env = nested._build(tmp_path, shape, purpose=SinkEffectExecutionPurpose.RESUME, database_url=database_url)
    try:
        assert _resume(env) is None
        assert _status(env) == "completed_with_failures"
        assert not _undecided_tokens(env)
        with env["db"].connection() as conn:
            assert conn.execute(child_order).scalars().all() == children
            assert set(conn.execute(_release_tokens()).scalars()) == set(children)
            assert not conn.execute(blocked).all()
            assert set(conn.execute(decisions)) == quarantines | {
                (first, TerminalPath.COALESCED, None),
                (last, TerminalPath.COALESCED, None),
            }
            emissions = select(events.token_id).where(
                events.token_id.in_(children), events.event_type == SchedulerEventType.MARK_PENDING_SINK
            )
            assert conn.execute(emissions.order_by(events.seq)).scalars().all() == children
        rows = [json.loads(line) for line in (tmp_path / "out.jsonl").read_text().splitlines()]
        assert sorted((row["item"], row["copy_index"]) for row in rows) == [(1, 0), (2, 0), (2, 1)]
    finally:
        env["db"].close()
