"""Lease completion refusal remains operational through the scheduler drain."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from elspeth.contracts import RowResult, TransformResult
from elspeth.contracts.config import RuntimeRetryConfig
from elspeth.contracts.enums import NodeStateStatus, RoutingMode, TerminalPath
from elspeth.contracts.errors import AuditIntegrityError, DeclaredOutputTypeViolation, PluginContractViolation, RunWorkerEvictedError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import GroupLossSpec, TokenWorkStatus
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.core.landscape.lease_deadlines import LeaseDeadlineExpiredError
from elspeth.engine.retry import RetryManager
from elspeth.engine.scheduler_drain import ProcessorMode
from elspeth.engine.work_items import WorkItem
from tests.fixtures.factories import make_context
from tests.fixtures.landscape import expire_lease, member_token_for
from tests.fixtures.plugins import PassTransform
from tests.unit.engine.test_scheduler_drain_characterization import (
    LEADER_OWNER,
    NODE_ID,
    _build,
    _coordination_signal,
    _ctx,
    _dropped_result,
    _durable_claim_image,
    _enqueue_ready,
    _row_status,
)


@pytest.fixture(params=[False, True], ids=["single-attempt", "retry"])
def retry(request: pytest.FixtureRequest) -> RetryManager | None:
    config = RuntimeRetryConfig(max_attempts=2, base_delay=0.01, max_delay=0.1, exponential_base=2.0, jitter=0.0)
    return RetryManager(config) if request.param else None


@pytest.mark.parametrize(
    ("signal", "plugin_outcome"),
    [
        ("deadline", "success"),
        ("deadline", "transport_error"),
        ("deadline", "contract_error"),
        ("deadline", "integrity_error"),
        ("eviction", "integrity_error"),
        ("membership", "integrity_error"),
        ("leadership", "integrity_error"),
        ("lease", "integrity_error"),
    ],
)
def test_post_transform_refusal_keeps_one_open_attempt_and_preserves_tier_1(
    signal: str, plugin_outcome: str, retry: RetryManager | None
) -> None:
    transform = PassTransform(on_error="discard")
    transform.node_id = NODE_ID
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, transform=transform, retry_manager=retry)
    try:
        work_id, token = _enqueue_ready(setup, spy, clock, sequence=0)
        ctx = make_context(run_id=setup.run_id, coordination_token=setup.coordination_token, landscape=setup.factory.plugin_audit_writer())
        transform.on_start(ctx)
        refusal = _coordination_signal(signal, work_item_id=work_id, run_id=setup.run_id)
        integrity = AuditIntegrityError("plugin audit evidence disagrees")
        cause = ValueError("malformed record")
        pass_row = transform.process

        def process(row: PipelineRow, ctx: PluginContext) -> TransformResult:
            clock.advance(61)
            if plugin_outcome == "integrity_error":
                raise integrity from cause
            if plugin_outcome == "transport_error":
                raise TimeoutError("provider timed out")
            if plugin_outcome == "contract_error":
                raise PluginContractViolation("bad output")
            return pass_row(row, ctx)

        with (
            patch.object(transform, "process", side_effect=process) as plugin,
            patch.object(setup.factory.scheduler, "heartbeat_lease", side_effect=refusal) as heartbeat,
            pytest.raises((type(refusal), AuditIntegrityError)) as caught,
        ):
            processor._drain_scheduler_claims(ctx=ctx, pending_items={}, recover_pending_sinks=False)
        assert caught.value is (integrity if plugin_outcome == "integrity_error" else refusal)
        if plugin_outcome == "integrity_error":
            assert integrity.__cause__ is cause
            assert integrity.__context__ is None
        plugin.assert_called_once()
        heartbeat.assert_called_once()
        assert [s.status for s in setup.query.get_node_states_for_token(token.token_id)] == [NodeStateStatus.OPEN]
        assert setup.data_flow.get_transform_errors_for_token(token.token_id) == []
        assert setup.data_flow.get_token_outcome(token.token_id) is None
        assert _row_status(setup, work_id) == (TokenWorkStatus.LEASED.value, LEADER_OWNER)
    finally:
        setup.db.close()


class _UnrenderableTimeout(TimeoutError):
    def __str__(self) -> str:
        raise RuntimeError("failed to format provider timeout")


class _UnrenderableViolation(PluginContractViolation):
    def __str__(self) -> str:
        raise RuntimeError("failed to format contract violation")


class _UnrenderableOutputType(DeclaredOutputTypeViolation):
    def __str__(self) -> str:
        raise RuntimeError("failed to format output declaration")


@pytest.mark.parametrize("failure_type", [TimeoutError, _UnrenderableTimeout, _UnrenderableViolation, _UnrenderableOutputType])
def test_plugin_failure_routes_after_eligible_attempts(failure_type: type[Exception], retry: RetryManager | None) -> None:
    transform = PassTransform(on_error="errors")
    transform.node_id = NODE_ID
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, transform=transform, retry_manager=retry)
    try:
        work_id, token = _enqueue_ready(setup, spy, clock, sequence=0)
        ctx = make_context(run_id=setup.run_id, coordination_token=setup.coordination_token, landscape=setup.factory.plugin_audit_writer())
        transform.on_start(ctx)
        if failure_type is _UnrenderableOutputType:
            error = _UnrenderableOutputType(
                transform=NODE_ID,
                field="rating",
                expected_type="int",
                actual_type="str",
                emitted_index=0,
                authorship="computed",
                declared_by="plugin",
            )
        else:
            error = failure_type("upstream timeout")
        with patch.object(transform, "process", side_effect=error) as plugin:
            results = processor._drain_scheduler_claims(ctx=ctx, pending_items={}, recover_pending_sinks=False)
        is_timeout = issubclass(failure_type, TimeoutError)
        attempts = 2 if is_timeout and retry is not None else 1
        assert plugin.call_count == attempts
        states = setup.query.get_node_states_for_token(token.token_id)
        assert [s.status for s in states] == [NodeStateStatus.FAILED] * attempts
        (divert,) = setup.query.get_all_routing_events_for_run(setup.run_id)
        assert divert.mode is RoutingMode.DIVERT
        assert divert.state_id == max(states, key=lambda s: s.attempt).state_id
        assert [(r.path, r.sink_name) for r in results] == [(TerminalPath.ON_ERROR_ROUTED, "errors")]
        assert _row_status(setup, work_id)[0] == TokenWorkStatus.PENDING_SINK.value
        (record,) = setup.data_flow.get_transform_errors_for_token(token.token_id)
        assert record.destination == "errors"
        assert record.error_details_json is not None
        details = json.loads(record.error_details_json)
        assert details["error"] == ("upstream timeout" if failure_type is TimeoutError else failure_type.__name__)
        if is_timeout:
            assert details["reason"] == ("retry_exhausted" if retry else "transient_error_no_retry")
        else:
            assert details["reason"] == "contract_violation"
        if isinstance(error, DeclaredOutputTypeViolation):
            assert (details["field"], details["expected"], details["actual"]) == ("rating", "int", "str")
            assert states[0].error_json is not None
            evidence = json.loads(states[0].error_json)["context"]
            assert evidence["message"] == "_UnrenderableOutputType"
            assert (evidence["field"], evidence["expected_type"], evidence["actual_type"]) == ("rating", "int", "str")
    finally:
        setup.db.close()


@pytest.mark.parametrize("signal", ["item", "worker", "item-at-error-write"])
def test_ownership_refusal_keeps_attempt_open_before_heartbeat_is_due(signal: str) -> None:
    transform = PassTransform(on_error="discard")
    transform.node_id = NODE_ID
    worker = "follower"
    processor, spy, setup, clock = _build(lease_owner=worker, transform=transform, mode=ProcessorMode.FOLLOWER)
    try:
        work_id, token = _enqueue_ready(setup, spy, clock, sequence=0)
        ctx = make_context(
            run_id=setup.run_id,
            member_token=member_token_for(setup.db.engine, run_id=setup.run_id, worker_id=worker),
            landscape=setup.factory.plugin_audit_writer(),
        )
        transform.on_start(ctx)
        eviction = RunWorkerEvictedError(run_id=setup.run_id, worker_id=worker)

        def plugin_call(row: PipelineRow, ctx: PluginContext) -> TransformResult:
            if signal == "worker":
                raise eviction
            # Recover the expired item while the member is still live and the
            # process clock still reports no elapsed heartbeat interval.
            expire_lease(setup.db.engine, work_id, seconds_ago=10)
            assert setup.factory.scheduler.recover_expired_leases(coordination_token=setup.coordination_token, stall_budget_seconds=1) == 1
            if signal == "item-at-error-write":
                return TransformResult.error(reason={"reason": "contract_violation"})
            ctx.allocate_call_index()
            pytest.fail("the old generation allocated a call index")

        with patch.object(transform, "process", side_effect=plugin_call) as plugin:
            if signal == "worker":
                with pytest.raises(RunWorkerEvictedError) as caught:
                    processor._drain_scheduler_claims(ctx=ctx, pending_items={}, recover_pending_sinks=False)
                assert caught.value is eviction
            else:
                assert processor._drain_scheduler_claims(ctx=ctx, pending_items={}, recover_pending_sinks=False) == []
        plugin.assert_called_once()
        assert spy.calls_for("heartbeat_lease") == []
        assert [s.status for s in setup.query.get_node_states_for_token(token.token_id)] == [NodeStateStatus.OPEN]
        assert setup.data_flow.get_token_outcome(token.token_id) is None
        assert setup.data_flow.get_transform_errors_for_token(token.token_id) == []
    finally:
        setup.db.close()


@pytest.mark.parametrize("boundary", ["during_plugin", "after_plugin", "after_plugin_failure"])
def test_deadline_refusal_abandons_without_retry_or_failure_disposition(boundary: str) -> None:
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, heartbeat_seconds=60)
    try:
        work_item_id, token = _enqueue_ready(setup, spy, clock, sequence=0)
        refusal = LeaseDeadlineExpiredError("item lease has insufficient completion reserve")
        claim_images: list[object] = []

        def process(**kwargs: object) -> tuple[RowResult, list[WorkItem]]:
            processor._pending_group_losses.append(
                GroupLossSpec(
                    closer_name="merge",
                    group_id="fg-merge",
                    member_key="left",
                    token_id=token.token_id,
                    reason="staged before completion refusal",
                )
            )
            claim_images.append(_durable_claim_image(setup, work_item_id))
            clock.advance(61)
            if boundary == "during_plugin":
                processor._heartbeat_active_claim()
            if boundary == "after_plugin_failure":
                raise ValueError("plugin failure before heartbeat refusal")
            return _dropped_result(token), []

        spy.calls.clear()
        with (
            patch.object(processor, "_process_single_token", new=process),
            patch.object(setup.factory.scheduler, "heartbeat_lease", side_effect=refusal),
            pytest.raises(LeaseDeadlineExpiredError) as caught,
        ):
            processor._drain_scheduler_claims(ctx=_ctx(setup), pending_items={}, recover_pending_sinks=False)
        assert caught.value is refusal
        assert len(spy.calls_for("heartbeat_lease")) == 1
        assert processor._pending_group_losses == []
        assert len(claim_images) == 1
        assert _durable_claim_image(setup, work_item_id) == claim_images[0]
        assert _row_status(setup, work_item_id) == (TokenWorkStatus.LEASED.value, LEADER_OWNER)
        for verb in ("mark_failed", "mark_terminal", "mark_pending_sink", "mark_blocked"):
            assert spy.calls_for(verb) == []
        # Active bookkeeping is cleared even though the claim remains durable.
        clock.advance(61)
        processor._heartbeat_active_claim()
        assert len(spy.calls_for("heartbeat_lease")) == 1
    finally:
        setup.db.close()


def test_plugin_timeout_keeps_ordinary_failure_disposition() -> None:
    processor, spy, setup, clock = _build(lease_owner=LEADER_OWNER, heartbeat_seconds=60)
    try:
        work_item_id, _ = _enqueue_ready(setup, spy, clock, sequence=0)
        plugin_timeout = TimeoutError("plugin request timed out")
        spy.calls.clear()
        with (
            patch.object(processor, "_process_single_token", side_effect=plugin_timeout),
            pytest.raises(TimeoutError) as caught,
        ):
            processor._drain_scheduler_claims(ctx=_ctx(setup), pending_items={}, recover_pending_sinks=False)
        assert caught.value is plugin_timeout
        assert len(spy.calls_for("mark_failed")) == 1
        assert _row_status(setup, work_item_id)[0] == TokenWorkStatus.FAILED.value
    finally:
        setup.db.close()
