"""The named records carried in composition_states.composer_meta."""

from types import MappingProxyType
from typing import Annotated, Final, Literal, NotRequired, TypedDict, TypeGuard

from pydantic import AfterValidator, BeforeValidator, Field, JsonValue, PlainValidator, TypeAdapter, ValidationError, with_config

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.provider_rejection import SafeRequestRejection, SafeRequestRejectionData
from elspeth.web.compartments import ChatIngressInput, CompositionIngressRecord
from elspeth.web.composer.advisor_decision import AdvisorBlockCause
from elspeth.web.sessions.state_envelope import unwrap_state_column

DecisionCategory = Literal[
    "error_routing",
    "identity",
    "model",
    "output",
    "plugin_option",
    "policy_control",
    "source",
]
DecisionProvenance = Literal[
    "composer_selected",
    "default",
    "derived_from_content",
    "explicit_source_required",
    "picked",
    "policy_required",
    "server_stamped",
    "user_acknowledged",
]


@with_config(extra="forbid")
class ImplicitDecisionEntry(TypedDict):
    path: str
    value: JsonValue
    category: DecisionCategory
    provenance: DecisionProvenance
    candidate_alternatives: NotRequired[list[str]]
    note: NotRequired[str]


@with_config(extra="forbid")
class ImplicitDecisionsReport(TypedDict):
    schema_version: Annotated[int, Field(ge=2, le=2)]
    entries: list[ImplicitDecisionEntry]


def _gate_mapping(value: object) -> object:
    if type(value) is MappingProxyType:
        return dict(value)
    if type(value) is not dict:
        raise ValueError("expected a dict or frozen dict")
    return value


def _rejection_wire(value: object) -> SafeRequestRejectionData:
    return SafeRequestRejection.from_wire(value).to_wire()


@with_config(extra="forbid")
class AdvisorSignoffGateDict(TypedDict):
    """Wire/persistence shape of one advisor sign-off gate fact."""

    status: Literal["blocked"]
    detail: Annotated[str, Field(min_length=1)]
    suggestion: str | None
    for_graph: Annotated[str, Field(min_length=1)]
    # elspeth-032ec69c41 (ruling 2026-09-22): the reviewer's own words, bounded
    # and sanitised at the parser (``ADVISOR_NOTE_MAX_CHARS``). REQUIRED and
    # nullable: null is the honest value for every blocker that has no
    # reviewer behind it, and an ABSENT key is writer drift the strict parser
    # refuses rather than defaults.
    note: Annotated[str, Field(min_length=1)] | None
    cause: str
    request_rejection: NotRequired[Annotated[SafeRequestRejectionData, PlainValidator(_rejection_wire)]]


def _check_signoff(signoff: AdvisorSignoffGateDict) -> AdvisorSignoffGateDict:
    try:
        cause = AdvisorBlockCause(signoff["cause"])
    except ValueError as exc:
        raise ValueError("unknown advisor cause") from exc
    rejected = "request_rejection" in signoff
    if (cause is AdvisorBlockCause.REQUEST_REJECTED and not rejected) or (
        rejected and cause not in {AdvisorBlockCause.REQUEST_REJECTED, AdvisorBlockCause.BUDGET_EXHAUSTED}
    ):
        raise ValueError("request-rejected gate must carry its safe rejection descriptor")
    return signoff


COMPLETION_GATES_VERSION: Final = 2


@with_config(extra="forbid")
class CompletionGatesDict(TypedDict):
    """Wire/persistence shape of the ``completion_gates`` envelope.

    A version-only mapping is the explicit "no gates withheld" value.
    """

    schema_version: Annotated[int, Field(ge=COMPLETION_GATES_VERSION, le=COMPLETION_GATES_VERSION)]
    advisor_signoff: NotRequired[Annotated[AdvisorSignoffGateDict, BeforeValidator(_gate_mapping), AfterValidator(_check_signoff)]]


_GateRecord = Annotated[CompletionGatesDict, BeforeValidator(_gate_mapping)]
_GATES = TypeAdapter(_GateRecord)


def read_completion_gates(value: CompletionGatesDict) -> CompletionGatesDict:
    """Direct gate reads and whole-column reads use the same closed record."""
    try:
        return _GATES.validate_python(value, strict=True)
    except ValidationError as exc:
        error = exc.errors(include_input=False)[0]
        field = ".".join(map(str, error["loc"]))
        if field == "schema_version":
            raise ValueError(f"Tier 1: completion_gates.schema_version must be {COMPLETION_GATES_VERSION}") from exc
        problem = "is required" if error["type"] == "missing" else f"must be valid ({error['msg']})"
        raise ValueError(f"Tier 1: completion_gates.{field} {problem}") from exc


@with_config(extra="forbid")
class LibraryForkFacts(TypedDict):
    entry_id: str
    payload_digest: str
    published_from_session_id: str | None
    compartment_id: str
    version: int


@with_config(extra="forbid")
class SharedImportFile(TypedDict):
    sha256: str
    blob_id: str


@with_config(extra="forbid")
class SharedImportFacts(TypedDict):
    payload_digest: str
    shared_by_user_id: str
    shared_by_username: str
    shared_from_session_id: str
    shared_from_state_id: str
    files: list[SharedImportFile]


@with_config(extra="allow")
class ComposerMetadata(TypedDict, total=False):
    """Each writer contributes its facts and carries other lifecycle keys verbatim."""

    repair_turns_used: Annotated[int, Field(ge=0, le=2)]
    validation_lane: Literal["strict", "authoring_only"]
    ingress: CompositionIngressRecord
    chat_ingress_inputs: list[ChatIngressInput]
    completion_gates: _GateRecord
    implicit_decisions: ImplicitDecisionsReport
    library_fork: LibraryForkFacts
    shared_import: SharedImportFacts


_METADATA = TypeAdapter(ComposerMetadata)


def _is_composer_metadata(raw: object) -> TypeGuard[ComposerMetadata]:
    # Retain the writer's key order, including opaque lifecycle keys. A
    # TypedDict validator emits keys in declaration order instead.
    try:
        _METADATA.validate_python(raw, strict=True)
    except ValidationError:
        return False
    return True


def read_composer_metadata(column: object) -> ComposerMetadata | None:
    """Admit the stored column before it can be carried, hashed or displayed."""
    raw: object = unwrap_state_column(column)
    if raw is None:
        return None
    if not _is_composer_metadata(raw):
        raise AuditIntegrityError("Saved composition state has invalid composer metadata")
    return raw
