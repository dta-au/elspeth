"""Tests for LandscapeExporter — compliance-grade audit trail export.

Tests cover:
- Constructor (signing key optional)
- _sign_record (HMAC computation, missing key error)
- export_run (unsigned records, signed with manifest, unknown run ValueError)
- export_run_grouped (groups by record_type)
- _iter_records (record yield order, field mapping for all record types,
  NodeState discriminated union handling)
"""

from __future__ import annotations

import inspect
from collections import defaultdict as collections_defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar, cast
from unittest.mock import patch

import pytest

from elspeth.contracts.audit import (
    Artifact,
    Batch,
    BatchMember,
    Call,
    CallVerification,
    Edge,
    Node,
    NodeStateCompleted,
    NodeStateFailed,
    NodeStateOpen,
    NodeStatePending,
    Operation,
    RoutingEvent,
    Row,
    Run,
    SecretResolution,
    Token,
    TokenOutcome,
    TokenParent,
    TransformErrorRecord,
    ValidationErrorRecord,
)
from elspeth.contracts.call_data import LLMCallError
from elspeth.contracts.enums import (
    BatchStatus,
    CallEffect,
    CallStatus,
    CallType,
    Determinism,
    NodeStateStatus,
    NodeType,
    ReproducibilityGrade,
    RoutingMode,
    RunMode,
    RunStatus,
    TerminalOutcome,
    TerminalPath,
    TriggerType,
)
from elspeth.contracts.errors import AuditIntegrityError, LimiterWaitExceeded
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.plugin_policy_audit import WebPluginPolicyEvidence
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY, RateLimitPolicy, ServiceRateLimitPolicy
from elspeth.contracts.scheduler import SchedulerEvent, SchedulerEventType, TokenWorkStatus
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.exporter import LandscapeExporter, RecorderFactoryExportReadModel
from tests.fixtures.landscape import recorded_error_ordinals, recorded_read_ordinal

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_DT = datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC)
_DT2 = datetime(2026, 1, 15, 13, 0, 0, tzinfo=UTC)

_RUN = Run(
    run_id="run-1",
    started_at=_DT,
    config_hash="cfg-hash",
    settings_json='{"key": "value"}',
    rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
    canonical_version="v1",
    status=RunStatus.COMPLETED,
    completed_at=_DT2,
    reproducibility_grade=ReproducibilityGrade.FULL_REPRODUCIBLE,
)

_NODE = Node(
    node_id="node-1",
    run_id="run-1",
    plugin_name="csv",
    node_type=NodeType.SOURCE,
    plugin_version="1.0",
    determinism=Determinism.DETERMINISTIC,
    config_hash="node-cfg-hash",
    config_json='{"path": "data.csv"}',
    registered_at=_DT,
    sequence_in_pipeline=0,
    schema_mode="observed",
    schema_fields=[{"name": "id", "type": "int"}],
)

_EDGE = Edge(
    edge_id="edge-1",
    run_id="run-1",
    from_node_id="node-1",
    to_node_id="node-2",
    label="continue",
    default_mode=RoutingMode.MOVE,
    created_at=_DT,
)

_ROW = Row(
    row_id="row-1",
    run_id="run-1",
    source_node_id="node-1",
    row_index=0,
    source_row_index=0,
    ingest_sequence=0,
    source_read_ordinal=recorded_read_ordinal(),
    source_data_hash="data-hash",
    created_at=_DT,
)

_TOKEN = Token(
    token_id="tok-1",
    row_id="row-1",
    created_at=_DT,
    run_id="run-1",
    join_group_id=None,
    step_in_pipeline=0,
)

_SCHEDULER_EVENT = SchedulerEvent(
    seq=1,
    event_id="sched-evt-1",
    run_id="run-1",
    token_id="tok-1",
    work_item_id="work-1",
    node_id="node-2",
    event_type=SchedulerEventType.CLAIM_READY,
    from_status=TokenWorkStatus.READY,
    to_status=TokenWorkStatus.LEASED,
    from_lease_owner=None,
    to_lease_owner="worker-a",
    from_lease_expires_at=None,
    to_lease_expires_at=_DT2,
    from_attempt=1,
    to_attempt=1,
    recorded_at=_DT,
    caller_owner="worker-a",
    context_json="{}",
)

_TOKEN_PARENT = TokenParent(
    token_id="tok-1",
    parent_token_id="tok-0",
    ordinal=0,
)

_SECRET = SecretResolution(
    resolution_id="sec-1",
    occurrence_id="occ-1",
    occurrence_kind="run",
    run_id="run-1",
    timestamp=1705320000.0,
    settled_at=1705320000.15,
    env_var_name="API_KEY",
    source="keyvault",
    outcome="success",
    failure_class=None,
    fingerprint="a" * 64,
    vault_url="https://vault.example.com",
    secret_name="api-key",
    resolution_latency_ms=150.0,
    principal_id="user-17",
)

_OPERATION = Operation(
    operation_id="op-1",
    run_id="run-1",
    node_id="node-1",
    operation_type="source_load",
    occurrence_index=0,
    started_at=_DT,
    status="completed",
    completed_at=_DT2,
    input_data_ref=None,
    input_data_hash=None,
    output_data_ref="out-ref",
    output_data_hash="abc123def456",
    error_message=None,
    duration_ms=1234.5,
)

_OP_CALL = Call(
    effect_class=CallEffect.READS,
    settled_at=_DT,
    call_id="call-op-1",
    call_index=0,
    call_type=CallType.HTTP,
    status=CallStatus.SUCCESS,
    request_hash="req-hash",
    created_at=_DT,
    state_id=None,
    operation_id="op-1",
    request_ref="req-ref",
    response_hash="resp-hash",
    response_ref="resp-ref",
    error_json=None,
    latency_ms=50.0,
)

_STATE_CALL = Call(
    effect_class=CallEffect.PAID,
    settled_at=_DT,
    call_id="call-st-1",
    call_index=0,
    call_type=CallType.LLM,
    status=CallStatus.SUCCESS,
    request_hash="req-hash-2",
    created_at=_DT,
    state_id="state-completed",
    operation_id=None,
    request_ref="req-ref-2",
    response_hash="resp-hash-2",
    response_ref="resp-ref-2",
    error_json=None,
    latency_ms=200.0,
)

_NODE_STATE_OPEN = NodeStateOpen(
    state_id="state-open",
    token_id="tok-1",
    node_id="node-2",
    step_index=1,
    attempt=1,
    claim_first_attempt=0,
    status=NodeStateStatus.OPEN,
    input_hash="in-hash",
    started_at=_DT,
    context_before_json='{"prompt": "test"}',
)

_NODE_STATE_PENDING = NodeStatePending(
    state_id="state-pending",
    token_id="tok-1",
    node_id="node-2",
    step_index=1,
    attempt=1,
    claim_first_attempt=0,
    status=NodeStateStatus.PENDING,
    input_hash="in-hash",
    started_at=_DT,
    completed_at=_DT2,
    duration_ms=500.0,
    context_before_json='{"prompt": "test"}',
    context_after_json='{"status": "pending"}',
)

_NODE_STATE_COMPLETED = NodeStateCompleted(
    state_id="state-completed",
    token_id="tok-1",
    node_id="node-2",
    step_index=1,
    attempt=1,
    claim_first_attempt=0,
    status=NodeStateStatus.COMPLETED,
    input_hash="in-hash",
    started_at=_DT,
    output_hash="out-hash",
    completed_at=_DT2,
    duration_ms=500.0,
    context_before_json='{"prompt": "test"}',
    context_after_json='{"result": "ok"}',
    success_reason_json='{"action": "classified"}',
)

_NODE_STATE_FAILED = NodeStateFailed(
    state_id="state-failed",
    token_id="tok-1",
    node_id="node-2",
    step_index=1,
    attempt=1,
    claim_first_attempt=0,
    status=NodeStateStatus.FAILED,
    input_hash="in-hash",
    started_at=_DT,
    completed_at=_DT2,
    duration_ms=100.0,
    error_json='{"error": "timeout"}',
    output_hash=None,
    context_before_json='{"prompt": "test"}',
    context_after_json=None,
)


@dataclass(frozen=True, slots=True)
class _UnknownNodeStateVariant:
    state_id: str
    token_id: str
    node_id: str
    step_index: int
    attempt: int
    status: NodeStateStatus
    input_hash: str
    output_hash: str | None
    duration_ms: float
    started_at: datetime
    completed_at: datetime
    context_before_json: str
    context_after_json: str | None
    error_json: str


_UNKNOWN_NODE_STATE_VARIANT = _UnknownNodeStateVariant(
    state_id="state-unknown",
    token_id="tok-1",
    node_id="node-2",
    step_index=1,
    attempt=1,
    status=NodeStateStatus.FAILED,
    input_hash="in-hash",
    output_hash=None,
    duration_ms=100.0,
    started_at=_DT,
    completed_at=_DT2,
    context_before_json='{"prompt": "test"}',
    context_after_json=None,
    error_json='{"error": "timeout"}',
)

_ROUTING_EVENT = RoutingEvent(
    event_id="evt-1",
    state_id="state-completed",
    edge_id="edge-1",
    routing_group_id="rg-1",
    ordinal=0,
    mode=RoutingMode.MOVE,
    created_at=_DT,
    reason_hash="reason-hash",
    reason_ref="reason-ref",
)

_BATCH = Batch(
    batch_id="batch-1",
    run_id="run-1",
    aggregation_node_id="node-3",
    attempt=1,
    status=BatchStatus.COMPLETED,
    created_at=_DT,
    completed_at=_DT2,
    trigger_type=TriggerType.COUNT,
    trigger_reason="count >= 10",
)

_BATCH_MEMBER = BatchMember(
    batch_id="batch-1",
    run_id="run-1",
    token_id="tok-1",
    ordinal=0,
)

_TOKEN_OUTCOME = TokenOutcome(
    outcome_id="outcome-1",
    run_id="run-1",
    token_id="tok-1",
    outcome=TerminalOutcome.SUCCESS,
    path=TerminalPath.DEFAULT_FLOW,
    completed=True,
    recorded_at=_DT2,
    sink_name="output",
)

_ARTIFACT = Artifact(
    artifact_id="art-1",
    run_id="run-1",
    produced_by_state_id="state-completed",
    sink_node_id="node-4",
    artifact_type="csv",
    path_or_uri="/output/result.csv",
    content_hash="content-hash",
    size_bytes=1024,
    created_at=_DT,
    publication_evidence_kind="legacy_returned",
)

_EFFECT_ARTIFACT = Artifact(
    artifact_id="art-effect",
    run_id="run-1",
    produced_by_state_id=None,
    sink_effect_id="effect-1",
    sink_node_id="node-4",
    artifact_type="csv",
    path_or_uri="/output/effect.csv",
    content_hash="effect-content-hash",
    size_bytes=0,
    created_at=_DT2,
    publication_performed=False,
    publication_evidence_kind="virtual",
)

_VALIDATION_ERROR = ValidationErrorRecord(
    source_error_ordinal=recorded_error_ordinals()[0],
    error_id="verr-1",
    run_id="run-1",
    node_id="node-1",
    row_id="row-1",
    row_hash="validation-row-hash",
    row_data_json='{"amount": "oops"}',
    error="Missing required field amount",
    schema_mode="fixed",
    destination="quarantine",
    created_at=_DT,
    violation_type="missing_field",
    original_field_name="Amount USD",
    normalized_field_name="amount_usd",
    expected_type="int",
    actual_type="missing",
)

_TRANSFORM_ERROR = TransformErrorRecord(
    error_id="terr-1",
    run_id="run-1",
    token_id="tok-1",
    transform_id="node-2",
    row_hash="transform-row-hash",
    row_data_json='{"amount": "oops"}',
    error_details_json='{"reason": "test_error", "message": "boom"}',
    destination="discard",
    created_at=_DT2,
)


_DEFAULT_RUN = object()


def _fake_landscape_db() -> LandscapeDB:
    return cast(LandscapeDB, object())


@dataclass(slots=True)
class _RunLifecycleRecorder:
    run: Run | None
    run_attribution: tuple[str, str] | None
    secret_resolutions: list[Any]
    web_plugin_policy_evidence: WebPluginPolicyEvidence | None

    def get_run(self, run_id: str) -> Run | None:
        return self.run

    def get_run_attribution(self, run_id: str) -> tuple[str, str] | None:
        return self.run_attribution

    def get_secret_resolutions_for_run(self, run_id: str) -> list[Any]:
        return self.secret_resolutions

    def get_web_plugin_policy_evidence(self, run_id: str) -> WebPluginPolicyEvidence | None:
        return self.web_plugin_policy_evidence


@dataclass(slots=True)
class _DataFlowRecorder:
    nodes: list[Any]
    edges: list[Any]
    validation_errors: list[Any]
    transform_errors: list[Any]

    def get_nodes(self, run_id: str) -> list[Any]:
        return self.nodes

    def get_edges(self, run_id: str) -> list[Any]:
        return self.edges

    def get_validation_errors_for_run(self, run_id: str) -> list[Any]:
        return self.validation_errors

    def get_transform_errors_for_run(self, run_id: str) -> list[Any]:
        return self.transform_errors


@dataclass(slots=True)
class _ExecutionRecorder:
    operations: list[Any]
    operation_calls: list[Any]
    batches: list[Any]
    batch_members: list[Any]
    artifacts: list[Any]

    def get_operations_for_run(self, run_id: str) -> list[Any]:
        return self.operations

    def get_all_operation_calls_for_run(self, run_id: str) -> list[Any]:
        return self.operation_calls

    def iter_verification_decisions_for_run(self, run_id: str, *, batch_size: int) -> Iterator[CallVerification]:
        return iter(())

    def get_batches(self, run_id: str) -> list[Any]:
        return self.batches

    def get_all_batch_members_for_run(self, run_id: str) -> list[Any]:
        return self.batch_members

    def get_artifacts(self, run_id: str) -> list[Any]:
        return self.artifacts


