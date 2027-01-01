"""A joined worker commits nested losses before the leader's first escalation."""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts import RowResult, RunStatus
from elspeth.contracts.config.runtime import RuntimeCheckpointConfig, RuntimeRateLimitConfig
from elspeth.contracts.enums import FrameKind
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import GroupLossSpec
from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.contracts.types import CoalesceName
from elspeth.core.checkpoint import RecoveryManager
from elspeth.core.config import CheckpointSettings
from elspeth.core.dag.group_bindings import GroupBinding
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import group_losses_table, run_workers_table, scheduler_events_table, token_outcomes_table
from elspeth.core.rate_limit import RateLimitRegistry
from elspeth.engine.barrier_coordination import BarrierIntakeCoordinator
from elspeth.engine.orchestrator import Orchestrator
from elspeth.engine.processor import RowProcessor
from elspeth.engine.work_items import WorkItem
from tests.helpers.cli_joiner import start_cli_joiner
from tests.helpers.count_group_followers import at_source_end
from tests.integration.pipeline import test_follower_escalation_window_resume as window


@contextmanager
def _build(root: Path, purpose: SinkEffectExecutionPurpose, all_lost: bool) -> Iterator[window._Run]:
    # The CLI joiner resolves only shipped plugins. Use the same four-leaf
    # shape with a built-in passthrough batch and real transform discards.
    template = (
        at_source_end(window._FOUR_LEAVES)
        .replace("max_workers: 1", "max_workers: 2")
        .replace("plugin: test_passthrough_identity_batch", "plugin: batch_rank")
        .replace("output_mode: passthrough\n    options:", "output_mode: passthrough\n    options:\n      value_field: value")
    )
    template += f"\npayload_store:\n  base_path: {root / 'payloads'}\n"
    for expression in window._ALL_LOST if all_lost else window._PARTIAL_LOST:
        template = template.replace(f'expression: "{expression}"', '''expression: "row['value'] / 0"''')
    run = window._build(root, purpose, pipeline=template)
    registry = RateLimitRegistry(RuntimeRateLimitConfig.from_settings(run.settings.rate_limit))
    try:
        run.orchestrator = Orchestrator(
            run.db,
            checkpoint_manager=run.checkpoints,
            checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
            rate_limit_registry=registry,
        )
        if purpose is SinkEffectExecutionPurpose.FRESH:
            (root / "settings.yaml").write_text(template.format(input_path=root / "docs.jsonl", out_path=root / "out.jsonl"))
        yield run
    finally:
        registry.close()
        run.db.close()


