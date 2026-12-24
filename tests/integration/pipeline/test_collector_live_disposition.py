"""Live collector settlement must respect the plugin's exact member partition."""

from __future__ import annotations

import threading
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts import CommittedCollect
from elspeth.contracts.audit import TokenOutcome
from elspeth.contracts.enums import BatchStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.landscape.data_flow_repository import DataFlowRepository
from elspeth.core.landscape.schema import (
    batches_table,
    group_records_table,
    token_outcomes_table,
    token_parents_table,
    token_work_items_table,
)
from elspeth.engine._error_hash import compute_error_hash
from elspeth.engine.barrier_coordination import BarrierIntakeCoordinator, BarrierIntakeDisposition
from elspeth.engine.executors.collector import CollectorOutcome
from tests.integration.pipeline import test_nested_loss_stop_and_crash as nested
from tests.integration.pipeline.test_collector_release_restart import _quarantine_pipeline
from tests.integration.pipeline.test_stop_probe_sweep import _run, _status


@pytest.mark.parametrize("prior", [TerminalPath.UNROUTED, TerminalPath.ABANDONED, TerminalPath.BUFFERED])
def test_live_collector_refuses_prior_survivor_failure_before_mint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prior: TerminalPath
) -> None:
    shape = _quarantine_pipeline(monkeypatch)
    env = nested._build(tmp_path, shape, docs=[dict(nested._DOCS[0], items=[0, 1, 0, 2])])
    collect = DataFlowRepository.collect_tokens
    failed: list[str] = []

    def conflict(repo: DataFlowRepository, **kwargs: Any) -> CommittedCollect:
        ref = kwargs["member_refs"][1]
        batch_id = None
        if prior is TerminalPath.BUFFERED:
            # Rule 6 prevents constructing this history through a valid graph.
            # Supply a same-run batch so the prior outcome is well-formed.
            batch_id = "unexpected-batch"
            with env["db"].write_connection() as conn:
                conn.execute(
                    batches_table.insert().values(
                        batch_id=batch_id,
                        run_id=ref.run_id,
                        aggregation_node_id=kwargs["collector_node_id"],
                        status=BatchStatus.DRAFT,
                        created_at=datetime.now(UTC),
                    )
                )
        repo.record_token_outcome_leader(
            ref,
            TerminalOutcome.FAILURE if prior is TerminalPath.UNROUTED else None,
            prior,
            coordination_token=kwargs["coordination_token"],
            batch_id=batch_id,
            error_hash=compute_error_hash("prior failure") if prior is TerminalPath.UNROUTED else None,
        )
        failed.append(ref.token_id)
        return collect(repo, **kwargs)

    monkeypatch.setattr(DataFlowRepository, "collect_tokens", conflict)
    work, outcomes, groups = token_work_items_table.c, token_outcomes_table.c, group_records_table.c
    try:
        with pytest.raises(AuditIntegrityError, match=r"collector.*(?:terminal|abandoned|buffered)"):
            _run(env, threading.Event())
        with env["db"].connection() as conn:
            assert not conn.execute(select(groups.group_id).where(groups.closes_group_id.is_not(None))).all()
            members = conn.scalars(
                select(work.token_id).where(work.collector_name == "stitch", work.status == TokenWorkStatus.BLOCKED)
            ).all()
            assert len(members) == 4
            decisions = select(outcomes.token_id, outcomes.path, outcomes.completed).where(outcomes.token_id.in_(members))
            assert conn.execute(decisions).all() == [(failed[0], prior, int(prior is TerminalPath.UNROUTED))]
    finally:
        env["db"].close()


def test_live_collector_refuses_misbound_quarantine_hash_before_mint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shape = _quarantine_pipeline(monkeypatch)
    env = nested._build(tmp_path, shape, docs=[dict(nested._DOCS[0], items=[0, 1, 0, 2])])
    collect = DataFlowRepository.collect_tokens

    def mismatch(repo: DataFlowRepository, **kwargs: Any) -> CommittedCollect:
        verdict = kwargs["verdict"]
        first, second, third, fourth = verdict.arrivals
        assert first.quarantine_hash and third.quarantine_hash and first.quarantine_hash != third.quarantine_hash
        wrong = replace(third, quarantine_hash=first.quarantine_hash)
        kwargs["verdict"] = replace(verdict, arrivals=(first, second, wrong, fourth))
        return collect(repo, **kwargs)

    monkeypatch.setattr(DataFlowRepository, "collect_tokens", mismatch)
    work, outcomes, groups = token_work_items_table.c, token_outcomes_table.c, group_records_table.c
    try:
        with pytest.raises(AuditIntegrityError, match="collector quarantine hash"):
            _run(env, threading.Event())
        with env["db"].connection() as conn:
            assert not conn.execute(select(groups.group_id).where(groups.closes_group_id.is_not(None))).all()
            blocked = select(work.token_id).where(work.collector_name == "stitch", work.status == TokenWorkStatus.BLOCKED)
            assert len(conn.scalars(blocked).all()) == 4
            assert not conn.scalars(select(outcomes.token_id).where(outcomes.token_id.in_(blocked))).all()
    finally:
        env["db"].close()