@dataclass(slots=True)
class _QueryRecorder:
    """Fake for the chunked export read surface (elspeth-3ae79a4775).

    Mirrors the real QueryRepository contract the exporter relies on:
    set-scoped getters return only records belonging to the requested
    parent ids, preserving list order (the fixtures are pre-ordered).
    """

    rows: list[Any]
    tokens: list[Any]
    token_parents: list[Any]
    token_outcomes: list[Any]
    scheduler_events: list[Any]
    node_states: list[Any]
    routing_events: list[Any]
    state_calls: list[Any]
    lineage_paths: dict[str, tuple[Any, ...]] = field(default_factory=dict)
    group_records: list[Any] = field(default_factory=list)
    group_losses: list[Any] = field(default_factory=list)
    collector_group_failures: list[Any] = field(default_factory=list)

    def iter_rows_for_run(self, run_id: str, *, batch_size: int) -> Iterator[list[Any]]:
        for offset in range(0, len(self.rows), batch_size):
            yield self.rows[offset : offset + batch_size]

    def get_tokens_for_rows(self, run_id: str, row_ids: Sequence[str]) -> list[Any]:
        wanted = set(row_ids)
        return [token for token in self.tokens if token.row_id in wanted]

    def get_lineage_paths_for_tokens(self, run_id: str, token_ids: Sequence[str]) -> dict[str, tuple[Any, ...]]:
        return {token_id: self.lineage_paths.get(token_id, ()) for token_id in token_ids}

    def get_group_records_for_run(self, run_id: str) -> list[Any]:
        return self.group_records

    def get_group_losses_for_run(self, run_id: str) -> list[Any]:
        return self.group_losses

    def get_collector_group_failures_for_run(self, run_id: str) -> list[Any]:
        return self.collector_group_failures

    def get_token_parents_for_tokens(self, token_ids: Sequence[str]) -> list[Any]:
        wanted = set(token_ids)
        return [parent for parent in self.token_parents if parent.token_id in wanted]

    def get_token_outcomes_for_tokens(self, run_id: str, token_ids: Sequence[str]) -> list[Any]:
        wanted = set(token_ids)
        return [outcome for outcome in self.token_outcomes if outcome.token_id in wanted]

    def get_scheduler_events_for_tokens(self, run_id: str, token_ids: Sequence[str]) -> list[Any]:
        wanted = set(token_ids)
        return [event for event in self.scheduler_events if event.token_id in wanted]

    def get_node_states_for_tokens(self, run_id: str, token_ids: Sequence[str]) -> list[Any]:
        wanted = set(token_ids)
        return [state for state in self.node_states if state.token_id in wanted]

    def get_routing_events_for_states(self, state_ids: Sequence[str]) -> list[Any]:
        wanted = set(state_ids)
        return [event for event in self.routing_events if event.state_id in wanted]

    def get_calls_for_states(self, state_ids: Sequence[str]) -> list[Any]:
        wanted = set(state_ids)
        return [call for call in self.state_calls if call.state_id in wanted]


@dataclass(slots=True)
class _ExportReadModelRecorder:
    _run_lifecycle: _RunLifecycleRecorder
    _data_flow: _DataFlowRecorder
    _execution: _ExecutionRecorder
    _query: _QueryRecorder

    def get_run(self, run_id: str) -> Run | None:
        return self._run_lifecycle.get_run(run_id)

    def get_run_attribution(self, run_id: str) -> tuple[str, str] | None:
        return self._run_lifecycle.get_run_attribution(run_id)

    def get_web_plugin_policy_evidence(self, run_id: str) -> WebPluginPolicyEvidence | None:
        return self._run_lifecycle.get_web_plugin_policy_evidence(run_id)

    def get_secret_resolutions_for_run(self, run_id: str) -> list[Any]:
        return self._run_lifecycle.get_secret_resolutions_for_run(run_id)

    def get_nodes(self, run_id: str) -> list[Any]:
        return self._data_flow.get_nodes(run_id)

    def get_edges(self, run_id: str) -> list[Any]:
        return self._data_flow.get_edges(run_id)

    def get_validation_errors_for_run(self, run_id: str) -> list[Any]:
        return self._data_flow.get_validation_errors_for_run(run_id)

    def get_transform_errors_for_run(self, run_id: str) -> list[Any]:
        return self._data_flow.get_transform_errors_for_run(run_id)

    def get_operations_for_run(self, run_id: str) -> list[Any]:
        return self._execution.get_operations_for_run(run_id)

    def get_all_operation_calls_for_run(self, run_id: str) -> list[Any]:
        return self._execution.get_all_operation_calls_for_run(run_id)

    def iter_verification_decisions_for_run(self, run_id: str, *, batch_size: int) -> Iterator[CallVerification]:
        return self._execution.iter_verification_decisions_for_run(run_id, batch_size=batch_size)

    def get_batches(self, run_id: str) -> list[Any]:
        return self._execution.get_batches(run_id)

    def get_all_batch_members_for_run(self, run_id: str) -> list[Any]:
        return self._execution.get_all_batch_members_for_run(run_id)

    def get_artifacts(self, run_id: str) -> list[Any]:
        return self._execution.get_artifacts(run_id)

    def get_sink_effect_streams_for_run(self, run_id: str) -> list[Any]:
        return []

    def get_sink_effects_for_run(self, run_id: str) -> list[Any]:
        return []

    def get_sink_effect_members_for_run(self, run_id: str) -> list[Any]:
        return []

    def get_sink_effect_attempts_for_run(self, run_id: str) -> list[Any]:
        return []

    def iter_rows_for_run(self, run_id: str, *, batch_size: int) -> Iterator[list[Any]]:
        return self._query.iter_rows_for_run(run_id, batch_size=batch_size)

    def get_tokens_for_rows(self, run_id: str, row_ids: Sequence[str]) -> list[Any]:
        return self._query.get_tokens_for_rows(run_id, row_ids)

    def get_lineage_paths_for_tokens(self, run_id: str, token_ids: Sequence[str]) -> dict[str, tuple[Any, ...]]:
        return self._query.get_lineage_paths_for_tokens(run_id, token_ids)

    def get_group_records_for_run(self, run_id: str) -> list[Any]:
        return self._query.get_group_records_for_run(run_id)

    def get_group_losses_for_run(self, run_id: str) -> list[Any]:
        return self._query.get_group_losses_for_run(run_id)

    def get_collector_group_failures_for_run(self, run_id: str) -> list[Any]:
        return self._query.get_collector_group_failures_for_run(run_id)

    def get_token_parents_for_tokens(self, token_ids: Sequence[str]) -> list[Any]:
        return self._query.get_token_parents_for_tokens(token_ids)

    def get_token_outcomes_for_tokens(self, run_id: str, token_ids: Sequence[str]) -> list[Any]:
        return self._query.get_token_outcomes_for_tokens(run_id, token_ids)

    def get_scheduler_events_for_tokens(self, run_id: str, token_ids: Sequence[str]) -> list[Any]:
        return self._query.get_scheduler_events_for_tokens(run_id, token_ids)

    def get_node_states_for_tokens(self, run_id: str, token_ids: Sequence[str]) -> list[Any]:
        return self._query.get_node_states_for_tokens(run_id, token_ids)

    def get_routing_events_for_states(self, state_ids: Sequence[str]) -> list[Any]:
        return self._query.get_routing_events_for_states(state_ids)

    def get_calls_for_states(self, state_ids: Sequence[str]) -> list[Any]:
        return self._query.get_calls_for_states(state_ids)


def _make_exporter(
    *,
    signing_key: bytes | None = None,
    run: Run | None | object = _DEFAULT_RUN,
    run_attribution: tuple[str, str] | None = None,
    secret_resolutions: list[Any] | None = None,
    web_plugin_policy_evidence: WebPluginPolicyEvidence | None = None,
    nodes: list[Any] | None = None,
    edges: list[Any] | None = None,
    validation_errors: list[Any] | None = None,
    transform_errors: list[Any] | None = None,
    operations: list[Any] | None = None,
    operation_calls: list[Any] | None = None,
    rows: list[Any] | None = None,
    tokens: list[Any] | None = None,
    token_parents: list[Any] | None = None,
    token_outcomes: list[Any] | None = None,
    scheduler_events: list[Any] | None = None,
    node_states: list[Any] | None = None,
    routing_events: list[Any] | None = None,
    state_calls: list[Any] | None = None,
    batches: list[Any] | None = None,
    batch_members: list[Any] | None = None,
    artifacts: list[Any] | None = None,
    include_raw_error_rows: bool = False,
    row_batch_size: int = 500,
) -> LandscapeExporter:
    """Create an exporter with in-memory recorder fakes."""
    return LandscapeExporter(
        _fake_landscape_db(),
        exporter_version="landscape-exporter-auth-v2",
        compartment_id="test-compartment",
        signing_key=signing_key,
        signer_key_id="test-signer-v1" if signing_key is not None else None,
        include_raw_error_rows=include_raw_error_rows,
        row_batch_size=row_batch_size,
        read_model=_make_export_read_model(
            run=run,
            run_attribution=run_attribution,
            secret_resolutions=secret_resolutions,
            web_plugin_policy_evidence=web_plugin_policy_evidence,
            nodes=nodes,
            edges=edges,
            validation_errors=validation_errors,
            transform_errors=transform_errors,
            operations=operations,
            operation_calls=operation_calls,
            rows=rows,
            tokens=tokens,
            token_parents=token_parents,
            token_outcomes=token_outcomes,
            scheduler_events=scheduler_events,
            node_states=node_states,
            routing_events=routing_events,
            state_calls=state_calls,
            batches=batches,
            batch_members=batch_members,
            artifacts=artifacts,
        ),
    )


class _IncompleteSinkEffectReadModel:
    def get_sink_effect_streams_for_run(self, run_id: str) -> list[Any]:
        return []

    def get_sink_effects_for_run(self, run_id: str) -> list[Any]:
        return []

    def get_sink_effect_members_for_run(self, run_id: str) -> list[Any]:
        return []


def test_sink_effect_export_requires_the_complete_read_model_contract() -> None:
    exporter = _make_exporter()
    exporter._read_model = cast(Any, _IncompleteSinkEffectReadModel())

    with pytest.raises(AttributeError, match="get_sink_effect_attempts_for_run"):
        list(exporter._iter_sink_effect_records("run-1"))


def _make_export_read_model(
    *,
    run: Run | None | object = _DEFAULT_RUN,
    run_attribution: tuple[str, str] | None = None,
    secret_resolutions: list[Any] | None = None,
    web_plugin_policy_evidence: WebPluginPolicyEvidence | None = None,
    nodes: list[Any] | None = None,
    edges: list[Any] | None = None,
    validation_errors: list[Any] | None = None,
    transform_errors: list[Any] | None = None,
    operations: list[Any] | None = None,
    operation_calls: list[Any] | None = None,
    rows: list[Any] | None = None,
    tokens: list[Any] | None = None,
    token_parents: list[Any] | None = None,
    token_outcomes: list[Any] | None = None,
    scheduler_events: list[Any] | None = None,
    node_states: list[Any] | None = None,
    routing_events: list[Any] | None = None,
    state_calls: list[Any] | None = None,
    batches: list[Any] | None = None,
    batch_members: list[Any] | None = None,
    artifacts: list[Any] | None = None,
) -> _ExportReadModelRecorder:
    resolved_run = _RUN if run is _DEFAULT_RUN else cast(Run | None, run)
    return _ExportReadModelRecorder(
        _run_lifecycle=_RunLifecycleRecorder(
            run=resolved_run,
            run_attribution=run_attribution,
            secret_resolutions=secret_resolutions or [],
            web_plugin_policy_evidence=web_plugin_policy_evidence,
        ),
        _data_flow=_DataFlowRecorder(
            nodes=nodes or [],
            edges=edges or [],
            validation_errors=validation_errors or [],
            transform_errors=transform_errors or [],
        ),
        _execution=_ExecutionRecorder(
            operations=operations or [],
            operation_calls=operation_calls or [],
            batches=batches or [],
            batch_members=batch_members or [],
            artifacts=artifacts or [],
        ),
        _query=_QueryRecorder(
            rows=rows or [],
            tokens=tokens or [],
            token_parents=token_parents or [],
            token_outcomes=token_outcomes or [],
            scheduler_events=scheduler_events or [],
            node_states=node_states or [],
            routing_events=routing_events or [],
            state_calls=state_calls or [],
        ),
    )


# ===========================================================================
# Constructor
# ===========================================================================


