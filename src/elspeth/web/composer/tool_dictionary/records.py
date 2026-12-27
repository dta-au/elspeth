"""Frozen derived facts and reviewed claim identities for the dictionary."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from elspeth.web.composer.tool_dictionary.eligibility import EntryMember, EntryPath, SurfaceCapability, SurfaceKey, ToolEligibility
from elspeth.web.composer.tool_dictionary.owners import (
    FactOwner,
    PassageOwnerRef,
    PythonOwnerRef,
    Registrar,
    ToolId,
    mcp_session_parser_ref,
)
from elspeth.web.composer.tools.declarations import ToolEffects, ToolKind


class SharedNamespace(StrEnum):
    SHARED = "shared"


@dataclass(frozen=True, slots=True)
class ClaimRef:
    namespace: SharedNamespace | ToolId
    claim_id: str


SHARED_EXCEPTION = ClaimRef(SharedNamespace.SHARED, "framing.q1b_i")
"""The one ruled difference a verified tool may carry. Any other contradiction makes its tool divergent."""


@dataclass(frozen=True, slots=True)
class CaseRef:
    claim: ClaimRef
    case_id: str


@dataclass(frozen=True, slots=True)
class ObservationRef:
    tool: ToolId
    case_id: str
    variant_id: str


@dataclass(frozen=True, slots=True)
class SchemaDocument:
    owner: PythonOwnerRef
    json_text: str


@dataclass(frozen=True, slots=True)
class BoundArgumentsRecord:
    model: PythonOwnerRef
    handler: PythonOwnerRef
    public_schema: SchemaDocument
    model_schema: SchemaDocument
    supplied_presence_owner: PythonOwnerRef


@dataclass(frozen=True, slots=True)
class ExternalRegistrarArgumentsRecord:
    registrar: Registrar
    schema: SchemaDocument
    parser: PythonOwnerRef
    model: PythonOwnerRef | None


def mcp_session_arguments_record(name: str, schema: SchemaDocument) -> ExternalRegistrarArgumentsRecord:
    """Bind a session tool's parser to its named imported validator."""
    return ExternalRegistrarArgumentsRecord(Registrar.MCP_MANAGEMENT, schema, mcp_session_parser_ref(name), None)


type ArgumentRecord = BoundArgumentsRecord | ExternalRegistrarArgumentsRecord


@dataclass(frozen=True, slots=True)
class WireRecord:
    surface: SurfaceKey
    definition: SchemaDocument
    projection_owner: PythonOwnerRef
    decode_owner: PythonOwnerRef
    strict_stamp: bool | None
    decode_plan_owner: PythonOwnerRef | None


@dataclass(frozen=True, slots=True)
class EffectRecord:
    default: ToolEffects | None
    resolver: PythonOwnerRef | None
    claims: tuple[ClaimRef, ...]


@dataclass(frozen=True, slots=True)
class ResultRecord:
    envelope: PythonOwnerRef | None
    payload: PythonOwnerRef | None
    admission: PythonOwnerRef | None
    finalizers: tuple[PythonOwnerRef, ...]
    projections: tuple[PythonOwnerRef, ...]
    claims: tuple[ClaimRef, ...]


class RequirementKind(StrEnum):
    ARGUMENTS = "arguments"
    WIDENING = "widening"
    REACH = "reach"
    REFUSAL = "refusal"
    RESULT = "result"
    EFFECTS = "effects"
    IDENTITY = "identity"
    EVIDENCE = "evidence"
    TEACHING = "teaching"


@dataclass(frozen=True, slots=True)
class Requirement:
    claim: ClaimRef
    kind: RequirementKind
    surface: SurfaceKey
    case: CaseRef
    assertion_id: str
    observations: tuple[ObservationRef, ...]


@dataclass(frozen=True, slots=True)
class DivergenceWitness:
    claim: ClaimRef
    case: CaseRef
    observations: tuple[ObservationRef, ...]
    predicate_id: str
    retirement_id: str
    implementation_owner: PythonOwnerRef

    @property
    def shared_framing(self) -> bool:
        return self.claim == SHARED_EXCEPTION


@dataclass(frozen=True, slots=True)
class ToolContractRecord:
    schema_version: Literal[1]
    tool: ToolId
    registrar: Registrar
    kind: ToolKind | None
    description: str
    arguments: ArgumentRecord
    cacheable: bool | None
    blob_store_only: bool | None
    augments_on_failure: bool | None
    owners: tuple[FactOwner, ...]
    eligibility: ToolEligibility
    wire: tuple[WireRecord, ...]
    effects: EffectRecord
    result: ResultRecord
    claims: tuple[ClaimRef, ...]
    requirements: tuple[Requirement, ...]
    divergences: tuple[DivergenceWitness, ...]
    teaching: tuple[PassageOwnerRef | PythonOwnerRef, ...]