def test_live_collector_settles_survivors_without_per_member_outcome_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shape = _quarantine_pipeline(monkeypatch)
    env = nested._build(tmp_path, shape, docs=[dict(nested._DOCS[0], items=[0, 1, 0, 2])])
    read = DataFlowRepository.get_token_outcome
    lookups: list[str] = []

    def observe(repo: DataFlowRepository, token_id: str) -> TokenOutcome | None:
        lookups.append(token_id)
        return read(repo, token_id)

    monkeypatch.setattr(DataFlowRepository, "get_token_outcome", observe)
    work, outcomes = token_work_items_table.c, token_outcomes_table.c
    try:
        _run(env, threading.Event())
        assert _status(env) == "completed_with_failures"
        with env["db"].connection() as conn:
            members = conn.scalars(
                select(work.token_id).where(work.collector_name == "stitch", work.status == TokenWorkStatus.TERMINAL)
            ).all()
            assert len(members) == 4
            groups, parents = group_records_table.c, token_parents_table.c
            group_id = conn.scalar(select(groups.closes_group_id).where(groups.closes_group_id.is_not(None)))
            ordered = conn.scalars(select(parents.token_id).where(parents.token_id.in_(members)).order_by(parents.ordinal)).all()
            decisions = select(outcomes.token_id, outcomes.outcome, outcomes.path, outcomes.error_hash, outcomes.context_json).where(
                outcomes.token_id.in_(members), outcomes.completed == 1
            )
            assert set(conn.execute(decisions)) == {
                (
                    ordered[index],
                    TerminalOutcome.FAILURE,
                    TerminalPath.QUARANTINED_AT_SOURCE,
                    compute_error_hash(f"quarantined_in_group:{group_id}:{index}"),
                    None,
                )
                for index in (0, 2)
            } | {(ordered[index], TerminalOutcome.SUCCESS, TerminalPath.COALESCED, None, None) for index in (1, 3)}
            assert set(members).isdisjoint(lookups)
    finally:
        env["db"].close()


@pytest.mark.parametrize("conflict", [False, True])
def test_retried_collector_sweep_checks_partial_settlement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, conflict: bool) -> None:
    """Lose the first survivor acknowledgement, then retry the same in-memory outcome."""
    shape = _quarantine_pipeline(monkeypatch)
    env = nested._build(tmp_path, shape, docs=[dict(nested._DOCS[0], items=[0, 1, 0, 2])])
    record = DataFlowRepository.record_token_outcome_leader
    dispose = BarrierIntakeCoordinator._dispose_collector_outcome
    attempts: list[str] = []

    def interrupt(repo: DataFlowRepository, *args: Any, **kwargs: Any) -> str:
        if kwargs.get("path") is TerminalPath.COALESCED:
            attempts.append(kwargs["ref"].token_id)
            if len(attempts) == 1:
                if conflict:
                    kwargs.update(outcome=TerminalOutcome.FAILURE, path=TerminalPath.UNROUTED, error_hash=compute_error_hash("conflict"))
                record(repo, *args, **kwargs)
                raise nested._ProcessFault("lost survivor acknowledgement")
        return record(repo, *args, **kwargs)

    def retry(
        coordinator: BarrierIntakeCoordinator, outcome: CollectorOutcome, *, scope_row_id: str, retrying: bool = False
    ) -> BarrierIntakeDisposition | None:
        if outcome.held or retrying:
            return dispose(coordinator, outcome, scope_row_id=scope_row_id, retrying=retrying)
        # Model the sweep's retained head with a real, committed collector verdict.
        coordinator._undisposed_sweep_outcomes.append(outcome)
        with pytest.raises(nested._ProcessFault, match="lost survivor acknowledgement"):
            dispose(coordinator, outcome, scope_row_id=scope_row_id)
        ctx = PluginContext(run_id=coordinator._run_id, config={}, landscape=None)
        [result] = coordinator._flush_restored_collector_groups(ctx)
        return result

    monkeypatch.setattr(DataFlowRepository, "record_token_outcome_leader", interrupt)
    monkeypatch.setattr(BarrierIntakeCoordinator, "_dispose_collector_outcome", retry)
    try:
        if conflict:
            with pytest.raises(AuditIntegrityError, match="conflicting terminal"):
                _run(env, threading.Event())
            assert len(attempts) == 1
        else:
            _run(env, threading.Event())
            assert _status(env) == "completed_with_failures"
            assert len(attempts) == len(set(attempts)) == 2
    finally:
        env["db"].close()
