"""The record that an output refused rows its source had rejected, before the output saw them.

A row that goes to the output's fallback must name the effect that refused it.
These rows do not fit what the output declares, so they cannot be part of an
effect that writes. They get their own effect, which publishes nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from hashlib import sha256
from typing import Literal, cast

from elspeth.contracts.enums import CallType
from elspeth.contracts.errors import OrchestrationInvariantError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.results import ArtifactDescriptor
from elspeth.contracts.sink_effects import (
    SINK_EFFECT_PROTOCOL_VERSION,
    RestrictedSinkEffectContext,
    SinkEffectCommitResult,
    SinkEffectDescriptorMode,
    SinkEffectInspection,
    SinkEffectInspectionMode,
    SinkEffectInspectionRequest,
    SinkEffectPipelineMembersInput,
    SinkEffectPlan,
    SinkEffectPrepareRequest,
    SinkEffectReconcileResult,
)


class RefusedRowsEffect:
    """Finalize members as diverted, each with its recorded reason, without external publication."""

    effect_call_type = CallType.FILESYSTEM

    def __init__(self, *, sink_node_id: str, hashes_by_token: Mapping[str, tuple[str, str]]) -> None:
        """``hashes_by_token`` holds the reason hash and the error hash of every refused token."""
        self._sink_node_id = sink_node_id
        self._hashes_by_token = hashes_by_token

    def inspect_effect(self, request: SinkEffectInspectionRequest, ctx: RestrictedSinkEffectContext) -> SinkEffectInspection:
        del ctx
        predecessor = request.predecessor_descriptor
        return SinkEffectInspection(
            mode=SinkEffectInspectionMode.NO_INSPECTION_REQUIRED,
            reference="refused-rows:v1",
            evidence={
                "schema": "refused-rows-inspection-v1",
                "predecessor": None
                if predecessor is None
                else {
                    "artifact_type": predecessor.artifact_type,
                    "content_hash": predecessor.content_hash,
                    "path_or_uri": predecessor.path_or_uri,
                    "size_bytes": predecessor.size_bytes,
                },
            },
        )

    def prepare_effect(self, request: SinkEffectPrepareRequest, ctx: RestrictedSinkEffectContext) -> SinkEffectPlan:
        if type(request.effect_input) is not SinkEffectPipelineMembersInput:
            raise OrchestrationInvariantError("refused rows require pipeline members")
        members = request.effect_input.members
        attribution = []
        for member in members:
            if member.token_id not in self._hashes_by_token:
                raise OrchestrationInvariantError("an effect of refused rows holds a row that its output did not refuse")
            reason_hash, error_hash = self._hashes_by_token[member.token_id]
            attribution.append({"ordinal": member.ordinal, "reason_hash": reason_hash, "error_hash": error_hash})
        predecessor = cast("Mapping[str, object] | None", request.inspection.evidence["predecessor"])
        if predecessor is None:
            publication_kind = "virtual"
            descriptor = ArtifactDescriptor(
                artifact_type="file",
                # The last element is the name that the outputs list shows.
                path_or_uri=f"file://virtual/{ctx.run_id}/{self._sink_node_id}/{request.effect_id}/refused-rows",
                content_hash=sha256(b"").hexdigest(),
                size_bytes=0,
            )
        else:
            # What the output already holds stays as it is.
            publication_kind = "inherited"
            descriptor = ArtifactDescriptor(
                artifact_type=cast(Literal["file", "database", "webhook"], predecessor["artifact_type"]),
                path_or_uri=cast(str, predecessor["path_or_uri"]),
                content_hash=cast(str, predecessor["content_hash"]),
                size_bytes=cast(int, predecessor["size_bytes"]),
            )
        target = f"refused-rows://{ctx.run_id}/{self._sink_node_id}"
        payload_hash = stable_hash([member.payload_hash for member in members])
        evidence = {
            "accepted_ordinals": [],
            "diverted_ordinals": [member.ordinal for member in members],
            "diversion_attribution": attribution,
            "member_count": len(members),
            "publication_kind": publication_kind,
            "schema": "refused-rows-plan-v1",
        }
        return SinkEffectPlan(
            effect_id=request.effect_id,
            protocol_version=SINK_EFFECT_PROTOCOL_VERSION,
            input_kind=request.input_kind,
            descriptor_mode=SinkEffectDescriptorMode.NO_PUBLICATION,
            inspection_mode=request.inspection.mode,
            target=target,
            plan_hash=stable_hash({"evidence": evidence, "payload_hash": payload_hash, "target": target}),
            payload_hash=payload_hash,
            expected_descriptor=descriptor,
            safe_evidence=evidence,
        )

    def commit_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectCommitResult:
        del plan, ctx
        raise OrchestrationInvariantError("refused rows are never published")

    def reconcile_effect(self, plan: SinkEffectPlan, ctx: RestrictedSinkEffectContext) -> SinkEffectReconcileResult:
        del plan, ctx
        raise OrchestrationInvariantError("refused rows have no publication to look up")
