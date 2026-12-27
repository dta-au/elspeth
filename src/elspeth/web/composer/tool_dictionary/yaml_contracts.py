"""Closed YAML grammar for reviewed Composer inventory obligations."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date
from enum import StrEnum
from pathlib import Path

import yaml
from pydantic import JsonValue, TypeAdapter

from elspeth.web.composer.tool_dictionary.owners import PythonOwnerRef, SymbolRef, ToolId
from elspeth.web.composer.tool_dictionary.records import ClaimRef, ObservationRef, RequirementKind, SharedNamespace
from elspeth.web.composer.yaml_importer import _UniqueKeySafeLoader

WITNESS_ROOT = "tests/fixtures/composer_tool_contracts/observed"
# The tool's own schema, that of its argument model, and the wire schema of either dialect.
CONSTRAINT_LAYERS = frozenset({"semantic", "model", "wire.none", "wire.openai_strict"})
_JSON: TypeAdapter[JsonValue] = TypeAdapter(JsonValue)


@dataclass(frozen=True, slots=True)
class InventoryClaim:
    id: str
    ruling: str


@dataclass(frozen=True, slots=True)
class Replacement:
    old: ClaimRef


@dataclass(frozen=True, slots=True)
class Admitted:
    """The tool ran, and its answer says that the call succeeded."""


@dataclass(frozen=True, slots=True)
class Refused:
    """The tool did not receive the call."""

    code: str


@dataclass(frozen=True, slots=True)
class StatedError:
    """One error of a failed call: its code, or its whole text where the answer has no code."""

    code: str | None
    text: str | None

    def __post_init__(self) -> None:
        if (self.code is None) is (self.text is None):
            raise ValueError("an error has a code, or a text if it has no code")


@dataclass(frozen=True, slots=True)
class Failed:
    """The tool ran, and its answer says that the call failed. These are all errors of the answer, in their order."""

    errors: tuple[StatedError, ...]


type Outcome = Admitted | Refused | Failed


@dataclass(frozen=True, slots=True)
class StatedCall:
    """One call as its arguments are sent, and what has to come of it.

    ``sends`` is ``None`` for a request that leaves the arguments out. That is not the same as sending ``null``.
    """

    sends: str | None
    outcome: Outcome


@dataclass(frozen=True, slots=True)
class StatedRun:
    variant_id: str
    calls: tuple[StatedCall, ...]


@dataclass(frozen=True, slots=True)
class ExcusedRun:
    """A run of the case that shows nothing of the claim, and why it cannot."""

    variant_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class ReviewedCase:
    """A case as one claim cites it. The file states its runs once, and every claim that cites the case answers for all of them."""

    id: str
    recipe: str
    runs: tuple[StatedRun, ...]
    excused: tuple[ExcusedRun, ...] = ()


@dataclass(frozen=True, slots=True)
class ExceptionDefinition:
    id: str
    witness_case: str
    witness_variants: tuple[str, ...]
    witness_assertion: str
    retirement_assertion: str
    retirement_condition: str


NAMED_TEST = re.compile(r"tests/[\w/]+\.py(?:::Test\w+)?::\w+")


class ClaimSelector(StrEnum):
    GRAPH_MUTATIONS = "graph_mutations"
    WEB_PLANNER_FRAMING = "web_planner_framing"
    WEB_TURN = "web_turn"
    PLANNER_TURN = "planner_turn"
    MCP_SESSION = "mcp_session"
    EVERY_PATH = "every_path"
    ACCEPTED_PROPOSAL = "accepted_proposal"


# Claims about a path and not about a tool. No single call shows them, so that named tests hold them.
PATH_CLAIMS = frozenset(ClaimSelector) - {ClaimSelector.WEB_PLANNER_FRAMING}


@dataclass(frozen=True, slots=True)
class RulingBasis:
    """The maintainer decided the rule. The text says what was decided, and no more."""

    date: date
    says: str


@dataclass(frozen=True, slots=True)
class ImplementationBasis:
    """The implementation owner decides the rule. If a model is told the same, the sentence is quoted from its text."""

    teaching: str | None


@dataclass(frozen=True, slots=True)
class FindingBasis:
    """Nothing settles the rule yet. Such a claim proves nothing. The public page shows both texts.

    ``because`` says why a reviewed claim was taken back. A question that takes the place of one has to say it.
    """

    question: str
    because: str | None = None


@dataclass(frozen=True, slots=True)
class SharedBasis:
    """A shared claim is held to the base word for word, and names its review in one text."""

    ruling: str


type Basis = RulingBasis | ImplementationBasis | FindingBasis | SharedBasis


@dataclass(frozen=True, slots=True)
class ClaimOwner:
    """Code that decides a claim's rule. ``part`` says which part of it, or is ``None`` for the one owner of a whole rule."""

    ref: PythonOwnerRef
    part: str | None