class TestConstructor:
    """Tests for exporter initialization."""

    def test_creates_factory_from_db(self) -> None:
        db = _fake_landscape_db()
        factory = object()
        with patch("elspeth.core.landscape.exporter.RecorderFactory", autospec=True, return_value=factory) as recorder_factory:
            exporter = LandscapeExporter(db, compartment_id="test-compartment")
        assert exporter._db is db
        assert isinstance(exporter._read_model, RecorderFactoryExportReadModel)
        recorder_factory.assert_called_once_with(db)
        assert exporter._signing_key is None

    def test_accepts_signing_key(self) -> None:
        db = _fake_landscape_db()
        factory = object()
        key = b"secret-key"
        with patch("elspeth.core.landscape.exporter.RecorderFactory", autospec=True, return_value=factory):
            exporter = LandscapeExporter(db, signing_key=key, compartment_id="test-compartment")
        assert isinstance(exporter._read_model, RecorderFactoryExportReadModel)
        assert exporter._signing_key == key

    def test_accepts_export_read_model_without_constructing_recorder_factory(self) -> None:
        db = _fake_landscape_db()
        read_model = _make_export_read_model()

        with patch("elspeth.core.landscape.exporter.RecorderFactory", autospec=True) as recorder_factory:
            exporter = LandscapeExporter(db, read_model=read_model, compartment_id="test-compartment")

        recorder_factory.assert_not_called()
        assert not hasattr(read_model, "run_lifecycle")
        assert not hasattr(read_model, "data_flow")
        assert not hasattr(read_model, "execution")
        assert not hasattr(read_model, "query")
        assert exporter._read_model is read_model
        records = list(exporter.export_run("run-1"))
        assert records[:-1] == [
            {
                "record_type": "run",
                "run_id": "run-1",
                "run_mode": "live",
                "replay_from_run_id": None,
                "status": "completed",
                "started_at": _DT.isoformat(),
                "completed_at": _DT2.isoformat(),
                "canonical_version": "v1",
                "config_hash": "cfg-hash",
                "initiated_by_user_id": None,
                "auth_provider_type": None,
                "settings": {"key": "value"},
                "rate_limit_policy": {
                    "version": 1,
                    "enabled": False,
                    "default_requests_per_minute": 200,
                    "default_limiter_wait_seconds": None,
                    "persistence_enabled": False,
                    "services": [],
                },
                "reproducibility_grade": "full_reproducible",
            },
            {
                "record_type": "audit_export_config",
                "public_config": {
                    "auth_events": "omitted",
                    "chunking_algorithm_version": "record-framing-v1",
                    "export_format": "json",
                    "exporter_version": "landscape-exporter-auth-v2",
                    "compartment_id": "test-compartment",
                    "include_raw_error_rows": False,
                    "per_chunk_byte_limit": 64 * 1024 * 1024,
                    "per_chunk_record_limit": 1_000_000,
                    "serialization_version": "audit-export-v5",
                    "signer_key_id": "UNSIGNED",
                    "signing_mode": "unsigned",
                },
            },
            {
                "record_type": "auth_event_coverage",
                "policy": "omitted",
                "selection_cutoff": None,
                "selection_basis": None,
                "selected_count": None,
                "reason": "not_requested",
            },
        ]

    def test_rejects_non_positive_row_batch_size(self) -> None:
        db = _fake_landscape_db()
        with pytest.raises(ValueError, match="row_batch_size"):
            LandscapeExporter(db, row_batch_size=0)


# ===========================================================================
# Signing
# ===========================================================================


class TestSignRecord:
    """Tests for _sign_record — HMAC-SHA256 signing."""

    def test_produces_hex_signature(self) -> None:
        exporter = _make_exporter(signing_key=b"test-key")
        record = {"record_type": "run", "run_id": "run-1"}
        sig = exporter._sign_record(record)
        assert isinstance(sig, str)
        assert len(sig) == 64  # SHA-256 hex is 64 chars
        assert all(c in "0123456789abcdef" for c in sig)

    def test_deterministic_signature(self) -> None:
        exporter = _make_exporter(signing_key=b"test-key")
        record = {"record_type": "run", "run_id": "run-1"}
        sig1 = exporter._sign_record(record)
        sig2 = exporter._sign_record(record)
        assert sig1 == sig2

    def test_different_records_different_signatures(self) -> None:
        exporter = _make_exporter(signing_key=b"test-key")
        sig1 = exporter._sign_record({"record_type": "run", "run_id": "run-1"})
        sig2 = exporter._sign_record({"record_type": "run", "run_id": "run-2"})
        assert sig1 != sig2

    def test_no_signing_key_raises(self) -> None:
        exporter = _make_exporter(signing_key=None)
        with pytest.raises(ValueError, match="Signing key not configured"):
            exporter._sign_record({"record_type": "run"})


# ===========================================================================
# export_run — unsigned
# ===========================================================================


class TestExportRunUnsigned:
    """Tests for export_run without signing."""

    def test_unknown_run_raises(self) -> None:
        exporter = _make_exporter(run=None)
        with pytest.raises(ValueError, match="Run not found"):
            list(exporter.export_run("unknown-run"))

    def test_empty_run_yields_run_record_and_coverage(self) -> None:
        exporter = _make_exporter()
        records = list(exporter.export_run("run-1"))
        assert len(records) == 4
        assert records[0]["record_type"] == "run"
        assert records[0]["run_id"] == "run-1"
        assert records[0]["status"] == "completed"

    @pytest.mark.parametrize("mode", [RunMode.LIVE, RunMode.REPLAY, RunMode.VERIFY])
    @pytest.mark.parametrize("signed", [False, True])
    @pytest.mark.parametrize("export_format", ["json", "csv"])
    def test_portable_run_and_call_origins(self, mode: RunMode, signed: bool, export_format: str) -> None:
        import json

        parent = None if mode is RunMode.LIVE else "source-run"
        op_parent = "original-op" if parent else None
        state_parent = "original-state" if mode is RunMode.REPLAY else None
        exporter = _make_exporter(
            signing_key=b"test-key" if signed else None,
            run=replace(_RUN, run_mode=mode, replay_from_run_id=parent),
            operations=[_OPERATION],
            operation_calls=[replace(_OP_CALL, source_call_id=op_parent)],
            rows=[_ROW],
            tokens=[_TOKEN],
            node_states=[_NODE_STATE_COMPLETED],
            state_calls=[replace(_STATE_CALL, source_call_id=state_parent)],
        )
        config = replace(exporter.derive_run_bundle("run-1", sign=signed).config, export_format=export_format)
        bundle = exporter.derive_run_bundle("run-1", sign=signed, derivation_config=config)
        records = [json.loads(line) for chunk in bundle.chunk_bytes for line in chunk.splitlines()]
        assert records[0]["run_mode"] == mode.value
        assert records[0]["replay_from_run_id"] == parent
        assert {r["call_id"]: r["source_call_id"] for r in records if r["record_type"] == "call"} == {
            "call-op-1": op_parent,
            "call-st-1": state_parent,
        }
        if signed:
            for record in records:
                if record["record_type"] in ("run", "call"):
                    signature = record.pop("signature")
                    assert signature == exporter._sign_record(record)

    def test_run_record_contains_settings(self) -> None:
        exporter = _make_exporter()
        records = list(exporter.export_run("run-1"))
        assert records[0]["settings"] == {"key": "value"}

    def test_run_record_includes_registry_policy_separately_from_pipeline_settings(self, tmp_path: Path) -> None:
        import json

        from elspeth.core.audit_export_verifier import MappingAuditExportVerificationKeyResolver, verify_audit_export

        policy = RateLimitPolicy(
            version=1,
            enabled=True,
            default_requests_per_minute=120,
            default_limiter_wait_seconds=None,
            persistence_enabled=True,
            services=(
                ServiceRateLimitPolicy(
                    name="documents",
                    requests_per_minute=120,
                    requests_per_minute_source="default",
                    limiter_wait_seconds=2.5,
                    limiter_wait_seconds_source="entry",
                ),
            ),
        )
        exporter = _make_exporter(
            signing_key=b"test-key",
            run=replace(_RUN, rate_limit_policy_json=policy.to_json()),
            operations=[_OPERATION],
            operation_calls=[replace(_OP_CALL, limiter_wait_ms=12.75)],
            rows=[_ROW],
            tokens=[_TOKEN],
            node_states=[_NODE_STATE_COMPLETED],
            state_calls=[replace(_STATE_CALL, latency_ms=None, limiter_wait_ms=0.0)],
        )
        bundle = exporter.derive_run_bundle("run-1", sign=True)
        target = tmp_path / "audit.jsonl"
        target.write_bytes(bundle.json_target_bytes)
        resolver = MappingAuditExportVerificationKeyResolver({"test-signer-v1": b"test-key"})
        verified = verify_audit_export(target, key_resolver=resolver)
        assert verified.authenticated and verified.record_count == len(bundle.record_frames)

        records = [json.loads(line) for line in target.read_bytes().splitlines()]
        run = records[0]
        assert run["record_type"] == "run"
        assert run["rate_limit_policy"] == policy.model_dump(mode="json")
        assert run["config_hash"] == "cfg-hash"
        assert run["settings"] == {"key": "value"}
        calls = {record["call_id"]: record for record in records if record["record_type"] == "call"}
        assert calls["call-op-1"]["limiter_wait_ms"] == 12.75
        assert calls["call-st-1"]["limiter_wait_ms"] == 0.0
        assert calls["call-st-1"]["latency_ms"] is None

    def test_run_record_contains_web_attribution_when_present(self) -> None:
        exporter = _make_exporter(run_attribution=("alice", "local"))
        records = list(exporter.export_run("run-1"))
        assert records[0]["initiated_by_user_id"] == "alice"
        assert records[0]["auth_provider_type"] == "local"

    def test_run_record_contains_null_web_attribution_when_absent(self) -> None:
        exporter = _make_exporter()
        records = list(exporter.export_run("run-1"))
        assert records[0]["initiated_by_user_id"] is None
        assert records[0]["auth_provider_type"] is None

    def test_web_plugin_policy_evidence_is_exported_after_run_metadata(self) -> None:
        evidence = WebPluginPolicyEvidence(
            schema_version=1,
            policy_hash="a" * 64,
            snapshot_hash="b" * 64,
            authorized_plugin_ids=("sink:json", "source:csv"),
            available_plugin_ids=("sink:json", "source:csv"),
            control_modes=(("llm", "recommend"),),
            selected_implementations=(("llm", None),),
            selected_profile_aliases=(),
            plugin_code_identities=(
                ("sink:json", "1.0.0", "sha256:1111111111111111"),
                ("source:csv", "1.0.0", "sha256:2222222222222222"),
            ),
            binding_generation_fingerprint="c" * 64,
            decision_codes=("policy_allowed",),
        )
        exporter = _make_exporter(web_plugin_policy_evidence=evidence)

        records = list(exporter.export_run("run-1"))

        assert [record["record_type"] for record in records[:4]] == [
            "run",
            "audit_export_config",
            "auth_event_coverage",
            "web_plugin_policy",
        ]
        assert records[3] == {
            "record_type": "web_plugin_policy",
            "run_id": "run-1",
            "schema_version": 1,
            "policy_hash": "a" * 64,
            "snapshot_hash": "b" * 64,
            "authorized_plugin_ids": ["sink:json", "source:csv"],
            "available_plugin_ids": ["sink:json", "source:csv"],
            "control_modes": [["llm", "recommend"]],
            "selected_implementations": [["llm", None]],
            "selected_profile_aliases": [],
            "plugin_code_identities": [
                ["sink:json", "1.0.0", "sha256:1111111111111111"],
                ["source:csv", "1.0.0", "sha256:2222222222222222"],
            ],
            "binding_generation_fingerprint": "c" * 64,
            "decision_codes": ["policy_allowed"],
            "admission_decision_json": None,
            "admission_decision_hash": None,
        }

    def test_run_record_has_timestamps(self) -> None:
        exporter = _make_exporter()
        records = list(exporter.export_run("run-1"))
        assert records[0]["started_at"] == _DT.isoformat()
        assert records[0]["completed_at"] == _DT2.isoformat()

    def test_no_signature_field_when_unsigned(self) -> None:
        exporter = _make_exporter()
        records = list(exporter.export_run("run-1"))
        for record in records[:-1]:
            assert "signature" not in record
        assert records[-1]["signature"] is None

    def test_reproducibility_grade_exported_as_string_not_enum(self) -> None:
        """Regression: elspeth-c74458d938 — StrEnum survives json.dumps but
        breaks non-stdlib encoders (orjson, canonical_json, rfc8785).
        Export must emit .value, not the raw enum object."""
        exporter = _make_exporter()
        records = list(exporter.export_run("run-1"))
        run_record = records[0]
        grade = run_record["reproducibility_grade"]
        assert type(grade) is str, f"Expected plain str, got {type(grade).__name__}: {grade!r}"
        assert grade == "full_reproducible"

    def test_reproducibility_grade_none_exported_as_none(self) -> None:
        """Null grade must export as None, not raise AttributeError."""
        run_no_grade = Run(
            run_id="run-1",
            started_at=_DT,
            config_hash="cfg-hash",
            settings_json='{"key": "value"}',
            rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
            canonical_version="v1",
            status=RunStatus.COMPLETED,
            completed_at=_DT2,
            reproducibility_grade=None,
        )
        exporter = _make_exporter(run=run_no_grade)
        records = list(exporter.export_run("run-1"))
        assert records[0]["reproducibility_grade"] is None


# ===========================================================================
# export_run — signed
# ===========================================================================


