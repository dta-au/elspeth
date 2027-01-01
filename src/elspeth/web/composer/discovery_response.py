"""Admitted discovery data carried separately from its current tool envelope."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Final, NotRequired, TypedDict

from pydantic import JsonValue

from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError
from elspeth.web.composer._attachment_response import AttachmentContentPayload
from elspeth.web.composer._producer_resolver import source_producer_id
from elspeth.web.composer.inventory_response_contracts import PLUGIN_INVENTORY_RESPONSE_CONTRACT, PluginIndexWire, PluginInventoryWire
from elspeth.web.composer.response_contracts import AdmittedResponse, ResponseContract
from elspeth.web.composer.source_inspection import SourceInspectionWire
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools._common import ToolResult, ToolResultAugmentations, ToolValidationPayload
from elspeth.web.composer.tools._generation_responses import (
    MISSING_BASELINE_RESPONSE_CONTRACT,
    PLUGIN_ASSISTANCE_RESPONSE_CONTRACT,
    PREVIEW_PIPELINE_RESPONSE_CONTRACT,
)
from elspeth.web.composer.tools._generation_schema_response import PLUGIN_SCHEMA_RESPONSE_CONTRACT, PluginSchemaWire
from elspeth.web.composer.tools._registry import response_contract_for
from elspeth.web.composer.tools.blobs import BlobContentPayload, BlobInventoryPayload, BlobMetadataPayload, ComposerBlobsPayload
from elspeth.web.composer.tools.generation import MalformedSourceProofClaim, ProofUnavailable, _admit_source_proof_claims
from elspeth.web.composer.tools.secrets import SecretInventoryItemPayload, SecretRefStatusPayload
from elspeth.web.composer.tools.state_responses import PipelineStateWire

type NamedDiscoveryWire = (
    PluginIndexWire
    | PluginInventoryWire
    | PluginSchemaWire
    | AttachmentContentPayload
    | BlobMetadataPayload
    | BlobContentPayload
    | list[BlobInventoryPayload]
    | ComposerBlobsPayload
    | SecretInventoryItemPayload
    | list[SecretInventoryItemPayload]
    | SecretRefStatusPayload
    | PipelineStateWire
    | SourceInspectionWire
)


class CorruptDiscoveryResultError(AuditIntegrityError):
    """A server-attributed discovery result does not match its result contract."""


PLUGIN_DISCOVERY_RESPONSE_CONTRACTS: Final = frozenset(
    {PLUGIN_INVENTORY_RESPONSE_CONTRACT, PLUGIN_ASSISTANCE_RESPONSE_CONTRACT, PLUGIN_SCHEMA_RESPONSE_CONTRACT}
)

BOUNDED_READS_WITHOUT_VALIDATION: Final[tuple[str, ...]] = ("get_blob_content", "read_attachment")
"""Lookups whose successful result carries no ``validation`` block.

