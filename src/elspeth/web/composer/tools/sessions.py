"""Composer sessions plane — pipeline-state and interpretation-review handlers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Annotated, Any, Final, Literal, TypedDict, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictInt, field_validator
from pydantic import ValidationError as PydanticValidationError

from elspeth.contracts.blobs import ALLOWED_MIME_TYPES
from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.contracts.composer_effect_receipts import EffectArgumentsDigest, ProposalAcceptance
from elspeth.contracts.composer_interpretation import (
    InterpretationChoice,
    InterpretationEventRecord,
    InterpretationKind,
    InterpretationSource,
)
from elspeth.contracts.composer_state import EdgeType
from elspeth.contracts.enums import OutputMode, is_llm_authored_creation_modality
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.literal_values import literal_values
from elspeth.contracts.sink import FILE_SINK_PLUGIN_SLASH_TEXT
from elspeth.contracts.trust_boundary import observation_boundary, trust_boundary
from elspeth.core.blobs_inline import BLOB_INLINE_AGGREGATE_BYTE_CAP
from elspeth.core.canonical import stable_hash
from elspeth.web.blobs.protocol import BlobQuotaExceededError
from elspeth.web.composer.authority_hashing import composer_authority_hash
from elspeth.web.composer.graph_recovery import component_name_clashes, dangling_edge_ids, qualify_editable_checkpoint
from elspeth.web.composer.inline_prompt_limit import inline_prompt_refusal_message, new_long_inline_prompt
from elspeth.web.composer.path_canonicalization import canonical_sink_local_paths
from elspeth.web.composer.pipeline_custody import (
    finalize_pipeline_custody_sync,
    pipeline_quota_message,
    prepare_pipeline_custody,
    prompt_call_arguments_hash,
    reserve_pipeline_files,
)
from elspeth.web.composer.protocol import (
    INTERPRETATION_RATE_CAP_PER_SESSION_DAY_EXPECTATION,
    INTERPRETATION_RATE_CAP_PER_TERM_EXPECTATION,
    LLM_PROMPT_REVIEW_DRAFT_EXPECTATION,
    LLM_QUERY_PROMPT_EXPECTATION,
    PIPELINE_DECISION_NAME_EXPECTATION,
    REQUEST_INTERPRETATION_REVIEW_KIND_EXPECTATION,
    REQUEST_INTERPRETATION_REVIEW_KIND_VALUES,
    REQUEST_INTERPRETATION_REVIEW_KINDS,
    SOURCE_DATA_CONTRACT_DEMAND_EXPECTATION,
    SOURCE_DATA_CONTRACT_DRAFT_EXPECTATION,
    SOURCE_DATA_CONTRACT_DRAFT_MISMATCH_ACTUAL_TYPE,
    SOURCE_DATA_CONTRACT_EXISTING_SOURCE_EXPECTATION,
    SOURCE_DATA_CONTRACT_MISSING_SOURCE_ACTUAL_TYPE,
    SOURCE_DATA_CONTRACT_TARGET_EXPECTATION,
    ToolArgumentError,
)
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.redaction import (
    SetPipelineArgumentsModel,
    _InlineBlobModel,
    _OmittableString,
    redact_source_storage_path,
)
from elspeth.web.composer.source_demand import (
    build_source_data_contract_draft,
    sample_header_for_source,
)
from elspeth.web.composer.state import (
    COMPOSER_NODE_TYPES,
    CandidateReviewReferenceFacts,
    CompositionState,
    EdgeSpec,
    NodeSpec,
    NodeType,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
    _batch_aware_placement_error,
    _batch_aware_required_input_fields_error,
    _validate_gate_expression,
    _validate_gate_route_parity,
    llm_queries_without_prompt,
    queue_node_contract_error,
)
from elspeth.web.composer.tool_admission import AdmissionCapture, admit_intercepted
from elspeth.web.composer.tools._common import (
    _ECHOED_REVIEW_METADATA_NOTE,
    _ECHOED_SOURCE_AUTHORING_NOTE,
    _FULL_STATE_COMPONENT_ALIAS_SET,
    _LLM_OPTIONS_OWNERSHIP_SCHEMA_NOTE,
    _OUTPUT_OPTIONS_OWNERSHIP_SCHEMA_NOTE,
    _STEP_DESCRIPTION_DESCRIPTION,
    _TRIGGER_CONDITION_DESCRIPTION,
    FailureRouteChoiceError,
    FailureRouteField,
    FailureRouteIntent,
    OmittedFailureRoute,
    PluginPolicyViolation,
    ResolvedFailureRoute,
    ReviewedSourceAuthority,
    ToolContext,
    ToolResult,
    _candidate_credential_wiring_contract_failure,
    _candidate_plugin_policy_failure,
    _candidate_rejection_result,
    _canonical_interpretation_requirement_error,
    _canonicalize_authored_interpretation_requirements,
    _composition_canonical_interpretation_requirement_error,
    _discovery_result,
    _failure_result,
    _merged_component_rejection_result,
    _missing_output_options_repair_error,
    _mutation_result,
    _normalize_echoed_interpretation_requirements,
    _options_with_default_llm_reviews,
    _path_policy_refusal_message,
    _post_mutation_invariant_error,
    _prevalidate_sink,
    _prevalidate_source_for_context,
    _prevalidate_transform_for_context,
    _RejectionOperation,
    _resolver_owned_interpretation_requirement_error,
    _row_union_node_contract_error,
    _runtime_owned_llm_option_error,
    _serialize_full_pipeline_state,
    _serialize_node,
    _serialize_output,
    _serialize_set_pipeline_arguments,
    _serialize_source,
    _server_staged_requirement_boundary,
    _validate_mutation_arguments,
    _validate_plugin_name,
    _validate_sink_path,
    _validate_source_path,
    _validate_transform_provider_config_path,
    normalize_tool_result_validation,
    rejected_component_prefix,
    resolve_failure_route_choice,
    review_reconciliation_failure_message,
    scrape_header_refusal,
    supplied_failure_route,
    validate_composer_file_sink_collision_policy,
)
from elspeth.web.composer.tools.binding import bind_arguments, bind_arguments_with_received
from elspeth.web.composer.tools.blobs import (
    PROMPT_UNCHANGED_NODE_IDS_KEY,
    PROMPT_UNCHANGED_NOTE_KEY,
    _blob_create_payload,
    _blob_creation_provenance,
    _file_inject_node_option_error,
    _llm_authored_inline_prompt_surface_error,
    _persist_prepared_blob_create,
    _prepare_blob_create,
    _PreparedBlobCreate,
    _prompt_and_reviews_unchanged,
    _PromptReplacement,
    _require_blob_tool_authority,
    _resolve_blob_quota_bytes,
    _structured_prompt_template_refusal,
    _whole_prompt_text_replacement,
    _written_options_for_prompt_replacement,
    _written_options_keeping_an_unchanged_prompt,
    prompt_file_size_error,
)
from elspeth.web.composer.tools.declarations import (
    GRAPH_EFFECTS,
    EffectDomain,
    ToolDeclaration,
    ToolEffects,
    ToolKind,
)
from elspeth.web.composer.tools.mutation_responses import PROMPT_UNCHANGED_NOTE
from elspeth.web.composer.tools.pipeline_responses import SET_PIPELINE_RESPONSE
from elspeth.web.composer.tools.sources import (
    _PIPELINE_SOURCE_OPTIONS_SCHEMA_NOTE,
    _data_key_advice,
    _drop_echoed_source_authoring,
    _file_implied_options,
    _header_only_inline_csv_conflict,
    _json_format_error,
    _options_with_derived_guarantees,
    _options_with_source_blob_review,
    _planner_guarantee_stamp_error,
    _reject_manual_source_authoring,
    _reject_manual_source_blob_ref,
    _reject_manual_source_blobs,
    _resolve_source_blob,
    _ResolvedSourceBlob,
    _source_authoring_options,
    _source_component_id,
)
from elspeth.web.composer.tools.state_inspection import bounded_state_inspection, enforce_state_inspection_limit
from elspeth.web.composer.tools.state_responses import (
    PIPELINE_STATE_RESPONSE_CONTRACT,
    has_duplicate_component_identities,
    pipeline_state_changes,
)
from elspeth.web.execution._validation_materialization import llm_prompt_file_scalar_field
from elspeth.web.interpretation_state import (
    BACKEND_AUTO_SURFACE_TOOL_CALL_PREFIX,
    INTERPRETATION_REQUIREMENTS_KEY,
    SOURCE_AUTHORING_KEY,
    InterpretationReviewCapacityError,
    UnknownInterpretationRequirementError,
    composition_review_contract_error,
    current_source_data_contract_demand,
    interpretation_sites,
    is_registered_decision_term,
    llm_prompt_review_refusal,
    open_unfit_reviews,
    parse_interpretation_requirements,
    prompt_review_draft_from_options,
    reconcile_authoritative_reviews,
    source_demand_refusal,
    source_name_from_component_id,
    transform_vague_term_site_tuples,
    vague_term_wiring_count,
    validate_pipeline_decision_node_semantics,
    with_prompt_shield_reviews,
)
from elspeth.web.provider_config_policy import (
    web_aws_s3_endpoint_url_policy_error,
)
from elspeth.web.sessions.protocol import InterpretationResolveError, PendingInterpretationCreationResult
from elspeth.web.validation import (
    _validate_accepted_value_content,
    reject_credential_material,
)

ADVISOR_TRIGGER_PROACTIVE_SECURITY: Final = "proactive_security_safety"

ADVISOR_TRIGGER_PROACTIVE_RED_LISTED: Final = "proactive_red_listed_plugin"

ADVISOR_TRIGGER_CANNOT_COMPLETE: Final = "cannot_complete"

ADVISOR_TRIGGER_VALUES: Final[tuple[str, ...]] = (
    ADVISOR_TRIGGER_PROACTIVE_SECURITY,
    ADVISOR_TRIGGER_PROACTIVE_RED_LISTED,
    ADVISOR_TRIGGER_CANNOT_COMPLETE,
)

# Backend-synthesized triggers for the deterministic advisor checkpoints
# (early/end). Deliberately NOT in ADVISOR_TRIGGER_VALUES: those are the
# LLM-selectable set validated against Tier-3 input; these are produced by the
# trusted compose loop itself and bypass the Tier-3 trigger allowlist.
ADVISOR_TRIGGER_DETERMINISTIC_EARLY: Final = "deterministic_early_checkpoint"

ADVISOR_TRIGGER_DETERMINISTIC_END: Final = "deterministic_end_checkpoint"

# How many defective components one full-replacement rejection lists. A
# reporting cap only — every component that fails still fails, and the
# components past the cap are counted in the envelope rather than dropped
# silently. Sized so a whole small pipeline's defects fit in one repair turn
# without turning the feedback into a wall the model cannot act on. MUST be
# > 0: at 0 a failing component would record no envelope, so
# ``_collected_component_failure`` would answer ``None`` and section 4 would
# run spec construction on a component set that never passed its gates —
# a ``KeyError`` on the canonicalized options maps instead of a rejection.
_MAX_REPORTED_COMPONENT_REJECTIONS: Final[int] = 8


class RequestAdvisorHintArgumentsModel(BaseModel):
    """Public advisor input; backend checkpoint fields are not authorable."""

    trigger: Literal["proactive_security_safety", "proactive_red_listed_plugin", "cannot_complete"]
    problem_summary: str = Field(max_length=2000)
    recent_errors: list[Annotated[str, Field(max_length=2000)]] = Field(max_length=5)
    attempted_actions: list[Annotated[str, Field(max_length=2000)]] = Field(max_length=8)
    schema_excerpt: _OmittableString = Field(default=None, max_length=8000)

    model_config = ConfigDict(extra="forbid")


class GetPipelineStateArgumentsModel(BaseModel):
    component: _OmittableString = None
    since_start: bool = False
    field_path: str | None = Field(default=None, max_length=512)
    offset_chars: StrictInt = Field(default=0, ge=0)
    expected_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    model_config = ConfigDict(extra="forbid")


class _RequestInterpretationReviewArgumentsModel(BaseModel):
    """Tier-3 trust-boundary model for the ``request_interpretation_review`` tool.

    All fields are LLM-supplied and constrained mechanically:

    * ``affected_node_id`` — short identifier; 256-char cap matches the wire
      cap used by ``upsert_node.id``.
    * ``kind`` — closed request-tool interpretation class; backend-only
      prompt-template surfacing is excluded by the field validator.
    * ``user_term`` and ``llm_draft`` — capped at 8192 chars to defend against
      pathological inputs that would distend the audit row beyond the
      schema's 8192-byte expectation (see ``interpretation_events_table``
      column definitions; the schema-level body limit also bounds these
      at the ASGI boundary).
    * ``llm_draft`` is optional (elspeth-9d59c33480): when omitted, the
      handler resolves the draft from the staged requirement site
      server-side. Requiring the LLM to re-emit staged draft bytes through
      tool-call JSON made multiline drafts deterministically unmatchable
      (real newlines vs escape sequences).

    ``extra="forbid"`` rejects unknown keys structurally so a misrouted
    argument shape (e.g., the LLM passing ``id`` instead of
    ``affected_node_id``) fails fast with a clear ARG_ERROR rather than
    silently dropping the typo and validating a partial payload.
    """

    affected_node_id: str = Field(min_length=1, max_length=256)
    kind: InterpretationKind = Field(json_schema_extra={"enum": list(REQUEST_INTERPRETATION_REVIEW_KIND_VALUES)})
    user_term: str = Field(min_length=1, max_length=8192)
    llm_draft: _OmittableString = Field(default=None, min_length=1, max_length=8192)

    model_config = ConfigDict(extra="forbid")

    @field_validator("llm_draft", mode="before")
    @classmethod
    def _draft_length_recovery(cls, value: object) -> object:
        if isinstance(value, str) and len(value) > 8192:
            raise ToolArgumentError(
                code="semantic_rule",
                argument="llm_draft",
                expected=(
                    "an inline review draft of at most 8192 characters; omit llm_draft to use the exact staged draft (pass null if the schema requires the key), "
                    "or ask the user for a shorter review draft"
                ),
                actual_type="review draft exceeds the 8192-character inline limit",
            )
        return value

    @field_validator("kind")
    @classmethod
    def _kind_must_be_requestable(cls, value: InterpretationKind) -> InterpretationKind:
        if value not in REQUEST_INTERPRETATION_REVIEW_KINDS:
            raise ToolArgumentError(
                code="semantic_rule",
                argument="kind",
                expected=REQUEST_INTERPRETATION_REVIEW_KIND_EXPECTATION,
                actual_type=("llm_prompt_template — leave review to the backend at turn finalization. Do not request it."),
            )
        return value


def _validate_source_artifact_review_content(value: str) -> None:
    """Validate generated source-artifact review text.

    Invented-source reviews carry source artifacts (CSV/JSONL/URL lists), not
    single-phrase interpretation text. They may be multiline, but still must
    not carry template metacharacters, credential-shaped content, or
    non-whitespace control characters.
    """

    if "{{" in value or "}}" in value:
        raise ValueError("source artifact review content must not contain template metacharacters {{ or }}")
    for character in value:
        codepoint = ord(character)
        if codepoint == 0x7F or (codepoint < 0x20 and character not in "\t\n\r"):
            raise ValueError("source artifact review content must not contain non-printable control characters")
    reject_credential_material(value)


def _validate_review_draft_content(kind: InterpretationKind, draft: str) -> None:
    """Tier-3 content gate for a review draft, provided or staged-resolved.

    One dispatch shared by both draft origins (elspeth-9d59c33480): the
    LLM-submitted ``llm_draft`` and the staged requirement draft the handler
    resolves server-side when ``llm_draft`` is omitted. Every draft that can
    become a persisted review event passes this gate, so the origin cannot
    weaken the invariant. Raises :class:`ToolArgumentError` (ARG_ERROR, not a
    Tier-1 crash) — the LLM recovers by re-staging compliant content.

    Prompt-template reviews deliberately carry real Jinja such as
    ``{{ row.html }}``, so they keep only the credential prefilter and skip
    the accepted-value/source-artifact validators.
    """
    try:
        reject_credential_material(draft)
    except ValueError as exc:
        raise ToolArgumentError(
            code="semantic_rule",
            argument="llm_draft",
            expected="content that does not match a known credential shape",
            actual_type="credential-shaped content rejected at the tool boundary",
        ) from exc
    if kind in {
        InterpretationKind.VAGUE_TERM,
        InterpretationKind.PIPELINE_DECISION,
        InterpretationKind.LLM_MODEL_CHOICE,
    }:
        # ``llm_model_choice`` drafts are short model identifier strings
        # (e.g. ``anthropic/claude-sonnet-4.5``) selected from a catalog
        # at compose time; they are treated as accepted-value content
        # because they flow into the runtime config as-is, never as
        # template fragments — the same content rules apply (no Jinja,
        # no control characters, no credential shapes).
        try:
            _validate_accepted_value_content(draft)
        except ValueError as exc:
            raise ToolArgumentError(
                code="semantic_rule",
                argument="llm_draft",
                expected="review content that passes the reported rule; correct that issue and request the review again",
                actual_type=str(exc),
            ) from exc
    elif kind is InterpretationKind.INVENTED_SOURCE:
        try:
            _validate_source_artifact_review_content(draft)
        except ValueError as exc:
            raise ToolArgumentError(
                code="semantic_rule",
                argument="llm_draft",
                expected="review content that passes the reported rule; correct that issue and request the review again",
                actual_type=str(exc),
            ) from exc


def _options_with_inline_blob_source_review(
    options: Mapping[str, Any],
    prepared_blob: _PreparedBlobCreate,
    *,
    existing_options: Mapping[str, Any] | None = None,
) -> Mapping[str, Any]:
    """Ensure LLM-authored inline source blobs carry a Class 2 review gate."""
    return _options_with_source_blob_review(
        options,
        mime_type=prepared_blob.mime_type,
        content=prepared_blob.content_bytes.decode("utf-8"),
        existing_options=existing_options,
    )


@observation_boundary(
    tier=3,
    source="LLM composer set_pipeline tool-call pipeline payload (planner-authored nodes/source/sources blocks)",
    source_param="source_block",
    suppresses=("R5",),
    invariant="a non-mapping source block or non-mapping options is returned unchanged; never raises on source_block",
)
def _canonicalize_authored_source_block(
    source_block: Any,
    *,
    source_name: str,
    current_state: CompositionState | None,
) -> Any:
    """Canonicalise one planner-authored source block's review requirements.

    The source-side half of
    :func:`canonicalize_authored_node_review_requirements`, lifted to module
    scope so its Tier-3 shape guards sit on their own boundary parameter
    rather than on a closure variable the enclosing boundary cannot vouch
    for. Copy-on-write and idempotent, exactly like the node arm: a block
    whose options already canonicalise to themselves is returned unchanged.
    """
    if not isinstance(source_block, Mapping):
        return source_block
    options = source_block["options"] if "options" in source_block else None
    if not isinstance(options, Mapping):
        return source_block
    admission_error = _resolver_owned_interpretation_requirement_error(
        options,
        tool_name="set_pipeline",
        component_id=_source_component_id(source_name),
        source=True,
    )
    if admission_error is not None:
        # Reviewed source authority may intentionally carry canonical
        # resolver output. The raw candidate boundary decides whether that
        # authority is trusted; never rewrite it here.
        return source_block
    canonical_options = _canonicalize_authored_interpretation_requirements(
        options,
        component_id=_source_component_id(source_name),
        source=True,
        existing_options=(
            current_state.sources[source_name].options if current_state is not None and source_name in current_state.sources else None
        ),
    )
    if canonical_options is options:
        return source_block
    canonical_source = dict(source_block)
    canonical_source["options"] = canonical_options
    return canonical_source


@observation_boundary(
    tier=3,
    source="LLM composer set_pipeline tool-call pipeline payload (planner-authored nodes/source/sources blocks)",
    source_param="pipeline",
    suppresses=("R5",),
    invariant="every shape guard on pipeline returns the offending node or block unchanged; never raises on pipeline",
)
def canonicalize_authored_node_review_requirements(
    pipeline: ReceivedToolArguments,
    *,
    current_state: CompositionState | None = None,
) -> dict[str, JsonValue]:
    """Fill the server-owned pending identity/status fields the skill omits.

    The composer skill instructs the planner to stage a ``pipeline_decision``
    review as ``{kind, user_term, draft}`` — the raw-HTML-cleanup guidance in
    ``interpretation_state.raw_html_cleanup_review_contract_error`` and the
    ``explain_validation_code`` repair hints in ``tools.generation`` both name
    only ``user_term`` and ``draft``. The canonical parser
    ``interpretation_state._coerce_requirement`` however MANDATES ``id`` and
    ``status`` (only ``draft`` / ``event_id`` / ``accepted_*`` default), and the
    always-on prompt-injection-shield advisory walk in
    ``CompositionState.validate`` (``prompt_shield_recommendation_warning_groups``
    -> ``_llm_has_shield_recommendation`` -> ``_requirements``) reaches that
    parser through a path with no ``try``/``except``. So the exact short form the
    skill asks the planner to author raised ``KeyError('id')`` and escaped the
    candidate builder as a raw 500 ("The operation failed.").

    Canonicalise that short form into the full form BEFORE any consumer parses
    it: synthesise a stable ``id`` from ``user_term`` + node id and default the
    absent ``status`` to ``"pending"`` — the only status composer tool input may
    stage (``_resolver_owned_interpretation_requirement_error`` rejects every
    other). Both defaults are lossless recoveries of a mandated-but-omitted
    field, not a guess about intent. ``user_term`` / ``kind`` stay required and
    non-defaultable: a row missing them still surfaces downstream as a
    recoverable validation failure, never a crash. Copy-on-write — the input and
    its unaffected nodes are never mutated. Idempotent: a row that already
    carries ``id`` and ``status`` is left untouched.
    """
    authored = pipeline.to_wire()
    current_nodes = {node.id: node for node in current_state.nodes} if current_state is not None else {}
    nodes = authored["nodes"] if "nodes" in authored else None
    if not isinstance(nodes, (list, tuple)):
        return cast(dict[str, JsonValue], authored)
    new_nodes: list[Any] = []
    nodes_changed = False
    for node in nodes:
        if not isinstance(node, Mapping):
            new_nodes.append(node)
            continue
        options = node["options"] if "options" in node else None
        requirements = (
            options[INTERPRETATION_REQUIREMENTS_KEY]
            if isinstance(options, Mapping) and INTERPRETATION_REQUIREMENTS_KEY in options
            else None
        )
        if not isinstance(requirements, (list, tuple)):
            new_nodes.append(node)
            continue
        node_id = node["id"] if "id" in node else None
        if not isinstance(node_id, str) or not node_id.strip():
            new_nodes.append(node)
            continue
        canonical_options = _canonicalize_authored_interpretation_requirements(
            cast(Mapping[str, Any], options),
            component_id=node_id,
            existing_options=current_nodes[node_id].options if node_id in current_nodes else None,
        )
        if canonical_options is options:
            new_nodes.append(node)
            continue
        new_node = dict(node)
        new_node["options"] = canonical_options
        new_nodes.append(new_node)
        nodes_changed = True
    normalized = dict(authored)
    if nodes_changed:
        normalized["nodes"] = new_nodes

    if "source" in normalized:
        canonical_source = _canonicalize_authored_source_block(
            normalized["source"],
            source_name="source",
            current_state=current_state,
        )
        if canonical_source is not normalized["source"]:
            normalized["source"] = canonical_source
    sources = normalized["sources"] if "sources" in normalized else None
    if isinstance(sources, Mapping):
        canonical_sources = {
            source_name: _canonicalize_authored_source_block(
                source_block,
                source_name=str(source_name),
                current_state=current_state,
            )
            for source_name, source_block in sources.items()
        }
        if any(canonical_sources[name] is not sources[name] for name in sources):
            normalized["sources"] = canonical_sources
    return cast(dict[str, JsonValue], normalized)


def authored_node_interpretation_requirement_parse_error(
    node_id: str,
    options: Mapping[str, Any],
) -> str | None:
    """Return a repairable rejection when a node's authored review rows cannot parse.

    Completes the contract :func:`canonicalize_authored_node_review_requirements`
    documents but could not enforce: a review row missing a usable ``user_term``
    (absent, empty, non-string, or under a misnamed key) gets no synthesized
    ``id``, and the always-on prompt-shield walk in ``CompositionState.validate``
    then raised ``KeyError('id')`` out of the candidate builder, surfacing as a
    terminal ``planner_code=CANDIDATE_CONSTRUCTION_ERROR``.

    Parse the authored rows through the same validated accessor the review
    walks use (:func:`parse_interpretation_requirements`) so ANY row those
    walks would crash on is rejected here as a recoverable candidate failure
    the planner repair loop can act on. The message keeps the literal phrase
    ``interpretation_requirements must be a list`` for non-list values — the
    established wording for that rejection.
    """
    if INTERPRETATION_REQUIREMENTS_KEY not in options:
        return None
    try:
        parse_interpretation_requirements(options)
    except (KeyError, TypeError, ValueError):
        return (
            f"options.{INTERPRETATION_REQUIREMENTS_KEY} is malformed — "
            f"{INTERPRETATION_REQUIREMENTS_KEY} must be a list of review entry objects, each carrying "
            "string fields kind, user_term, and draft (server-owned id/status are filled automatically; "
            "never author resolved review metadata). Re-emit each entry as {kind, user_term, draft}, or "
            f"omit {INTERPRETATION_REQUIREMENTS_KEY} entirely — required LLM reviews are auto-staged."
        )
    return None


@dataclass(frozen=True, slots=True)
class SetPipelineCandidate:
    """A fully validated pipeline draft plus any unsettled inline blob."""

    result: ToolResult
    prepared_inline_blob: _PreparedBlobCreate | None
    prepared_prompt_blobs: tuple[tuple[str, _PreparedBlobCreate], ...] = ()

    @property
    def acceptable(self) -> bool:
        """Whether the candidate is eligible for commit or proposal publication."""
        return self.result.success and self.result.validation is not None and self.result.validation.is_valid


def _no_source_configured_repair(state: CompositionState) -> str:
    """Describe the complete source shape an internal caller must restore.

    Public provider calls cannot reach this defense because the declaration
    schema rejects missing/null/ambiguous source selection. Keep the branch
    accurate for trusted internal callers without assuming every existing
    source came from a blob.
    """
    prefix = (
        "set_pipeline requires exactly one non-null source or sources object. "
        "This tool is a full replacement; omission or null never keeps existing source configuration."
    )
    if not state.sources:
        return f"{prefix} Supply a complete `source` object or named `sources` map."

    singular_default = set(state.sources) == {"source"}
    container = "`source` configuration" if singular_default else "named `sources` map"
    serialized, error = _serialize_set_pipeline_arguments(state)
    if error is not None or serialized is None:
        return (
            f"{prefix} The existing {container} cannot be represented as lossless set_pipeline arguments: "
            "get_pipeline_state(component='set_pipeline_arguments') returns error_code `round_trip_unavailable`. "
            "Inspect the current configuration with get_pipeline_state(component='source'); do not fabricate source fields "
            "or blob identities, and do not rebind any source. If the requested change is limited to existing source options, "
            "use patch_source_options with the current source_name; use the matching narrow patch tool for node/output-only "
            "changes. For a true full rebuild, surface the `round_trip_unavailable` gap and stop instead of guessing."
        )

    guidance = f"{prefix} Re-supply the complete existing {container} from get_pipeline_state(component='set_pipeline_arguments')."
    if not singular_default:
        return guidance

    if "source" not in serialized:
        return guidance
    serialized_source = serialized["source"]
    if type(serialized_source) is not dict or "blob_id" not in serialized_source:
        return guidance
    return (
        f"{guidance} The existing singular source is blob-bound: retain its source.blob_id; "
        "use source.inline_blob only when intentionally supplying new literal data."
    )


def _inline_file_size_refusal(prepared_prompt_blobs: list[tuple[str, _PreparedBlobCreate]]) -> str | None:
    """Name the inline-file size limit this call's new files break, with the figures, or None.

    Counts only the files this call writes, one per binding; files already
    bound are counted by validation, which applies the same pipeline total.
    """
    for field_path, item in prepared_prompt_blobs:
        error = prompt_file_size_error(field_path, len(item.content_bytes))
        if error is not None:
            return error
    total = sum(len(item.content_bytes) for _field_path, item in prepared_prompt_blobs)
    if total > BLOB_INLINE_AGGREGATE_BYTE_CAP:
        return (
            f"The new inline files in this call total {total} bytes across {len(prepared_prompt_blobs)} files; "
            f"the limit for all file-held text in one pipeline is {BLOB_INLINE_AGGREGATE_BYTE_CAP} bytes. "
            "Remove a file or shorten the largest ones."
        )
    return None


@trust_boundary(
    tier=3,
    source="LLM composer tool-call arguments",
    source_param="arguments",
    suppresses=("R1", "R5"),
    invariant="raises ToolArgumentError on SetPipelineArgumentsModel shape mismatch",
    test_ref="tests/unit/web/composer/test_promote_set_pipeline.py::TestPromoteSetPipelineArgErrorRouting::test_candidate_builder_empty_arguments_raise_tool_argument_error",
    test_fingerprint="ddefe4e76642cb6a0fa8708b8100f4b6f1ee27f1cd3c9eebe9529daedb4778cd",
)
def build_set_pipeline_candidate(
    arguments: Mapping[str, Any],
    state: CompositionState,
    context: ToolContext,
    *,
    admission: AdmissionCapture | None = None,
) -> SetPipelineCandidate:
    """Admit raw planner arguments and construct a candidate without persisting it."""
    declaration = _SET_PIPELINE_DECLARATION
    bound = declaration.binding.admit(
        declaration.name, ReceivedToolArguments(arguments), state, context, default_effects=declaration.default_effects()
    )
    if not isinstance(bound.arguments, SetPipelineArgumentsModel):
        raise AuditIntegrityError("set_pipeline candidate requires admitted pipeline arguments")
    if admission is not None:
        admission.record(bound, state, context.plugin_snapshot)
    return _build_set_pipeline_candidate(bound.arguments, state, context)


# Only these editor reasons have the same public validation meaning.
_CHECKPOINT_VALIDATION_CODES: Final = frozenset(
    {
        "duplicate_node_id",
        "duplicate_output_name",
        "duplicate_edge_id",
        "edge_unknown_node",
        "node_id_invalid",
        "reserved_node_id",
        "output_name_invalid",
        "source_name_invalid",
        "structural_node_plugin_forbidden",
    }
)


_NAMED_CHECKPOINT_REASONS: Final = frozenset(
    {"duplicate_node_id", "duplicate_output_name", "duplicate_edge_id", "edge_unknown_node", "graph_namespace_collision"}
)


def _build_set_pipeline_candidate(
    validated: SetPipelineArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> SetPipelineCandidate:
    """Build a candidate from admitted fields; only settlement uses the received evidence."""
    data_dir = context.data_dir
    session_engine = context.session_engine
    session_id = context.session_id
    user_message_id = context.user_message_id
    interpretation_requirements_are_internal = context._interpretation_requirements_are_internal
    prepared_inline_blob: _PreparedBlobCreate | None = None
    prepared_prompt_blobs: list[tuple[str, _PreparedBlobCreate]] = []

    def _candidate(result: ToolResult) -> SetPipelineCandidate:
        normalized = normalize_tool_result_validation(result, context.catalog)
        if normalized.success:
            refusal = source_demand_refusal(normalized.updated_state, normalized.validation)
            if refusal is not None:
                normalized = normalize_tool_result_validation(
                    _candidate_rejection_result(
                        state, refusal, error_code="source_data_contract_analysis_limit_exceeded", rejected_component=None
                    ),
                    context.catalog,
                )
        size_refusal = _inline_file_size_refusal(prepared_prompt_blobs) if normalized.success else None
        if size_refusal is not None:
            normalized = normalize_tool_result_validation(
                _candidate_rejection_result(
                    state,
                    size_refusal,
                    error_code="blob_quota_exceeded",
                    rejected_component=None,
                ),
                context.catalog,
            )
        if session_id is not None and context.executing_proposal_id is None and normalized.success:
            long_prompt = new_long_inline_prompt(state, normalized.updated_state)
            if long_prompt is not None:
                node_id, field, words, characters = long_prompt
                normalized = normalize_tool_result_validation(
                    _candidate_rejection_result(
                        state,
                        inline_prompt_refusal_message(field, words, characters),
                        error_code="inline_prompt_too_long",
                        rejected_component=f"node:{node_id}",
                    ),
                    context.catalog,
                )
        return SetPipelineCandidate(
            result=normalized,
            prepared_inline_blob=prepared_inline_blob,
            prepared_prompt_blobs=tuple(prepared_prompt_blobs),
        )

    def _failure_result(
        rejected_state: CompositionState,
        error_msg: str,
        *,
        rejected_component: str | None,
        error_code: str,
        plugin_identity: tuple[str, str] | None = None,
        review_reference: CandidateReviewReferenceFacts | None = None,
    ) -> SetPipelineCandidate:
        # set_pipeline authors a full replacement: the pre-mutation state's
        # validate() entries are phantom repair targets for this candidate
        # and are withheld from the failure envelope (elspeth-e89e6bf47a).
        #
        # ``plugin_identity`` is the in-memory carrier the planner's contract
        # attach reads. Pass it only AFTER ``_validate_plugin_name`` has
        # resolved this identity through the request policy view; an
        # unresolved name is precisely the input that makes the downstream
        # catalog lookup raise.
        #
        # ``rejected_component`` is the validation-component ref this
        # rejection is ABOUT (``source`` / ``source:<name>`` / ``node:<id>`` /
        # ``edge:<id>`` / ``output:<name>``), keyword-required so a whole-candidate rejection
        # says ``None`` out loud. It rides on the leading entry AND mints the
        # message prefix, so prose and stamp cannot disagree — the same
        # explicit-at-the-construction-site carrying `plugin_identity` uses
        # (elspeth-e405ad7cd2, F10; the closure it replaced left a fifth
        # per-node loop unattributed and produced a present-but-wrong ref
        # whenever a nested helper assigned without `nonlocal`).
        message = error_msg if rejected_component is None else f"{rejected_component_prefix(rejected_component)}{error_msg}"
        return _candidate(
            _candidate_rejection_result(
                rejected_state,
                message,
                error_code=error_code,
                plugin_identity=plugin_identity,
                rejected_component=rejected_component,
                review_reference=review_reference,
            )
        )

    def _plugin_policy_failure(
        rejected_state: CompositionState,
        violation: PluginPolicyViolation,
        *,
        rejected_component: str | None,
    ) -> SetPipelineCandidate:
        component = None if rejected_component is None else rejected_component_prefix(rejected_component).removesuffix(": ")
        return _candidate(
            _candidate_plugin_policy_failure(
                rejected_state,
                violation,
                component=component,
                rejected_component=rejected_component,
            )
        )

    component_rejections: list[ToolResult] = []
    components_withheld = 0
    # Echoed server-owned metadata that was reduced/dropped rather than
    # rejected (elspeth-c67fbbbd83); surfaced once through the success
    # envelope's data channel.
    echoed_metadata_notes: list[str] = []

    def _record_component_rejection(rejection: SetPipelineCandidate) -> None:
        """Collect one component's rejection instead of returning it.

        Per-component validation continues after a failure so ONE repair turn
        names every defective component (elspeth-4fad98a453). The unit is the
        component, never the check: a component that has recorded a rejection
        runs nothing further, because its later checks may assume the earlier
        ones passed. Collection is bounded — beyond
        ``_MAX_REPORTED_COMPONENT_REJECTIONS`` the count is carried instead of
        the entry, so truncation is reported rather than silent.
        """
        nonlocal components_withheld
        if len(component_rejections) < _MAX_REPORTED_COMPONENT_REJECTIONS:
            component_rejections.append(rejection.result)
        else:
            components_withheld += 1

    def _collected_component_failure() -> SetPipelineCandidate | None:
        """Merge the collected per-component rejections into one envelope.

        A single collected rejection returns its own envelope untouched, so
        the one-defect case is byte-identical to the pre-collection behaviour
        (``data`` payloads included).
        """
        if not component_rejections:
            return None
        if len(component_rejections) == 1 and components_withheld == 0:
            return _candidate(component_rejections[0])
        return _candidate(
            _merged_component_rejection_result(
                component_rejections,
                components_withheld=components_withheld,
            )
        )

    def _reviewed_source_options(
        *,
        source_name: str,
        plugin: str,
        options: Mapping[str, Any],
        on_validation_failure: str,
    ) -> Mapping[str, Any] | None:
        authority = context.reviewed_source_authority
        if (
            type(authority) is not ReviewedSourceAuthority
            or type(context.session_id) is not str
            or authority.session_id != context.session_id
        ):
            return None
        # Every ``reviewed_sources`` value is already a mapping by
        # construction: ``ReviewedSourceAuthority.__post_init__`` rejects a
        # non-mapping value with TypeError, and the type's sole constructor
        # (``resolve_reviewed_source_authority`` — the only one in the tree)
        # raises AuditIntegrityError on the same shape before that. The
        # ``type(authority) is`` check above is what makes those invariants
        # load-bearing here, so no re-check is needed.
        matches = [value for value in authority.reviewed_sources.values() if (value["name"] if "name" in value else None) == source_name]
        if len(matches) != 1:
            return None
        reviewed = matches[0]
        required_keys = {
            "name",
            "plugin",
            "options",
            "observed_columns",
            "sample_rows",
            "on_validation_failure",
        }
        # Owned composition sources omit the optional content_hash_prefix.
        # resolve_reviewed_source_authority verifies a supplied prefix against
        # the live blob row before this closed-shape check.
        reviewed_keys = set(reviewed)
        if not required_keys <= reviewed_keys or reviewed_keys - required_keys - {"content_hash_prefix"}:
            return None
        reviewed_binding = {
            "name": reviewed["name"],
            "plugin": reviewed["plugin"],
            "options": reviewed["options"],
            "on_validation_failure": reviewed["on_validation_failure"],
        }
        candidate_binding = {
            "name": source_name,
            "plugin": plugin,
            "options": options,
            "on_validation_failure": on_validation_failure,
        }
        if stable_hash(reviewed_binding) != stable_hash(candidate_binding):
            return None
        if not all(
            value in authority.verified_blob_paths
            for name, value in options.items()
            if name in {"path", "file"} and type(value) is str and value.startswith("blob:")
        ):
            return None
        # ``resolve_reviewed_source_authority`` raises AuditIntegrityError
        # ("reviewed source authority contains malformed source options")
        # unless every reviewed record's ``options`` is a mapping, and it is
        # the only constructor of this type — so the recorded options need no
        # shape re-check once the exact-type check above has admitted the
        # authority. The required-key check above already proved presence.
        reviewed_options: Mapping[str, Any] = reviewed["options"]
        return reviewed_options

    if validated.source is not None and validated.sources is not None:
        return _failure_result(
            state,
            "set_pipeline must use either source or sources, not both.",
            error_code="source_binding_ambiguous",
            rejected_component=None,
        )
    if validated.source is None and validated.sources is None:
        # Carries the same closed code the state-level check would emit so
        # repair feedback on every surface resolves to the "include a source
        # block" guidance (the stale-state riders themselves are withheld
        # from set_pipeline failure envelopes — elspeth-e89e6bf47a).
        return _failure_result(
            state,
            _no_source_configured_repair(state),
            rejected_component=None,
            error_code="no_source_configured",
        )

    source_failure_routes: dict[str, ResolvedFailureRoute] = {}
    node_failure_routes: dict[int, ResolvedFailureRoute] = {}
    output_failure_routes: dict[int, ResolvedFailureRoute] = {}

    def _required_choice(
        intent: FailureRouteIntent,
        *,
        field: FailureRouteField,
        component: str,
    ) -> ResolvedFailureRoute | None:
        try:
            return resolve_failure_route_choice(intent, field=field)
        except FailureRouteChoiceError as exc:
            _record_component_rejection(_failure_result(state, str(exc), rejected_component=component, error_code="failure_route_required"))
            return None

    if validated.source is not None:
        route = _required_choice(
            supplied_failure_route(validated.source.on_validation_failure)
            if "on_validation_failure" in validated.source.model_fields_set
            else OmittedFailureRoute(),
            field="on_validation_failure",
            component="source",
        )
        if route is not None:
            source_failure_routes["source"] = route
    for name, source_model in (validated.sources or {}).items():
        route = _required_choice(
            supplied_failure_route(source_model.on_validation_failure)
            if "on_validation_failure" in source_model.model_fields_set
            else OmittedFailureRoute(),
            field="on_validation_failure",
            component=_source_component_id(name),
        )
        if route is not None:
            source_failure_routes[name] = route
    for index, node in enumerate(validated.nodes):
        if node.node_type in ("transform", "aggregation", "gate"):
            route = _required_choice(
                supplied_failure_route(node.on_error) if "on_error" in node.model_fields_set else OmittedFailureRoute(),
                field="on_error",
                component=f"node:{node.id}",
            )
            if route is not None:
                node_failure_routes[index] = route
    for index, output in enumerate(validated.outputs):
        route = _required_choice(
            supplied_failure_route(output.on_write_failure) if "on_write_failure" in output.model_fields_set else OmittedFailureRoute(),
            field="on_write_failure",
            component=f"output:{output.sink_name}",
        )
        if route is not None:
            output_failure_routes[index] = route
    choice_failure = _collected_component_failure()
    if choice_failure is not None:
        return choice_failure

    # Intrinsic applicability is checked before resolving or preparing source
    # custody. Report only these checks; later plugin/source work has not run.
    for node in validated.nodes:
        if node.node_type == "aggregation" and (node.output_mode is None or node.output_mode in OutputMode):
            mode = OutputMode.TRANSFORM if node.output_mode is None else OutputMode(node.output_mode)
            count_error = mode.expected_output_count_error(node.expected_output_count)
            if count_error is not None:
                _record_component_rejection(
                    _failure_result(
                        state,
                        count_error,
                        rejected_component=f"node:{node.id}",
                        error_code="aggregation_expected_output_count_mode_invalid",
                    )
                )
    intrinsic_failure = _collected_component_failure()
    if intrinsic_failure is not None:
        return intrinsic_failure

    source_specs: dict[str, SourceSpec] = {}
    resolved_source_blob: _ResolvedSourceBlob | None = None

    def _legacy_source_rejection() -> SetPipelineCandidate | None:
        """Validate the single legacy ``source`` block; return its rejection.

        One component, so the first failure abandons the rest of it — the
        checks below read options the earlier ones canonicalized or the blob
        they materialized. Returning the rejection (rather than the whole
        call's result) lets the node and output sections still report their
        own defects in the same turn (elspeth-4fad98a453).
        """
        nonlocal prepared_inline_blob, resolved_source_blob

        legacy_source_model = validated.source
        if legacy_source_model is None:
            raise AssertionError("validated.source unexpectedly None after source/sources gate")
        src_plugin = legacy_source_model.plugin
        legacy_src_options: Mapping[str, Any] = dict(legacy_source_model.options)

        # Inline user-provided source data can be materialised as a blob inside
        # this same atomic pipeline mutation. The generated path/blob_ref are
        # authoritative exactly as if create_blob + set_source_from_blob had been
        # called, but the LLM gets one audited tool decision instead of a serial
        # blob-then-source-then-pipeline conversation.
        manual_blob_ref_error = _reject_manual_source_blob_ref(
            legacy_src_options,
            tool_name="set_pipeline",
            inline_blob_supported=True,
        )
        if manual_blob_ref_error is not None:
            return _failure_result(state, manual_blob_ref_error, error_code="plugin_options_invalid", rejected_component="source")
        # Echo tolerance (elspeth-c67fbbbd83): server-owned metadata that
        # exactly matches the stored source is an echo from a read-modify-write
        # over the planner-visible state, not a forgery attempt — reduce/drop
        # it before the reserved-key gates. Non-matching values still reject.
        stored_legacy_options = state.sources["source"].options if "source" in state.sources else None
        if not interpretation_requirements_are_internal:
            legacy_src_options, requirement_echo = _normalize_echoed_interpretation_requirements(
                legacy_src_options,
                stored_options=stored_legacy_options,
            )
            if requirement_echo:
                echoed_metadata_notes.append(_ECHOED_REVIEW_METADATA_NOTE)
        legacy_src_options, authoring_echo = _drop_echoed_source_authoring(
            legacy_src_options,
            stored_options=stored_legacy_options,
        )
        if authoring_echo:
            echoed_metadata_notes.append(_ECHOED_SOURCE_AUTHORING_NOTE)
        source_blob_id = legacy_source_model.blob_id
        inline_blob = legacy_source_model.inline_blob
        manual_authoring_error = _reject_manual_source_authoring(legacy_src_options, tool_name="set_pipeline")
        if manual_authoring_error is not None:
            return _failure_result(
                state, manual_authoring_error, error_code="interpretation_requirements_invalid", rejected_component="source"
            )
        manual_blobs_error = _reject_manual_source_blobs(legacy_src_options, tool_name="set_pipeline")
        if manual_blobs_error is not None:
            return _failure_result(state, manual_blobs_error, error_code="plugin_options_invalid", rejected_component="source")
        review_metadata_error = (
            None
            if interpretation_requirements_are_internal
            else _resolver_owned_interpretation_requirement_error(
                legacy_src_options,
                tool_name="set_pipeline",
                component_id="source",
                source=True,
            )
        )
        if review_metadata_error is not None:
            return _failure_result(
                state,
                review_metadata_error,
                error_code="interpretation_requirements_invalid",
                rejected_component="source",
            )
        if not interpretation_requirements_are_internal:
            legacy_src_options = _canonicalize_authored_interpretation_requirements(
                legacy_src_options,
                component_id="source",
                source=True,
                existing_options=state.sources["source"].options if "source" in state.sources else None,
            )
        src_on_vf = source_failure_routes["source"].value
        if source_blob_id is not None and inline_blob is not None:
            return _failure_result(
                state,
                "set_pipeline source must use either an existing blob_id or inline_blob, not both.",
                error_code="source_binding_ambiguous",
                rejected_component="source",
            )
        if source_blob_id is None and inline_blob is None:
            # Plain-path source: the blob branches below run this same guard
            # with the bound blob's real creation modality.
            guarantee_stamp_error = _planner_guarantee_stamp_error(
                legacy_src_options,
                stored_options=stored_legacy_options,
                llm_authored=stored_legacy_options is not None and SOURCE_AUTHORING_KEY in stored_legacy_options,
                tool_name="set_pipeline",
                inherit_missing_shape=False,
            )
            if guarantee_stamp_error is not None:
                return _failure_result(
                    state, guarantee_stamp_error, error_code="source_data_contract_required", rejected_component="source"
                )
        if source_blob_id is not None:
            resolved = _resolve_source_blob(
                blob_id=source_blob_id,
                explicit_plugin=src_plugin,
                caller_options=legacy_src_options,
                rejection_operation=_RejectionOperation.CANDIDATE,
                on_validation_failure=src_on_vf,
                state=state,
                context=context,
                session_engine=session_engine,
                session_id=session_id,
                tool_name="set_pipeline",
                source_name="source",
                existing_options=state.sources["source"].options if "source" in state.sources else None,
            )
            # Nominal discrimination of the owned closed union
            # ``_ResolvedSourceBlob | ToolResult`` (ADR-032). Kept as
            # ``isinstance`` rather than the exact-type idiom: mypy gives
            # ``type(x) is C`` no negative-branch narrowing on a union (the
            # three reads below would lose their types), and ToolResult is
            # subclassed by test doubles, which an exact-type check would
            # silently misroute into the blob arm.
            if isinstance(resolved, ToolResult):
                return _candidate(resolved)
            resolved_source_blob = resolved
            src_plugin = resolved.plugin
            legacy_src_options = resolved.options
        if inline_blob is not None:
            if session_engine is None or session_id is None:
                return _failure_result(
                    state,
                    "set_pipeline source.inline_blob requires session context.",
                    error_code="source_binding_context_unavailable",
                    rejected_component="source",
                )
            if data_dir is None:
                return _failure_result(
                    state,
                    "set_pipeline source.inline_blob requires data_dir for storage.",
                    error_code="source_binding_context_unavailable",
                    rejected_component="source",
                )
            # _prepare_blob_create raises ToolArgumentError on invalid LLM
            # arguments (CEC1 channel discipline) — propagate to the
            # compose loop's ARG_ERROR branch rather than masking as
            # SUCCESS-with-success=False. The inline_blob contents are already
            # type-validated by ``_InlineBlobModel`` and forwarded directly
            # through the helper's typed keyword parameters.
            provenance = _blob_creation_provenance(inline_blob.content, context)
            prepared_inline_blob = _prepare_blob_create(
                filename=inline_blob.filename,
                mime_type=inline_blob.mime_type,
                content=inline_blob.content,
                description=inline_blob.description,
                data_dir=data_dir,
                session_id=session_id,
                creation_modality=provenance.creation_modality,
                created_from_message_id=user_message_id,
                creating_model_identifier=provenance.creating_model_identifier,
                creating_model_version=provenance.creating_model_version,
                creating_provider=provenance.creating_provider,
                creating_composer_skill_hash=provenance.creating_composer_skill_hash,
                creating_arguments_hash=provenance.creating_arguments_hash,
            )
            header_conflict = _header_only_inline_csv_conflict(
                prepared_inline_blob,
                session_engine=session_engine,
                session_id=session_id,
            )
            if header_conflict is not None:
                return _failure_result(state, header_conflict.message, error_code=header_conflict.error_code, rejected_component="source")
            # A user-verbatim inline blob (paste-through) is sample evidence
            # like an upload; only an LLM-authored one is hash-bound to its
            # author's schema claim.
            guarantee_stamp_error = _planner_guarantee_stamp_error(
                legacy_src_options,
                stored_options=stored_legacy_options,
                llm_authored=is_llm_authored_creation_modality(prepared_inline_blob.creation_modality),
                tool_name="set_pipeline",
                inherit_missing_shape=False,
            )
            if guarantee_stamp_error is not None:
                return _failure_result(
                    state, guarantee_stamp_error, error_code="source_data_contract_required", rejected_component="source"
                )

            legacy_src_options = {
                **legacy_src_options,
                **_file_implied_options(
                    src_plugin,
                    mime_type=prepared_inline_blob.mime_type,
                    filename=prepared_inline_blob.filename,
                    caller_options=legacy_src_options,
                ),
                "path": str(prepared_inline_blob.storage_path),
                "blob_ref": prepared_inline_blob.blob_id,
                **_source_authoring_options(prepared_inline_blob.creation_modality, prepared_inline_blob.content_hash),
            }
            legacy_src_options = _options_with_inline_blob_source_review(
                legacy_src_options,
                prepared_inline_blob,
                existing_options=state.sources["source"].options if "source" in state.sources else None,
            )
            # An LLM-AUTHORED inline blob IS the run's data: its CSV content
            # is per-row evidence, so the bound source guarantees the fields
            # it knows (elspeth-da68332faf; same stamp as _resolve_source_blob).
            # The helper gates on SOURCE_AUTHORING_KEY itself, so a VERBATIM
            # (user-supplied) inline blob never stamps — an uploaded header is
            # a sample and feeds the ask-the-user flow instead (John's ruling,
            # 2026-08-27).
            legacy_src_options = _options_with_derived_guarantees(
                legacy_src_options,
                plugin=src_plugin,
                mime_type=prepared_inline_blob.mime_type,
                content=inline_blob.content,
            )

        canonical_error = _canonical_interpretation_requirement_error(legacy_src_options, tool_name="set_pipeline", source=True)
        if canonical_error is not None:
            return _failure_result(
                state,
                canonical_error,
                error_code="interpretation_requirements_invalid",
                rejected_component="source",
            )
        endpoint_policy_error = web_aws_s3_endpoint_url_policy_error(src_plugin, legacy_src_options)
        if endpoint_policy_error is not None:
            return _failure_result(state, endpoint_policy_error, error_code="aws_s3_endpoint_url_not_allowed", rejected_component="source")
        plugin_error = _validate_plugin_name(context, "source", src_plugin)
        if plugin_error is not None:
            return _plugin_policy_failure(state, plugin_error, rejected_component="source")
        credential_error = _candidate_credential_wiring_contract_failure(
            state,
            component_id="source",
            component_type="source",
            plugin_type="source",
            plugin_name=src_plugin,
            options=legacy_src_options,
        )
        if credential_error is not None:
            return _candidate(credential_error)

        path_error = _validate_source_path(
            legacy_src_options,
            data_dir,
            session_id=session_id,
            require_data_dir=context.require_data_dir_for_paths,
            mcp_root_authority=context.mcp_root_authority,
        )
        if path_error is not None:
            return _failure_result(
                state,
                _path_policy_refusal_message(
                    context,
                    "Source file path options (path or file) must use this session's permitted source locations. Use the session's blob binding or an authorized source path.",
                ),
                error_code="source_path_policy_invalid",
                rejected_component="source",
            )

        src_prevalidation = _prevalidate_source_for_context(
            context,
            src_plugin,
            legacy_src_options,
            src_on_vf,
            source_name="source",
        )
        if src_prevalidation is not None:
            inline_advice = (
                ""
                if prepared_inline_blob is None
                else _data_key_advice(src_plugin, legacy_src_options, mime_type=prepared_inline_blob.mime_type)
            )
            # Parity with the sources-map branch above: the identical
            # option-shape message was coded there and codeless here (pack
            # pressure-suite run 1 surfaced the asymmetry as a bare
            # 'validation_error' in the planner view).
            return _failure_result(
                state,
                src_prevalidation[0] + inline_advice,
                error_code=src_prevalidation[1],
                plugin_identity=("source", src_plugin),
                rejected_component="source",
            )
        if src_plugin == "json" and prepared_inline_blob is not None:
            format_error = _json_format_error(
                legacy_src_options,
                prepared_inline_blob.content_bytes,
                on_validation_failure=src_on_vf,
                reading="source.inline_blob would be read",
            )
            if format_error is not None:
                return _failure_result(state, format_error, error_code="source_options_file_mismatch", rejected_component="source")
        source_specs["source"] = SourceSpec(
            plugin=src_plugin,
            on_success=legacy_source_model.on_success,
            options=legacy_src_options,
            on_validation_failure=src_on_vf,
            description=legacy_source_model.description,
        )
        return None

    if validated.sources is not None:
        if not validated.sources:
            return _failure_result(
                state,
                "set_pipeline sources must include at least one named source.",
                error_code="no_source_configured",
                rejected_component=None,
            )
        # Every ``continue`` below abandons the REST OF THIS SOURCE and moves
        # to the next one: the later checks read options the earlier ones
        # canonicalized, so running them after a failure would report a
        # defect the planner cannot act on.
        for source_name, source_model in validated.sources.items():
            if not source_name.strip():
                _record_component_rejection(
                    _failure_result(
                        state,
                        "set_pipeline sources keys must be non-empty source names.",
                        error_code="source_name_invalid",
                        rejected_component=None,
                    )
                )
                continue
            source_ref = _source_component_id(source_name)
            src_plugin = source_model.plugin
            src_options = dict(source_model.options)
            src_on_vf = source_failure_routes[source_name].value
            reviewed_options = _reviewed_source_options(
                source_name=source_name,
                plugin=src_plugin,
                options=src_options,
                on_validation_failure=src_on_vf,
            )
            reviewed_source = reviewed_options is not None
            if reviewed_source:
                authority = context.reviewed_source_authority
                assert type(authority) is ReviewedSourceAuthority
                # Rehydrate the hash-matched trusted binding. Provider-echoed
                # canonical review rows are evidence for the match only, never
                # the persisted authority.
                assert reviewed_options is not None
                src_options = cast(dict[str, Any], deep_thaw(reviewed_options))
                for option_name in ("path", "file"):
                    option_value = src_options[option_name] if option_name in src_options else None
                    if type(option_value) is str and option_value.startswith("blob:"):
                        src_options[option_name] = authority.verified_blob_paths[option_value]
                        # Authority already verified canonical identity, ownership
                        # and storage path. Retain that proof on the live source.
                        src_options["blob_ref"] = option_value.removeprefix("blob:")
            # Echo tolerance (elspeth-c67fbbbd83), unreviewed sources only: a
            # reviewed binding is hash-matched verbatim above and must not be
            # rewritten. Non-matching values still reject at the gates below.
            stored_source_options = state.sources[source_name].options if source_name in state.sources else None
            if not reviewed_source:
                if not interpretation_requirements_are_internal:
                    src_options_normalized, requirement_echo = _normalize_echoed_interpretation_requirements(
                        src_options,
                        stored_options=stored_source_options,
                    )
                    src_options = dict(src_options_normalized)
                    if requirement_echo:
                        echoed_metadata_notes.append(_ECHOED_REVIEW_METADATA_NOTE)
                src_options_dropped, authoring_echo = _drop_echoed_source_authoring(
                    src_options,
                    stored_options=stored_source_options,
                )
                src_options = dict(src_options_dropped)
                if authoring_echo:
                    echoed_metadata_notes.append(_ECHOED_SOURCE_AUTHORING_NOTE)
            review_metadata_error = (
                None
                if reviewed_source or interpretation_requirements_are_internal
                else _resolver_owned_interpretation_requirement_error(
                    src_options,
                    tool_name="set_pipeline",
                    component_id=_source_component_id(source_name),
                    source=True,
                )
            )
            if review_metadata_error is not None:
                _record_component_rejection(
                    _failure_result(
                        state,
                        review_metadata_error,
                        error_code="interpretation_requirements_invalid",
                        rejected_component=source_ref,
                    )
                )
                continue
            if not reviewed_source and not interpretation_requirements_are_internal:
                src_options = dict(
                    _canonicalize_authored_interpretation_requirements(
                        src_options,
                        component_id=_source_component_id(source_name),
                        source=True,
                        existing_options=state.sources[source_name].options if source_name in state.sources else None,
                    )
                )
            canonical_error = _canonical_interpretation_requirement_error(src_options, tool_name="set_pipeline", source=True)
            if canonical_error is not None:
                _record_component_rejection(
                    _failure_result(
                        state,
                        canonical_error,
                        error_code="interpretation_requirements_invalid",
                        rejected_component=source_ref,
                    )
                )
                continue
            endpoint_policy_error = web_aws_s3_endpoint_url_policy_error(src_plugin, src_options)
            if endpoint_policy_error is not None:
                _record_component_rejection(
                    _failure_result(
                        state, endpoint_policy_error, error_code="aws_s3_endpoint_url_not_allowed", rejected_component=source_ref
                    )
                )
                continue
            plugin_error = _validate_plugin_name(context, "source", src_plugin)
            if plugin_error is not None:
                _record_component_rejection(_plugin_policy_failure(state, plugin_error, rejected_component=source_ref))
                continue
            manual_blob_ref_error = None if reviewed_source else _reject_manual_source_blob_ref(src_options, tool_name="set_pipeline")
            if manual_blob_ref_error is not None:
                _record_component_rejection(
                    _failure_result(state, manual_blob_ref_error, error_code="plugin_options_invalid", rejected_component=source_ref)
                )
                continue
            manual_authoring_error = None if reviewed_source else _reject_manual_source_authoring(src_options, tool_name="set_pipeline")
            if manual_authoring_error is not None:
                _record_component_rejection(
                    _failure_result(
                        state, manual_authoring_error, error_code="interpretation_requirements_invalid", rejected_component=source_ref
                    )
                )
                continue
            guarantee_stamp_error = (
                None
                if reviewed_source
                else _planner_guarantee_stamp_error(
                    src_options,
                    stored_options=stored_source_options,
                    llm_authored=stored_source_options is not None and SOURCE_AUTHORING_KEY in stored_source_options,
                    tool_name="set_pipeline",
                    inherit_missing_shape=False,
                )
            )
            if guarantee_stamp_error is not None:
                _record_component_rejection(
                    _failure_result(state, guarantee_stamp_error, error_code="source_data_contract_required", rejected_component=source_ref)
                )
                continue
            manual_blobs_error = None if reviewed_source else _reject_manual_source_blobs(src_options, tool_name="set_pipeline")
            if manual_blobs_error is not None:
                _record_component_rejection(
                    _failure_result(state, manual_blobs_error, error_code="plugin_options_invalid", rejected_component=source_ref)
                )
                continue
            credential_error = _candidate_credential_wiring_contract_failure(
                state,
                component_id=_source_component_id(source_name),
                component_type="source",
                plugin_type="source",
                plugin_name=src_plugin,
                options=src_options,
            )
            if credential_error is not None:
                _record_component_rejection(_candidate(credential_error))
                continue
            path_error = _validate_source_path(
                src_options,
                data_dir,
                session_id=session_id,
                require_data_dir=context.require_data_dir_for_paths,
                mcp_root_authority=context.mcp_root_authority,
            )
            if path_error is not None:
                _record_component_rejection(
                    _failure_result(
                        state,
                        _path_policy_refusal_message(
                            context,
                            "Source file path options (path or file) must use this session's permitted source locations. Use the session's blob binding or an authorized source path.",
                        ),
                        error_code="source_path_policy_invalid",
                        rejected_component=source_ref,
                    )
                )
                continue
            src_prevalidation = _prevalidate_source_for_context(
                context,
                src_plugin,
                src_options,
                src_on_vf,
                source_name=source_name,
            )
            if src_prevalidation is not None:
                _record_component_rejection(
                    _failure_result(
                        state,
                        src_prevalidation[0],
                        error_code=src_prevalidation[1],
                        plugin_identity=("source", src_plugin),
                        rejected_component=source_ref,
                    )
                )
                continue
            source_specs[source_name] = SourceSpec(
                plugin=src_plugin,
                on_success=source_model.on_success,
                options=src_options,
                on_validation_failure=src_on_vf,
                description=source_model.description,
            )
    else:
        legacy_rejection = _legacy_source_rejection()
        if legacy_rejection is not None:
            _record_component_rejection(legacy_rejection)

    # 2. Validate node plugins and options
    canonical_node_options: dict[int, Mapping[str, Any]] = {}
    current_nodes = {node.id: node for node in state.nodes}
    superseded_review_ids: list[str] = []
    resent_prompt_node_ids: set[str] = set()
    for node_index, node in enumerate(validated.nodes):
        node_id = node.id
        node_ref = f"node:{node_id}"
        node_type = node.node_type
        if node_type not in COMPOSER_NODE_TYPES:
            _record_component_rejection(
                _failure_result(
                    state,
                    f"The node_type is not supported. Expected one of: {', '.join(sorted(COMPOSER_NODE_TYPES))}.",
                    error_code="unknown_node_type",
                    rejected_component=node_ref,
                )
            )
            continue
        node_plugin = node.plugin
        node_options: Mapping[str, Any] = node.options
        if node_plugin == "llm":
            authored_options = dict(node_options)
            prompt_sites: list[tuple[str, dict[str, Any], str]] = [
                (name, authored_options, name) for name in ("prompt_template", "system_prompt")
            ]
            queries = authored_options.get("queries")
            if isinstance(queries, list):
                copied_queries = [dict(query) if isinstance(query, Mapping) else query for query in queries]
                authored_options["queries"] = copied_queries
                for query_index, query in enumerate(copied_queries):
                    if isinstance(query, dict):
                        query_name = query.get("name")
                        query_key = query_name if type(query_name) is str and query_name else query_index
                        prompt_sites.append((f"queries.{query_key}.template", query, "template"))
            elif isinstance(queries, dict):
                copied_named_queries = {name: dict(query) if isinstance(query, Mapping) else query for name, query in queries.items()}
                authored_options["queries"] = copied_named_queries
                for query_name, query in copied_named_queries.items():
                    if isinstance(query, dict):
                        prompt_sites.append((f"queries.{query_name}.template", query, "template"))
            for field_path, container, key in prompt_sites:
                value = container.get(key)
                if type(value) is not dict or "inline_blob" not in value:
                    continue
                path = f"node:{node_id}.options.{field_path}"
                if llm_prompt_file_scalar_field(path) is None:
                    _record_component_rejection(
                        _failure_result(
                            state,
                            "File-backed LLM prompts bind only to scalar prompt fields.",
                            error_code="inline_blob_field_path_invalid",
                            rejected_component=node_ref,
                        )
                    )
                    continue
                if set(value) != {"inline_blob"}:
                    _record_component_rejection(
                        _failure_result(
                            state,
                            f"{field_path} requires only the inline_blob member.",
                            error_code="inline_blob_field_path_invalid",
                            rejected_component=node_ref,
                        )
                    )
                    continue
                if node_options.get("prompt_template_parts") is not None and field_path == "prompt_template":
                    _record_component_rejection(
                        _failure_result(
                            state,
                            "A structured prompt must use its prompt_template_parts or a separate file binding.",
                            error_code="prompt_template_parts_required",
                            rejected_component=node_ref,
                        )
                    )
                    continue
                if session_engine is None or session_id is None or data_dir is None:
                    _record_component_rejection(
                        _failure_result(
                            state,
                            f"{field_path} inline_blob requires session storage context.",
                            error_code="source_binding_context_unavailable",
                            rejected_component=node_ref,
                        )
                    )
                    continue
                try:
                    blob = _InlineBlobModel.model_validate(value["inline_blob"])
                except PydanticValidationError:
                    _record_component_rejection(
                        _failure_result(
                            state,
                            f"{field_path} requires inline_blob filename, text/plain mime_type and content.",
                            error_code="inline_blob_field_path_invalid",
                            rejected_component=node_ref,
                        )
                    )
                    continue
                if blob.mime_type != "text/plain":
                    _record_component_rejection(
                        _failure_result(
                            state,
                            f"{field_path} inline_blob requires text/plain.",
                            error_code="inline_blob_not_text",
                            rejected_component=node_ref,
                        )
                    )
                    continue
                provenance = _blob_creation_provenance(blob.content, context)
                prepared = _prepare_blob_create(
                    filename=blob.filename,
                    mime_type=blob.mime_type,
                    content=blob.content,
                    description=blob.description,
                    data_dir=data_dir,
                    session_id=session_id,
                    creation_modality=provenance.creation_modality,
                    created_from_message_id=user_message_id,
                    creating_model_identifier=provenance.creating_model_identifier,
                    creating_model_version=provenance.creating_model_version,
                    creating_provider=provenance.creating_provider,
                    creating_composer_skill_hash=provenance.creating_composer_skill_hash,
                    creating_arguments_hash=provenance.creating_arguments_hash,
                )
                prepared_prompt_blobs.append((path, prepared))
                container[key] = {"blob_ref": prepared.blob_id, "mode": "inline_content", "sha256": prepared.content_hash}
            node_options = authored_options
        # Echo tolerance (elspeth-c67fbbbd83): requirement rows echoed
        # verbatim from the stored node reduce to author shells; the
        # reconciliation pass below restores the server rows.
        if not interpretation_requirements_are_internal:
            node_options, review_refusal = _server_staged_requirement_boundary(
                node_options,
                stored_options=current_nodes[node_id].options if node_id in current_nodes else None,
                node_id=node_id,
            )
            if review_refusal is not None:
                _record_component_rejection(
                    _failure_result(state, review_refusal, error_code="server_owned_review_protected", rejected_component=node_ref)
                )
                continue
            node_options, node_requirement_echo = _normalize_echoed_interpretation_requirements(
                node_options,
                stored_options=current_nodes[node_id].options if node_id in current_nodes else None,
            )
            if node_requirement_echo:
                echoed_metadata_notes.append(_ECHOED_REVIEW_METADATA_NOTE)
        runtime_owned_error = _runtime_owned_llm_option_error(
            node_plugin,
            node_options,
            tool_name="set_pipeline",
            interpretation_requirements_are_internal=interpretation_requirements_are_internal,
            component_id=node_id,
        )
        if runtime_owned_error is not None:
            error_code = (
                "interpretation_requirements_invalid" if INTERPRETATION_REQUIREMENTS_KEY in node_options else "plugin_options_invalid"
            )
            _record_component_rejection(
                _failure_result(
                    state,
                    runtime_owned_error,
                    error_code=error_code,
                    rejected_component=node_ref,
                )
            )
            continue
        if not interpretation_requirements_are_internal:
            node_options = _canonicalize_authored_interpretation_requirements(
                node_options,
                component_id=node_id,
                existing_options=current_nodes[node_id].options if node_id in current_nodes else None,
            )
        # prompt_template as text with prompt_template_parts: null REPLACES
        # that node's stored prompt (see _whole_prompt_text_replacement). Every
        # rejection still returns the untouched ``state``, and reviews
        # reconcile against it.
        replacement: _PromptReplacement | None = None
        if node_plugin == "llm" and node_id in current_nodes and current_nodes[node_id].plugin == "llm":
            # The stored prompt's own text replaces nothing, whatever the parts key says.
            kept_options = _written_options_keeping_an_unchanged_prompt(current_nodes[node_id].options, node_options, merge_patch=False)
            if kept_options is not None:
                node_options = kept_options
                resent_prompt_node_ids.add(node_id)
            replacement = _whole_prompt_text_replacement(current_nodes[node_id].options, node_options)
        if replacement is not None:
            # A stored row that is already non-canonical is refused first, so
            # the replacement can never launder a malformed row away.
            stored_error = _composition_canonical_interpretation_requirement_error(state, tool_name="set_pipeline")
            if stored_error is not None:
                _record_component_rejection(
                    _failure_result(state, stored_error, error_code="interpretation_requirements_invalid", rejected_component=node_ref)
                )
                continue
            node_options, conflict = _written_options_for_prompt_replacement(node_options, current_nodes[node_id].options)
            if conflict is not None:
                _record_component_rejection(
                    _failure_result(state, f"Node '{node_id}': {conflict}", error_code="vague_term_unwired", rejected_component=node_ref)
                )
                continue
            superseded_review_ids.extend(replacement.superseded_review_ids)
        header_error = scrape_header_refusal(node_id, node_plugin, node_options)
        if header_error is not None:
            _record_component_rejection(
                _failure_result(state, header_error, error_code="plugin_options_invalid", rejected_component=node_ref)
            )
            continue
        review_options = _options_with_default_llm_reviews(
            node_id=node_id,
            plugin=node_plugin,
            options=node_options,
            existing_options=current_nodes[node_id].options if node_id in current_nodes else None,
        )
        if node_plugin == "llm":
            structured_error = _structured_prompt_template_refusal(
                node_id,
                replacement.base_options if replacement is not None else current_nodes[node_id].options if node_id in current_nodes else {},
                review_options,
            )
            if structured_error is not None:
                _record_component_rejection(
                    _failure_result(state, structured_error, error_code="prompt_template_parts_required", rejected_component=node_ref)
                )
                continue
        canonical_error = _canonical_interpretation_requirement_error(
            review_options,
            tool_name="set_pipeline",
        )
        if canonical_error is not None:
            _record_component_rejection(
                _failure_result(
                    state,
                    canonical_error,
                    error_code="interpretation_requirements_invalid",
                    rejected_component=node_ref,
                )
            )
            continue
        # A review row the canonicalizer could not complete (no usable
        # user_term → no synthesizable id) would otherwise escape
        # CompositionState.validate's unguarded prompt-shield walk as a raw
        # KeyError('id') — reject it here as a planner-repairable failure
        # with a closed, explainable error_code instead.
        review_parse_error = authored_node_interpretation_requirement_parse_error(node_id, review_options)
        if review_parse_error is not None:
            _record_component_rejection(
                _failure_result(state, review_parse_error, error_code="interpretation_requirements_invalid", rejected_component=node_ref)
            )
            continue
        credential_error = _candidate_credential_wiring_contract_failure(
            state,
            component_id=node_id,
            component_type="node",
            plugin_type="transform" if node_plugin is not None else None,
            plugin_name=node_plugin,
            options=review_options,
        )
        if credential_error is not None:
            _record_component_rejection(_candidate(credential_error))
            continue
        # Collectors reuse the batch-transform plugin contract, so their
        # plugin runs the same policy/prevalidation gates as transform and
        # aggregation plugins (barrier-scopes spec §3).
        if node_type in ("transform", "aggregation", "collector") and node_plugin is not None:
            plugin_error = _validate_plugin_name(context, "transform", node_plugin)
            if plugin_error is not None:
                _record_component_rejection(_plugin_policy_failure(state, plugin_error, rejected_component=node_ref))
                continue
            batch_placement_error = _batch_aware_placement_error(
                node_id, node_type, node_plugin, node.output_mode, node.trigger.authored_fields() if node.trigger is not None else None
            )
            if batch_placement_error is not None:
                _record_component_rejection(
                    _failure_result(state, batch_placement_error, error_code="batch_transform_misplaced", rejected_component=node_ref)
                )
                continue
            batch_required_error = _batch_aware_required_input_fields_error(node_id, node_plugin, review_options)
            if batch_required_error is not None:
                _record_component_rejection(
                    _failure_result(state, batch_required_error, error_code="batch_required_fields_invalid", rejected_component=node_ref)
                )
                continue

            # Before prevalidation, which withholds a top-level inline_content
            # marker as a deferred value: an LLM-authored blob in an llm prompt
            # surface or model refuses with the wire_blob_inline_ref text, as
            # upsert_node, patch_node_options and splice_transform do.
            prompt_surface_error = _llm_authored_inline_prompt_surface_error(
                context,
                tool_name="set_pipeline",
                node_id=node_id,
                plugin=node_plugin,
                options=review_options,
            )
            if prompt_surface_error is not None:
                _record_component_rejection(
                    _failure_result(
                        state,
                        prompt_surface_error.message,
                        error_code="prompt_file_too_large" if prompt_surface_error.oversized else "llm_authored_inline_blob_content",
                        rejected_component=node_ref,
                    )
                )
                continue
            # file_inject content is a user-uploaded file on every authoring path.
            file_inject_error = _file_inject_node_option_error(
                context,
                tool_name="set_pipeline",
                node_id=node_id,
                plugin=node_plugin,
                options=review_options,
            )
            if file_inject_error is not None:
                _record_component_rejection(
                    _failure_result(state, file_inject_error, error_code="file_inject_content_not_uploaded", rejected_component=node_ref)
                )
                continue

            node_prevalidation = _prevalidate_transform_for_context(context, node_plugin, review_options)
            if node_prevalidation is not None:
                _record_component_rejection(
                    _failure_result(
                        state,
                        node_prevalidation[0],
                        error_code=node_prevalidation[1],
                        plugin_identity=("transform", node_plugin),
                        rejected_component=node_ref,
                    )
                )
                continue

            # S2: confine nested provider_config persist_directory (RAG
            # retrieval). Parity with the per-output sink-path check below so
            # a bulk set_pipeline cannot wave through an escaping transform
            # path while rejecting an escaping sink path.
            provider_path_error = _validate_transform_provider_config_path(
                review_options,
                data_dir,
                session_id=session_id,
                require_data_dir=context.require_data_dir_for_paths,
                mcp_root_authority=context.mcp_root_authority,
            )
            if provider_path_error is not None:
                _record_component_rejection(
                    _failure_result(
                        state,
                        _path_policy_refusal_message(
                            context,
                            "Node options.provider_config.persist_directory is outside this session's permitted locations. Use an authorized session-local directory.",
                        ),
                        error_code="provider_config_path_policy_invalid",
                        rejected_component=node_ref,
                    )
                )
                continue
        # Validate gate condition expression at composition time.
        if node_type == "gate" and node.condition is not None:
            expr_error = _validate_gate_expression(node.condition)
            if expr_error is not None:
                _record_component_rejection(
                    _failure_result(state, expr_error, error_code="gate_condition_invalid", rejected_component=node_ref)
                )
                continue
            parity_error = _validate_gate_route_parity(node.condition, node.routes)
            if parity_error is not None:
                _record_component_rejection(
                    _failure_result(state, parity_error, error_code="gate_route_labels_mismatch", rejected_component=node_ref)
                )
                continue
        canonical_node_options[node_index] = review_options

    # 3. Validate output plugins and options
    # Root bare relative sink paths in the managed outputs pool exactly as
    # the canonical sink form does: "write it to colours.json" is the natural authoring form, and the
    # raw value would otherwise park an unrepairable S2 rejection. '..'
    # segments are rejected outright; absolutes pass through to the S2
    # allowlist below. The canonical dict feeds validation AND the stored
    # OutputSpec so one runnable value flows everywhere.
    canonical_out_options: dict[int, dict[str, JsonValue]] = {}
    # An output whose paths would not canonicalize has no entry below, so its
    # remaining checks are skipped outright rather than reading a missing
    # canonical option dict.
    uncanonical_output_indexes: set[int] = set()
    for index, output in enumerate(validated.outputs):
        try:
            canonical_out_options[index] = dict(canonical_sink_local_paths(output.options))
        except ValueError as exc:
            uncanonical_output_indexes.add(index)
            # Deliberately carries NO plugin_identity: this loop runs BEFORE
            # the one that resolves each output's plugin through the policy
            # view, so ``output.plugin`` here is unvalidated model text. The
            # consumer fails closed on its absence — the rejection loses an
            # advisory contract, which is the correct trade against handing a
            # catalog lookup a name nothing admitted.
            _record_component_rejection(
                _failure_result(
                    state,
                    str(exc),
                    error_code="plugin_options_invalid",
                    rejected_component=f"output:{output.sink_name}",
                )
            )
    for index, output in enumerate(validated.outputs):
        if index in uncanonical_output_indexes:
            continue
        out_name = output.sink_name
        output_ref = f"output:{out_name}"
        out_plugin = output.plugin
        out_options = canonical_out_options[index]
        endpoint_policy_error = web_aws_s3_endpoint_url_policy_error(out_plugin, out_options)
        if endpoint_policy_error is not None:
            _record_component_rejection(
                _failure_result(state, endpoint_policy_error, error_code="aws_s3_endpoint_url_not_allowed", rejected_component=output_ref)
            )
            continue
        plugin_error = _validate_plugin_name(context, "sink", out_plugin)
        if plugin_error is not None:
            _record_component_rejection(_plugin_policy_failure(state, plugin_error, rejected_component=output_ref))
            continue
        # The admitted model distinguishes omission from explicit {} even
        # for a direct tuple or a frozen custody retry. Only omission gets
        # the missing-options repair hint.
        options_missing = "options" not in output.model_fields_set
        if options_missing:
            out_prevalidation = _prevalidate_sink(out_plugin, out_options)
            out_collision_error = validate_composer_file_sink_collision_policy(
                out_plugin,
                out_options,
                require_explicit=context.explicit_file_sink_policy_required,
            )
            validation_error = out_prevalidation if out_prevalidation is not None else out_collision_error
            if validation_error is not None:
                _record_component_rejection(
                    _failure_result(
                        state,
                        _missing_output_options_repair_error(
                            sink_name=out_name,
                            plugin_name=out_plugin,
                            on_write_failure=output_failure_routes[index].value,
                            validation_error=validation_error,
                        ),
                        # The repair hint embeds the sink's option-shape
                        # rejection when that is what empty options failed on;
                        # the plugin was resolved by ``_validate_plugin_name``
                        # above, so the schema augmentation carries it. A
                        # collision-policy failure is not an option-shape
                        # rejection and carries nothing.
                        #
                        # ``error_code`` rides the SAME predicate: every other
                        # producer of the embedded rejection pairs the identity
                        # with ``plugin_options_invalid``, and a codeless entry
                        # here left ``validation_guidance`` unable to resolve
                        # the very rejection the hint quotes. The collision arm
                        # keeps the identity's ``None`` and carries its own
                        # write-policy classifier rather than an option code.
                        plugin_identity=("sink", out_plugin) if out_prevalidation is not None else None,
                        error_code="plugin_options_invalid" if out_prevalidation is not None else "file_sink_write_policy_invalid",
                        rejected_component=output_ref,
                    )
                )
                continue
        credential_error = _candidate_credential_wiring_contract_failure(
            state,
            component_id=out_name,
            component_type="output",
            plugin_type="sink",
            plugin_name=out_plugin,
            options=out_options,
        )
        if credential_error is not None:
            _record_component_rejection(_candidate(credential_error))
            continue
        out_path_error = _validate_sink_path(
            out_options,
            data_dir,
            session_id=session_id,
            require_data_dir=context.require_data_dir_for_paths,
            mcp_root_authority=context.mcp_root_authority,
        )
        if out_path_error is not None:
            _record_component_rejection(
                _failure_result(
                    state,
                    _path_policy_refusal_message(
                        context,
                        "Output path options (path, file or persist_directory) must use this session's permitted destinations. Use an authorized session-local output path.",
                    ),
                    error_code="sink_path_policy_invalid",
                    rejected_component=output_ref,
                )
            )
            continue
        out_prevalidation = _prevalidate_sink(out_plugin, out_options)
        if out_prevalidation is not None:
            _record_component_rejection(
                _failure_result(
                    state,
                    out_prevalidation,
                    error_code="plugin_options_invalid",
                    plugin_identity=("sink", out_plugin),
                    rejected_component=output_ref,
                )
            )
            continue
        out_collision_error = validate_composer_file_sink_collision_policy(
            out_plugin,
            out_options,
            require_explicit=context.explicit_file_sink_policy_required,
        )
        if out_collision_error is not None:
            _record_component_rejection(
                _failure_result(state, out_collision_error, error_code="file_sink_write_policy_invalid", rejected_component=output_ref)
            )
            continue

    # Every per-component gate has now run. Spec construction and the
    # whole-state checks below need a COMPLETE component set — a partially
    # validated candidate would either construct specs from options that
    # never passed their gate or report whole-state defects that are
    # artefacts of the missing components — so any collected rejection is
    # answered here, before construction starts.
    collected_rejection = _collected_component_failure()
    if collected_rejection is not None:
        return collected_rejection

    # 4. Construct specs (same field extraction as individual handlers)
    # ``node_type`` / ``edge_type`` are typed as ``str`` on
    # ``_PipelineNodeModel`` / ``_PipelineEdgeModel`` to preserve Tier-3
    # LLM-recoverable feedback (the handler reports unknown enum values
    # via semantic _failure_result; a Pydantic Literal rejection would
    # surface as ARG_ERROR with no repair guidance).  At the point we
    # construct :class:`NodeSpec` / :class:`EdgeSpec`, the downstream
    # validation (``_validate_plugin_name``, graph topology) and the
    # ``_batch_aware_placement_error`` checks above have not yet
    # rejected non-canonical enum values explicitly — that responsibility
    # remains on the state-level dataclass invariants.  The ``cast`` here
    # narrows the static type without re-validating; semantically wrong
    # enum values flow through to be rejected at runtime by NodeSpec /
    # EdgeSpec / CompositionState invariants.
    node_specs = []
    for node_index, n in enumerate(validated.nodes):
        fork_to = tuple(n.fork_to) if n.fork_to is not None else None
        # ``_PipelineNodeModel.branches`` is ``list[str] | dict[str, str] |
        # None``, and Pydantic materialises each arm as exactly that concrete
        # builtin — so the exact-type discriminator covers the same three
        # cases the ABC check did.
        branches = dict(n.branches) if type(n.branches) is dict else tuple(n.branches) if n.branches is not None else None
        nt = n.node_type
        node_spec = NodeSpec(
            id=n.id,
            node_type=cast(NodeType, nt),
            plugin=n.plugin,
            input=n.input,
            on_success=n.on_success,
            on_error=node_failure_routes[node_index].value if nt in ("transform", "aggregation", "gate") else n.on_error,
            options=canonical_node_options[node_index],
            condition=n.condition,
            routes=n.routes,
            fork_to=fork_to,
            branches=branches,
            policy=n.policy,
            merge=n.merge,
            # ``n.trigger`` is a typed :class:`_NodeTriggerModel` (or None) per F3 —
            # convert to a plain dict at the NodeSpec boundary because
            # :class:`NodeSpec.trigger` is typed ``Mapping[str, Any] | None`` and
            # is deep-frozen by ``freeze_fields("trigger")``; the freeze contract
            # requires a Mapping, not a Pydantic model instance.
            trigger=n.trigger.authored_fields() if n.trigger is not None else None,
            output_mode=n.output_mode,
            expected_output_count=n.expected_output_count,
            timeout_seconds=n.timeout_seconds,
            description=n.description,
            scope_name=n.scope_name,
            scope_opener=n.scope_opener,
            scope_policy=n.scope_policy,
        )
        # Validate every queue's intrinsic shape via the single shared guard
        # BEFORE the new state is assembled/assigned below, so a malformed
        # queue rolls the whole atomic replacement back with the prior state
        # unchanged. Pipeline completeness stays validation telemetry, not a
        # mutation rejection — an orphan queue is accepted here.
        queue_contract_error = queue_node_contract_error(node_spec)
        if queue_contract_error is not None:
            return _failure_result(state, queue_contract_error, error_code="queue_config_invalid", rejected_component=f"node:{n.id}")
        row_union_contract_error = _row_union_node_contract_error(
            node_spec,
            output_names=frozenset(output.sink_name for output in validated.outputs),
        )
        if row_union_contract_error is not None:
            message, error_code = row_union_contract_error
            return _failure_result(state, message, error_code=error_code, rejected_component=f"node:{n.id}")
        node_specs.append(node_spec)

    edge_specs = []
    for e in validated.edges:
        edge_specs.append(
            EdgeSpec(
                id=e.id,
                from_node=e.from_node,
                to_node=e.to_node,
                edge_type=e.edge_type,
                label=e.label,
            )
        )

    output_specs = []
    for output_index, o in enumerate(validated.outputs):
        output_specs.append(
            OutputSpec(
                name=o.sink_name,
                plugin=o.plugin,
                options=canonical_out_options[output_index],
                on_write_failure=output_failure_routes[output_index].value,
                description=o.description,
            )
        )

    # PipelineMetadata supplies its own defaults for ``name`` and
    # ``description``; only explicitly supplied fields replace them.
    # ``validated.metadata`` is None when the LLM omitted the ``metadata``
    # key entirely.
    metadata_spec = PipelineMetadata()
    if validated.metadata is not None:
        if validated.metadata.name is not None:
            metadata_spec = replace(metadata_spec, name=validated.metadata.name)
        if validated.metadata.description is not None:
            metadata_spec = replace(metadata_spec, description=validated.metadata.description)

    # 5. Build new state
    new_state = CompositionState(
        sources=source_specs,
        nodes=tuple(node_specs),
        edges=tuple(edge_specs),
        outputs=tuple(output_specs),
        metadata=metadata_spec,
        version=state.version + 1,
    )
    invariant_error = _post_mutation_invariant_error(new_state)
    if invariant_error is not None:
        message, error_code = invariant_error
        return _failure_result(state, message, error_code=error_code, rejected_component=None)
    try:
        new_state = reconcile_authoritative_reviews(state, new_state, turn_start=context.turn_start_state)
        if context.session_id is not None or not context.plugin_snapshot.is_trained_operator:
            new_state = with_prompt_shield_reviews(new_state, context.plugin_snapshot)
    except UnknownInterpretationRequirementError as exc:
        # Only the proposed-node renderer stamps component_id. Unattributed
        # failures must not disclose an inventory from an unknown custodian.
        reference = None
        rejected_component = None
        if exc.component_id is not None:
            rejected_component = f"node:{exc.component_id}"
            reference = CandidateReviewReferenceFacts(exc.requirement_id, exc.valid_requirement_ids)
        return _failure_result(
            state,
            review_reconciliation_failure_message(exc, retry_hint="Re-inspect the exact set_pipeline_arguments payload and retry."),
            error_code="review_reconciliation_failed",
            rejected_component=rejected_component,
            review_reference=reference,
        )
    except (KeyError, TypeError, ValueError) as exc:
        # The list-shape TypeError names an authored metadata shape defect,
        # rather than a failure of authoritative review reconciliation.
        if type(exc) is TypeError and str(exc) == "interpretation_requirements must be a list":
            return _failure_result(
                state,
                "interpretation_requirements must be a list.",
                error_code="interpretation_requirements_invalid",
                rejected_component=None,
            )
        return _failure_result(
            state,
            review_reconciliation_failure_message(
                exc,
                retry_hint="Re-inspect the exact set_pipeline_arguments payload and retry.",
            ),
            error_code="review_reconciliation_failed",
            rejected_component=None,
        )
    canonical_error = _composition_canonical_interpretation_requirement_error(
        new_state,
        tool_name="set_pipeline",
    )
    if canonical_error is not None:
        return _failure_result(
            state,
            canonical_error,
            error_code="interpretation_requirements_invalid",
            rejected_component=None,
        )
    review_contract_error = composition_review_contract_error(new_state)
    if review_contract_error is not None:
        # Tutorial op 1152d7e3 (2026-07-22): this rejection reached the planner
        # as a bare 'validation_error' placeholder — the actionable staging
        # instruction was redacted with the message — and the planner converged
        # by dropping every node. The closed code resolves to static guidance
        # via explain_validation_code.
        # An unwired vague_term likewise carries its own code: the repair is
        # wiring a prompt_template_parts interpretation_ref, not restaging
        # (session 4c42a794, 2026-09-01).
        return _failure_result(state, review_contract_error.message, error_code=review_contract_error.error_code, rejected_component=None)

    # A full replacement must be editable on its own. Incremental tools can
    # still introduce an edge before its endpoint within a turn.
    qualification = qualify_editable_checkpoint(new_state)
    if not qualification.eligible:
        # Only the live author can receive these names and IDs. Stored
        # checkpoint qualification reports categories without candidate values.
        # A reason that names no component reports the whole graph below.
        unnamed_reasons = [reason for reason in qualification.reason_codes if reason not in _NAMED_CHECKPOINT_REASONS]
        if len(unnamed_reasons) < len(qualification.reason_codes):
            for clash in component_name_clashes(new_state):
                if clash.reason == "duplicate_node_id":
                    rejection = _failure_result(
                        state,
                        f"More than one node has the ID '{clash.name}' (duplicate_node_id). "
                        "Give each node its own ID, update the edges that name it and resubmit set_pipeline.",
                        error_code="duplicate_node_id",
                        rejected_component=f"node:{clash.name}",
                    )
                elif clash.reason == "duplicate_output_name":
                    rejection = _failure_result(
                        state,
                        f"More than one output has the name '{clash.name}' (duplicate_output_name). "
                        "Give each output its own name, update the routes and edges that name it and resubmit set_pipeline.",
                        error_code="duplicate_output_name",
                        rejected_component=f"output:{clash.name}",
                    )
                elif clash.reason == "duplicate_edge_id":
                    rejection = _failure_result(
                        state,
                        f"More than one edge has the ID '{clash.name}' (duplicate_edge_id). "
                        "Give each edge its own ID and resubmit set_pipeline.",
                        error_code="duplicate_edge_id",
                        rejected_component=f"edge:{clash.name}",
                    )
                else:
                    rejection = _failure_result(
                        state,
                        f"The name '{clash.name}' is used by {clash.describe_users()}. "
                        "Sources, nodes and outputs share one set of names. Rename all but one of them, "
                        "update the routes and edges that name them and resubmit set_pipeline.",
                        error_code=(
                            "checkpoint_ineligible"
                            if clash.node_type is None
                            else "queue_name_collision"
                            if clash.node_type == "queue" and not clash.output
                            else "node_id_collides_with_source_or_sink"
                        ),
                        rejected_component=_source_component_id(clash.name) if clash.node_type is None else f"node:{clash.name}",
                    )
                _record_component_rejection(rejection)
            for edge_id in dangling_edge_ids(new_state):
                _record_component_rejection(
                    _failure_result(
                        state,
                        "The edge references an unknown endpoint (edge_unknown_node). "
                        "Correct its endpoints or remove it and resubmit set_pipeline.",
                        error_code="edge_unknown_node",
                        rejected_component=f"edge:{edge_id}",
                    )
                )
            if not component_rejections:
                raise AuditIntegrityError("Checkpoint qualification lost the rejected component")
        if unnamed_reasons:
            # Lead with a reason that has its own code: its guidance names the repair.
            coded = [code for code in unnamed_reasons if code in _CHECKPOINT_VALIDATION_CODES]
            reason = coded[0] if coded else "checkpoint_ineligible"
            _record_component_rejection(
                _failure_result(
                    state,
                    f"The replacement graph is not editable ({', '.join(unnamed_reasons)}). "
                    "Use distinct component names, unique nonblank IDs and edges between existing components. "
                    "Correct the graph and resubmit set_pipeline.",
                    error_code=reason,
                    rejected_component=None,
                )
            )
        rejected = _collected_component_failure()
        if rejected is None:
            raise AuditIntegrityError("Checkpoint qualification lost its refusal")
        return rejected

    # 6. Report all nodes + sources + outputs as affected
    affected = (*(_source_component_id(name) for name in source_specs), *(n.id for n in node_specs), *(o.name for o in output_specs))
    data: dict[str, Any] | None = None
    if resolved_source_blob is not None:
        source_blob_payload = {"source_blob": resolved_source_blob.payload}
        data = source_blob_payload if data is None else {**data, **source_blob_payload}
    if echoed_metadata_notes:
        # De-duplicated in first-seen order: one advisory per note kind, no
        # matter how many components echoed.
        note_payload = {"server_owned_metadata_note": " ".join(dict.fromkeys(echoed_metadata_notes))}
        data = note_payload if data is None else {**data, **note_payload}
    if superseded_review_ids:
        # The replaced prompts' vague-term reviews, named so the model can tell
        # the user which definitions no longer apply.
        superseded_payload = {"superseded_review_ids": list(superseded_review_ids)}
        data = superseded_payload if data is None else {**data, **superseded_payload}
    prompt_unchanged_node_ids = [
        node.id
        for node in new_state.nodes
        if node.id in resent_prompt_node_ids and _prompt_and_reviews_unchanged(current_nodes[node.id], node)
    ]
    if prompt_unchanged_node_ids:
        kept_payload = {
            PROMPT_UNCHANGED_NODE_IDS_KEY: prompt_unchanged_node_ids,
            PROMPT_UNCHANGED_NOTE_KEY: PROMPT_UNCHANGED_NOTE,
        }
        data = kept_payload if data is None else {**data, **kept_payload}
    return _candidate(
        _mutation_result(
            new_state,
            affected,
            data=data,
            full_replacement=True,
            catalog=context.catalog,
        )
    )


def _custody_arguments(
    arguments: Mapping[str, JsonValue],
    prepared_inline_blob: _PreparedBlobCreate | None,
) -> dict[str, JsonValue]:
    """Copy the direct call's arguments for pipeline custody.

    This is the only place the direct ``set_pipeline`` path copies the whole
    tool input. When the source file was already stored, the copy names it by
    ``blob_id`` instead of carrying its bytes inline; every other argument is
    kept as the caller sent it.
    """
    custody_args = dict(arguments)
    if prepared_inline_blob is not None:
        original_source = arguments["source"]
        if type(original_source) is not dict:
            raise AuditIntegrityError("set_pipeline candidate lost its original source")
        source_args = dict(original_source)
        del source_args["inline_blob"]
        source_args["blob_id"] = prepared_inline_blob.blob_id
        custody_args["source"] = source_args
    return custody_args


def _execute_set_pipeline(
    validated: SetPipelineArgumentsModel,
    received: ReceivedToolArguments,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Build and settle one atomic full-pipeline replacement."""
    candidate = _build_set_pipeline_candidate(validated, state, context)
    result = candidate.result
    prepared_inline_blob = candidate.prepared_inline_blob
    if not result.success or (prepared_inline_blob is None and not candidate.prepared_prompt_blobs):
        return result

    origin = context.require_effect_origin()
    if type(origin) is ProposalAcceptance:
        raise AuditIntegrityError("Stored pipeline proposal contains inline file content")

    session_engine = context.session_engine
    session_id = context.session_id
    if session_engine is None or session_id is None:
        return _candidate_rejection_result(
            state,
            "set_pipeline source.inline_blob requires session context.",
            error_code="source_binding_context_unavailable",
            rejected_component="source",
        )
    original_arguments: dict[str, JsonValue] = deep_thaw(received.value)
    custody_args = _custody_arguments(original_arguments, prepared_inline_blob)
    max_storage = _resolve_blob_quota_bytes(context.max_blob_storage_per_session_bytes)
    prompt_arguments_hash = (
        prompt_call_arguments_hash(original_arguments, prepared_inline_blob)
        if prepared_inline_blob is not None and candidate.prepared_prompt_blobs
        else None
    )
    preparation = None
    if candidate.prepared_prompt_blobs:
        preparation = prepare_pipeline_custody(
            ReceivedToolArguments(custody_args),
            None,
            session_id=session_id,
            max_storage_per_session=max_storage,
            prompt_blobs=candidate.prepared_prompt_blobs,
            prompt_arguments_hash=prompt_arguments_hash,
        )
    effect_arguments = (
        preparation.arguments_digest
        if preparation is not None
        else EffectArgumentsDigest.set_pipeline(authority_hash=composer_authority_hash(custody_args))
    )
    if preparation is not None:
        if context.data_dir is None:
            raise AuditIntegrityError("inline pipeline custody requires data_dir")
        authority, operation = _require_blob_tool_authority(context)
        try:
            reserve_pipeline_files(
                preparation,
                engine=session_engine,
                data_dir=context.data_dir,
                origin=origin,
                context=operation,
                authority=authority,
                direct_source=prepared_inline_blob,
            )
        except BlobQuotaExceededError as exc:
            return _candidate_rejection_result(
                state,
                pipeline_quota_message(exc, preparation, session_engine, direct_source=prepared_inline_blob),
                error_code="blob_quota_exceeded",
                rejected_component=None,
            )
    if prepared_inline_blob is not None:
        quota_error = _persist_prepared_blob_create(
            prepared_inline_blob,
            already_reserved=preparation is not None,
            session_engine=session_engine,
            session_id=session_id,
            origin=origin,
            effect_arguments=effect_arguments,
            max_blob_storage_per_session_bytes=context.max_blob_storage_per_session_bytes,
            session_operation_context=context.session_operation_context,
            session_operation_authority=context.session_operation_authority,
        )
        if quota_error is not None:
            return _candidate_rejection_result(state, quota_error, error_code="blob_quota_exceeded", rejected_component="source")
    if preparation is None:
        if prepared_inline_blob is None:
            raise AuditIntegrityError("inline source preparation missing after candidate acceptance")
        inline_payload = {"inline_blob": _blob_create_payload(prepared_inline_blob)}
        if result.data is not None and not isinstance(result.data, Mapping):
            raise AuditIntegrityError("set_pipeline candidate returned non-object data")
        data = inline_payload if result.data is None else {**result.data, **inline_payload}
        return replace(result, data=data)
    if context.data_dir is None:
        raise AuditIntegrityError("inline pipeline custody requires data_dir")
    try:
        finalize_pipeline_custody_sync(
            preparation,
            engine=session_engine,
            data_dir=context.data_dir,
            max_storage_per_session=max_storage,
            origin=origin,
            effect_arguments=effect_arguments,
            session_operation_context=context.session_operation_context,
            session_operation_authority=context.session_operation_authority,
        )
    except BlobQuotaExceededError as exc:
        return _candidate_rejection_result(
            state,
            pipeline_quota_message(exc, preparation, session_engine),
            error_code="blob_quota_exceeded",
            rejected_component=None,
        )
    safe_candidate = build_set_pipeline_candidate(preparation.arguments.value, state, context)
    if (
        (candidate.acceptable and not safe_candidate.acceptable)
        or safe_candidate.prepared_inline_blob is not None
        or safe_candidate.prepared_prompt_blobs
    ):
        raise AuditIntegrityError("custody-safe pipeline failed canonical revalidation")
    safe_result = safe_candidate.result if safe_candidate.result.success else result
    if prepared_inline_blob is not None:
        rebound_sources = dict(safe_result.updated_state.sources)
        for name, source in result.updated_state.sources.items():
            if source.options.get("blob_ref") == prepared_inline_blob.blob_id:
                rebound_sources[name] = source
        safe_result = replace(safe_result, updated_state=replace(safe_result.updated_state, sources=rebound_sources))
    inline_payload = {"inline_blob": _blob_create_payload(prepared_inline_blob)} if prepared_inline_blob is not None else {}
    if prepared_inline_blob is not None or not candidate.acceptable:
        if result.data is not None and not isinstance(result.data, Mapping):
            raise AuditIntegrityError("set_pipeline candidate returned non-object data")
        data = inline_payload if result.data is None else {**result.data, **inline_payload}
    else:
        if safe_result.data is not None and not isinstance(safe_result.data, Mapping):
            raise AuditIntegrityError("set_pipeline custody returned non-object data")
        data = {} if safe_result.data is None else {**safe_result.data}
    return replace(safe_result, data=data)


def _set_pipeline_effects(validated: SetPipelineArgumentsModel) -> ToolEffects:
    """Classify prospective inline custody without preparing or writing bytes."""
    if validated.source is not None and validated.source.inline_blob is not None:
        return ToolEffects((*GRAPH_EFFECTS.domains, EffectDomain.BLOB_STORE))
    for node in validated.nodes:
        if node.plugin == "llm":
            options = node.options
            if any(type(options.get(field)) is dict and "inline_blob" in options[field] for field in ("prompt_template", "system_prompt")):
                return ToolEffects((*GRAPH_EFFECTS.domains, EffectDomain.BLOB_STORE))
            queries = options.get("queries")
            entries = queries.values() if isinstance(queries, Mapping) else queries if isinstance(queries, list) else ()
            if any(
                isinstance(query, Mapping) and type(query.get("template")) is dict and "inline_blob" in query["template"]
                for query in entries
            ):
                return ToolEffects((*GRAPH_EFFECTS.domains, EffectDomain.BLOB_STORE))
    return GRAPH_EFFECTS


_SET_PIPELINE_DECLARATION = ToolDeclaration(
    name="set_pipeline",
    response_contract=SET_PIPELINE_RESPONSE,
    binding=bind_arguments_with_received(
        SetPipelineArgumentsModel, _execute_set_pipeline, label="set_pipeline arguments", effects=_set_pipeline_effects
    ),
    kind=ToolKind.MUTATION,
    description=(
        "Atomically create or fully rebuild the graph. Use explicit source schemas for wide field requirements. "
        "Prompt templates must fit 65536 bytes and all prompt files must fit 262144 bytes each. For narrow edits, use the "
        "tool that matches the edit: `patch_node_options` for an option-only change, `splice_transform` to "
        "insert one transform on a direct linear path, `upsert_node` / `upsert_edge` to add or rewire a node. "
        "On structured prompts, changed prompt_template with prompt_template_parts: null "
        "replaces the whole prompt. Identical rendered text keeps its parts. Applied results list removed vague-term reviews in `superseded_review_ids`. "
        "Resend unchanged nodes from get_pipeline_state(component='set_pipeline_arguments') "
        "if available. Blob bindings need a sole 'source' for this read. Changed prompt_template needs prompt_template_parts (prompt_template_parts_required)."
    ),
    json_schema={
        "type": "object",
        "properties": {
            "source": {
                "type": "object",
                "additionalProperties": False,
                "description": (
                    "Use blob_id or inline_blob. Files can survive rejection. A storage quota refusal saves no new files. "
                    "Two non-null bindings are ambiguous and rejected. Supply a source or sources object. "
                    "A null source never preserves the current source. On rebuild, repeat the full source "
                    "block including any existing blob_id."
                ),
                "properties": {
                    "plugin": {"type": "string"},
                    "blob_id": {
                        "type": ["string", "null"],
                        "description": "Ready session blob ID as in set_source_from_blob. Here, null means absent.",
                    },
                    "options": {
                        "type": "object",
                        "description": "Plugin-specific source config. Required by most file/data sources."
                        + _PIPELINE_SOURCE_OPTIONS_SCHEMA_NOTE,
                    },
                    "on_success": {
                        "type": "string",
                        "description": (
                            "Published connection. Match a downstream 'input', 'branches' value or 'sink_name' by name, not node ID."
                        ),
                    },
                    "on_validation_failure": {
                        "type": "string",
                        "description": "Required explicit non-empty source-validation failure choice: 'discard' or an eligible named sink. Any other value, including 'quarantine', must match a configured output/sink name. Full replacement does not reuse prior choices; null/empty is invalid.",
                    },
                    "description": {
                        "type": ["string", "null"],
                        "description": _STEP_DESCRIPTION_DESCRIPTION,
                    },
                    "inline_blob": {
                        "type": ["object", "null"],
                        "additionalProperties": False,
                        "description": "Literal source data with create_blob fields. Here, null means absent.",
                        "properties": {
                            "filename": {"type": "string"},
                            "mime_type": {
                                "type": "string",
                                "enum": sorted(ALLOWED_MIME_TYPES),
                            },
                            # Discloses the cap _InlineBlobModel.content enforces
                            # (redaction.py, Field(max_length=262_144)).
                            "content": {"type": "string", "maxLength": 262_144},
                            "description": {"type": ["string", "null"]},
                        },
                        "required": ["filename", "mime_type", "content"],
                    },
                },
                "required": ["plugin", "on_success", "on_validation_failure"],
            },
            "sources": {
                "type": "object",
                "description": (
                    "Named source roots keyed by stable source name; use instead of source for multi-source "
                    "pipelines. Values share source's shape minus blob_id/inline_blob. null carries NO "
                    "meaning; every call must supply source or sources as a real object."
                ),
                "additionalProperties": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "plugin": {"type": "string"},
                        "options": {
                            "type": "object",
                            "description": "Plugin-specific source config." + _PIPELINE_SOURCE_OPTIONS_SCHEMA_NOTE,
                        },
                        "on_success": {"type": "string"},
                        "on_validation_failure": {
                            "type": "string",
                            "description": "Required explicit non-empty source-validation failure choice: 'discard' or an eligible named sink. Any other value, including 'quarantine', must match a configured output/sink name. Full replacement does not reuse prior choices; null/empty is invalid.",
                        },
                        "description": {
                            "type": ["string", "null"],
                            "description": _STEP_DESCRIPTION_DESCRIPTION,
                        },
                    },
                    "required": ["plugin", "on_success", "on_validation_failure"],
                },
            },
            "nodes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "node_type": {"type": "string"},
                        "plugin": {"type": ["string", "null"]},
                        "input": {
                            "type": "string",
                            "description": (
                                "Upstream published connection this node consumes, normally an on_success or gate route. "
                                "Valid implicit aggregation/queue/coalesce publications can equal the publisher's node id. "
                                "Follow coalesce/row_union branch rules. The only processing step an error route can name "
                                "closes the row's group and counts the row as lost."
                            ),
                        },
                        "on_success": {
                            "type": ["string", "null"],
                            "description": (
                                "Match a downstream input, branches value or sink_name by connection name. "
                                "Omit for gates (they route via "
                                "condition+routes). A coalesce publishes under its own node id, and "
                                "its on_success, when set, may ONLY name a sink. A row_union's "
                                "on_success must name a downstream processing connection, never a sink."
                            ),
                        },
                        "on_error": {
                            "type": ["string", "null"],
                            "minLength": 1,
                            "description": (
                                "Node-level error policy (transform/aggregation/gate): 'discard' or a declared sink "
                                "name. A transform or gate in a group can name the step that closes it to count the row as lost. "
                                "Aggregations cannot. No other processing step is allowed. "
                                "Transforms, aggregations and gates require an explicit choice on every replacement. "
                                "Set it on the gate, never as an edge, for evaluation failures, unknown routes or results other than booleans or text. "
                                "A failed aggregation batch applies this policy to every buffered row. Discard records a gate error as a failure and a transform or aggregation error as quarantine."
                            ),
                        },
                        "options": {
                            "type": "object",
                            "description": 'Plugin-specific node config. Row-column options use the field name carried by upstream rows, normally a normalized header or source field_mapping target. For an LLM prompt_template, system_prompt or query template longer than 100 words or 1,000 prose characters, use {"inline_blob": {"filename": "prompt.txt", "mime_type": "text/plain", "content": "full text"}} at that field.'
                            + _LLM_OPTIONS_OWNERSHIP_SCHEMA_NOTE,
                        },
                        "condition": {"type": ["string", "null"]},
                        "routes": {
                            "type": ["object", "null"],
                            "additionalProperties": {"type": "string"},
                            "description": (
                                "Map both 'true' and 'false' for booleans, or returned text labels, to a sink, connection, 'fork' with fork_to, or "
                                "'discard' for an audited terminal drop."
                            ),
                        },
                        "fork_to": {"type": ["array", "null"], "items": {"type": "string"}},
                        "branches": {
                            "type": ["array", "object", "null"],
                            "items": {"type": "string"},
                            "additionalProperties": {"type": "string"},
                            "description": (
                                "Branch inputs for coalesce or row_union. For row_union, every "
                                "branches value is a real consumed input connection; input must "
                                "repeat the first value only as an adapter placeholder."
                            ),
                        },
                        "policy": {"type": ["string", "null"]},
                        "merge": {"type": ["string", "null"]},
                        "trigger": {
                            "type": ["object", "null"],
                            "properties": {
                                "count": {"type": ["integer", "null"]},
                                "timeout_seconds": {"type": ["number", "null"]},
                                "condition": {"type": ["string", "null"], "description": _TRIGGER_CONDITION_DESCRIPTION},
                            },
                            "additionalProperties": False,
                        },
                        "output_mode": {
                            "type": ["string", "null"],
                            "description": "Aggregation mode: transform (default), or passthrough only when the plugin's catalogue aggregation_output_modes includes it; passthrough requires one emitted row per buffered row.",
                        },
                        "expected_output_count": {
                            "type": ["integer", "null"],
                            "description": (
                                "Expected aggregation output row count for output_mode='transform' (the default); omit for 'passthrough'. "
                                "Also omit when output count depends on group_by distinct values."
                            ),
                        },
                        "timeout_seconds": {
                            "type": ["number", "null"],
                            "exclusiveMinimum": 0,
                            "description": ("Optional finite positive timeout for structural barrier nodes (coalesce or row_union)."),
                        },
                        "description": {
                            "type": ["string", "null"],
                            "description": _STEP_DESCRIPTION_DESCRIPTION,
                        },
                        "scope_name": {
                            "type": ["string", "null"],
                            "description": "Scope identifier for the EXPAND group this collector closes (collector only).",
                        },
                        "scope_opener": {
                            "type": ["string", "null"],
                            "description": ("Node id of the multi-row transform that opens the collector's EXPAND group (collector only)."),
                        },
                        "scope_policy": {
                            "type": ["string", "null"],
                            "description": (
                                "Group arrival policy (collector only): 'require_all' or 'best_effort'. REQUIRED for "
                                "collectors — there is no default; the author decides whether a lost member fails the group."
                            ),
                        },
                    },
                    "required": ["id", "node_type", "input"],
                    "additionalProperties": False,
                },
                "description": (
                    "Node specs. A queue node is a structural fan-in point: node_type='queue', id == input == the "
                    "shared connection name, plugin and every routing field omitted, options at most an optional "
                    "description; multiple producers may publish that name precisely because the queue is declared. "
                    "A row_union is plugin-free require_all fork reconvergence: at least two ordered branches, "
                    "input set to the first branch connection, on_success published to downstream processing "
                    "(not a sink), no options/routing/policy/merge fields, optional timeout_seconds. "
                    "A collector closes a declared EXPAND scope: node_type='collector', a batch-aware plugin, "
                    "and the scope binding authored on the node — scope_name, scope_opener (the multi-row "
                    "transform that opens the group), and scope_policy ('require_all' or 'best_effort', no default)."
                ),
            },
            "edges": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "from_node": {"type": "string"},
                        "to_node": {"type": "string"},
                        "edge_type": {
                            "type": "string",
                            "enum": list(literal_values(EdgeType)),
                        },
                        "label": {"type": ["string", "null"]},
                    },
                    "required": ["id", "from_node", "to_node", "edge_type"],
                    "additionalProperties": False,
                },
                "description": (
                    "Edge specs. edge_type='on_error' is supported for transform/aggregation sink wiring only; "
                    "a gate's evaluation-error policy is the node's on_error field. "
                    "Advisory display records: node connection fields are the authoritative runtime "
                    "wiring, and [] is complete for a fully-wired topology."
                ),
            },
            "outputs": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "sink_name": {
                            "type": "string",
                            "description": (
                                "Sink identifier and routing target: name it from an upstream success/gate route or "
                                "an eligible source-validation, processing-error or sink-write-failure policy. "
                                "It need not match a node id."
                            ),
                        },
                        "plugin": {"type": "string"},
                        "options": {
                            "type": "object",
                            "description": "Plugin-specific sink config." + _OUTPUT_OPTIONS_OWNERSHIP_SCHEMA_NOTE,
                        },
                        "on_write_failure": {
                            "type": "string",
                            "description": "Required explicit non-empty failure choice; full replacement does not reuse prior choices.",
                        },
                        "description": {
                            "type": ["string", "null"],
                            "description": _STEP_DESCRIPTION_DESCRIPTION,
                        },
                    },
                    "required": ["sink_name", "plugin", "on_write_failure"],
                    "additionalProperties": False,
                    "examples": [
                        {
                            "sink_name": "results",
                            "plugin": "json",
                            "options": {
                                "path": "outputs/results.json",
                                "schema": {"mode": "observed"},
                                "mode": "write",
                                "collision_policy": "auto_increment",
                            },
                            "on_write_failure": "discard",
                        }
                    ],
                },
                "description": (
                    f"Output specs. For {FILE_SINK_PLUGIN_SLASH_TEXT} file sinks in runnable web pipelines, "
                    "options must include path, schema, explicit mode ('write' or 'append'), and explicit "
                    "collision_policy. Sink schema.fields and custom header keys use carried row names, normally normalized source headers or mapping targets."
                ),
            },
            "metadata": {
                "type": ["object", "null"],
                "additionalProperties": False,
                "description": "Pipeline metadata {name?, description?}. Omission resets the name to Untitled Pipeline and clears the description. Resend both to keep them.",
                "properties": {
                    "name": {"type": ["string", "null"]},
                    "description": {"type": ["string", "null"]},
                },
            },
        },
        "oneOf": [
            {"required": ["source"]},
            {"required": ["sources"]},
        ],
        "required": ["nodes", "edges", "outputs"],
        "additionalProperties": False,
    },
    augments_on_failure=True,
)


