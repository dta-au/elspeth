"""Closed durable codecs for successful sink-effect provider results."""

from __future__ import annotations

import json
from collections.abc import Mapping

from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json_loads
from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.sink_effects import (
    SINK_EFFECT_COMMIT_RESULT_SCHEMA,
    SINK_EFFECT_RECONCILE_RESULT_SCHEMA_V1,
    SINK_EFFECT_RECONCILE_RESULT_SCHEMA_V2,
    SinkEffectAttemptAction,
    SinkEffectCommitResult,
    SinkEffectInspection,
    SinkEffectInspectionMode,
    SinkEffectReconcileKind,
    SinkEffectReconcileResult,
    sink_effect_returned_result_body,
)
from elspeth.core.landscape.errors import LandscapeRecordError

SinkEffectReturnedResult = SinkEffectInspection | SinkEffectCommitResult | SinkEffectReconcileResult


def _load_descriptor(value: object) -> ArtifactDescriptor | None:
    if value is None:
        return None
    if type(value) is not dict:
        raise LandscapeRecordError("sink effect returned descriptor must be an object or null")
    try:
        return ArtifactDescriptor(
            artifact_type=value["artifact_type"],
            path_or_uri=value["path_or_uri"],
            content_hash=value["content_hash"],
            size_bytes=value["size_bytes"],
            metadata=value["metadata"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise LandscapeRecordError("sink effect returned descriptor is incomplete or divergent") from exc


def encode_sink_effect_returned_result(result: SinkEffectReturnedResult) -> Mapping[str, object]:
    """Encode one exact provider return into its durable closed envelope."""
    if type(result) is SinkEffectInspection:
        return {
            "evidence": deep_thaw(result.evidence),
            "mode": result.mode.value,
            "reference": result.reference,
            "schema": "sink-effect-inspection-result-v1",
        }
    # The commit and reconcile records are the shared body (which the result
    # constructors already bounded) plus the top-level ordinal lists.
    if type(result) is SinkEffectCommitResult:
        payload = sink_effect_returned_result_body(result, schema=SINK_EFFECT_COMMIT_RESULT_SCHEMA)
        payload["accepted_ordinals"] = list(result.accepted_ordinals)
        payload["diverted_ordinals"] = list(result.diverted_ordinals)
        return payload
    if type(result) is SinkEffectReconcileResult:
        if result.accepted_ordinals is not None and result.diverted_ordinals is not None:
            payload = sink_effect_returned_result_body(result, schema=SINK_EFFECT_RECONCILE_RESULT_SCHEMA_V2, kind=result.kind)
            payload["accepted_ordinals"] = list(result.accepted_ordinals)
            payload["diverted_ordinals"] = list(result.diverted_ordinals)
            return payload
        return sink_effect_returned_result_body(result, schema=SINK_EFFECT_RECONCILE_RESULT_SCHEMA_V1, kind=result.kind)
    raise TypeError("result must be a closed sink-effect returned result")


def decode_sink_effect_returned_result(
    action: SinkEffectAttemptAction,
    evidence_json: str,
) -> SinkEffectReturnedResult:
    """Decode and validate one durable provider-return envelope."""
    try:
        # The envelope was written by canonical_json; read it with its inverse.
        # A plain json.loads turns an integral double of 2**53 or more into a
        # different int, which the result constructors then refuse (or, for a
        # descriptor read before they bounded it, silently keep).
        payload = canonical_json_loads(evidence_json)
    except (TypeError, json.JSONDecodeError) as exc:
        raise LandscapeRecordError("sink effect returned attempt has invalid result JSON") from exc
    if type(payload) is not dict or "evidence" not in payload or type(payload["evidence"]) is not dict:
        raise LandscapeRecordError("sink effect returned attempt must contain exact evidence")
    evidence = payload["evidence"]
    try:
        if action is SinkEffectAttemptAction.INSPECT:
            if set(payload) != {"evidence", "mode", "reference", "schema"} or payload["schema"] != "sink-effect-inspection-result-v1":
                raise LandscapeRecordError("sink effect inspect result envelope is divergent")
            return SinkEffectInspection(
                mode=SinkEffectInspectionMode(payload["mode"]),
                reference=payload["reference"],
                evidence=evidence,
            )
        if action is SinkEffectAttemptAction.COMMIT:
            if (
                set(payload) != {"accepted_ordinals", "descriptor", "diverted_ordinals", "evidence", "schema"}
                or payload["schema"] != SINK_EFFECT_COMMIT_RESULT_SCHEMA
            ):
                raise LandscapeRecordError("sink effect commit result envelope is divergent")
            descriptor = _load_descriptor(payload["descriptor"])
            if descriptor is None:
                raise LandscapeRecordError("sink effect commit result requires a descriptor")
            return SinkEffectCommitResult(
                descriptor=descriptor,
                evidence=evidence,
                accepted_ordinals=payload["accepted_ordinals"],
                diverted_ordinals=payload["diverted_ordinals"],
            )
        v1_fields = {"descriptor", "evidence", "kind", "schema"}
        v2_fields = {*v1_fields, "accepted_ordinals", "diverted_ordinals"}
        if not (
            (set(payload) == v1_fields and payload["schema"] == SINK_EFFECT_RECONCILE_RESULT_SCHEMA_V1)
            or (set(payload) == v2_fields and payload["schema"] == SINK_EFFECT_RECONCILE_RESULT_SCHEMA_V2)
        ):
            raise LandscapeRecordError("sink effect reconcile result envelope is divergent")
        if set(payload) == v2_fields:
            accepted_ordinals = payload["accepted_ordinals"]
            diverted_ordinals = payload["diverted_ordinals"]
        else:
            accepted_ordinals = None
            diverted_ordinals = None
        return SinkEffectReconcileResult(
            kind=SinkEffectReconcileKind(payload["kind"]),
            descriptor=_load_descriptor(payload["descriptor"]),
            evidence=evidence,
            accepted_ordinals=accepted_ordinals,
            diverted_ordinals=diverted_ordinals,
        )
    except (KeyError, TypeError, ValueError) as exc:
        # LandscapeRecordError descends from AuditIntegrityError, which descends
        # straight from Exception — never from KeyError/TypeError/ValueError — so
        # the envelope refusals raised inside this block (and by _load_descriptor)
        # propagate past this handler already carrying their own message. Only a
        # genuine shape fault from the payload reaches here.
        raise LandscapeRecordError("sink effect returned attempt result is incomplete or divergent") from exc


__all__ = [
    "SinkEffectReturnedResult",
    "decode_sink_effect_returned_result",
    "encode_sink_effect_returned_result",
]