@dataclass(frozen=True, slots=True)
class OutOfReach:
    """A path on which no call can show what the claim says, and why. A run on it that does is an error."""

    path: str
    reason: str


@dataclass(frozen=True, slots=True)
class ReviewedClaim:
    id: str
    kind: RequirementKind
    rule: str
    basis: Basis
    owners: tuple[ClaimOwner, ...]
    assertion_id: str
    replaces: tuple[Replacement, ...]
    cases: tuple[ReviewedCase, ...]
    exceptions: tuple[ExceptionDefinition, ...]
    applies: ClaimSelector | None = None
    # What the schemas of the tool forbid, written out as (layer, place). The live schemas have to say the same.
    constraints: tuple[tuple[str, str], ...] = ()
    out_of_reach: tuple[OutOfReach, ...] = ()


@dataclass(frozen=True, slots=True)
class SharedQuestion:
    """A matter of a path that nothing settles yet. It names no assertion, so that nobody can take it for a proof.

    It takes nothing from the verdict of a tool. The dictionary is not complete while one is open.
    """

    id: str
    kind: RequirementKind
    rule: str
    basis: FindingBasis
    owners: tuple[ClaimOwner, ...]
    replaces: tuple[Replacement, ...]
    applies: ClaimSelector


type Claim = InventoryClaim | ReviewedClaim | SharedQuestion


@dataclass(frozen=True, slots=True)
class EntryDocument:
    namespace: ToolId
    claims: tuple[Claim, ...]
    # A tool that a strict request sends without the strict form, and the open objects in its arguments that are the reason.
    not_strict_because_open: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SharedDocument:
    namespace: SharedNamespace
    claims: tuple[ReviewedClaim, ...]
    questions: tuple[SharedQuestion, ...] = ()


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


def _load_document(text: str) -> JsonValue:
    """Only JSON-shaped values may enter the grammar, including inside nested YAML sequences."""
    return _JSON.validate_python(yaml.load(text, Loader=_UniqueKeySafeLoader), strict=True)


def _object(value: JsonValue, fields: frozenset[str], required: frozenset[str]) -> dict[str, JsonValue]:
    if type(value) is not dict:
        raise ValueError("expected YAML mapping with string keys")
    if not required <= value.keys() or not value.keys() <= fields:
        raise ValueError(f"unexpected or missing YAML fields: {sorted(set(value) ^ set(required))}")
    return value


def _string(value: JsonValue) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError("expected nonempty YAML string")
    return value


def _sequence(value: JsonValue) -> list[JsonValue]:
    if type(value) is not list:
        raise ValueError("expected YAML sequence")
    return value


def _claim_ref(value: JsonValue) -> ClaimRef:
    row = _object(value, frozenset({"namespace", "claim_id"}), frozenset({"namespace", "claim_id"}))
    name = _string(row["namespace"])
    namespace = SharedNamespace.SHARED if name == "shared" else ToolId(name)
    return ClaimRef(namespace, _string(row["claim_id"]))


def _owner(value: JsonValue) -> PythonOwnerRef:
    row = _object(value, frozenset({"module", "qualname", "selector"}), frozenset({"module", "qualname"}))
    selector = tuple(_string(item) for item in _sequence(row["selector"])) if "selector" in row else ()
    return PythonOwnerRef(SymbolRef(_string(row["module"]), _string(row["qualname"])), selector)


def _owners(row: dict[str, JsonValue]) -> tuple[ClaimOwner, ...]:
    """One owner decides the whole rule. Where several decide it, each is named with its part."""
    if "implementation_owner" in row:
        return (ClaimOwner(_owner(row["implementation_owner"]), None),)
    owners: list[ClaimOwner] = []
    for value in _sequence(row["implementation_owners"]):
        item = _object(value, frozenset({"module", "qualname", "selector", "part"}), frozenset({"module", "qualname", "part"}))
        owners.append(ClaimOwner(_owner({key: entry for key, entry in item.items() if key != "part"}), _string(item["part"])))
    if len(owners) < 2 or len({owner.ref for owner in owners}) != len(owners):
        raise ValueError("a list of owners names two or more different ones")
    return tuple(owners)


