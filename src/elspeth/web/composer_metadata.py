"""The named records carried in composition_states.composer_meta."""

from typing import Annotated, Literal, NotRequired, TypedDict, TypeGuard

from pydantic import Field, JsonValue, TypeAdapter, ValidationError, with_config

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.provider_rejection import SafeRequestRejectionData
from elspeth.web.compartments import ChatIngressInput, CompositionIngressRecord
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


@with_config(extra="forbid")
class AdvisorSignoffGateDict(TypedDict):
    """Wire/persistence shape of one advisor sign-off gate fact."""

    status: str
    detail: str
    suggestion: str | None
    for_graph: str
    # elspeth-032ec69c41 (ruling 2026-09-22): the reviewer's own words, bounded
    # and sanitised at the parser (``ADVISOR_NOTE_MAX_CHARS``). REQUIRED and
    # nullable: null is the honest value for every blocker that has no
    # reviewer behind it, and an ABSENT key is writer drift the strict parser
    # refuses rather than defaults.
    note: str | None
    cause: str
    request_rejection: NotRequired[SafeRequestRejectionData]


@with_config(extra="forbid")
class CompletionGatesDict(TypedDict):
    """Wire/persistence shape of the ``completion_gates`` envelope.

    A version-only mapping is the explicit "no gates withheld" value.
    """

    schema_version: int
    advisor_signoff: NotRequired[AdvisorSignoffGateDict]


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
    completion_gates: CompletionGatesDict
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
