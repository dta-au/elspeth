"""What the earlier effects of one output left at its target."""

from __future__ import annotations

import json
from typing import Final

from sqlalchemy import and_, select
from sqlalchemy.engine import Connection

from elspeth.contracts.hashing import canonical_json_loads
from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.sink_effects import (
    SinkEffectDescriptorMode,
    SinkEffectInputKind,
    SinkEffectInspectionMode,
    SinkEffectPlan,
    SinkEffectState,
)
from elspeth.core.landscape.errors import LandscapeRecordError, SinkEffectPredecessorOpenError
from elspeth.core.landscape.schema import artifacts_table, sink_effects_table

_PREDECESSOR: Final = select(
    sink_effects_table.c.state,
    sink_effects_table.c.plan_json,
    sink_effects_table.c.predecessor_effect_id,
    artifacts_table.c.artifact_id,
    artifacts_table.c.publication_performed,
    artifacts_table.c.artifact_type,
    artifacts_table.c.path_or_uri,
    artifacts_table.c.content_hash,
    artifacts_table.c.size_bytes,
).select_from(
    sink_effects_table.outerjoin(
        artifacts_table,
        and_(
            artifacts_table.c.artifact_id == sink_effects_table.c.artifact_id,
            artifacts_table.c.sink_effect_id == sink_effects_table.c.effect_id,
        ),
    )
)


def decode_sink_effect_plan(plan_json: str | None) -> SinkEffectPlan:
    """Read the durable plan of an effect back, exactly as its writer stored it."""
    if plan_json is None:
        raise LandscapeRecordError("prepared sink effect is missing its durable plan")
    try:
        payload = canonical_json_loads(plan_json)
    except (TypeError, json.JSONDecodeError) as exc:
        raise LandscapeRecordError("prepared sink effect has invalid durable plan JSON") from exc
    if type(payload) is not dict:
        raise LandscapeRecordError("prepared sink effect durable plan must be an object")
    try:
        descriptor_payload = payload["expected_descriptor"]
        descriptor: ArtifactDescriptor | None
        if descriptor_payload is None:
            descriptor = None
        elif type(descriptor_payload) is dict:
            descriptor = ArtifactDescriptor(
                artifact_type=descriptor_payload["artifact_type"],
                path_or_uri=descriptor_payload["path_or_uri"],
                content_hash=descriptor_payload["content_hash"],
                size_bytes=descriptor_payload["size_bytes"],
                metadata=descriptor_payload["metadata"],
            )
        else:
            raise LandscapeRecordError("prepared sink effect durable descriptor is invalid")
        return SinkEffectPlan(
            effect_id=payload["effect_id"],
            protocol_version=payload["protocol_version"],
            input_kind=SinkEffectInputKind(payload["input_kind"]),
            descriptor_mode=SinkEffectDescriptorMode(payload["descriptor_mode"]),
            inspection_mode=SinkEffectInspectionMode(payload["inspection_mode"]),
            target=payload["target"],
            plan_hash=payload["plan_hash"],
            payload_hash=payload["payload_hash"],
            expected_descriptor=descriptor,
            safe_evidence=payload["safe_evidence"],
        )
    except LandscapeRecordError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise LandscapeRecordError("prepared sink effect durable plan is incomplete or divergent") from exc


def published_before(conn: Connection, *, effect_id: str, predecessor_effect_id: str | None) -> ArtifactDescriptor | None:
    """Return what the latest earlier effect that published left at the target; None if none of them did.

    Having a predecessor is not the same: an effect whose rows were all
    refused is part of the chain too, and it leaves the target as it was.
    The answer needs every effect up to that one to be finished, so an open
    one, also one whose outcome is unknown, raises.
    """
    seen = {effect_id}
    while predecessor_effect_id is not None:
        if predecessor_effect_id in seen:
            raise LandscapeRecordError("sink effect predecessor chain is cyclic")
        seen.add(predecessor_effect_id)
        row = conn.execute(_PREDECESSOR.where(sink_effects_table.c.effect_id == predecessor_effect_id)).one_or_none()
        if row is None:
            raise LandscapeRecordError("sink effect predecessor disappeared")
        if row.state != SinkEffectState.FINALIZED.value:
            raise SinkEffectPredecessorOpenError(f"sink effect {effect_id} is waiting for predecessor {predecessor_effect_id}")
        if row.artifact_id is None:
            raise LandscapeRecordError("finalized sink effect predecessor is missing its artifact")
        if not row.publication_performed:
            evidence = decode_sink_effect_plan(row.plan_json).safe_evidence
            # The plan of a finalized effect without a publication names its
            # publication_kind by contract, so absence is audit corruption.
            if "publication_kind" not in evidence:
                raise LandscapeRecordError("finalized no-publication sink effect predecessor is missing publication evidence")
            if evidence["publication_kind"] != "reaffirmed":
                # A virtual or inherited predecessor did not establish new
                # remote identity: walk back to the most recent real
                # publication in the stream (elspeth-fac5260c6a).
                predecessor_effect_id = row.predecessor_effect_id
                continue
            # Reaffirmation performed no write, but its durable plan proved
            # that these exact descriptor bytes already occupied the target.
            # Preserve that verified descriptor as successor lineage;
            # inspection will still fence against later tampering.
        if row.artifact_type not in {"file", "database", "webhook"}:
            raise LandscapeRecordError("finalized sink effect predecessor has an invalid artifact type")
        return ArtifactDescriptor(
            artifact_type=row.artifact_type,
            path_or_uri=row.path_or_uri,
            content_hash=row.content_hash,
            size_bytes=row.size_bytes,
        )
    return None


__all__ = ["decode_sink_effect_plan", "published_before"]