class TestExportRunSigned:
    """Tests for export_run with HMAC signing."""

    def test_sign_without_key_raises(self) -> None:
        exporter = _make_exporter(signing_key=None)
        with pytest.raises(ValueError, match="no signing_key provided"):
            list(exporter.export_run("run-1", sign=True))

    def test_each_record_has_signature(self) -> None:
        exporter = _make_exporter(signing_key=b"test-key")
        records = list(exporter.export_run("run-1", sign=True))
        for record in records:
            assert "signature" in record
            assert len(record["signature"]) == 64

    def test_manifest_emitted_last(self) -> None:
        exporter = _make_exporter(signing_key=b"test-key")
        records = list(exporter.export_run("run-1", sign=True))
        manifest = records[-1]
        assert manifest["record_type"] == "manifest"
        assert manifest["run_id"] == "run-1"
        assert manifest["record_count"] == 3  # Run, public config, explicit auth coverage
        assert manifest["hash_algorithm"] == "sha256"
        assert manifest["signature_algorithm"] == "hmac_sha256"
        assert manifest["schema"] == "elspeth.audit-export-manifest.v2"
        assert "final_hash" in manifest
        assert "exported_at" in manifest

    def test_manifest_has_correct_record_count(self) -> None:
        exporter = _make_exporter(
            signing_key=b"test-key",
            nodes=[_NODE],
            edges=[_EDGE],
        )
        records = list(exporter.export_run("run-1", sign=True))
        manifest = records[-1]
        # run + public config + auth coverage + node + edge = 5
        assert manifest["record_count"] == 5


# ===========================================================================
# export_run — bounded streaming (elspeth-4087266b7d)
# ===========================================================================


class _SpyReadModel:
    """Explicit delegating read-model proxy that records every query-family call.

    Every public method of :class:`_ExportReadModelRecorder` is written out
    here rather than resolved by a catch-all ``__getattr__``. Because
    ``test_first_record_yields_before_later_query_families`` asserts
    ``touched <= allowed``, an unrecorded family would make that assertion pass
    vacuously — so construction pins the recorded surface against the wrapped
    recorder's public surface, and a newly added query family fails loudly
    here until it is written out below.
    """

    _RECORDED: ClassVar[frozenset[str]] = frozenset(
        {
            "get_run",
            "get_run_attribution",
            "get_web_plugin_policy_evidence",
            "get_secret_resolutions_for_run",
            "get_nodes",
            "get_edges",
            "get_validation_errors_for_run",
            "get_transform_errors_for_run",
            "get_operations_for_run",
            "get_all_operation_calls_for_run",
            "iter_verification_decisions_for_run",
            "get_batches",
            "get_all_batch_members_for_run",
            "get_artifacts",
            "get_sink_effect_streams_for_run",
            "get_sink_effects_for_run",
            "get_sink_effect_members_for_run",
            "get_sink_effect_attempts_for_run",
            "iter_rows_for_run",
            "get_tokens_for_rows",
            "get_lineage_paths_for_tokens",
            "get_group_records_for_run",
            "get_group_losses_for_run",
            "get_collector_group_failures_for_run",
            "get_token_parents_for_tokens",
            "get_token_outcomes_for_tokens",
            "get_scheduler_events_for_tokens",
            "get_node_states_for_tokens",
            "get_routing_events_for_states",
            "get_calls_for_states",
        }
    )

    def __init__(self, inner: _ExportReadModelRecorder) -> None:
        self._inner = inner
        self.calls: list[str] = []
        surface = {name for name, _func in inspect.getmembers(_ExportReadModelRecorder, inspect.isfunction) if not name.startswith("_")}
        assert surface == self._RECORDED, (
            f"_SpyReadModel records {sorted(self._RECORDED - surface)} that no longer exist and misses "
            f"{sorted(surface - self._RECORDED)} — an unrecorded query family makes the streaming assertion vacuous"
        )

    def _record(self, name: str) -> None:
        self.calls.append(name)

    def get_run(self, run_id: str) -> Run | None:
        self._record("get_run")
        return self._inner.get_run(run_id)

    def get_run_attribution(self, run_id: str) -> tuple[str, str] | None:
        self._record("get_run_attribution")
        return self._inner.get_run_attribution(run_id)

    def get_web_plugin_policy_evidence(self, run_id: str) -> WebPluginPolicyEvidence | None:
        self._record("get_web_plugin_policy_evidence")
        return self._inner.get_web_plugin_policy_evidence(run_id)

    def get_secret_resolutions_for_run(self, run_id: str) -> list[Any]:
        self._record("get_secret_resolutions_for_run")
        return self._inner.get_secret_resolutions_for_run(run_id)

    def get_nodes(self, run_id: str) -> list[Any]:
        self._record("get_nodes")
        return self._inner.get_nodes(run_id)

    def get_edges(self, run_id: str) -> list[Any]:
        self._record("get_edges")
        return self._inner.get_edges(run_id)

    def get_validation_errors_for_run(self, run_id: str) -> list[Any]:
        self._record("get_validation_errors_for_run")
        return self._inner.get_validation_errors_for_run(run_id)

    def get_transform_errors_for_run(self, run_id: str) -> list[Any]:
        self._record("get_transform_errors_for_run")
        return self._inner.get_transform_errors_for_run(run_id)

    def get_operations_for_run(self, run_id: str) -> list[Any]:
        self._record("get_operations_for_run")
        return self._inner.get_operations_for_run(run_id)

    def get_all_operation_calls_for_run(self, run_id: str) -> list[Any]:
        self._record("get_all_operation_calls_for_run")
        return self._inner.get_all_operation_calls_for_run(run_id)

    def iter_verification_decisions_for_run(self, run_id: str, *, batch_size: int) -> Iterator[CallVerification]:
        self._record("iter_verification_decisions_for_run")
        return self._inner.iter_verification_decisions_for_run(run_id, batch_size=batch_size)

    def get_batches(self, run_id: str) -> list[Any]:
        self._record("get_batches")
        return self._inner.get_batches(run_id)

    def get_all_batch_members_for_run(self, run_id: str) -> list[Any]:
        self._record("get_all_batch_members_for_run")
        return self._inner.get_all_batch_members_for_run(run_id)

    def get_artifacts(self, run_id: str) -> list[Any]:
        self._record("get_artifacts")
        return self._inner.get_artifacts(run_id)

    def get_sink_effect_streams_for_run(self, run_id: str) -> list[Any]:
        self._record("get_sink_effect_streams_for_run")
        return self._inner.get_sink_effect_streams_for_run(run_id)

    def get_sink_effects_for_run(self, run_id: str) -> list[Any]:
        self._record("get_sink_effects_for_run")
        return self._inner.get_sink_effects_for_run(run_id)

    def get_sink_effect_members_for_run(self, run_id: str) -> list[Any]:
        self._record("get_sink_effect_members_for_run")
        return self._inner.get_sink_effect_members_for_run(run_id)

    def get_sink_effect_attempts_for_run(self, run_id: str) -> list[Any]:
        self._record("get_sink_effect_attempts_for_run")
        return self._inner.get_sink_effect_attempts_for_run(run_id)

    def iter_rows_for_run(self, run_id: str, *, batch_size: int) -> Iterator[list[Any]]:
        self._record("iter_rows_for_run")
        return self._inner.iter_rows_for_run(run_id, batch_size=batch_size)

    def get_tokens_for_rows(self, run_id: str, row_ids: Sequence[str]) -> list[Any]:
        self._record("get_tokens_for_rows")
        return self._inner.get_tokens_for_rows(run_id, row_ids)

    def get_lineage_paths_for_tokens(self, run_id: str, token_ids: Sequence[str]) -> dict[str, tuple[Any, ...]]:
        self._record("get_lineage_paths_for_tokens")
        return self._inner.get_lineage_paths_for_tokens(run_id, token_ids)

    def get_group_records_for_run(self, run_id: str) -> list[Any]:
        self._record("get_group_records_for_run")
        return self._inner.get_group_records_for_run(run_id)

    def get_group_losses_for_run(self, run_id: str) -> list[Any]:
        self._record("get_group_losses_for_run")
        return self._inner.get_group_losses_for_run(run_id)

    def get_collector_group_failures_for_run(self, run_id: str) -> list[Any]:
        self._record("get_collector_group_failures_for_run")
        return self._inner.get_collector_group_failures_for_run(run_id)

    def get_token_parents_for_tokens(self, token_ids: Sequence[str]) -> list[Any]:
        self._record("get_token_parents_for_tokens")
        return self._inner.get_token_parents_for_tokens(token_ids)

    def get_token_outcomes_for_tokens(self, run_id: str, token_ids: Sequence[str]) -> list[Any]:
        self._record("get_token_outcomes_for_tokens")
        return self._inner.get_token_outcomes_for_tokens(run_id, token_ids)

    def get_scheduler_events_for_tokens(self, run_id: str, token_ids: Sequence[str]) -> list[Any]:
        self._record("get_scheduler_events_for_tokens")
        return self._inner.get_scheduler_events_for_tokens(run_id, token_ids)

    def get_node_states_for_tokens(self, run_id: str, token_ids: Sequence[str]) -> list[Any]:
        self._record("get_node_states_for_tokens")
        return self._inner.get_node_states_for_tokens(run_id, token_ids)

    def get_routing_events_for_states(self, state_ids: Sequence[str]) -> list[Any]:
        self._record("get_routing_events_for_states")
        return self._inner.get_routing_events_for_states(state_ids)

    def get_calls_for_states(self, state_ids: Sequence[str]) -> list[Any]:
        self._record("get_calls_for_states")
        return self._inner.get_calls_for_states(state_ids)


def _make_row(index: int) -> Row:
    return Row(
        row_id=f"row-{index}",
        run_id="run-1",
        source_node_id="node-1",
        row_index=index,
        source_row_index=index,
        ingest_sequence=index,
        source_read_ordinal=recorded_read_ordinal(),
        source_data_hash=f"data-hash-{index}",
        created_at=_DT,
    )


class TestExportRunStreaming:
    """export_run must stay on a bounded streaming path (elspeth-4087266b7d).

    Regression lineage: elspeth-05980fe1bb fixed the orchestrator streaming
    path; the exporter later regressed by routing export_run() through
    derive_run_bundle(), which accumulates records, frames, chunks, and the
    manifest before yielding anything.
    """

    def test_first_record_yields_before_later_query_families(self) -> None:
        """Pulling the first record must not touch nodes/edges/rows/batches/artifacts."""
        read_model = _SpyReadModel(_make_export_read_model(nodes=[_NODE], edges=[_EDGE], rows=[_make_row(0)]))
        exporter = LandscapeExporter(_fake_landscape_db(), read_model=read_model, compartment_id="test-compartment")

        iterator = exporter.export_run("run-1")
        first = next(iterator)

        assert first["record_type"] == "run"
        touched = set(read_model.calls)
        # Only run-level metadata may be resolved before the first yield.
        allowed = {"get_run", "get_run_attribution"}
        assert touched <= allowed, (
            f"export_run touched {sorted(touched - allowed)} before yielding "
            "its first record — the full bundle is being accumulated up front"
        )

    def test_row_batches_stream_lazily(self) -> None:
        """Consuming the first row record must not drain later row batches."""
        rows = [_make_row(i) for i in range(6)]
        read_model = _make_export_read_model(rows=rows)
        batches_pulled = 0
        original_iter = read_model.iter_rows_for_run

        def counting_iter(run_id: str, *, batch_size: int) -> Iterator[list[Any]]:
            nonlocal batches_pulled
            for batch in original_iter(run_id, batch_size=batch_size):
                batches_pulled += 1
                yield batch

        read_model = _SpyReadModel(read_model)
        # Shadowing the explicit method with an instance attribute: the counting
        # generator matches iter_rows_for_run's signature exactly, so no
        # suppression is needed now that the method is written out.
        read_model.iter_rows_for_run = counting_iter
        exporter = LandscapeExporter(_fake_landscape_db(), read_model=read_model, row_batch_size=1, compartment_id="test-compartment")

        iterator = exporter.export_run("run-1")
        first_row = next(record for record in iterator if record["record_type"] == "row")

        assert first_row["row_id"] == "row-0"
        assert batches_pulled <= 2, (
            f"{batches_pulled} of 6 single-row batches were pulled before the "
            "first row record was consumed — memory is O(run), not O(row_batch_size)"
        )

    def test_streamed_output_matches_derived_bundle_unsigned(self) -> None:
        """The streamed public export must stay hash-identical to the bundle."""
        from elspeth.contracts.freeze import deep_thaw

        exporter = _make_exporter(nodes=[_NODE], edges=[_EDGE], rows=[_make_row(0)])
        streamed = list(exporter.export_run("run-1"))
        bundle = exporter.derive_run_bundle("run-1")

        expected = [deep_thaw(record) for record in bundle.record_objects]
        expected.append(deep_thaw(bundle.final_manifest))
        assert streamed == expected

    @pytest.mark.parametrize("field", ["source_read_ordinal", "source_error_ordinal", "occurrence_index"])
    def test_signed_positions_are_required(self, tmp_path: Path, field: str) -> None:
        from elspeth.contracts.audit_export import derive_audit_export_bundle
        from elspeth.contracts.freeze import deep_thaw
        from elspeth.core.audit_export_verifier import MappingAuditExportVerificationKeyResolver, verify_audit_export
        from tests.fixtures.landscape import make_recorder_with_run

        setup = make_recorder_with_run()
        with setup.db:
            op = setup.execution.begin_operation(setup.source_node_id, "source_load", coordination_token=setup.coordination_token)
        exporter = _make_exporter(
            signing_key=b"stream-key",
            rows=[_ROW],
            operations=[replace(_OPERATION, occurrence_index=op.occurrence_index)],
            validation_errors=[_VALIDATION_ERROR],
        )
        bundle = exporter.derive_run_bundle("run-1", sign=True)
        target = tmp_path / "audit.jsonl"
        target.write_bytes(bundle.json_target_bytes)
        resolver = MappingAuditExportVerificationKeyResolver({"test-signer-v1": b"stream-key"})
        assert verify_audit_export(target, key_resolver=resolver).authenticated
        records = [deep_thaw(r) for r in bundle.record_objects]
        for record in records:
            del record["signature"]

        def check_refused() -> None:
            changed = derive_audit_export_bundle(records, bundle.config)
            assert changed.final_manifest["signature"] != bundle.final_manifest["signature"]
            target.write_bytes(changed.json_target_bytes)
            with pytest.raises(AuditIntegrityError, match=field):
                verify_audit_export(target, key_resolver=resolver)

        subject = next(r for r in records if field in r)
        del subject[field]
        check_refused()
        if field == "occurrence_index":
            subject.update(operation_type="sink_write", sink_effect_id="a" * 64)
            check_refused()
            subject[field] = None
            for kind, effect in (("source_load", None), ("source_load", "a" * 64), ("sink_write", None), ("sink_write", "")):
                subject.update(operation_type=kind, sink_effect_id=effect)
                check_refused()

    def test_streamed_output_matches_derived_bundle_signed(self) -> None:
        from elspeth.contracts.freeze import deep_thaw

        exporter = _make_exporter(signing_key=b"stream-key", nodes=[_NODE], edges=[_EDGE], rows=[_make_row(0)])
        streamed = list(exporter.export_run("run-1", sign=True))
        bundle = exporter.derive_run_bundle("run-1", sign=True)

        expected = [deep_thaw(record) for record in bundle.record_objects]
        expected.append(deep_thaw(bundle.final_manifest))
        assert streamed == expected


