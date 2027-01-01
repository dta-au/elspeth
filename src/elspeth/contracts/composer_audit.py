"""Composer tool-call audit primitives (L0).

Captures the per-tool-call decision trail produced when an LLM (or operator)
drives the elspeth-composer to build a pipeline graph. The completed pipeline
YAML is the artefact; this module's records are the *decision trail* — every
tool invocation that produced the artefact, including its arguments, result,
status, and version delta.

Two surfaces consume :class:`ComposerToolInvocation`:

1. The standalone composer MCP server appends one JSONL line per invocation
   to a per-session events sidecar.
2. The web composer service buffers complete invocation records. Its compose
   loop persists redacted assistant/tool responses, state revisions, and
   rejection evidence during phase P4. Those tool rows do not contain the
   invocation envelope; successful P4 clears the corresponding exception
   replay trail. Other route drains persist redacted invocation envelopes in
   chat-message ``tool_calls`` under the ``_kind=audit`` discriminator, using
   ``role=audit`` or linked ``role=tool`` rows as appropriate.

Buffered invocation fields and durable response fields are distinct contracts.
P4 response content can retain a successful dispatch's Composer version and
redacted failure classification, while state bindings identify persisted
revisions. It does not separately persist every invocation field, such as
``version_before`` or dispatch timing. Session revision numbers and Composer
dispatch versions are separate version domains.

Layer: L0 (contracts). Imports nothing above. Canonical-JSON serialization
and SHA-256 hashing happen at L3 construction sites (recorders/dispatchers),
not from this module — that keeps the leaf clean.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Final, Literal, NamedTuple, NotRequired, Protocol, TypedDict, final
from uuid import UUID

from pydantic import JsonValue

from elspeth.contracts.composer_admission import AdmittedOperation
from elspeth.contracts.composer_result_origin import ToolResultVariant
from elspeth.contracts.errors import AuditIntegrityError


class PipelineDispatchAuditPayload(TypedDict):
    """Closed durable binding for one successful pipeline dispatch."""

    tool_call_id: str
    tool_name: str
    status: str
    arguments_hash: str
    result_hash: str
    admission_reference: str


CanonicalValidationCode = Literal[
    "invalid",
    "invalid_choice",
    "invalid_type",
    "invalid_value",
    "missing",
    "out_of_bounds",
    "unexpected",
    "truncated",
]


class CanonicalValidationDiagnostic(TypedDict):
    """Value-free diagnostic projected from a rejected Composer argument."""

    loc: list[str]
    msg: str
    type: CanonicalValidationCode


class ComposerArgErrorPayload(TypedDict):
    """Model feedback and audit payload for a rejected Composer argument."""

    success: Literal[False]
    error_code: str
    error: str
    validation_errors: NotRequired[list[CanonicalValidationDiagnostic]]
    repair_instruction: NotRequired[str]


MAX_TOOL_ARGUMENT_DIAGNOSTIC_CHARS: Final[int] = 4096


class SchemaViolationCode(StrEnum):
    """Closed code for one S-gate violation (S1 T9).

    Schema and model rules share the fixed-message table in ``audit.py``.
    The renderer owns ``truncated``, which describes a count of violations.
    """

    MISSING = "missing"
    UNEXPECTED = "unexpected"
    INVALID_CHOICE = "invalid_choice"
    INVALID_TYPE = "invalid_type"
    INVALID_VALUE = "invalid_value"
    OUT_OF_BOUNDS = "out_of_bounds"
    INVALID = "invalid"


SCHEMA_VIOLATION_MAX_LOC_DEPTH: Final[int] = 4


@final
@dataclass(frozen=True, slots=True)
class SchemaViolation:
    """One closed S-gate violation: where (``loc``) and what kind (``code``).

    ``loc`` holds only schema-declared property names or the generic
    ``field``/``item``/``index`` tokens; the S gate never places a
    model-authored key in it (plan C10). At most four segments.
    """

    loc: tuple[str, ...]
    code: SchemaViolationCode
    remove_root_extras: bool = False

    def __post_init__(self) -> None:
        if type(self.loc) is not tuple or len(self.loc) > SCHEMA_VIOLATION_MAX_LOC_DEPTH:
            raise ValueError("SchemaViolation.loc must be a tuple of at most 4 segments")
        for segment in self.loc:
            if type(segment) is not str or not segment or len(segment) > MAX_TOOL_ARGUMENT_DIAGNOSTIC_CHARS:
                raise ValueError("SchemaViolation.loc segments must be non-empty strings")
        if type(self.code) is not SchemaViolationCode:
            raise ValueError("SchemaViolation.code must be a SchemaViolationCode")
        if type(self.remove_root_extras) is not bool or (
            self.remove_root_extras and (self.loc or self.code is not SchemaViolationCode.UNEXPECTED)
        ):
            raise ValueError("Root property repair requires an unexpected root property")


class ComposerToolStatus(StrEnum):
    """Outcome of a single composer tool dispatch.

    SUCCESS    — the operation completed successfully.
    FAILED     — a refusal with a bound result and unchanged revision, or
                 a database interruption with a cause and no result or final revision.
    ARG_ERROR  — Tier-3 boundary failure. Either ``ToolArgumentError`` was
                 raised by a handler, or pre-dispatch validation rejected
                 the LLM-supplied arguments (JSON decode failure, non-dict
                 arguments, missing schema-required paths).
    CANCELLED  — dispatch was intentionally cancelled by its coordinator.
                 This is a lifecycle outcome, not a plugin defect.
    PLUGIN_CRASH — an unexpected handler exception in system code.
    """

    SUCCESS = "success"
    FAILED = "failed"
    ARG_ERROR = "arg_error"
    CANCELLED = "cancelled"
    PLUGIN_CRASH = "plugin_crash"


DATABASE_FAILURE: Final = ("OperationalError", "database_unavailable")

_DISPLAY_VARIANTS: Final = MappingProxyType(
    {
        (ComposerToolStatus.SUCCESS, True): ToolResultVariant.COMPLETED,
        (ComposerToolStatus.SUCCESS, False): ToolResultVariant.SUBSTITUTION,
        (ComposerToolStatus.FAILED, True): ToolResultVariant.COMPLETED,
        (ComposerToolStatus.FAILED, False): ToolResultVariant.SUBSTITUTION,
        (ComposerToolStatus.ARG_ERROR, True): ToolResultVariant.ARGUMENT_ERROR,
        (ComposerToolStatus.ARG_ERROR, False): ToolResultVariant.ARGUMENT_ERROR,
        (ComposerToolStatus.CANCELLED, False): ToolResultVariant.SUBSTITUTION,
        (ComposerToolStatus.PLUGIN_CRASH, False): ToolResultVariant.SUBSTITUTION,
    }
)


@dataclass(frozen=True, slots=True)
class PublicResultVariants:
    """Attribution shared by public Web invocations and standalone MCP records."""

    canonical: ToolResultVariant | None
    display: ToolResultVariant

    def require_tags(self, fields: Mapping[str, JsonValue]) -> None:
        """Require explicit attribution and omit the canonical tag only for a missing result."""
        for name, expected in (("display_result_variant", self.display), ("result_variant", self.canonical)):
            if (name in fields) != (expected is not None):
                raise AuditIntegrityError("Historical tool audit has an invalid stored result variant")
            if expected is not None:
                tag = fields[name]
                if type(tag) is not str or tag != expected.value:
                    raise AuditIntegrityError("Historical tool audit has an invalid stored result variant")


def display_variant_for(status: ComposerToolStatus, has_canonical: bool) -> ToolResultVariant:
    """Return the display form for a current public invocation."""
    try:
        return _DISPLAY_VARIANTS[status, has_canonical]
    except KeyError as exc:
        raise AuditIntegrityError("Historical tool audit has an invalid stored result variant combination") from exc


def public_result_variants(status: ComposerToolStatus, has_canonical: bool) -> PublicResultVariants:
    display = display_variant_for(status, has_canonical)
    return PublicResultVariants(display if has_canonical else None, display)


def require_staged_proposal(staged_proposal_id: str | None, status: ComposerToolStatus) -> None:
    """Only a successful call can have staged a proposal, named by its canonical UUID."""
    if staged_proposal_id is None:
        return
    try:
        canonical = type(staged_proposal_id) is str and str(UUID(staged_proposal_id)) == staged_proposal_id
    except ValueError:
        canonical = False
    if not canonical or status is not ComposerToolStatus.SUCCESS:
        raise AuditIntegrityError("Tool invocation has an invalid staged proposal")


class ToolArgumentErrorCategory(StrEnum):
    """Closed, value-free reason an ``ARG_ERROR`` dispatch was rejected.

    ``error_class`` names the exception class actually raised; this names
    the stage and kind of the rejection, so shape errors (which a provider
    grammar could have prevented) are distinguishable from value errors
    (which no grammar prevents).

    Wire stage — the provider's argument text never reached the semantic
    contract:

    WIRE_JSON_INVALID  — ``bounded_json_loads`` rejected the text as JSON.
    WIRE_JSON_BOUNDS   — the JSON exceeded the bounded-decoder limits.
    WIRE_NOT_OBJECT    — valid JSON, but not a JSON object.
    WIRE_ENVELOPE      — the web ``set_pipeline`` ``{"pipeline": {...}}``
                         envelope was malformed.

    Semantic stage — the arguments were checked against the tool contract:

    CANONICALIZATION      — the arguments are not canonical JSON.
    MISSING_REQUIRED_PATH — a schema-required (nested) path is absent.
    SCHEMA_SHAPE          — the flat Draft 2020-12 schema failed on a
                            keyword a provider grammar can express.
    SCHEMA_BOUND          — the schema failed on a keyword no provider
                            grammar expresses (length, ``not``, ...).
    MODEL_VALIDATION      — the pydantic arguments model rejected them.

    Call stage — the call itself was refused before its arguments were read:

    TOOL_NOT_OFFERED   — the tool was not in the list sent with the request
                         that this call answers.

    Value stage — the arguments were well-formed but not acceptable:

    PROMPT_BUDGET                      — advisor prompt-size cap.
    DISCOVERY_ONLY                     — a mutation tool on a read-only path.
    DUPLICATE_RESOLVED_INTERPRETATION  — interpretation already resolved.
    RATE_CAP_PER_SESSION_DAY / RATE_CAP_PER_TERM — interpretation caps.
    SEMANTIC_RULE                      — any other handler rule.
    CREDENTIAL_MATERIAL                — the dispatcher's credential scan
                                         refused the arguments before any
                                         handler ran.
    """

    WIRE_JSON_INVALID = "wire_json_invalid"
    WIRE_JSON_BOUNDS = "wire_json_bounds"
    WIRE_NOT_OBJECT = "wire_not_object"
    WIRE_ENVELOPE = "wire_envelope"
    CANONICALIZATION = "canonicalization"
    MISSING_REQUIRED_PATH = "missing_required_path"
    SCHEMA_SHAPE = "schema_shape"
    SCHEMA_BOUND = "schema_bound"
    MODEL_VALIDATION = "model_validation"
    PROMPT_BUDGET = "prompt_budget"
    DISCOVERY_ONLY = "discovery_only"
    DUPLICATE_RESOLVED_INTERPRETATION = "duplicate_resolved_interpretation"
    RATE_CAP_PER_SESSION_DAY = "rate_cap_per_session_day"
    RATE_CAP_PER_TERM = "rate_cap_per_term"
    SEMANTIC_RULE = "semantic_rule"
    CREDENTIAL_MATERIAL = "credential_material"
    TOOL_NOT_OFFERED = "tool_not_offered"


@dataclass(frozen=True, slots=True)
class PrivateFailureFacts:
    """Bounded filtered facts; never part of a public invocation payload."""

    canonical: str = field(repr=False)

    def __post_init__(self) -> None:
        if type(self.canonical) is not str or len(self.canonical.encode("utf-8")) > 8192:
            raise TypeError("private failure facts must be bounded canonical text")


@dataclass(frozen=True, slots=True)
class PrivateReceivedDiagnostic:
    """A bounded received slot independent of provider admission authority."""

    evidence_id: str
    tool_call_id: str
    tool_name: str
    arguments_canonical: str | None = field(repr=False)
    result_canonical: str = field(repr=False)
    raw_arguments: str | None = field(repr=False)

    def __post_init__(self) -> None:
        if any(
            type(value) is not str or not value for value in (self.evidence_id, self.tool_call_id, self.tool_name, self.result_canonical)
        ):
            raise TypeError("private receipt requires owned scalar identity and facts")
        if any(value is not None and type(value) is not str for value in (self.arguments_canonical, self.raw_arguments)):
            raise TypeError("private receipt arguments must be exact strings or absent")


@dataclass(frozen=True, slots=True)
class PrivateToolAuthoring:
    """In-memory received authoring; omitted from invocation wire payloads."""

    tool_call_id: str
    tool_name: str
    arguments_canonical: str | None = field(repr=False)
    authority_arguments_canonical: str | None = field(repr=False)
    raw_arguments: str = field(repr=False)

    def __post_init__(self) -> None:
        if type(self.tool_call_id) is not str or not self.tool_call_id or type(self.tool_name) is not str or not self.tool_name:
            raise TypeError("private authoring requires exact call and tool identity")
        if type(self.raw_arguments) is not str:
            raise TypeError("private authoring wire must be an exact string")
        if any(value is not None and type(value) is not str for value in (self.arguments_canonical, self.authority_arguments_canonical)):
            raise TypeError("private authoring canonical payloads must be exact strings or absent")


class ToolInvocationRecord(TypedDict):
    """One tool call as its recorder holds it, before storage adds its own fields.

    The two authority fields are absent when the call had no separate authority
    arguments. Private evidence and the sent field count are never part of it.
    """

    tool_call_id: str
    tool_name: str
    arguments_canonical: str
    arguments_hash: str
    result_canonical: str | None
    result_hash: str | None
    status: str
    error_class: str | None
    error_message: str | None
    version_before: int
    version_after: int | None
    started_at: str
    finished_at: str
    latency_ms: int
    actor: str
    cache_hit: bool
    authority_arguments_canonical: NotRequired[str | None]
    authority_arguments_hash: NotRequired[str | None]
    error_category: str | None
    strict_sent: bool | None
    wire_conformant: bool | None
    staged_proposal_id: NotRequired[str]


class CanonicalArguments(NamedTuple):
    """The arguments of one call as its record keeps them, replaced only as a whole.

    ``arguments`` sorts its keys. The authority pair keeps the declared order
    of sources and merge branches, which is part of a pipeline; only
    ``set_pipeline`` has it.
    """

    arguments_canonical: str
    arguments_hash: str
    authority_arguments_canonical: str | None = None
    authority_arguments_hash: str | None = None


@dataclass(frozen=True, slots=True)
class ComposerToolInvocation:
    """One composer tool dispatch as recorded for audit.

    Field semantics
    ---------------

    ``arguments_canonical`` / ``arguments_hash``
        RFC 8785 canonical JSON of the LLM-supplied arguments and its
        SHA-256 hex digest. ``arguments_hash == sha256(arguments_canonical)``
        is a Tier-1 invariant: a verifier reading this record back from
        durable storage MUST recompute the digest and crash on mismatch
        (silent coercion of the audit trail is evidence tampering).

    ``authority_arguments_canonical`` / ``authority_arguments_hash``
        Optional set-pipeline-only semantic binding. The generic arguments
        pair retains the exact tool payload shape; this second pair projects
        order-sensitive Composer fields into an unambiguous canonical form.
        Non-``set_pipeline`` records omit both fields from :meth:`to_dict`.

    ``result_canonical`` / ``result_hash``
        Same pair for the dispatch result. ``None`` when the dispatch did
        not complete (``ARG_ERROR`` pre-dispatch sites, ``CANCELLED``,
        interrupted ``FAILED``, ``PLUGIN_CRASH``).

    ``status``
        See :class:`ComposerToolStatus`.

    ``error_class`` / ``error_message``
        Populated on interruptions, ``ARG_ERROR``, ``CANCELLED`` and ``PLUGIN_CRASH``.
        ``error_class`` is the name of the exception class actually raised
        (or constructed) at the recording site, never a hand-written label.
        ``error_message``
        is already-redacted at the dispatch boundary — for
        ``ToolArgumentError`` this is ``exc.args[0]``, which the structured
        constructor composes from the safe-by-design ``(argument, expected,
        actual_type)`` triple. ``CANCELLED`` stores only a closed reason code.
        For ``PLUGIN_CRASH`` callers MUST NOT pass
        ``str(exc)`` because plugin exception messages can carry secrets,
        DB URLs, or filesystem paths; pass only ``type(exc).__name__`` and
        a sanitized summary.

    ``version_before`` / ``version_after``
        :attr:`CompositionState.version` immediately before and after the
        dispatch. ``version_after is None`` on paths that did not complete
        (``ARG_ERROR`` pre-dispatch, interrupted ``FAILED``, ``CANCELLED``, ``PLUGIN_CRASH``).
        ``version_after == version_before`` on cache hits and on dispatches
        that did not mutate state.

    ``cache_hit``
        ``True`` when the dispatch was served from the per-compose-call
        discovery cache without re-running the handler. Cache hits are
        recorded because the LLM made a *new* decision based on the
        cached payload; the original recording (when the cache was
        populated) belongs to a different decision.

    ``started_at`` / ``finished_at`` / ``latency_ms``
        UTC wall-clock window around the dispatch. ``latency_ms`` is
        derived from ``time.monotonic_ns`` at the dispatch site, not from
        the wall-clock pair — wall clocks can step backwards.

    ``actor``
        Stable string identifying who drove the dispatch.
        ``"composer-mcp:cli"`` or ``"composer-web:user-{user_id}"``.

    ``error_category``
        The closed :class:`ToolArgumentErrorCategory` of an ``ARG_ERROR``.
        Required on ``ARG_ERROR`` and ``None`` on every other status.

    ``strict_sent``
        The ``strict`` key sent for this tool on the call that produced it:
        ``True``, ``False`` (an explicit ``strict: false`` was sent), or
        ``None`` (no key was sent: the ``none`` tool-contract dialect, a tool
        name that was not in the sent list, or a surface that sends no wire
        schema, such as standalone MCP).

    ``wire_conformant``
        Whether the provider-authored arguments validated against the wire
        schema they were sent under. Classification only: the flat registry
        schema remains the admission contract. ``None`` exactly where no
        arguments were decoded. There is no implication between the two
        facts: a decoded call on the ``none`` dialect has
        ``strict_sent=None`` and a boolean ``wire_conformant``.

    ``staged_proposal_id``
        The proposal a successful call recorded for approval instead of
        applying its change; ``None`` on every other call. The later commit
        of a pipeline proposal reuses the call ID, so this field is what
        separates the staged call from the executed one. Omitted from
        :meth:`to_dict` when absent.

    ``sent_field_count``
        On ``ARG_ERROR``: how many of the tool's own top-level fields the
        model sent, or ``None`` when no object was decoded. The recorded
        arguments of a refused call can be a placeholder, so they cannot be
        counted instead. Never part of :meth:`to_dict`.

    Immutability and the cross-field check
    --------------------------------------
    Public fields are scalars, ``StrEnum``, or ``datetime``; the optional
    internal authoring receipt is itself an immutable scalar record.
    ``frozen=True`` is sufficient. Deep-freezing exists because
    ``frozen=True`` leaves container contents mutable through the attribute
    reference; these records have no container to reach through, so
    no freeze guard is defined. ``__post_init__`` exists for the
    status/category cross-field check (an argument rejection must say which
    closed category rejected it, and no other status may carry one), the
    result binding and unchanged revision required of a completed refusal,
    and the exact-``bool``-or-``None`` type check on the two wire facts.
    """

    tool_call_id: str
    tool_name: str
    arguments_canonical: str
    arguments_hash: str
    result_canonical: str | None
    result_hash: str | None
    status: ComposerToolStatus
    error_class: str | None
    error_message: str | None
    version_before: int
    version_after: int | None
    started_at: datetime
    finished_at: datetime
    latency_ms: int
    actor: str
    cache_hit: bool = False
    authority_arguments_canonical: str | None = None
    authority_arguments_hash: str | None = None
    error_category: ToolArgumentErrorCategory | None = None
    strict_sent: bool | None = None
    wire_conformant: bool | None = None
    private_authoring: PrivateToolAuthoring | None = field(default=None, repr=False)
    private_failure: PrivateFailureFacts | None = field(default=None, repr=False)
    admission: AdmittedOperation | None = None
    staged_proposal_id: str | None = None
    sent_field_count: int | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        require_staged_proposal(self.staged_proposal_id, self.status)
        if self.sent_field_count is not None:
            if type(self.sent_field_count) is not int or self.sent_field_count < 0:
                raise TypeError("ComposerToolInvocation.sent_field_count must be a count or None")
            if self.status is not ComposerToolStatus.ARG_ERROR:
                raise ValueError(f"ComposerToolInvocation with status {self.status.value} must not carry a sent_field_count")
        if self.admission is not None:
            if type(self.admission) is not AdmittedOperation:
                raise TypeError("invocation admission must be an owned operation")
            if (
                self.admission.tool_name != self.tool_name
                or type(self.version_before) is not int
                or self.admission.scope.version != self.version_before
            ):
                raise ValueError("invocation admission names another tool or revision")
        if self.private_failure is not None and type(self.private_failure) is not PrivateFailureFacts:
            raise TypeError("invocation private failure facts must be owned")
        if self.private_authoring is not None:
            if type(self.private_authoring) is not PrivateToolAuthoring:
                raise TypeError("invocation private authoring must be an owned receipt")
            if self.private_authoring.tool_call_id != self.tool_call_id or self.private_authoring.tool_name != self.tool_name:
                raise ValueError("invocation private authoring names another dispatch")
        if self.error_category is not None and type(self.error_category) is not ToolArgumentErrorCategory:
            raise TypeError("ComposerToolInvocation.error_category must be a ToolArgumentErrorCategory")
        if self.strict_sent is not None and type(self.strict_sent) is not bool:
            raise TypeError(f"ComposerToolInvocation.strict_sent must be bool or None, got {type(self.strict_sent).__name__}")
        if self.wire_conformant is not None and type(self.wire_conformant) is not bool:
            raise TypeError(f"ComposerToolInvocation.wire_conformant must be bool or None, got {type(self.wire_conformant).__name__}")
        if self.status is ComposerToolStatus.ARG_ERROR and self.error_category is None:
            raise ValueError("ComposerToolInvocation with status ARG_ERROR requires an error_category")
        if self.status is ComposerToolStatus.FAILED:
            if self.database_interrupted and self.result_hash is None and self.private_failure is not None:
                if (self.error_class, self.error_message) != DATABASE_FAILURE or self.version_after is not None or self.cache_hit:
                    raise ValueError("Interrupted tool invocation requires a database cause and no final revision")
            elif self.result_canonical is None or self.result_hash is None:
                raise ValueError("Failed composer tool invocation requires a result binding")
            elif self.version_after != self.version_before:
                raise ValueError("Failed composer tool invocation must preserve the revision")
        if self.status is not ComposerToolStatus.ARG_ERROR and self.error_category is not None:
            raise ValueError(f"ComposerToolInvocation with status {self.status.value} must not carry an error_category")

    @property
    def database_interrupted(self) -> bool:
        return self.status is ComposerToolStatus.FAILED and self.result_canonical is None

    def to_dict(self) -> ToolInvocationRecord:
        """JSON-friendly public fields before storage-specific attribution.

        ``started_at``/``finished_at`` are emitted as ISO-8601 strings so
        the dict is directly ``json.dumps``-able. ``status`` becomes its
        string value. The standalone MCP recorder adds result variants
        before buffering or writing a line. Web storage builds its own
        redacted, attributed envelope under ``_kind=audit``.
        Compose-loop P4 response rows use a separate projection and do not
        serialize this complete record.
        """
        record: ToolInvocationRecord = {
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "arguments_canonical": self.arguments_canonical,
            "arguments_hash": self.arguments_hash,
            "result_canonical": self.result_canonical,
            "result_hash": self.result_hash,
            "status": self.status.value,
            "error_class": self.error_class,
            "error_message": self.error_message,
            "version_before": self.version_before,
            "version_after": self.version_after,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat(),
            "latency_ms": self.latency_ms,
            "actor": self.actor,
            "cache_hit": self.cache_hit,
            "authority_arguments_canonical": self.authority_arguments_canonical,
            "authority_arguments_hash": self.authority_arguments_hash,
            "error_category": self.error_category.value if self.error_category is not None else None,
            "strict_sent": self.strict_sent,
            "wire_conformant": self.wire_conformant,
        }
        if self.authority_arguments_canonical is None and self.authority_arguments_hash is None:
            del record["authority_arguments_canonical"]
            del record["authority_arguments_hash"]
        if self.staged_proposal_id is not None:
            record["staged_proposal_id"] = self.staged_proposal_id
        return record


class ComposerToolRecorder(Protocol):
    """Append-only sink for :class:`ComposerToolInvocation` records.

    Implementations:

    - Standalone MCP: writes one JSONL line per invocation to a per-session
      events sidecar (``{scratch}/{session_id}.events.jsonl``) or directly to
      ``{scratch}/sessionless.events.jsonl`` for calls without a session.
    - Web composer: in-memory buffer consumed by compose-loop processing,
      route drains. P4 commits redacted
      response/state/rejection evidence inside the loop; already persisted
      tool turns do not replay their invocations through exception carriers.
      Route drains persist redacted invocation
      envelopes through their own transactional storage paths.

    Recorder calls happen synchronously from the dispatch site. Every
    code path through the dispatcher MUST call ``record(...)`` before
    returning — audit primacy is contractual: audit fires first,
    synchronously, and an unrecorded dispatch did not happen (see the
    ``logging-telemetry-policy`` skill §The Primacy Test).
    The standalone MCP and web-composer
    dispatch sites both implement the same try/finally shape used by
    ``AuditedLLMClient.chat_completion`` to make "audit fires before
    return" structurally enforceable.
    """

    def record(self, invocation: ComposerToolInvocation) -> None:
        """Persist one invocation. Called once per dispatch."""
        ...

    def resolve_session(self, session_id: str) -> None:
        """Hint that the session_id is now resolved.

        Recorders that buffer pre-resolution records use this hook to
        flush. In-memory recorders (e.g.
        :class:`~elspeth.web.composer.audit.BufferingRecorder`) should
        implement this as a no-op — there is nothing to flush.

        Lifting this onto the Protocol (rather than calling
        ``isinstance(recorder, JsonlEventRecorder)`` from the server)
        keeps the abstraction whole: any future recorder
        implementation can opt into pre-resolution behaviour without
        the dispatch site needing to know.
        """
        ...