def _joined_run(run: window._Run, all_lost: bool, *, interrupt: bool) -> str:
    intake = RowProcessor._run_barrier_intake_pass
    log = run.root / "join.log"
    audit = run.root / "audit.db"
    child: subprocess.Popen[bytes] | None = None
    expected = window._LEAVES if all_lost else {"deep_x1", "deep_y1"}
    observed: list[GroupLossSpec] = []
    worker: str | None = None

    def cut(_self: BarrierIntakeCoordinator, spec: GroupLossSpec, *, frame_kind: FrameKind, binding: GroupBinding) -> None:
        observed.append(spec)
        raise window._Cut("before the first escalation write")

    def interleave(processor: RowProcessor, ctx: PluginContext) -> tuple[list[RowResult], list[WorkItem]]:
        nonlocal child, worker
        with run.db.connection() as conn:
            ready = window._ready_leaves(conn, ctx.run_id)
        if ready.keys() != window._LEAVES or child is not None:
            return intake(processor, ctx)
        child = start_cli_joiner(run.root, ctx.run_id)
        # A separate reader can only see committed dispositions. Do not let
        # the leader adopt the first loss until all four claims have settled.
        observer = LandscapeDB.from_url(f"sqlite:///{audit}")
        try:
            deadline = time.monotonic() + 60
            while True:
                with observer.connection() as conn:
                    losses = conn.execute(select(group_losses_table)).all()
                    blocked = set(conn.execute(select(window._work.c.token_id).where(window._work.c.status == "blocked")).scalars())
                if len(losses) == len(expected) and all(ready[k] in blocked for k in ready.keys() - expected):
                    break
                assert child.poll() is None and time.monotonic() < deadline, (losses, log.read_text())
                time.sleep(0.025)
            with observer.connection() as conn:
                workers = run_workers_table.c
                worker = conn.execute(select(workers.worker_id).where(workers.role == "follower")).scalar_one()
                events = scheduler_events_table.c
                claims = (
                    conn.execute(select(events.token_id).where(events.event_type == "claim_ready", events.to_lease_owner == worker))
                    .scalars()
                    .all()
                )
                assert sorted(claims) == sorted(ready.values())
                assert {(loss.member_key, loss.token_id, loss.recorded_by, loss.adopted_epoch) for loss in losses} == {
                    (member, ready[member], worker, None) for member in expected
                }
                outcomes = token_outcomes_table.c
                decided = (
                    conn.execute(
                        select(outcomes.token_id, outcomes.outcome, outcomes.path).where(
                            outcomes.completed == 1, outcomes.token_id.in_(ready.values())
                        )
                    )
                    .tuples()
                    .all()
                )
                assert sorted(decided) == sorted((ready[k], "failure", "quarantined_at_source") for k in expected)
        finally:
            observer.close()
        if not interrupt:
            return intake(processor, ctx)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(BarrierIntakeCoordinator, "_stage_escalation_loss", cut)
            return intake(processor, ctx)

    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(RowProcessor, "_run_barrier_intake_pass", interleave)
            if interrupt:
                with pytest.raises(window._Cut, match="before the first escalation write"):
                    run.run()
            else:
                run.run()
        assert child is not None
        assert child.wait(30) == 0, log.read_text()
        # The command writes its log lines to the same file, also as JSON.
        records = [json.loads(line) for line in log.read_text().splitlines() if line.startswith("{")]
        joined, departed = [record for record in records if record["event"] in {"joined", "departed"}]
        assert joined["event"] == "joined" and departed["event"] == "departed"
        assert joined["worker_id"] == departed["worker_id"] == worker
        assert joined["run_id"] == departed["run_id"]
        if not interrupt:
            assert departed["run_status"] == RunStatus.COMPLETED_WITH_FAILURES.value
            return str(joined["run_id"])
        assert departed["run_status"] == RunStatus.FAILED.value
        assert len(observed) == 1 and observed[0].reason == "group_failed"
        assert observed[0].closer_name == "merge_inner"
        run_id = window._assert_cut(run, all_lost=all_lost)
        assert joined["run_id"] == run_id
        with run.db.connection() as conn:
            assert "merge_outer" not in conn.execute(select(group_losses_table.c.closer_name)).scalars().all()
        assert not (run.root / "out.jsonl").exists() or not (run.root / "out.jsonl").read_text()
        return run_id
    finally:
        if child is not None and child.poll() is None:
            child.terminate()
            child.wait(30)


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("all_lost", [True, False], ids=["all_lost", "partial"])
def test_joined_follower_escalation_window(tmp_path: Path, all_lost: bool) -> None:
    # Keep the follower in the control. With partial arrivals, the leader-only
    # path records different branch failure causes before the interruption.
    with _build(tmp_path / "control", SinkEffectExecutionPurpose.FRESH, all_lost) as control:
        _joined_run(control, all_lost, interrupt=False)
        expected = window._record(control)
        status, outcomes, _, sinks, losses, _, _ = expected
        quarantined = 4 if all_lost else 2
        assert status == RunStatus.COMPLETED_WITH_FAILURES.value
        assert outcomes == (
            (("failure", "quarantined_at_source"), quarantined),
            (("failure", "unrouted"), 5 - quarantined),
            (("transient", "fork_parent"), 4),
        )
        assert not sinks
        assert len(losses) == quarantined + 3
        assert {(closer, member, reason, adopted) for closer, _, member, _, reason, adopted in losses if reason == "group_failed"} == {
            ("merge_inner", "inner_a1", "group_failed", True),
            ("merge_inner", "inner_a2", "group_failed", True),
            ("merge_outer", "outer_a", "group_failed", True),
        }
        control_rows = window._ledger(control)
        outer_node = str(control.graph.get_coalesce_id_map()[CoalesceName("merge_outer")])
    with _build(tmp_path / "restart", SinkEffectExecutionPurpose.FRESH, all_lost) as stopped:
        run_id = _joined_run(stopped, all_lost, interrupt=True)
        before = window._ledger(stopped)
        assert window._record(stopped)[0] == RunStatus.FAILED.value
    with _build(stopped.root, SinkEffectExecutionPurpose.RESUME, all_lost) as resumed:
        assert window._assert_cut(resumed, all_lost=all_lost) == run_id
        assert window._ledger(resumed) == before
        point = RecoveryManager(resumed.db, resumed.checkpoints).get_resume_point(run_id, resumed.graph)
        result = resumed.orchestrator.resume(
            resume_point=point,
            config=resumed.config,
            graph=resumed.graph,
            settings=resumed.settings,
            payload_store=resumed.payload_store,
        )
        assert result.status is RunStatus.COMPLETED_WITH_FAILURES
        assert result.run_id == run_id
        assert (result.rows_processed, result.rows_succeeded, result.rows_failed) == (1, 0, 5)
        assert (result.rows_forked, result.rows_coalesced, result.rows_buffered) == (4, 0, 1)
        assert (result.rows_quarantined, result.rows_coalesce_failed) == ((4, 1) if all_lost else (2, 3))
        assert window._record(resumed) == expected
        if not all_lost:
            window._assert_preserved(before, window._ledger(resumed), control_rows, outer_node_id=outer_node)