# ===========================================================================
# derivation config vs sign request (elspeth-f7d63e2d56)
# ===========================================================================


def _make_derivation_config(
    *,
    signing_mode: str,
    signer_key_id: str,
    signing_key: bytes | None,
    source_run_id: str = "run-1",
    exporter_version: str = "landscape-exporter-auth-v2",
    compartment_id: str | None = "test-compartment",
) -> Any:
    from elspeth.contracts.audit_export import (
        AUDIT_EXPORT_SERIALIZATION_VERSION,
        AuditExportDerivationConfig,
    )

    return AuditExportDerivationConfig(
        source_run_id=source_run_id,
        source_status="completed",
        source_completed_at="2026-01-15T13:00:00.000000Z",
        export_format="json",
        exporter_version=exporter_version,
        serialization_version=AUDIT_EXPORT_SERIALIZATION_VERSION,
        chunking_algorithm_version="record-framing-v1",
        include_raw_error_rows=False,
        per_chunk_byte_limit=64 * 1024 * 1024,
        per_chunk_record_limit=1_000_000,
        signing_mode=signing_mode,  # type: ignore[arg-type]
        signer_key_id=signer_key_id,
        signing_key=signing_key,
        compartment_id=compartment_id,
    )


def _unsigned_config() -> Any:
    return _make_derivation_config(signing_mode="unsigned", signer_key_id="UNSIGNED", signing_key=None)


def _hmac_config() -> Any:
    return _make_derivation_config(
        signing_mode="hmac_sha256",
        signer_key_id="explicit-signer-v1",
        signing_key=b"explicit-key",
        exporter_version="landscape-exporter-auth-v2",
        compartment_id="test-compartment",
    )


class TestDerivationConfigSignEnforcement:
    """An explicit derivation config must never override the sign request.

    Regression lock for elspeth-f7d63e2d56: only source_run_id was checked,
    so an unsigned config silently downgraded sign=True exports and an HMAC
    config silently signed sign=False exports — in a publication-integrity
    surface, both directions must fail closed instead.
    """

    def test_sign_true_with_unsigned_config_fails_closed(self) -> None:
        exporter = _make_exporter(signing_key=b"test-key")
        with pytest.raises(ValueError, match="signing_mode"):
            exporter.derive_run_bundle("run-1", sign=True, derivation_config=_unsigned_config())

    def test_sign_false_with_hmac_config_fails_closed(self) -> None:
        exporter = _make_exporter()
        with pytest.raises(ValueError, match="signing_mode"):
            exporter.derive_run_bundle("run-1", sign=False, derivation_config=_hmac_config())

    def test_export_run_sign_false_with_instance_hmac_config_fails_closed(self) -> None:
        """The public iterator must not silently emit signed records."""
        exporter = LandscapeExporter(
            _fake_landscape_db(),
            read_model=_make_export_read_model(),
            derivation_config=_hmac_config(),
        )
        with pytest.raises(ValueError, match="signing_mode"):
            list(exporter.export_run("run-1"))

    def test_export_run_sign_true_with_instance_unsigned_config_fails_closed(self) -> None:
        exporter = LandscapeExporter(
            _fake_landscape_db(),
            signing_key=b"test-key",
            signer_key_id="test-signer-v1",
            read_model=_make_export_read_model(),
            derivation_config=_unsigned_config(),
        )
        with pytest.raises(ValueError, match="signing_mode"):
            list(exporter.export_run("run-1", sign=True))

    def test_matching_unsigned_config_still_exports(self) -> None:
        exporter = _make_exporter()
        bundle = exporter.derive_run_bundle("run-1", sign=False, derivation_config=_unsigned_config())
        assert bundle.final_manifest["signature"] is None
        assert "signature" not in bundle.record_objects[0]

    def test_matching_hmac_config_still_exports(self) -> None:
        exporter = _make_exporter(signing_key=b"test-key")
        bundle = exporter.derive_run_bundle("run-1", sign=True, derivation_config=_hmac_config())
        assert bundle.final_manifest["signature"] is not None
        assert "signature" in bundle.record_objects[0]
        assert (
            next(record for record in bundle.record_objects if record["record_type"] == "audit_export_config")["public_config"][
                "compartment_id"
            ]
            == "test-compartment"
        )

    @pytest.mark.parametrize("legacy_version", ["landscape-exporter-v1", "landscape-exporter-auth-v1"])
    @pytest.mark.parametrize("signing_mode", ["unsigned", "hmac_sha256"])
    def test_derivation_config_refuses_unsupported_exporter_version(self, legacy_version: str, signing_mode: str) -> None:
        with pytest.raises(ValueError, match="exporter_version"):
            _make_derivation_config(
                signing_mode=signing_mode,
                signer_key_id="explicit-signer-v1" if signing_mode == "hmac_sha256" else "UNSIGNED",
                signing_key=b"explicit-key" if signing_mode == "hmac_sha256" else None,
                exporter_version=legacy_version,
            )

    def test_mismatched_source_run_id_still_fails_closed(self) -> None:
        exporter = _make_exporter()
        config = _make_derivation_config(
            signing_mode="unsigned",
            signer_key_id="UNSIGNED",
            signing_key=None,
            source_run_id="other-run",
        )
        with pytest.raises(ValueError, match="source_run_id"):
            exporter.derive_run_bundle("run-1", sign=False, derivation_config=config)


# ===========================================================================
# export_run — deep-thawed JSON-lines output (elspeth-9f8a0e61a6)
# ===========================================================================


class TestExportRunDeepThaw:
    """export_run must yield deeply thawed, json.dumps-compatible records.

    Regression lock for elspeth-9f8a0e61a6, fixed by d9d680b5e: the earlier
    ``dict(record)`` thawed only the top level of the deep-frozen bundle
    records, leaving nested tuples and mappingproxy objects that broke
    ``json.dumps()`` (e.g. node ``schema_fields``). The commit shipped
    without a test; this pins the contract for the streaming path too.
    """

    @staticmethod
    def _assert_json_native(value: Any, path: str) -> None:
        if isinstance(value, dict):
            assert type(value) is dict, f"{path} is {type(value).__name__}, not dict"
            for key, child in value.items():
                TestExportRunDeepThaw._assert_json_native(child, f"{path}.{key}")
        elif isinstance(value, list):
            assert type(value) is list, f"{path} is {type(value).__name__}, not list"
            for index, child in enumerate(value):
                TestExportRunDeepThaw._assert_json_native(child, f"{path}[{index}]")
        else:
            assert value is None or isinstance(value, str | int | float | bool), (
                f"{path} is non-JSON type {type(value).__name__}: {value!r}"
            )

    def test_unsigned_records_are_json_lines_compatible(self) -> None:
        """Every yielded record — nested containers included — must json.dumps."""
        import json as json_module

        exporter = _make_exporter(nodes=[_NODE], edges=[_EDGE], rows=[_make_row(0)])
        records = list(exporter.export_run("run-1"))

        assert records, "export must yield records"
        for record in records:
            json_module.dumps(record)  # raises TypeError on frozen leftovers
            self._assert_json_native(record, record["record_type"])

    def test_signed_records_are_json_lines_compatible(self) -> None:
        import json as json_module

        exporter = _make_exporter(signing_key=b"thaw-key", nodes=[_NODE], edges=[_EDGE], rows=[_make_row(0)])
        records = list(exporter.export_run("run-1", sign=True))

        assert records[-1]["record_type"] == "manifest"
        for record in records:
            json_module.dumps(record)
            self._assert_json_native(record, record["record_type"])

    def test_nested_node_schema_fields_are_thawed(self) -> None:
        """The exact failure shape from the report: nested list/dict values."""
        exporter = _make_exporter(nodes=[_NODE])
        node_record = next(r for r in exporter.export_run("run-1") if r["record_type"] == "node")

        schema_fields = node_record["schema_fields"]
        assert type(schema_fields) is list, type(schema_fields).__name__
        assert type(schema_fields[0]) is dict, type(schema_fields[0]).__name__


# ===========================================================================
# Record types — field mapping
# ===========================================================================


class TestSecretResolutionRecords:
    """Tests for secret_resolution record serialization."""

    def test_secret_resolution_fields(self) -> None:
        exporter = _make_exporter(secret_resolutions=[_SECRET])
        records = list(exporter.export_run("run-1"))
        sec = [r for r in records if r["record_type"] == "secret_resolution"]
        assert len(sec) == 1
        assert sec[0]["resolution_id"] == "sec-1"
        assert sec[0]["env_var_name"] == "API_KEY"
        assert sec[0]["principal_id"] == "user-17"
        assert sec[0]["source"] == "keyvault"
        assert sec[0]["vault_url"] == "https://vault.example.com"
        assert sec[0]["fingerprint"] == "a" * 64
        assert sec[0]["resolution_latency_ms"] == 150.0

    def test_each_lifecycle_outcome_is_explicit(self) -> None:
        pending = replace(
            _SECRET,
            resolution_id="sec-pending",
            occurrence_id="occ-pending",
            settled_at=None,
            outcome="pending",
            fingerprint=None,
            resolution_latency_ms=None,
        )
        failure = replace(
            _SECRET,
            resolution_id="sec-failure",
            occurrence_id="occ-failure",
            settled_at=1705320000.25,
            outcome="failure",
            failure_class="transport_error",
            fingerprint=None,
        )
        records = list(_make_exporter(secret_resolutions=[pending, _SECRET, failure]).export_run("run-1"))

        by_id = {record["resolution_id"]: record for record in records if record["record_type"] == "secret_resolution"}
        assert by_id["sec-pending"]["outcome"] == "pending"
        assert by_id["sec-pending"]["settled_at"] is None
        assert by_id["sec-1"]["outcome"] == "success"
        assert by_id["sec-1"]["failure_class"] is None
        assert by_id["sec-failure"]["outcome"] == "failure"
        assert by_id["sec-failure"]["failure_class"] == "transport_error"


class TestNodeRecords:
    """Tests for node record serialization."""

    def test_node_fields(self) -> None:
        exporter = _make_exporter(nodes=[_NODE])
        records = list(exporter.export_run("run-1"))
        nodes = [r for r in records if r["record_type"] == "node"]
        assert len(nodes) == 1
        n = nodes[0]
        assert n["node_id"] == "node-1"
        assert n["plugin_name"] == "csv"
        assert n["node_type"] == "source"
        assert n["determinism"] == "deterministic"
        assert n["config"] == {"path": "data.csv"}
        assert n["schema_mode"] == "observed"
        assert n["sequence_in_pipeline"] == 0
        assert n["registered_at"] is not None
        assert isinstance(n["registered_at"], str)
        assert n["registered_at"] == _DT.isoformat()
        assert n["source_file_hash"] is None

    def test_node_source_file_hash_propagated(self) -> None:
        node_with_hash = Node(
            node_id="node-hash",
            run_id="run-1",
            plugin_name="csv",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            determinism=Determinism.DETERMINISTIC,
            config_hash="node-cfg-hash",
            config_json='{"path": "data.csv"}',
            registered_at=_DT,
            sequence_in_pipeline=0,
            schema_mode="observed",
            schema_fields=[{"name": "id", "type": "int"}],
            source_file_hash="sha256:abcdef0123456789",
        )
        exporter = _make_exporter(nodes=[node_with_hash])
        records = list(exporter.export_run("run-1"))
        nodes = [r for r in records if r["record_type"] == "node"]
        assert len(nodes) == 1
        assert nodes[0]["source_file_hash"] == "sha256:abcdef0123456789"


class TestEdgeRecords:
    """Tests for edge record serialization."""

    def test_edge_fields(self) -> None:
        exporter = _make_exporter(edges=[_EDGE])
        records = list(exporter.export_run("run-1"))
        edges = [r for r in records if r["record_type"] == "edge"]
        assert len(edges) == 1
        e = edges[0]
        assert e["edge_id"] == "edge-1"
        assert e["from_node_id"] == "node-1"
        assert e["to_node_id"] == "node-2"
        assert e["label"] == "continue"
        assert e["default_mode"] == "move"
        assert e["created_at"] is not None
        assert isinstance(e["created_at"], str)
        assert e["created_at"] == _DT.isoformat()


