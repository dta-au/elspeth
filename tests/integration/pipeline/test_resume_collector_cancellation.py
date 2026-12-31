"""Collector cancellation retains adopted arrivals and durable member losses."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import insert, select, update

from elspeth.contracts import PipelineRow, RunStatus
from elspeth.contracts.errors import AuditIntegrityError, GracefulShutdownError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.core.checkpoint import RecoveryManager
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
    collector_group_failures_table,
    group_losses_table,
    runs_table,
    token_work_items_table,
)
from elspeth.engine.executors.collector import CollectorExecutor
from elspeth.engine.processor import RowProcessor
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.batch_stats import BatchStats
from elspeth.plugins.transforms.json_explode import JSONExplode
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.helpers.group_loss_facts import group_loss_facts
from tests.integration.pipeline.test_barrier_hold_payload import _COLLECTOR_ARM, build_pipeline, resume_pipeline, run_pipeline
from tests.integration.pipeline.test_resume_cancellation_backlog import _BacklogFault


def _resume_with_event(env: dict[str, Any], event: threading.Event) -> None:
    with env["db"].connection() as conn:
        run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
    recovery = RecoveryManager(env["db"], env["checkpoints"])
    check = recovery.can_resume(run_id, env["graph"])
    assert check.can_resume, check.reason
    env["orchestrator"].resume(
        resume_point=recovery.get_resume_point(run_id, env["graph"]),
        config=env["config"],
        graph=env["graph"],
        settings=env["settings"],
        payload_store=env["payload_store"],
        shutdown_event=event,
    )


def test_organic_loss_cancellation_preserves_ready_survivor_and_full_counter_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = _COLLECTOR_ARM.replace("policy: require_all", "policy: best_effort")
    docs = [{"id": 1, "items": [10, 11]}, {"id": 2, "items": [21, 20]}]
    original_transform = ValueTransform.process
    original_batch = BatchStats.process
    original_claim = TokenSchedulerRepository.claim_ready
    original_adopt = TokenSchedulerRepository.adopt_group_losses

    def execute(env: dict[str, Any], cancel: bool) -> dict[str, Any]:
        event = threading.Event()
        batches: list[list[int]] = []
        marks = 0

        def survivor_last(self: TokenSchedulerRepository, **kwargs: Any):
            # Control only the tie order of genuine READY children. Normal
            # loss replay and collector closing remain active throughout.
            with env["db"].engine.begin() as conn:
                ready = conn.execute(
                    select(token_work_items_table.c.work_item_id, token_work_items_table.c.row_payload_json).where(
                        token_work_items_table.c.status == "ready"
                    )
                ).all()
                for work_id, payload in ready:
                    if json.loads(payload)["row"]["data"].get("item") == 20:
                        conn.execute(
                            update(token_work_items_table)
                            .where(token_work_items_table.c.work_item_id == work_id)
                            .values(created_at=datetime.now(UTC) + timedelta(days=1))
                        )
            return original_claim(self, **kwargs)

        def fail_members(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
            if row["item"] in {11, 21}:
                return TransformResult.error({"reason": "deliberate_failure"}, retryable=False)
            return original_transform(self, row, ctx)

        def record(self: BatchStats, rows: list[PipelineRow], ctx: PluginContext) -> TransformResult:
            batches.append([row["item"] for row in rows])
            return original_batch(self, rows, ctx)

        def cancel_second_loss(self: TokenSchedulerRepository, **kwargs: Any):
            nonlocal marks
            result = original_adopt(self, **kwargs)
            marks += 1
            if cancel and marks == 2:
                event.set()
            return result

        with monkeypatch.context() as patcher:
            patcher.setattr(ValueTransform, "process", fail_members)
            patcher.setattr(BatchStats, "process", record)
            patcher.setattr(TokenSchedulerRepository, "claim_ready", survivor_last)
            patcher.setattr(TokenSchedulerRepository, "adopt_group_losses", cancel_second_loss)
            if cancel:
                catalog_sha, catalog_source = env["catalog"]
                with pytest.raises(GracefulShutdownError):
                    env["orchestrator"].run(
                        env["config"],
                        graph=env["graph"],
                        settings=env["settings"],
                        payload_store=env["payload_store"],
                        shutdown_event=event,
                        openrouter_catalog_sha256=catalog_sha,
                        openrouter_catalog_source=catalog_source,
                    )
                assert batches == [[10]]
                with env["db"].connection() as conn:
                    # Both losses are adopted, the surviving member has not run, and
                    # its group holds no blocked arrival: the group exists only in
                    # the loss ledger when the resume starts.
                    assert None not in conn.execute(select(group_losses_table.c.adopted_epoch)).scalars().all()
                    assert len(conn.execute(select(group_losses_table.c.adopted_epoch)).all()) == 2
                    statuses = conn.execute(
                        select(token_work_items_table.c.status, token_work_items_table.c.row_payload_json).where(
                            token_work_items_table.c.status.in_(["ready", "leased", "blocked", "pending_sink", "failed"])
                        )
                    ).all()
                    waiting = {json.loads(payload).get("row", {}).get("data", {}).get("item"): status for status, payload in statuses}
                    assert waiting.get(20) in {"ready", "failed"}
                    assert "blocked" not in waiting.values()
                    assert conn.execute(select(runs_table.c.status)).scalar_one() == "interrupted"
                result = resume_pipeline(env)
            else:
                result = run_pipeline(env)
        assert result.status is RunStatus.COMPLETED_WITH_FAILURES
        assert batches == [[10], [20]]
        assert marks == 2
        return result.to_dict()

    control_env = build_pipeline(tmp_path / "control", body, docs)
    control = execute(control_env, False)
    env = build_pipeline(tmp_path / "cancelled", body, docs)
    interrupted = execute(env, True)
    control.pop("run_id")
    interrupted.pop("run_id")
    assert interrupted == control
    with env["db"].connection() as resumed_conn, control_env["db"].connection() as control_conn:
        resumed_losses = group_loss_facts(resumed_conn)
        control_losses = group_loss_facts(control_conn)
    assert resumed_losses == control_losses


def test_collector_adoption_finishes_hold_without_starting_cancelled_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = build_pipeline(tmp_path, _COLLECTOR_ARM, [{"id": 1, "items": [1, 2, 3]}])
    original_intake = RowProcessor._run_barrier_intake_pass

    def hold_collector(self: RowProcessor, ctx: PluginContext):
        # The EOF aggregation must still release real expansion work. Delay
        # only collector intake so all three arrivals are pending in the DB.
        if self._collector_executor.buffered_member_count() == 0:
            with env["db"].connection() as conn:
                collector_rows = conn.execute(
                    select(token_work_items_table.c.work_item_id).where(token_work_items_table.c.collector_name == "stitch")
                ).all()
            if collector_rows:
                if len(collector_rows) == 3:
                    raise _BacklogFault("three real collector arrivals are pending")
                return [], []
        return original_intake(self, ctx)

    with monkeypatch.context() as fault_patch:
        fault_patch.setattr(RowProcessor, "_run_barrier_intake_pass", hold_collector)
        with pytest.raises(_BacklogFault):
            run_pipeline(env)
    event = threading.Event()
    original_adopt = TokenSchedulerRepository.adopt_blocked_barrier_item
    original_process = BatchStats.process
    calls: list[list[int]] = []
    adopted = 0

    def cancel_last_adoption(self: TokenSchedulerRepository, **kwargs: Any):
        nonlocal adopted
        outcome = original_adopt(self, **kwargs)
        adopted += 1
        if adopted == 3:
            event.set()
        return outcome

    def record(self: BatchStats, rows: list[PipelineRow], ctx: PluginContext) -> TransformResult:
        calls.append([row["item"] for row in rows])
        return original_process(self, rows, ctx)

    with monkeypatch.context() as cancel_patch:
        cancel_patch.setattr(TokenSchedulerRepository, "adopt_blocked_barrier_item", cancel_last_adoption)
        cancel_patch.setattr(BatchStats, "process", record)
        with pytest.raises(GracefulShutdownError):
            _resume_with_event(env, event)
    assert adopted == 3
    assert calls == []
    assert not env["output_path"].exists()
    with monkeypatch.context() as finish_patch:
        finish_patch.setattr(BatchStats, "process", record)
        result = resume_pipeline(env)
    assert result.status is RunStatus.COMPLETED
    assert calls == [[1, 2, 3]]
    assert len(env["output_path"].read_text().splitlines()) == 1


def test_adopted_loss_with_ready_survivor_settles_on_first_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A member's loss is adopted while the group's surviving member is still upstream; the run then fails
    on that survivor. The group exists only in the loss ledger, and the first resume must still settle it."""
    body = _COLLECTOR_ARM.replace("policy: require_all", "policy: best_effort")
    env = build_pipeline(tmp_path, body, [{"id": 1, "items": [10, 11]}, {"id": 2, "items": [21, 20]}])
    original_transform = ValueTransform.process
    original_process = BatchStats.process
    original_claim = TokenSchedulerRepository.claim_ready
    calls: list[list[int]] = []

    def survivor_last(self: TokenSchedulerRepository, **kwargs: Any):
        # Control only the tie order of genuine READY children so both real
        # losses precede the fault.
        with env["db"].engine.begin() as conn:
            ready = conn.execute(
                select(token_work_items_table.c.work_item_id, token_work_items_table.c.row_payload_json).where(
                    token_work_items_table.c.status == "ready"
                )
            ).all()
            for work_id, payload in ready:
                if json.loads(payload)["row"]["data"].get("item") == 20:
                    conn.execute(
                        update(token_work_items_table)
                        .where(token_work_items_table.c.work_item_id == work_id)
                        .values(created_at=datetime.now(UTC) + timedelta(days=1))
                    )
        return original_claim(self, **kwargs)

    def lose_or_fault(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        if row["item"] in {11, 21}:
            return TransformResult.error({"reason": "deliberate_failure"}, retryable=False)
        if row["item"] == 20:
            raise _BacklogFault("second group's surviving member is still upstream")
        return original_transform(self, row, ctx)

    def record(self: BatchStats, rows: list[PipelineRow], ctx: PluginContext) -> TransformResult:
        calls.append([row["item"] for row in rows])
        return original_process(self, rows, ctx)

    monkeypatch.setattr(BatchStats, "process", record)
    with monkeypatch.context() as fault_patch:
        fault_patch.setattr(ValueTransform, "process", lose_or_fault)
        fault_patch.setattr(TokenSchedulerRepository, "claim_ready", survivor_last)
        with pytest.raises(_BacklogFault):
            run_pipeline(env)
    with env["db"].connection() as conn:
        epochs = conn.execute(select(group_losses_table.c.adopted_epoch)).scalars().all()
        assert len(epochs) == 2
        assert None not in epochs
        blocked = conn.execute(select(token_work_items_table.c.work_item_id).where(token_work_items_table.c.status == "blocked")).all()
        assert blocked == []

    result = resume_pipeline(env)

    assert result.status is RunStatus.COMPLETED_WITH_FAILURES
    assert calls == [[10], [20]]
    assert len(env["output_path"].read_text().splitlines()) == 2


@pytest.mark.parametrize("policy", ["require_all", "best_effort"])
@pytest.mark.parametrize("member_result", ["error", "filtered"])
@pytest.mark.parametrize("boundary", ["member-result", "loss-adoption"])
def test_loss_only_public_resume_finishes_collector_verdict_without_active_scheduler_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: str, member_result: str, boundary: str
) -> None:
    event = threading.Event()
    calls: list[str] = []
    notifications: list[str] = []
    original_notify = CollectorExecutor.notify_member_lost

    def lose_member(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        if boundary == "member-result" and ctx.shutdown_event is event:
            event.set()
        if member_result == "filtered":
            return TransformResult.success_empty(success_reason={"action": "transformed"})
        return TransformResult.error({"reason": "deliberate_failure"}, retryable=False)

    def collector_must_not_run(self: BatchStats, rows: list[PipelineRow], ctx: PluginContext) -> TransformResult:
        calls.append(ctx.run_id)
        pytest.fail("a loss-only collector group must close without a plugin")

    def record_notification(self: CollectorExecutor, name: str, group_id: str, member_key: str, reason: str, ctx: PluginContext):
        notifications.append(ctx.run_id)
        return original_notify(self, name, group_id, member_key, reason, ctx)

    # Model a conforming filtering transform for the successful-drop control.
    # Both runs use the same declared plugin capabilities and real loss writer.
    monkeypatch.setattr(ValueTransform, "can_drop_rows", member_result == "filtered")
    monkeypatch.setattr(ValueTransform, "process", lose_member)
    monkeypatch.setattr(BatchStats, "process", collector_must_not_run)
    monkeypatch.setattr(CollectorExecutor, "notify_member_lost", record_notification)
    body = _COLLECTOR_ARM.replace("policy: require_all", f"policy: {policy}")
    control_env = build_pipeline(tmp_path / "control", body, [{"id": 1, "items": [1]}])
    control = run_pipeline(control_env)
    env = build_pipeline(tmp_path / "cancelled", body, [{"id": 1, "items": [1]}])
    if boundary == "loss-adoption":
        original_adopt = TokenSchedulerRepository.adopt_group_losses

        def cancel_adoption(self: TokenSchedulerRepository, **kwargs: Any):
            outcome = original_adopt(self, **kwargs)
            event.set()
            return outcome

        monkeypatch.setattr(TokenSchedulerRepository, "adopt_group_losses", cancel_adoption)
    catalog_sha256, catalog_source = env["catalog"]

    def run_once() -> Any:
        return env["orchestrator"].run(
            env["config"],
            graph=env["graph"],
            settings=env["settings"],
            payload_store=env["payload_store"],
            openrouter_catalog_sha256=catalog_sha256,
            openrouter_catalog_source=catalog_source,
            shutdown_event=event,
        )

    if boundary == "loss-adoption":
        # The stop lands after the loss is adopted. The verdict follows in the
        # same intake step, so nothing is left for the stop to prevent and the
        # run ends with its derived status.
        resumed = run_once()
        assert event.is_set()
        with env["db"].connection() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
    else:
        # The stop lands inside the last member's transform. The member's loss
        # is staged but not adopted, so the group's verdict is still owed.
        with pytest.raises(GracefulShutdownError):
            run_once()
        with env["db"].connection() as conn:
            run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
            assert conn.execute(select(runs_table.c.status)).scalar_one() == "interrupted"
            assert conn.execute(select(group_losses_table.c.adopted_epoch)).scalar_one() is None
            assert conn.execute(select(collector_group_failures_table.c.failure_reason)).scalars().all() == []
            assert (
                conn.execute(
                    select(token_work_items_table.c.work_item_id).where(
                        token_work_items_table.c.status.in_(["ready", "leased", "blocked", "pending_sink"])
                    )
                ).all()
                == []
            )
        resumed = resume_pipeline(env)
    expected = control.to_dict()
    actual = resumed.to_dict()
    expected.pop("run_id")
    actual.pop("run_id")
    assert actual == expected
    with env["db"].connection() as resumed_conn, control_env["db"].connection() as control_conn:
        resumed_losses = group_loss_facts(resumed_conn)
        control_losses = group_loss_facts(control_conn)
    assert resumed_losses == control_losses
    assert resumed.collector_groups_failed == int(policy == "require_all")
    assert calls == []
    assert notifications.count(run_id) == 1
    with env["db"].connection() as conn:
        assert conn.execute(select(group_losses_table.c.adopted_epoch).where(group_losses_table.c.adopted_epoch.is_(None))).all() == []
        assert conn.execute(select(collector_group_failures_table.c.failure_reason)).scalars().all() == (
            ["collector_missing_members"] if policy == "require_all" else []
        )


def test_stop_at_the_last_end_of_input_intake_leaves_an_empty_group_for_the_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The end-of-input flush emits a scope with no members. Its verdict is written by the pass's last
    intake; a stop arriving as that intake starts leaves the verdict owed, so the run is interrupted and
    the resume writes it.

    Multi-worker shape, simulated by withholding the in-claim close: with one worker the leader
    closes an empty group inside the opener's claim, so no real one-worker run leaves it for intake."""
    docs = [{"id": 1, "items": []}]

    def emit_empty(self: JSONExplode, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        return TransformResult.success_empty(success_reason={"action": "transformed"})

    # Model an opener that declares filter semantics for its zero-row result;
    # the shipped expanders route empty input as a row error instead.
    monkeypatch.setattr(JSONExplode, "passes_through_input", True)
    monkeypatch.setattr(JSONExplode, "can_drop_rows", True)
    monkeypatch.setattr(JSONExplode, "process", emit_empty)
    # A leader closes an empty group inside the opener's own claim. A group
    # minted by another worker has no such close, and is found by the leader's
    # intake instead; withholding the in-claim close gives the same durable state.
    original_pass = RowProcessor._run_barrier_intake_pass
    original_close = CollectorExecutor.notify_empty_group
    inside_intake: list[bool] = []
    intakes: list[str] = []
    closed_at: list[int] = []
    # The EOF flush starts another drain round before the final sweep.
    # Model the other worker's close becoming visible only at that sweep.
    defer_first_close = True

    def flagged_pass(self: RowProcessor, ctx: PluginContext):
        inside_intake.append(True)
        try:
            return original_pass(self, ctx)
        finally:
            inside_intake.pop()

    def close_from_intake_only(self: CollectorExecutor, collector_name: str, group_id: str, ctx: PluginContext):
        nonlocal defer_first_close
        if not inside_intake:
            return None
        if defer_first_close:
            defer_first_close = False
            return None
        closed_at.append(len(intakes))
        return original_close(self, collector_name, group_id, ctx)

    monkeypatch.setattr(RowProcessor, "_run_barrier_intake_pass", flagged_pass)
    monkeypatch.setattr(CollectorExecutor, "notify_empty_group", close_from_intake_only)
    original_intake = RowProcessor.run_barrier_intake

    def counted(self: RowProcessor, ctx: PluginContext):
        intakes.append("control")
        return original_intake(self, ctx)

    with monkeypatch.context() as count_patch:
        count_patch.setattr(RowProcessor, "run_barrier_intake", counted)
        control_env = build_pipeline(tmp_path / "control", _COLLECTOR_ARM, docs)
        control = run_pipeline(control_env)
    assert control.collector_groups_failed == 1
    last_intake = len(intakes)
    assert last_intake >= 2
    assert closed_at == [last_intake]
    defer_first_close = True

    env = build_pipeline(tmp_path / "cancelled", _COLLECTOR_ARM, docs)
    event = threading.Event()
    seen: list[str] = []

    def stop_at_the_last_intake(self: RowProcessor, ctx: PluginContext):
        seen.append("cancelled")
        if len(seen) == last_intake:
            assert not defer_first_close
            assert self.owed_barrier_work().pending_empty_groups == 1
            event.set()
        return original_intake(self, ctx)

    catalog_sha256, catalog_source = env["catalog"]
    raised: list[str] = []
    with monkeypatch.context() as stop_patch:
        stop_patch.setattr(RowProcessor, "run_barrier_intake", stop_at_the_last_intake)
        try:
            env["orchestrator"].run(
                env["config"],
                graph=env["graph"],
                settings=env["settings"],
                payload_store=env["payload_store"],
                openrouter_catalog_sha256=catalog_sha256,
                openrouter_catalog_source=catalog_source,
                shutdown_event=event,
            )
        except GracefulShutdownError:
            raised.append("interrupted")
    assert len(seen) == last_intake
    with env["db"].connection() as conn:
        status = conn.execute(select(runs_table.c.status)).scalar_one()
        verdicts = conn.execute(select(collector_group_failures_table.c.failure_reason)).scalars().all()
    # The stopped intake wrote no verdict, so the run must not have finished.
    assert verdicts == []
    assert (raised, status) == (["interrupted"], "interrupted")

    resumed = resume_pipeline(env)

    expected = control.to_dict()
    actual = resumed.to_dict()
    expected.pop("run_id")
    actual.pop("run_id")
    assert actual == expected
    with env["db"].connection() as resumed_conn, control_env["db"].connection() as control_conn:
        resumed_losses = group_loss_facts(resumed_conn)
        control_losses = group_loss_facts(control_conn)
    assert resumed_losses == control_losses
    with env["db"].connection() as conn:
        assert conn.execute(select(collector_group_failures_table.c.failure_reason)).scalars().all() == ["empty_expansion"]


def _group_verdicts(env: dict[str, Any]) -> list[str]:
    with env["db"].connection() as conn:
        return sorted(conn.execute(select(collector_group_failures_table.c.failure_reason)).scalars().all())


# require_all only: a best_effort group whose members are all lost closes with no
# durable verdict, so an unsettled group and a settled one read the same.
@pytest.mark.parametrize("cut", ["fault-before-the-last-member", "stop-between-two-loss-adoptions"])
def test_group_reopened_by_a_loss_settles_on_the_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str) -> None:
    """Every member of a group is lost, and the run is cut after the first loss is adopted. The resume
    reopens the group from the second loss alone, and must still see the first one and settle the group."""
    body = _COLLECTOR_ARM
    docs = [{"id": 1, "items": [11, 12]}]
    original_adopt = TokenSchedulerRepository.adopt_group_losses

    def lose_every_member(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        return TransformResult.error({"reason": "deliberate_failure"}, retryable=False)

    def collector_must_not_run(self: BatchStats, rows: list[PipelineRow], ctx: PluginContext) -> TransformResult:
        pytest.fail("a group with no surviving member must close without a plugin")

    monkeypatch.setattr(BatchStats, "process", collector_must_not_run)
    with monkeypatch.context() as control_patch:
        control_patch.setattr(ValueTransform, "process", lose_every_member)
        control_env = build_pipeline(tmp_path / "control", body, docs)
        control = run_pipeline(control_env).to_dict()
    control_verdicts = _group_verdicts(control_env)

    env = build_pipeline(tmp_path / "cut", body, docs)
    event = threading.Event()
    adoptions = 0
    members = 0

    def fault_on_the_second_member(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        nonlocal members
        members += 1
        if members == 2:
            raise _BacklogFault("fault before the last member is decided")
        return TransformResult.error({"reason": "deliberate_failure"}, retryable=False)

    def stop_after_the_first_adoption(self: TokenSchedulerRepository, **kwargs: Any):
        nonlocal adoptions
        result = original_adopt(self, **kwargs)
        adoptions += 1
        if adoptions == 1:
            event.set()
        return result

    catalog_sha256, catalog_source = env["catalog"]
    with monkeypatch.context() as cut_patch:
        if cut == "stop-between-two-loss-adoptions":
            cut_patch.setattr(ValueTransform, "process", lose_every_member)
            cut_patch.setattr(TokenSchedulerRepository, "adopt_group_losses", stop_after_the_first_adoption)
        else:
            cut_patch.setattr(ValueTransform, "process", fault_on_the_second_member)
        with pytest.raises(GracefulShutdownError if cut == "stop-between-two-loss-adoptions" else _BacklogFault):
            env["orchestrator"].run(
                env["config"],
                graph=env["graph"],
                settings=env["settings"],
                payload_store=env["payload_store"],
                openrouter_catalog_sha256=catalog_sha256,
                openrouter_catalog_source=catalog_source,
                shutdown_event=event,
            )
    with env["db"].connection() as conn:
        # Exactly one loss is adopted and no member is held at the collector:
        # the group's only trace is the loss ledger.
        epochs = conn.execute(select(group_losses_table.c.adopted_epoch)).scalars().all()
        assert len([epoch for epoch in epochs if epoch is not None]) == 1
        assert conn.execute(select(token_work_items_table.c.work_item_id).where(token_work_items_table.c.status == "blocked")).all() == []
    assert _group_verdicts(env) == []

    with monkeypatch.context() as resume_patch:
        resume_patch.setattr(ValueTransform, "process", lose_every_member)
        resumed = resume_pipeline(env).to_dict()

    control.pop("run_id")
    resumed.pop("run_id")
    assert _group_verdicts(env) == control_verdicts
    assert resumed == control
    with env["db"].connection() as resumed_conn, control_env["db"].connection() as control_conn:
        resumed_losses = group_loss_facts(resumed_conn)
        control_losses = group_loss_facts(control_conn)
    assert resumed_losses == control_losses
    with env["db"].connection() as conn:
        assert None not in conn.execute(select(group_losses_table.c.adopted_epoch)).scalars().all()


def _groups_awaiting_verdict(env: dict[str, Any]) -> list[bool]:
    """Whether each ledger group no closer has closed carries an adopted loss."""
    with env["db"].connection() as conn:
        run_id = conn.execute(select(runs_table.c.run_id)).scalar_one()
    awaiting = RecorderFactory(env["db"]).barrier_restore.collector_groups_awaiting_verdict(
        run_id=run_id,
        closers=env["graph"].get_group_bindings().collector_closers(),
    )
    return [group.has_adopted_loss for group in awaiting]


@pytest.mark.parametrize("policy", ["require_all", "best_effort"])
def test_loss_adopted_before_a_fault_still_gets_its_group_verdict_on_the_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: str
) -> None:
    """The only member's loss is adopted, and the run faults before the group is closed. The resume
    cannot rely on the loss being replayed: an adopted loss is not replayed again.

    A require_all group still owes its failure verdict. A best_effort group with its whole roster lost
    is closed by policy and writes nothing, so it must not count as owed.
    """
    docs = [{"id": 1, "items": [1]}]
    body = _COLLECTOR_ARM.replace("policy: require_all", f"policy: {policy}")
    verdicts = ["collector_missing_members"] if policy == "require_all" else []

    def lose_member(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        return TransformResult.error({"reason": "deliberate_failure"}, retryable=False)

    def fault_before_the_verdict(self: CollectorExecutor, name: str, group_id: str, member_key: str, reason: str, ctx: PluginContext):
        raise _BacklogFault("fault after the loss is adopted")

    monkeypatch.setattr(ValueTransform, "process", lose_member)
    control_env = build_pipeline(tmp_path / "control", body, docs)
    control = run_pipeline(control_env).to_dict()
    assert _group_verdicts(control_env) == verdicts
    assert _groups_awaiting_verdict(control_env) == []

    env = build_pipeline(tmp_path / "cut", body, docs)
    with monkeypatch.context() as fault_patch:
        fault_patch.setattr(CollectorExecutor, "notify_member_lost", fault_before_the_verdict)
        with pytest.raises(_BacklogFault):
            run_pipeline(env)
    with env["db"].connection() as conn:
        epochs = conn.execute(select(group_losses_table.c.adopted_epoch)).scalars().all()
        assert len(epochs) == 1
        assert None not in epochs
        # The member's own claim is the only work left; its loss is already adopted.
        assert conn.execute(
            select(token_work_items_table.c.status).where(
                token_work_items_table.c.status.in_(["ready", "leased", "blocked", "pending_sink", "failed"])
            )
        ).scalars().all() == ["failed"]
    assert _group_verdicts(env) == []
    assert _groups_awaiting_verdict(env) == ([True] if policy == "require_all" else [])

    resumed = resume_pipeline(env).to_dict()

    control.pop("run_id")
    resumed.pop("run_id")
    assert _group_verdicts(env) == verdicts
    assert _groups_awaiting_verdict(env) == []
    assert resumed == control
    with env["db"].connection() as resumed_conn, control_env["db"].connection() as control_conn:
        resumed_losses = group_loss_facts(resumed_conn)
        control_losses = group_loss_facts(control_conn)
    assert resumed_losses == control_losses


@pytest.mark.parametrize("policy", ["require_all", "best_effort"])
@pytest.mark.parametrize("damage", ["loss-names-no-recorded-group", "more-losses-than-members"])
def test_a_loss_that_contradicts_the_group_records_refuses_the_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: str, damage: str
) -> None:
    """The loss ledger and the group records are written by the engine alone. A loss whose group has
    no record, or a group with more lost members than members, cannot be answered as "nothing owed":
    the read that decides what a resume still owes must refuse it, and so must the resume."""
    docs = [{"id": 1, "items": [1]}]
    body = _COLLECTOR_ARM.replace("policy: require_all", f"policy: {policy}")

    def lose_member(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        return TransformResult.error({"reason": "deliberate_failure"}, retryable=False)

    def fault_before_the_verdict(self: CollectorExecutor, name: str, group_id: str, member_key: str, reason: str, ctx: PluginContext):
        raise _BacklogFault("fault after the loss is adopted")

    monkeypatch.setattr(ValueTransform, "process", lose_member)
    env = build_pipeline(tmp_path, body, docs)
    with monkeypatch.context() as fault_patch:
        fault_patch.setattr(CollectorExecutor, "notify_member_lost", fault_before_the_verdict)
        with pytest.raises(_BacklogFault):
            run_pipeline(env)
    with env["db"].engine.begin() as conn:
        loss = conn.execute(select(group_losses_table)).mappings().one()
        assert loss["adopted_epoch"] is not None
        planted = {"group_id": "no-such-group"} if damage == "loss-names-no-recorded-group" else {"member_key": "no-such-member"}
        conn.execute(insert(group_losses_table).values({**loss, "loss_id": "loss_planted", **planted}))

    with pytest.raises(AuditIntegrityError, match="group"):
        _groups_awaiting_verdict(env)
    with pytest.raises(AuditIntegrityError, match="group"):
        resume_pipeline(env)
    assert _group_verdicts(env) == []
    with env["db"].connection() as conn:
        assert conn.execute(select(runs_table.c.status)).scalar_one() == "failed"