def _unique_json_object(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate JSON object key")
    return dict(pairs)


def _refuse_json_constant(token: str) -> JsonValue:
    raise ValueError(f"non-JSON constant {token}")


def _variants(value: JsonValue) -> tuple[str, ...]:
    variants = tuple(_string(item) for item in _sequence(value))
    if not variants:
        raise ValueError("a group of runs names no run")
    return variants


def _constraints(value: JsonValue) -> tuple[tuple[str, str], ...]:
    found: list[tuple[str, str]] = []
    for item in _sequence(value):
        row = _object(item, frozenset({"layers", "at"}), frozenset({"layers", "at"}))
        layers, places = ([_string(part) for part in _sequence(row[name])] for name in ("layers", "at"))
        if not layers or not places or not set(layers) <= CONSTRAINT_LAYERS or any(not place.startswith("/") for place in places):
            raise ValueError(f"a constraint names known layers and a place in their schema: {layers} {places}")
        found.extend((layer, place) for layer in layers for place in places)
    if not found or len(set(found)) != len(found):
        raise ValueError("constraints are stated once each")
    return tuple(sorted(found))


def _error(value: JsonValue) -> StatedError:
    row = _object(value, frozenset({"code", "text"}), frozenset())
    if len(row) != 1:
        raise ValueError("an error has a code, or a text if it has no code")
    return StatedError(_string(row["code"]) if "code" in row else None, _string(row["text"]) if "text" in row else None)


def _outcome(row: dict[str, JsonValue]) -> Outcome:
    outcome, told = _string(row["outcome"]), row.keys() & {"code", "errors"}
    if outcome == "admitted" and not told:
        return Admitted()
    if outcome == "refused" and told == {"code"}:
        return Refused(_string(row["code"]))
    if outcome == "failed" and told == {"errors"} and (errors := tuple(_error(item) for item in _sequence(row["errors"]))):
        return Failed(errors)
    raise ValueError(f"a call is admitted, refused with a code, or failed with errors: {outcome}")


def _out_of_reach(value: JsonValue) -> tuple[OutOfReach, ...]:
    found: list[OutOfReach] = []
    for item in _sequence(value):
        row = _object(item, frozenset({"paths", "reason"}), frozenset({"paths", "reason"}))
        reason, paths = _string(row["reason"]), [_string(path) for path in _sequence(row["paths"])]
        found.extend(OutOfReach(path, reason) for path in paths)
    if not found or len({item.path for item in found}) != len(found):
        raise ValueError("a path out of reach is named once, with its reason")
    return tuple(found)


def _call(value: JsonValue) -> StatedCall:
    row = _object(value, frozenset({"sends", "leaves_out", "outcome", "code", "errors"}), frozenset({"outcome"}))
    if ("sends" in row) is ("leaves_out" in row) or ("leaves_out" in row and row["leaves_out"] != "arguments"):
        raise ValueError("a call sends its arguments or leaves them out")
    sends = _string(row["sends"]) if "sends" in row else None
    if sends is not None:
        json.loads(sends, object_pairs_hook=_unique_json_object, parse_constant=_refuse_json_constant)
    return StatedCall(sends, _outcome(row))


def _case(value: JsonValue) -> ReviewedCase:
    fields = frozenset({"id", "recipe", "runs"})
    row = _object(value, fields, fields)
    case_id = _string(row["id"])
    runs: dict[str, StatedRun] = {}
    for item in _sequence(row["runs"]):
        group = _object(item, frozenset({"variants", "calls"}), frozenset({"variants", "calls"}))
        calls = tuple(_call(call) for call in _sequence(group["calls"]))
        if not calls:
            raise ValueError(f"a run without a call: {case_id}")
        for variant in _variants(group["variants"]):
            if variant in runs:
                raise ValueError(f"duplicate run: {case_id}/{variant}")
            runs[variant] = StatedRun(variant, calls)
    if not runs:
        raise ValueError(f"a case without a run: {case_id}")
    return ReviewedCase(case_id, _string(row["recipe"]), tuple(runs.values()))


def _cited_case(value: JsonValue, cases: dict[str, ReviewedCase]) -> ReviewedCase:
    row = _object(value, frozenset({"id", "silent"}), frozenset({"id"}))
    case_id = _string(row["id"])
    if case_id not in cases:
        raise ValueError(f"claim cites a case that its file does not state: {case_id}")
    case = cases[case_id]
    excused: dict[str, ExcusedRun] = {}
    for item in _sequence(row["silent"]) if "silent" in row else []:
        group = _object(item, frozenset({"variants", "reason"}), frozenset({"variants", "reason"}))
        for variant in _variants(group["variants"]):
            if variant in excused or variant not in {run.variant_id for run in case.runs}:
                raise ValueError(f"excuse for a run that is not in the case, or that has one already: {case_id}/{variant}")
            excused[variant] = ExcusedRun(variant, _string(group["reason"]))
    return replace(case, excused=tuple(excused.values()))


_COMMIT = re.compile(r"[0-9a-f]{40}")
_ENVELOPE_FIELDS = frozenset({"schema_version", "tool", "case_id", "observed_on", "variants", "blocks"})
# The variant body (path ... steps) is decoded by the later observation-meaning records; identity needs variant_id.
_VARIANT_FIELDS = frozenset({"variant_id", "path", "carrier", "dialect", "admission", "lifecycle", "offer_profile", "steps"})


def decode_witness_identities(raw: bytes, tool: ToolId, case_id: str) -> frozenset[ObservationRef]:
    """The one strict decoder of a case-file observation envelope's identities, for every witness reader."""
    try:
        document: JsonValue = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_json_object, parse_constant=_refuse_json_constant)
        envelope = _object(document, _ENVELOPE_FIELDS, _ENVELOPE_FIELDS)
        if type(envelope["schema_version"]) is not int or envelope["schema_version"] != 2:
            raise ValueError("unsupported schema version")
        if _COMMIT.fullmatch(_string(envelope["observed_on"])) is None:
            raise ValueError("observed_on is not a commit")
        variants = _sequence(envelope["variants"])
        if not variants:
            raise ValueError("no variants")
        variant_ids = [_string(_object(item, _VARIANT_FIELDS, frozenset({"variant_id"}))["variant_id"]) for item in variants]
        envelope_tool, envelope_case = _string(envelope["tool"]), _string(envelope["case_id"])
    except ValueError as exc:
        raise ValueError(f"exception witness is not an observation envelope: {tool.value}/{case_id}: {exc}") from exc
    if envelope_tool != tool.value or envelope_case != case_id:
        raise ValueError(f"exception witness envelope identity differs from its path: {tool.value}/{case_id}")
    identities = frozenset(ObservationRef(tool, case_id, variant_id) for variant_id in variant_ids)
    if len(identities) != len(variant_ids):
        raise ValueError(f"duplicate witness variant identity: {tool.value}/{case_id}")
    return identities


