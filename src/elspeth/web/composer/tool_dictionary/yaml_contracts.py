"""Closed YAML grammar for reviewed Composer inventory obligations."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import cast

import yaml
from pydantic import JsonValue

from elspeth.web.composer.tool_dictionary.owners import PythonOwnerRef, SymbolRef, ToolId
from elspeth.web.composer.tool_dictionary.records import ClaimRef, RequirementKind, SharedNamespace
from elspeth.web.composer.yaml_importer import _UniqueKeySafeLoader


@dataclass(frozen=True, slots=True)
class InventoryClaim:
    id: str
    ruling: str


@dataclass(frozen=True, slots=True)
class Replacement:
    old: ClaimRef


@dataclass(frozen=True, slots=True)
class CaseInputs:
    semantic_json: str
    none_json: str
    openai_strict_json: str | None


@dataclass(frozen=True, slots=True)
class ObservationBinding:
    case_id: str
    variant_id: str


@dataclass(frozen=True, slots=True)
class ReviewedCase:
    id: str
    recipe: str
    assertion_id: str
    inputs: CaseInputs
    observation_bindings: tuple[ObservationBinding, ...]


@dataclass(frozen=True, slots=True)
class ExceptionDefinition:
    id: str
    witness_case: str
    witness_variants: tuple[str, ...]
    witness_assertion: str
    retirement_assertion: str
    retirement_condition: str


class ClaimSelector(StrEnum):
    GRAPH_MUTATIONS = "graph_mutations"
    WEB_PLANNER_FRAMING = "web_planner_framing"


@dataclass(frozen=True, slots=True)
class ReviewedClaim:
    id: str
    kind: RequirementKind
    rule: str
    ruling: str
    implementation_owner: PythonOwnerRef
    assertion_id: str
    replaces: tuple[Replacement, ...]
    cases: tuple[ReviewedCase, ...]
    exceptions: tuple[ExceptionDefinition, ...]
    applies: ClaimSelector | None = None


type Claim = InventoryClaim | ReviewedClaim


@dataclass(frozen=True, slots=True)
class EntryDocument:
    namespace: ToolId
    claims: tuple[Claim, ...]


@dataclass(frozen=True, slots=True)
class SharedDocument:
    namespace: SharedNamespace
    claims: tuple[ReviewedClaim, ...]


@dataclass(frozen=True, slots=True)
class BacklogMember:
    tool: ToolId
    claim: ClaimRef


@dataclass(frozen=True, slots=True)
class AdditionNote:
    tool: ToolId
    claim: ClaimRef
    reason: str
    ruling: str


@dataclass(frozen=True, slots=True)
class Backlog:
    outstanding: tuple[BacklogMember, ...]
    additions: tuple[AdditionNote, ...]


def _object(value: object, fields: frozenset[str], required: frozenset[str]) -> dict[str, JsonValue]:
    if not isinstance(value, dict) or any(type(key) is not str for key in value):
        raise ValueError("expected YAML mapping with string keys")
    if not required <= value.keys() or not value.keys() <= fields:
        raise ValueError(f"unexpected or missing YAML fields: {sorted(set(value) ^ set(required))}")
    return cast("dict[str, JsonValue]", value)


def _string(value: object) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError("expected nonempty YAML string")
    return value


def _sequence(value: object) -> list[object]:
    if type(value) is not list:
        raise ValueError("expected YAML sequence")
    return value


def _claim_ref(value: object) -> ClaimRef:
    row = _object(value, frozenset({"namespace", "claim_id"}), frozenset({"namespace", "claim_id"}))
    name = _string(row["namespace"])
    namespace = SharedNamespace.SHARED if name == "shared" else ToolId(name)
    return ClaimRef(namespace, _string(row["claim_id"]))


def _owner(value: object) -> PythonOwnerRef:
    row = _object(value, frozenset({"module", "qualname", "selector"}), frozenset({"module", "qualname"}))
    selector = tuple(_string(item) for item in _sequence(row.get("selector", [])))
    return PythonOwnerRef(SymbolRef(_string(row["module"]), _string(row["qualname"])), selector)


def _case(value: object) -> ReviewedCase:
    row = _object(
        value,
        frozenset({"id", "recipe", "assertion", "inputs", "observation_bindings"}),
        frozenset({"id", "recipe", "assertion", "inputs", "observation_bindings"}),
    )
    inputs = _object(row["inputs"], frozenset({"semantic_json", "none_json", "openai_strict_json"}), frozenset({"semantic_json"}))
    semantic = _string(inputs["semantic_json"])
    none = _string(inputs["none_json"]) if "none_json" in inputs else semantic
    strict = _string(inputs["openai_strict_json"]) if "openai_strict_json" in inputs else None
    bindings: list[ObservationBinding] = []
    for value in _sequence(row["observation_bindings"]):
        binding = _object(value, frozenset({"case_id", "variant_id"}), frozenset({"case_id", "variant_id"}))
        bindings.append(ObservationBinding(_string(binding["case_id"]), _string(binding["variant_id"])))
    return ReviewedCase(
        _string(row["id"]), _string(row["recipe"]), _string(row["assertion"]), CaseInputs(semantic, none, strict), tuple(bindings)
    )


def _exception(
    value: object, namespace: ToolId, source_root: Path | None, witness_lookup: Callable[[ToolId, str], bool] | None
) -> ExceptionDefinition:
    fields = frozenset({"id", "witness_case", "witness_variants", "witness_assertion", "retirement_assertion", "retirement_condition"})
    row = _object(value, fields, fields)
    case = _string(row["witness_case"])
    variants = tuple(_string(item) for item in _sequence(row["witness_variants"]))
    witness = (
        None if source_root is None else source_root / "tests/fixtures/composer_tool_contracts/observed" / namespace.value / f"{case}.json"
    )
    exists = witness_lookup(namespace, case) if witness_lookup is not None else witness is not None and witness.is_file()
    if not variants or not exists:
        raise ValueError("exception witness observation missing")
    return ExceptionDefinition(
        _string(row["id"]),
        case,
        variants,
        _string(row["witness_assertion"]),
        _string(row["retirement_assertion"]),
        _string(row["retirement_condition"]),
    )


def parse_entry(path: Path) -> EntryDocument:
    return parse_entry_text(path.read_text(encoding="utf-8"), path.stem, source_root=path.parents[3])


def parse_shared(path: Path) -> SharedDocument:
    if path.stem != "shared":
        raise ValueError("shared document has wrong stem")
    document = parse_entry_text(path.read_text(encoding="utf-8"), "shared", source_root=path.parents[3])
    if any(not isinstance(claim, ReviewedClaim) or claim.applies is None for claim in document.claims):
        raise ValueError("shared claims require a selector and reviewed claim shape")
    return SharedDocument(SharedNamespace.SHARED, tuple(claim for claim in document.claims if isinstance(claim, ReviewedClaim)))


def parse_entry_text(
    text: str, stem: str, *, source_root: Path | None = None, witness_lookup: Callable[[ToolId, str], bool] | None = None
) -> EntryDocument:
    root = _object(
        yaml.load(text, Loader=_UniqueKeySafeLoader),
        frozenset({"schema_version", "namespace", "claims"}),
        frozenset({"schema_version", "namespace", "claims"}),
    )
    if type(root["schema_version"]) is not int or root["schema_version"] != 1:
        raise ValueError("unsupported schema version")
    namespace = ToolId(_string(root["namespace"]))
    if namespace.value != stem:
        raise ValueError(f"entry stem/namespace mismatch: {stem} != {namespace.value}")
    claims: list[Claim] = []
    for value in _sequence(root["claims"]):
        row = _object(
            value,
            frozenset({"id", "kind", "ruling", "rule", "implementation_owner", "assertion", "replaces", "cases", "exceptions", "applies"}),
            frozenset({"id", "kind", "ruling"}),
        )
        claim_id = _string(row["id"])
        kind = _string(row["kind"])
        if kind == "inventory":
            if row.keys() != {"id", "kind", "ruling"} or claim_id != "qualification.complete":
                raise ValueError("inventory claim has only id, kind and ruling")
            claims.append(InventoryClaim(claim_id, _string(row["ruling"])))
            continue
        if kind not in RequirementKind:
            raise ValueError(f"unknown claim kind: {kind}")
        if not {"rule", "implementation_owner", "assertion"} <= row.keys():
            raise ValueError("reviewed claim requires rule, owner and assertion")
        replacements = tuple(Replacement(_claim_ref(item)) for item in _sequence(row.get("replaces", [])))
        cases = tuple(_case(item) for item in _sequence(row.get("cases", [])))
        exceptions = tuple(_exception(item, namespace, source_root, witness_lookup) for item in _sequence(row.get("exceptions", [])))
        if "applies" in row:
            selector_row = _object(row["applies"], frozenset({"selector"}), frozenset({"selector"}))
            applies = ClaimSelector(_string(selector_row["selector"]))
        else:
            applies = None
        if (namespace.value == "shared") != (applies is not None):
            raise ValueError("only shared claims use the closed selector")
        claims.append(
            ReviewedClaim(
                claim_id,
                RequirementKind(kind),
                _string(row["rule"]),
                _string(row["ruling"]),
                _owner(row["implementation_owner"]),
                _string(row["assertion"]),
                replacements,
                cases,
                exceptions,
                applies,
            )
        )
    if len(claims) != len({claim.id for claim in claims}):
        raise ValueError("duplicate claim identity")
    return EntryDocument(namespace, tuple(claims))


def parse_backlog(path: Path) -> Backlog:
    return parse_backlog_text(path.read_text(encoding="utf-8"))


def parse_backlog_text(text: str) -> Backlog:
    root = _object(
        yaml.load(text, Loader=_UniqueKeySafeLoader),
        frozenset({"schema_version", "outstanding", "additions"}),
        frozenset({"schema_version", "outstanding", "additions"}),
    )
    if type(root["schema_version"]) is not int or root["schema_version"] != 1:
        raise ValueError("unsupported schema version")
    outstanding: list[BacklogMember] = []
    for value in _sequence(root["outstanding"]):
        row = _object(value, frozenset({"tool", "claim"}), frozenset({"tool", "claim"}))
        tool = ToolId(_string(row["tool"]))
        claim = _claim_ref(row["claim"])
        if claim.namespace != tool:
            raise ValueError("backlog claim namespace differs from tool")
        outstanding.append(BacklogMember(tool, claim))
    additions: list[AdditionNote] = []
    for value in _sequence(root["additions"]):
        row = _object(value, frozenset({"tool", "claim", "reason", "ruling"}), frozenset({"tool", "claim", "reason", "ruling"}))
        tool = ToolId(_string(row["tool"]))
        claim = _claim_ref(row["claim"])
        if claim.namespace != tool:
            raise ValueError("addition note claim namespace differs from tool")
        additions.append(AdditionNote(tool, claim, _string(row["reason"]), _string(row["ruling"])))
    if len(outstanding) != len(set(outstanding)) or len(additions) != len({(note.tool, note.claim) for note in additions}):
        raise ValueError("duplicate backlog or addition identity")
    return Backlog(tuple(outstanding), tuple(additions))