class InventoryVerdict(StrEnum):
    VERIFIED = "verified"
    INVENTORY_ONLY = "inventory-only"
    DIVERGENT = "divergent"


class ProofOutcome(StrEnum):
    CONFORMS = "conforms"
    CONTRADICTS = "contradicts"
    MISSING = "missing"


@dataclass(frozen=True, slots=True)
class RequirementAssessment:
    requirement: Requirement
    outcome: ProofOutcome
    observations: tuple[ObservationRef, ...]


class Scenario(StrEnum):
    PARTICIPATION = "participation"
    EXCLUDED = "excluded"
    SIBLING = "sibling"
    ADMITTED = "admitted"
    CONSTRAINT = "constraint"
    REFUSAL = "refusal"
    PRESENT = "present"
    ABSENT = "absent"
    CARRIED = "carried"
    DECIDED = "decided"
    SUCCESS = "success"
    EQUAL_CONTENT = "equal-content"
    LIFECYCLE = "lifecycle"
    AUDIT = "audit"
    IDENTITY = "identity"
    TEACHING = "teaching"
    WIDENING = "widening"
    REVIEWED = "reviewed"
    # What a surface owes that runs a stored call.
    STORED_CALL = "stored-call"
    STORED_REFUSAL = "stored-refusal"
    STORED_DAMAGE = "stored-damage"


@dataclass(frozen=True, slots=True)
class ProofCell:
    """One independently derived obligation, including its projection or constraint path."""

    tool: ToolId
    surface: SurfaceKey
    capability: SurfaceCapability
    kind: RequirementKind
    scenario: Scenario
    subject: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Exemption:
    """A duty retained on a model path and the evidence required instead at acceptance."""

    duty: ProofCell
    retained: ProofCell
    replacements: tuple[ProofCell, ...]


@dataclass(frozen=True, slots=True)
class Binding:
    cell: ProofCell
    requirement: Requirement


@dataclass(frozen=True, slots=True)
class WitnessAssessment:
    witness: DivergenceWitness
    reproduced: bool
    conforms: bool


@dataclass(frozen=True, slots=True)
class FloorAssessment:
    """Coverage of the submitted evidence for one tool and exactly the claims it was computed over.

    ``shared`` names the claims of all tools that the proof had to look at beside the tool's own. ``unsent`` holds the
    obligations that do not apply on a surface, because no model sends the call there. None of them is proven there.
    """

    tool: ToolId
    claims: tuple[ClaimRef, ...]
    shared: tuple[ClaimRef, ...]
    missing: tuple[ProofCell, ...]
    outstanding: tuple[ClaimRef, ...]
    divergent: bool
    shared_framing: bool
    unsent: tuple[Exemption, ...] = ()

    @property
    def complete(self) -> bool:
        return not (self.missing or self.outstanding or self.divergent)


@dataclass(frozen=True, slots=True)
class ComputedInventoryVerdict:
    tool: ToolId
    verdict: InventoryVerdict
    outstanding: tuple[ClaimRef, ...]
    entry_members: tuple[EntryMember, ...]
    shared_exception: bool


@dataclass(frozen=True, slots=True)
class InventoryRecord:
    tool: ToolId
    registrar: Registrar
    kind: ToolKind | None
    claims: tuple[ClaimRef, ...]
    members: tuple[EntryMember, ...]


def shared_claims_of(members: tuple[EntryMember, ...]) -> tuple[ClaimRef, ...]:
    """The shared claims that a tool with these paths has to answer for beside its own."""
    return (SHARED_EXCEPTION,) if any(member.path in {EntryPath.WEB, EntryPath.PLANNER} for member in members) else ()


def evaluate_inventory(record: InventoryRecord, assessment: FloorAssessment | None) -> ComputedInventoryVerdict:
    """Compute one tool's verdict from its proof. Without a proof the tool owes every claim."""
    if assessment is None:
        return ComputedInventoryVerdict(record.tool, InventoryVerdict.INVENTORY_ONLY, record.claims, record.members, False)
    if assessment.tool != record.tool:
        raise ValueError(f"assessment belongs to another tool: {assessment.tool.value} != {record.tool.value}")
    if assessment.claims != record.claims:
        raise ValueError(f"assessment was computed over other claims: {record.tool.value}")
    if assessment.shared != shared_claims_of(record.members):
        raise ValueError(f"assessment was computed over other shared claims: {record.tool.value}")
    outstanding = tuple(claim for claim in record.claims if claim in assessment.outstanding)
    if assessment.complete:
        verdict = InventoryVerdict.VERIFIED
    else:
        verdict = InventoryVerdict.DIVERGENT if assessment.divergent else InventoryVerdict.INVENTORY_ONLY
        # A gap no single claim owns, such as an unproved shared claim, keeps the whole tool in the backlog.
        outstanding = outstanding or record.claims
    return ComputedInventoryVerdict(record.tool, verdict, outstanding, record.members, assessment.shared_framing)
