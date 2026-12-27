"""Compile proof obligations independently of submitted cases and assess their coverage."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from types import MappingProxyType

from jsonschema import Draft202012Validator
from pydantic import JsonValue

from elspeth.web.composer.tool_dictionary.constraints import Address, possible_refusals
from elspeth.web.composer.tool_dictionary.eligibility import Carrier, EntryPath, Reach, SurfaceCapability, SurfaceKey, ToolEligibility
from elspeth.web.composer.tool_dictionary.owners import Registrar, ToolId
from elspeth.web.composer.tool_dictionary.records import (
    Binding,
    ClaimRef,
    Exemption,
    FloorAssessment,
    InventoryRecord,
    ProofCell,
    ProofOutcome,
    RequirementAssessment,
    RequirementKind,
    Scenario,
    SchemaDocument,
    SharedNamespace,
    WitnessAssessment,
)
from elspeth.web.composer.tools.declarations import ToolKind

_EXECUTABLE = frozenset({SurfaceCapability.CALLABLE, SurfaceCapability.STAGEABLE, SurfaceCapability.REPLAYABLE})
_COMMON = (
    (RequirementKind.ARGUMENTS, Scenario.ADMITTED),
    (RequirementKind.REFUSAL, Scenario.REFUSAL),
    (RequirementKind.EFFECTS, Scenario.SUCCESS),
    (RequirementKind.EFFECTS, Scenario.REFUSAL),
    (RequirementKind.EVIDENCE, Scenario.AUDIT),
    (RequirementKind.IDENTITY, Scenario.IDENTITY),
)
_MUTATION = ((RequirementKind.EFFECTS, Scenario.EQUAL_CONTENT), (RequirementKind.EFFECTS, Scenario.LIFECYCLE))
MANDATORY_FLOOR = MappingProxyType(
    {
        (Registrar.DECLARED, ToolKind.DISCOVERY): _COMMON,
        (Registrar.DECLARED, ToolKind.BLOB_DISCOVERY): _COMMON,
        (Registrar.DECLARED, ToolKind.SECRET_DISCOVERY): _COMMON,
        (Registrar.DECLARED, ToolKind.MUTATION): _COMMON + _MUTATION,
        (Registrar.DECLARED, ToolKind.BLOB_MUTATION): _COMMON + _MUTATION,
        (Registrar.DECLARED, ToolKind.SECRET_MUTATION): _COMMON + _MUTATION,
        (Registrar.ASYNC, None): _COMMON,
        (Registrar.MCP_MANAGEMENT, None): _COMMON,
        (Registrar.PLANNER_CONTROL, None): _COMMON,
    }
)


# What only a call can show that a model wrote: arguments that break a rule, taught sentences and widened arguments.
_SENT = frozenset({Scenario.CONSTRAINT, Scenario.TEACHING, Scenario.WIDENING})
# The paths on which a model sends the call.
_MODEL_PATHS = frozenset({EntryPath.WEB, EntryPath.PLANNER, EntryPath.MCP})


NEVER_ABSENT = "never absent"
NEVER_PRESENT = "never present"


DECIDED_KEYS = frozenset({"affected_nodes", "applied_component", "post_call_hints", "validation_delta", "version"})
"""The keys of the shared envelope whose value each tool decides. Their shape is shared, what they say is not."""


class Presence(StrEnum):
    """Whether a position can be there, judged only where the object that holds it is there."""

    ALWAYS = "always"
    OPTIONAL = "optional"
    NEVER = "never"


@dataclass(frozen=True, slots=True)
class ResultLeaf:
    """One position of a result.

    Each leaf keeps two cells. PRESENT needs a real value; null and an empty container are not one. ABSENT needs a run
    without it. Where the owner says that one of the two cannot happen, the cell stays and asks every executed run to
    show that it did not. A key in ``DECIDED_KEYS`` has a third cell, which asks what the tool puts there.
    """

    projection: str
    path: tuple[str, ...]
    presence: Presence


@dataclass(frozen=True, slots=True)
class CarriedEnvelope:
    """The nested positions of the shared envelope on one projection.

    A tool shows that the projection carries its envelope unchanged. That the envelope can hold every one of these
    positions is shown once for the path, by one case that fills all of them. What a tool itself decides inside the
    envelope is not covered here: its own cases assert those values.
    """

    projection: str
    paths: tuple[tuple[str, ...], ...]


@dataclass(frozen=True, slots=True)
class StoredCall:
    """The surface runs a call that was stored when a model sent it. Its caller cannot give it any arguments.

    ``draft_bound`` says that the call runs only on the draft that it was made for. The other calls change a stored file.
    """

    draft_bound: bool


@dataclass(frozen=True, slots=True)
class SurfaceFacts:
    """Resolved owner inputs for one tool on one executable surface. Never populated from the reviewed cases."""

    tool: ToolId
    surface: SurfaceKey
    arguments: SchemaDocument
    result_leaves: tuple[ResultLeaf, ...]
    carried: tuple[CarriedEnvelope, ...]
    teaching: tuple[str, ...]
    audited: bool
    cacheable: bool
    credit_bearing: bool
    mutating: bool
    model_schema: SchemaDocument | None = None
    wire_schema: SchemaDocument | None = None
    widenings: tuple[str, ...] = ()
    stored: StoredCall | None = None


@lru_cache(maxsize=256)
def _constraints(document: SchemaDocument, layer: str) -> dict[Address, str]:
    """Walk resolved schema positions. Keep each use of a shared definition at its own path."""
    root: JsonValue = json.loads(document.json_text)
    if not isinstance(root, dict):
        raise ValueError("argument schema must be an object")
    Draft202012Validator.check_schema(root)
    definitions = root.get("$defs", {})

    def walk(node: JsonValue, path: Address, refs: frozenset[str]) -> Iterator[tuple[Address, JsonValue]]:
        if not isinstance(node, dict):
            if node is False:
                yield (*path, "forbidden"), False
            return
        for key, value in node.items():
            here = (*path, key)
            if key == "$ref":
                if not isinstance(value, str) or not value.startswith("#/$defs/") or value in refs:
                    raise ValueError(f"unsupported schema reference: {value}")
                name = value.removeprefix("#/$defs/")
                if not isinstance(definitions, dict) or name not in definitions:
                    raise ValueError(f"missing schema reference: {value}")
                yield from walk(definitions[name], path, refs | {value})
            elif key in {"properties", "patternProperties", "dependentSchemas"} and isinstance(value, dict):
                for field, child in value.items():
                    yield from walk(child, (*here, field), refs)
            elif key == "required" and isinstance(value, list):
                for required_name in value:
                    yield (*here, str(required_name)), required_name
            elif key in {"oneOf", "anyOf", "allOf", "prefixItems"} and isinstance(value, list):
                yield here, value
                for index, branch in enumerate(value):
                    yield from walk(branch, (*here, str(index)), refs)
            elif key in {"items", "contains", "not", "if", "then", "else", "propertyNames"}:
                yield from walk(value, here, refs)
            elif key in {"additionalProperties", "unevaluatedProperties"}:
                if value is False:
                    yield here, value
                elif isinstance(value, dict):
                    yield from walk(value, here, refs)
            elif key not in {"$defs", "$schema", "$id", "title", "description", "examples", "default", "deprecated", "$comment"}:
                yield here, value

    rules: dict[Address, str] = {}
    for path, value in walk(root, (layer,), frozenset()):
        if path in rules:
            raise ValueError(f"duplicate constraint: {path}")
        rules[path] = json.dumps(value, sort_keys=True)
    return rules


def _obligations(facts: SurfaceFacts, record: InventoryRecord) -> Iterator[tuple[RequirementKind, Scenario, tuple[str, ...]]]:
    if not facts.result_leaves or not facts.teaching:
        raise ValueError("missing projection or teaching inventory")
    if (facts.surface.member.dialect is not None) != (facts.wire_schema is not None):
        raise ValueError("wire schema must match the provider surface")
    # A negative participation claim needs proof, too. Changing a fact changes the bound subject.
    required = MANDATORY_FLOOR[record.registrar, record.kind]
    for kind, scenario in required:
        if scenario is Scenario.AUDIT:
            audited = facts.audited or facts.surface.carrier is not Carrier.DIRECT
            yield kind, scenario, ("audited" if audited else "unaudited",)
        elif scenario is Scenario.IDENTITY:
            yield kind, scenario, ("cache" if facts.cacheable else "no-cache", "credit" if facts.credit_bearing else "no-credit")
        else:
            yield kind, scenario, ()
    if record.kind is None or (facts.mutating and _MUTATION[0] not in required):
        # External registrars have no ToolKind. Require the negative applicability proof
        # for each mutation scenario when their resolved operation is read-only.
        for kind, scenario in _MUTATION:
            yield kind, scenario, () if facts.mutating else ("read-only",)
    for layer, schema in (("semantic", facts.arguments), ("model", facts.model_schema), ("wire", facts.wire_schema)):
        if schema is not None:
            for path in _constraints(schema, layer):
                yield RequirementKind.ARGUMENTS, Scenario.CONSTRAINT, path
    for leaf in facts.result_leaves:
        if not leaf.projection or not leaf.path or not all(leaf.path) or {NEVER_ABSENT, NEVER_PRESENT} & set(leaf.path):
            raise ValueError("invalid projection leaf")
        subject = (leaf.projection, *leaf.path)
        yield RequirementKind.RESULT, Scenario.PRESENT, (*subject, NEVER_PRESENT) if leaf.presence is Presence.NEVER else subject
        yield RequirementKind.RESULT, Scenario.ABSENT, (*subject, NEVER_ABSENT) if leaf.presence is Presence.ALWAYS else subject
        if len(leaf.path) == 1 and leaf.path[0] in DECIDED_KEYS:
            # Whether the key is there says nothing about its value, and the shared case cannot know it.
            yield RequirementKind.RESULT, Scenario.DECIDED, subject
    named = {(leaf.projection, leaf.path) for leaf in facts.result_leaves}
    for envelope in facts.carried:
        if not envelope.projection or not envelope.paths or any((envelope.projection, path) in named for path in envelope.paths):
            raise ValueError("invalid carried envelope")
        yield RequirementKind.RESULT, Scenario.CARRIED, (envelope.projection,)
    for span in facts.teaching:
        yield RequirementKind.TEACHING, Scenario.TEACHING, (span,)
    for address in facts.widenings:
        yield RequirementKind.WIDENING, Scenario.WIDENING, (address,)
    if facts.stored is not None:
        yield RequirementKind.EFFECTS, Scenario.STORED_CALL, ("the same call",)
        yield RequirementKind.EFFECTS, Scenario.STORED_CALL, ("the same call after a restart",)
        yield RequirementKind.EFFECTS, Scenario.STORED_CALL, ("accepted again",)
        if not facts.stored.draft_bound:
            yield RequirementKind.EFFECTS, Scenario.STORED_CALL, ("already applied",)
            yield RequirementKind.EFFECTS, Scenario.STORED_CALL, ("another draft",)
        moved: tuple[str, ...] = ("another draft", "first draft") if facts.stored.draft_bound else ("another file", "no file")
        if record.tool.value == "wire_secret_ref":
            moved += ("changed reference", "changed policy")
        for change in ("refused arguments", *moved):
            yield RequirementKind.REFUSAL, Scenario.STORED_REFUSAL, (change,)
        for part in ("proposal", "creation event"):
            yield RequirementKind.REFUSAL, Scenario.STORED_DAMAGE, (part,)


def compile_floor(record: InventoryRecord, eligibility: ToolEligibility, facts: tuple[SurfaceFacts, ...]) -> tuple[ProofCell, ...]:
    """Expand obligations for the actual surface matrix before considering reviewed claims."""
    return partition_floor(record, eligibility, facts)[0]


type Partition = tuple[tuple[ProofCell, ...], tuple[Exemption, ...]]


def partition_floor(record: InventoryRecord, eligibility: ToolEligibility, facts: tuple[SurfaceFacts, ...]) -> Partition:
    """The obligations of a tool, and those that do not apply where nobody sends the call."""
    cells = _every_cell(record, eligibility, facts)
    stored = {fact.surface for fact in facts if fact.stored is not None}
    if not stored:
        return cells, ()
    if any(surface.member.path is not EntryPath.APPROVAL_REPLAY for surface in stored):
        raise ValueError(f"only approval replay can run a stored call: {record.tool.value}")
    unsent = tuple(cell for cell in cells if cell.surface in stored and cell.scenario in _SENT)
    by_surface = {fact.surface: fact for fact in facts}

    def rule(cell: ProofCell) -> tuple[RequirementKind, Scenario, Address, str]:
        value = ""
        if cell.scenario is Scenario.CONSTRAINT:
            fact = by_surface[cell.surface]
            layer = cell.subject[0]
            document = {"semantic": fact.arguments, "model": fact.model_schema, "wire": fact.wire_schema}[layer]
            assert document is not None
            value = _constraints(document, layer)[cell.subject]
        return cell.kind, cell.scenario, cell.subject, value

    sent = {rule(cell): cell for cell in cells if cell.surface.member.path in _MODEL_PATHS and cell.scenario in _SENT}
    nowhere = sorted({"/".join((cell.scenario, *cell.subject)) for cell in unsent if rule(cell) not in sent})
    if nowhere:
        raise ValueError(f"obligations that no surface owes: {record.tool.value}: {len(nowhere)}: {nowhere[:3]}")
    replacements = {
        surface: tuple(
            c
            for c in cells
            if c.surface == surface and c.scenario in (Scenario.STORED_CALL, Scenario.STORED_REFUSAL, Scenario.STORED_DAMAGE)
        )
        for surface in stored
    }
    if not all(replacements.values()):
        raise ValueError(f"no replacement for a stored call: {record.tool.value}")
    exemptions = tuple(Exemption(c, sent[rule(c)], replacements[c.surface]) for c in unsent)
    for item in exemptions:
        cell = item.retained
        if cell.scenario is Scenario.CONSTRAINT:
            fact = by_surface[cell.surface]
            document = fact.arguments if cell.subject[0] == "semantic" else fact.model_schema
            if document is None or cell.subject[1:] not in possible_refusals(document):
                raise ValueError(f"no isolated refusal for {record.tool.value}: {'/'.join(cell.subject)}")
    left_out = frozenset(unsent)
    return tuple(cell for cell in cells if cell not in left_out), exemptions


def _every_cell(record: InventoryRecord, eligibility: ToolEligibility, facts: tuple[SurfaceFacts, ...]) -> tuple[ProofCell, ...]:
    key = (record.registrar, record.kind)
    if key not in MANDATORY_FLOOR:
        raise ValueError("unsupported registrar and tool kind")
    surfaces = {row.surface for row in eligibility.rows if row.reach is Reach.ELIGIBLE and row.capability in _EXECUTABLE}
    if not surfaces or eligibility.members != record.members:
        raise ValueError("executable surfaces differ from inventory members")
    if any(fact.tool != record.tool for fact in facts):
        raise ValueError(f"surface facts belong to another tool: {record.tool.value}")
    by_surface = {fact.surface: fact for fact in facts}
    if len(by_surface) != len(facts) or len({(r.surface, r.capability) for r in eligibility.rows}) != len(eligibility.rows):
        raise ValueError("duplicate surface facts or eligibility")
    if by_surface.keys() != surfaces:
        raise ValueError("surface facts differ from executable eligibility")
    cells: list[ProofCell] = []
    for row in eligibility.rows:
        if row.reach is Reach.EXCLUDED:
            for scenario in (Scenario.EXCLUDED, Scenario.SIBLING):
                cells.append(ProofCell(record.tool, row.surface, row.capability, RequirementKind.REACH, scenario))
        elif row.capability in _EXECUTABLE:
            for kind, scenario, subject in _obligations(by_surface[row.surface], record):
                cells.append(ProofCell(record.tool, row.surface, row.capability, kind, scenario, subject))
        else:
            cells.append(ProofCell(record.tool, row.surface, row.capability, RequirementKind.REACH, Scenario.PARTICIPATION))
    if len(cells) != len(set(cells)) or any(not all(cell.subject) for cell in cells):
        raise ValueError("duplicate or empty obligation subject")
    return tuple(cells)


def _validate_binding(record: InventoryRecord, binding: Binding, claims: set[ClaimRef]) -> None:
    cell, requirement = binding.cell, binding.requirement
    if cell.tool != record.tool or cell.surface != requirement.surface or cell.kind is not requirement.kind:
        raise ValueError("requirement does not match its proof cell")
    if requirement.claim not in claims or requirement.case.claim != requirement.claim:
        raise ValueError("requirement outside the resolved claim set")
    if requirement.claim.claim_id == "qualification.complete":
        raise ValueError("inventory placeholder cannot bind proof")
    if not requirement.case.case_id or not requirement.assertion_id:
        raise ValueError("missing case or assertion")
    refs = requirement.observations
    if len(set(refs)) != len(refs) or any(
        ref.tool != record.tool or ref.case_id != requirement.case.case_id or not ref.variant_id for ref in refs
    ):
        raise ValueError("duplicate or mismatched observation identity")


def assess_floor(
    record: InventoryRecord,
    partition: Partition,
    bindings: tuple[Binding, ...],
    assessments: tuple[RequirementAssessment, ...],
    witnesses: tuple[WitnessAssessment, ...] = (),
    *,
    reviewed: tuple[ProofCell, ...] = (),
    handler_claims: frozenset[ClaimRef] = frozenset(),
    shared_claims: tuple[ClaimRef, ...] = (),
) -> FloorAssessment:
    """Require an independent assessment for every obligation.

    ``reviewed`` holds what the claims add to the floor, on every surface where they add it. The caller derives it from
    the rules and the surfaces, never from the runs at hand. A binding can meet such a cell and cannot bring one along.
    """
    floor, unsent = partition
    if not floor or any(cell.tool != record.tool for cell in floor):
        raise ValueError("missing or foreign floor")
    if any(claim.namespace != record.tool for claim in record.claims) or any(
        claim.namespace is not SharedNamespace.SHARED for claim in shared_claims
    ):
        raise ValueError("invalid claim namespace")
    claims = (*record.claims, *shared_claims)
    allowed = set(claims)
    surfaces = {(cell.surface, cell.capability) for cell in floor}
    if len(set(reviewed)) != len(reviewed) or any(
        cell.tool != record.tool
        or cell.scenario is not Scenario.REVIEWED
        or not cell.subject
        or not all(cell.subject)
        or (cell.surface, cell.capability) not in surfaces
        for cell in reviewed
    ):
        raise ValueError("invalid reviewed addition")
    required = dict.fromkeys((*floor, *reviewed))
    by_requirement = {binding.requirement: binding.cell for binding in bindings}
    if len(by_requirement) != len(bindings):
        raise ValueError("duplicate requirement binding")
    for binding in bindings:
        _validate_binding(record, binding, allowed)
        cell = binding.cell
        if cell not in required:
            raise ValueError("unrecognized proof cell")

    proofs = {assessment.requirement: assessment for assessment in assessments}
    if len(proofs) != len(assessments) or not proofs.keys() <= by_requirement.keys():
        raise ValueError("duplicate or unbound assessment")
    active = {(item.witness.case, item.witness.observations): item for item in witnesses}
    if len(active) != len(witnesses):
        raise ValueError("duplicate witness")
    missing = set(required) - set(by_requirement.values())
    # An argumentless handler can be proved by its own test without a recorded failure.
    outstanding = allowed - {requirement.claim for requirement in by_requirement} - handler_claims
    divergent = shared_framing = False
    for requirement, cell in by_requirement.items():
        proof = proofs.get(requirement)
        if proof is not None and proof.observations and proof.observations != requirement.observations:
            raise ValueError("assessment observations differ from the binding")
        if proof is None or proof.outcome is ProofOutcome.MISSING:
            missing.add(cell)
            outstanding.add(requirement.claim)
            continue
        if not proof.observations:
            raise ValueError("assessment must supply exactly its bound observations")
        if proof.outcome is ProofOutcome.CONFORMS:
            continue
        if proof.outcome is not ProofOutcome.CONTRADICTS:
            raise ValueError("unknown proof outcome")
        item = active.pop((requirement.case, proof.observations), None)
        if item is None or item.witness.claim != requirement.claim or not item.witness.predicate_id or not item.witness.retirement_id:
            raise ValueError("contradiction requires a matching witness and retirement assertion")
        if item.conforms:
            raise ValueError("stale divergence witness")
        if not item.reproduced:
            raise ValueError("unexplained change to divergence witness")
        if item.witness.shared_framing:
            if cell.scenario is not Scenario.REVIEWED or cell.surface.member.path not in {EntryPath.WEB, EntryPath.PLANNER}:
                raise ValueError("shared framing applies only to separate Web and planner claims")
            shared_framing = True
        else:
            divergent = True
            outstanding.add(requirement.claim)
    if any(item.conforms for item in active.values()):
        raise ValueError("stale divergence witness")
    if active:
        raise ValueError("witness lacks a matching contradiction")
    if missing and not outstanding:
        outstanding.update(record.claims)
    return FloorAssessment(
        record.tool,
        record.claims,
        shared_claims,
        tuple(cell for cell in required if cell in missing),
        tuple(claim for claim in claims if claim in outstanding),
        divergent,
        shared_framing,
        unsent,
    )