@observation_boundary(
    tier=3,
    source="LLM composer get_pipeline_state tool-call component argument",
    source_param="component",
    suppresses=("R5",),
    invariant="returns False for non-string or non-alias component values; never raises on component",
)
def _is_full_state_component_alias(component: Any) -> bool:
    """Return whether a component argument explicitly requests full state."""
    return isinstance(component, str) and component.strip().lower() in _FULL_STATE_COMPONENT_ALIAS_SET


def _execute_get_pipeline_state(
    validated: GetPipelineStateArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Return full pipeline state including all options.

    If ``component`` is specified, returns only that component's details.
    Otherwise returns the full state: source, all nodes with options, all
    outputs with options, edges, and metadata.
    """
    component = validated.component
    data: Any
    # A whole-graph read (no component, or a full-state alias) is refused when
    # its diagnostics exceed the page budget; a read that names one component is not.
    whole_graph = False

    if validated.since_start:
        if component is not None:
            return _failure_result(
                state, "Use since_start=true without component to obtain all changes in this turn.", error_code="argument_error"
            )
        if context.baseline is None or context.baseline_kind != "request_start":
            return _failure_result(
                state,
                "No turn-start graph is available on this surface. Use explicit full inspection.",
                error_code="diff_baseline_unavailable",
            )
        if has_duplicate_component_identities(context.baseline) or has_duplicate_component_identities(state):
            return _failure_result(
                state,
                "Changes-only inspection requires unique component identities. Use explicit full inspection.",
                error_code="duplicate_component_identity",
                with_state_validation=False,
            )
        data = pipeline_state_changes(context.baseline, state)
    elif component == "set_pipeline_arguments":
        exact_arguments, round_trip_error = _serialize_set_pipeline_arguments(state)
        if round_trip_error is not None:
            return _failure_result(
                state,
                f"Pipeline cannot be represented as exact set_pipeline arguments: {round_trip_error}. "
                "Read the node or output you need by its id instead.",
                error_code="round_trip_unavailable",
            )
        assert exact_arguments is not None
        data = exact_arguments
    elif component == "source":
        data = {"sources": {name: _serialize_source(source) for name, source in state.sources.items()}}
    elif component is not None:
        # Try node, then output, then source
        node = next((n for n in state.nodes if n.id == component), None)
        if node is not None:
            data = {"node": _serialize_node(node)}
        else:
            output = next((o for o in state.outputs if o.name == component), None)
            if output is not None:
                data = {"output": _serialize_output(output)}
            elif component in state.sources:
                data = {"sources": {name: _serialize_source(source) for name, source in state.sources.items() if name == component}}
            elif _is_full_state_component_alias(component):
                data = _serialize_full_pipeline_state(state, requested_component=component)
                whole_graph = True
            else:
                return _failure_result(
                    state,
                    f"Component '{component}' not found. Specify 'source', a source name, a node ID, an output name, "
                    "or a full-state alias ('full', 'all', 'pipeline', or empty string).",
                )
    else:
        data = _serialize_full_pipeline_state(state, requested_component=None)
        whole_graph = True

    data = redact_source_storage_path(data)
    result = _discovery_result(state, data)
    return bounded_state_inspection(
        result,
        context,
        field_path=validated.field_path,
        offset_chars=validated.offset_chars,
        expected_sha256=validated.expected_sha256,
        since_start=validated.since_start,
        whole_graph=whole_graph,
    )


def _handle_get_pipeline_state(validated: GetPipelineStateArgumentsModel, state: CompositionState, context: ToolContext) -> ToolResult:
    result = _execute_get_pipeline_state(validated, state, context)
    return enforce_state_inspection_limit(result, context)


_GET_PIPELINE_STATE_DECLARATION = ToolDeclaration(
    name="get_pipeline_state",
    binding=bind_arguments(GetPipelineStateArgumentsModel, _handle_get_pipeline_state, label="get_pipeline_state arguments"),
    kind=ToolKind.DISCOVERY,
    response_contract=PIPELINE_STATE_RESPONSE_CONTRACT,
    description=(
        "Inspect graph or since_start changes. Oversized whole-graph reads return a structural `view`, "
        "or are refused when full diagnostics leave no room (name a component or field_path); "
        "pages carry exact `content`, `encoding`, `field_path`, `offset_chars`, `total_chars`, `next_offset_chars` and `sha256`. "
        "Use field_path for exact values; pass the hash to continue. "
        "When full diagnostics would crowd out any other page, its `validation` lists only the first error codes and a `post_call_hints` line gives the totals; "
        "preview_pipeline returns the full diagnostics. "
        "Changes give `baseline_kind`, `from_version`, `projection`, and `changes` with `operation`, `path`, optional `value`; `sources_order` or a node's `branches_order` is there only if that order changed. "
        'For the web set_pipeline tool, put the flat `set_pipeline_arguments` document inside {"pipeline": <document>}; do not send its source/nodes/edges/outputs fields at the top level. '
        "Full diagnostic reads include `inspection`: `requested_component`, `resolved_component` and `accepted_full_state_aliases`."
    ),
    json_schema={
        "type": "object",
        "properties": {
            "field_path": {
                "type": "string",
                "maxLength": 512,
                "description": "Exact JSON pointer: node /input or /options/system_prompt; output /options/<key>. Wrapper /node/input works. Source /sources/<name>/on_success. Use /on_success only for a sole source in a source read. Empty reads bounded pages.",
            },
            "offset_chars": {
                "type": "integer",
                "minimum": 0,
                "description": "Page `offset_chars` (default 0) within `total_chars`. Follow `next_offset_chars`; supply the returned `sha256` as expected_sha256.",
            },
            "expected_sha256": {
                "type": "string",
                "pattern": "^[0-9a-f]{64}$",
                "description": "Content identity returned by the previous page; required when offset_chars is greater than zero.",
            },
            "since_start": {
                "type": "boolean",
                "description": "Requires request_start. Return `changes` with `baseline_kind` and `from_version`: each `operation` has a `path` and optional `value`. The `projection` keys components by ID. Do not combine with component; default false.",
            },
            "component": {
                "type": "string",
                "description": (
                    "Use 'source' for all sources. Exact node IDs, output names and source names take precedence over full-state aliases. "
                    "For full state omit component, or pass 'full', 'all', 'pipeline', "
                    "or pass the empty string. Use 'set_pipeline_arguments' for the flat authoring document; "
                    'the web set_pipeline call requires {"pipeline": <document>}. '
                    "That document is refused when a source bound with set_source_from_blob is named other than 'source' "
                    "or sits beside other sources; then read the node or output by its id instead. "
                    "Ordinary inspection output is diagnostic only."
                ),
            },
        },
        "required": [],
        "additionalProperties": False,
    },
    cacheable=False,
)


def _find_node_or_raise(state: CompositionState, affected_node_id: str) -> NodeSpec:
    node = next((n for n in state.nodes if n.id == affected_node_id), None)
    if node is None:
        known = sorted(n.id for n in state.nodes)
        raise ToolArgumentError(
            code="semantic_rule",
            argument="affected_node_id",
            expected=f"id of an existing LLM transform (known ids: {known!r})",
            actual_type=f"unknown id {affected_node_id!r}",
        )
    return node


def _matching_interpretation_sites(
    state: CompositionState,
    affected_node_id: str,
    kind: InterpretationKind,
    user_term: str,
) -> list[str]:
    normalized_user_term = user_term.strip()
    try:
        sites = interpretation_sites(state)
    except InterpretationReviewCapacityError as exc:
        raise ToolArgumentError(
            code="semantic_rule",
            argument="affected_node_id",
            expected="source data-contract analysis within the bounded work limit",
            actual_type="source/required-field combination exceeds the review-analysis limit",
        ) from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise ToolArgumentError(
            code="semantic_rule",
            argument="affected_node_id",
            expected="well-formed interpretation authoring metadata",
            actual_type=f"invalid interpretation metadata: {exc}",
        ) from exc
    return [
        site.user_term
        for site in sites
        if site.component_id == affected_node_id and site.kind is kind and site.user_term == normalized_user_term
    ]


@trust_boundary(
    tier=3,
    source="LLM composer tool-call state (composer/LLM-authored composition state re-read from session storage)",
    source_param="state",
    suppresses=("R1", "R5"),
    invariant="raises ToolArgumentError on review-component shape/semantic mismatch; never coerces",
    test_ref="tests/unit/web/composer/test_request_interpretation_review_tool.py::test_04_wrong_kind_node_raises",
    test_fingerprint="bb71cdbf2a60eb1348ab865028d80f2c1303d84495f82b5eb2572e170a96ef1d",
)
def _assert_affected_component(
    state: CompositionState,
    affected_node_id: str,
    kind: InterpretationKind,
    user_term: str,
    llm_draft: str | None = None,
) -> str | None:
    """Tier-3 boundary check on the LLM-supplied review component.

    Raises :class:`ToolArgumentError` with an actionable message when:

    * ``invented_source`` does not target an existing source component, or the
      source lacks composer-authored source metadata;
    * prompt and vague-term kinds do not target an existing LLM node;
    * pipeline decisions do not target an existing node with matching review
      metadata;
    * pending review sites do not match the structured authoring metadata
      (with legacy placeholder fallback for vague terms).

    Each branch raises ARG_ERROR (not a Tier-1 crash) because the LLM can
    recover by staging the right source/node metadata and retrying the tool
    call. Term matching remains strict after stripping surrounding whitespace.

    Returns the *effective* review draft: the staged requirement draft where
    the site carries one (the server-owned source of truth,
    elspeth-9d59c33480), else the caller-provided ``llm_draft``, else ``None``
    (a legacy vague-term placeholder site with no staged draft and no
    submission). When both exist they must byte-match, so the two sources
    never diverge on the returned value.
    """
    if kind is InterpretationKind.INVENTED_SOURCE:
        source_name = source_name_from_component_id(affected_node_id)
        if source_name is None:
            raise ToolArgumentError(
                code="semantic_rule",
                argument="affected_node_id",
                expected="'source' for invented_source or 'source:<name>' for a named source",
                actual_type="node id",
            )
        source = state.sources.get(source_name)
        if source is None or SOURCE_AUTHORING_KEY not in source.options:
            raise ToolArgumentError(
                code="semantic_rule",
                argument="affected_node_id",
                expected="source with composer-authored source metadata",
                actual_type="source without metadata",
            )
        if INTERPRETATION_REQUIREMENTS_KEY not in source.options:
            raise ToolArgumentError(
                code="semantic_rule",
                argument="affected_node_id",
                expected=f"source to contain a pending {kind.value} requirement for the requested term",
                actual_type=f"missing pending {kind.value} review site",
            )
        matched_terms = _matching_interpretation_sites(state, affected_node_id, kind, user_term)
        if not matched_terms:
            raise ToolArgumentError(
                code="semantic_rule",
                argument="affected_node_id",
                expected=f"source to contain a pending {kind.value} requirement for the requested term",
                actual_type=f"missing pending {kind.value} review site",
            )
        # The presence guard above already proved the key is present on
        # the resolved source, and ``state`` is a frozen CompositionState
        # that cannot change in between. Direct subscript: a ``KeyError``
        # here would mean our guard logic broke. The retrieved value's
        # contents remain Tier-3 LLM-authored, so the shape check below
        # stays.
        requirements = source.options[INTERPRETATION_REQUIREMENTS_KEY]
        draft = None
        if isinstance(requirements, (list, tuple)):
            for requirement in requirements:
                if (
                    isinstance(requirement, Mapping)
                    and requirement.get("kind") == kind.value
                    and requirement.get("user_term") == user_term
                    and requirement.get("status") == "pending"
                ):
                    draft_value = requirement.get("draft")
                    draft = draft_value if isinstance(draft_value, str) else None
                    break
        if llm_draft is not None and draft is not None and draft != llm_draft:
            raise ToolArgumentError(
                code="semantic_rule",
                argument="llm_draft",
                expected="the exact source review requirement draft staged in source.options.interpretation_requirements",
                actual_type="invented_source event draft does not match the source review requirement draft",
            )
        return draft if draft is not None else llm_draft

    if kind is InterpretationKind.SOURCE_DATA_CONTRACT:
        source_name = source_name_from_component_id(affected_node_id)
        if source_name is None:
            raise ToolArgumentError(
                code="semantic_rule",
                argument="affected_node_id",
                expected=SOURCE_DATA_CONTRACT_TARGET_EXPECTATION,
                actual_type="node id",
            )
        source = state.sources.get(source_name)
        if source is None:
            raise ToolArgumentError(
                code="semantic_rule",
                argument="affected_node_id",
                expected=SOURCE_DATA_CONTRACT_EXISTING_SOURCE_EXPECTATION,
                actual_type=SOURCE_DATA_CONTRACT_MISSING_SOURCE_ACTUAL_TYPE,
            )
        matched_terms = _matching_interpretation_sites(state, affected_node_id, kind, user_term)
        if not matched_terms:
            raise ToolArgumentError(
                code="semantic_rule",
                argument="affected_node_id",
                expected=SOURCE_DATA_CONTRACT_DEMAND_EXPECTATION,
                actual_type=f"missing pending {kind.value} review site",
            )
        # The draft is SERVER-COMPUTED from the graph's demand backtrace and
        # the source's illustrative sample header — never planner-supplied
        # (the planner may REQUEST the review; the field set is the server's).
        demand = current_source_data_contract_demand(state, source_name)
        computed_draft = build_source_data_contract_draft(demand, sample_header_for_source(source))
        if llm_draft is not None and llm_draft != computed_draft:
            raise ToolArgumentError(
                code="semantic_rule",
                argument="llm_draft",
                expected=SOURCE_DATA_CONTRACT_DRAFT_EXPECTATION,
                actual_type=SOURCE_DATA_CONTRACT_DRAFT_MISMATCH_ACTUAL_TYPE,
            )
        return computed_draft

    if kind is InterpretationKind.PIPELINE_DECISION:
        node = _find_node_or_raise(state, affected_node_id)
        matched_terms = _matching_interpretation_sites(state, affected_node_id, kind, user_term)
        if not matched_terms:
            raise ToolArgumentError(
                code="semantic_rule",
                argument="affected_node_id",
                expected=f"node {affected_node_id!r} to contain a pending {kind.value} requirement for the requested term",
                actual_type=f"missing pending {kind.value} review site",
            )
        requirements = node.options.get(INTERPRETATION_REQUIREMENTS_KEY)
        draft = None
        if isinstance(requirements, (list, tuple)):
            for requirement in requirements:
                if (
                    isinstance(requirement, Mapping)
                    and requirement.get("kind") == kind.value
                    and requirement.get("user_term") == user_term
                    and requirement.get("status") == "pending"
                ):
                    draft_value = requirement.get("draft")
                    draft = draft_value if isinstance(draft_value, str) else None
                    break
        if llm_draft is not None and draft is not None and draft != llm_draft:
            raise ToolArgumentError(
                code="semantic_rule",
                argument="llm_draft",
                expected="the exact node review requirement draft staged in options.interpretation_requirements",
                actual_type="pipeline_decision event draft does not match the node review requirement draft",
            )
        try:
            validate_pipeline_decision_node_semantics(
                node=node,
                all_nodes=state.nodes,
                user_term=user_term,
                draft=draft,
                context="request_interpretation_review",
            )
        except ValueError as exc:
            raise ToolArgumentError(
                code="semantic_rule",
                argument="affected_node_id",
                expected=str(exc),
                actual_type="pipeline_decision node that failed semantic review",
            ) from exc
        return draft if draft is not None else llm_draft

    node = _find_node_or_raise(state, affected_node_id)
    plugin = node.plugin
    if plugin != "llm":
        raise ToolArgumentError(
            code="semantic_rule",
            argument="affected_node_id",
            expected="id of a node whose plugin is 'llm'",
            actual_type=f"node {affected_node_id!r} has plugin={plugin!r}",
        )

    options = node.options
    if kind in (InterpretationKind.LLM_PROMPT_TEMPLATE, InterpretationKind.LLM_MODEL_CHOICE):
        if llm_prompt_review_refusal(options, model_choice=kind is InterpretationKind.LLM_MODEL_CHOICE) is not None:
            # Query names belong in the draft diagnostic, not the tool response.
            if llm_queries_without_prompt(options):
                expectation = LLM_QUERY_PROMPT_EXPECTATION
                actual = "missing value"
            elif options.get("queries") is None:
                expectation = "the current non-empty options.prompt_template"
                actual = "invalid prompt_template state"
            else:
                expectation = LLM_PROMPT_REVIEW_DRAFT_EXPECTATION
                actual = "invalid value"
            raise ToolArgumentError(
                code="semantic_rule",
                argument="affected_node_id",
                expected=expectation,
                actual_type=actual,
            )
    elif kind is InterpretationKind.VAGUE_TERM:
        prompt_template = options.get("prompt_template")
        if not isinstance(prompt_template, str) or not prompt_template:
            raise ToolArgumentError(
                code="semantic_rule",
                argument="affected_node_id",
                expected=f"node {affected_node_id!r} to declare non-empty options.prompt_template",
                actual_type=f"options.prompt_template is {type(prompt_template).__name__}",
            )

    matched_terms = _matching_interpretation_sites(state, affected_node_id, kind, user_term)
    if not matched_terms:
        expected_kind = kind.value
        raise ToolArgumentError(
            code="semantic_rule",
            argument="affected_node_id",
            expected=(f"node {affected_node_id!r} to contain a pending {expected_kind} requirement or placeholder for the requested term"),
            actual_type=f"missing pending {expected_kind} review site",
        )
    # A pending vague_term requirement is only a *resolvable* handoff when the
    # prompt actually carries the substitution wiring the resolver consumes. A
    # requirement staged without a matching ``prompt_template_parts``
    # ``interpretation_ref`` produces a review the
    # operator can approve but never resolve — the resolver raises at
    # ``prompt_template_parts is required`` (a dead-end 422) or, worse, silently
    # drops the accepted value from the prompt. Reject at the Tier-3 boundary so
    # the dead event is never created; the LLM can recover by wiring the node.
    if kind is InterpretationKind.VAGUE_TERM and vague_term_wiring_count(options, user_term=user_term) != 1:
        raise ToolArgumentError(
            code="semantic_rule",
            argument="affected_node_id",
            expected=(
                f"node {affected_node_id!r} to wire the requested interpretation into the prompt — "
                "one matching pending vague_term requirement with at least one matching interpretation_ref "
                "in prompt_template_parts (repeated slots are supported); "
                "without a staged row: exactly one placeholder with no matching pending vague_term requirement"
            ),
            actual_type=("pending vague_term requirement with no resolvable prompt wiring (the operator's resolve would dead-end)"),
        )
    staged_draft: str | None = None
    if kind is InterpretationKind.VAGUE_TERM:
        requirements = options.get(INTERPRETATION_REQUIREMENTS_KEY)
        if isinstance(requirements, (list, tuple)):
            matching = [
                requirement
                for requirement in requirements
                if isinstance(requirement, Mapping)
                and "kind" in requirement
                and requirement["kind"] == InterpretationKind.VAGUE_TERM.value
                and isinstance(requirement.get("user_term"), str)
                and requirement["user_term"].strip() == user_term.strip()
                and requirement.get("status") == "pending"
            ]
            if matching:
                current_draft = matching[0].get("draft")
                if llm_draft is not None and (not isinstance(current_draft, str) or current_draft != llm_draft):
                    raise ToolArgumentError(
                        code="semantic_rule",
                        argument="llm_draft",
                        expected="the exact current vague-term requirement draft",
                        actual_type="stale vague-term draft",
                    )
                staged_draft = current_draft if isinstance(current_draft, str) else None
    if kind is InterpretationKind.LLM_PROMPT_TEMPLATE:
        # The reviewed text is what the model receives — the rendered prompt
        # surface on a multi-query node, ``prompt_template`` otherwise — the
        # same derivation the auto-stager and the event writer use.
        review_draft = prompt_review_draft_from_options(options)
        if llm_draft is not None and llm_draft != review_draft:
            raise ToolArgumentError(
                code="semantic_rule",
                argument="llm_draft",
                expected=LLM_PROMPT_REVIEW_DRAFT_EXPECTATION,
                actual_type="stale prompt-template draft",
            )
        staged_draft = review_draft
    if kind is InterpretationKind.LLM_MODEL_CHOICE:
        current_model = options.get("model")
        if not isinstance(current_model, str) or not current_model:
            raise ToolArgumentError(
                code="semantic_rule",
                argument="affected_node_id",
                expected=f"node {affected_node_id!r} to declare non-empty options.model",
                actual_type=f"options.model is {type(current_model).__name__}",
            )
        if llm_draft is not None and llm_draft != current_model:
            raise ToolArgumentError(
                code="semantic_rule",
                argument="llm_draft",
                expected=f"current options.model for node {affected_node_id!r}",
                actual_type="stale model-choice draft",
            )
        staged_draft = current_model
    return staged_draft if staged_draft is not None else llm_draft


def _assert_affected_llm_node(
    state: CompositionState,
    affected_node_id: str,
    user_term: str,
) -> None:
    """Compatibility wrapper for older tests/importers of the vague-term-only helper."""
    _assert_affected_component(state, affected_node_id, InterpretationKind.VAGUE_TERM, user_term)


@trust_boundary(
    tier=3,
    source="CompositionState.nodes whose options carry web/LLM-authored values (prompt_template admitted un-typed from persisted session payloads)",
    source_param="nodes",
    suppresses=("R5",),
    invariant=(
        "raises ToolArgumentError (argument='nodes[].options.prompt_template', expected='a string') on a "
        "present non-string prompt_template; never coerces or skips the malformed node"
    ),
    test_ref="tests/unit/web/composer/test_request_interpretation_review_tool.py::test_typed_detector_raises_for_non_string_prompt_template",
    test_fingerprint="7e2a188e6441151da86c4da34971d2b1d764265ddf8f8d005a1709cb39b19ae1",
)
def _detect_unresolved_interpretation_placeholders_typed(
    nodes: Sequence[NodeSpec],
) -> list[tuple[str, str]]:
    """Return (node_id, term) tuples for every unresolved interpretation site.

    F-17 runtime detector operating directly on ``CompositionState.nodes``
    (a ``Sequence[NodeSpec]``). It accepts both structured pending
    interpretation requirements and legacy ``{{interpretation:…}}``
    placeholders during the migration window.

    Each unresolved site produces exactly one tuple per
    ``(node_id, term)`` pair, deduplicated within a node by insertion
    order so a repeated placeholder or requirement in one node does not
    inflate telemetry / error surface area.  Cross-node duplicates ARE
    preserved (the same ``term`` on two different nodes is two distinct
    unresolved sites).

    The return type is a ``list`` (not a ``tuple``) to match the
    dict-shaped sibling and the spec at
    ``docs/composer/ux-redesign-2026-05/18a-phase-5b-backend.md`` §F-17
    (``list[str]`` of terms, lifted to ``list[tuple[str, str]]`` here
    because the typed call site needs the ``node_id`` for both the
    telemetry attribute and the user-actionable error message).
    """
    for node in nodes:
        if node.plugin != "llm":
            continue
        if "prompt_template" not in node.options:
            continue
        prompt_template = node.options["prompt_template"]
        if not isinstance(prompt_template, str):
            raise ToolArgumentError(
                code="semantic_rule",
                argument="nodes[].options.prompt_template",
                expected="a string",
                actual_type=type(prompt_template).__name__,
            )
    return list(transform_vague_term_site_tuples(tuple(nodes)))


RATE_CAP_PER_TERM_CODE: Final[str] = ToolArgumentErrorCategory.RATE_CAP_PER_TERM.value

RATE_CAP_PER_SESSION_DAY_CODE: Final[str] = ToolArgumentErrorCategory.RATE_CAP_PER_SESSION_DAY.value

# Dispatch discriminant for the dedup-on-resolved branch. Mirrors the
# RATE_CAP_* code constants: the compose loop and downstream telemetry
# read ``ToolArgumentError.code`` to distinguish branches without grepping
# the message string. Set when the LLM tries to re-stage a logical review
# (same kind + user_term + affected_node_id) that the user has already
# resolved in this composition branch.
DUPLICATE_RESOLVED_INTERPRETATION_CODE: Final[str] = ToolArgumentErrorCategory.DUPLICATE_RESOLVED_INTERPRETATION.value

RATE_CAP_CODE_TO_TELEMETRY_CAP_TYPE: Final[Mapping[str, str]] = MappingProxyType(
    {
        RATE_CAP_PER_TERM_CODE: "per_term",
        RATE_CAP_PER_SESSION_DAY_CODE: "per_session_day",
    }
)


def _utc_day_start(now: datetime) -> datetime:
    """Return the UTC-midnight start of the calendar day containing ``now``.

    F-30 fixed-window helper. The rate-limit window is the *calendar day in
    UTC*, not a sliding 24-hour window — simpler for operators to reason
    about and produces predictable reset behaviour ("the counter resets at
    UTC midnight"). The caller compares ``event.created_at >= utc_day_start(now)``.
    """
    aware_now = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    aware_now_utc = aware_now.astimezone(UTC)
    return aware_now_utc.replace(hour=0, minute=0, second=0, microsecond=0)


@dataclass(frozen=True, slots=True)
class InterpretationRateCapHit:
    """Which interpretation rate cap refuses the next ``vague_term`` review request.

    ``code`` is ``RATE_CAP_PER_TERM_CODE`` or ``RATE_CAP_PER_SESSION_DAY_CODE``;
    ``request_number`` is the 1-based number the refused request would have
    had under that cap.
    """

    code: str
    request_number: int


async def rate_capped_reviews(
    list_events_fn: Callable[..., Awaitable[list[InterpretationEventRecord]]],
    session_id: UUID,
    *,
    composition_state_id: UUID,
    now: datetime,
) -> list[InterpretationEventRecord]:
    """Read the reviews the two caps can count: ``vague_term`` ones of this state, or of today."""
    return await list_events_fn(
        session_id,
        status="all",
        composition_state_id=composition_state_id,
        kind=InterpretationKind.VAGUE_TERM,
        or_created_since=_utc_day_start(now),
    )


def interpretation_rate_cap_hit(
    events: Sequence[InterpretationEventRecord],
    *,
    user_term: str,
    composition_state_id: UUID,
    per_term_cap: int,
    per_session_day_cap: int,
    now: datetime,
) -> InterpretationRateCapHit | None:
    """Return the rate cap a ``vague_term`` review request for ``user_term`` would hit now.

    The single counting rule for both caps (F-30/F-31), shared by the tool
    handler's refusal (:func:`_check_interpretation_rate_limits`) and the
    compose loop's repair gate, which must not ask the planner to request a
    review this rule refuses. ``events`` is what :func:`rate_capped_reviews`
    read. Per-term is checked first, then per-session-day.
    """
    # Count only what the caps govern (elspeth-558fa5a321): LLM surfacing
    # invocations of the capped kind. The handler only calls this check for
    # ``vague_term``, so rows of every other kind are uncapped obligations
    # and must not drain the budgets. Backend-surfaced rows (the
    # ``backend_auto_surface:`` provenance sentinel) are server obligations
    # even when their kind is vague_term — measured on battery-r2 g08, a
    # third of the consumed per-term budget had been spent by the server
    # against an allowance documented as throttling the composer LLM.
    capped_events = [
        event
        for event in events
        if event.kind is InterpretationKind.VAGUE_TERM and not (event.tool_call_id or "").startswith(BACKEND_AUTO_SURFACE_TOOL_CALL_PREFIX)
    ]
    # Per-term cap — count rows for this composition branch with matching user_term.
    per_term_count = sum(
        1
        for event in capped_events
        if event.composition_state_id == composition_state_id and event.user_term is not None and event.user_term == user_term
    )
    if per_term_count >= per_term_cap:
        return InterpretationRateCapHit(code=RATE_CAP_PER_TERM_CODE, request_number=per_term_count + 1)
    # Per-session-day cap — UTC-midnight fixed window. Only rows with
    # populated ``user_term`` (i.e. not opt-out skeletons) count toward the
    # invocation budget; opt-out is a different action with its own row.
    day_start = _utc_day_start(now)
    per_day_count = sum(1 for event in capped_events if event.user_term is not None and event.created_at >= day_start)
    if per_day_count >= per_session_day_cap:
        return InterpretationRateCapHit(code=RATE_CAP_PER_SESSION_DAY_CODE, request_number=per_day_count + 1)
    return None


async def _check_duplicate_interpretation(
    *,
    session_id: UUID,
    composition_state_id: UUID,
    kind: InterpretationKind,
    user_term: str,
    affected_node_id: str,
    state: CompositionState,
    list_events_fn: Callable[..., Awaitable[list[InterpretationEventRecord]]],
) -> ToolResult | None:
    """Dedup a re-stage of an existing logical interpretation review.

    The dedup key is the tuple ``(kind, user_term, affected_node_id)``
    within the active composition branch. The composer skill prompt tells
    the LLM to "carry pending interpretation requirements forward
    unchanged"; this is the staging-side defence against the LLM emitting
    ``request_interpretation_review`` twice for the same logical review
    within one tool-loop turn (observed in session
    2766a814-2112-4a5c-b1f0-62f85169281a — see fix history).

    ``AUTO_INTERPRETED_OPT_OUT`` and ``AUTO_INTERPRETED_NO_SURFACES`` rows
    are excluded from the lookup because they are suppression / cap-hit
    audit records, not reviews — each such attempt is its own audit fact
    and must not be deduplicated against. The DB-side filter
    ``sources=[USER_APPROVED]`` excludes both.

    Three outcomes:

    - **No prior match** → returns ``None``; caller continues to the
      rate-limit gate and normal pending-row creation.
    - **Prior match still ``pending``** → returns a SUCCESS ``ToolResult``
      whose ``data`` payload reuses the existing event id and signals an
      idempotent re-stage via ``_kind='interpretation_review_pending_idempotent'``.
      No new DB row is written.
    - **Prior match already resolved** (any choice in
      ``{accepted_as_drafted, accepted_with_amendment, dismissed, …}``)
      → raises :class:`ToolArgumentError` with
      ``code=DUPLICATE_RESOLVED_INTERPRETATION_CODE``. This is a contract
      violation by the LLM and the compose loop's ARG_ERROR routing
      surfaces the error back to it for a retry that drops the duplicate.

    Async because ``list_events_fn`` (the injected
    ``list_interpretation_events`` service method) is async — it reads
    the session DB.
    """
    # Filter at the DB by interpretation_source — opt-out rows are
    # excluded so repeated opt-out audit events keep flowing through
    # unimpeded. ``status='all'`` returns both pending and resolved rows;
    # we need both branches.
    prior_events = await list_events_fn(
        session_id,
        status="all",
        composition_state_id=composition_state_id,
        sources=[InterpretationSource.USER_APPROVED],
    )
    matches = [
        event
        for event in prior_events
        if event.kind is kind and event.user_term == user_term and event.affected_node_id == affected_node_id
    ]
    if not matches:
        return None
    # ``list_interpretation_events`` orders by ``(created_at, id)`` —
    # the earliest match is the original event whose id the idempotent
    # response must echo so the frontend correlates with the existing card.
    original = matches[0]
    if original.choice is InterpretationChoice.PENDING:
        return ToolResult(
            success=True,
            updated_state=state,  # no state change — original review is still pending
            validation=state.validate(),
            affected_nodes=(affected_node_id,),
            data={
                "_kind": "interpretation_review_pending_idempotent",
                "event_id": str(original.id),
                "kind": kind.value,
                "interpretation_source": original.interpretation_source.value,
                "message": "Interpretation review is already pending; reusing the existing event.",
            },
        )
    # Resolved — re-staging an already-decided review is forbidden.
    raise ToolArgumentError(
        argument="user_term",
        expected=(
            "a fresh interpretation review (this kind+user_term+affected_node_id "
            "tuple has already been resolved in this composition branch — carry "
            "the resolved value forward, do not re-stage)"
        ),
        actual_type="re-staging an already-resolved interpretation review",
        code=DUPLICATE_RESOLVED_INTERPRETATION_CODE,
    )


async def _check_interpretation_rate_limits(
    *,
    session_id: UUID,
    user_term: str,
    composition_state_id: UUID,
    list_events_fn: Callable[..., Awaitable[list[InterpretationEventRecord]]],
    per_term_cap: int,
    per_session_day_cap: int,
    now: datetime,
) -> None:
    """Enforce the two per-session interpretation-review rate limits (F-30/F-31).

    Scope (elspeth-558fa5a321): the caller only invokes this for
    ``vague_term`` — the one kind where the term is the user's own phrase and
    the bake-into-the-prompt fallback exists — and the counters below measure
    the same population: LLM-authored ``vague_term`` rows (backend-surfaced
    rows carry the ``BACKEND_AUTO_SURFACE_TOOL_CALL_PREFIX`` sentinel and are
    server obligations, not LLM churn).

    Two structural limits apply, in order:

    1. **Per-term cap (default 3):** the same ``(session_id, user_term)`` pair,
       scoped to the active ``composition_state_id`` branch, may be surfaced
       at most ``per_term_cap`` times before the LLM must fall back to
       AUTO_INTERPRETED_NO_SURFACES. Counted against rows that are NOT
       AUTO_INTERPRETED_OPT_OUT shape (those have NULL ``user_term``) and
       whose ``composition_state_id`` matches.

    2. **Per-session-day cap (default 10):** the session may make at most
       ``per_session_day_cap`` ``request_interpretation_review`` invocations
       per UTC calendar day. The window starts at UTC midnight (NOT a
       sliding 24-hour window) so the reset behaviour is predictable.

    On cap exceeded: raises :class:`ToolArgumentError`. The compose loop
    catches this and is expected (per the composer skill) to fall back to
    a non-LLM interpretation with ``interpretation_source =
    'auto_interpreted_no_surfaces'``.

    Async because ``list_events_fn`` (the injected
    ``list_interpretation_events`` service method) is async — it reads the
    session DB. A sync helper would force a blocking ``asyncio.run(...)``
    inside an already-async caller, which deadlocks.

    The cap values are injected as kwargs (not read from settings inside
    the helper) so this function is testable without a live settings
    object. Production callers thread ``WebSettings.composer_interpretation_*``
    in.
    """
    cap_hit = interpretation_rate_cap_hit(
        await rate_capped_reviews(list_events_fn, session_id, composition_state_id=composition_state_id, now=now),
        user_term=user_term,
        composition_state_id=composition_state_id,
        per_term_cap=per_term_cap,
        per_session_day_cap=per_session_day_cap,
        now=now,
    )
    if cap_hit is None:
        return
    if cap_hit.code == RATE_CAP_PER_TERM_CODE:
        raise ToolArgumentError(
            argument="user_term",
            expected=INTERPRETATION_RATE_CAP_PER_TERM_EXPECTATION,
            actual_type=(
                f"per-term cap would be exceeded on request {cap_hit.request_number}; use a direct interpretation "
                "in the prompt template instead"
            ),
            # Compose-loop discriminant (F-6): the rate-cap branch is the
            # trigger for the
            # AUTO_INTERPRETED_NO_SURFACES writer + F-15 telemetry. The
            # ``code`` field lets the loop distinguish this exception from a
            # generic ARG_ERROR without grepping the message string.
            code=RATE_CAP_PER_TERM_CODE,
        )
    raise ToolArgumentError(
        argument="user_term",
        expected=INTERPRETATION_RATE_CAP_PER_SESSION_DAY_EXPECTATION,
        actual_type=(
            f"session would record {cap_hit.request_number} requests today — the compose loop should "
            f"fall back to auto-interpretation (AUTO_INTERPRETED_NO_SURFACES)"
        ),
        # See per-term cap above for the ``code`` field rationale.
        code=RATE_CAP_PER_SESSION_DAY_CODE,
    )


class InterpretationReviewCall(TypedDict):
    """The keyword arguments that the dispatcher passes to :func:`_handle_request_interpretation_review`."""

    arguments: ReceivedToolArguments
    state: CompositionState
    session_id: UUID
    composition_state_id: UUID
    tool_call_id: str
    now: datetime
    per_term_cap: int
    per_session_day_cap: int
    model_identifier: str
    model_version: str
    provider: str
    composer_skill_hash: str
    create_pending_interpretation_event: Callable[..., Awaitable[PendingInterpretationCreationResult]]
    list_interpretation_events: Callable[..., Awaitable[list[InterpretationEventRecord]]]


async def _handle_request_interpretation_review(
    arguments: ReceivedToolArguments,
    state: CompositionState,
    *,
    session_id: UUID,
    composition_state_id: UUID,
    tool_call_id: str,
    now: datetime,
    per_term_cap: int,
    per_session_day_cap: int,
    model_identifier: str,
    model_version: str,
    provider: str,
    composer_skill_hash: str,
    create_pending_interpretation_event: Callable[..., Awaitable[PendingInterpretationCreationResult]],
    list_interpretation_events: Callable[..., Awaitable[list[InterpretationEventRecord]]],
    admission: AdmissionCapture | None = None,
    on_written: Callable[[PendingInterpretationCreationResult], None] | None = None,
) -> ToolResult:
    """Stage a pending interpretation event for user review.

    Returns a SUCCESS :class:`ToolResult` whose ``data`` payload signals
    the frontend to surface the review affordance. Does NOT advance
    composition state version — state mutation happens at /resolve time
    when the user accepts or amends the draft.

    Async because it awaits the injected service methods. Registered in
    :data:`_SESSION_AWARE_TOOL_HANDLERS` (NOT the synchronous
    :data:`_MUTATION_TOOLS` registry — see the dual-registry invariant
    documented at the registry block above).
    """
    parsed = _validate_mutation_arguments(
        _RequestInterpretationReviewArgumentsModel,
        arguments.to_wire(),
        "request_interpretation_review arguments",
    )
    if admission is not None:
        admit_intercepted(admission, parsed)
    # F-34 credential prefilter: Tier-3 boundary check before any DB write.
    # ``reject_credential_material`` raises ``ValueError``; we wrap
    # as ToolArgumentError so the compose loop's ARG_ERROR routing catches
    # it (a bare ValueError would land in the plugin-crash catch-all and
    # mis-classify the failure as a Tier-1 plugin bug).
    try:
        reject_credential_material(parsed.user_term)
    except ValueError as exc:
        raise ToolArgumentError(
            code="semantic_rule",
            argument="user_term",
            expected="content that does not match a known credential shape",
            actual_type="credential-shaped content rejected at the tool boundary",
        ) from exc
    # F-2 prompt-injection + credential gate on a caller-provided draft,
    # before any state inspection (kept ahead of the component check so a
    # bad submitted draft reports as a content error, not a site error).
    if parsed.llm_draft is not None:
        _validate_review_draft_content(parsed.kind, parsed.llm_draft)
    if parsed.kind is InterpretationKind.PIPELINE_DECISION and not is_registered_decision_term(parsed.user_term):
        raise ToolArgumentError(
            code="semantic_rule",
            argument="user_term",
            expected=PIPELINE_DECISION_NAME_EXPECTATION,
            actual_type="invalid value",
        )
    # Tier-3 boundary check on the LLM-supplied component/kind pair. Missing
    # component, wrong component kind, and absent review metadata all raise
    # ARG_ERROR so the LLM can retry after fixing composition state. This must
    # happen before rate limiting so cap-exceeded audit rows are emitted only
    # for valid pending review sites. Returns the effective draft: the staged
    # requirement draft where the site carries one (server-owned source of
    # truth), else the caller-provided ``llm_draft`` (elspeth-9d59c33480 —
    # the LLM must never need to re-emit staged draft bytes through
    # tool-call JSON, where escape-sequence round-trips made byte-identical
    # re-emission deterministically fail).
    resolved_draft = _assert_affected_component(
        open_unfit_reviews(state), parsed.affected_node_id, parsed.kind, parsed.user_term, parsed.llm_draft
    )
    if resolved_draft is None:
        raise ToolArgumentError(
            code="semantic_rule",
            argument="llm_draft",
            expected=(
                "a review draft: this site has no staged requirement draft to resolve, so llm_draft is required — "
                "either stage a structured interpretation_requirements entry with a draft or provide llm_draft"
            ),
            actual_type="omitted llm_draft with no staged requirement draft",
        )
    # A staged-resolved draft passes the same content gate as a submitted
    # one — the origin must not weaken the persisted-event invariant.
    if parsed.llm_draft is None:
        _validate_review_draft_content(parsed.kind, resolved_draft)
    # Dedup gate. Runs BEFORE the rate-limit check on purpose: a duplicate
    # re-stage is zero logical progress and must not consume the per-term
    # budget, which is reserved for legitimate user-resolved churn (accept,
    # then LLM re-surfaces a refined draft, etc.). Scoped to the active
    # composition branch (same ``composition_state_id``) so an edit that
    # changes the pipeline can legitimately re-surface a review.
    # ``AUTO_INTERPRETED_OPT_OUT`` rows are excluded — those are suppression
    # audit records, not reviews; each opt-out attempt is its own audit fact.
    idempotent_result = await _check_duplicate_interpretation(
        session_id=session_id,
        composition_state_id=composition_state_id,
        kind=parsed.kind,
        user_term=parsed.user_term,
        affected_node_id=parsed.affected_node_id,
        state=state,
        list_events_fn=list_interpretation_events,
    )
    if idempotent_result is not None:
        return idempotent_result
    # Rate-limit gate. Cap-exceeded raises ToolArgumentError; the compose
    # loop is expected to react by writing an AUTO_INTERPRETED_NO_SURFACES
    # event (handled in service.py — see ``record_auto_interpreted_no_surfaces_event``).
    #
    # The caps apply ONLY to ``vague_term`` (elspeth-558fa5a321). A cap is
    # coherent exactly where (1) the user authored the term — it is their
    # own ambiguous phrase, so repeated cards are perceptible nagging — and
    # (2) the documented fallback exists — the LLM can bake a direct
    # interpretation into the prompt and drop the requirement. Only
    # vague_term has both. Every other kind is a server-shaped obligation
    # (registry-constant or auto-staged user_terms, validation-blocking
    # requirements the LLM cannot remove): a cap hit there writes a
    # terminal AUTO_INTERPRETED_NO_SURFACES event while the requirement
    # stays pending, wedging the session permanently — validation fails
    # forever and the review API has nothing to resolve (battery-r2 g08).
    # Churn on the uncapped kinds is bounded by the per-site dedup gate
    # above and by the graph itself — that argument is load-bearing now that
    # the caps no longer carry it, so it is recorded with its failure
    # conditions in ADR-037 (docs/architecture/adr/
    # 037-interpretation-caps-govern-llm-churn-only.md). Re-derive it before
    # adding an InterpretationKind member or changing the dedup key.
    if parsed.kind is InterpretationKind.VAGUE_TERM:
        await _check_interpretation_rate_limits(
            session_id=session_id,
            user_term=parsed.user_term,
            composition_state_id=composition_state_id,
            list_events_fn=list_interpretation_events,
            per_term_cap=per_term_cap,
            per_session_day_cap=per_session_day_cap,
            now=now,
        )
    # Persist the pending row. The service method re-validates affected_node_id
    # under the session write lock (defence in depth — the compose-state could
    # in principle race with another writer; the service is the authoritative
    # consistency gate).
    try:
        written = await create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=composition_state_id,
            affected_node_id=parsed.affected_node_id,
            tool_call_id=tool_call_id,
            user_term=parsed.user_term,
            kind=parsed.kind,
            llm_draft=resolved_draft,
            model_identifier=model_identifier,
            model_version=model_version,
            provider=provider,
            composer_skill_hash=composer_skill_hash,
        )
    except InterpretationResolveError as exc:
        # The compose snapshot passed the Tier-3 component check above, but
        # the service re-checks the persisted head under the session write
        # lock.  Any typed resolve conflict there — placeholder consumed,
        # draft no longer matching, site removed — is an expected
        # stale-argument race: tell the model to rebuild from the latest
        # state instead of letting the typed service conflict fall into
        # the dispatcher's plugin-crash path (elspeth-9c01c943a5).
        raise ToolArgumentError(
            code="semantic_rule",
            argument="composition_state_id",
            expected="the current composition state with matching reviewed content; reload the latest state and retry",
            actual_type="stale composition state or reviewed content",
        ) from exc
    if on_written is not None:
        on_written(written)
    event = written.event
    if event.interpretation_source is InterpretationSource.AUTO_INTERPRETED_OPT_OUT:
        # The dispatcher takes over the decided draft; it holds the session head.
        return ToolResult(
            success=True,
            updated_state=state,
            validation=state.validate(),
            affected_nodes=(),
            data={
                "_kind": "interpretation_review_suppressed_by_opt_out",
                "event_id": str(event.id),
                "kind": parsed.kind.value,
                "interpretation_source": event.interpretation_source.value,
                "interpretation_review_disabled": True,
                "message": "Interpretation review suppressed because this session has opted out.",
            },
        )
    return ToolResult(
        success=True,
        updated_state=state,  # no state change yet — /resolve advances version
        validation=state.validate(),
        affected_nodes=(parsed.affected_node_id,),
        data={
            "_kind": "interpretation_review_pending",
            "event_id": str(event.id),
            "kind": parsed.kind.value,
            "interpretation_source": event.interpretation_source.value,
            "message": (
                "Interpretation review staged for user review. Waiting for user acceptance/amendment before the pipeline can finalise."
            ),
        },
    )


SessionAwareToolHandler = Callable[..., Awaitable[ToolResult]]


_SESSION_AWARE_TOOL_HANDLERS: dict[str, SessionAwareToolHandler] = {
    "request_interpretation_review": _handle_request_interpretation_review,
}

# The ``is_session_aware_tool`` predicate lives in
# ``elspeth.web.composer.tools.discovery`` alongside the other classification
# predicates so the tool-name vocabulary has one source of truth. Import it
# from there.


TOOLS_IN_MODULE: tuple[ToolDeclaration, ...] = (
    _GET_PIPELINE_STATE_DECLARATION,
    _SET_PIPELINE_DECLARATION,
)
"""Every tool declared in this module, in stable order.

``_dispatch.py`` aggregates this tuple alongside every other plane's
TOOLS_IN_MODULE to build the registered-tool universe.

Note: ``request_interpretation_review`` (the session-aware async handler) is
dispatched outside ``execute_tool`` and is intentionally NOT migrated to the
ToolDeclaration model in Step 3 — its per-call kwarg surface differs from
the synchronous ``ToolContext`` (9 extra kwargs: session_id,
composition_state_id, tool_call_id, now, per_term_cap, per_session_day_cap,
model_identifier, model_version, provider, composer_skill_hash, plus two
``Awaitable`` callbacks). The migration is captured in archived issue
elspeth-f5da936747 (P3, parent elspeth-6c9972ccbf); option-A requires
widening the ``ToolHandler`` alias to a sync-or-async union and adding an
escape hatch on ``ToolDeclaration`` for the extra kwargs. The inline schema
for this tool remains in ``_dispatch.py:get_tool_definitions()`` until that
work lands."""