class TestOperationRecords:
    """Tests for operation + operation-parented call records."""

    def test_operation_fields(self) -> None:
        exporter = _make_exporter(operations=[_OPERATION])
        records = list(exporter.export_run("run-1"))
        ops = [r for r in records if r["record_type"] == "operation"]
        assert len(ops) == 1
        op = ops[0]
        assert op["operation_id"] == "op-1"
        assert op["operation_type"] == "source_load"
        assert op["occurrence_index"] == _OPERATION.occurrence_index
        assert op["status"] == "completed"
        assert op["duration_ms"] == 1234.5
        assert op["input_data_hash"] is None
        assert op["output_data_hash"] == "abc123def456"

    def test_operation_call_follows_operation(self) -> None:
        exporter = _make_exporter(
            operations=[_OPERATION],
            operation_calls=[replace(_OP_CALL, limiter_wait_ms=0.0)],
        )
        records = list(exporter.export_run("run-1"))
        calls = [r for r in records if r["record_type"] == "call"]
        assert len(calls) == 1
        c = calls[0]
        assert c["call_id"] == "call-op-1"
        assert c["operation_id"] == "op-1"
        assert c["state_id"] is None  # Operation calls don't have state_id
        assert c["call_type"] == "http"
        assert c["status"] == "success"
        assert (c["latency_ms"], c["limiter_wait_ms"]) == (50.0, 0.0)


class TestRowRecords:
    """Tests for row record serialization."""

    def test_row_fields(self) -> None:
        exporter = _make_exporter(rows=[_ROW])
        records = list(exporter.export_run("run-1"))
        rows = [r for r in records if r["record_type"] == "row"]
        assert len(rows) == 1
        r = rows[0]
        assert r["row_id"] == "row-1"
        assert r["row_index"] == 0
        assert r["source_row_index"] == 0
        assert r["source_read_ordinal"] == _ROW.source_read_ordinal
        assert r["ingest_sequence"] == 0
        assert r["source_node_id"] == "node-1"
        assert r["source_data_hash"] == "data-hash"
        assert r["created_at"] is not None
        assert isinstance(r["created_at"], str)
        assert r["created_at"] == _DT.isoformat()


class TestTokenRecords:
    """Tests for token + parent record serialization."""

    def test_token_fields(self) -> None:
        exporter = _make_exporter(rows=[_ROW], tokens=[_TOKEN])
        records = list(exporter.export_run("run-1"))
        tokens = [r for r in records if r["record_type"] == "token"]
        assert len(tokens) == 1
        t = tokens[0]
        assert t["token_id"] == "tok-1"
        assert t["row_id"] == "row-1"
        assert t["step_in_pipeline"] == 0
        assert t["created_at"] is not None
        assert isinstance(t["created_at"], str)
        assert t["created_at"] == _DT.isoformat()

    def test_token_parent_fields(self) -> None:
        exporter = _make_exporter(
            rows=[_ROW],
            tokens=[_TOKEN],
            token_parents=[_TOKEN_PARENT],
        )
        records = list(exporter.export_run("run-1"))
        parents = [r for r in records if r["record_type"] == "token_parent"]
        assert len(parents) == 1
        p = parents[0]
        assert p["parent_token_id"] == "tok-0"
        assert p["ordinal"] == 0


# ===========================================================================
# Token outcome records (Bug 7.2)
# ===========================================================================


class TestTokenOutcomeRecords:
    """Tests for token_outcome record serialization."""

    def test_token_outcome_fields(self) -> None:
        exporter = _make_exporter(
            rows=[_ROW],
            tokens=[_TOKEN],
            token_outcomes=[_TOKEN_OUTCOME],
        )
        records = list(exporter.export_run("run-1"))
        outcomes = [r for r in records if r["record_type"] == "token_outcome"]
        assert len(outcomes) == 1
        o = outcomes[0]
        assert o["outcome_id"] == "outcome-1"
        assert o["run_id"] == "run-1"
        assert o["token_id"] == "tok-1"
        assert o["outcome"] == "success"
        assert o["path"] == "default_flow"
        assert o["completed"] is True
        assert o["recorded_at"] == _DT2.isoformat()
        assert o["sink_name"] == "output"
        assert o["batch_id"] is None
        assert o["error_hash"] is None

    def test_token_outcome_follows_token_parent(self) -> None:
        """token_outcome records should appear after token_parent records."""
        exporter = _make_exporter(
            rows=[_ROW],
            tokens=[_TOKEN],
            token_parents=[_TOKEN_PARENT],
            token_outcomes=[_TOKEN_OUTCOME],
            scheduler_events=[_SCHEDULER_EVENT],
            node_states=[_NODE_STATE_COMPLETED],
        )
        records = list(exporter.export_run("run-1"))
        types = [r["record_type"] for r in records]
        parent_idx = types.index("token_parent")
        outcome_idx = types.index("token_outcome")
        scheduler_idx = types.index("scheduler_event")
        state_idx = types.index("node_state")
        assert parent_idx < outcome_idx < scheduler_idx < state_idx


# ===========================================================================
# Scheduler event records
# ===========================================================================


class TestSchedulerEventRecords:
    """Tests for scheduler_event record serialization."""

    def test_scheduler_event_follows_token(self) -> None:
        exporter = _make_exporter(
            rows=[_ROW],
            tokens=[_TOKEN],
            scheduler_events=[_SCHEDULER_EVENT],
        )
        records = list(exporter.export_run("run-1"))
        events = [r for r in records if r["record_type"] == "scheduler_event"]
        assert len(events) == 1
        e = events[0]
        assert e["seq"] == 1
        assert e["event_id"] == "sched-evt-1"
        assert e["run_id"] == "run-1"
        assert e["token_id"] == "tok-1"
        assert e["work_item_id"] == "work-1"
        assert e["node_id"] == "node-2"
        assert e["event_type"] == "claim_ready"
        assert e["from_status"] == "ready"
        assert e["to_status"] == "leased"
        assert e["from_lease_owner"] is None
        assert e["to_lease_owner"] == "worker-a"
        assert e["from_lease_expires_at"] is None
        assert e["to_lease_expires_at"] == _DT2.isoformat()
        assert e["from_attempt"] == 1
        assert e["to_attempt"] == 1
        assert e["recorded_at"] == _DT.isoformat()
        assert e["caller_owner"] == "worker-a"
        assert e["context_json"] == "{}"


# ===========================================================================
# NodeState discriminated union
# ===========================================================================


class TestNodeStateRecords:
    """Tests for node_state serialization across all state variants."""

    def test_open_state(self) -> None:
        exporter = _make_exporter(
            rows=[_ROW],
            tokens=[_TOKEN],
            node_states=[_NODE_STATE_OPEN],
        )
        records = list(exporter.export_run("run-1"))
        states = [r for r in records if r["record_type"] == "node_state"]
        assert len(states) == 1
        s = states[0]
        assert s["status"] == "open"
        assert s["output_hash"] is None
        assert s["completed_at"] is None
        assert s["duration_ms"] is None
        assert s["context_before_json"] == '{"prompt": "test"}'
        assert s["context_after_json"] is None
        assert s["error_json"] is None
        assert s["success_reason_json"] is None

    def test_pending_state(self) -> None:
        exporter = _make_exporter(
            rows=[_ROW],
            tokens=[_TOKEN],
            node_states=[_NODE_STATE_PENDING],
        )
        records = list(exporter.export_run("run-1"))
        states = [r for r in records if r["record_type"] == "node_state"]
        assert len(states) == 1
        s = states[0]
        assert s["status"] == "pending"
        assert s["output_hash"] is None
        assert s["duration_ms"] == 500.0
        assert s["completed_at"] == _DT2.isoformat()
        assert s["context_after_json"] == '{"status": "pending"}'
        assert s["error_json"] is None
        assert s["success_reason_json"] is None

    def test_completed_state(self) -> None:
        exporter = _make_exporter(
            rows=[_ROW],
            tokens=[_TOKEN],
            node_states=[_NODE_STATE_COMPLETED],
        )
        records = list(exporter.export_run("run-1"))
        states = [r for r in records if r["record_type"] == "node_state"]
        assert len(states) == 1
        s = states[0]
        assert s["status"] == "completed"
        assert s["output_hash"] == "out-hash"
        assert s["duration_ms"] == 500.0
        assert s["error_json"] is None
        assert s["success_reason_json"] == '{"action": "classified"}'

    def test_failed_state(self) -> None:
        exporter = _make_exporter(
            rows=[_ROW],
            tokens=[_TOKEN],
            node_states=[_NODE_STATE_FAILED],
        )
        records = list(exporter.export_run("run-1"))
        states = [r for r in records if r["record_type"] == "node_state"]
        assert len(states) == 1
        s = states[0]
        assert s["status"] == "failed"
        assert s["error_json"] == '{"error": "timeout"}'
        assert s["success_reason_json"] is None

    @pytest.mark.parametrize(
        "text",
        [
            None,
            '{"exception":"first","exception":"second"}',
            '["not an error object"]',
            '{"reason":"test_error","__non_canonical__":true}',
            '{"reason":"test_error","detail":{"__evidence_redacted__":"width","path":"/other"}}',
        ],
        ids=["missing", "duplicate", "array", "envelope", "nested-marker"],
    )
    def test_failed_state_refuses_invalid_error_json(self, text: str | None) -> None:
        exporter = _make_exporter(rows=[_ROW], tokens=[_TOKEN], node_states=[replace(_NODE_STATE_FAILED, error_json=text)])
        with pytest.raises(AuditIntegrityError):
            list(exporter.export_run("run-1"))

    def test_unknown_state_variant_raises(self) -> None:
        exporter = _make_exporter(
            rows=[_ROW],
            tokens=[_TOKEN],
            node_states=[_UNKNOWN_NODE_STATE_VARIANT],
        )

        with pytest.raises(AuditIntegrityError, match="Unknown NodeState variant"):
            list(exporter.export_run("run-1"))

    def test_unknown_state_variant_does_not_probe_state_id(self) -> None:
        from elspeth.core.landscape.export_mappers import node_state_to_export_record

        class _ForgedStateVariant:
            @property
            def state_id(self) -> str:
                raise AssertionError("state_id property must not be invoked")

        with pytest.raises(AuditIntegrityError, match="Unknown NodeState variant"):
            node_state_to_export_record("run-1", _ForgedStateVariant())


# ===========================================================================
# Routing events and state-parented calls
# ===========================================================================


class TestRoutingEventRecords:
    """Tests for routing_event serialization."""

    def test_routing_event_follows_state(self) -> None:
        exporter = _make_exporter(
            rows=[_ROW],
            tokens=[_TOKEN],
            node_states=[_NODE_STATE_COMPLETED],
            routing_events=[_ROUTING_EVENT],
        )
        records = list(exporter.export_run("run-1"))
        events = [r for r in records if r["record_type"] == "routing_event"]
        assert len(events) == 1
        e = events[0]
        assert e["event_id"] == "evt-1"
        assert e["state_id"] == "state-completed"
        assert e["edge_id"] == "edge-1"
        assert e["mode"] == "move"
        assert e["reason_ref"] == "reason-ref"


class TestStateCallRecords:
    """Tests for state-parented call records."""

    def test_state_call_follows_state(self) -> None:
        exporter = _make_exporter(
            rows=[_ROW],
            tokens=[_TOKEN],
            node_states=[_NODE_STATE_COMPLETED],
            state_calls=[_STATE_CALL],
        )
        records = list(exporter.export_run("run-1"))
        calls = [r for r in records if r["record_type"] == "call"]
        assert len(calls) == 1
        c = calls[0]
        assert c["call_id"] == "call-st-1"
        assert c["state_id"] == "state-completed"
        assert c["operation_id"] is None  # State calls don't have operation_id
        assert c["call_type"] == "llm"
        assert (c["latency_ms"], c["limiter_wait_ms"]) == (200.0, None)

    def test_refused_state_call_exports_wait_without_provider_latency(self) -> None:
        refusal = LLMCallError.from_limiter_refusal(LimiterWaitExceeded("documents", 0.375))
        refused = replace(
            _STATE_CALL,
            status=CallStatus.ERROR,
            response_hash=None,
            response_ref=None,
            error_json=canonical_json(refusal.to_dict()),
            latency_ms=None,
            limiter_wait_ms=375.0,
        )
        exporter = _make_exporter(rows=[_ROW], tokens=[_TOKEN], node_states=[_NODE_STATE_COMPLETED], state_calls=[refused])
        [call] = [record for record in exporter.export_run("run-1") if record["record_type"] == "call"]
        assert (call["latency_ms"], call["limiter_wait_ms"]) == (None, 375.0)
        assert call["error_json"] == refused.error_json

    def test_call_summary_exports_payload_reference_without_provider_response(self) -> None:
        """Opaque SDK pagination tokens stay in the protected call payload."""
        exporter = _make_exporter(
            rows=[_ROW],
            tokens=[_TOKEN],
            node_states=[_NODE_STATE_COMPLETED],
            state_calls=[_STATE_CALL],
        )
        calls = [record for record in exporter.export_run("run-1") if record["record_type"] == "call"]
        assert len(calls) == 1
        assert calls[0]["response_ref"] == "resp-ref-2"
        assert "response_data" not in calls[0]
        assert "next_token" not in calls[0]


# ===========================================================================
# Batch records
# ===========================================================================