Both bound their WHOLE serialized result (a 4,096-byte page; the complete-attachment limit) and
measure it with this module's serializer. While they carried the saved graph's validation, that
block spent the bound: a graph with enough standing errors left no room for a single character,
so a prompt file could not be read until an unrelated graph error was repaired. The result of a
file read is the file's content and its paging facts; the saved graph's findings are not part of it.
"""


class _AdmittedDiscoveryFraming(TypedDict):
    success: bool
    validation: NotRequired[ToolValidationPayload]
    affected_nodes: list[str]
    version: int
    data: NotRequired[JsonValue | NamedDiscoveryWire]


class AdmittedDiscoveryPayload(_AdmittedDiscoveryFraming, ToolResultAugmentations):
    """Selected discovery data, with validation omitted only for successful bounded reads."""


@dataclass(frozen=True, slots=True)
class AdmittedDiscoveryResult:
    """Envelope plus selected data; original data is never traversed on egress."""

    result: ToolResult
    response: AdmittedResponse | None
    contract: ResponseContract

    def to_tool_result(self) -> ToolResult:
        """Project admitted data for legacy outcome consumers and persistence."""
        if self.response is None:
            return replace(self.result, data=None)
        wire = self.response.to_wire()
        if not isinstance(wire, dict | list):
            raise FrameworkBugError("Discovery response encoder produced an invalid root")
        return replace(self.result, data=wire)

    def omits_validation(self) -> bool:
        """True when this result goes out without the saved graph's ``validation`` block.

        Only a success: a refusal's own entry is the answer to the call and stays.
        """
        return self.result.success and any(self.contract is response_contract_for(name) for name in BOUNDED_READS_WITHOUT_VALIDATION)

    def to_dict(self) -> AdmittedDiscoveryPayload:
        # Build only the legacy envelope, with no traversal of original data.
        envelope = self.result.to_dict(include_data=False)
        payload: AdmittedDiscoveryPayload
        if self.omits_validation():
            payload = {
                "success": envelope["success"],
                "affected_nodes": envelope["affected_nodes"],
                "version": envelope["version"],
            }
        else:
            payload = {
                "success": envelope["success"],
                "validation": envelope["validation"],
                "affected_nodes": envelope["affected_nodes"],
                "version": envelope["version"],
            }
        if self.response is not None:
            payload["data"] = self.response.to_wire()
        if "runtime_preflight" in envelope:
            payload["runtime_preflight"] = envelope["runtime_preflight"]
        if "validation_delta" in envelope:
            payload["validation_delta"] = envelope["validation_delta"]
        if "post_call_hints" in envelope:
            # Retain the requirements until projection against the recipient's tool offer.
            payload["post_call_hints"] = envelope["post_call_hints"]
        if "plugin_schemas" in envelope:
            payload["plugin_schemas"] = envelope["plugin_schemas"]
        if "validation_guidance" in envelope:
            payload["validation_guidance"] = envelope["validation_guidance"]
        if "applied_component" in envelope:
            payload["applied_component"] = envelope["applied_component"]
        if "draft_changes" in envelope:
            payload["draft_changes"] = envelope["draft_changes"]
        return payload


def admit_discovery_result(tool_name: str, result: ToolResult) -> AdmittedDiscoveryResult:
    contract = response_contract_for(tool_name)
    if contract is None:
        raise FrameworkBugError("Discovery declaration has no response contract")
    if result.success:
        if result.data is None:
            raise FrameworkBugError("Successful discovery response has no data")
        response = contract.admit(result.data)
    elif (
        tool_name == "diff_pipeline"
        and result.validation.errors
        and result.validation.errors[0].component == "rejected_mutation"
        and result.validation.errors[0].error_code == "diff_baseline_unavailable"
    ):
        contract = MISSING_BASELINE_RESPONSE_CONTRACT
        response = contract.admit(result.data)
    else:
        if result.data is not None:
            raise FrameworkBugError("Failed discovery response has unexpected data")
        response = None
    return AdmittedDiscoveryResult(result, response, contract)


def serialize_admitted_discovery_result(value: AdmittedDiscoveryResult) -> str:
    return json.dumps(value.to_dict())


def preview_source_proof_stop(
    admitted: AdmittedDiscoveryResult,
    state: CompositionState,
) -> ProofUnavailable | MalformedSourceProofClaim | None:
    """Recognize only this preview producer's current saved-source refusal.

    Ordinary standing errors and candidate refusals carry no stop authority.
    Re-admission uses the selected closed preview contract, never tool prose.
    """
    if admitted.contract is not PREVIEW_PIPELINE_RESPONSE_CONTRACT or admitted.result.updated_state is not state:
        return None
    result = admitted.result
    if not result.success:
        if (
            admitted.response is not None
            or result.data is not None
            or result.validation.is_valid
            or result.affected_nodes
            or result._state_validation_withheld
            or not result.validation.errors
        ):
            return None
        rejection = result.validation.errors[0]
        if (
            rejection.component != "rejected_mutation"
            or rejection.severity != "high"
            or rejection.error_code != "source_blob_identity_invalid"
        ):
            return None
        try:
            _admit_source_proof_claims(state)
        except MalformedSourceProofClaim as exc:
            return exc if rejection.rejected_component == source_producer_id(exc.source_name) else None
        return None
    if admitted.response is None:
        raise FrameworkBugError("Successful admitted preview omitted its response")
    preview = PREVIEW_PIPELINE_RESPONSE_CONTRACT.parse(admitted.response.to_wire())
    if preview.preview_is_valid:
        return None
    try:
        claims = {name: blob_id for name, _source, blob_id in _admit_source_proof_claims(state)}
    except MalformedSourceProofClaim:
        return None
    unavailable = tuple(
        diagnostic
        for diagnostic in preview.proof_diagnostics
        if diagnostic.code == "source_blob_unavailable" and diagnostic.severity == "blocking"
    )
    if not unavailable or any(
        diagnostic.evidence_locator.source_name not in claims
        or diagnostic.evidence_locator.blob_id != claims[diagnostic.evidence_locator.source_name]
        for diagnostic in unavailable
    ):
        return None
    return ProofUnavailable(tuple(diagnostic.to_payload() for diagnostic in preview.proof_diagnostics))
