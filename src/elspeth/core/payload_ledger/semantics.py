"""Classify physical reference fields against Landscape metadata."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from sqlalchemy import MetaData, String

from elspeth.contracts.payload_identity import PayloadLedgerError


class PayloadEvidenceError(PayloadLedgerError):
    """A retained record has incomplete or inconsistent payload evidence."""


class FieldRole(StrEnum):
    SOURCE = "source"
    TOKEN = "token"
    INPUT = "operation_input"
    OUTPUT = "operation_output"
    REQUEST = "request"
    RESPONSE = "response"
    ROUTING = "routing_reason"
    AGGREGATION = "aggregation_output"
    COALESCE = "coalesce_recovery"
    SINK_MEMBER = "sink_member"
    EXPORT = "export_store"
    ENVELOPE = "embedded_dependencies"
    LEDGER = "ledger_evidence"
    OTHER = "not_a_payload_reference"


@dataclass(frozen=True, slots=True)
class LandscapeField:
    role: FieldRole
    width: int | None


LANDSCAPE_FIELDS: Mapping[str, LandscapeField] = MappingProxyType(
    {
        "rows.source_data_ref": LandscapeField(FieldRole.SOURCE, 256),
        "tokens.token_data_ref": LandscapeField(FieldRole.TOKEN, 64),
        "operations.input_data_ref": LandscapeField(FieldRole.INPUT, 256),
        "operations.output_data_ref": LandscapeField(FieldRole.OUTPUT, 256),
        "calls.request_ref": LandscapeField(FieldRole.REQUEST, 256),
        "calls.response_ref": LandscapeField(FieldRole.RESPONSE, 256),
        "routing_events.reason_ref": LandscapeField(FieldRole.ROUTING, 256),
        "aggregation_result_outputs.token_data_ref": LandscapeField(FieldRole.AGGREGATION, 64),
        "coalesce_effects.expected_token_data_ref": LandscapeField(FieldRole.COALESCE, 64),
        "sink_effect_members.payload_hash": LandscapeField(FieldRole.SINK_MEMBER, 64),
        "audit_export_snapshots.signed_manifest_ref": LandscapeField(FieldRole.EXPORT, 71),
        "audit_export_snapshot_chunks.content_ref": LandscapeField(FieldRole.EXPORT, 71),
    }
)

# Embedded references use the producer's typed manifest. A JSON value is
# never independently interpreted as a collection of parent addresses.
_ENVELOPES = frozenset(
    {
        "runs.payload_inputs_json",
        "node_states.success_reason_json",
        "token_work_items.row_payload_json",
    }
)
_LEDGER_KEYS = frozenset({"payload_uses.digest", "payload_refusals.digest", "payload_grants.grant_hash"})


def classify_landscape_fields(
    model: MetaData,
    *,
    other_text: Mapping[str, tuple[str, ...]],
) -> Mapping[str, LandscapeField]:
    """Compare the explicit partition against every live String, including Text."""
    live = {
        f"{table.name}.{column.name}": column.type.length
        for table in model.tables.values()
        for column in table.columns
        if isinstance(column.type, String)
    }
    reviewed = dict(LANDSCAPE_FIELDS)
    for table_name, names in other_text.items():
        for name in names:
            key = f"{table_name}.{name}"
            if key in reviewed or key not in live:
                raise PayloadEvidenceError(f"Duplicate or absent Landscape field: {key}")
            role = FieldRole.ENVELOPE if key in _ENVELOPES else FieldRole.OTHER
            reviewed[key] = LandscapeField(FieldRole.LEDGER, 64) if key in _LEDGER_KEYS else LandscapeField(role, live[key])
    if live.keys() != reviewed.keys() or not live.keys() >= (_LEDGER_KEYS | _ENVELOPES):
        raise PayloadEvidenceError(f"Unclassified or obsolete Landscape fields: {sorted(live.keys() ^ reviewed.keys())}")
    for key, spec in reviewed.items():
        if live[key] != spec.width:
            raise PayloadEvidenceError(f"Unexpected Landscape reference width: {key}")
    return MappingProxyType(reviewed)