class TestBatchRecords:
    """Tests for batch + member record serialization."""

    def test_batch_fields(self) -> None:
        exporter = _make_exporter(batches=[_BATCH])
        records = list(exporter.export_run("run-1"))
        batches = [r for r in records if r["record_type"] == "batch"]
        assert len(batches) == 1
        b = batches[0]
        assert b["batch_id"] == "batch-1"
        assert b["aggregation_node_id"] == "node-3"
        assert b["status"] == "completed"
        assert b["trigger_type"] == "count"
        assert b["trigger_reason"] == "count >= 10"

    def test_batch_member_follows_batch(self) -> None:
        exporter = _make_exporter(
            batches=[_BATCH],
            batch_members=[_BATCH_MEMBER],
        )
        records = list(exporter.export_run("run-1"))
        members = [r for r in records if r["record_type"] == "batch_member"]
        assert len(members) == 1
        m = members[0]
        assert m["batch_id"] == "batch-1"
        assert m["token_id"] == "tok-1"
        assert m["ordinal"] == 0


class TestSparseLookupMemory:
    """Tests for sparse audit exports."""

    def test_sparse_child_lookups_do_not_store_empty_lists(self) -> None:
        """Missing optional children must not inflate the grouping maps."""

        class TrackingDefaultDict(collections_defaultdict[Any, list[Any]]):
            instances: ClassVar[list[TrackingDefaultDict]] = []

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                self.missing_keys: set[Any] = set()
                self.instances.append(self)

            def __missing__(self, key: Any) -> Any:
                value = super().__missing__(key)
                self.missing_keys.add(key)
                return value

        exporter = _make_exporter(
            operations=[_OPERATION],
            rows=[_ROW],
            tokens=[_TOKEN],
            node_states=[_NODE_STATE_COMPLETED],
            batches=[_BATCH],
        )

        with patch("elspeth.core.landscape.exporter.defaultdict", TrackingDefaultDict):
            records = list(exporter.export_run("run-1"))

        assert [record["record_type"] for record in records] == [
            "run",
            "audit_export_config",
            "auth_event_coverage",
            "operation",
            "row",
            "token",
            "node_state",
            "batch",
            "manifest",
        ]
        empty_sparse_entries = [
            key
            for mapping in TrackingDefaultDict.instances
            for key, value in mapping.items()
            if key in mapping.missing_keys and value == []
        ]
        assert empty_sparse_entries == []


# ===========================================================================
# Artifact records
# ===========================================================================


class TestArtifactRecords:
    """Tests for artifact record serialization."""

    def test_artifact_fields(self) -> None:
        exporter = _make_exporter(artifacts=[_ARTIFACT])
        records = list(exporter.export_run("run-1"))
        arts = [r for r in records if r["record_type"] == "artifact"]
        assert len(arts) == 1
        a = arts[0]
        assert a["artifact_id"] == "art-1"
        assert a["sink_node_id"] == "node-4"
        assert a["artifact_type"] == "csv"
        assert a["content_hash"] == "content-hash"
        assert a["size_bytes"] == 1024
        assert a["created_at"] is not None
        assert isinstance(a["created_at"], str)
        assert a["created_at"] == _DT.isoformat()
        assert a["producer_kind"] == "node_state"
        assert a["produced_by_state_id"] == "state-completed"
        assert a["sink_effect_id"] is None
        assert a["publication_performed"] is True
        assert a["publication_evidence_kind"] == "legacy_returned"

    def test_effect_artifact_fields_are_explicit(self) -> None:
        exporter = _make_exporter(artifacts=[_EFFECT_ARTIFACT])
        record = next(r for r in exporter.export_run("run-1") if r["record_type"] == "artifact")

        assert record["producer_kind"] == "sink_effect"
        assert record["produced_by_state_id"] is None
        assert record["sink_effect_id"] == "effect-1"
        assert record["publication_performed"] is False
        assert record["publication_evidence_kind"] == "virtual"


# ===========================================================================
# Error records
# ===========================================================================


class TestErrorRecords:
    """Tests for source validation and transform error audit records.

    Raw-row minimization (elspeth-384184c6ab): the export is an EXTERNAL,
    optionally-signed artifact, and every other record type already exports
    hashes/refs instead of raw payloads (rows: source_data_hash+ref, node
    states: input/output hashes, routing reasons: reason_ref). The two error
    records were the lone exception — by default they now export row_hash
    only, with raw ``row_data_json`` gated behind the explicit
    ``include_raw_error_rows`` opt-in.
    """

    def test_validation_error_fields(self) -> None:
        exporter = _make_exporter(validation_errors=[_VALIDATION_ERROR])
        records = list(exporter.export_run("run-1"))
        errors = [r for r in records if r["record_type"] == "validation_error"]

        assert len(errors) == 1
        err = errors[0]
        assert err["error_id"] == "verr-1"
        assert err["run_id"] == "run-1"
        assert err["node_id"] == "node-1"
        assert err["source_error_ordinal"] == _VALIDATION_ERROR.source_error_ordinal
        assert err["row_id"] == "row-1"
        assert err["row_hash"] == "validation-row-hash"
        assert err["row_data_json"] is None, "default export must not egress the raw failing row"
        assert err["error"] == "Missing required field amount"
        assert err["schema_mode"] == "fixed"
        assert err["destination"] == "quarantine"
        assert err["created_at"] == _DT.isoformat()
        assert err["violation_type"] == "missing_field"
        assert err["original_field_name"] == "Amount USD"
        assert err["normalized_field_name"] == "amount_usd"
        assert err["expected_type"] == "int"
        assert err["actual_type"] == "missing"

    def test_transform_error_fields(self) -> None:
        exporter = _make_exporter(transform_errors=[_TRANSFORM_ERROR])
        records = list(exporter.export_run("run-1"))
        errors = [r for r in records if r["record_type"] == "transform_error"]

        assert len(errors) == 1
        err = errors[0]
        assert err["error_id"] == "terr-1"
        assert err["run_id"] == "run-1"
        assert err["token_id"] == "tok-1"
        assert err["transform_id"] == "node-2"
        assert err["row_hash"] == "transform-row-hash"
        assert err["row_data_json"] is None, "default export must not egress the raw failing row"
        assert err["error_details_json"] == '{"reason": "test_error", "message": "boom"}'
        assert err["destination"] == "discard"
        assert err["created_at"] == _DT2.isoformat()

    @pytest.mark.parametrize(
        "text",
        [
            None,
            '{"reason":"test_error","reason":"api_error"}',
            '{"reason":"not_a_transform_error_category"}',
            '{"reason":"test_error","__non_canonical__":true}',
            '{"reason":"test_error","detail":{"__evidence_redacted__":"width","path":"/other"}}',
        ],
        ids=["missing", "duplicate", "category", "envelope", "nested-marker"],
    )
    def test_transform_error_refuses_invalid_verdict(self, text: str | None) -> None:
        exporter = _make_exporter(transform_errors=[replace(_TRANSFORM_ERROR, error_details_json=text)])
        with pytest.raises(AuditIntegrityError):
            list(exporter.export_run("run-1"))

    def test_export_preserves_exact_recorded_fallback_text(self) -> None:
        text = (
            '{"__non_canonical__": true, "representation": "unavailable", '
            '"serialization_error": "IntegerDomainError: integer outside JSON range", "reason": "api_error"}'
        )
        exporter = _make_exporter(
            rows=[_ROW],
            tokens=[_TOKEN],
            node_states=[replace(_NODE_STATE_FAILED, error_json=text)],
            transform_errors=[replace(_TRANSFORM_ERROR, error_details_json=text)],
        )
        groups = exporter.export_run_grouped("run-1")
        assert groups["transform_error"][0]["error_details_json"] == text
        assert groups["node_state"][0]["error_json"] == text

    def test_opt_in_restores_raw_error_rows(self) -> None:
        """include_raw_error_rows=True is the explicit operator opt-in for
        raw failing-row triage detail in the export artifact."""
        exporter = _make_exporter(
            validation_errors=[_VALIDATION_ERROR],
            transform_errors=[_TRANSFORM_ERROR],
            include_raw_error_rows=True,
        )
        records = list(exporter.export_run("run-1"))
        validation = next(r for r in records if r["record_type"] == "validation_error")
        transform = next(r for r in records if r["record_type"] == "transform_error")
        assert validation["row_data_json"] == '{"amount": "oops"}'
        assert transform["row_data_json"] == '{"amount": "oops"}'

    def test_constructor_defaults_to_redacted_error_rows(self) -> None:
        db: Any = object()
        with patch("elspeth.core.landscape.exporter.RecorderFactory", autospec=True):
            exporter = LandscapeExporter(db)
        assert exporter._include_raw_error_rows is False


# ===========================================================================
# Record order
# ===========================================================================


class TestRecordOrder:
    """Tests for record yield order in export."""

    def test_collector_group_failure_exports_as_one_group_record(self) -> None:
        read_model = _make_export_read_model()
        read_model._query.collector_group_failures.append(
            SimpleNamespace(
                group_id="group-1",
                collector_node_id="collector-1",
                failure_reason="collector_missing_members",
                recorded_at=datetime(2026, 9, 24, tzinfo=UTC),
            )
        )
        exporter = LandscapeExporter(_fake_landscape_db(), read_model=read_model, compartment_id="test-compartment")
        failures = [record for record in exporter.export_run("run-1") if record["record_type"] == "collector_group_failure"]
        assert failures == [
            {
                "record_type": "collector_group_failure",
                "run_id": "run-1",
                "group_id": "group-1",
                "collector_node_id": "collector-1",
                "failure_reason": "collector_missing_members",
                "recorded_at": "2026-09-24T00:00:00+00:00",
            }
        ]

    def test_order_is_run_secrets_nodes_edges_ops_rows_batches_artifacts(self) -> None:
        """Records should yield in the documented order."""
        exporter = _make_exporter(
            secret_resolutions=[_SECRET],
            nodes=[_NODE],
            edges=[_EDGE],
            operations=[_OPERATION],
            validation_errors=[_VALIDATION_ERROR],
            transform_errors=[_TRANSFORM_ERROR],
            rows=[_ROW],
            tokens=[_TOKEN],
            scheduler_events=[_SCHEDULER_EVENT],
            node_states=[_NODE_STATE_COMPLETED],
            batches=[_BATCH],
            artifacts=[_ARTIFACT],
        )
        records = list(exporter.export_run("run-1"))
        types = [r["record_type"] for r in records]

        # Verify ordering: run first, then cascading types
        assert types[0] == "run"
        run_idx = types.index("run")
        sec_idx = types.index("secret_resolution")
        node_idx = types.index("node")
        edge_idx = types.index("edge")
        op_idx = types.index("operation")
        validation_error_idx = types.index("validation_error")
        transform_error_idx = types.index("transform_error")
        row_idx = types.index("row")
        scheduler_idx = types.index("scheduler_event")
        batch_idx = types.index("batch")
        art_idx = types.index("artifact")

        assert (
            run_idx
            < sec_idx
            < node_idx
            < edge_idx
            < op_idx
            < validation_error_idx
            < transform_error_idx
            < row_idx
            < scheduler_idx
            < batch_idx
            < art_idx
        )


# ===========================================================================
# export_run_grouped
# ===========================================================================


class TestExportRunGrouped:
    """Tests for export_run_grouped — groups records by type."""

    def test_iter_run_records_by_type_yields_record_type_pairs(self) -> None:
        exporter = _make_exporter(
            nodes=[_NODE],
            edges=[_EDGE],
        )

        pairs = list(exporter.iter_run_records_by_type("run-1"))

        assert pairs
        assert pairs[0][0] == "run"
        assert all(record_type == record["record_type"] for record_type, record in pairs)
        assert "node" in {record_type for record_type, _record in pairs}
        assert "edge" in {record_type for record_type, _record in pairs}

    def test_groups_by_record_type(self) -> None:
        exporter = _make_exporter(
            nodes=[_NODE],
            edges=[_EDGE],
        )
        groups = exporter.export_run_grouped("run-1")
        assert "run" in groups
        assert "node" in groups
        assert "edge" in groups
        assert len(groups["run"]) == 1
        assert len(groups["node"]) == 1
        assert len(groups["edge"]) == 1

    def test_returns_regular_dict(self) -> None:
        exporter = _make_exporter()
        groups = exporter.export_run_grouped("run-1")
        assert type(groups) is dict  # Not defaultdict

    def test_signed_grouped_includes_manifest(self) -> None:
        exporter = _make_exporter(signing_key=b"key")
        groups = exporter.export_run_grouped("run-1", sign=True)
        assert "manifest" in groups
        assert len(groups["manifest"]) == 1

    def test_groups_error_records_by_record_type(self) -> None:
        exporter = _make_exporter(
            validation_errors=[_VALIDATION_ERROR],
            transform_errors=[_TRANSFORM_ERROR],
        )
        groups = exporter.export_run_grouped("run-1")

        assert len(groups["validation_error"]) == 1
        assert len(groups["transform_error"]) == 1

    def test_signed_error_records_are_counted_in_manifest(self) -> None:
        exporter = _make_exporter(
            signing_key=b"key",
            validation_errors=[_VALIDATION_ERROR],
            transform_errors=[_TRANSFORM_ERROR],
        )
        groups = exporter.export_run_grouped("run-1", sign=True)

        assert groups["manifest"][0]["record_count"] == 5
        assert "signature" in groups["validation_error"][0]
        assert "signature" in groups["transform_error"][0]


# ===========================================================================
# Full pipeline export
# ===========================================================================