def _filesystem_witness_reader(source_root: Path | None) -> Callable[[ToolId, str], bytes | None]:
    def read(namespace: ToolId, case: str) -> bytes | None:
        if source_root is None:
            return None
        path = source_root / WITNESS_ROOT / namespace.value / f"{case}.json"
        return path.read_bytes() if path.is_file() else None

    return read


def _exception(
    value: JsonValue, namespace: ToolId, source_root: Path | None, witness_reader: Callable[[ToolId, str], bytes | None] | None
) -> ExceptionDefinition:
    fields = frozenset({"id", "witness_case", "witness_variants", "witness_assertion", "retirement_assertion", "retirement_condition"})
    row = _object(value, fields, fields)
    case = _string(row["witness_case"])
    variants = tuple(_string(item) for item in _sequence(row["witness_variants"]))
    if len(set(variants)) != len(variants):
        raise ValueError(f"duplicate requested witness variant: {namespace.value}/{case}")
    raw = (witness_reader or _filesystem_witness_reader(source_root))(namespace, case)
    if not variants or raw is None:
        raise ValueError("exception witness observation missing")
    witnessed = decode_witness_identities(raw, namespace, case)
    missing = [variant for variant in variants if ObservationRef(namespace, case, variant) not in witnessed]
    if missing:
        raise ValueError(f"missing witness variants: {namespace.value}/{case}: {', '.join(missing)}")
    return ExceptionDefinition(
        _string(row["id"]),
        case,
        variants,
        _string(row["witness_assertion"]),
        _string(row["retirement_assertion"]),
        _string(row["retirement_condition"]),
    )


