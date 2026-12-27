"""Bounded Landscape columns must hold the full vocabulary of their writers."""

from enum import Enum
from typing import Literal, get_args, get_origin, get_type_hints

import pytest
from sqlalchemy import Column, String

from elspeth.contracts import audit, auth, enums, sink_effects
from elspeth.contracts.contract_records import ValidationErrorWithContract
from elspeth.contracts.payload_identity import PayloadHolderKind, PayloadRunMode
from elspeth.contracts.pending_decision import PendingDecisionKind
from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.landscape import schema
from elspeth.core.landscape.run_start_admission import RunStartAdmissionState
from elspeth.core.payload_ledger.effects import StorageProfile
from elspeth.core.schema_identity import SchemaStoreKind

_COLUMNS = (
    (schema.schema_identity_table.c.store_kind, SchemaStoreKind),
    (schema.payload_namespaces_table.c.state, schema.PayloadProvisioningState),
    (schema.payload_epochs_table.c.storage, StorageProfile),
    (schema.payload_epochs_table.c.state, schema.PayloadEpochState),
    (schema.payload_digests_table.c.state, schema.PayloadDigestState),
    (schema.payload_audit_events_table.c.event_kind, schema.PayloadAuditEventKind),
    (schema.payload_quarantine_table.c.original_kind, schema.PayloadAuditEventKind),
    (schema.payload_quarantine_table.c.repair_kind, schema.PayloadAuditEventKind),
    (schema.payload_quarantine_table.c.clearance_kind, schema.PayloadAuditEventKind),
    (schema.payload_holders_table.c.kind, PayloadHolderKind),
    (schema.payload_holders_table.c.state, schema.PayloadHolderState),
    (schema.payload_attempts_table.c.kind, PayloadHolderKind),
    (schema.payload_attempts_table.c.state, schema.PayloadAttemptState),
    (schema.payload_claims_table.c.kind, PayloadHolderKind),
    (schema.payload_claims_table.c.state, schema.PayloadClaimState),
    (schema.payload_retirements_table.c.kind, PayloadHolderKind),
    (schema.payload_retirements_table.c.state, schema.PayloadDueState),
    (schema.payload_publications_table.c.kind, PayloadHolderKind),
    (schema.payload_obligations_table.c.kind, PayloadHolderKind),
    (schema.payload_declarations_table.c.kind, schema.PayloadDeclarationKind),
    (schema.payload_edges_table.c.role, schema.PayloadEdgeRole),
    (schema.payload_work_table.c.kind, schema.PayloadWorkKind),
    (schema.payload_work_table.c.state, schema.PayloadWorkState),
    (schema.payload_members_table.c.state, schema.PayloadMemberState),
    (schema.payload_reservations_table.c.origin, schema.PayloadReservationOrigin),
    (schema.payload_reservations_table.c.state, schema.PayloadReservationState),
    (schema.payload_permits_table.c.state, schema.PayloadPermitState),
    (schema.payload_grants_table.c.kind, PayloadHolderKind),
    (schema.payload_pins_table.c.kind, PayloadHolderKind),
    (schema.runs_table.c.run_mode, enums.RunMode),
    (schema.runs_table.c.reproducibility_grade, enums.ReproducibilityGrade),
    (schema.runs_table.c.payload_holder_kind, PayloadHolderKind),
    (schema.runs_table.c.payload_mode, PayloadRunMode),
    (schema.runs_table.c.status, enums.RunStatus),
    (schema.runs_table.c.export_status, enums.ExportStatus),
    (schema.runs_table.c.export_format, sink_effects.AuditExportFormat),
    (schema.run_start_admissions_table.c.state, RunStartAdmissionState),
    (schema.run_attributions_table.c.auth_provider_type, auth.AuthProviderType),
    (schema.run_sources_table.c.lifecycle_state, schema.RunSourceLifecycleState),
    (schema.nodes_table.c.node_type, enums.NodeType),
    (schema.nodes_table.c.determinism, enums.Determinism),
    (schema.nodes_table.c.schema_mode, get_type_hints(SchemaConfig)["mode"]),
    (schema.edges_table.c.default_mode, enums.RoutingMode),
    (schema.token_outcomes_table.c.outcome, enums.TerminalOutcome),
    (schema.token_outcomes_table.c.path, enums.TerminalPath),
    (schema.token_work_items_table.c.status, TokenWorkStatus),
    (schema.token_work_items_table.c.pending_outcome, enums.TerminalOutcome),
    (schema.token_work_items_table.c.pending_path, enums.TerminalPath),
    (schema.token_work_items_table.c.pending_decision_kind, PendingDecisionKind),
    (schema.scheduler_events_table.c.event_type, SchedulerEventType),
    (schema.scheduler_events_table.c.from_status, TokenWorkStatus),
    (schema.scheduler_events_table.c.to_status, TokenWorkStatus),
    (schema.token_lineage_frames_table.c.kind, enums.FrameKind),
    (schema.group_records_table.c.kind, enums.FrameKind),
    (schema.collector_group_failures_table.c.failure_reason, enums.CollectorGroupFailureReason),
    (schema.group_losses_table.c.reason, enums.GroupSettlementReason),
    (schema.node_states_table.c.status, enums.NodeStateStatus),
    (schema.audit_export_snapshots_table.c.source_status, enums.RunStatus),
    (schema.audit_export_snapshots_table.c.export_format, sink_effects.AuditExportFormat),
    (schema.audit_export_snapshots_table.c.signing_mode, sink_effects.AuditExportSigningMode),
    (schema.sink_effects_table.c.role, sink_effects.SinkEffectRole),
    (schema.sink_effects_table.c.state, sink_effects.SinkEffectState),
    (schema.sink_effects_table.c.input_kind, sink_effects.SinkEffectInputKind),
    (schema.sink_effects_table.c.inspection_mode, sink_effects.SinkEffectInspectionMode),
    (schema.sink_effects_table.c.descriptor_mode, sink_effects.SinkEffectDescriptorMode),
    (schema.sink_effects_table.c.reconcile_kind, sink_effects.SinkEffectReconcileKind),
    (schema.sink_effects_table.c.publication_evidence_kind, audit.ArtifactPublicationEvidenceKind.__value__),
    (schema.sink_effect_members_table.c.input_kind, sink_effects.SinkEffectInputKind),
    (schema.sink_effect_members_table.c.role, sink_effects.SinkEffectRole),
    (
        schema.sink_effect_members_table.c.prepared_disposition,
        get_args(get_type_hints(audit.SinkEffectMemberRecord)["prepared_disposition"])[0],
    ),
    (schema.sink_effect_members_table.c.member_state, sink_effects.SinkEffectState),
    (schema.sink_effect_export_snapshots_table.c.input_kind, sink_effects.SinkEffectInputKind),
    (schema.sink_effect_attempts_table.c.action, sink_effects.SinkEffectAttemptAction),
    (schema.sink_effect_attempts_table.c.call_kind, enums.CallType),
    (schema.sink_effect_attempts_table.c.state, sink_effects.SinkEffectAttemptState),
    (schema.operations_table.c.operation_type, audit.OperationType.__value__),
    (schema.operations_table.c.status, get_type_hints(audit.Operation)["status"]),
    (schema.calls_table.c.call_type, enums.CallType),
    (schema.calls_table.c.status, enums.CallStatus),
    (schema.artifacts_table.c.publication_evidence_kind, audit.ArtifactPublicationEvidenceKind.__value__),
    (schema.routing_events_table.c.mode, enums.RoutingMode),
    (schema.batches_table.c.trigger_type, enums.TriggerType),
    (schema.batches_table.c.status, enums.BatchStatus),
    (schema.aggregation_results_table.c.output_mode, enums.OutputMode),
    (schema.aggregation_result_members_table.c.action, enums.AggregationMemberAction),
    (schema.validation_errors_table.c.schema_mode, audit.ValidationErrorSchemaMode),
    (schema.validation_errors_table.c.violation_type, get_type_hints(ValidationErrorWithContract)["violation_type"]),
    (schema.auth_events_table.c.event_type, auth.AuthAuditEventType),
    (schema.auth_events_table.c.outcome, auth.AuthAuditOutcome),
    (schema.auth_events_table.c.provider, auth.AuthProviderType),
)


@pytest.mark.parametrize(("column", "domain"), _COLUMNS, ids=[str(column) for column, _ in _COLUMNS])
def test_audit_column_fits_all_values(column: Column[str], domain: object) -> None:
    assert isinstance(column.type, String)
    width = column.type.length
    assert width is not None
    if isinstance(domain, type) and issubclass(domain, Enum):
        values = tuple(member.value for member in domain)
    else:
        assert get_origin(domain) is Literal
        values = get_args(domain)
    assert values
    for value in values:
        assert isinstance(value, str)
        assert len(value) <= width, f"{column} cannot hold {value!r} ({len(value)} > {width})"