class TestTimestampPreservation:
    """Mutation-killing tests: verify all timestamp fields are preserved (not None) when present.

    Targets 7 surviving AddNot mutants where ``if x`` was flipped to ``if not x``
    in conditional isoformat() calls, causing non-None timestamps to export as None.
    """

    def test_run_started_at_is_not_none(self) -> None:
        """run.started_at present -> exported as ISO string, not None."""
        exporter = _make_exporter()
        records = list(exporter.export_run("run-1"))
        run_rec = records[0]
        assert run_rec["record_type"] == "run"
        assert run_rec["started_at"] is not None
        assert isinstance(run_rec["started_at"], str)
        assert run_rec["started_at"] == _DT.isoformat()

    def test_run_completed_at_is_not_none(self) -> None:
        """run.completed_at present -> exported as ISO string, not None."""
        exporter = _make_exporter()
        records = list(exporter.export_run("run-1"))
        run_rec = records[0]
        assert run_rec["completed_at"] is not None
        assert isinstance(run_rec["completed_at"], str)
        assert run_rec["completed_at"] == _DT2.isoformat()

    def test_operation_started_at_is_not_none(self) -> None:
        """operation.started_at present -> exported as ISO string, not None."""
        exporter = _make_exporter(operations=[_OPERATION])
        records = list(exporter.export_run("run-1"))
        ops = [r for r in records if r["record_type"] == "operation"]
        assert len(ops) == 1
        assert ops[0]["started_at"] is not None
        assert isinstance(ops[0]["started_at"], str)
        assert ops[0]["started_at"] == _DT.isoformat()

    def test_operation_completed_at_is_not_none(self) -> None:
        """operation.completed_at present -> exported as ISO string, not None."""
        exporter = _make_exporter(operations=[_OPERATION])
        records = list(exporter.export_run("run-1"))
        ops = [r for r in records if r["record_type"] == "operation"]
        assert len(ops) == 1
        assert ops[0]["completed_at"] is not None
        assert isinstance(ops[0]["completed_at"], str)
        assert ops[0]["completed_at"] == _DT2.isoformat()

    def test_operation_call_created_at_is_not_none(self) -> None:
        """Operation-parented call.created_at present -> exported as ISO string, not None."""
        exporter = _make_exporter(
            operations=[_OPERATION],
            operation_calls=[_OP_CALL],
        )
        records = list(exporter.export_run("run-1"))
        calls = [r for r in records if r["record_type"] == "call"]
        assert len(calls) == 1
        assert calls[0]["created_at"] is not None
        assert isinstance(calls[0]["created_at"], str)
        assert calls[0]["created_at"] == _DT.isoformat()

    def test_state_call_created_at_is_not_none(self) -> None:
        """State-parented call.created_at present -> exported as ISO string, not None."""
        exporter = _make_exporter(
            rows=[_ROW],
            tokens=[_TOKEN],
            node_states=[_NODE_STATE_COMPLETED],
            state_calls=[_STATE_CALL],
        )
        records = list(exporter.export_run("run-1"))
        calls = [r for r in records if r["record_type"] == "call"]
        assert len(calls) == 1
        assert calls[0]["created_at"] is not None
        assert isinstance(calls[0]["created_at"], str)
        assert calls[0]["created_at"] == _DT.isoformat()

    def test_routing_event_created_at_is_not_none(self) -> None:
        """event.created_at present -> exported as ISO string, not None."""
        exporter = _make_exporter(
            rows=[_ROW],
            tokens=[_TOKEN],
            node_states=[_NODE_STATE_COMPLETED],
            routing_events=[_ROUTING_EVENT],
        )
        records = list(exporter.export_run("run-1"))
        events = [r for r in records if r["record_type"] == "routing_event"]
        assert len(events) == 1
        assert events[0]["created_at"] is not None
        assert isinstance(events[0]["created_at"], str)
        assert events[0]["created_at"] == _DT.isoformat()

    def test_batch_created_at_is_not_none(self) -> None:
        """batch.created_at present -> exported as ISO string, not None."""
        exporter = _make_exporter(batches=[_BATCH])
        records = list(exporter.export_run("run-1"))
        batches = [r for r in records if r["record_type"] == "batch"]
        assert len(batches) == 1
        assert batches[0]["created_at"] is not None
        assert isinstance(batches[0]["created_at"], str)
        assert batches[0]["created_at"] == _DT.isoformat()

    def test_batch_completed_at_is_not_none(self) -> None:
        """batch.completed_at present -> exported as ISO string, not None."""
        exporter = _make_exporter(batches=[_BATCH])
        records = list(exporter.export_run("run-1"))
        batches = [r for r in records if r["record_type"] == "batch"]
        assert len(batches) == 1
        assert batches[0]["completed_at"] is not None
        assert isinstance(batches[0]["completed_at"], str)
        assert batches[0]["completed_at"] == _DT2.isoformat()

    def test_all_timestamps_present_in_full_export(self) -> None:
        """Comprehensive check: every timestamp field across all record types is non-None."""
        exporter = _make_exporter(
            secret_resolutions=[_SECRET],
            nodes=[_NODE],
            edges=[_EDGE],
            operations=[_OPERATION],
            operation_calls=[_OP_CALL],
            validation_errors=[_VALIDATION_ERROR],
            transform_errors=[_TRANSFORM_ERROR],
            rows=[_ROW],
            tokens=[_TOKEN],
            token_parents=[_TOKEN_PARENT],
            token_outcomes=[_TOKEN_OUTCOME],
            scheduler_events=[_SCHEDULER_EVENT],
            node_states=[_NODE_STATE_COMPLETED],
            routing_events=[_ROUTING_EVENT],
            state_calls=[_STATE_CALL],
            batches=[_BATCH],
            batch_members=[_BATCH_MEMBER],
            artifacts=[_ARTIFACT],
        )
        records = list(exporter.export_run("run-1"))

        # Map of record_type -> timestamp fields that must be non-None
        expected_timestamps: dict[str, list[str]] = {
            "run": ["started_at", "completed_at"],
            "node": ["registered_at"],
            "edge": ["created_at"],
            "operation": ["started_at", "completed_at"],
            "row": ["created_at"],
            "token": ["created_at"],
            "scheduler_event": ["recorded_at"],
            "routing_event": ["created_at"],
            "batch": ["created_at", "completed_at"],
            "artifact": ["created_at"],
        }
        # Both call records (operation-parented and state-parented) have created_at
        call_records = [r for r in records if r["record_type"] == "call"]
        assert len(call_records) == 2
        for call_rec in call_records:
            assert call_rec["created_at"] is not None, f"call {call_rec['call_id']} has created_at=None"
            assert isinstance(call_rec["created_at"], str)

        for record_type, fields in expected_timestamps.items():
            type_records = [r for r in records if r["record_type"] == record_type]
            assert len(type_records) >= 1, f"No {record_type} records found"
            for rec in type_records:
                for field_name in fields:
                    assert rec[field_name] is not None, f"{record_type}.{field_name} is None — timestamp not preserved"
                    assert isinstance(rec[field_name], str), f"{record_type}.{field_name} is {type(rec[field_name])}, expected str"


class TestFullPipelineExport:
    """Integration-style test for a complete pipeline export."""

    def test_full_pipeline_all_record_types(self) -> None:
        """A pipeline with all record types exports correctly."""
        exporter = _make_exporter(
            secret_resolutions=[_SECRET],
            nodes=[_NODE],
            edges=[_EDGE],
            operations=[_OPERATION],
            operation_calls=[_OP_CALL],
            validation_errors=[_VALIDATION_ERROR],
            transform_errors=[_TRANSFORM_ERROR],
            rows=[_ROW],
            tokens=[_TOKEN],
            token_parents=[_TOKEN_PARENT],
            token_outcomes=[_TOKEN_OUTCOME],
            scheduler_events=[_SCHEDULER_EVENT],
            node_states=[_NODE_STATE_COMPLETED],
            routing_events=[_ROUTING_EVENT],
            state_calls=[_STATE_CALL],
            batches=[_BATCH],
            batch_members=[_BATCH_MEMBER],
            artifacts=[_ARTIFACT],
        )

        records = list(exporter.export_run("run-1"))
        type_counts: dict[str, int] = {}
        for r in records:
            rt = r["record_type"]
            type_counts[rt] = type_counts.get(rt, 0) + 1

        assert type_counts == {
            "run": 1,
            "audit_export_config": 1,
            "auth_event_coverage": 1,
            "secret_resolution": 1,
            "node": 1,
            "edge": 1,
            "operation": 1,
            "validation_error": 1,
            "transform_error": 1,
            "call": 2,  # 1 operation call + 1 state call
            "row": 1,
            "token": 1,
            "token_parent": 1,
            "token_outcome": 1,
            "scheduler_event": 1,
            "node_state": 1,
            "routing_event": 1,
            "batch": 1,
            "batch_member": 1,
            "artifact": 1,
            "manifest": 1,
        }

    def test_export_stream_identical_across_row_batch_sizes(self) -> None:
        """elspeth-3ae79a4775: row batching must not change the record stream."""
        row_2 = Row(
            row_id="row-2",
            run_id="run-1",
            source_node_id="node-1",
            row_index=1,
            source_row_index=1,
            ingest_sequence=1,
            source_read_ordinal=recorded_read_ordinal(),
            source_data_hash="data-hash-2",
            created_at=_DT2,
        )
        token_2 = Token(
            token_id="tok-2",
            row_id="row-2",
            created_at=_DT2,
            run_id="run-1",
            join_group_id=None,
            step_in_pipeline=0,
        )
        kwargs: dict[str, Any] = {
            "rows": [_ROW, row_2],
            "tokens": [_TOKEN, token_2],
            "token_parents": [_TOKEN_PARENT],
            "token_outcomes": [_TOKEN_OUTCOME],
            "scheduler_events": [_SCHEDULER_EVENT],
            "node_states": [_NODE_STATE_COMPLETED],
            "routing_events": [_ROUTING_EVENT],
            "state_calls": [_STATE_CALL],
        }
        baseline = list(_make_exporter(**kwargs).export_run("run-1"))
        assert [r["record_type"] for r in baseline].count("row") == 2

        for batch_size in (1, 2, 3):
            records = list(_make_exporter(**kwargs, row_batch_size=batch_size).export_run("run-1"))
            assert records == baseline, f"row_batch_size={batch_size} changed the export stream"


# ===========================================================================
# Stored canonical settings/config read back to the hashed value
# ===========================================================================


class TestExportReadsStoredCanonicalJson:
    """The exported settings/config are the values that were hashed.

    RFC 8785 prints an integral double in [2**53, 1e21) in integer notation
    (``1e17`` -> ``100000000000000000``). A plain ``json.loads`` reads that
    back as an ``int`` -- a different value from the hashed double, and one
    the canonical encoder itself refuses when the record is signed.
    """

    _BIG = 1e17

    def _export(self, *, sign: bool) -> list[dict[str, Any]]:
        from elspeth.contracts.schema import SchemaConfig
        from tests.fixtures.landscape import leader_coordination_token, make_factory, make_landscape_db

        db = make_landscape_db()
        factory = make_factory(db)
        factory.run_lifecycle.begin_run(
            config={"threshold": self._BIG},
            canonical_version="v1",
            run_id="run-1",
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, "run-1"),
            plugin_name="csv",
            node_type=NodeType.SOURCE,
            plugin_version="1.0.0",
            config={"path": "in.csv", "limit": self._BIG},
            schema_config=SchemaConfig.from_dict({"mode": "observed"}),
        )
        factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader_coordination_token(factory, "run-1"))
        exporter = LandscapeExporter(
            db,
            signing_key=b"test-key" if sign else None,
            signer_key_id="test-signer-v1" if sign else None,
            compartment_id="test-compartment",
        )
        return list(exporter.export_run("run-1", sign=sign))

    def test_settings_and_node_config_float_beyond_2_53_read_back_as_the_same_double(self) -> None:
        records = self._export(sign=False)
        threshold = records[0]["settings"]["threshold"]
        node_config = next(r for r in records if r["record_type"] == "node")["config"]
        assert type(threshold) is float
        assert threshold == self._BIG
        assert type(node_config["limit"]) is float
        assert node_config["limit"] == self._BIG

    def test_signed_export_of_float_beyond_2_53_settings_completes(self) -> None:
        records = self._export(sign=True)
        assert records[-1]["record_type"] == "manifest"
        assert all("signature" in record for record in records)
        assert records[0]["settings"]["threshold"] == self._BIG


class TestExportReadsFingerprintedTelemetrySettings:
    def test_run_settings_and_export_hold_nested_header_fingerprints(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.contracts.hashing import canonical_json_loads
        from elspeth.core.config import ElspethSettings, resolve_config
        from tests.fixtures.landscape import leader_coordination_token, make_factory, make_landscape_db

        values = ("invented-route-value", "invented-workload-value")
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key")
        settings = ElspethSettings.model_validate(
            {
                "sources": {"primary": {"plugin": "csv_source", "on_success": "output"}},
                "sinks": {"output": {"plugin": "csv_sink", "on_write_failure": "discard"}},
                "telemetry": {
                    "exporters": [
                        {
                            "name": "otlp",
                            "options": {
                                "endpoint": "https://telemetry.example.test:4317",
                                "headers": {"x-invented-route": values[0], "x-invented-workload": values[1]},
                            },
                        }
                    ]
                },
            }
        )
        resolved = resolve_config(settings)
        db = make_landscape_db()
        factory = make_factory(db)
        run = factory.run_lifecycle.begin_run(config=resolved, canonical_version="v1", run_id="run-1")
        stored = canonical_json_loads(run.settings_json)
        factory.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader_coordination_token(factory, "run-1"))
        exported = next(LandscapeExporter(db, compartment_id="test-compartment").export_run("run-1"))["settings"]

        for recorded in (resolved, stored, exported):
            headers = recorded["telemetry"]["exporters"][0]["options"]["headers"]
            assert set(headers) == {"x-invented-route_fingerprint", "x-invented-workload_fingerprint"}
            assert all(value not in repr(recorded) for value in values)