def _basis(value: JsonValue) -> Basis:
    """What a tool's claim rests on: exactly one of a ruling, its implementation owner, or an open question."""
    row = _object(value, frozenset({"kind", "date", "says", "teaching", "question", "because"}), frozenset({"kind"}))
    kind, fields = _string(row["kind"]), row.keys() - {"kind"}
    if kind == "ruling" and fields == {"date", "says"}:
        return RulingBasis(date.fromisoformat(_string(row["date"])), _string(row["says"]))
    if kind == "implementation" and fields <= {"teaching"}:
        return ImplementationBasis(_string(row["teaching"]) if "teaching" in row else None)
    if kind == "finding" and {"question"} <= fields <= {"question", "because"}:
        return FindingBasis(_string(row["question"]), _string(row["because"]) if "because" in row else None)
    raise ValueError(f"claim basis has the wrong fields: {kind}: {sorted(fields)}")


def parse_entry(path: Path) -> EntryDocument:
    return parse_entry_text(path.read_text(encoding="utf-8"), path.stem, source_root=path.parents[3])


def _open_objects(value: JsonValue, namespace: ToolId) -> tuple[str, ...]:
    """The strict form cannot describe an object whose keys the schema leaves open. The file names each by its JSON pointer."""
    paths = tuple(_string(item) for item in _sequence(value))
    if namespace.value == "shared" or not paths or paths != tuple(sorted(set(paths))) or any(not path.startswith("/") for path in paths):
        raise ValueError(f"a tool names its open objects once each and in order: {namespace.value}")
    return paths


def names_a_test(text: str) -> bool:
    return NAMED_TEST.fullmatch(text) is not None


def parse_shared(path: Path) -> SharedDocument:
    if path.stem != "shared":
        raise ValueError("shared document has wrong stem")
    document = parse_entry_text(path.read_text(encoding="utf-8"), "shared", source_root=path.parents[3])
    if any(isinstance(claim, InventoryClaim) or claim.applies is None for claim in document.claims):
        raise ValueError("shared claims require a selector and reviewed claim shape")
    return SharedDocument(
        SharedNamespace.SHARED,
        tuple(claim for claim in document.claims if isinstance(claim, ReviewedClaim)),
        tuple(claim for claim in document.claims if isinstance(claim, SharedQuestion)),
    )


def _shared_question(
    claim_id: str,
    row: dict[str, JsonValue],
    replacements: tuple[Replacement, ...],
) -> SharedQuestion:
    basis = _basis(row["basis"])
    if not isinstance(basis, FindingBasis):
        raise ValueError(f"a shared claim names its review. Only an open question has a basis: {claim_id}")
    if row.keys() & {"assertion", "cases", "exceptions", "constraints", "out_of_reach"}:
        raise ValueError(f"an open shared question proves nothing, so that it names no assertion and no run: {claim_id}")
    if basis.because is not None and not replacements:
        raise ValueError(f"a question says why it takes the place of a claim, and names none: {claim_id}")
    applies = _selector(row)
    if applies not in PATH_CLAIMS:
        raise ValueError(f"a shared question is about a path: {claim_id}")
    return SharedQuestion(claim_id, RequirementKind(_string(row["kind"])), _string(row["rule"]), basis, _owners(row), replacements, applies)


def _selector(row: dict[str, JsonValue]) -> ClaimSelector | None:
    if "applies" not in row:
        return None
    selector = _object(row["applies"], frozenset({"selector"}), frozenset({"selector"}))
    return ClaimSelector(_string(selector["selector"]))


def parse_entry_text(
    text: str, stem: str, *, source_root: Path | None = None, witness_reader: Callable[[ToolId, str], bytes | None] | None = None
) -> EntryDocument:
    root = _object(
        _load_document(text),
        frozenset({"schema_version", "namespace", "not_strict_because_open", "cases", "claims"}),
        frozenset({"schema_version", "namespace", "claims"}),
    )
    if type(root["schema_version"]) is not int or root["schema_version"] != 1:
        raise ValueError("unsupported schema version")
    namespace = ToolId(_string(root["namespace"]))
    if namespace.value != stem:
        raise ValueError(f"entry stem/namespace mismatch: {stem} != {namespace.value}")
    opens = _open_objects(root["not_strict_because_open"], namespace) if "not_strict_because_open" in root else ()
    stated = [_case(item) for item in _sequence(root["cases"])] if "cases" in root else []
    by_id = {case.id: case for case in stated}
    if len(by_id) != len(stated):
        raise ValueError(f"duplicate case id: {namespace.value}")
    cited: set[str] = set()
    claims: list[Claim] = []
    for value in _sequence(root["claims"]):
        row = _object(
            value,
            frozenset(
                {
                    "id",
                    "kind",
                    "ruling",
                    "basis",
                    "rule",
                    "implementation_owner",
                    "implementation_owners",
                    "assertion",
                    "replaces",
                    "cases",
                    "exceptions",
                    "applies",
                    "constraints",
                    "out_of_reach",
                }
            ),
            frozenset({"id", "kind"}),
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
        asked = namespace.value == "shared" and "basis" in row and "ruling" not in row
        if (
            not {"rule"} | (set() if asked else {"assertion"}) <= row.keys()
            or len(row.keys() & {"implementation_owner", "implementation_owners"}) != 1
        ):
            raise ValueError("reviewed claim requires rule, assertion and either one owner or a list of them")
        source = "ruling" if namespace.value == "shared" and not asked else "basis"
        if row.keys() & {"ruling", "basis"} != {source}:
            raise ValueError(f"reviewed claim must name its {source} and nothing else as its source: {namespace.value}/{claim_id}")
        replacements = tuple(Replacement(_claim_ref(item)) for item in _sequence(row["replaces"])) if "replaces" in row else ()
        for replacement in replacements:
            if (replacement.old.namespace is SharedNamespace.SHARED) != (namespace.value == "shared"):
                if namespace.value == "shared":
                    raise ValueError(f"shared claim cannot replace a backlog member: {claim_id}")
                raise ValueError(f"tool claim cannot replace a shared claim: {namespace.value}/{claim_id}")
        replaced: set[ClaimRef] = set()
        for replacement in replacements:
            old = replacement.old
            if old in replaced:
                raise ValueError(f"duplicate replacement pair: {old.namespace.value}/{old.claim_id} -> {namespace.value}/{claim_id}")
            replaced.add(old)
        if asked:
            claims.append(_shared_question(claim_id, row, replacements))
            continue
        case_rows = _sequence(row["cases"]) if "cases" in row else []
        if case_rows and namespace.value == "shared":
            raise ValueError(f"a shared claim is held by a named test, not by a tool's runs: {claim_id}")
        cases = tuple(_cited_case(item, by_id) for item in case_rows)
        cited.update(case.id for case in cases)
        case_ids: set[str] = set()
        for case in cases:
            if case.id in case_ids:
                raise ValueError(f"duplicate case id: {namespace.value}/{claim_id}: {case.id}")
            case_ids.add(case.id)
        exception_rows = _sequence(row["exceptions"]) if "exceptions" in row else []
        # A witness observation is (tool, case, variant); the shared namespace is not a tool, and this grammar's
        # exception carries no per-observation tool, so a shared exception has no observation identity to check.
        if exception_rows and namespace.value == "shared":
            raise ValueError(f"shared claim exception has no tool for its witness observation: {claim_id}")
        exceptions = tuple(_exception(item, namespace, source_root, witness_reader) for item in exception_rows)
        exception_ids: set[str] = set()
        for exception in exceptions:
            if exception.id in exception_ids:
                raise ValueError(f"duplicate exception id: {namespace.value}/{claim_id}: {exception.id}")
            exception_ids.add(exception.id)
        applies = _selector(row)
        if (namespace.value == "shared") != (applies is not None):
            raise ValueError("only shared claims use the closed selector")
        if applies in PATH_CLAIMS and not names_a_test(_string(row["assertion"])):
            raise ValueError(f"a claim about a path is held by a named test, not by a tool's runs: {claim_id}")
        if "out_of_reach" in row and namespace.value == "shared":
            raise ValueError(f"a shared claim names its paths by its selector: {claim_id}")
        claims.append(
            ReviewedClaim(
                claim_id,
                RequirementKind(kind),
                _string(row["rule"]),
                SharedBasis(_string(row["ruling"])) if source == "ruling" else _basis(row["basis"]),
                _owners(row),
                _string(row["assertion"]),
                replacements,
                cases,
                exceptions,
                applies,
                _constraints(row["constraints"]) if "constraints" in row else (),
                _out_of_reach(row["out_of_reach"]) if "out_of_reach" in row else (),
            )
        )
    if len(claims) != len({claim.id for claim in claims}):
        raise ValueError("duplicate claim identity")
    if by_id.keys() - cited:
        raise ValueError(f"no claim cites the case: {namespace.value}: {sorted(by_id.keys() - cited)}")
    return EntryDocument(namespace, tuple(claims), opens)


def parse_backlog(path: Path) -> Backlog:
    return parse_backlog_text(path.read_text(encoding="utf-8"))


def parse_backlog_text(text: str) -> Backlog:
    root = _object(
        _load_document(text),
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
