"""Structured interpretation-review state for composer-authored LLM prompts.

Layer: L3 web application.

The runtime LLM plugin owns ``prompt_template`` as real Jinja prompt text.
Human-review workflow state is represented here as structured authoring
metadata on the web composition node and stripped before engine configuration.
An inline ``{{interpretation:<term>}}`` token is an incomplete current draft;
it is detected, reviewed and removed before engine configuration.
"""

from __future__ import annotations

import heapq
import json
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from difflib import get_close_matches
from hashlib import sha256
from types import MappingProxyType
from typing import Any, ClassVar, Final, Literal, NamedTuple, NotRequired, TypedDict, final

from jinja2 import TemplateSyntaxError
from pydantic import JsonValue, ValidationError

from elspeth.contracts.blobs_inline import is_widened_blob_ref
from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.composer_state import StandingDecisionTerm
from elspeth.contracts.enums import CreationModality
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.field_spelling import header_spelling_canonical
from elspeth.contracts.freeze import deep_thaw, freeze_fields
from elspeth.contracts.hashing import is_lower_sha256_hex, stable_hash
from elspeth.contracts.open_mappings import PluginOptions
from elspeth.contracts.plugin_capabilities import ControlMode, ControlRole, PluginCapability
from elspeth.contracts.trust_boundary import observation_boundary, trust_boundary
from elspeth.core.config import ElspethSettings
from elspeth.core.prompt_artifact import approved_prompt_artifact_hash
from elspeth.core.templates import TemplateSourceRefusedError, extract_jinja2_field_usage, template_uses_whole_row
from elspeth.plugins.infrastructure.manager import untrusted_content_transform_names
from elspeth.plugins.transforms.llm import LLM_GUARANTEED_SUFFIXES
from elspeth.plugins.transforms.llm.base import multi_query_source_row_columns
from elspeth.plugins.transforms.llm.image_inputs import ImageInputConfig
from elspeth.plugins.transforms.llm.multi_query import OutputFieldConfig
from elspeth.web.composer.csv_source_sample import source_read_settings
from elspeth.web.composer.source_demand import (
    SOURCE_DATA_CONTRACT_USER_TERM,
    SOURCE_DEMAND_LIMIT_MESSAGE,
    SourceDemandAnalysisLimitError,
    backtraced_source_demand,
    parse_source_data_contract_accepted_fields,
    source_data_contract_artifact_hash,
    source_data_contract_fields_for_demand_recompute,
    stamp_source_options_with_guarantees,
)

# ``SOURCE_AUTHORING_KEY`` is re-exported in the explicit ``X as X`` form on
# purpose. Six composer modules (service, pipeline_proposal,
# reviewed_source_authority, tools/_common, tools/sources, tools/sessions)
# source this key from the interpretation-state facade rather than from
# composer.state; this module declares no ``__all__``, so under mypy's
# no_implicit_reexport the plain import form makes every one of those imports
# an attr-defined error (introduced by 3dc67fb1d).
from elspeth.web.composer.state import (
    SOURCE_AUTHORING_KEY as SOURCE_AUTHORING_KEY,
)
from elspeth.web.composer.state import (
    STANDING_DECISION_TERMS,
    CompositionState,
    NodeSpec,
    PipelineMetadata,
    SourceSpec,
    ValidationEntry,
    ValidationSummary,
    _coalesce_branch_names,
    _well_formed_query_entries,
    llm_common_prompt_supplied,
    llm_queries_without_prompt,
)
from elspeth.web.plugin_policy.coverage import (
    InputControlGap,
    _connection_name,
    declared_control_scan_scopes,
    llm_sends_images,
    node_has_blocking_control,
    node_has_capability,
    producers_into,
    prompt_shield_input_gap,
    sources_into,
    transform_plugin_has_capability,
)
from elspeth.web.plugin_policy.coverage import (
    OutputStreamGraph as _OutputStreamGraph,
)
from elspeth.web.plugin_policy.coverage import (
    build_output_stream_graph as _output_stream_graph,
)
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot, PluginId
from elspeth.web.validation import INTERPRETATION_PLACEHOLDER_RE

INTERPRETATION_REQUIREMENTS_KEY: Final = "interpretation_requirements"
DISPLAY_TITLE_MAX_LENGTH: Final[int] = 200
PROMPT_TEMPLATE_PARTS_KEY = "prompt_template_parts"
SOURCE_COMPONENT_ID = "source"
INTERPRETATION_REVIEW_PENDING_CODE = "interpretation_review_pending"
INTERPRETATION_REVIEW_DRIFT_CODE = "interpretation_review_drift"
SOURCE_DATA_CONTRACT_ANALYSIS_LIMIT_CODE = "source_data_contract_analysis_limit_exceeded"
PENDING_INTERPRETATION_AUTHORING_TEXT = "pending interpretation"
RAW_HTML_CLEANUP_USER_TERM: Final[str] = "drop_raw_html_fields"
# The CLOSED set of reviewable pipeline-decision terms. Every member must have
# a projection helper in ``pipeline_decision_artifact_hash`` — that registry
# raises on unknown terms at resolve time, so membership here is what makes an
# authored pipeline_decision requirement resolvable at all.
REGISTERED_PIPELINE_DECISION_USER_TERMS: Final[frozenset[str]] = frozenset(
    {
        "drop_raw_html_fields",
        "web_scrape_http_identity",
        "prompt_injection_shield_recommendation",
        "gate_condition_authored",
    }
)
# Sink-neutral example wording for the structured cleanup review decision.
RAW_HTML_CLEANUP_REVIEW_DRAFT: Final[str] = "Drop the scraped raw HTML and fingerprint fields before saving the output."
WEB_SCRAPE_HTTP_IDENTITY_USER_TERM: Final[str] = "web_scrape_http_identity"
PROMPT_SHIELD_USER_TERM: Final[str] = "prompt_injection_shield_recommendation"
# Planner-authored gate semantics (elspeth-c2c35e52ae). The composer prompt
# doctrine tells the planner to escalate a gate threshold, category literal, or
# route direction it CHOSE ITSELF rather than carrying the user's stated value
# verbatim. That instruction was inert until this term existed: an unregistered
# term is rejected at ``validate_pipeline_decision_semantics`` and again at
# ``pipeline_decision_artifact_hash``, so the doctrine routed the planner into a
# card that could never be minted.
#
# Unlike the two plugin-bound terms above, a gate is a NODE TYPE and carries no
# plugin at all (``NodeSpec.plugin`` is None for structural nodes), so this term
# binds on ``node_type == "gate"``.
GATE_CONDITION_AUTHORED_USER_TERM: Final[str] = "gate_condition_authored"

# Decisions that stay owed while their step stands, also when a write leaves
# out the row (see ``_decisions_left_out``). The raw-HTML cleanup is not here:
# its missing row is a review site of its own (``interpretation_sites``).
STANDING_PIPELINE_DECISION_USER_TERMS: Final[frozenset[str]] = frozenset(STANDING_DECISION_TERMS)
# The only decisions a session that asks for no reviews settles without the
# user (see ``prompt_file_review.review_follows_opt_out``). A decision that is
# not named here keeps its card in every session.
OPT_OUT_PIPELINE_DECISION_USER_TERMS: Final[frozenset[str]] = frozenset(
    {
        GATE_CONDITION_AUTHORED_USER_TERM,
        RAW_HTML_CLEANUP_USER_TERM,
    }
)
# The draft of a review row for which the LLM wrote no text.
NO_LLM_TEXT_DRAFT: Final[str] = "(no text from the LLM)"

COMPOSER_AUTHORED_PIPELINE_DECISION_USER_TERMS: Final[frozenset[str]] = REGISTERED_PIPELINE_DECISION_USER_TERMS
SERVER_STAGED_PIPELINE_DECISION_USER_TERMS: Final[frozenset[str]] = frozenset()


def is_registered_decision_term(user_term: str) -> bool:
    """Whether ``user_term`` names a reviewable pipeline decision, character for character.

    Every way a decision review enters or is read back asks this one question:
    the tools, the review request, YAML import, and each reader of a stored
    draft, proposal or review event. No other spelling is taken or corrected.
    """
    return user_term in REGISTERED_PIPELINE_DECISION_USER_TERMS


def is_server_staged_review(kind: object, user_term: object) -> bool:
    """Identify only the exact persisted kind and term owned by the server."""
    return (
        kind == InterpretationKind.PIPELINE_DECISION.value
        and isinstance(user_term, str)
        and user_term in SERVER_STAGED_PIPELINE_DECISION_USER_TERMS
    )


def composer_pipeline_decision_user_term_error(*, user_term: str, context: str) -> str | None:
    """Return bounded repair guidance for a model-authored decision term.

    The rejected value is Tier-3 text and is deliberately not reflected.  A
    closest match is selected only from the closed public vocabulary, so the
    repair remains actionable without leaking or teaching server-only terms.
    """

    if is_registered_decision_term(user_term):
        return None
    allowed = sorted(COMPOSER_AUTHORED_PIPELINE_DECISION_USER_TERMS)
    closest = get_close_matches(user_term.strip(), allowed, n=1, cutoff=0.5)
    closest_guidance = f"; closest registered term: {closest[0]!r}" if closest else ""
    return (
        f"{context}: pipeline_decision user_term is not registered for composer authoring. "
        f"Available registered terms: {allowed}{closest_guidance}. Use one exactly, or remove the "
        "pipeline_decision requirement and record a novel rationale in metadata.description."
    )


PROMPT_SHIELD_WARNING_DRAFT: Final[str] = "the writer could steer the model, but you can go on."
PROMPT_SHIELD_LOCAL_CONTENT_WARNING_DRAFT: Final[str] = (
    "whoever wrote the text, even in an upload, could steer the model, but you can go on."
)


# A pending vague_term requirement with no resolvable prompt wiring stages a
# review the operator can approve but never resolve: the resolver dead-ends
# (or silent-drops) and the execution gate counts the requirement as pending
# forever, blocking Run with no card offered. The review-staging tool rejects
# this shape at its own boundary; ``set_pipeline`` and the other node-authoring
# tools are second doors into the same state and enforce it via
# :func:`composition_review_contract_error` (session 4c42a794, 2026-09-01).
VAGUE_TERM_UNWIRED_PREFIX: Final[str] = "Pending vague_term review is not wired for resolution"
VAGUE_TERM_QUERY_OVERRIDE_PREFIX: Final[str] = "Pending vague_term review is bypassed by a query template"
# The one repair text for ``vague_term_query_override``: the file-binding
# refusal and the explanation catalogue both serve it, so they cannot disagree.
VAGUE_TERM_QUERY_OVERRIDE_REPAIR: Final[str] = (
    "Keep per-query templates off this node: remove any it has (a patch replaces queries whole, so restate every query). "
    "Or move the reviewed term to a node whose queries all use the node-level template. Or have the user approve the "
    "term review cards already raised. Only if a file is meant to be the prompt for every query on the node, bind it as "
    "the node's whole prompt: that replaces the old prompt and its term reviews, and the file then needs the user's "
    "approval on its own card before the pipeline can run."
)


@final
@dataclass(frozen=True, slots=True)
class ReviewContractError:
    """A state-level review-contract refusal, coded by the check that made it."""

    error_code: Literal["interpretation_review_contract_unsatisfied", "vague_term_query_override", "vague_term_unwired"]
    message: str


# Honest-provenance sentinel prefix for interpretation event rows written by a
# BACKEND surfacer (finalization PT auto-surface, kind-general settlement
# surfacer, YAML-import surfacer) rather than an LLM tool call. Consumers use
# it to tell server obligations apart from LLM surfacing invocations — e.g.
# the interpretation rate-cap counters exclude backend-stamped rows because
# the caps throttle LLM churn, never server-staged obligations
# (elspeth-558fa5a321).
BACKEND_AUTO_SURFACE_TOOL_CALL_PREFIX: Final[str] = "backend_auto_surface:"

AUTHORING_METADATA_OPTION_KEYS: frozenset[str] = frozenset(
    {
        INTERPRETATION_REQUIREMENTS_KEY,
        PROMPT_TEMPLATE_PARTS_KEY,
        SOURCE_AUTHORING_KEY,
    }
)

# The requirement fields the per-turn planner context keeps when it reduces a
# canonical row (elspeth-c67fbbbd83): enough to keep resolved/pending review
# state legible without echoing resolver-owned linkage (event ids, accepted
# values, artifact hashes) back to the provider. The echo-tolerant write gates
# match a supplied row against this projection as well as against the full
# stored row. ``draft`` is a source field: the projection names it
# ``historical_draft`` for resolved rows so it cannot compete with the current
# compiled prompt as accepted wording. Pending drafts stay editable.
PLANNER_CONTEXT_INTERPRETATION_REQUIREMENT_FIELDS: Final[tuple[str, ...]] = (
    "id",
    "kind",
    "user_term",
    "draft",
    "status",
    "display_title",
)


class PlannerReview(TypedDict):
    id: str
    kind: str
    user_term: str
    status: Literal["pending", "resolved"]
    draft: NotRequired[str | None]
    historical_draft: NotRequired[str | None]
    display_title: NotRequired[str]


def project_planner_context_interpretation_requirement(requirement: InterpretationRequirement) -> PlannerReview:
    """Project editable or historical wording in the same field order as the planner's echo."""
    # Keep the wording before status on the wire.
    if requirement["status"] == "resolved":
        result: PlannerReview = {
            "id": requirement["id"],
            "kind": requirement["kind"],
            "user_term": requirement["user_term"],
            "historical_draft": requirement["draft"],
            "status": requirement["status"],
        }
    else:
        result = {
            "id": requirement["id"],
            "kind": requirement["kind"],
            "user_term": requirement["user_term"],
            "draft": requirement["draft"],
            "status": requirement["status"],
        }
    if "display_title" in requirement:
        result["display_title"] = requirement["display_title"]
    return result


def source_component_id(source_name: str) -> str:
    """Return the audit-visible component id for one composition source key."""
    return SOURCE_COMPONENT_ID if source_name == SOURCE_COMPONENT_ID else f"{SOURCE_COMPONENT_ID}:{source_name}"


def source_name_from_component_id(component_id: str) -> str | None:
    """Resolve an audit-visible source component id back to its map key."""
    if component_id == SOURCE_COMPONENT_ID:
        return SOURCE_COMPONENT_ID
    prefix = f"{SOURCE_COMPONENT_ID}:"
    if component_id.startswith(prefix):
        source_name = component_id.removeprefix(prefix)
        return source_name or None
    return None


class InterpretationRequirement(TypedDict):
    id: str
    kind: str
    user_term: str
    status: Literal["pending", "resolved"]
    draft: str | None
    event_id: str | None
    accepted_value: str | None
    accepted_artifact_hash: str | None
    resolved_prompt_template_hash: str | None
    settled_by_opt_out: NotRequired[bool]
    display_title: NotRequired[str]


class AuthoredReviewRow(TypedDict):
    """The part of a review row that its author writes; the server fills in the rest."""

    kind: str
    user_term: str
    draft: str | None
    display_title: NotRequired[str]


ResolvedReviewEvidenceField = Literal[
    "accepted_artifact_hash",
    "resolved_prompt_template_hash",
]

_ARTIFACT_BOUND_INTERPRETATION_KINDS: Final[frozenset[InterpretationKind]] = frozenset(
    {
        InterpretationKind.INVENTED_SOURCE,
        InterpretationKind.PIPELINE_DECISION,
        InterpretationKind.SOURCE_DATA_CONTRACT,
    }
)


def resolved_review_evidence_field(kind: InterpretationKind) -> ResolvedReviewEvidenceField:
    """Return the one hash field a resolved review kind must carry."""
    if kind in _ARTIFACT_BOUND_INTERPRETATION_KINDS:
        return "accepted_artifact_hash"
    return "resolved_prompt_template_hash"


def resolved_review_evidence_is_coherent(
    requirement: InterpretationRequirement,
    kind: InterpretationKind,
) -> bool:
    """Whether one resolved row carries the complete evidence for ``kind``."""
    return requirement["status"] == "resolved" and _resolved_evidence_problem(requirement, kind) is None


def _resolved_evidence_problem(requirement: InterpretationRequirement, kind: InterpretationKind) -> str | None:
    """Name the failed check without including the accepted value or either hash."""
    event_id = requirement["event_id"]
    if type(event_id) is not str or not event_id.strip():
        return "has no event_id"
    accepted = requirement["accepted_value"]
    if type(accepted) is not str:
        return "has no accepted_value"
    evidence_field = resolved_review_evidence_field(kind)
    other_evidence_field: ResolvedReviewEvidenceField = (
        "resolved_prompt_template_hash" if evidence_field == "accepted_artifact_hash" else "accepted_artifact_hash"
    )
    evidence = requirement[evidence_field]
    if type(evidence) is not str or not evidence.strip():
        return f"has no {evidence_field}"
    if requirement[other_evidence_field] is not None:
        return f"has unexpected {other_evidence_field}"
    if kind is InterpretationKind.LLM_MODEL_CHOICE:
        if not accepted.strip():
            return "has no accepted model"
        if evidence != model_choice_artifact_hash(accepted):
            return "has a hash that does not match the accepted model"
    return None


class PromptTextPart(TypedDict):
    kind: Literal["text"]
    text: str


class PromptInterpretationRefPart(TypedDict):
    kind: Literal["interpretation_ref"]
    requirement_id: str


class PromptPart(TypedDict):
    kind: str
    text: NotRequired[str]
    requirement_id: NotRequired[str]


class SourceAuthoringMetadata(TypedDict):
    modality: str
    content_hash: str
    review_event_id: str | None
    resolved_kind: str | None


@dataclass(frozen=True, slots=True)
class InterpretationReviewSite:
    component_id: str
    component_type: Literal["source", "transform"]
    user_term: str
    kind: InterpretationKind


@dataclass(frozen=True, slots=True)
class InterpretationReviewPending:
    """Execution/readiness blocker for unresolved interpretation review."""

    sites: Sequence[InterpretationReviewSite]

    def __post_init__(self) -> None:
        freeze_fields(self, "sites")


class UnknownInterpretationRequirementError(ValueError):
    """A prompt reference does not name a requirement in its own options."""

    def __init__(self, requirement_id: str, *, valid_requirement_ids: tuple[str, ...], component_id: str | None = None) -> None:
        self.requirement_id = requirement_id
        self.valid_requirement_ids = valid_requirement_ids
        self.component_id = component_id
        super().__init__(
            f"prompt part references unknown interpretation requirement {requirement_id!r}; "
            f"valid requirement IDs: {list(valid_requirement_ids)!r}"
        )


class InterpretationReviewIntegrityError(ValueError):
    """Resolved review evidence no longer matches the artifact it attested.

    Raised by the strict execution materializer's drift guards. It carries
    the component and review kind so callers can build a structured refusal
    (409 on /execute, a readiness blocker on /validate) without echoing the
    raw integrity message, which may name hash domains. It subclasses
    ``ValueError`` so every existing ``except ValueError`` catcher (the
    reconcile-calling composer tools, the tolerant identity lane) keeps its
    behaviour; handlers that need the distinction must sit above those arms.
    """

    def __init__(
        self,
        message: str,
        *,
        component_id: str,
        component_type: Literal["source", "transform"],
        kind: InterpretationKind,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.component_id = component_id
        self.component_type: Literal["source", "transform"] = component_type
        self.kind = kind
        self.error_code = error_code


class InterpretationReviewCapacityError(ValueError):
    """Review derivation exceeded a fixed resource-safety boundary."""

    def __init__(
        self,
        message: str,
        *,
        component_id: str,
        component_type: Literal["source", "transform"],
        kind: InterpretationKind,
    ) -> None:
        super().__init__(message)
        self.component_id = component_id
        self.component_type = component_type
        self.kind = kind


# Refuse only the affected session when its stored evidence is inconsistent.
INCONSISTENT_SESSION_CODE: Final = "session_conversation_inconsistent"
INCONSISTENT_SESSION_MESSAGE: Final = "This session contains inconsistent records. Start a new session to continue."


class InconsistentSessionDataError(Exception):
    """Inconsistent stored evidence has its own session-level refusal."""

    code: ClassVar[str] = INCONSISTENT_SESSION_CODE
    public_message: ClassVar[str] = INCONSISTENT_SESSION_MESSAGE

    @classmethod
    def http_detail(cls) -> dict[str, str]:
        """The public detail shared by routes and compose operations."""
        return {"code": cls.code, "message": cls.public_message}


class UnregisteredStoredDecisionReviewError(InconsistentSessionDataError):
    """A STORED pipeline-decision review names a user term this release does not register.

    A stored decision term must belong to :data:`REGISTERED_PIPELINE_DECISION_USER_TERMS`.
    Refuse the affected session before resolving, re-hashing, carrying forward
    or retiring a review with an unknown term.

    Only stored data takes this error. A term the planner proposes now is a
    model mistake and keeps its ordinary admission refusal.

    """

    def __init__(self, *, component_id: str | None, user_term: str) -> None:
        super().__init__(
            f"component {component_id!r} holds a stored pipeline_decision review whose user term this release does not register"
        )
        self.component_id = component_id
        self.user_term = user_term


def refuse_unregistered_stored_decision_review(*, kind: InterpretationKind, user_term: str, component_id: str | None) -> None:
    """Refuse one stored review (an event row) whose decision term is not registered."""
    if kind is InterpretationKind.PIPELINE_DECISION and not is_registered_decision_term(user_term):
        raise UnregisteredStoredDecisionReviewError(component_id=component_id, user_term=user_term)


@dataclass(frozen=True, slots=True)
class StoredDecisionReviewRef:
    """One stored ``pipeline_decision`` review: the component holding it and its user term.

    Parsed out of stored component options by the observation boundaries
    below; the registry decision is made on this owned value, never on the
    raw rows.
    """

    component_id: str | None
    user_term: str


def stored_decision_review_refs(component: SourceSpec | NodeSpec, *, component_id: str | None) -> tuple[StoredDecisionReviewRef, ...]:
    """Read decision terms only after admitting all review metadata on the component."""
    options = component.options
    try:
        if isinstance(component, SourceSpec):
            _source_authoring_metadata(options)
        rows = _requirements(options)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Malformed stored interpretation review") from exc
    return tuple(
        StoredDecisionReviewRef(component_id=component_id, user_term=row["user_term"])
        for row in rows or ()
        if row["kind"] == InterpretationKind.PIPELINE_DECISION.value
    )


def refuse_unregistered_stored_decision_review_refs(refs: Sequence[StoredDecisionReviewRef]) -> None:
    """Refuse the first stored decision review whose term the registry does not hold."""
    for ref in refs:
        if not is_registered_decision_term(ref.user_term):
            raise UnregisteredStoredDecisionReviewError(component_id=ref.component_id, user_term=ref.user_term)


def refuse_unregistered_stored_decision_reviews(state: CompositionState) -> None:
    """Refuse a stored state that holds a pipeline_decision review with an unregistered term.

    Pending and resolved rows alike: neither can be resolved, re-hashed or
    carried forward by this release. Call it where a STORED state is loaded or
    read as the previous state, never on a state built from a planner proposal.
    """
    for source_name, source in state.sources.items():
        refuse_unregistered_stored_decision_review_refs(stored_decision_review_refs(source, component_id=source_component_id(source_name)))
    for node in state.nodes:
        refuse_unregistered_stored_decision_review_refs(stored_decision_review_refs(node, component_id=node.id))


class _ProposalReviewOptions(TypedDict, total=False):
    interpretation_requirements: list[AuthoredReviewRow | PlannerReview | InterpretationRequirement]


class _ProposalReviewComponent(TypedDict, total=False):
    options: _ProposalReviewOptions


class _ProposalReviewNode(_ProposalReviewComponent):
    id: str


class ProposalReviews(TypedDict, total=False):
    """Only the parts of a stored set_pipeline argument that can name a decision."""

    source: _ProposalReviewComponent | None
    sources: dict[str, _ProposalReviewComponent] | None
    nodes: list[_ProposalReviewNode]


def _proposal_decisions(component: _ProposalReviewComponent, *, component_id: str) -> tuple[StoredDecisionReviewRef, ...]:
    """Proposal authority can contain compact authored rows, planner echoes or saved rows."""
    if "options" not in component:
        return ()
    options = component["options"]
    if not isinstance(options, Mapping):
        raise ValueError("Invalid stored component options")
    if INTERPRETATION_REQUIREMENTS_KEY not in options:
        return ()
    rows = options[INTERPRETATION_REQUIREMENTS_KEY]
    if not isinstance(rows, (list, tuple)):
        raise ValueError("Invalid stored interpretation requirements")
    refs: list[StoredDecisionReviewRef] = []
    for row in rows:
        if not isinstance(row, Mapping) or "kind" not in row or "user_term" not in row:
            raise ValueError("Invalid stored interpretation requirement")
        kind = row["kind"]
        term = row["user_term"]
        if not isinstance(kind, str) or not isinstance(term, str) or not term.strip():
            raise ValueError("Invalid stored interpretation requirement")
        if InterpretationKind(kind) is InterpretationKind.PIPELINE_DECISION:
            refs.append(StoredDecisionReviewRef(component_id=component_id, user_term=term))
    return tuple(refs)


def refuse_unregistered_stored_decision_pipeline(pipeline: ProposalReviews) -> None:
    """Admit the parts of a stored set_pipeline argument that can name a decision, before the candidate builder reads it."""
    try:
        if not isinstance(pipeline, Mapping):
            raise ValueError("Invalid stored pipeline")
        if "nodes" in pipeline:
            nodes = pipeline["nodes"]
            if not isinstance(nodes, (list, tuple)):
                raise ValueError("Invalid stored nodes")
            for node in nodes:
                if not isinstance(node, Mapping) or "id" not in node or not isinstance(node["id"], str):
                    raise ValueError("Invalid stored node")
                refuse_unregistered_stored_decision_review_refs(_proposal_decisions(node, component_id=node["id"]))
        if "source" in pipeline and pipeline["source"] is not None:
            source = pipeline["source"]
            if not isinstance(source, Mapping):
                raise ValueError("Invalid stored source")
            refuse_unregistered_stored_decision_review_refs(_proposal_decisions(source, component_id=SOURCE_COMPONENT_ID))
        if "sources" in pipeline and pipeline["sources"] is not None:
            sources = pipeline["sources"]
            if not isinstance(sources, Mapping):
                raise ValueError("Invalid stored sources")
            for name, spec in sources.items():
                if not isinstance(name, str) or not isinstance(spec, Mapping):
                    raise ValueError("Invalid stored named source")
                refuse_unregistered_stored_decision_review_refs(_proposal_decisions(spec, component_id=source_component_id(name)))
    except ValueError as exc:
        raise AuditIntegrityError("Malformed stored proposal reviews", damaged_session_state=True) from exc


def strip_authoring_options(options: Mapping[str, Any]) -> dict[str, Any]:
    """Return runtime options with web-only authoring metadata removed."""

    return {key: value for key, value in options.items() if key not in AUTHORING_METADATA_OPTION_KEYS}


class _RawFieldsPreservedError(ValueError):
    """A complete cleanup mapping still carries raw fields."""

    def __init__(self, *, context: str, node_id: str, fields: Sequence[str]) -> None:
        self.refusal = _listed_line(
            f"Step {node_id!r} keeps raw HTML or fingerprint fields in the cleanup mapping. Remove ",
            [_quoted_name(field) for field in fields],
            omission_note="",
        )
        super().__init__(f"{context}: raw-html cleanup decision preserves raw HTML/fingerprint field(s). {self.refusal}")


@trust_boundary(
    tier=3,
    source="NodeSpec.options, an untyped Mapping[str, Any] persisted on the composer node and "
    "round-tripped through sessions.db storage, a composer LLM tool call, or YAML import; condition/"
    "routes are typed NodeSpec fields handled nominally, not through this boundary — see the docstring "
    "note above the gate-condition arm",
    source_param="options",
    suppresses=("R5",),
    invariant="raises ValueError on every malformed field read from options across the web_scrape http "
    "identity and raw-html-cleanup mapping arms; never substitutes a default for a present-but-malformed "
    "field",
    test_ref="tests/unit/web/test_interpretation_state.py::test_validate_pipeline_decision_semantics_rejects_malformed_http_mapping",
    test_fingerprint="2a5d50996e14068729a406e3abc8872a5afc35ff8cff068a81a2e7cfca3e74ff",
)
def validate_pipeline_decision_semantics(
    *,
    node_id: str,
    plugin: str | None,
    node_type: str,
    options: Mapping[str, Any],
    condition: str | None,
    routes: Mapping[str, str] | None,
    user_term: str,
    draft: str | None,
    context: str,
    web_scrape_raw_fields: frozenset[str],
) -> None:
    """Validate that reviewed pipeline-shaping decisions match node behavior.

    Every registered term needs a binding arm here. A registered term that
    falls through validates on ANY node, which lets a misplaced row pass
    ``set_pipeline`` and mint a card that only fails later at
    ``pipeline_decision_artifact_hash`` — displacing the unresolvable-card wedge
    downstream instead of preventing it. ``node_type``/``condition``/``routes``
    are required rather than defaulted for the same reason: a caller that omits
    the gate facts would silently skip the gate arm.
    """

    if not is_registered_decision_term(user_term):
        # The resolve-side artifact-hash registry raises on unknown terms, so
        # accepting a novel term here mints an interpretation event that can
        # never be resolved — the session wedges at the run gate.
        raise ValueError(
            f"{context}: pipeline_decision user_term {user_term!r} is not a registered decision kind; "
            f"registered kinds: {sorted(REGISTERED_PIPELINE_DECISION_USER_TERMS)}. Novel decisions cannot "
            "be reviewed or resolved — drop the requirement and record the rationale in "
            "metadata.description."
        )
    if _is_gate_condition_authored_decision(user_term=user_term):
        if node_type != "gate":
            raise ValueError(
                f"{context}: authored gate-condition decision must be implemented by a gate node; "
                f"node {node_id!r} has node_type {node_type!r}"
            )
        # There must be something to adjudicate. Composer Stage 1 already
        # requires BOTH fields on every gate (``gate_missing_condition`` /
        # ``gate_missing_routes``), so requiring them here cannot reject a gate
        # the composer would otherwise accept — this arm is never stricter than
        # the legality rules, it only refuses to pin an empty artifact.
        #
        # These are NOMINAL checks, not structural ones: ``condition`` and
        # ``routes`` are typed fields of the owned ``NodeSpec`` dataclass, so
        # ADR-032 says type them nominally. The sibling arms below reach for
        # ``isinstance`` only because they parse ``options``, an untyped
        # Tier-3 ``Mapping[str, Any]`` blob — a different trust domain.
        if condition is None or not condition.strip():
            raise ValueError(f"{context}: authored gate-condition decision requires a non-empty condition on gate {node_id!r}")
        if routes is None:
            raise ValueError(f"{context}: authored gate-condition decision requires a routes mapping on gate {node_id!r}")
        return

    if _is_web_scrape_http_identity_decision(user_term=user_term):
        if plugin != "web_scrape":
            raise ValueError(
                f"{context}: web-scrape HTTP identity decision must be implemented by a web_scrape node; "
                f"node {node_id!r} has plugin {plugin!r}"
            )
        http = options["http"] if "http" in options else None
        if not isinstance(http, Mapping):
            raise ValueError(f"{context}: web-scrape HTTP identity decision requires options.http on node {node_id!r}")
        for field_name in ("abuse_contact", "scraping_reason"):
            value = http[field_name] if field_name in http else None
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{context}: web-scrape HTTP identity decision requires non-empty http.{field_name} on node {node_id!r}")
        return

    if user_term == PROMPT_SHIELD_USER_TERM:
        if plugin != "azure_content_understanding" and not transform_plugin_has_capability(plugin, PluginCapability.LLM):
            raise ValueError(
                f"{context}: prompt-shield decision must stand on the LLM step that runs without the shield; "
                f"node {node_id!r} is no LLM step"
            )
        return

    if not _is_raw_html_cleanup_decision(user_term=user_term):
        return
    if plugin != "field_mapper":
        raise ValueError(
            f"{context}: raw-html cleanup decision must be implemented by a field_mapper node; node {node_id!r} has plugin {plugin!r}"
        )
    if "select_only" not in options or options["select_only"] is not True:
        raise ValueError(f"{context}: raw-html cleanup decision requires field_mapper.select_only=true on node {node_id!r}")
    mapping = options["mapping"] if "mapping" in options else None
    if not isinstance(mapping, Mapping) or not mapping:
        raise ValueError(f"{context}: raw-html cleanup decision requires a non-empty field_mapper.mapping on node {node_id!r}")
    preserved_raw_fields = sorted(
        {
            field_name
            for source_field, target_field in mapping.items()
            for field_name in _validated_mapping_pair(source_field, target_field, context=context, node_id=node_id)
            if field_name in web_scrape_raw_fields
        }
    )
    if preserved_raw_fields:
        raise _RawFieldsPreservedError(context=context, node_id=node_id, fields=preserved_raw_fields)


def validate_pipeline_decision_node_semantics(
    *,
    node: NodeSpec,
    all_nodes: Sequence[NodeSpec],
    user_term: str,
    draft: str | None,
    context: str,
) -> None:
    """Validate a pipeline decision using full-state context for raw fields."""

    validate_pipeline_decision_semantics(
        node_id=node.id,
        plugin=node.plugin,
        node_type=node.node_type,
        options=node.options,
        condition=node.condition,
        routes=node.routes,
        user_term=user_term,
        draft=draft,
        context=context,
        web_scrape_raw_fields=_web_scrape_raw_fields(all_nodes),
    )


@trust_boundary(
    tier=3,
    source="CompositionState.nodes[].options['mapping'] / ['select_only'], untyped Mapping[str, Any] "
    "entries persisted on composer nodes and round-tripped through sessions.db storage, a composer LLM "
    "tool call, or YAML import; the state's own typed fields are nominal ELSPETH-owned data and are not "
    "part of this boundary",
    source_param="state",
    suppresses=("R5",),
    invariant="a node whose options['mapping'] is present but not a Mapping, or is empty, is skipped as "
    "un-analysable rather than coerced to {} — so it can never be credited here with dropping a web-scrape "
    "raw field. Non-raising, and deliberately NOT the review gate: this function only reports a "
    "composer-facing CONTRADICTION, and it returns None for a node it could not analyse. The requirement "
    "that such a node still carry a cleanup review is enforced independently by "
    "_missing_raw_html_cleanup_review_sites (reached via interpretation_sites), which is fail-safe in the "
    "same direction — a malformed mapping yields a smaller preserved-field set there and so still emits the "
    "review site.",
    non_raising=True,
)
def raw_html_cleanup_review_contract_error(state: CompositionState) -> str | None:
    """Return a composer-facing error for unreviewed or contradictory raw cleanup."""
    web_scrape_raw_fields = _web_scrape_raw_fields(state.nodes)
    if not web_scrape_raw_fields:
        return None
    for node in state.nodes:
        requirement_error = _raw_html_cleanup_requirement_contract_error(node, web_scrape_raw_fields=web_scrape_raw_fields)
        if requirement_error is not None:
            return requirement_error
    for node in state.nodes:
        if node.plugin != "field_mapper" or "select_only" not in node.options or node.options["select_only"] is not True:
            continue
        mapping = node.options["mapping"] if "mapping" in node.options else None
        if not isinstance(mapping, Mapping) or not mapping:
            continue
        preserved_fields = _preserved_mapping_fields(mapping)
        preserved_raw_fields = sorted(field for field in web_scrape_raw_fields if field in preserved_fields)
        if preserved_raw_fields:
            continue
        requirements = _requirements(node.options)
        if _raw_html_cleanup_requirement(requirements) is None:
            return (
                f"Node {node.id!r} drops web-scrape raw field(s) {sorted(web_scrape_raw_fields)} with "
                "field_mapper.select_only=true. Stage a pending pipeline_decision interpretation_requirements "
                f"entry on that node with user_term {RAW_HTML_CLEANUP_USER_TERM!r} and draft "
                f"{RAW_HTML_CLEANUP_REVIEW_DRAFT!r}, then call request_interpretation_review. "
                "Do not put interpretation_requirements inside field_mapper.mapping; mapping contains "
                "only data fields to preserve. interpretation_requirements must be a sibling of mapping "
                "inside the field_mapper options object. "
                "If this came from a rejected set_pipeline call, resubmit the full pipeline with that "
                "requirement on the cleanup node; rejected set_pipeline calls do not persist partial nodes."
            )
    return None


def composition_review_contract_error(state: CompositionState) -> ReviewContractError | None:
    """Return the first state-level interpretation-review *contract* error.

    Only blocking contracts are aggregated here. The prompt-injection-shield
    recommendation is advisory, not blocking (see
    :func:`prompt_shield_recommendation_warning_groups`): an unshielded
    LLM-over-untrusted-content composition surfaces a warning rather than
    failing the contract. Composition is therefore gated on the
    raw-HTML-cleanup review contract and on every staged pending
    ``vague_term`` review being resolvable.
    """

    error = raw_html_cleanup_review_contract_error(state)
    if error is not None:
        return ReviewContractError("interpretation_review_contract_unsatisfied", error)
    return unwired_vague_term_error(state)


@trust_boundary(
    tier=3,
    source="NodeSpec.options['interpretation_requirements'] rows, untyped Mapping[str, Any] entries "
    "persisted on composer state and round-tripped through sessions.db storage",
    source_param="state",
    suppresses=("R5",),
    invariant="a malformed row is skipped (unconditional invariant B rejects it downstream) rather than "
    "raised on; the only outputs are None or a coded error naming a well-formed unwired row, so the "
    "lenient reads can only under-report, never admit an unresolvable requirement",
    non_raising=True,
)
def unwired_vague_term_error(state: CompositionState) -> ReviewContractError | None:
    """Return the first pending ``vague_term`` review that nothing can resolve.

    ``vague_term_wiring_count`` is the single resolvability contract: a
    pending requirement is resolvable only when exactly one wiring exists for
    its ``user_term`` (a ``prompt_template_parts`` ``interpretation_ref``
    naming its id, or — with no requirement rows staged — exactly one legacy
    placeholder). The review-staging tool already refuses to stage an unwired
    requirement; this enforces the same invariant at the node-authoring doors
    (``set_pipeline`` / ``upsert_node`` / ``splice_transform`` /
    ``patch_node_options``), which session 4c42a794 (2026-09-01) proved could
    commit the unresolvable shape directly: the requirement stayed pending
    forever, the execution gate blocked Run on it, and no resolver card
    existed. Reads are lenient (Tier-3 staging idiom, mirroring
    ``vague_term_wiring_count``): a malformed row is invariant B's to reject,
    not this contract's.
    """

    for node in state.nodes:
        if INTERPRETATION_REQUIREMENTS_KEY not in node.options:
            continue
        requirements = node.options[INTERPRETATION_REQUIREMENTS_KEY]
        if not isinstance(requirements, (list, tuple)):
            continue
        for requirement in requirements:
            if not isinstance(requirement, Mapping):
                continue
            if "kind" not in requirement or requirement["kind"] != InterpretationKind.VAGUE_TERM.value:
                continue
            if "status" not in requirement or requirement["status"] != "pending":
                continue
            if "user_term" not in requirement or not isinstance(requirement["user_term"], str):
                continue
            user_term = requirement["user_term"]
            if vague_term_wiring_count(node.options, user_term=user_term) == 1:
                continue
            requirement_id = requirement["id"] if "id" in requirement and isinstance(requirement["id"], str) else user_term
            query_error = vague_term_query_override_error(node.options["queries"]) if "queries" in node.options else None
            if query_error is not None:
                return ReviewContractError(
                    "vague_term_query_override",
                    f"{VAGUE_TERM_QUERY_OVERRIDE_PREFIX} on node {node.id!r}: requirement {requirement_id!r} "
                    f"(user term {user_term!r}). {query_error}",
                )
            return ReviewContractError(
                "vague_term_unwired",
                f"{VAGUE_TERM_UNWIRED_PREFIX} on node {node.id!r}: requirement {requirement_id!r} "
                f"(user term {user_term!r}) has no resolvable prompt wiring. Wire exactly one "
                f'prompt_template_parts entry {{"kind": "interpretation_ref", "requirement_id": '
                f"{requirement_id!r}}} into the node's prompt, or drop the requirement row and write the "
                "term as plain prose. An "
                "unwired requirement stages a review the operator can approve but never resolve, "
                "and the execution gate blocks Run on it forever.",
            )
    return None


def _authored_options_hash(node: NodeSpec) -> str:
    return stable_hash({key: deep_thaw(value) for key, value in node.options.items() if key != INTERPRETATION_REQUIREMENTS_KEY})


@final
@dataclass(frozen=True, slots=True)
class _RetainedReviewRowsNotRows:
    """A retained node keeps a stored server-staged review, but its proposed requirements are not rows."""

    node_id: str


def server_staged_review_preservation_error(previous: CompositionState, proposed: CompositionState) -> str | None:
    """Describe the first server-staged review that a proposed state would not keep.

    Only a node that keeps a stored server-staged review needs its proposed
    rows. If that value is not rows, the server cannot tell whether the review
    was kept, which is an integrity failure. The observation of the stored
    rows reports it and never raises; this wrapper raises it.

    A non-row value on any other node is not this check's concern. Not every
    caller has passed canonical admission first: the dispatcher admits only
    tools with graph effects, and untouched nodes come from storage or a YAML
    import.

    A stored pipeline_decision review whose term this release does not
    register is refused first, with
    :class:`UnregisteredStoredDecisionReviewError`: the observation below
    would otherwise treat it as not server-staged and skip it, so an edit
    could drop the review unseen.
    """
    refuse_unregistered_stored_decision_reviews(previous)
    outcome = _stored_review_preservation_outcome(previous, proposed)
    if type(outcome) is _RetainedReviewRowsNotRows:
        raise AuditIntegrityError(f"Proposed interpretation requirements for node {outcome.node_id!r} are not rows")
    return outcome


@observation_boundary(
    tier=3,
    source="untyped interpretation_requirements rows in stored and proposed composer node options",
    source_param="previous",
    suppresses=("R1", "R5"),
    invariant=(
        "a stored value that is not rows, and stored rows that are not server-staged reviews, are skipped; "
        "a matching review is required on a retained node; never raises"
    ),
)
def _stored_review_preservation_outcome(previous: CompositionState, proposed: CompositionState) -> str | _RetainedReviewRowsNotRows | None:
    """Observe the stored server-staged rows of ``previous`` against the rows of ``proposed``."""
    proposed_nodes = {node.id: node for node in proposed.nodes}
    for old_node in previous.nodes:
        old_rows = old_node.options[INTERPRETATION_REQUIREMENTS_KEY] if INTERPRETATION_REQUIREMENTS_KEY in old_node.options else ()
        if not isinstance(old_rows, (list, tuple)):
            continue
        owned_rows = []
        for row in old_rows:
            if not isinstance(row, Mapping):
                continue
            term = row["user_term"] if "user_term" in row else None
            if "kind" in row and is_server_staged_review(row["kind"], term) and "id" in row and "status" in row:
                owned_rows.append(row)
        if not owned_rows:
            continue
        new_node = proposed_nodes[old_node.id] if old_node.id in proposed_nodes else None
        for old_row in owned_rows:
            term = old_row["user_term"]
            prefix = f"Node '{old_node.id}' carries a server-staged review ({term}) that only the user can resolve, on its card. "
            suffix = " Nothing was changed. To edit the node, re-send it without interpretation_requirements; the review is kept."
            if new_node is None:
                if old_row["status"] == "pending":
                    return prefix + "It is still pending, so the node cannot be removed." + suffix
                continue
            if (new_node.node_type, new_node.plugin) != (old_node.node_type, old_node.plugin):
                return prefix + "Its node type and plugin cannot be changed." + suffix
            new_rows = new_node.options[INTERPRETATION_REQUIREMENTS_KEY] if INTERPRETATION_REQUIREMENTS_KEY in new_node.options else ()
            if not isinstance(new_rows, (list, tuple)):
                return _RetainedReviewRowsNotRows(old_node.id)
            identity = (old_row["id"], old_row["kind"], term)
            matching = next(
                (
                    row
                    for row in new_rows
                    if isinstance(row, Mapping)
                    and "id" in row
                    and "kind" in row
                    and "user_term" in row
                    and is_server_staged_review(row["kind"], row["user_term"])
                    and (row["id"], row["kind"], row["user_term"]) == identity
                ),
                None,
            )
            matching_status = matching["status"] if matching is not None and "status" in matching else None
            if matching is None or (old_row["status"] == "pending" and matching_status != "pending"):
                return prefix + "This change would have removed or altered that review." + suffix
            if (
                old_row["status"] == "resolved"
                and matching_status == "resolved"
                and (
                    stable_hash(deep_thaw(old_row)) != stable_hash(deep_thaw(matching))
                    or _authored_options_hash(old_node) != _authored_options_hash(new_node)
                )
            ):
                return prefix + "This change would have removed or altered that review." + suffix
    return None


def prompt_shield_advice_state(config: ElspethSettings) -> CompositionState:
    """Project validated input routes for standalone YAML validation."""
    sources = {name: SourceSpec(src.plugin, src.on_success, {}, "discard") for name, src in config.sources.items()}
    nodes = [
        NodeSpec(t.name, "transform", t.plugin, t.input, t.on_success, t.on_error, t.options, None, None, None, None, None, None)
        for t in config.transforms
    ]
    nodes.extend(
        NodeSpec(a.name, "aggregation", a.plugin, a.input, a.on_success, a.on_error, a.options, None, None, None, None, None, None)
        for a in config.aggregations
    )
    nodes.extend(
        NodeSpec(c.name, "collector", c.plugin, c.input, c.on_success, None, c.options, None, None, None, None, None, None)
        for c in config.collectors
    )
    nodes.extend(
        NodeSpec(g.name, "gate", None, g.input, None, g.on_error, {}, g.condition, g.routes, tuple(g.fork_to or ()), None, None, None)
        for g in config.gates
    )
    nodes.extend(
        NodeSpec(j.name, "coalesce", None, "", j.on_success, None, {}, None, None, None, j.branches, j.policy, j.merge)
        for j in config.coalesce
    )
    nodes.extend(
        NodeSpec(u.name, "row_union", None, "", u.on_success, None, {}, None, None, None, u.branches, None, None) for u in config.row_unions
    )
    nodes.extend(NodeSpec(q, "queue", None, "", None, None, {}, None, None, None, None, None, None) for q in config.queues)
    return CompositionState(sources=sources, nodes=tuple(nodes), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)


def with_card_advisories(state: CompositionState, validation: ValidationSummary) -> ValidationSummary:
    """MCP cannot display cards, so include the corresponding warnings in its preview."""
    extra = tuple(
        ValidationEntry(component, message, "medium")
        for component, message in prompt_shield_recommendation_warning_groups(state, has_card=True)
    )
    return replace(validation, warnings=(*validation.warnings, *extra)) if extra else validation


def prompt_shield_recommendation_warning_groups(
    state: CompositionState,
    *,
    has_card: bool | None = False,
) -> tuple[tuple[str, str], ...]:
    """Return the prompt-shield advisory once per distinct text, naming every node.

    Web validation names only steps without cards. MCP adds the complement
    because it cannot show cards. Standalone YAML names both sets together.

    Findings sharing the same subject, producer set and draft form one entry.

    - a group of ONE node keeps the per-node entry exactly (``node:<id>`` and
      the same message bytes);
    - a group of two or more is ``("pipeline", message)`` whose message names
      EVERY node id in the group. There is deliberately no cap: a truncated
      list would leave nodes named nowhere — not in the tool result, not in
      ``preview_pipeline``, not in the stored row.

    Ids are sorted within a group and groups ordered by their first id, so the
    same graph yields the same bytes whatever order its nodes were inserted in.
    """

    grouped: dict[tuple[tuple[str, ...] | None, str, str], list[str]] = {}
    for finding in _prompt_shield_findings(state, has_card=has_card):
        grouped.setdefault((finding.producer_names, finding.draft, finding.subject), []).append(finding.node_id)
    groups = sorted(((tuple(sorted(node_ids)), key) for key, node_ids in grouped.items()), key=lambda group: group[0])
    return tuple(
        (
            f"node:{node_ids[0]}" if len(node_ids) == 1 else "pipeline",
            _prompt_shield_warning_message(node_ids, producer_names, draft, subject),
        )
        for node_ids, (producer_names, draft, subject) in groups
    )


@dataclass(frozen=True, slots=True)
class _PromptShieldFinding:
    """Use a partial-coverage lead (None) when the draft already contains a shield."""

    node_id: str
    producer_names: tuple[str, ...] | None
    draft: str
    subject: str = "the text"


def _document_model(node: NodeSpec) -> bool:
    return node.plugin == "azure_content_understanding" and _node_str_option(node, "analyzer_id") not in (
        "prebuilt-read",
        "prebuilt-layout",
    )


def _shield_subject(node: NodeSpec, walk: _ShieldWalk) -> str:
    if _document_model(node):
        return "the document"
    if llm_sends_images(node):
        return "the image" if walk.shielded else "the text or image"
    return "the text"


def _shield_risk(subject: str) -> str:
    if subject == "the text":
        return "Whoever writes the text could steer the model toward a decision that benefits them."
    if subject == "the text or image":
        return f"The text is unchecked and a shield cannot read the image, so whoever supplies {subject} could steer the model for their own gain."
    medium = "document" if subject == "the document" else "image"
    return f"A shield cannot read the {medium}, so whoever supplies {subject} could steer the model toward a decision that benefits them."


def with_prompt_shield_reviews(
    state: CompositionState, snapshot: PluginAvailabilitySnapshot, *, accepted_from: CompositionState | None = None
) -> CompositionState:
    """Fill missing Web decisions after reconciliation, before validation and event preparation."""
    required = (PluginCapability.PROMPT_SHIELD, ControlMode.REQUIRED) in snapshot.control_modes
    subjects = tuple(n for n in state.nodes if _document_model(n)) if required else state.nodes
    if not subjects:
        return state
    available = any(cap is PluginCapability.PROMPT_SHIELD and plugin is not None for cap, plugin in snapshot.selected)
    reader = any(
        PluginId("transform", name) in snapshot.available
        for name in (
            "azure_content_understanding",
            "azure_document_intelligence",
            "aws_textract_document_analysis",
            "aws_textract_inline_analysis",
        )
    )
    findings = {f.node_id: f for f in _prompt_shield_findings(state, has_card=None, subjects=subjects)}
    changed: dict[str, NodeSpec] = {}
    for node in subjects:
        if node.id not in findings and (
            not _decision_applies(node, user_term=PROMPT_SHIELD_USER_TERM) or not _llm_has_shield_recommendation(node)
        ):
            continue
        rows = list(_requirements(node.options) or ())
        existing = next((r for r in rows if r["kind"] == "pipeline_decision" and r["user_term"].strip() == PROMPT_SHIELD_USER_TERM), None)
        if node.id not in findings:
            if existing is None:
                continue
            rows.remove(existing)
        else:
            if existing is not None and (
                existing["status"] == "resolved"
                or (existing["draft"] and existing["draft"].strip() and existing["draft"] != NO_LLM_TEXT_DRAFT)
            ):
                continue
            row = _open_decision_row(node.id, PROMPT_SHIELD_USER_TERM) if existing is None else existing.copy()
            subject = findings[node.id].subject
            advice = "You can go on."
            if available and subject == "the text":
                advice = "You can add a prompt shield before this step or go on."
            elif available and reader:
                advice = (
                    "Read the text with prebuilt-read or prebuilt-layout, check it, and give it to the model step."
                    if _document_model(node) and PluginId("transform", "azure_content_understanding") in snapshot.available
                    else "Read the text out with a document step, check it, and give the text to the model step."
                )
            row["draft"] = f"{_shield_risk(subject)} {advice}"
            if existing is None:
                rows.append(row)
            else:
                rows[rows.index(existing)] = row
        options = dict(node.options)
        if rows:
            options[INTERPRETATION_REQUIREMENTS_KEY] = rows
        else:
            del options[INTERPRETATION_REQUIREMENTS_KEY]
        changed[node.id] = replace(node, options=options)
    reviewed = replace(state, nodes=tuple(changed[n.id] if n.id in changed else n for n in state.nodes)) if changed else state
    if accepted_from is not None and findings:
        return keep_matching_shield_decisions(accepted_from, reviewed, documents_only=required)
    return reviewed


def _prompt_shield_findings(
    state: CompositionState,
    *,
    has_card: bool | None = False,
    subjects: tuple[NodeSpec, ...] | None = None,
) -> tuple[_PromptShieldFinding, ...]:
    graph = _output_stream_graph(state.nodes, state.sources)
    findings: list[_PromptShieldFinding] = []
    for node in subjects if subjects is not None else state.nodes:
        document = _document_model(node)
        if not document and not node_has_capability(node, PluginCapability.LLM):
            continue
        if has_card is not None and _llm_has_shield_recommendation(node) != has_card:
            continue
        walk = _shield_upstream(node, graph)
        subject = _shield_subject(node, walk)
        if subject != "the text":
            medium = "document" if document else "image"
            draft = f"a shield cannot read the {medium}, so whoever supplies {subject} could steer the model, but you can go on."
            findings.append(_PromptShieldFinding(node.id, None, draft, subject))
            continue
        if walk.shielded:
            continue
        producer_names = tuple(sorted(walk.untrusted_plugins))
        detail = _shield_scope_detail(walk)
        draft = PROMPT_SHIELD_WARNING_DRAFT if producer_names else PROMPT_SHIELD_LOCAL_CONTENT_WARNING_DRAFT
        if detail:
            findings.append(_PromptShieldFinding(node.id, None, f"{detail}, so {draft}"))
            continue
        findings.append(_PromptShieldFinding(node_id=node.id, producer_names=producer_names, draft=draft))
    return tuple(findings)


def _prompt_shield_warning_message(node_ids: Sequence[str], producer_names: tuple[str, ...] | None, draft: str, medium: str) -> str:
    """Lead naming every node in ``node_ids``, then the draft; one id keeps the per-node wording."""

    model = "Azure Content Understanding" if medium == "the document" else "LLM"
    if len(node_ids) == 1:
        subject = f"{model} node {node_ids[0]!r}"
        consumes, has, it = "consumes", "has", "it"
    else:
        subject = f"{model} nodes " + ", ".join(repr(node_id) for node_id in node_ids)
        consumes, has, it = "consume", "have", "them"
    if producer_names is None:
        lead = f"{subject} {has} incomplete prompt-injection shield coverage — "
    elif producer_names:
        lead = (
            f"{subject} {consumes} untrusted or externally controlled upstream content "
            f"produced by {' and '.join(producer_names)} without an authorized prompt-injection shield between them — "
        )
    else:
        lead = f"{subject} {has} no authorized prompt-injection shield in front of {it} — "
    return f"{lead}{draft}"


@dataclass(slots=True)
class _ShieldWalk:
    """Each step and its immediate inputs, stopping at the first shield or untrusted producer."""

    steps: dict[str, NodeSpec]
    inputs: dict[str, tuple[NodeSpec | None, ...]]
    shielding_steps: set[str]
    untrusted_plugins: set[str]
    gap: InputControlGap | None

    @property
    def shielded(self) -> bool:
        return self.gap is None


def _shield_scope_detail(walk: _ShieldWalk) -> str:
    """Explain the same adjacent-coverage result used by REQUIRED policy."""
    gap = walk.gap
    if gap is None or not walk.shielding_steps:
        return ""
    if gap.unchecked_fields:
        names = ", ".join(repr(field) for field in gap.unchecked_fields)
        reason = f"shield {gap.step_id!r} does not check {names}"
    elif gap.step_id in walk.shielding_steps:
        reason = (
            f"shield {gap.step_id!r} must check every field if it supports that scope; otherwise name every row field the prompt reads "
            "in required_input_fields and put the same fields in the shield"
        )
    elif walk.untrusted_plugins:
        # The producer-specific advisory already names the source of the new text.
        return ""
    elif gap.neighbor_steps:
        names = ", ".join(repr(step) for step in gap.neighbor_steps)
        reason = f"the shield needs to stand directly before the model step after {names}"
    else:
        reason = "the shield does not stand directly before the model step on every input path"
    return reason


def _shield_upstream(node: NodeSpec, graph: _OutputStreamGraph) -> _ShieldWalk:
    """Describe the inputs for display and decision identity. Policy alone decides coverage."""
    untrusted = untrusted_content_transform_names()
    walk = _ShieldWalk(steps={}, inputs={}, shielding_steps=set(), untrusted_plugins=set(), gap=prompt_shield_input_gap(node, graph))
    stack: list[NodeSpec | None] = [node]
    while stack:
        step = stack.pop()
        if step is None or step.id in walk.steps:
            continue
        walk.steps[step.id] = step
        if step.id != node.id:
            if node_has_blocking_control(step, PluginCapability.PROMPT_SHIELD, ControlRole.INPUT):
                walk.shielding_steps.add(step.id)
                continue
            if step.plugin is not None and step.plugin in untrusted:
                walk.untrusted_plugins.add(step.plugin)
                continue
        ways = producers_into(step, graph)
        walk.inputs[step.id] = ways
        stack.extend(ways)
    return walk


def _llm_has_authorized_shield_upstream(node: NodeSpec, graph: _OutputStreamGraph) -> bool:
    """Check whether the proposed graph satisfies the adjacent prompt-shield proof used in REQUIRED mode."""
    if node.plugin == "azure_content_understanding":
        return not _document_model(node)
    return node_has_capability(node, PluginCapability.LLM) and not llm_sends_images(node) and prompt_shield_input_gap(node, graph) is None


def _llm_has_shield_recommendation(node: NodeSpec) -> bool:
    requirements = _requirements(node.options)
    if requirements is None:
        return False
    for requirement in requirements:
        if InterpretationKind(requirement["kind"]) is not InterpretationKind.PIPELINE_DECISION:
            continue
        if requirement["user_term"].strip() == PROMPT_SHIELD_USER_TERM:
            return True
    return False


def _raw_html_cleanup_requirement_contract_error(
    node: NodeSpec,
    *,
    web_scrape_raw_fields: frozenset[str],
) -> str | None:
    try:
        requirements = _requirements(node.options)
    except (KeyError, TypeError, ValueError) as exc:
        return f"Node {node.id!r} has invalid interpretation_requirements: {exc}"
    if requirements is None:
        return None
    for requirement in requirements:
        if InterpretationKind(requirement["kind"]) is not InterpretationKind.PIPELINE_DECISION:
            continue
        if not _is_raw_html_cleanup_decision(user_term=requirement["user_term"]):
            continue
        try:
            validate_pipeline_decision_semantics(
                node_id=node.id,
                plugin=node.plugin,
                node_type=node.node_type,
                options=node.options,
                condition=node.condition,
                routes=node.routes,
                user_term=requirement["user_term"],
                draft=requirement["draft"],
                context="raw-html cleanup review contract",
                web_scrape_raw_fields=web_scrape_raw_fields,
            )
        except ValueError as exc:
            return str(exc)
    return None


def _is_raw_html_cleanup_decision(*, user_term: str) -> bool:
    return user_term.strip() == RAW_HTML_CLEANUP_USER_TERM


def _is_web_scrape_http_identity_decision(*, user_term: str) -> bool:
    return user_term.strip() == WEB_SCRAPE_HTTP_IDENTITY_USER_TERM


def _is_gate_condition_authored_decision(*, user_term: str) -> bool:
    return user_term.strip() == GATE_CONDITION_AUTHORED_USER_TERM


@trust_boundary(
    tier=3,
    source="one side of a node.options['mapping'] item on a field_mapper composer node — an "
    "untyped authored value persisted through sessions.db storage, a composer LLM tool call, or "
    "YAML import",
    source_param="field",
    suppresses=("R5",),
    invariant="raises ValueError whenever the mapping side is not a str; never coerces, "
    "stringifies, or substitutes a default for a malformed side",
    test_ref="tests/unit/web/test_interpretation_state.py::test_validated_mapping_field_rejects_non_string_mapping_sides",
    test_fingerprint="dbd1cadb64e0020d540e8430f2ff1412f2bb097afe9d6b6754b21b8196746ac8",
)
def _validated_mapping_field(field: object, *, context: str, node_id: str) -> str:
    if not isinstance(field, str):
        raise ValueError(f"{context}: field_mapper.mapping on node {node_id!r} must map string field names to string field names")
    return field


def _validated_mapping_pair(source_field: object, target_field: object, *, context: str, node_id: str) -> tuple[str, str]:
    return (
        _validated_mapping_field(source_field, context=context, node_id=node_id),
        _validated_mapping_field(target_field, context=context, node_id=node_id),
    )


@trust_boundary(
    tier=3,
    source="the items of node.options['mapping'], an untyped Mapping[str, Any] persisted on a "
    "field_mapper composer node and round-tripped through sessions.db storage, a composer LLM tool call, "
    "or YAML import",
    source_param="mapping",
    suppresses=("R5",),
    invariant="collects only entries that are genuinely str; a non-string key or value contributes "
    "nothing rather than being coerced or stringified, so the returned frozenset never names a field the "
    "authored mapping does not carry. Non-raising: its one caller, "
    "raw_html_cleanup_review_contract_error, reads a smaller set as 'this raw field is NOT preserved', "
    "which falls through to that function's review-requirement check rather than emitting a "
    "preserves-raw-fields contradiction. The sibling enumerator "
    "_missing_raw_html_cleanup_review_sites deliberately does NOT call this helper: it needs the STRICTER "
    "both-sides-str pair filter, and widening it to this helper's per-side collection would grow its "
    "preserved set and suppress review sites.",
    non_raising=True,
)
def _preserved_mapping_fields(mapping: Mapping[str, Any]) -> frozenset[str]:
    fields: set[str] = set()
    for source_field, target_field in mapping.items():
        if isinstance(source_field, str):
            fields.add(source_field.strip())
        if isinstance(target_field, str):
            fields.add(target_field.strip())
    return frozenset(fields)


@trust_boundary(
    tier=3,
    source="NodeSpec.options[key], an untyped Mapping[str, Any] persisted on the composer node and "
    "round-tripped through sessions.db storage, a composer LLM tool call, or YAML import; key names one "
    "of the scalar string-valued options (model, prompt_template, profile, content_field, "
    "fingerprint_field) — the node's other, typed fields are nominal ELSPETH-owned data and are not part "
    "of this boundary",
    source_param="node",
    suppresses=("R5",),
    invariant="returns the value only when the key is present AND holds a str, and None in every other "
    "case; a present-but-non-string value is reported as absent rather than coerced or stringified, so no "
    "caller can observe a non-str. Non-raising by contract: every caller reads None as 'this node has no "
    "authored value for key' and takes the same branch an absent key already took, which in each case is "
    "the conservative one (no materialization, no review site suppressed, no field credited as preserved).",
    non_raising=True,
)
def _node_str_option(node: NodeSpec, key: str) -> str | None:
    """Read one string-valued option off a composer node's Tier-3 options map.

    The single parse point for the scalar string options this module reads.
    Callers consume the owned ``str | None`` and never re-interrogate the
    option's runtime type.
    """
    value = node.options[key] if key in node.options else None
    return value if isinstance(value, str) else None


def _node_option_is_non_text(node: NodeSpec, key: str) -> bool:
    """True when ``key`` is present with a non-null value that is not text.

    The shape an ``inline_content`` blob marker takes in an LLM prompt or
    model field. Built on :func:`_node_str_option` (the one parse point) plus
    a membership test, so the execution materializer can tell "no value" from
    "a value a resolved review cannot have attested" without re-interrogating
    the option type. An explicit null stays the absent value.
    """
    return key in node.options and node.options[key] is not None and _node_str_option(node, key) is None


def _refuse_resolved_review_over_non_text(node: NodeSpec, *, option_key: str, kind: InterpretationKind) -> None:
    """Drift backstop: a RESOLVED prompt/model review over a non-text value.

    A resolved model review attests text. A prompt review may instead attest
    a deferred scalar file marker, whose authored anchor is checked here.

    A marker with NO resolved review is not refused: LLM-authored blobs are
    refused in these fields at wire time and at run admission, so what remains
    is user-verbatim content (ADR-034) with no composer review to stage.
    """
    if not _node_option_is_non_text(node, option_key):
        return
    if _resolved_requirement_for_kind(_requirements(node.options), kind) is None:
        return
    if kind is InterpretationKind.LLM_PROMPT_TEMPLATE and option_key == "prompt_template":
        marker = is_widened_blob_ref(deep_thaw(node.options[option_key]))
        if marker is not None and marker.mode == "inline_content":
            _validate_prompt_template_review(node, None)
            return
    raise InterpretationReviewIntegrityError(
        f"llm node {node.id!r} {kind.value} review is resolved but options.{option_key} is no longer text",
        component_id=node.id,
        component_type="transform",
        kind=kind,
    )


def _validate_resolved_prompt_surface_markers(node: NodeSpec) -> None:
    """A resolved review may cover only valid deferred scalar file markers."""
    if _resolved_requirement_for_kind(_requirements(node.options), InterpretationKind.LLM_PROMPT_TEMPLATE) is None:
        return
    slots: list[tuple[str, object]] = [(key, node.options[key]) for key in ("prompt_template", "system_prompt") if key in node.options]
    queries = node.options["queries"] if "queries" in node.options else None
    entries: list[tuple[object, object]] = []
    if isinstance(queries, Mapping):
        entries.extend(queries.items())
    elif isinstance(queries, (list, tuple)):
        entries.extend(enumerate(queries))
    for name, entry in entries:
        if isinstance(entry, Mapping) and "template" in entry:
            slots.append((f"queries.{name}.template", entry["template"]))
    for path, value in slots:
        if value is None or isinstance(value, str):
            continue
        marker = is_widened_blob_ref(deep_thaw(value))
        if marker is None or marker.mode != "inline_content":
            raise InterpretationReviewIntegrityError(
                f"llm node {node.id!r} resolved prompt review covers invalid {path} value",
                component_id=node.id,
                component_type="transform",
                kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
            )
    if any(value is not None and not isinstance(value, str) for _path, value in slots):
        _validate_prompt_template_review(node, _node_str_option(node, "prompt_template"))


def _raw_html_cleanup_requirement(requirements: Sequence[InterpretationRequirement] | None) -> InterpretationRequirement | None:
    if requirements is None:
        return None
    for requirement in requirements:
        if InterpretationKind(requirement["kind"]) is not InterpretationKind.PIPELINE_DECISION:
            continue
        if _is_raw_html_cleanup_decision(user_term=requirement["user_term"]):
            return requirement
    return None


def is_inferred_raw_html_cleanup(state: CompositionState, site: InterpretationReviewSite) -> bool:
    """Only an inferred cleanup site lacks a corresponding authored requirement."""
    if site.kind is not InterpretationKind.PIPELINE_DECISION or not _is_raw_html_cleanup_decision(user_term=site.user_term):
        return False
    node = next((node for node in state.nodes if node.id == site.component_id), None)
    return node is not None and node.plugin == "field_mapper" and _raw_html_cleanup_requirement(_requirements(node.options)) is None


def interpretation_sites(
    state: CompositionState,
    *,
    operator_resolved_model_node_ids: frozenset[str] = frozenset(),
) -> tuple[InterpretationReviewSite, ...]:
    """Return unresolved interpretation-review sites across source and transforms.

    ``operator_resolved_model_node_ids`` identifies LLM nodes whose concrete
    model was supplied by lowering an operator-owned profile alias.  Those
    model choices are operator policy, not composer-authored decisions, so
    they do not require a user ``llm_model_choice`` review.

    An approval of other content than the step holds now is unresolved too
    (:func:`with_unfit_reviews_open`).
    """

    state = open_unfit_reviews(state)
    sites: list[InterpretationReviewSite] = []
    for source_name, source in state.sources.items():
        sites.extend(_pending_source_sites(source, component_id=source_component_id(source_name)))
    sites.extend(_pending_source_data_contract_sites(state))
    web_scrape_raw_fields = _web_scrape_raw_fields(state.nodes)
    for node in state.nodes:
        node_sites = [*_pending_node_sites(node), *_legacy_placeholder_sites(node)]
        if node.id in operator_resolved_model_node_ids:
            node_sites = [site for site in node_sites if site.kind is not InterpretationKind.LLM_MODEL_CHOICE]
        sites.extend(node_sites)
        sites.extend(_missing_raw_html_cleanup_review_sites(node, web_scrape_raw_fields=web_scrape_raw_fields))
        if not any(site.kind is InterpretationKind.LLM_PROMPT_TEMPLATE for site in node_sites):
            sites.extend(_missing_prompt_template_review_sites(node))
        if node.id not in operator_resolved_model_node_ids and not any(
            site.kind is InterpretationKind.LLM_MODEL_CHOICE for site in node_sites
        ):
            sites.extend(_missing_model_choice_review_sites(node))
    return tuple(dict.fromkeys(sites))


def transform_vague_term_site_tuples(nodes: Sequence[NodeSpec]) -> tuple[tuple[str, str], ...]:
    """Compatibility view for vague-term LLM handoff paths.

    Older prompt-repair and handoff paths consume only ``(node_id, term)``
    tuples for transform vague-term sites. Keep that legacy view mechanical
    instead of letting source or prompt-template review sites bleed into this
    narrow tuple API.
    """

    sites: list[tuple[str, str]] = []
    for node in nodes:
        for site in (*_pending_node_sites(node), *_legacy_placeholder_sites(node)):
            if site.component_type == "transform" and site.kind is InterpretationKind.VAGUE_TERM:
                sites.append((site.component_id, site.user_term))
    return tuple(dict.fromkeys(sites))


def materialize_state_for_authoring(state: CompositionState) -> CompositionState:
    """Return a validation-safe authoring state without mutating ``state``."""

    changed = False
    materialized_nodes: list[NodeSpec] = []
    for node in state.nodes:
        materialized = _materialize_node_for_authoring(node)
        materialized_nodes.append(materialized)
        changed = changed or materialized is not node
    if not changed:
        return state
    return replace(state, nodes=tuple(materialized_nodes))


def _profile_resolved_model_node_ids(state: CompositionState) -> frozenset[str]:
    """LLM nodes whose concrete model came from an operator-owned profile alias."""
    return frozenset(node.id for node in state.nodes if node.plugin == "llm" and _node_str_option(node, "profile") is not None)


def pending_execution_interpretation_sites(
    state: CompositionState,
    *,
    operator_resolved_model_node_ids: frozenset[str] = frozenset(),
) -> tuple[InterpretationReviewSite, ...]:
    """Pending interpretation-review sites as the execution gate counts them.

    Single authority for "which unresolved reviews block execution": derives
    the operator-profile model exemption from the state itself (unioned with
    any caller-supplied ids) and delegates to :func:`interpretation_sites`.
    :func:`materialize_state_for_execution` and the composer's mid-turn
    composition-state persistence (``_state_payload_for_compose_turn``) share
    this predicate so a state the mid-turn writer persists as valid can never
    carry a review the execution gate would block on — the two answers agree
    by construction (elspeth-67c6fa691d).
    """
    return interpretation_sites(
        state,
        operator_resolved_model_node_ids=operator_resolved_model_node_ids | _profile_resolved_model_node_ids(state),
    )


def open_decisions(state: CompositionState) -> list[str]:
    advice: dict[str, str] = {
        InterpretationKind.VAGUE_TERM: "replace the placeholder for {} with your own words before running or importing this file",
        InterpretationKind.LLM_PROMPT_TEMPLATE: "review the prompt when asked after import",
        InterpretationKind.LLM_MODEL_CHOICE: "review the model when asked after import",
        InterpretationKind.SOURCE_DATA_CONTRACT: "check the source fields when asked after import",
        InterpretationKind.INVENTED_SOURCE: "check the generated source before import because Composer will not ask again",
        GATE_CONDITION_AUTHORED_USER_TERM: "check the gate condition before import because Composer will not ask again",
        WEB_SCRAPE_HTTP_IDENTITY_USER_TERM: "check the web request identity before import because Composer will not ask again",
        RAW_HTML_CLEANUP_USER_TERM: "ask Composer to prepare the raw HTML removal review after import",
        PROMPT_SHIELD_USER_TERM: "review the prompt shield if asked after import",
    }
    lines = []
    for site in pending_execution_interpretation_sites(state):
        key = site.user_term if site.kind is InterpretationKind.PIPELINE_DECISION else site.kind
        lines.append(f"Open decision for {json.dumps(site.component_id)} — {advice[key].format(json.dumps(site.user_term))}.")
    return lines


def source_demand_refusal(state: CompositionState, validation: ValidationSummary) -> str | None:
    """Use the same review enumeration as the turn writer, including accepted contracts."""
    if state.sources:
        try:
            reviewed = open_unfit_reviews(state)
            _pending_source_data_contract_sites(reviewed, validation=validation if reviewed is state else None)
        except InterpretationReviewCapacityError:
            return SOURCE_DEMAND_LIMIT_MESSAGE
    return None


def materialize_state_for_execution(
    state: CompositionState,
    *,
    operator_resolved_model_node_ids: frozenset[str] = frozenset(),
) -> CompositionState | InterpretationReviewPending:
    """Materialize resolved interpretation state or return pending sites.

    The operator-profile model exemption is a property of the state — an LLM
    node bound to a ``profile`` alias took its concrete model from operator
    policy, not composer authoring, so it carries no ``llm_model_choice`` review
    card to resolve. Derive that set here (unioned with any caller-supplied ids)
    rather than trusting every caller to compute and pass it: the run-readiness
    path (``execution.validation``) did, but the execute path
    (``execution.service``) called with no argument, so a profile-aliased node
    with a stale pending ``llm_model_choice`` review passed readiness yet 422'd at
    /execute (freeform session 0c59fbca). Deriving it makes the two agree by
    construction. Mirrors ``execution.validation``'s ``profile``-is-str test.
    """

    operator_resolved_model_node_ids = operator_resolved_model_node_ids | _profile_resolved_model_node_ids(state)

    pending_sites = pending_execution_interpretation_sites(
        state,
        operator_resolved_model_node_ids=operator_resolved_model_node_ids,
    )
    if pending_sites:
        return InterpretationReviewPending(sites=pending_sites)

    changed = False
    materialized_sources = dict(state.sources)
    for source_name, source in state.sources.items():
        materialized_source = _materialize_source_for_execution(source, component_id=source_component_id(source_name))
        if materialized_source is not source:
            materialized_sources[source_name] = materialized_source
            changed = True
    materialized_nodes: list[NodeSpec] = []
    for node in state.nodes:
        materialized = _materialize_node_for_execution(
            node,
            state,
            operator_resolved_model=node.id in operator_resolved_model_node_ids,
        )
        materialized_nodes.append(materialized)
        changed = changed or materialized is not node
    if not changed:
        return state
    return replace(state, sources=materialized_sources, nodes=tuple(materialized_nodes))


def _materialize_node_for_authoring(node: NodeSpec) -> NodeSpec:
    if node.plugin != "llm":
        return node
    options = node.options
    parts = _prompt_parts(options)
    if parts is not None:
        prompt = _render_prompt_parts(parts, _requirements_by_id(options), unresolved_text=PENDING_INTERPRETATION_AUTHORING_TEXT)
        return _replace_prompt_if_changed(node, prompt, include_hash=False)

    if "approved_prompt_artifact_hash" in options:
        return node

    prompt_template = _node_str_option(node, "prompt_template")
    if prompt_template is None:
        return node
    masked = INTERPRETATION_PLACEHOLDER_RE.sub(PENDING_INTERPRETATION_AUTHORING_TEXT, prompt_template)
    return _replace_prompt_if_changed(node, masked, include_hash=False)


def _materialize_node_for_execution(
    node: NodeSpec,
    state: CompositionState,
    *,
    operator_resolved_model: bool = False,
) -> NodeSpec:
    _validate_pipeline_decision_review(node, state)
    if node.plugin != "llm":
        return node
    model = _node_str_option(node, "model")
    if not operator_resolved_model:
        _refuse_resolved_review_over_non_text(node, option_key="model", kind=InterpretationKind.LLM_MODEL_CHOICE)
    if model and not operator_resolved_model:
        _validate_model_choice_review(node, model)
    parts = _prompt_parts(node.options)
    if parts is None:
        _validate_resolved_prompt_surface_markers(node)
        # Structured nodes render prompt_template from their parts, so only a
        # parts-free node can execute a non-text prompt_template.
        if multi_query_prompt_surface_from_options(node.options) is None:
            _refuse_resolved_review_over_non_text(node, option_key="prompt_template", kind=InterpretationKind.LLM_PROMPT_TEMPLATE)
        prompt_template = _node_str_option(node, "prompt_template")
        if (
            prompt_template
            or multi_query_prompt_surface_from_options(node.options) is not None
            or _node_option_is_non_text(node, "prompt_template")
        ):
            requirement = _prompt_template_review_requirement(node.options)
            if requirement is not None:
                _validate_prompt_template_review(node, prompt_template)
                return _ensure_prompt_template_hash(node)
        if "approved_prompt_artifact_hash" in node.options and approved_prompt_artifact_hash_from_options(node.options) is None:
            options = dict(node.options)
            del options["approved_prompt_artifact_hash"]
            return replace(node, options=options)
        return node
    if "prompt_template" in node.options:
        # Import and tool writers refuse this combination. Defend execution
        # materialization of an older persisted state before rendering can
        # silently discard the marker.
        from elspeth.web.composer.tools.blobs import _structured_prompt_template_refusal

        structured_error = _structured_prompt_template_refusal(node.id, node.options, {"prompt_template": node.options["prompt_template"]})
        if structured_error is not None:
            raise InterpretationReviewIntegrityError(
                structured_error,
                component_id=node.id,
                component_type="transform",
                kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
                error_code="prompt_template_parts_required",
            )
    prompt = _render_prompt_parts(parts, _requirements_by_id(node.options), unresolved_text=None)
    _validate_prompt_template_review(node, prompt)
    return _replace_prompt_if_changed(node, prompt, include_hash=True)


def _materialize_source_for_execution(source: SourceSpec, *, component_id: str) -> SourceSpec:
    metadata = _source_authoring_metadata(source.options)
    if metadata is None or not _is_llm_authored_modality(metadata["modality"]):
        return source
    requirements = _requirements(source.options)
    resolved = _resolved_requirement_for_kind(requirements, InterpretationKind.INVENTED_SOURCE)
    if resolved is None:
        raise InterpretationReviewIntegrityError(
            "invented source review requirement is required before execution",
            component_id=component_id,
            component_type="source",
            kind=InterpretationKind.INVENTED_SOURCE,
        )
    accepted_hash = resolved["accepted_artifact_hash"]
    if accepted_hash != metadata["content_hash"]:
        raise InterpretationReviewIntegrityError(
            "invented source review drift: reviewed content hash does not match current source content hash",
            component_id=component_id,
            component_type="source",
            kind=InterpretationKind.INVENTED_SOURCE,
        )
    return source


def _replace_prompt_if_changed(node: NodeSpec, prompt: str, *, include_hash: bool) -> NodeSpec:
    current = node.options["prompt_template"] if "prompt_template" in node.options else None
    if current != prompt:
        node = replace(node, options={**node.options, "prompt_template": prompt})
    return _ensure_prompt_template_hash(node) if include_hash else node


def _is_inline_prompt_blob(value: object) -> bool:
    marker = is_widened_blob_ref(deep_thaw(value))
    return marker is not None and marker.mode == "inline_content"


def _ensure_prompt_template_hash(node: NodeSpec) -> NodeSpec:
    artifact_hash = approved_prompt_artifact_hash_from_options(node.options)
    if artifact_hash is None:
        if "approved_prompt_artifact_hash" not in node.options:
            return node
        options = dict(node.options)
        del options["approved_prompt_artifact_hash"]
        return replace(node, options=options)
    if "approved_prompt_artifact_hash" in node.options and node.options["approved_prompt_artifact_hash"] == artifact_hash:
        return node
    return replace(node, options={**node.options, "approved_prompt_artifact_hash": artifact_hash})


def _pending_source_sites(source: SourceSpec, *, component_id: str) -> tuple[InterpretationReviewSite, ...]:
    metadata = _source_authoring_metadata(source.options)
    if metadata is None or not _is_llm_authored_modality(metadata["modality"]):
        return ()
    requirements = _requirements(source.options)
    requirement = _requirement_for_kind(requirements, InterpretationKind.INVENTED_SOURCE)
    if requirement is None:
        return (
            InterpretationReviewSite(
                component_id=component_id,
                component_type="source",
                user_term="llm_generated_source",
                kind=InterpretationKind.INVENTED_SOURCE,
            ),
        )
    # A resolved invented_source is clean ONLY while its accepted artifact still
    # matches the current source content_hash. Resolved-but-drifted (the source
    # content_hash changed after the review was accepted) falls through to a
    # pending review site — the single source of truth for /validate and
    # /execute — rather than letting the downstream
    # _materialize_source_for_execution drift guard raise a bare ValueError that
    # the route layer mis-maps to a 404/500.
    if requirement["status"] == "resolved" and requirement["accepted_artifact_hash"] == metadata["content_hash"]:
        return ()
    return (
        InterpretationReviewSite(
            component_id=component_id,
            component_type="source",
            user_term=requirement["user_term"].strip(),
            kind=InterpretationKind.INVENTED_SOURCE,
        ),
    )


def _source_data_contract_requirement(options: Mapping[str, Any]) -> InterpretationRequirement | None:
    return _requirement_for_kind(_requirements(options), InterpretationKind.SOURCE_DATA_CONTRACT)


def resolved_source_data_contract_fields(requirement: InterpretationRequirement) -> tuple[str, ...] | None:
    """Return the field set bound by coherent resolved contract evidence."""
    if not resolved_review_evidence_is_coherent(requirement, InterpretationKind.SOURCE_DATA_CONTRACT):
        return None
    accepted_value = requirement["accepted_value"]
    if accepted_value is None:
        return None
    fields = parse_source_data_contract_accepted_fields(accepted_value)
    if requirement["accepted_artifact_hash"] != source_data_contract_artifact_hash(fields):
        return None
    return fields


@observation_boundary(
    tier=3,
    source="a source options schema mapping persisted in composer state, whose guaranteed_fields value "
    "may have been authored by the planner or stamped by source_data_contract resolution",
    source_param="options",
    suppresses=("R5",),
    invariant="returns a frozen string set only for an observed schema with an explicit list/tuple of "
    "string guaranteed_fields; every absent, malformed, or non-observed shape returns None and never raises",
)
def _observed_source_guaranteed_fields(options: Mapping[str, Any]) -> frozenset[str] | None:
    schema_key = "schema" if "schema" in options else ("schema_config" if "schema_config" in options else None)
    if schema_key is None:
        return None
    raw_schema = options[schema_key]
    if not isinstance(raw_schema, Mapping):
        return None
    mode = raw_schema["mode"] if "mode" in raw_schema else None
    if mode != "observed" or "guaranteed_fields" not in raw_schema:
        return None
    raw_fields = raw_schema["guaranteed_fields"]
    if not isinstance(raw_fields, (list, tuple)) or not all(isinstance(field, str) for field in raw_fields):
        return None
    return frozenset(raw_fields)


def _source_data_contract_evidence_is_current(
    source: SourceSpec,
    requirement: InterpretationRequirement,
) -> bool:
    acknowledged_fields = resolved_source_data_contract_fields(requirement)
    guaranteed_fields = _observed_source_guaranteed_fields(source.options)
    return acknowledged_fields is not None and guaranteed_fields is not None and frozenset(acknowledged_fields) <= guaranteed_fields


def current_source_data_contract_demand(
    state: CompositionState, source_name: str, *, validation: ValidationSummary | None = None
) -> tuple[str, ...]:
    """Requirement-aware demand backtrace for one source.

    The single derivation shared by the pending-site enumerator, the
    event-writer boundary, and the resolve arm (``sessions/service.py``), so
    the card, its dedup identity, and the resolution stamp cannot diverge on
    what the pipeline demands. Strips a previously ACKNOWLEDGED field set
    (parsed from the resolved requirement's ``accepted_value``) before
    recomputing, so a demand-set change after acknowledgement is measured
    against the graph rather than against the stamp the previous answer
    produced. Returns ``()`` for ineligible sources: an LLM-authored bound
    blob (``source_authoring`` present — its content IS the run's data and
    the invented_source/auto-declare flow owns it), a missing source, or a
    source that cannot carry a guarantee stamp.
    """
    source = state.sources[source_name] if source_name in state.sources else None
    if source is None or SOURCE_AUTHORING_KEY in source.options:
        return ()
    requirement = _source_data_contract_requirement(source.options)
    disregard: frozenset[str] = frozenset()
    if (
        requirement is not None
        and requirement["status"] == "resolved"
        and resolved_review_evidence_is_coherent(requirement, InterpretationKind.SOURCE_DATA_CONTRACT)
        and requirement["accepted_value"] is not None
    ):
        acknowledged = source_data_contract_fields_for_demand_recompute(
            requirement["accepted_value"],
            requirement["accepted_artifact_hash"],
        )
        disregard = frozenset(acknowledged)
    try:
        return backtraced_source_demand(state, source_name, disregard_fields=disregard, validation=validation)
    except SourceDemandAnalysisLimitError as exc:
        raise InterpretationReviewCapacityError(
            "source data-contract demand exceeds the bounded analysis limit",
            component_id=source_component_id(source_name),
            component_type="source",
            kind=InterpretationKind.SOURCE_DATA_CONTRACT,
        ) from exc


def _pending_source_data_contract_sites(
    state: CompositionState, *, validation: ValidationSummary | None = None
) -> tuple[InterpretationReviewSite, ...]:
    """Enumerate unacknowledged (or drifted) data-contract sites per source.

    Derived, not staged (elspeth-da68332faf work item 2): the site exists
    exactly while the graph demands fields from a not-preflight-checkable
    source that no current acknowledgement covers — whether the demand
    existed at bind time or arose later from a node mutation. Mirrors the
    ``_pending_source_sites`` drift posture for invented_source: a resolved
    requirement is clean ONLY while its accepted artifact (here the
    acknowledged contract version, consequence, and FIELD SET, bound by
    ``source_data_contract_artifact_hash``)
    still matches the current demand; a demand-set change falls through to a
    pending site, re-opening the card. A demand that shrinks to EMPTY closes
    the site without re-asking: there is nothing left to acknowledge, and
    the standing stamp remains the user's own recorded promise. Independently,
    a resolved row whose evidence is incoherent or whose source no longer
    carries the acknowledged guarantee always emits a blocking integrity site,
    even when the current graph has no remaining demand. With no live demand,
    that site is fail-closed state-integrity evidence rather than a new user-
    resolvable acknowledgement card.
    """
    sites: list[InterpretationReviewSite] = []
    for source_name, source in state.sources.items():
        if SOURCE_AUTHORING_KEY in source.options:
            continue
        requirement = _source_data_contract_requirement(source.options)
        if (
            requirement is not None
            and requirement["status"] == "resolved"
            and not _source_data_contract_evidence_is_current(source, requirement)
        ):
            sites.append(
                InterpretationReviewSite(
                    component_id=source_component_id(source_name),
                    component_type="source",
                    user_term=requirement["user_term"].strip(),
                    kind=InterpretationKind.SOURCE_DATA_CONTRACT,
                )
            )
            continue
        demand = current_source_data_contract_demand(state, source_name, validation=validation)
        if not demand:
            continue
        if (
            requirement is not None
            and requirement["status"] == "resolved"
            and requirement["accepted_artifact_hash"] == source_data_contract_artifact_hash(demand)
        ):
            continue
        sites.append(
            InterpretationReviewSite(
                component_id=source_component_id(source_name),
                component_type="source",
                user_term=(requirement["user_term"].strip() if requirement is not None else SOURCE_DATA_CONTRACT_USER_TERM),
                kind=InterpretationKind.SOURCE_DATA_CONTRACT,
            )
        )
    return tuple(sites)


def _pending_node_sites(node: NodeSpec) -> tuple[InterpretationReviewSite, ...]:
    requirements = _requirements(node.options)
    if requirements is None:
        return ()
    sites: list[InterpretationReviewSite] = []
    for requirement in requirements:
        status = requirement["status"]
        if status == "pending":
            kind = InterpretationKind(requirement["kind"])
            if node.plugin != "llm" and kind is not InterpretationKind.PIPELINE_DECISION:
                continue
            if kind is InterpretationKind.SOURCE_DATA_CONTRACT:
                # Source-only kind: its sites derive from the graph demand in
                # _pending_source_data_contract_sites. A rogue node-staged row
                # must not mint a transform site no resolver arm can settle.
                continue
            sites.append(
                InterpretationReviewSite(
                    component_id=node.id,
                    component_type="transform",
                    user_term=requirement["user_term"].strip(),
                    kind=kind,
                )
            )
    return tuple(sites)


def _web_scrape_raw_fields(nodes: Sequence[NodeSpec]) -> frozenset[str]:
    fields: set[str] = set()
    for node in nodes:
        if node.plugin != "web_scrape":
            continue
        content_field = _node_str_option(node, "content_field")
        fingerprint_field = _node_str_option(node, "fingerprint_field")
        if content_field and content_field.strip():
            fields.add(content_field.strip())
        if fingerprint_field and fingerprint_field.strip():
            fields.add(fingerprint_field.strip())
    return frozenset(fields)


@trust_boundary(
    tier=3,
    source="NodeSpec.options['mapping'] / ['select_only'], untyped Mapping[str, Any] entries persisted "
    "on a field_mapper composer node and round-tripped through sessions.db storage, a composer LLM tool "
    "call, or YAML import",
    source_param="node",
    suppresses=("R5",),
    invariant="options['mapping'] must be a present, non-empty Mapping and each preserved field must be "
    "a genuine str->str pair; anything else contributes no preserved field. Non-raising and fail-safe in "
    "the review direction: a malformed mapping yields a SMALLER preserved-field set, which means the "
    "web-scrape raw fields read as NOT preserved and the cleanup review site is still emitted. Malformed "
    "options can therefore only ADD a required review, never suppress one.",
    non_raising=True,
)
def _missing_raw_html_cleanup_review_sites(
    node: NodeSpec,
    *,
    web_scrape_raw_fields: frozenset[str],
) -> tuple[InterpretationReviewSite, ...]:
    """Return the required review site for unreviewed web-scrape field cleanup."""
    if not web_scrape_raw_fields:
        return ()
    if node.plugin != "field_mapper":
        return ()
    requirements = _requirements(node.options)
    if _raw_html_cleanup_requirement(requirements) is not None:
        return ()
    if "select_only" not in node.options or node.options["select_only"] is not True:
        return ()
    mapping = node.options["mapping"] if "mapping" in node.options else None
    if not isinstance(mapping, Mapping) or not mapping:
        return ()
    preserved_fields = {
        field_name
        for source_field, target_field in mapping.items()
        if isinstance(source_field, str) and isinstance(target_field, str)
        for field_name in (source_field.strip(), target_field.strip())
    }
    if any(field in preserved_fields for field in web_scrape_raw_fields):
        return ()
    return (
        InterpretationReviewSite(
            component_id=node.id,
            component_type="transform",
            user_term=RAW_HTML_CLEANUP_USER_TERM,
            kind=InterpretationKind.PIPELINE_DECISION,
        ),
    )


def _legacy_placeholder_sites(node: NodeSpec) -> tuple[InterpretationReviewSite, ...]:
    if node.plugin != "llm":
        return ()
    prompt_template = _node_str_option(node, "prompt_template")
    if prompt_template is None:
        return ()
    return tuple(
        InterpretationReviewSite(
            component_id=node.id,
            component_type="transform",
            user_term=term,
            kind=InterpretationKind.VAGUE_TERM,
        )
        for term in _legacy_terms(prompt_template)
    )


def _missing_prompt_template_review_sites(node: NodeSpec) -> tuple[InterpretationReviewSite, ...]:
    """Enumerate prompt-template review debt on an LLM node as pending sites.

    A node with no ``llm_prompt_template`` requirement, or with a pending one,
    is a site. A RESOLVED review is not. :func:`interpretation_sites` hands
    over a node whose unfit approvals are open already, and the materializer
    (:func:`_validate_prompt_template_review`) refuses any that is left.

    A present NON-TEXT ``prompt_template`` (an ``inline_content`` blob marker)
    enumerates no site: the card surfacer, event writer and resolver all read
    the option as text, so such a site could never become a card. LLM-authored
    blobs are refused in this field at wire time and at run admission, so a
    marker with no resolved review is user-verbatim content (ADR-034). A marker
    under an approval of another text is open like any other unfit approval.
    """
    if node.plugin != "llm":
        return ()
    prompt_template = _node_str_option(node, "prompt_template")
    surface = multi_query_prompt_surface_from_options(node.options)
    # A query falling back to a node-level file is the non-text case above:
    # the surface exists only so the anchor covers it, not to stage a site.
    if not prompt_template and (surface is None or surface.node_prompt_file is not None):
        return ()
    requirement = _prompt_template_review_requirement(node.options)
    if requirement is None:
        return (
            InterpretationReviewSite(
                component_id=node.id,
                component_type="transform",
                user_term=f"llm_prompt_template:{node.id}",
                kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
            ),
        )
    if requirement["status"] == "resolved":
        return ()
    return (
        InterpretationReviewSite(
            component_id=node.id,
            component_type="transform",
            user_term=_requirement_user_term_or_default(requirement, "prompt_template"),
            kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
        ),
    )


def _missing_model_choice_review_sites(node: NodeSpec) -> tuple[InterpretationReviewSite, ...]:
    """Enumerate an unreviewed model choice as a pending review site.

    Parallel to :func:`_missing_prompt_template_review_sites` for the
    ``llm_model_choice`` review kind. The mutation-time auto-stager
    (:func:`_options_with_default_model_choice_review`) catches new
    option changes. Together the stager and this check guarantee
    that no LLM node with a non-empty ``options.model`` ever reaches a
    runnable state without a surfaced model-choice review.
    """
    if node.plugin != "llm":
        return ()
    # A non-text model (a blob marker) reads as absent and enumerates no site,
    # for the reasons given on :func:`_missing_prompt_template_review_sites`;
    # a marker under a resolved review is refused by the materializer as drift.
    model = _node_str_option(node, "model")
    if not model:
        return ()
    requirement = _model_choice_review_requirement(node.options)
    if requirement is None:
        return (
            InterpretationReviewSite(
                component_id=node.id,
                component_type="transform",
                user_term=f"llm_model_choice:{node.id}",
                kind=InterpretationKind.LLM_MODEL_CHOICE,
            ),
        )
    if requirement["status"] == "resolved":
        return ()
    return (
        InterpretationReviewSite(
            component_id=node.id,
            component_type="transform",
            user_term=_requirement_user_term_or_default(requirement, "model"),
            kind=InterpretationKind.LLM_MODEL_CHOICE,
        ),
    )


def _requirement_user_term_or_default(requirement: InterpretationRequirement | None, default: str) -> str:
    if requirement is None:
        return default
    return requirement["user_term"].strip()


def _requirements_by_id(options: Mapping[str, Any]) -> dict[str, InterpretationRequirement]:
    requirements = _requirements(options)
    if requirements is None:
        return {}
    by_id: dict[str, InterpretationRequirement] = {}
    for requirement in requirements:
        requirement_id = requirement["id"]
        if requirement_id in by_id:
            raise ValueError(f"duplicate interpretation requirement id {requirement_id!r}")
        by_id[requirement_id] = requirement
    return by_id


@trust_boundary(
    tier=3,
    source="NodeSpec.options['interpretation_requirements'] / SourceSpec.options['interpretation_requirements'], "
    "an untyped Mapping[str, Any] entry persisted on composer state and round-tripped through sessions.db "
    "storage, a composer LLM tool call, or YAML import",
    source_param="options",
    suppresses=("R5",),
    invariant="raises TypeError on a non-list value or a non-mapping list item; delegates per-item field "
    "validation to _coerce_requirement, itself a separately-declared boundary",
    test_ref="tests/unit/web/test_interpretation_state.py::test_requirements_rejects_non_list_value",
    test_fingerprint="c545bfa9b28f31378cf25bc76e022cd8d17239dedbf922fb4b36892b1e60a4c7",
)
def _requirements(options: Mapping[str, Any]) -> tuple[InterpretationRequirement, ...] | None:
    if INTERPRETATION_REQUIREMENTS_KEY not in options:
        return None
    value = options[INTERPRETATION_REQUIREMENTS_KEY]
    if not isinstance(value, (tuple, list)):
        raise TypeError("interpretation_requirements must be a list")
    requirements: list[InterpretationRequirement] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise TypeError("interpretation requirement entries must be mappings")
        requirements.append(_coerce_requirement(item))
    return tuple(requirements)


def parse_interpretation_requirements(
    options: Mapping[str, Any], *, refusal: type[ValueError] | None = None
) -> tuple[InterpretationRequirement, ...] | None:
    """Public validated accessor for ``options.interpretation_requirements``.

    Returns ``None`` when the key is absent; otherwise every row is
    coerced through the same per-field validation this module applies before
    enumerating review sites (``KeyError`` / ``TypeError`` / ``ValueError``
    on any malformed row). External writers that need to read requirement
    rows they did not stage (e.g. the YAML import route surfacing pending
    review events, elspeth-ae5160c3cb) MUST come through here rather than
    hand-walking the raw list, so a row that this module would reject at the
    run gate can never be silently half-read upstream.
    """
    try:
        return _requirements(options)
    except (KeyError, ValueError, TypeError) as exc:
        if refusal is None:
            raise
        raise refusal("Invalid stored interpretation requirements") from exc


@trust_boundary(
    tier=3,
    source="one interpretation_requirements list item: an untyped Mapping[str, Any] item extracted by "
    "_requirements from composer state (NodeSpec.options / SourceSpec.options) round-tripped through "
    "sessions.db storage, a composer LLM tool call, or YAML import",
    source_param="value",
    suppresses=("R5",),
    invariant="raises TypeError/ValueError on any malformed field (id, user_term, status, kind, "
    "accepted_value, accepted_artifact_hash, resolved_prompt_template_hash, draft, event_id) and "
    "constructs the owned InterpretationRequirement TypedDict only from validated fields; never "
    "substitutes a default for a present-but-malformed field",
    test_ref="tests/unit/web/test_interpretation_state.py::test_coerce_requirement_rejects_non_string_id",
    test_fingerprint="b1707a07d542960abbfdee200a95198c176e4132cd9e14fe0800bddb4298ae2b",
)
def _coerce_requirement(value: Mapping[str, Any]) -> InterpretationRequirement:
    requirement_id = value["id"]
    user_term = value["user_term"]
    status = value["status"]
    if not isinstance(requirement_id, str) or not requirement_id.strip():
        raise TypeError("interpretation requirement id must be a non-empty string")
    if not isinstance(user_term, str) or not user_term.strip():
        raise TypeError("interpretation requirement user_term must be a non-empty string")
    if status not in ("pending", "resolved"):
        raise ValueError(f"unknown interpretation requirement status {status!r}")
    kind_value = value["kind"]
    if not isinstance(kind_value, str):
        raise TypeError("interpretation requirement kind must be a string")
    try:
        kind = InterpretationKind(kind_value)
    except ValueError as exc:
        raise ValueError(f"unknown interpretation requirement kind {kind_value!r}") from exc
    accepted_value = value["accepted_value"]
    if status == "resolved" and not isinstance(accepted_value, str):
        raise TypeError("resolved interpretation requirement must carry accepted_value")
    if accepted_value is not None and not isinstance(accepted_value, str):
        raise TypeError("interpretation requirement accepted_value must be a string or None")
    accepted_artifact_hash = value["accepted_artifact_hash"]
    if accepted_artifact_hash is not None and not isinstance(accepted_artifact_hash, str):
        raise TypeError("interpretation requirement accepted_artifact_hash must be a string or None")
    resolved_prompt_template_hash = value["resolved_prompt_template_hash"]
    if resolved_prompt_template_hash is not None and not isinstance(resolved_prompt_template_hash, str):
        raise TypeError("interpretation requirement resolved_prompt_template_hash must be a string or None")
    draft = value["draft"]
    if draft is not None and not isinstance(draft, str):
        raise TypeError("interpretation requirement draft must be a string or None")
    event_id = value["event_id"]
    if event_id is not None and not isinstance(event_id, str):
        raise TypeError("interpretation requirement event_id must be a string or None")
    requirement = InterpretationRequirement(
        id=requirement_id,
        kind=kind.value,
        user_term=user_term,
        status=status,
        draft=draft,
        event_id=event_id,
        accepted_value=accepted_value,
        accepted_artifact_hash=accepted_artifact_hash,
        resolved_prompt_template_hash=resolved_prompt_template_hash,
    )
    if kind is InterpretationKind.SOURCE_DATA_CONTRACT and status == "resolved":
        automatic = value["settled_by_opt_out"]
        if type(automatic) is not bool:
            raise TypeError("A source contract must identify whether the session settled it automatically")
        requirement["settled_by_opt_out"] = automatic
    elif "settled_by_opt_out" in value:
        raise ValueError("Only a settled source contract can carry its settlement mode")
    if "display_title" in value:
        display_title = value["display_title"]
        if not isinstance(display_title, str) or not display_title.strip() or len(display_title) > DISPLAY_TITLE_MAX_LENGTH:
            raise TypeError(
                f"interpretation requirement display_title must be a non-empty string of at most {DISPLAY_TITLE_MAX_LENGTH} characters"
            )
        requirement["display_title"] = display_title
    if len(requirement) != len(value):
        raise ValueError("Unexpected interpretation requirement field")
    return requirement


@trust_boundary(
    tier=3,
    source="SourceSpec.options['source_authoring'], an untyped Mapping[str, Any] persisted on the "
    "composer state and round-tripped through sessions.db storage or YAML import",
    source_param="options",
    suppresses=("R5",),
    invariant="raises TypeError on any malformed field (modality/content_hash/review_event_id/"
    "resolved_kind shape) and ValueError on an unknown resolved_kind enum value; never substitutes "
    "a default for a present-but-malformed field",
    test_ref="tests/unit/web/test_interpretation_state.py::test_source_authoring_metadata_rejects_non_string_modality",
    test_fingerprint="9c397610a6013437a0ba59a8e4f6fc8a53dfd24925a29b3f84e4f9b99b1b0f4e",
)
def _source_authoring_metadata(options: Mapping[str, Any]) -> SourceAuthoringMetadata | None:
    if SOURCE_AUTHORING_KEY not in options:
        return None
    value = options[SOURCE_AUTHORING_KEY]
    if not isinstance(value, Mapping):
        raise TypeError("source_authoring must be a mapping")
    modality = value["modality"]
    content_hash = value["content_hash"]
    if not isinstance(modality, str) or not modality:
        raise TypeError("source_authoring.modality must be a non-empty string")
    if not _is_llm_authored_modality(modality):
        raise ValueError("source_authoring requires an authored source")
    if not is_lower_sha256_hex(content_hash):
        raise TypeError("source_authoring.content_hash must be a lowercase SHA-256 digest")
    review_event_id = value["review_event_id"]
    resolved_kind = value["resolved_kind"]
    if review_event_id is not None and not isinstance(review_event_id, str):
        raise TypeError("source_authoring.review_event_id must be a string or None")
    if resolved_kind is not None:
        if not isinstance(resolved_kind, str):
            raise TypeError("source_authoring.resolved_kind must be a string or None")
        InterpretationKind(resolved_kind)
    return SourceAuthoringMetadata(
        modality=modality,
        content_hash=content_hash,
        review_event_id=review_event_id,
        resolved_kind=resolved_kind,
    )


def _is_llm_authored_modality(modality: str) -> bool:
    try:
        creation_modality = CreationModality(modality)
    except ValueError as exc:
        raise ValueError(f"unknown source authoring modality {modality!r}") from exc
    return creation_modality.requires_llm_provenance()


def _requirement_for_kind(
    requirements: Sequence[InterpretationRequirement] | None,
    kind: InterpretationKind,
) -> InterpretationRequirement | None:
    if requirements is None:
        return None
    matching = tuple(requirement for requirement in requirements if InterpretationKind(requirement["kind"]) is kind)
    if len(matching) > 1:
        raise ValueError(f"multiple interpretation requirements for kind {kind.value!r}")
    return matching[0] if matching else None


def _prompt_template_review_requirement(options: Mapping[str, Any]) -> InterpretationRequirement | None:
    return _requirement_for_kind(_requirements(options), InterpretationKind.LLM_PROMPT_TEMPLATE)


def _model_choice_review_requirement(options: Mapping[str, Any]) -> InterpretationRequirement | None:
    return _requirement_for_kind(_requirements(options), InterpretationKind.LLM_MODEL_CHOICE)


def _resolved_requirement_for_kind(
    requirements: Sequence[InterpretationRequirement] | None,
    kind: InterpretationKind,
) -> InterpretationRequirement | None:
    requirement = _requirement_for_kind(requirements, kind)
    if requirement is None or requirement["status"] != "resolved":
        return None
    return requirement


def _validate_prompt_template_review(node: NodeSpec, prompt_template: str | None) -> None:
    requirements = _requirements(node.options)
    resolved = _resolved_requirement_for_kind(requirements, InterpretationKind.LLM_PROMPT_TEMPLATE)
    if resolved is None:
        return
    # Structured nodes attest the prompt *skeleton*, not the substituted
    # text. The vague-term slot values are reviewed independently, so the
    # prompt-template review must be invariant under their resolution —
    # otherwise resolving a vague term (which rewrites the rendered prompt)
    # spuriously drifts a prompt-template review the operator already
    # approved. A genuine edit to a fixed text segment, or re-pointing a
    # slot to a different requirement, still changes the skeleton and drifts.
    # Multi-query nodes attest the whole prompt SURFACE (per-query templates,
    # system prompt, node-level template) — see
    # :func:`prompt_review_anchor_hash_from_options`.
    anchor_hash = prompt_review_anchor_hash_from_options(node.options)
    expected_hash = anchor_hash if anchor_hash is not None else stable_hash(prompt_template)
    stored_hash = resolved["resolved_prompt_template_hash"]
    if stored_hash != expected_hash:
        raise InterpretationReviewIntegrityError(
            f"llm node {node.id!r} prompt-template review hash drifted",
            component_id=node.id,
            component_type="transform",
            kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
        )


def _validate_model_choice_review(node: NodeSpec, model: str) -> None:
    """Tier-1 read guard — resolved model choice must still match options.model.

    If a previously accepted ``llm_model_choice`` review exists but the
    node's current ``options.model`` no longer hashes to the same value,
    something changed the model after acceptance — that violates the
    "every model choice surfaced to the user" contract and the audit
    trail can no longer attribute the run's model to a user decision.
    Crash rather than silently let a drifted choice through.
    """
    requirements = _requirements(node.options)
    resolved = _resolved_requirement_for_kind(requirements, InterpretationKind.LLM_MODEL_CHOICE)
    if resolved is None:
        return
    expected_hash = model_choice_artifact_hash(model)
    if (
        not resolved_review_evidence_is_coherent(resolved, InterpretationKind.LLM_MODEL_CHOICE)
        or resolved["resolved_prompt_template_hash"] != expected_hash
    ):
        raise InterpretationReviewIntegrityError(
            f"llm node {node.id!r} model-choice review hash drifted",
            component_id=node.id,
            component_type="transform",
            kind=InterpretationKind.LLM_MODEL_CHOICE,
        )


def pipeline_decision_artifact_hash(
    node: NodeSpec,
    state: CompositionState,
    *,
    user_term: str,
    graph: _OutputStreamGraph | None = None,
) -> str:
    """Canonical artifact hash for a pipeline-decision review.

    The hash domain is the *minimum* state projection that, if changed,
    would invalidate the prior review. Different decision kinds adjudicate
    different facts about the graph, so each one routes through its own
    projection helper. A whole-node hash would invalidate the review on
    unrelated edits (e.g. swapping the LLM model) — operationally noisy
    without auditability gain because the review's premise is unchanged.

    Both the write side (sessions/service when an interpretation-resolve
    event lands) and the read side (preflight materialisation) call this
    function so the hash is produced by exactly one piece of code.

    Adding a new pipeline-decision kind requires a registered helper —
    unknown user_terms raise rather than fall through to a permissive
    default.

    ``graph`` is the stream graph of ``state``, for a caller that judges
    many steps of one draft; without it the graph is built here.
    """

    normalized = user_term.strip()
    if normalized == PROMPT_SHIELD_USER_TERM:
        return _prompt_shield_artifact_hash(node, state, graph=graph)
    if normalized == RAW_HTML_CLEANUP_USER_TERM:
        return _raw_html_cleanup_artifact_hash(node, state.nodes)
    if normalized == WEB_SCRAPE_HTTP_IDENTITY_USER_TERM:
        return _web_scrape_http_identity_artifact_hash(node)
    if normalized == GATE_CONDITION_AUTHORED_USER_TERM:
        return _gate_condition_authored_artifact_hash(node)
    raise ValueError(f"pipeline_decision_artifact_hash: unknown pipeline_decision user_term {user_term!r}")


def _gate_condition_authored_artifact_hash(node: NodeSpec) -> str:
    """Material-scoped hash for the planner-authored gate-semantics review.

    The condition, route destinations and fork targets determine which rows
    go where. The review also binds ``on_error`` because it determines whether
    unroutable rows reach an output. Only ``options`` stays outside the review.

    Route insertion order is NOT material — ``stable_hash`` canonicalises the
    mapping by key, so re-ordering the routes cannot drift an accepted review.
    """

    if node.node_type != "gate":
        raise ValueError(f"pipeline_decision_artifact_hash: gate_condition_authored requires a gate node, got {node.node_type!r}")
    return stable_hash(_gate_condition_authored_matter(node))


class _GateDecisionMatter(TypedDict):
    review_kind: Literal["gate_condition_authored"]
    gate_node_id: str
    condition: str | None
    routes: dict[str, str] | None
    fork_to: list[str] | None
    on_error: str | None


class _WebRequestIdentityMatter(TypedDict):
    review_kind: Literal["web_scrape_http_identity"]
    node_id: str
    abuse_contact: str
    scraping_reason: str
    allowed_hosts: str | tuple[str, ...]
    address: str | None
    address_field: str | None
    allowed_origins: tuple[str, ...]
    method: str
    body_fields: tuple[tuple[str, str], ...]
    query: tuple[tuple[str, str], ...]
    query_fields: tuple[tuple[str, str], ...]
    header_names: tuple[str, ...]
    headers_hash: str
    header_fields: tuple[tuple[str, str], ...]
    pagination: tuple[tuple[str, str], ...]


class _PromptShieldMatter(TypedDict):
    review_kind: Literal["prompt_shield_recommendation"]
    llm_node_id: str
    upstream_paths: list[list[tuple[str, str | None]]]
    read_fields: list[tuple[str, str]]
    shielding_steps: list[str]
    sources: list[tuple[str, str, str]]
    whole_row: bool
    merge_order: list[tuple[str, tuple[str, ...], list[str | None]]]


def _gate_condition_authored_matter(node: NodeSpec) -> _GateDecisionMatter:
    return {
        "review_kind": "gate_condition_authored",
        "gate_node_id": node.id,
        "on_error": node.on_error,
        "condition": node.condition,
        "routes": dict(node.routes) if node.routes is not None else None,
        "fork_to": list(node.fork_to) if node.fork_to is not None else None,
    }


def _web_request_string_pairs(node: NodeSpec, key: str) -> tuple[tuple[str, str], ...]:
    value = node.options[key] if key in node.options else {}
    if not isinstance(value, Mapping) or not all(isinstance(name, str) and isinstance(item, str) for name, item in value.items()):
        raise ValueError(f"pipeline_decision_artifact_hash: web_scrape_http_identity requires options.{key} to map text to text")
    return tuple(sorted(value.items()))


def _web_request_optional_text(node: NodeSpec, key: str) -> str | None:
    value = node.options[key] if key in node.options else None
    if value is not None and not isinstance(value, str):
        raise ValueError(f"pipeline_decision_artifact_hash: web_scrape_http_identity requires options.{key} to be text")
    return value


@trust_boundary(
    tier=3,
    source="node.options, an untyped Mapping[str, Any] persisted on the composer node and round-tripped "
    "through sessions.db storage; request-shaping options and options.http are parsed here — node's "
    "other typed fields are nominal ELSPETH-owned data, not part of this boundary",
    source_param="node",
    suppresses=("R5",),
    invariant="raises ValueError when any request-shaping option has the wrong container or value type, "
    "or when required HTTP identity fields are missing; defaults only documented absent options and "
    "never substitutes a default for a present-but-malformed field",
    test_ref="tests/unit/web/test_interpretation_state.py::test_web_scrape_http_identity_artifact_hash_rejects_malformed_http_mapping",
    test_fingerprint="e78273a816e376e45a84a7978a02212f6a467c3542bcc791c68c6cff17023abc",
)
def _web_scrape_http_identity_matter(node: NodeSpec) -> _WebRequestIdentityMatter:
    """What the web_scrape HTTP identity review is about."""

    if node.plugin != "web_scrape":
        raise ValueError(f"pipeline_decision_artifact_hash: web_scrape_http_identity requires a web_scrape node, got {node.plugin!r}")
    http = node.options["http"] if "http" in node.options else None
    if not isinstance(http, Mapping):
        raise ValueError("pipeline_decision_artifact_hash: web_scrape_http_identity requires options.http")
    abuse_contact = http["abuse_contact"] if "abuse_contact" in http else None
    scraping_reason = http["scraping_reason"] if "scraping_reason" in http else None
    allowed_hosts = http["allowed_hosts"] if "allowed_hosts" in http else "public_only"
    if not isinstance(abuse_contact, str) or not abuse_contact.strip():
        raise ValueError("pipeline_decision_artifact_hash: web_scrape_http_identity requires http.abuse_contact")
    if not isinstance(scraping_reason, str) or not scraping_reason.strip():
        raise ValueError("pipeline_decision_artifact_hash: web_scrape_http_identity requires http.scraping_reason")
    if isinstance(allowed_hosts, (list, tuple)):
        if not allowed_hosts:
            raise DecisionValuesMissingError(component_id=node.id, missing="allowed hosts for its web requests")
        valid_hosts = all(isinstance(host, str) for host in allowed_hosts)
        allowed_hosts = tuple(allowed_hosts)
    else:
        valid_hosts = isinstance(allowed_hosts, str) and allowed_hosts in ("public_only", "allow_private")
    if not valid_hosts:
        raise DecisionValuesMissingError(
            component_id=node.id,
            missing="allowed hosts for its web requests",
            refusal=(
                f"Step {node.id!r} has an invalid allowed_hosts value. Use public_only, allow_private or a non-empty list of CIDR strings."
            ),
        )
    allowed_origins = http["allowed_origins"] if "allowed_origins" in http else ()
    if not isinstance(allowed_origins, (list, tuple)) or not all(isinstance(origin, str) for origin in allowed_origins):
        raise ValueError("pipeline_decision_artifact_hash: web_scrape_http_identity requires http.allowed_origins to be text entries")
    paging = deep_thaw(node.options["pagination"]) if "pagination" in node.options else None
    if paging is not None and (not isinstance(paging, dict) or not all(isinstance(name, str) for name in paging)):
        raise ValueError("pipeline_decision_artifact_hash: web_scrape_http_identity requires options.pagination to be a mapping")
    return {
        "review_kind": "web_scrape_http_identity",
        "node_id": node.id,
        "abuse_contact": abuse_contact,
        "scraping_reason": scraping_reason,
        "allowed_hosts": allowed_hosts,
        "address": _web_request_optional_text(node, "url"),
        "address_field": _web_request_optional_text(node, "url_field"),
        "allowed_origins": tuple(sorted(allowed_origins)),
        "method": _web_request_optional_text(node, "method") or "GET",
        "body_fields": tuple(
            (key, value)
            for key in ("request_json_field", "request_form_field", "request_multipart_field")
            if (value := _web_request_optional_text(node, key)) is not None
        ),
        "query": _web_request_string_pairs(node, "query"),
        "query_fields": _web_request_string_pairs(node, "query_fields"),
        "header_names": tuple(name for name, _value in _web_request_string_pairs(node, "headers")),
        # A changed value asks again; the card shows the names only.
        "headers_hash": stable_hash(dict(_web_request_string_pairs(node, "headers"))),
        "header_fields": _web_request_string_pairs(node, "header_fields"),
        "pagination": tuple((name, json.dumps(value, sort_keys=True)) for name, value in sorted((paging or {}).items())),
    }


def _web_scrape_http_identity_artifact_hash(node: NodeSpec) -> str:
    """Material-scoped hash for the web_scrape HTTP identity review."""
    return stable_hash(_web_scrape_http_identity_matter(node))


def _prompt_shield_matter(node: NodeSpec, state: CompositionState, *, graph: _OutputStreamGraph | None = None) -> _PromptShieldMatter:
    """What the prompt-shield review is about; see :func:`_prompt_shield_artifact_hash`."""
    stream_graph = _output_stream_graph(state.nodes, state.sources) if graph is None else graph
    return _shield_matter_from_walk(node, state, stream_graph, _shield_upstream(node, stream_graph))


def _shield_read_fields(node: NodeSpec) -> list[tuple[str, str]]:
    """Review the columns read, independent of query labels, aliases and order."""
    if node.plugin == "azure_content_understanding":
        return [("Document", _node_str_option(node, "source_field") or "")]
    options = node.options
    declared = options["required_input_fields"] if "required_input_fields" in options else ()
    fields = {("Text", field) for field in declared if isinstance(field, str)} if isinstance(declared, (list, tuple)) else set()
    if "queries" in options:
        for _, query in _well_formed_query_entries(options["queries"]):
            inputs = query["input_fields"] if "input_fields" in query else None
            if isinstance(inputs, Mapping):
                fields.update(("Query", field) for field in inputs.values() if isinstance(field, str))
    images = options["image_inputs"] if "image_inputs" in options else ()
    if isinstance(images, (tuple, list)):
        for image in images:
            if isinstance(image, Mapping):
                for key, label in (("field", "Image"), ("format_field", "Image format")):
                    if key in image and isinstance(image[key], str):
                        fields.add((label, image[key]))
    return sorted(fields)


def _shield_matter_from_walk(node: NodeSpec, state: CompositionState, graph: _OutputStreamGraph, walk: _ShieldWalk) -> _PromptShieldMatter:
    declared = node.options["required_input_fields"] if "required_input_fields" in node.options else None
    return {
        "review_kind": "prompt_shield_recommendation",
        "llm_node_id": node.id,
        "read_fields": _shield_read_fields(node),
        "whole_row": node.plugin != "azure_content_understanding" and isinstance(declared, (list, tuple)) and not declared,
        "upstream_paths": _prompt_shield_upstream_paths(node, walk),
        "shielding_steps": sorted(walk.shielding_steps),
        "sources": sorted(
            (step_id, name, state.sources[name].plugin) for step_id in walk.inputs for name in sources_into(walk.steps[step_id], graph)
        ),
        # Branch identities and ordered producers are both material. Two
        # branches may come from one fork, so repeated producers stay repeated.
        "merge_order": [
            (
                step_id,
                tuple(_connection_name(name) for name in _coalesce_branch_names(walk.steps[step_id].branches)),
                [way.id if way is not None else None for way in walk.inputs[step_id]],
            )
            for step_id in sorted(walk.inputs)
            if walk.steps[step_id].node_type == "coalesce"
        ],
    }


def _prompt_shield_artifact_hash(node: NodeSpec, state: CompositionState, *, graph: _OutputStreamGraph | None = None) -> str:
    """Bind the decision to who feeds this LLM, up to each source or shield.

    Step ids, plugins, links, shield identity, source names and coalesce order
    and declared inputs are material. Shield settings and presentation are excluded.
    """
    return stable_hash(_prompt_shield_matter(node, state, graph=graph))


DecisionFactName = Literal[
    "condition",
    "route",
    "fork_to",
    "on_error",
    "abuse_contact",
    "scraping_reason",
    "allowed_hosts",
    "request",
    "llm_step",
    "shield_risk",
    "whole_row",
    "model_input",
    "step_before",
    "shield_before",
    "shield_field",
    "shield_scope",
    "source_before",
    "branch_order",
    "mapping",
    "select_only",
    "removed_field",
]


@final
@dataclass(frozen=True, slots=True)
class DecisionFact:
    """One value a decision is about, as it stands in the draft."""

    name: DecisionFactName
    value: str
    label: str | None = None
    feeds: tuple[str, ...] = ()


def _shield_field_facts(step: NodeSpec) -> tuple[DecisionFact, ...]:
    fields = declared_control_scan_scopes(step)
    if fields == "all":
        return (DecisionFact("shield_scope", "every field", step.id),)
    if not fields:
        return (DecisionFact("shield_scope", "The shield needs at least one field to run.", step.id),)
    return tuple(DecisionFact("shield_field", field, step.id) for field in fields)


def _web_request_facts(identity: _WebRequestIdentityMatter) -> tuple[DecisionFact, ...]:
    """One line for each setting that shapes the request; ``label`` is the setting."""
    settings: tuple[tuple[str, str | tuple[str | tuple[str, str], ...] | None], ...] = (
        ("address", identity["address"]),
        ("address_field", identity["address_field"]),
        ("allowed_origins", identity["allowed_origins"]),
        ("method", identity["method"]),
        ("body_fields", identity["body_fields"]),
        ("query", identity["query"]),
        ("query_fields", identity["query_fields"]),
        ("header_names", identity["header_names"]),
        ("header_fields", identity["header_fields"]),
        ("pagination", identity["pagination"]),
    )
    return tuple(
        DecisionFact("request", item if isinstance(item, str) else f"{item[0]}: {item[1]}", label)
        for label, value in settings
        for item in ((value,) if isinstance(value, str) else value or ())
    )


class DecisionValuesMissingError(ValueError):
    """A step does not state the values its open decision is about.

    ``missing`` names them in words for the user. Such a decision has nothing
    to show, so it can be neither displayed as complete nor accepted.
    """

    def __init__(self, *, component_id: str, missing: str, refusal: str | None = None) -> None:
        super().__init__(refusal if refusal is not None else f"step {component_id!r} has no {missing}")
        self.component_id = component_id
        self.missing = missing
        self.refusal = refusal


def pipeline_decision_facts(
    node: NodeSpec,
    state: CompositionState,
    *,
    user_term: str,
    graph: _OutputStreamGraph | None = None,
) -> tuple[DecisionFact, ...]:
    """The values a standing decision binds, read from the same matter its hash is made of.

    The card shows them and the accept route asks for them, so a card can be
    accepted only when it had every value to show. Raises
    :class:`DecisionValuesMissingError` when the step does not state them.
    """
    if user_term == GATE_CONDITION_AUTHORED_USER_TERM:
        gate = _gate_condition_authored_matter(node)
        if gate["condition"] is None or not gate["condition"].strip():
            raise DecisionValuesMissingError(component_id=node.id, missing="condition")
        if not gate["routes"]:
            raise DecisionValuesMissingError(component_id=node.id, missing="routes for its rows")
        if gate["on_error"] is None or not gate["on_error"].strip():
            raise DecisionValuesMissingError(component_id=node.id, missing="place for the rows it cannot route (on_error)")
        return (
            DecisionFact("condition", gate["condition"]),
            *(DecisionFact("route", target, label) for label, target in sorted(gate["routes"].items())),
            *(DecisionFact("fork_to", target) for target in gate["fork_to"] or ()),
            DecisionFact("on_error", gate["on_error"]),
        )
    if user_term == WEB_SCRAPE_HTTP_IDENTITY_USER_TERM:
        try:
            identity = _web_scrape_http_identity_matter(node)
        except DecisionValuesMissingError:
            raise
        except ValueError as exc:
            raise DecisionValuesMissingError(component_id=node.id, missing="contact address and reason for its web requests") from exc
        allowed_hosts = identity["allowed_hosts"]
        hosts = (allowed_hosts,) if isinstance(allowed_hosts, str) else allowed_hosts
        return (
            DecisionFact("abuse_contact", identity["abuse_contact"]),
            DecisionFact("scraping_reason", identity["scraping_reason"]),
            *(DecisionFact("allowed_hosts", host) for host in hosts),
            *_web_request_facts(identity),
        )
    if user_term == PROMPT_SHIELD_USER_TERM:
        stream_graph = _output_stream_graph(state.nodes, state.sources) if graph is None else graph
        walk = _shield_upstream(node, stream_graph)
        shield = _shield_matter_from_walk(node, state, stream_graph, walk)
        detail = _shield_scope_detail(walk)
        # A fork can feed several steps, or feed one join on several branches.
        feeds: dict[str, set[str]] = defaultdict(set)
        for consumer, ways in walk.inputs.items():
            for producer in ways:
                if producer is not None:
                    feeds[producer.id].add(consumer)
        return (
            DecisionFact("llm_step", shield["llm_node_id"]),
            DecisionFact("shield_risk", _shield_risk(_shield_subject(node, walk))),
            *((DecisionFact("whole_row", "All columns"),) if shield["whole_row"] else ()),
            *(DecisionFact("model_input", field, label) for label, field in shield["read_fields"]),
            *(
                DecisionFact(
                    "shield_before" if step_id in walk.shielding_steps else "step_before",
                    step_id,
                    walk.steps[step_id].plugin,
                    feeds=tuple(sorted(feeds[step_id])),
                )
                for step_id in sorted(feeds)
            ),
            *(fact for step_id in shield["shielding_steps"] for fact in _shield_field_facts(walk.steps[step_id])),
            *((DecisionFact("shield_scope", detail, ", ".join(shield["shielding_steps"])),) if detail else ()),
            *(DecisionFact("source_before", name, step_id) for step_id, name, _ in shield["sources"]),
            *(
                DecisionFact(
                    "branch_order",
                    # A branch of an unfinished draft may have no producer or several, so the two lists are not paired.
                    # Names are written as JSON text: no name can end its own quotes or start a line.
                    f"{', then '.join(json.dumps(name, ensure_ascii=False) for name in names) or 'no branch'} (fed by "
                    f"{', then '.join('no step' if way is None else json.dumps(way, ensure_ascii=False) for way in ways)})",
                    step_id,
                )
                for step_id, names, ways in shield["merge_order"]
            ),
        )
    if user_term == RAW_HTML_CLEANUP_USER_TERM:
        try:
            validate_pipeline_decision_node_semantics(
                node=node, all_nodes=state.nodes, user_term=user_term, draft=None, context="cleanup review"
            )
        except _RawFieldsPreservedError as exc:
            raise DecisionValuesMissingError(component_id=node.id, missing="valid cleanup mapping", refusal=exc.refusal) from exc
        except ValueError as exc:
            raise DecisionValuesMissingError(component_id=node.id, missing="valid cleanup mapping") from exc
        return (
            DecisionFact("select_only", "Yes" if node.options["select_only"] else "No"),
            *(DecisionFact("mapping", target, source) for source, target in sorted(node.options["mapping"].items())),
            *(DecisionFact("removed_field", field) for field in sorted(_web_scrape_raw_fields(state.nodes))),
        )
    raise ValueError(f"no decision has user_term {user_term!r}")


def _prompt_shield_upstream_paths(node: NodeSpec, walk: _ShieldWalk) -> list[list[tuple[str, str | None]]]:
    """Describe each link once; shared chains restart at their fork or join."""
    uses = Counter(way.id for ways in walk.inputs.values() for way in ways if way is not None)
    cuts = {step_id for step_id, ways in walk.inputs.items() if step_id == node.id or uses[step_id] > 1 or len(ways) > 1}
    paths: list[list[tuple[str, str | None]]] = []
    for start in cuts:
        for way in walk.inputs[start]:
            path = [] if start == node.id else [(start, walk.steps[start].plugin)]
            while way is not None:
                path.append((way.id, way.plugin))
                if way.id in cuts or way.id not in walk.inputs:
                    break
                [way] = walk.inputs[way.id]
            paths.append(path)
    return sorted(paths, key=lambda path: tuple((step_id, plugin or "") for step_id, plugin in path))


@trust_boundary(
    tier=3,
    source="node.options['mapping'], an untyped Mapping[str, Any] persisted on the composer node and "
    "round-tripped through sessions.db storage",
    source_param="node",
    suppresses=("R5",),
    invariant="raises ValueError when options['mapping'] is present but not a Mapping; an absent key "
    "defaults to {} (matching field_mapper's own FieldMapperConfig.mapping default_factory=dict), so "
    "only genuine absence — never a present-but-malformed shape — is treated as empty",
    test_ref="tests/unit/web/test_interpretation_state.py::test_raw_html_cleanup_artifact_hash_rejects_malformed_mapping_shape",
    test_fingerprint="92b3cd5feff4db8445cc652f50da44578206ac25d813b479c601ad314d9fb908",
)
def _raw_html_cleanup_artifact_hash(node: NodeSpec, all_nodes: Sequence[NodeSpec]) -> str:
    """Material-scoped hash for the raw-html cleanup review.

    The review accepts that this field_mapper drops the upstream web_scrape's
    raw content/fingerprint fields. The hash binds to:

    - this field_mapper's node id
    - its ``mapping`` and ``select_only`` flag (the topological adjudication)
    - the set of raw fields any upstream web_scrape exposes (so adding a new
      raw field upstream re-stages the review — that's a material change to
      what "drop the raw fields" means).

    ``schema.guaranteed_fields`` on the field_mapper itself is excluded —
    it's a downstream consequence of the mapping, not adjudication input.
    """

    upstream_raw_fields = sorted(_web_scrape_raw_fields(all_nodes))
    raw_mapping = node.options["mapping"] if "mapping" in node.options else None
    if raw_mapping is not None and not isinstance(raw_mapping, Mapping):
        raise ValueError(
            f"pipeline_decision_artifact_hash: raw_html_cleanup requires field_mapper.mapping to be a "
            f"mapping on node {node.id!r}, got {type(raw_mapping).__name__}"
        )
    mapping: dict[str, Any] = dict(raw_mapping) if raw_mapping is not None else {}
    select_only = "select_only" in node.options and node.options["select_only"] is True
    return stable_hash(
        {
            "review_kind": "raw_html_cleanup",
            "field_mapper_node_id": node.id,
            "mapping": mapping,
            "select_only": select_only,
            "upstream_web_scrape_raw_fields": upstream_raw_fields,
        }
    )


def _validate_pipeline_decision_review(node: NodeSpec, state: CompositionState) -> None:
    requirements = _requirements(node.options)
    resolved = _resolved_requirement_for_kind(requirements, InterpretationKind.PIPELINE_DECISION)
    if resolved is None:
        return
    # On a RESOLVED row, a node that no longer implements the approved decision
    # (or no longer yields its artifact at all) is drift of that review, the
    # same as a changed artifact hash. Both shared helpers raise a plain
    # ValueError for their staging-time callers, so the refusal is typed here,
    # message bytes unchanged.
    try:
        validate_pipeline_decision_node_semantics(
            node=node,
            all_nodes=state.nodes,
            user_term=resolved["user_term"],
            draft=resolved["draft"],
            context="interpretation_state",
        )
        expected_hash = pipeline_decision_artifact_hash(node, state, user_term=resolved["user_term"])
    except ValueError as exc:
        raise InterpretationReviewIntegrityError(
            str(exc),
            component_id=node.id,
            component_type="transform",
            kind=InterpretationKind.PIPELINE_DECISION,
        ) from exc
    if resolved["accepted_artifact_hash"] != expected_hash:
        raise InterpretationReviewIntegrityError(
            f"node {node.id!r} pipeline-decision review hash drifted",
            component_id=node.id,
            component_type="transform",
            kind=InterpretationKind.PIPELINE_DECISION,
        )


@trust_boundary(
    tier=3,
    source="NodeSpec.options['prompt_template_parts'], an untyped Mapping[str, Any] entry persisted on "
    "the composer node and round-tripped through sessions.db storage or a composer LLM tool call",
    source_param="options",
    suppresses=("R5",),
    invariant="raises TypeError/ValueError on any malformed part shape (non-list value, non-mapping "
    "item, unknown/missing kind, non-string text or requirement_id); never substitutes a default for a "
    "present-but-malformed field",
    test_ref="tests/unit/web/test_interpretation_state.py::test_prompt_parts_rejects_non_list_value",
    test_fingerprint="f336e86a56c756420ac391c350cbf8c1e9a768284669286d103a4575dcefcb2f",
)
def _prompt_parts(options: Mapping[str, Any]) -> tuple[PromptPart, ...] | None:
    value = options[PROMPT_TEMPLATE_PARTS_KEY] if PROMPT_TEMPLATE_PARTS_KEY in options else None
    if value is None:
        return None
    if not isinstance(value, (tuple, list)):
        raise TypeError("prompt_template_parts must be a list")
    parts: list[PromptPart] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise TypeError("prompt_template_parts entries must be mappings")
        kind = item["kind"]
        if kind == "text":
            text = item["text"]
            if not isinstance(text, str):
                raise TypeError("text prompt part requires string text")
            parts.append(PromptPart(kind="text", text=text))
        elif kind == "interpretation_ref":
            requirement_id = item["requirement_id"]
            if not isinstance(requirement_id, str) or not requirement_id:
                raise TypeError("interpretation_ref prompt part requires requirement_id")
            parts.append(PromptPart(kind="interpretation_ref", requirement_id=requirement_id))
        else:
            raise ValueError(f"unknown prompt_template_parts kind {kind!r}")
    return tuple(parts)


def prompt_structure_hash(parts: tuple[PromptPart, ...]) -> str:
    """Canonical hash of a prompt's *structure* — text segments and the
    requirement each interpretation slot references — independent of whether
    those slots are pending or resolved and of their accepted values.

    This is the attestation domain for the ``llm_prompt_template`` review: that
    review approves the LLM-authored prompt skeleton. The vague-term reviews
    approve the slot *values* separately. Anchoring the prompt-template review
    to this skeleton makes it invariant under interpretation resolution — so
    resolving a vague term (which rewrites the rendered ``prompt_template``)
    does not drift the prompt-template review, while a genuine edit to a fixed
    text segment or a re-pointed slot still does.

    The projection deliberately excludes requirement status and accepted_value:
    those belong to the vague-term reviews' own attestations.
    """
    skeleton: list[tuple[str, str]] = []
    for part in parts:
        kind = part["kind"]
        if kind == "text":
            skeleton.append(("text", part["text"]))
        elif kind == "interpretation_ref":
            skeleton.append(("interpretation_ref", part["requirement_id"]))
        else:
            raise ValueError(f"unknown prompt part kind {kind!r}")
    return stable_hash(skeleton)


def prompt_structure_hash_from_options(options: Mapping[str, Any]) -> str | None:
    """Skeleton hash for a node's prompt parts, or ``None`` for a legacy
    (no-parts) node. Single derivation shared by the resolve-time anchor and the
    execution-time drift guard so they cannot diverge."""
    parts = _prompt_parts(options)
    if parts is None:
        return None
    return prompt_structure_hash(parts)


# Attestation-domain tag hashed into every multi-query prompt-surface anchor so
# the anchor can never collide with a single-prompt ``stable_hash(prompt_template)``
# or a ``prompt_structure_hash`` skeleton, and so a future widening of the
# surface is a visible domain bump rather than a silent redefinition.
PROMPT_SURFACE_HASH_DOMAIN: Final[str] = "llm_prompt_surface/v2"
# The ``llm_draft`` wire field is bounded (``sessions/schemas.py``
# ``InterpretationEventResponse.llm_draft``: 8192 chars). Nothing on the write
# path checks it — the pending event row is a ``Text`` column — so an
# over-long draft is stored and then fails the READ projection, taking down
# ``GET /interpretations`` for the whole session. The review render therefore
# stays under this bound by per-text shortening and, when that cannot fit,
# whole-entry omission (``MultiQueryPromptSurface.render_for_review``). The
# ANCHOR always covers the complete texts — only the display is
# bounded, and every shortened or omitted template says so inline.
PROMPT_SURFACE_REVIEW_MAX_CHARS: Final[int] = 8000
# Inline marker that stands in for the cut tail of a shortened review text
# (``{cut}`` = how many chars are not shown). Shared by the multi-query
# per-text shortening and the single-prompt draft bound so every shortened
# review text reads the same way.
_PROMPT_REVIEW_SHORTENED_MARKER: Final[str] = " […{cut} more chars not shown; the review attests the full text]"
_PROMPT_SURFACE_TEMPLATE_DISPLAY_MIN_CHARS: Final[int] = 200
_PROMPT_SURFACE_NODE_TEMPLATE_USERS_PREFIX: Final[str] = "Node-level prompt_template, used by queries without their own template: "
_PROMPT_SURFACE_NODE_TEMPLATE_UNUSED_LINE: Final[str] = "Node-level prompt_template: not used (every query supplies its own template)."
_PROMPT_SURFACE_NODE_TEMPLATE_UNUSED_WITH_INVALID_LINE: Final[str] = "Node-level prompt_template: not used (no query falls back to it)."
_PROMPT_SURFACE_ORDERED_LINE: Final[str] = (
    "The queries run in the order below, and a field a query reads can be the answer of an earlier query."
)
_PROMPT_SURFACE_INVALID_QUERY_TEMPLATE_TEXT: Final[str] = "(template value is not text; plugin validation rejects this node)"


@dataclass(frozen=True, slots=True)
class InvalidQueryTemplate:
    """A query whose ``template`` is present but is not a string.

    Neither a template (nothing renders as prose) nor a fallback to the
    node-level ``prompt_template`` (the plugin's ``QueryDefinition`` schema
    rejects the node before any query runs). Carried as its own owned value in
    :attr:`MultiQueryPromptSurface.queries` so it can never be confused with a
    real template text or with the ``None`` fallback.
    """

    reason: Literal["not_text"] = "not_text"


@dataclass(frozen=True, slots=True)
class InheritedPromptFile:
    """Identity of a node-level prompt file that at least one query falls back to.

    The node-level ``prompt_template`` is an ``inline_content`` file marker,
    so its text is not in the options; the surface carries the marker
    identity instead (the bytes are bound by ``sha256``). Without it a
    multi-query node whose fallback is a file had no surface at all, its
    review anchor ignored every query, and an edit to another query's inline
    template left the review resolved.
    """

    blob_id: str
    sha256: str
    encoding: str


class QueryRequestAnchor(TypedDict):
    """The part of the review anchor that one query's request settings fill."""

    input_fields: list[tuple[str, str]] | None
    earlier_answers: NotRequired[list[tuple[str, str, str]]]


@dataclass(frozen=True, slots=True)
class QueryRequestSettings:
    """What one query sends besides its template.

    ``input_fields`` pairs each template variable with the row field behind
    it in declaration order. ``None`` stands for a present value that is not
    such a mapping. A further setting that decides what the model receives
    gets a field here, its place in :meth:`anchor_payload` and its line in
    :meth:`review_lines`.
    """

    input_fields: tuple[tuple[str, str], ...] | None
    # Field read, earlier query, and the output of that query behind the field.
    earlier_answers: tuple[tuple[str, str, str], ...] = ()

    def anchor_payload(self) -> QueryRequestAnchor:
        payload = QueryRequestAnchor(input_fields=None if self.input_fields is None else list(self.input_fields))
        if self.earlier_answers:
            payload["earlier_answers"] = list(self.earlier_answers)
        return payload

    def earlier_answer_lines(self, name: str) -> list[str]:
        return [
            f"Query {json.dumps(name, ensure_ascii=False)} reads {json.dumps(field, ensure_ascii=False)} "
            f"from query {json.dumps(producer, ensure_ascii=False)} ({output})."
            for field, producer, output in self.earlier_answers
        ]

    def review_lines(self, name: str) -> list[str]:
        if self.input_fields is None:
            return ["Reads: (input_fields does not map names to fields; plugin validation rejects this node)"]
        if not self.input_fields:
            return []
        # Names and fields are free text; JSON quoting keeps each inside its own place on the line.
        pairs = (f"row.{variable} = {json.dumps(field, ensure_ascii=False)}" for variable, field in self.input_fields)
        return ["Reads: " + ", ".join(pairs), *self.earlier_answer_lines(name)]


@dataclass(frozen=True, slots=True)
class MultiQueryPromptSurface:
    """The complete prompt surface a multi-query LLM node sends the model.

    Session 94f6f00c (2026-09-13): the ``llm_prompt_template`` review card and
    its anchor covered only the node-level ``prompt_template``. On a
    multi-query node every query may carry its own ``template`` override, in
    which case the node-level template never renders — the operator attested
    dead text while the per-query templates and the shared ``system_prompt``,
    the prompts that actually run, were never reviewed. This value is what the
    review approves for that node shape: the node-level template (with its
    skeleton when structured), the system prompt, and each query's override
    in authoring order: a ``str`` template, ``None`` (falls back to the
    node-level template), or :class:`InvalidQueryTemplate` (present but not
    text — neither rendered nor a node-level-template user).
    """

    node_prompt_template: str | None
    node_prompt_structure_hash: str | None
    system_prompt: str | None
    queries: tuple[tuple[str, str | InvalidQueryTemplate | None], ...]
    # One entry per query, in the order of ``queries``.
    query_settings: tuple[QueryRequestSettings, ...]
    # ``query_input_mode: ordered``: a field may name an earlier query's answer.
    ordered: bool
    # Set only when the node-level template is a file marker that some query
    # falls back to; ``node_prompt_template`` is then ``None``.
    node_prompt_file: InheritedPromptFile | None = None

    @property
    def node_template_users(self) -> tuple[str, ...]:
        return tuple(name for name, override in self.queries if override is None)

    @property
    def _templated_count(self) -> int:
        """How many queries carry their own string template."""
        return sum(1 for _name, override in self.queries if isinstance(override, str))

    @property
    def _has_invalid_templates(self) -> bool:
        return any(isinstance(override, InvalidQueryTemplate) for _name, override in self.queries)

    def _node_template_unused_line(self) -> str:
        if self._has_invalid_templates:
            return _PROMPT_SURFACE_NODE_TEMPLATE_UNUSED_WITH_INVALID_LINE
        return _PROMPT_SURFACE_NODE_TEMPLATE_UNUSED_LINE

    def anchor_hash(self) -> str:
        """Requirement-level attestation anchor over the whole surface.

        The node-level template contributes its skeleton hash when structured
        (invariant under vague-term resolution, like the single-prompt anchor)
        and its text otherwise. A query's string template or ``None`` fallback
        is hashed as itself (so every well-formed surface keeps its anchor);
        an :class:`InvalidQueryTemplate` is hashed as a mapping, which no
        string or ``None`` can equal, so repairing it moves the anchor. An
        inherited node-level prompt file adds its marker identity under its
        own key; a surface without one keeps its existing anchor.
        """
        surface = {
            "domain": PROMPT_SURFACE_HASH_DOMAIN,
            "node_prompt": self.node_prompt_structure_hash
            if self.node_prompt_structure_hash is not None
            else stable_hash(self.node_prompt_template),
            "system_prompt": self.system_prompt,
            "queries": [
                [name, {"invalid_template": override.reason} if isinstance(override, InvalidQueryTemplate) else override]
                for name, override in self.queries
            ],
            "query_settings": [settings.anchor_payload() for settings in self.query_settings],
            "query_input_mode": "ordered" if self.ordered else "upstream",
        }
        if self.node_prompt_file is None:
            return stable_hash(surface)
        node_file = self.node_prompt_file
        return stable_hash(
            {**surface, "node_prompt_file": {"blob_id": node_file.blob_id, "sha256": node_file.sha256, "encoding": node_file.encoding}}
        )

    def _node_template_display(self) -> str | None:
        """The node-level template as the draft shows it: its text, or a file label."""
        if self.node_prompt_file is not None:
            return f"(file {self.node_prompt_file.blob_id}, SHA-256 {self.node_prompt_file.sha256})"
        return self.node_prompt_template

    def render_for_review(self, *, max_chars: int = PROMPT_SURFACE_REVIEW_MAX_CHARS) -> str:
        """Human-readable draft of the surface for the review card.

        Fact-register labels ("not used" / "used by"), never editorial: the
        operator is approving what the model receives, not grading composer
        hygiene. The anchor is never bounded; only this display is, by two
        mechanisms applied in order:

        1. **Per-text shortening** (:meth:`_bounded_texts`): the longest texts
           are halved first, each with an inline marker, down to a floor of
           about 200 kept chars plus the marker. The floor is a terminal state,
           so this always terminates, but it cannot fit every surface: many
           queries each at the floor, or long query names, still exceed
           ``max_chars``.
        2. **Whole-entry omission** (:meth:`_render_with_whole_entry_omissions`),
           engaged ONLY when the mechanism-1 render is longer than
           ``max_chars`` (so every draft that fits after mechanism 1 is
           unchanged): query templates are replaced from the end by one
           fact-register line each, then — if that is still too long —
           trailing queries stop being listed; count lines say how many of
           each. If even that does not fit, the most compact form (no query
           listed) is returned: only the framing, the count lines and the
           system prompt and node-level template, each either within the
           mechanism-1 budget or at its floor. That form fits the default
           ``max_chars``; a caller passing a very small ``max_chars`` (under
           about a thousand chars) gets no bound.
        """
        texts: list[str | None] = [
            self.system_prompt,
            *(override if isinstance(override, str) else None for _name, override in self.queries),
        ]
        if self.node_template_users:
            texts.append(self._node_template_display())
        budget = max_chars - self._frame_chars()
        display = self._bounded_texts(texts, budget)
        rendered = "\n".join(self._review_lines(display, omitted=frozenset(), listed=len(self.queries)))
        if len(rendered) <= max_chars:
            return rendered
        return self._render_with_whole_entry_omissions(display, max_chars)

    def _review_lines(self, display: list[str | None], *, omitted: frozenset[int], listed: int) -> list[str]:
        """The draft's lines with the queries at ``omitted`` shown as fact lines
        and only the first ``listed`` queries listed. ``omitted=frozenset()``
        with every query listed is the mechanism-1 draft."""
        lines = self._head_lines(display)
        for position in range(listed):
            lines.extend(self._query_lines(display, position, omitted=position in omitted))
        listed_users = sum(1 for _name, override in self.queries[:listed] if override is None)
        lines.extend(self._tail_lines(display, omitted_count=len(omitted), listed=listed, listed_users=listed_users))
        return lines

    def _head_lines(self, display: list[str | None]) -> list[str]:
        system_display = display[0]
        return [
            "Multi-query LLM node: for every row the model receives one call per query below.",
            *([_PROMPT_SURFACE_ORDERED_LINE] if self.ordered else []),
            "",
            "System prompt (sent with every query):",
            system_display if system_display is not None else "(none)",
        ]

    def _query_lines(self, display: list[str | None], position: int, *, omitted: bool) -> list[str]:
        name, override = self.queries[position]
        settings = self.query_settings[position].review_lines(name)
        if override is None:
            return ["", f"Query '{name}': uses the node-level prompt_template (below).", *settings]
        if isinstance(override, InvalidQueryTemplate):
            return ["", f"Query '{name}': {_PROMPT_SURFACE_INVALID_QUERY_TEMPLATE_TEXT}", *settings]
        if omitted:
            return ["", f"Query '{name}': (template of {len(override)} chars not shown; the review attests the full text)", *settings]
        return ["", f"Query '{name}':", *settings, display[position + 1] or ""]

    def _tail_lines(self, display: list[str | None], *, omitted_count: int, listed: int, listed_users: int) -> list[str]:
        """Count lines (only when something is omitted or unlisted) and the
        node-level template section. ``listed_users`` is how many of
        :attr:`node_template_users` fall among the first ``listed`` queries."""
        lines: list[str] = []
        users = self.node_template_users
        count_lines = self._count_lines(omitted_count=omitted_count, templated=self._templated_count, listed=listed)
        if count_lines:
            lines.append("")
            lines.extend(count_lines)
        lines.append("")
        if users:
            names = ", ".join(users[:listed_users]) + self._unlisted_users_suffix(
                unlisted=len(users) - listed_users, any_listed=listed_users > 0
            )
            lines.append(_PROMPT_SURFACE_NODE_TEMPLATE_USERS_PREFIX + names)
            lines.append(display[len(self.queries) + 1] or "")
        else:
            lines.append(self._node_template_unused_line())
        return lines

    def _count_lines(self, *, omitted_count: int, templated: int, listed: int) -> list[str]:
        """``templated`` is how many queries carry their own template (passed in
        so the per-step mechanism-2 sizing stays O(1))."""
        lines: list[str] = []
        if omitted_count:
            lines.append(
                f"Query templates not shown in this draft: {omitted_count} of {templated}; the review attests every template in full."
            )
        unlisted = len(self.queries) - listed
        if unlisted:
            lines.append(
                f"Queries not listed in this draft: the last {unlisted} of {len(self.queries)}; "
                "the review attests their names, fields and templates in full."
            )
        return lines

    @staticmethod
    def _unlisted_users_suffix(*, unlisted: int, any_listed: bool) -> str:
        if not unlisted:
            return ""
        return f", and {unlisted} more not listed" if any_listed else f"{unlisted} not listed"

    def _render_with_whole_entry_omissions(self, display: list[str | None], max_chars: int) -> str:
        """Mechanism 2 of :meth:`render_for_review`, for a mechanism-1 draft longer than ``max_chars``.

        Stage 1 replaces query templates from the END with one fact line each
        (only where that line is shorter than the template it replaces);
        stage 2 then stops listing queries from the end. Each step is sized
        incrementally and the first step estimated to fit is rendered and
        measured, so an estimate can only cost a further step, never an
        over-long draft. Bounded by ``2 * len(queries)`` steps; returns the
        most compact form (no query listed) when no step fits.
        """
        count = len(self.queries)
        users = self.node_template_users
        head_chars = len("\n".join(self._head_lines(display)))
        full_chars = [_appended_lines_chars(self._query_lines(display, position, omitted=False)) for position in range(count)]
        omitted_chars = [_appended_lines_chars(self._query_lines(display, position, omitted=True)) for position in range(count)]
        node_display_chars = len(display[count + 1] or "") if users else 0
        omitted: set[int] = set()
        listed = count
        listed_users = len(users)
        listed_user_name_chars = sum(len(name) for name in users)
        query_chars = sum(full_chars)
        # Every whole-surface property scans ``queries``; read each once here so
        # the up-to-``2 * count`` sizing steps below stay O(1) each.
        templated = self._templated_count
        unused_line_chars = len(self._node_template_unused_line())

        def estimated_tail_chars() -> int:
            tail_chars = sum(len(line) + 1 for line in self._count_lines(omitted_count=len(omitted), templated=templated, listed=listed))
            if tail_chars:
                tail_chars += 1
            if users:
                joined = listed_user_name_chars + 2 * (listed_users - 1) if listed_users else 0
                suffix = self._unlisted_users_suffix(unlisted=len(users) - listed_users, any_listed=listed_users > 0)
                return tail_chars + 1 + len(_PROMPT_SURFACE_NODE_TEMPLATE_USERS_PREFIX) + joined + len(suffix) + 1 + node_display_chars + 1
            return tail_chars + 1 + unused_line_chars + 1

        def measured_fit() -> str | None:
            if head_chars + query_chars + estimated_tail_chars() > max_chars:
                return None
            rendered = "\n".join(self._review_lines(display, omitted=frozenset(omitted), listed=listed))
            return rendered if len(rendered) <= max_chars else None

        for position in reversed(range(count)):
            if not isinstance(self.queries[position][1], str) or omitted_chars[position] >= full_chars[position]:
                continue
            omitted.add(position)
            query_chars += omitted_chars[position] - full_chars[position]
            fitted = measured_fit()
            if fitted is not None:
                return fitted
        for position in reversed(range(count)):
            name, override = self.queries[position]
            query_chars -= omitted_chars[position] if position in omitted else full_chars[position]
            omitted.discard(position)
            listed = position
            if override is None:
                listed_users -= 1
                listed_user_name_chars -= len(name)
            fitted = measured_fit()
            if fitted is not None:
                return fitted
        return "\n".join(self._review_lines(display, omitted=frozenset(), listed=0))

    def _frame_chars(self) -> int:
        # Estimate of the fixed framing text, used only to size mechanism 1's
        # template budget. It is NOT an upper bound (a long query name on a
        # query that falls back to the node-level template appears twice), so
        # render_for_review measures the actual draft before returning it and
        # engages whole-entry omission when it is still too long.
        settings_chars = sum(
            _appended_lines_chars(settings.review_lines(name))
            for (name, _), settings in zip(self.queries, self.query_settings, strict=True)
        )
        return 160 + sum(len(name) + 64 for name, _override in self.queries) + settings_chars + 160

    @staticmethod
    def _bounded_texts(texts: list[str | None], budget: int) -> list[str | None]:
        """Shorten the longest texts first until the total fits ``budget`` or nothing can shrink.

        Each step replaces the longest shrinkable text with the first half of
        its ORIGINAL (at least ``_PROMPT_SURFACE_TEMPLATE_DISPLAY_MIN_CHARS``
        chars) plus an inline marker. A text whose replacement would not be
        strictly shorter than what it currently shows is at its floor: it is
        exhausted and never selected again, and the loop stops when no
        shrinkable text remains. The total can therefore still exceed
        ``budget`` on return; :meth:`render_for_review` handles that with
        whole-entry omission. Every step either strictly shortens a text or
        exhausts one, so the loop terminates for every input.

        Selection is longest first, lowest index on a tie. A heap keyed
        ``(-length, index)`` and a running total keep that choice while
        making the loop ``O(n log n)`` rather than rescanning every text per
        step. The heap holds exactly one entry per text that is still
        selectable: a popped text is pushed back only with its new length.
        """
        current = list(texts)
        total = sum(len(text) for text in current if text is not None)
        heap = [(-len(text), index) for index, text in enumerate(current) if text is not None]
        heapq.heapify(heap)
        marker = _PROMPT_REVIEW_SHORTENED_MARKER
        while total > budget and heap:
            _negative_length, longest = heapq.heappop(heap)
            text = current[longest] or ""
            if len(text) <= _PROMPT_SURFACE_TEMPLATE_DISPLAY_MIN_CHARS:
                break
            keep = max(_PROMPT_SURFACE_TEMPLATE_DISPLAY_MIN_CHARS, len(text) // 2)
            original = texts[longest] or ""
            replacement = original[:keep] + marker.format(cut=len(original) - keep)
            if len(replacement) >= len(text):
                # At its floor: exhausted, and not pushed back, so never selected again.
                continue
            current[longest] = replacement
            total -= len(text) - len(replacement)
            heapq.heappush(heap, (-len(replacement), longest))
        return current


def _appended_lines_chars(lines: list[str]) -> int:
    """Chars ``lines`` add to a ``"\\n".join`` that already has a line before them."""
    return sum(len(line) + 1 for line in lines)


@observation_boundary(
    tier=3,
    source="web-authored llm node options mapping (untrusted prompt_template, system_prompt and queries values)",
    source_param="options",
    suppresses=("R1", "R5"),
    invariant=(
        "returns None unless a string or inline_content file-marker prompt_template (or none) sits beside a "
        "queries value with at least one well-formed entry; otherwise constructs an owned "
        "MultiQueryPromptSurface from string values and the file marker's identity only, "
        "reading a non-string system_prompt as absent, an absent query template as a fallback to the "
        "node-level template, and a present non-string query template as an InvalidQueryTemplate that "
        "is neither a template nor a fallback, and an input_fields value that is not a text-to-text mapping as None; "
        "raises only the TypeError, ValueError or KeyError that "
        "prompt_structure_hash_from_options raises on malformed prompt_template_parts"
    ),
)
def multi_query_prompt_surface_from_options(options: Mapping[str, Any]) -> MultiQueryPromptSurface | None:
    """The prompt surface of a multi-query LLM node, or ``None`` for any other shape.

    Multi-query means: a string ``prompt_template`` beside a ``queries`` option
    with at least one well-formed entry (:func:`_well_formed_query_entries`,
    the composer's single reading of the mapping/list forms). Each query's
    ``template`` is read three ways: a string is its override; an absent (or
    ``None``) template falls back to the node-level template; a present but
    non-string template is :class:`InvalidQueryTemplate` — not rendered and not
    a node-level-template user, because plugin schema validation rejects the
    node. That matches the binding guard
    (``state._validate_multi_query_template_variable_bindings``), which skips
    such a query whole without counting it as a node-level-template user. The
    advisor evidence walk (``advisor_context._advisor_query_option_values``)
    differs on one shape: a valid ``inline_content`` file marker is a file-held
    prompt there, stated with its file facts, not an invalid template.
    A node-level ``prompt_template`` that is an ``inline_content`` file marker
    is not text: the surface carries ``node_prompt_template=None`` and, when
    any query falls back to it, its marker identity as
    :class:`InheritedPromptFile`, so the review anchor covers the file and
    every inline query template together.
    Malformed ``prompt_template_parts`` propagate the TypeError, ValueError
    or KeyError of :func:`prompt_structure_hash_from_options`, exactly as on a
    single-prompt node; every other shape never raises.
    """
    raw_queries = options["queries"] if "queries" in options else None
    prompt_template = options["prompt_template"] if "prompt_template" in options else None
    if raw_queries is None:
        return None
    entries = _well_formed_query_entries(raw_queries)
    if not entries:
        return None
    node_prompt_file: InheritedPromptFile | None = None
    if prompt_template is not None and not isinstance(prompt_template, str):
        marker = is_widened_blob_ref(deep_thaw(prompt_template))
        if marker is None or marker.mode != "inline_content" or type(marker.sha256) is not str:
            return None
        if any("template" not in entry or entry["template"] is None for _, entry in entries):
            # Some query falls back to the node-level file: the surface carries
            # its identity so the anchor still covers every other query's text.
            node_prompt_file = InheritedPromptFile(blob_id=str(marker.blob_id), sha256=marker.sha256, encoding=marker.encoding)
        prompt_template = None
    raw_system_prompt = options["system_prompt"] if "system_prompt" in options else None
    queries: list[tuple[str, str | InvalidQueryTemplate | None]] = []
    query_settings: list[QueryRequestSettings] = []
    ordered = "query_input_mode" in options and options["query_input_mode"] == "ordered"
    response_field = options["response_field"] if "response_field" in options else "llm_response"
    producers: dict[str, tuple[str, str]] = {}
    for name, entry in entries:
        raw_fields = entry["input_fields"] if "input_fields" in entry else {}
        # A template can iterate over the variables in declaration order.
        input_fields = (
            tuple(raw_fields.items())
            if isinstance(raw_fields, Mapping)
            and all(type(variable) is str and type(field) is str for variable, field in raw_fields.items())
            else None
        )
        earlier: tuple[tuple[str, str, str], ...] = ()
        if ordered:
            # Only earlier queries can supply a binding. Include the particular
            # answer field too, since two outputs can belong to the same query.
            reads = dict.fromkeys(field for _, field in input_fields or ())
            earlier = tuple((field, *producers[field]) for field in reads if field in producers)
            if type(response_field) is str:
                for suffix in LLM_GUARANTEED_SUFFIXES:
                    producers[f"{name}_{response_field}{suffix}"] = (name, f"response{suffix}")
            stem = entry["structured_output_prefix"] if "structured_output_prefix" in entry else None
            if stem is None:
                stem = name
            outputs = entry["output_fields"] if "output_fields" in entry else None
            if type(stem) is str and isinstance(outputs, (list, tuple)):
                for output in outputs:
                    if isinstance(output, Mapping) and "suffix" in output and type(output["suffix"]) is str:
                        suffix = output["suffix"]
                        destination = f"{stem}_{suffix}" if stem else suffix
                        producers[destination] = (name, f"answer field {json.dumps(suffix, ensure_ascii=False)}")
        query_settings.append(QueryRequestSettings(input_fields=input_fields, earlier_answers=earlier))
        override = entry["template"] if "template" in entry else None
        if override is None or isinstance(override, str):
            queries.append((name, override))
        else:
            queries.append((name, InvalidQueryTemplate()))
    return MultiQueryPromptSurface(
        node_prompt_template=prompt_template,
        node_prompt_structure_hash=prompt_structure_hash_from_options(options),
        system_prompt=raw_system_prompt if isinstance(raw_system_prompt, str) else None,
        queries=tuple(queries),
        query_settings=tuple(query_settings),
        ordered=ordered,
        node_prompt_file=node_prompt_file,
    )


PROMPT_REQUEST_HASH_DOMAIN: Final[str] = "elspeth.prompt-request-review.v1"
PROMPT_REQUEST_HEADING: Final[str] = "Beside the prompt text:"
_PROMPT_REQUEST_LINE_MAX_CHARS: Final[int] = 1000
_PROMPT_REQUEST_NAME_MAX_CHARS: Final[int] = 80
_PROMPT_REQUEST_VALUES_MAX_COUNT: Final[int] = 5


class PromptRequestPayload(TypedDict):
    """One :class:`PromptRequestItem` as a stored review snapshot holds it."""

    name: str
    content_hash: str
    line: str


@dataclass(frozen=True, slots=True)
class PromptRequestItem:
    """One option beside the prompt texts that decides what the model receives.

    ``content_hash`` covers the whole value and goes into the review anchor;
    ``line`` is what the review shows for it. A further option of this kind
    gets a name here and its item in :func:`prompt_request_items_from_options`;
    the anchor, the draft, the snapshot and the page take every item.
    """

    name: Literal["lookup", "image_inputs", "row_fields", "output_fields", "response_format"]
    content_hash: str
    line: str

    def payload(self) -> PromptRequestPayload:
        return PromptRequestPayload(name=self.name, content_hash=self.content_hash, line=self.line)


def prompt_request_draft_section(items: Sequence[PromptRequestItem]) -> str:
    """The items as the last section of a review draft, or ``""`` without any."""
    return "\n".join(["", "", PROMPT_REQUEST_HEADING, *(item.line for item in items)]) if items else ""


def _quoted_name(name: str) -> str:
    """A name inside its own quotes, shortened when it is very long."""
    shown = name if len(name) <= _PROMPT_REQUEST_NAME_MAX_CHARS else f"{name[:_PROMPT_REQUEST_NAME_MAX_CHARS]}…"
    return json.dumps(shown, ensure_ascii=False)


def _listed_line(intro: str, parts: Sequence[str], *, omission_note: str = "; the review attests all of them") -> str:
    """``intro`` and as many ``parts`` as fit one bounded line; it says how many do not."""
    shown: list[str] = []
    length = len(intro)
    for part in parts:
        length += len(part) + (2 if shown else 0)
        omitted = len(parts) - len(shown)
        suffix = f", and {omitted} more not listed{omission_note}."
        if shown and length + (len(suffix) if omitted > 1 else 1) > _PROMPT_REQUEST_LINE_MAX_CHARS:
            return f"{intro}{', '.join(shown)}{suffix}"
        shown.append(part)
    return f"{intro}{', '.join(shown)}."


def _lookup_value_text(value: object) -> str:
    """Show short JSON values in full and identify omitted contents."""
    marker = is_widened_blob_ref(value)
    if marker is not None and marker.mode == "inline_content":
        return f"file {marker.blob_id}, SHA-256 {marker.sha256} (contents not shown)"
    rendered = json.dumps(value, ensure_ascii=False)
    if len(rendered) <= _PROMPT_REQUEST_NAME_MAX_CHARS:
        return rendered
    return f"{len(value if type(value) is str else rendered)} characters (contents not shown)"


def _lookup_line(lookup: object) -> str:
    if type(lookup) is not dict or is_widened_blob_ref(lookup) is not None:
        return f"Lookup data the prompt can use: {_lookup_value_text(lookup)}."
    return _listed_line(
        "Lookup data the prompt can use: ",
        [f"{_quoted_name(str(name))} = {_lookup_value_text(value)}" for name, value in lookup.items()],
    )


def _image_input_text(entry: object) -> str:
    try:
        image = ImageInputConfig.model_validate(entry)
    except ValidationError:
        return "(an entry that plugin validation rejects)"
    kind = image.format if image.format is not None else f"type from field {_quoted_name(image.format_field or '')}"
    return f"{_quoted_name(image.field)} ({kind}{'' if image.required else ', left out when the row has none'})"


def _output_field_text(entry: object) -> str:
    try:
        field = OutputFieldConfig.model_validate(entry)
    except ValidationError:
        return "(an entry that plugin validation rejects)"
    kind = str(field.type.value)
    if field.values:
        shown = [_quoted_name(value) for value in field.values[:_PROMPT_REQUEST_VALUES_MAX_COUNT]]
        more = len(field.values) - len(shown)
        kind = f"one of {', '.join(shown)}{f' and {more} more' if more else ''}"
    return f"{_quoted_name(field.suffix)} ({kind}{', or null' if field.nullable else ''})"


@final
@dataclass(frozen=True, slots=True)
class _AskedAnswer:
    """The answer options of one query, or of a step without queries (``query`` is ``None``), as they stand."""

    query: str | None
    output_fields: object
    response_format: object


def _answer_items(answers: Sequence[_AskedAnswer]) -> list[PromptRequestItem]:
    """What the model is told about the form of its answer.

    Without ``output_fields`` nothing is sent, whatever ``response_format``
    says. The fields go to the model in their order. With several queries each
    query states its own.
    """
    fields: list[tuple[str, object]] = []
    formats: list[tuple[str, object]] = []
    field_parts: list[str] = []
    format_parts: list[str] = []
    for answer in answers:
        declared = answer.output_fields
        if declared is None or declared == []:
            continue
        name = "" if answer.query is None else answer.query
        intro = "" if answer.query is None else f"{_quoted_name(answer.query)}: "
        fields.append((name, declared))
        field_parts.extend(f"{intro}{_output_field_text(entry)}" for entry in (declared if type(declared) is list else [declared]))
        formats.append((name, answer.response_format))
        if answer.response_format == "standard":
            told = "standard JSON"
        else:
            told = "enforced by the provider" if answer.response_format == "structured" else "(a value that plugin validation rejects)"
        format_parts.append(f"{intro}{told}")
    items: list[PromptRequestItem] = []
    if fields:
        items.append(
            PromptRequestItem(
                name="output_fields",
                content_hash=stable_hash(fields),
                line=_listed_line("Answer fields the model is asked for: ", field_parts),
            )
        )
    if formats:
        items.append(
            PromptRequestItem(name="response_format", content_hash=stable_hash(formats), line=_listed_line("Answer format: ", format_parts))
        )
    return items


def _template_row_fields(text: object, *, multi_query: bool) -> frozenset[str] | None:
    """The row fields a template names, or ``None`` when its text is not known here (a file) or does not parse."""
    if type(text) is not str:
        return None
    masked = INTERPRETATION_PLACEHOLDER_RE.sub(" ", text)
    try:
        return multi_query_source_row_columns(masked) if multi_query else extract_jinja2_field_usage(masked).fields
    except (TemplateSyntaxError, TemplateSourceRefusedError):
        return None


def _template_can_read_unnamed_fields(text: object, *, multi_query: bool) -> bool:
    """Whether a template can hand on row fields it does not name; ``True`` when that is not known here."""
    if type(text) is not str:
        return True
    masked = INTERPRETATION_PLACEHOLDER_RE.sub(" ", text)
    try:
        return template_uses_whole_row(masked, row_attribute="source_row" if multi_query else None)
    except (TemplateSyntaxError, TemplateSourceRefusedError):
        return True


def _row_fields_item(
    declared: Sequence[object], texts: Sequence[object], columns: Sequence[object], *, multi_query: bool
) -> PromptRequestItem | None:
    """The row fields a template can read that neither its text nor the query's ``input_fields`` name.

    ``required_input_fields`` is what a template's ``row`` holds (ADR-051), so
    a template that hands on the whole row sends every declared field, and all
    fields under ``[]``, without naming them. A step whose texts name each
    field they read has no such item, whatever it declares: its text already
    says what it reads.
    """
    if not any(_template_can_read_unnamed_fields(text, multi_query=multi_query) for text in texts):
        return None
    names = sorted({name.strip() for name in declared if type(name) is str and name.strip()})
    named: set[str] = {column for column in columns if type(column) is str}
    text_known = True
    for text in dict.fromkeys(text if type(text) is str else None for text in texts):
        fields = _template_row_fields(text, multi_query=multi_query)
        if fields is None:
            text_known = False
        else:
            named |= fields
    covered = named | {header_spelling_canonical(name, names) for name in named}
    unnamed = [name for name in names if not text_known or name not in covered]
    if names and not unnamed:
        return None
    if not names:
        line = "The prompt can read every field of the row."
    else:
        beside = " beside those it names" if text_known else ""
        line = _listed_line(f"Row fields the prompt can read{beside}: ", [_quoted_name(name) for name in unnamed])
    return PromptRequestItem(name="row_fields", content_hash=stable_hash(unnamed), line=line)


@trust_boundary(
    tier=3,
    source="web-authored llm node options mapping (untrusted lookup, image_inputs, required_input_fields, output_fields, "
    "response_format and templates)",
    source_param="options",
    suppresses=("R1", "R5"),
    invariant=(
        "returns owned PromptRequestItem values for the options beside the prompt texts that decide what the model "
        "receives, and none for a node without a prompt; every present value that is not the documented shape is "
        "hashed as it stands and named as unreadable, never dropped, except a required_input_fields value that is no "
        "list, which declares nothing"
    ),
    non_raising=True,
)
def prompt_request_items_from_options(options: PluginOptions) -> tuple[PromptRequestItem, ...]:
    """What the prompt review covers beside the texts of the prompt, in a fixed order.

    The one list behind the review anchor, the review draft, the stored
    snapshot and the page, so a review never covers something it does not
    show. Values that send nothing (absent, ``null`` or empty, or a
    ``response_format`` without ``output_fields``) have no item.
    """
    entries = _well_formed_query_entries(options["queries"]) if "queries" in options else ()
    node_text = options["prompt_template"] if "prompt_template" in options else None
    if not entries and node_text is None:
        return ()
    try:
        parts = _prompt_parts(options)
    except (KeyError, TypeError, ValueError):
        parts = None  # the anchor refuses malformed parts; the draft shows the text that is there
    if parts is not None:
        # The skeleton without its slots, so that resolving a term leaves the items as they are.
        node_text = "".join(part["text"] if part["kind"] == "text" else " " for part in parts)
    items: list[PromptRequestItem] = []
    lookup = deep_thaw(options["lookup"]) if "lookup" in options else None
    if lookup is not None and lookup != {}:
        # Canonicalizing the mapping itself discards order and numeric spelling
        # that a template can render, including inside nested lookup values.
        rendered = json.dumps(lookup, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        items.append(PromptRequestItem(name="lookup", content_hash=stable_hash(rendered), line=_lookup_line(lookup)))
    images = deep_thaw(options["image_inputs"]) if "image_inputs" in options else None
    if images is not None and images != []:
        line = _listed_line(
            "Images sent with the prompt: ", [_image_input_text(entry) for entry in (images if type(images) is list else [images])]
        )
        items.append(PromptRequestItem(name="image_inputs", content_hash=stable_hash(images), line=line))
    declared = deep_thaw(options["required_input_fields"]) if "required_input_fields" in options else None
    if type(declared) is list:
        texts: list[object] = [
            entry["template"] if "template" in entry and entry["template"] is not None else node_text for _name, entry in entries
        ]
        columns: list[object] = []
        for _name, entry in entries:
            input_fields = entry["input_fields"] if "input_fields" in entry else None
            if isinstance(input_fields, Mapping):
                columns.extend(input_fields.values())
        row_fields = _row_fields_item(declared, texts or [node_text], columns, multi_query=bool(entries))
        if row_fields is not None:
            items.append(row_fields)
    answers = [
        _AskedAnswer(
            query=name,
            output_fields=deep_thaw(step["output_fields"]) if "output_fields" in step else None,
            response_format=deep_thaw(step["response_format"]) if "response_format" in step else "standard",
        )
        for name, step in (entries or ((None, options),))
    ]
    return (*items, *_answer_items(answers))


def prompt_review_anchor_hash_from_options(options: Mapping[str, Any]) -> str | None:
    """Requirement-level anchor for the ``llm_prompt_template`` review.

    ONE derivation for every site that writes or checks that anchor — the
    review artifact, the pending-event domain, the resolve-time surfacing/live
    comparison, and the execution-time drift guard — so they cannot diverge:

    * multi-query node → :meth:`MultiQueryPromptSurface.anchor_hash` over the
      whole prompt surface;
    * structured single-prompt node → the ``prompt_structure_hash`` skeleton;
    * unstructured single-prompt node → ``None``; callers use
      ``stable_hash(prompt_template)``.

    A node of any shape with :func:`prompt_request_items_from_options` always
    has an anchor: the one above with the content hash of every item.
    """
    base_anchor: str | None
    prompt = options["prompt_template"] if "prompt_template" in options else None
    surface = multi_query_prompt_surface_from_options(options)
    if surface is not None:
        base_anchor = surface.anchor_hash()
    else:
        structure = prompt_structure_hash_from_options(options)
        system = options["system_prompt"] if "system_prompt" in options else None
        if system is None:
            base_anchor = structure
        else:
            base_anchor = stable_hash(
                {
                    "domain": "elspeth.single-prompt-review.v1",
                    "node_prompt": structure if structure is not None else stable_hash(prompt),
                    "system_prompt": system,
                }
            )
    items = prompt_request_items_from_options(options)
    if items:
        base_anchor = stable_hash(
            {
                "domain": PROMPT_REQUEST_HASH_DOMAIN,
                "prompt": base_anchor if base_anchor is not None else stable_hash(deep_thaw(prompt)),
                "items": [[item.name, item.content_hash] for item in items],
            }
        )

    # The existing inline domains stay intact. File-backed requirements add
    # the marker identity so a re-point to equal bytes cannot reuse a card.
    file_bindings: list[dict[str, str]] = []

    def add_binding(path: str, value: object) -> None:
        marker = is_widened_blob_ref(deep_thaw(value))
        if marker is not None and marker.mode == "inline_content":
            if type(marker.sha256) is not str:
                raise ValueError("file-backed prompt marker requires a SHA-256 hash")
            file_bindings.append({"field_path": path, "blob_id": str(marker.blob_id), "sha256": marker.sha256, "encoding": marker.encoding})

    for key in ("prompt_template", "system_prompt"):
        if key in options:
            add_binding(key, options[key])
    queries = options["queries"] if "queries" in options else None
    if isinstance(queries, Mapping):
        for name, entry in queries.items():
            if isinstance(entry, Mapping) and "template" in entry:
                add_binding(f"queries.{name}.template", entry["template"])
    elif isinstance(queries, (list, tuple)):
        for index, entry in enumerate(queries):
            if isinstance(entry, Mapping) and "template" in entry:
                add_binding(f"queries.{index}.template", entry["template"])
    if not file_bindings:
        return base_anchor
    file_bindings.sort(key=lambda binding: binding["field_path"])
    return stable_hash({"domain": "elspeth.file-prompt-requirement.v1", "base_anchor": base_anchor, "bindings": file_bindings})


@trust_boundary(
    tier=3,
    source="Untrusted LLM-authored or YAML-imported prompt/query/system values in node options",
    source_param="options",
    suppresses=("R5",),
    invariant="rejects malformed non-blob prompt/system/query templates with ValueError; returns None for valid unresolved inline blob sources, otherwise hashes effective text",
    test_ref="tests/unit/web/test_prompt_artifact_boundary.py::test_prompt_artifact_rejects_malformed_options",
    test_fingerprint="8fa66b482b95e4f28e3a87d6a002972ad57a000eadbd54b167f5d793a436cbbf",
)
def approved_prompt_artifact_hash_from_options(options: Mapping[str, Any]) -> str | None:
    """Hash effective text after resolution, or return None for deferred files.

    File-backed review evidence binds the blob identity and bytes separately;
    this existing hash domain continues to describe the effective prompt text.
    """
    prompt = options["prompt_template"] if "prompt_template" in options else None
    system = options["system_prompt"] if "system_prompt" in options else None
    surface = multi_query_prompt_surface_from_options(options)
    if surface is not None and not surface.node_template_users:
        prompt = None
    if (prompt is not None and not isinstance(prompt, str) and not _is_inline_prompt_blob(prompt)) or (
        system is not None and not isinstance(system, str) and not _is_inline_prompt_blob(system)
    ):
        raise ValueError("Approved prompt artifact requires text prompt and system templates")
    entries = _well_formed_query_entries(options["queries"]) if "queries" in options else ()
    if "queries" in options:
        raw_queries = options["queries"]
        if raw_queries is not None and not entries and not _is_inline_prompt_blob(raw_queries):
            raise ValueError("Approved prompt artifact requires query definitions")
        for name, entry in entries:
            template = entry["template"] if "template" in entry else None
            if template is not None and not isinstance(template, str) and not _is_inline_prompt_blob(template):
                raise ValueError(f"Query {name!r} template is not text or an inline blob source")
    values = [options[key] for key in ("system_prompt", "queries") if key in options]
    uses_fallback = not entries or any("template" not in query or query["template"] is None for _name, query in entries)
    if uses_fallback and "prompt_template" in options:
        values.append(options["prompt_template"])
    for _name, query in entries:
        values.append(query)
        if "template" in query:
            values.append(query["template"])
    if any(_is_inline_prompt_blob(value) for value in values):
        return None
    if surface is not None:
        queries: list[tuple[str, str | None]] = []
        for name, template in surface.queries:
            if isinstance(template, InvalidQueryTemplate):
                raise ValueError(f"Query {name!r} template is not text")
            queries.append((name, template))
        return approved_prompt_artifact_hash(
            prompt_template=surface.node_prompt_template, system_prompt=surface.system_prompt, queries=tuple(queries)
        )
    if prompt is None:
        raise ValueError("Approved prompt artifact requires an effective prompt template")
    return approved_prompt_artifact_hash(prompt_template=prompt, system_prompt=system)


def llm_prompt_review_refusal(options: PluginOptions, *, model_choice: bool = False) -> str | None:
    """A model choice needs a model, but can precede the last missing prompt.

    The event writer and the check that decides whether to offer a card both
    ask here, so a card is offered exactly when it can be written. A step
    with queries needs a prompt for every one of them, its own or the common
    ``prompt_template``; only then is the strict artifact hash asked, which
    refuses a prompt that is not text. Any other step needs a
    ``prompt_template``. The text continues a sentence that names the step.
    """
    try:
        if multi_query_prompt_surface_from_options(options) is not None:
            unprompted = llm_queries_without_prompt(options)
            if unprompted:
                if model_choice:
                    # No prompt artifact exists yet. Still reject malformed
                    # supplied text, even beside a query waiting for a prompt.
                    for _, query in _well_formed_query_entries(options["queries"]):
                        template = query["template"] if "template" in query else None
                        if template is not None and type(template) is not str and not _is_inline_prompt_blob(template):
                            return "has prompt options that no review can cover"
                    return None
                return f"has no prompt for {', '.join(repr(name) for name in unprompted)}"
            approved_prompt_artifact_hash_from_options(options)
            return None
    except (KeyError, TypeError, ValueError):
        return "has prompt options that no review can cover"
    prompt = options["prompt_template"] if "prompt_template" in options else None
    if model_choice and (prompt is None or type(prompt) is str):
        return None
    if type(prompt) is not str and not _is_inline_prompt_blob(prompt):
        return "options.prompt_template is not a string"
    return None if llm_common_prompt_supplied(options) else "must declare non-empty options.prompt_template"


@observation_boundary(
    tier=3,
    source="web-authored llm node options mapping (untrusted prompt_template value)",
    source_param="options",
    suppresses=("R1", "R5"),
    invariant=(
        "returns the rendered multi-query prompt surface when the options describe one, the string "
        "prompt_template otherwise (unchanged at or under PROMPT_SURFACE_REVIEW_MAX_CHARS, else its head "
        "plus an inline shortened-text marker within that bound), and None when prompt_template is absent "
        "or not a string; never raises"
    ),
)
def prompt_review_draft_from_options(options: Mapping[str, Any]) -> str | None:
    """The text the operator reviews for an LLM node's prompt-template review.

    Multi-query nodes review the rendered prompt surface; every other shape
    keeps reviewing ``prompt_template`` itself. A deferred file marker gets a
    bounded label; the full text lives in the event-bound snapshot read.
    What the model receives beside the texts
    (:func:`prompt_request_items_from_options`) follows as a last section.

    Both shapes stay within ``PROMPT_SURFACE_REVIEW_MAX_CHARS`` so the draft
    always fits the bounded ``llm_draft`` wire field. A single-prompt template
    at or under the bound is returned byte-for-byte; a longer one keeps its
    head and says inline how many chars are not shown. Only the display is
    bounded: the review anchor and the node-level
    ``resolved_prompt_template_hash`` cover the complete template.
    """
    # A file marker is a deferred text source.  Its bounded event draft is a
    # label only; the complete, custody-read text is supplied by the prompt
    # review snapshot endpoint before the card can be approved.
    file_labels: list[str] = []
    for key in ("prompt_template", "system_prompt"):
        marker = is_widened_blob_ref(deep_thaw(options[key])) if key in options else None
        if marker is not None and marker.mode == "inline_content":
            file_labels.append(f"{key}: file {marker.blob_id} (SHA-256 {marker.sha256})")
    queries = options["queries"] if "queries" in options else None
    if isinstance(queries, Mapping):
        query_entries = [(str(name), entry) for name, entry in queries.items()]
    elif isinstance(queries, (list, tuple)):
        query_entries = [(str(index), entry) for index, entry in enumerate(queries)]
    else:
        query_entries = []
    for name, entry in query_entries:
        if not isinstance(entry, Mapping) or "template" not in entry:
            continue
        marker = is_widened_blob_ref(deep_thaw(entry["template"]))
        if marker is not None and marker.mode == "inline_content":
            file_labels.append(f"queries.{name}.template: file {marker.blob_id} (SHA-256 {marker.sha256})")
    beside = prompt_request_draft_section(prompt_request_items_from_options(options))
    if file_labels:
        return "File-backed prompt pending full-content review:\n" + "\n".join(sorted(file_labels)) + beside
    max_chars = PROMPT_SURFACE_REVIEW_MAX_CHARS - len(beside)
    surface = multi_query_prompt_surface_from_options(options)
    if surface is not None:
        return surface.render_for_review(max_chars=max_chars) + beside
    prompt_template = options["prompt_template"] if "prompt_template" in options else None
    if not isinstance(prompt_template, str):
        return None
    system_prompt = options["system_prompt"] if "system_prompt" in options else None
    if isinstance(system_prompt, str):
        frame = "System prompt:\n\n\nPrompt template:\n"
        section_budget = (max_chars - len(frame)) // 2
        system_display = _bounded_single_prompt_review_draft(system_prompt, max_chars=section_budget)
        prompt_display = _bounded_single_prompt_review_draft(prompt_template, max_chars=section_budget)
        return f"System prompt:\n{system_display}\n\nPrompt template:\n{prompt_display}{beside}"
    if beside:
        frame = "Prompt template:\n"
        return frame + _bounded_single_prompt_review_draft(prompt_template, max_chars=max_chars - len(frame)) + beside
    return _bounded_single_prompt_review_draft(prompt_template)


def _bounded_single_prompt_review_draft(prompt_template: str, *, max_chars: int = PROMPT_SURFACE_REVIEW_MAX_CHARS) -> str:
    if len(prompt_template) <= max_chars:
        return prompt_template
    # Size the marker with the whole length: the real cut is smaller, so its
    # digit count can only be equal or fewer and the result stays in bounds.
    keep = max_chars - len(_PROMPT_REVIEW_SHORTENED_MARKER.format(cut=len(prompt_template)))
    return prompt_template[:keep] + _PROMPT_REVIEW_SHORTENED_MARKER.format(cut=len(prompt_template) - keep)


def _render_prompt_parts(
    parts: tuple[PromptPart, ...],
    requirements_by_id: Mapping[str, InterpretationRequirement],
    *,
    unresolved_text: str | Callable[[InterpretationRequirement], str] | None,
    component_id: str | None = None,
) -> str:
    rendered: list[str] = []
    for part in parts:
        kind = part["kind"]
        if kind == "text":
            rendered.append(part["text"])
            continue
        if kind != "interpretation_ref":
            raise ValueError(f"unknown prompt part kind {kind!r}")
        requirement_id = part["requirement_id"]
        if requirement_id not in requirements_by_id:
            raise UnknownInterpretationRequirementError(
                requirement_id,
                valid_requirement_ids=tuple(sorted(requirements_by_id)),
                component_id=component_id,
            )
        requirement = requirements_by_id[requirement_id]
        if requirement["status"] == "pending":
            if unresolved_text is None:
                raise ValueError(f"interpretation requirement {requirement_id!r} is still pending")
            rendered.append(unresolved_text(requirement) if callable(unresolved_text) else unresolved_text)
            continue
        accepted = requirement["accepted_value"]
        if accepted is None:
            raise TypeError(f"resolved interpretation requirement {requirement_id!r} has no accepted value")
        rendered.append(accepted)
    return "".join(rendered)


def structured_prompt_segments(node: NodeSpec) -> tuple[tuple[str, str], ...]:
    """Return (rendered text, authoring text) for each exact stored part.

    Only a complete rendering identical to the scalar can establish its
    boundaries. Otherwise the scalar must be counted and inspected whole.
    """
    options = node.options
    if node.plugin != "llm" or PROMPT_TEMPLATE_PARTS_KEY not in options or "prompt_template" not in options:
        return ()
    try:
        parts = _prompt_parts(options)
        if not parts:
            return ()
        requirements = _requirements_by_id(options)
        segments = []
        for part in parts:
            rendered = _render_prompt_parts((part,), requirements, unresolved_text=PENDING_INTERPRETATION_AUTHORING_TEXT)
            authored = rendered if part["kind"] == "text" else PENDING_INTERPRETATION_AUTHORING_TEXT
            segments.append((rendered, authored))
    except (KeyError, ValueError, TypeError):
        return ()
    return tuple(segments) if "".join(text for text, _ in segments) == options["prompt_template"] else ()


def _legacy_terms(prompt_template: str) -> tuple[str, ...]:
    return tuple(match.group(1).strip() for match in INTERPRETATION_PLACEHOLDER_RE.finditer(prompt_template))


def vague_term_query_override_error(queries: Any) -> str | None:
    """Explain which queries bypass a node-level reviewed slot.

    Use the same mapping/list admission as the prompt surface, without parsing
    prompt parts: malformed parts remain the wiring gate's non-raising case.
    Missing and null templates use the node template; any other value does not.
    """
    names = tuple(name for name, entry in _well_formed_query_entries(queries) if "template" in entry and entry["template"] is not None)
    if not names:
        return None
    return (
        f"Query templates for {', '.join(repr(name) for name in names)} bypass the node-level template. "
        "A node-level reviewed slot is rejected at staging when any query has its own template. "
        "Place the reviewed term on a node where all queries use the node-level template."
    )


@trust_boundary(
    tier=3,
    source="NodeSpec.options['interpretation_requirements'] / ['prompt_template_parts'] / "
    "['prompt_template'], untyped Mapping[str, Any] entries persisted on composer state and "
    "round-tripped through sessions.db storage",
    source_param="options",
    suppresses=("R5",),
    invariant="returns 0 for any malformed sub-shape rather than raising (the Tier-3 staging idiom "
    "documented in this function's own docstring); every caller treats a result != 1 as unresolvable "
    "and rejects/blocks the mutation rather than accepting it, so the sentinel is fail-closed",
    non_raising=True,
)
def vague_term_wiring_count(options: Mapping[str, Any], *, user_term: str) -> int:
    """Count the resolvable ``vague_term`` wirings for ``user_term`` in a node's options.

    This is the single source of truth for "is a vague-term review actually
    resolvable?", shared by every staging-time gate so they cannot drift from
    the resolver contract. It mirrors the substitution wiring the resolver
    consumes in ``sessions/service.py::_patch_llm_transform_prompt``:

    * **Structured form** (``interpretation_requirements`` present): there must
      be exactly one *pending* ``vague_term`` requirement whose ``user_term``
      matches, AND a well-formed ``prompt_template_parts`` carrying at least one
      ``interpretation_ref`` part that references that requirement's ``id``.
      Returns ``1`` when wired; ``0`` when the requirement exists but no part
      references it (``prompt_template_parts`` absent, malformed, or missing the
      ref) — the deterministic root cause of the resolve-time 422 and the
      latent silent-drop; or the count of matching requirements when that count
      is not exactly one (caller treats any value ``!= 1`` as unresolvable).
    * **Legacy form** (no ``interpretation_requirements``): the number of
      ``{{interpretation:<user_term>}}`` placeholders in
      ``options.prompt_template``.

    Reads are lenient (Tier-3 staging idiom): a malformed sub-shape contributes
    ``0`` so the node reads as *unresolvable* and is routed back to the composer
    for repair, rather than crashing the request. Strict offensive validation
    lives at the resolve boundary, where the operator-approved mutation runs.
    """
    # A syntactically wired slot is not delivered to a query with an override.
    # Reject mixed surfaces too: every query on the node must receive the term.
    if "queries" in options and vague_term_query_override_error(options["queries"]) is not None:
        return 0
    normalized_user_term = user_term.strip()
    requirements = options[INTERPRETATION_REQUIREMENTS_KEY] if INTERPRETATION_REQUIREMENTS_KEY in options else None
    matching_ids: list[str] = []
    if isinstance(requirements, (list, tuple)):
        for requirement in requirements:
            if not isinstance(requirement, Mapping):
                continue
            if "status" not in requirement or requirement["status"] != "pending":
                continue
            if "user_term" not in requirement or not isinstance(requirement["user_term"], str):
                continue
            if requirement["user_term"].strip() != normalized_user_term:
                continue
            if "kind" not in requirement or requirement["kind"] != InterpretationKind.VAGUE_TERM.value:
                continue
            if "id" not in requirement:
                continue
            requirement_id = requirement["id"]
            if not isinstance(requirement_id, str) or not requirement_id:
                continue
            matching_ids.append(requirement_id)
    if len(matching_ids) == 1:
        requirement_id = matching_ids[0]
        parts = options[PROMPT_TEMPLATE_PARTS_KEY] if PROMPT_TEMPLATE_PARTS_KEY in options else None
        if not isinstance(parts, (list, tuple)):
            return 0
        ref_count = sum(
            1
            for part in parts
            if isinstance(part, Mapping)
            and ("kind" in part and part["kind"] == "interpretation_ref")
            and ("requirement_id" in part and part["requirement_id"] == requirement_id)
        )
        return 1 if ref_count >= 1 else 0
    if len(matching_ids) > 1:
        return len(matching_ids)
    # No matching pending vague_term requirement: the term is either wired by a
    # legacy ``{{interpretation:<term>}}`` placeholder (which coexists with the
    # auto-staged prompt-template / model-choice requirements) or not wired at
    # all. Mirror the resolver's legacy fall-back and count placeholders.
    prompt_template = options["prompt_template"] if "prompt_template" in options else None
    if isinstance(prompt_template, str):
        return sum(1 for term in _legacy_terms(prompt_template) if term == normalized_user_term)
    return 0


def _pending_authoring_shell(requirement: InterpretationRequirement) -> InterpretationRequirement:
    """Return the canonical persisted pending row without resolver evidence."""
    shell: InterpretationRequirement = {
        "id": requirement["id"],
        "kind": requirement["kind"],
        "user_term": requirement["user_term"],
        "status": "pending",
        "draft": requirement["draft"],
        "event_id": None,
        "accepted_value": None,
        "accepted_artifact_hash": None,
        "resolved_prompt_template_hash": None,
    }
    if "display_title" in requirement:
        shell["display_title"] = requirement["display_title"]
    return shell


def reopen_prompt_terms(options: Mapping[str, JsonValue]) -> tuple[list[InterpretationRequirement], str | None]:
    """Return the fork's review rows and the rendered text for a structured prompt."""
    rows = _requirements_by_id(options)
    parts = _prompt_parts(options)
    if parts is not None and "prompt_template" in options and _is_inline_prompt_blob(options["prompt_template"]):
        raise AuditIntegrityError("A file template cannot also have prompt parts")
    slots = {part["requirement_id"] for part in parts or () if part["kind"] == "interpretation_ref"}
    for key, row in rows.items():
        if row["kind"] == InterpretationKind.VAGUE_TERM.value and row["status"] == "resolved":
            if key not in slots:
                raise AuditIntegrityError("A resolved prompt term requires a matching slot")
            rows[key] = _pending_authoring_shell(row)
    rendered = _render_prompt_parts(parts, rows, unresolved_text=PENDING_INTERPRETATION_AUTHORING_TEXT) if parts is not None else None
    return list(rows.values()), rendered


def serialize_authoring_review_options(options: Mapping[str, Any]) -> dict[str, Any]:
    """Return an audit-safe composer payload with only pending review shells."""
    serialized = dict(options)
    if "approved_prompt_artifact_hash" in serialized:
        del serialized["approved_prompt_artifact_hash"]
    if SOURCE_AUTHORING_KEY in serialized:
        del serialized[SOURCE_AUTHORING_KEY]
    review_index = _validated_review_index(options)
    requirements = tuple(review_index.values()) if review_index else None
    if requirements is not None:
        parts = _prompt_parts(options)
        for requirement in requirements:
            if requirement["status"] != "resolved" or InterpretationKind(requirement["kind"]) is not InterpretationKind.VAGUE_TERM:
                continue
            if parts is None or not any(
                part["kind"] == "interpretation_ref" and part["requirement_id"] == requirement["id"] for part in parts
            ):
                raise ValueError("resolved vague-term review cannot round-trip without reconstructible prompt_template_parts")
        compact_shells = [
            {
                "id": requirement["id"],
                "kind": requirement["kind"],
                "user_term": requirement["user_term"],
                "status": "pending",
                "draft": requirement["draft"],
                **({"display_title": requirement["display_title"]} if "display_title" in requirement else {}),
            }
            for requirement in requirements
        ]
        serialized[INTERPRETATION_REQUIREMENTS_KEY] = compact_shells
        if parts is not None:
            pending_by_id = {row["id"]: _pending_authoring_shell(row) for row in requirements}
            serialized["prompt_template"] = _render_prompt_parts(
                parts,
                pending_by_id,
                unresolved_text=PENDING_INTERPRETATION_AUTHORING_TEXT,
            )
    return serialized


def _review_identity(requirement: InterpretationRequirement) -> tuple[str, InterpretationKind, str]:
    return (
        requirement["id"],
        InterpretationKind(requirement["kind"]),
        requirement["user_term"].strip(),
    )


def _validated_review_index(options: Mapping[str, Any]) -> dict[tuple[str, InterpretationKind, str], InterpretationRequirement]:
    requirements = _requirements(options) or ()
    by_identity: dict[tuple[str, InterpretationKind, str], InterpretationRequirement] = {}
    by_id: set[str] = set()
    by_kind_term: set[tuple[InterpretationKind, str]] = set()
    for requirement in requirements:
        identity = _review_identity(requirement)
        kind_term = (identity[1], identity[2])
        if identity in by_identity or identity[0] in by_id or kind_term in by_kind_term:
            raise ValueError(f"duplicate interpretation requirement identity {identity!r}")
        by_identity[identity] = requirement
        by_id.add(identity[0])
        by_kind_term.add(kind_term)
    return by_identity


def _require_resolved_review_coherence(
    requirement: InterpretationRequirement, *, component_id: str, component_type: Literal["source", "transform"]
) -> None:
    kind = InterpretationKind(requirement["kind"])
    problem = _resolved_evidence_problem(requirement, kind)
    if problem is not None:
        raise InterpretationReviewIntegrityError(
            f"resolved interpretation requirement {requirement['id']!r} on {component_type} {component_id!r} {problem}",
            component_id=component_id,
            component_type=component_type,
            kind=kind,
        )


def _node_review_artifact(
    node: NodeSpec,
    state: CompositionState,
    *,
    kind: InterpretationKind,
    user_term: str,
    graph: _OutputStreamGraph | None = None,
) -> str:
    if kind is InterpretationKind.LLM_PROMPT_TEMPLATE:
        anchor_hash = prompt_review_anchor_hash_from_options(node.options)
        if anchor_hash is not None:
            return anchor_hash
        prompt_template = node.options["prompt_template"] if "prompt_template" in node.options else None
        if type(prompt_template) is not str:
            raise ValueError(f"llm_prompt_template review on node {node.id!r} has no prompt_template")
        return stable_hash(prompt_template)
    if kind is InterpretationKind.LLM_MODEL_CHOICE:
        model = node.options["model"] if "model" in node.options else None
        if type(model) is not str:
            raise ValueError(f"llm_model_choice review on node {node.id!r} has no model")
        return model_choice_artifact_hash(model)
    if kind is InterpretationKind.PIPELINE_DECISION:
        validate_pipeline_decision_node_semantics(
            node=node,
            all_nodes=state.nodes,
            user_term=user_term,
            draft=None,
            context="reconcile_authoritative_reviews",
        )
        return pipeline_decision_artifact_hash(node, state, user_term=user_term, graph=graph)
    raise ValueError(f"review kind {kind.value!r} does not have a node artifact hash")


def _resolved_review_hash(requirement: InterpretationRequirement, kind: InterpretationKind) -> str:
    field = resolved_review_evidence_field(kind)
    value = requirement[field]
    if type(value) is not str or not value:
        raise ValueError(f"resolved interpretation requirement {requirement['id']!r} has no {field}")
    return value


def _vague_review_is_unchanged(
    previous: NodeSpec,
    proposed: NodeSpec,
    requirement: InterpretationRequirement,
    proposed_draft: str | None,
) -> bool:
    previous_parts = _prompt_parts(previous.options)
    proposed_parts = _prompt_parts(proposed.options)
    if previous_parts is None or proposed_parts is None:
        raise ValueError("resolved vague-term review cannot round-trip without prompt_template_parts")
    requirement_id = requirement["id"]
    if not any(part["kind"] == "interpretation_ref" and part["requirement_id"] == requirement_id for part in previous_parts):
        raise ValueError(f"resolved vague-term review {requirement_id!r} has no prompt_template_parts reference")
    if not any(part["kind"] == "interpretation_ref" and part["requirement_id"] == requirement_id for part in proposed_parts):
        raise ValueError(f"proposed vague-term review {requirement_id!r} has no prompt_template_parts reference")
    previous_prompt = previous.options["prompt_template"] if "prompt_template" in previous.options else None
    if type(previous_prompt) is not str:
        raise ValueError(f"resolved vague-term review {requirement_id!r} has no rendered prompt_template")
    # Both checks must stay invariant under SIBLING vague-term resolution: any
    # comparison against a hash frozen at this requirement's own resolution
    # moment goes permanently stale the instant a second term on the same
    # prompt resolves. So (1) the stored prompt must re-render from its own
    # parts + requirements (order-invariant tamper guard), and (2) the
    # requirement hash attests the accepted value alone.
    try:
        rendered_previous = _render_prompt_parts(
            previous_parts,
            _requirements_by_id(previous.options),
            unresolved_text=PENDING_INTERPRETATION_AUTHORING_TEXT,
        )
    except UnknownInterpretationRequirementError as exc:
        # This render checks the saved authoritative review, not the rejected
        # candidate. Preserve the existing-review repair path and withhold its
        # requirement inventory from candidate-specific guidance.
        raise InterpretationReviewIntegrityError(
            f"resolved vague-term review {requirement_id!r} prompt references unknown interpretation requirement {exc.requirement_id!r}",
            component_id=previous.id,
            component_type="transform",
            kind=InterpretationKind.VAGUE_TERM,
        ) from exc
    if rendered_previous != previous_prompt:
        raise InterpretationReviewIntegrityError(
            f"resolved vague-term review {requirement_id!r} prompt drifted from its parts render",
            component_id=previous.id,
            component_type="transform",
            kind=InterpretationKind.VAGUE_TERM,
        )
    if _resolved_review_hash(requirement, InterpretationKind.VAGUE_TERM) != stable_hash(requirement["accepted_value"]):
        raise InterpretationReviewIntegrityError(
            f"resolved vague-term review {requirement_id!r} hash drifted",
            component_id=previous.id,
            component_type="transform",
            kind=InterpretationKind.VAGUE_TERM,
        )
    # A round trip can repeat either the original draft or the user's amendment.
    if proposed_draft not in (requirement["draft"], requirement["accepted_value"]):
        return False
    return prompt_structure_hash(previous_parts) == prompt_structure_hash(proposed_parts)


def _wording_edit_reopens_its_prompt_review(candidate: NodeSpec) -> bool:
    """Whether a wording edit around carried terms is put to the user by a reopened prompt review.

    ``candidate`` is the proposed node with its carried rows in place. A
    resolved vague term keeps its accepted value across a wording edit only
    when the node has an ``llm_prompt_template`` review: that review is the
    review of the change. A term is carried only when the parts skeleton
    changed, and every prompt review anchor contains the skeleton hash
    (``prompt_review_anchor_hash_from_options``), so a review that exists has
    been reopened by the same edit; only its absence needs checking here. The
    length of the prompt plays no part; the prompt card has to show each
    carried term's accepted definition at its slot, whatever it shortens.

    A node where a query supplies its own template is never carried: that
    query bypasses the node-level slots, and reopening the terms is what lets
    ``unwired_vague_term_error`` refuse the edit as it did before.
    """
    if _prompt_template_review_requirement(candidate.options) is None:
        return False
    return "queries" not in candidate.options or vague_term_query_override_error(candidate.options["queries"]) is None


def _decision_applies(node: NodeSpec, *, user_term: str) -> bool:
    """Whether ``node`` is the kind of step a standing decision is about."""
    if user_term == GATE_CONDITION_AUTHORED_USER_TERM:
        return node.node_type == "gate"
    if user_term == WEB_SCRAPE_HTTP_IDENTITY_USER_TERM:
        return node.plugin == "web_scrape"
    if user_term == PROMPT_SHIELD_USER_TERM:
        return node.plugin == "azure_content_understanding" or node_has_capability(node, PluginCapability.LLM)
    raise ValueError(f"no standing decision has user_term {user_term!r}")


def _decision_matter_hash(
    node: NodeSpec,
    state: CompositionState,
    *,
    user_term: str,
    graph: _OutputStreamGraph | None = None,
) -> str | None:
    """The hash of what the decision is about, or ``None`` when the step does not state it yet."""
    try:
        return _node_review_artifact(node, state, kind=InterpretationKind.PIPELINE_DECISION, user_term=user_term, graph=graph)
    except ValueError:
        return None


def _standing_term(row: InterpretationRequirement) -> StandingDecisionTerm:
    user_term = row["user_term"].strip()
    for term in STANDING_DECISION_TERMS:
        if term == user_term:
            return term
    raise ValueError(f"no standing decision has user_term {user_term!r}")


def _standing_decision_rows(node: NodeSpec) -> tuple[InterpretationRequirement, ...]:
    return tuple(
        row
        for row in _validated_review_index(node.options).values()
        if row["kind"] == InterpretationKind.PIPELINE_DECISION.value and row["user_term"].strip() in STANDING_PIPELINE_DECISION_USER_TERMS
    )


_DECISION_STEP_WORDS: Final[Mapping[str, str]] = MappingProxyType(
    {
        GATE_CONDITION_AUTHORED_USER_TERM: "a gate",
        WEB_SCRAPE_HTTP_IDENTITY_USER_TERM: "a web_scrape step",
        PROMPT_SHIELD_USER_TERM: "an LLM step",
    }
)


def _refuse_unfit_decision_rows(previous: CompositionState, proposed: CompositionState) -> None:
    """Refuse a decision row a write brings in under another name, or on a step it is not about.

    A row that stood on a step it was not about before this write is left
    alone: it must not stop the writes that repair the draft. A row that stood
    on its own kind of step is judged again, so the write that makes another
    kind of step out of that one cannot take the row along.
    """
    decision = InterpretationKind.PIPELINE_DECISION.value
    for source_name, source in proposed.sources.items():
        before = previous.sources[source_name] if source_name in previous.sources else None
        stood = _validated_review_index(before.options) if before is not None else {}
        for identity, row in _validated_review_index(source.options).items():
            if row["kind"] == decision and identity not in stood:
                raise ValueError(
                    f"a pipeline_decision is about a step, and {source_component_id(source_name)!r} is a source; remove the row"
                )
    previous_nodes = {node.id: node for node in previous.nodes}
    for node in proposed.nodes:
        earlier = previous_nodes[node.id] if node.id in previous_nodes else None
        stood = _validated_review_index(earlier.options) if earlier is not None else {}
        for identity, row in _validated_review_index(node.options).items():
            if row["kind"] != decision:
                continue
            user_term = row["user_term"]
            term_error = composer_pipeline_decision_user_term_error(user_term=user_term, context=f"node {node.id!r}")
            if term_error is not None:
                raise ValueError(term_error)
            if user_term not in STANDING_PIPELINE_DECISION_USER_TERMS or _decision_applies(node, user_term=user_term):
                continue
            if earlier is not None and identity in stood and not _decision_applies(earlier, user_term=user_term):
                continue
            raise ValueError(
                f"the decision {user_term!r} is about {_DECISION_STEP_WORDS[user_term]}, and node {node.id!r} is none; "
                "move the row to that step or remove it"
            )


def _open_decision_row(node_id: str, user_term: str) -> InterpretationRequirement:
    return InterpretationRequirement(
        id=f"{user_term}:{node_id}",
        kind=InterpretationKind.PIPELINE_DECISION.value,
        user_term=user_term,
        status="pending",
        draft=NO_LLM_TEXT_DRAFT,
        event_id=None,
        accepted_value=None,
        accepted_artifact_hash=None,
        resolved_prompt_template_hash=None,
    )


def _kept_decision_row(
    earlier: NodeSpec,
    earlier_state: CompositionState,
    earlier_graph: _OutputStreamGraph,
    row: InterpretationRequirement,
    node: NodeSpec,
    state: CompositionState,
    graph: _OutputStreamGraph,
) -> InterpretationRequirement:
    """The row a step keeps when a write leaves it out: as it stood for equal matter, open for changed matter."""
    user_term = row["user_term"].strip()
    earlier_hash = _decision_matter_hash(earlier, earlier_state, user_term=user_term, graph=earlier_graph)
    if row["status"] == "resolved":
        _require_resolved_review_coherence(row, component_id=earlier.id, component_type="transform")
        if row["accepted_artifact_hash"] != earlier_hash:
            raise InterpretationReviewIntegrityError(
                f"resolved interpretation requirement {row['id']!r} hash drifted",
                component_id=earlier.id,
                component_type="transform",
                kind=InterpretationKind.PIPELINE_DECISION,
            )
    if earlier_hash is None or earlier_hash != _decision_matter_hash(node, state, user_term=user_term, graph=graph):
        return _open_decision_row(node.id, user_term)
    return row


def _stands_as_it_was(
    node: NodeSpec,
    state: CompositionState,
    graph: _OutputStreamGraph,
    before: NodeSpec,
    earlier_state: CompositionState,
    earlier_graph: _OutputStreamGraph,
    *,
    user_term: StandingDecisionTerm,
) -> bool:
    """Whether both are the kind of step the decision is about, with the same decided matter."""
    if not _decision_applies(node, user_term=user_term) or not _decision_applies(before, user_term=user_term):
        return False
    if user_term == PROMPT_SHIELD_USER_TERM:
        # Asked for every LLM step of the draft, so the graphs are built once by the caller.
        return _prompt_shield_matter(node, state, graph=graph) == _prompt_shield_matter(before, earlier_state, graph=earlier_graph)
    matter = _decision_matter_hash(node, state, user_term=user_term, graph=graph)
    return matter is not None and matter == _decision_matter_hash(before, earlier_state, user_term=user_term, graph=earlier_graph)


class _DecisionsLeftOut(NamedTuple):
    """What a write owes: open or kept rows by node id, and the note its draft carries on."""

    rows: dict[str, list[InterpretationRequirement]]
    owed_decisions: dict[StandingDecisionTerm, tuple[str, ...]]


def _decisions_left_out(
    earlier_drafts: Sequence[tuple[CompositionState, _OutputStreamGraph]],
    proposed: CompositionState,
    proposed_graph: _OutputStreamGraph,
) -> _DecisionsLeftOut:
    """The decisions ``proposed`` owes and does not carry.

    A write never settles a decision by leaving out its row. Against each
    earlier state:

    - a step that still stands keeps its row, open again when the decided
      matter changed;
    - where a decided step is gone, or is another kind of step now, every
      step of that kind owes the decision, except those that stand as they
      were. Nothing about ids, names or values is compared to guess a
      successor.

    The second rule outlasts the write: the draft notes the kind and the
    steps that stood (``PipelineMetadata.owed_decisions``), and each later
    write applies the rule to the draft before it. A step that goes or
    changes leaves the note, so its name is no exception when it returns.
    What the write itself says in the note is never read.

    A shield decision is settled by an authorized shield on every path to its
    LLM step, for as long as the shield stands. A row counts only under its
    own kind and term.
    """
    present: set[tuple[str, str]] = {(node.id, _standing_term(row)) for node in proposed.nodes for row in _standing_decision_rows(node)}
    owed: dict[str, list[InterpretationRequirement]] = {}

    def owe(node: NodeSpec, row: InterpretationRequirement) -> None:
        user_term = row["user_term"].strip()
        if (node.id, user_term) in present:
            return
        if user_term == PROMPT_SHIELD_USER_TERM and _llm_has_authorized_shield_upstream(node, proposed_graph):
            return
        present.add((node.id, user_term))
        owed.setdefault(node.id, []).append(row)

    proposed_by_id = {node.id: node for node in proposed.nodes}
    standing: dict[StandingDecisionTerm, set[str]] = {}
    for earlier, earlier_graph in earlier_drafts:
        # Each kind this write or an earlier one lost, with the steps that may stand without a decision.
        excepted = {term: set(node_ids) for term, node_ids in earlier.metadata.owed_decisions.items()}
        for earlier_node in earlier.nodes:
            for row in _standing_decision_rows(earlier_node):
                user_term = _standing_term(row)
                if not _decision_applies(earlier_node, user_term=user_term):
                    continue
                node = proposed_by_id[earlier_node.id] if earlier_node.id in proposed_by_id else None
                if (
                    node is not None
                    and _decision_applies(node, user_term=user_term)
                    and not (user_term == PROMPT_SHIELD_USER_TERM and _llm_has_authorized_shield_upstream(node, proposed_graph))
                ):
                    if (node.id, user_term) not in present:
                        owe(node, _kept_decision_row(earlier_node, earlier, earlier_graph, row, node, proposed, proposed_graph))
                    continue
                if user_term not in excepted:
                    excepted[user_term] = {candidate.id for candidate in earlier.nodes}
                # Gone, or settled by a shield: without that shield the step owes the decision again.
                excepted[user_term].discard(earlier_node.id)
        if not excepted:
            continue
        for user_term, node_ids in excepted.items():
            still = {
                before.id
                for before in earlier.nodes
                if before.id in node_ids
                and before.id in proposed_by_id
                and _stands_as_it_was(
                    proposed_by_id[before.id], proposed, proposed_graph, before, earlier, earlier_graph, user_term=user_term
                )
            }
            standing[user_term] = standing[user_term] & still if user_term in standing else still
    for user_term, node_ids in standing.items():
        for node in proposed.nodes:
            if node.id not in node_ids and _decision_applies(node, user_term=user_term):
                owe(node, _open_decision_row(node.id, user_term))
    return _DecisionsLeftOut(owed, {term: tuple(sorted(standing[term])) for term in STANDING_DECISION_TERMS if term in standing})


def _steps_of_the_kind(state: CompositionState, *, user_term: StandingDecisionTerm) -> tuple[str, ...]:
    return tuple(sorted(node.id for node in state.nodes if _decision_applies(node, user_term=user_term)))


def owed_decisions_after_choice(left: PipelineMetadata, chosen: CompositionState) -> CompositionState:
    """The draft the user picks (an import, a restore), with the note of the draft it replaces.

    Its steps stand as the user picked them; a later step of a noted kind
    still owes the decision. The chosen draft's own note is joined to it. A
    note lists the steps that may stand WITHOUT a decision, so the shorter list
    asks for more: where both name a kind, the chosen draft's own list, a part
    of its steps, takes the place of all its steps. A step that went after the
    chosen draft was written stands in it again and is listed like the others.
    """
    noted = {term: _steps_of_the_kind(chosen, user_term=term) for term in left.owed_decisions}
    owed_decisions = {**noted, **chosen.metadata.owed_decisions}
    return replace(chosen, metadata=replace(chosen.metadata, owed_decisions=owed_decisions))


def metadata_after_decision(state: CompositionState, *, node_id: str, user_term: str) -> PipelineMetadata:
    """The note after the user decided on ``node_id``: a decision on a step that is not excepted ends it.

    It stays while a shield alone settles the decision on another such step:
    the user has not been asked about that one.
    """
    owed_decisions = dict(state.metadata.owed_decisions)
    for term, node_ids in state.metadata.owed_decisions.items():
        if term != user_term.strip() or node_id in node_ids:
            continue
        asked = {node.id for node in state.nodes for row in _standing_decision_rows(node) if _standing_term(row) == term}
        if set(_steps_of_the_kind(state, user_term=term)) <= asked.union(node_ids):
            del owed_decisions[term]
    return replace(state.metadata, owed_decisions=owed_decisions)


def _profile_supplies_the_model(node: NodeSpec) -> bool:
    """Whether the operator's profile names the model and the step names none, so no model review is due."""
    model = node.options["model"] if "model" in node.options else None
    return node.plugin == "llm" and model is None and _node_str_option(node, "profile") is not None


def _reconcile_node_options(
    previous: NodeSpec | None,
    proposed: NodeSpec,
    *,
    left_out_decisions: Sequence[InterpretationRequirement],
    previous_state: CompositionState,
    previous_graph: _OutputStreamGraph,
    proposed_state: CompositionState,
    proposed_graph: _OutputStreamGraph,
) -> Mapping[str, Any]:
    proposed_index = _validated_review_index(proposed.options)
    previous_index = _validated_review_index(previous.options) if previous is not None and previous.plugin == proposed.plugin else {}
    for identity, stored_row in previous_index.items():
        if is_server_staged_review(stored_row["kind"], stored_row["user_term"]) and identity not in proposed_index:
            proposed_index[identity] = stored_row
    options = dict(proposed.options)
    if "approved_prompt_artifact_hash" in options:
        del options["approved_prompt_artifact_hash"]
    reconciled: list[InterpretationRequirement] = []
    carried_prompt_review = False
    # Position in ``reconciled`` -> the pending shell to fall back to, for each
    # vague term carried although the wording around its slot changed.
    carried_across_wording_edit: dict[int, InterpretationRequirement] = {}

    for identity, proposed_requirement in proposed_index.items():
        requirement_id, kind, user_term = identity
        shell = _pending_authoring_shell(proposed_requirement)
        if (
            kind is InterpretationKind.PIPELINE_DECISION
            and user_term == PROMPT_SHIELD_USER_TERM
            and _llm_has_authorized_shield_upstream(proposed, proposed_graph)
        ):
            continue
        if kind is InterpretationKind.LLM_MODEL_CHOICE and _profile_supplies_the_model(proposed):
            continue
        previous_requirement = previous_index[identity] if identity in previous_index else None
        if (
            kind is InterpretationKind.PIPELINE_DECISION
            and user_term in (RAW_HTML_CLEANUP_USER_TERM, PROMPT_SHIELD_USER_TERM)
            and previous is not None
            and previous_requirement is not None
            and shell["draft"] == previous_requirement["draft"]
            and _decision_matter_hash(previous, previous_state, user_term=user_term, graph=previous_graph)
            != _decision_matter_hash(proposed, proposed_state, user_term=user_term, graph=proposed_graph)
        ):
            shell["draft"] = NO_LLM_TEXT_DRAFT
        if previous is None or previous_requirement is None or previous_requirement["status"] != "resolved":
            reconciled.append(shell)
            continue

        _require_resolved_review_coherence(previous_requirement, component_id=previous.id, component_type="transform")
        if kind is InterpretationKind.VAGUE_TERM:
            unchanged = _vague_review_is_unchanged(previous, proposed, previous_requirement, proposed_requirement["draft"])
            if not unchanged and proposed_requirement["draft"] in (previous_requirement["draft"], previous_requirement["accepted_value"]):
                # Carry unless the term itself changed. The checks above hold:
                # the slot is still referenced, the stored evidence is intact,
                # and the row attests its accepted value alone, so wording
                # edited elsewhere in the prompt leaves the acceptance standing.
                # Whether a reopened prompt review puts the edit to the user
                # is decided below, once every row is reconciled.
                carried_across_wording_edit[len(reconciled)] = shell
                unchanged = True
        elif kind is InterpretationKind.INVENTED_SOURCE:
            raise ValueError("invented_source review cannot target a transform node")
        else:
            # The PREVIOUS node carries the resolved row, so a failure to derive
            # its artifact is drift of that review (the materializer's
            # pipeline-decision guard types the same failure). The PROPOSED
            # node's derivation below stays a plain edit refusal.
            try:
                previous_artifact = _node_review_artifact(
                    previous,
                    previous_state,
                    kind=kind,
                    user_term=user_term,
                    graph=previous_graph,
                )
            except ValueError as exc:
                raise InterpretationReviewIntegrityError(
                    str(exc),
                    component_id=previous.id,
                    component_type="transform",
                    kind=kind,
                ) from exc
            stored_artifact = _resolved_review_hash(previous_requirement, kind)
            if stored_artifact != previous_artifact:
                raise InterpretationReviewIntegrityError(
                    f"resolved interpretation requirement {requirement_id!r} hash drifted",
                    component_id=previous.id,
                    component_type="transform",
                    kind=kind,
                )
            proposed_artifact = _node_review_artifact(
                proposed,
                proposed_state,
                kind=kind,
                user_term=user_term,
                graph=proposed_graph,
            )
            unchanged = proposed_artifact == previous_artifact
            if unchanged and is_server_staged_review(proposed_requirement["kind"], proposed_requirement["user_term"]):
                unchanged = _authored_options_hash(previous) == _authored_options_hash(proposed)
        if unchanged:
            reconciled.append(previous_requirement.copy())
            carried_prompt_review = carried_prompt_review or kind in (
                InterpretationKind.VAGUE_TERM,
                InterpretationKind.LLM_PROMPT_TEMPLATE,
            )
        else:
            reconciled.append(shell)

    if carried_across_wording_edit and not _wording_edit_reopens_its_prompt_review(
        replace(proposed, options={**options, INTERPRETATION_REQUIREMENTS_KEY: reconciled})
    ):
        for position, pending_shell in carried_across_wording_edit.items():
            reconciled[position] = pending_shell
        carried_prompt_review = any(
            row["status"] == "resolved"
            and InterpretationKind(row["kind"]) in (InterpretationKind.VAGUE_TERM, InterpretationKind.LLM_PROMPT_TEMPLATE)
            for row in reconciled
        )

    # Decision rows stand beside the prompt reviews and take no part in them.
    reconciled.extend(row.copy() for row in left_out_decisions)
    if reconciled:
        options[INTERPRETATION_REQUIREMENTS_KEY] = reconciled
    elif INTERPRETATION_REQUIREMENTS_KEY in options:
        del options[INTERPRETATION_REQUIREMENTS_KEY]

    parts = _prompt_parts(options)
    if parts is not None:
        requirements_by_id = _requirements_by_id(options)
        rendered = _render_prompt_parts(
            parts,
            requirements_by_id,
            unresolved_text=PENDING_INTERPRETATION_AUTHORING_TEXT,
            component_id=proposed.id,
        )
        options["prompt_template"] = rendered
    if carried_prompt_review:
        options["approved_prompt_artifact_hash"] = approved_prompt_artifact_hash_from_options(options)
    return options


def _reconcile_source_options(
    previous: SourceSpec | None,
    proposed: SourceSpec,
    *,
    component_id: str,
) -> Mapping[str, Any]:
    proposed_index = _validated_review_index(proposed.options)
    previous_index = _validated_review_index(previous.options) if previous is not None and previous.plugin == proposed.plugin else {}
    omitted_server_rows: set[_ReviewIdentity] = set()
    if stamp_source_options_with_guarantees(proposed.options, ()) is None:
        proposed_index = {
            identity: row for identity, row in proposed_index.items() if identity[1] is not InterpretationKind.SOURCE_DATA_CONTRACT
        }
    else:
        for identity, stored_row in previous_index.items():
            if identity[1] is InterpretationKind.SOURCE_DATA_CONTRACT and identity not in proposed_index:
                proposed_index[identity] = stored_row
                omitted_server_rows.add(identity)
    proposed_authoring = _source_authoring_metadata(proposed.options)
    previous_authoring = _source_authoring_metadata(previous.options) if previous is not None else None
    proposed_invented = _requirement_for_kind(tuple(proposed_index.values()), InterpretationKind.INVENTED_SOURCE)
    previous_invented = _requirement_for_kind(tuple(previous_index.values()), InterpretationKind.INVENTED_SOURCE)
    if proposed_authoring is not None and _is_llm_authored_modality(proposed_authoring["modality"]):
        # A historical orphan may be present on another source while this
        # mutation repairs one source at a time. Carry that exact untouched
        # source through; the read-side orphan gate still blocks execution.
        # Any new source or edit to the orphan must stage its missing row.
        unchanged_existing_orphan = previous is not None and previous == proposed and previous_invented is None
        if proposed_invented is None and not unchanged_existing_orphan:
            raise ValueError(
                f"LLM-authored source {component_id!r} requires an invented_source interpretation_requirements row. "
                "Keep the existing row, or rebind the source blob to stage its exact content before requesting review."
            )
    previous_blob_ref = previous.options["blob_ref"] if previous is not None and "blob_ref" in previous.options else None
    proposed_blob_ref = proposed.options["blob_ref"] if "blob_ref" in proposed.options else None
    if (
        previous_authoring is not None
        and _is_llm_authored_modality(previous_authoring["modality"])
        and proposed_authoring is None
        and not (
            (type(proposed_blob_ref) is str and proposed_blob_ref != previous_blob_ref)
            or (proposed.plugin == "blob_rows" and bool(proposed.options.get("blobs")))
        )
    ):
        raise ValueError(
            f"LLM-authored source {component_id!r} cannot lose generated-source provenance through a source-options replacement. "
            "Rebind a different user-uploaded blob through set_source_from_blob or set_source_from_blobs, "
            "or remove the source if that graph edit is intended."
        )
    same_reviewed_content = (
        previous is not None
        and previous.plugin == proposed.plugin
        and previous_authoring is not None
        and proposed_authoring is not None
        and previous_authoring["modality"] == proposed_authoring["modality"]
        and previous_authoring["content_hash"] == proposed_authoring["content_hash"]
        and (proposed.plugin != "blob_rows" or previous.options["blobs"] == proposed.options["blobs"])
    )
    same_artifact_binding = (
        same_reviewed_content
        and previous is not None
        and (type(previous_blob_ref) is str or proposed.plugin == "blob_rows")
        and previous_blob_ref == proposed_blob_ref
        and previous.options.get("path") == proposed.options.get("path")
    )
    if (
        proposed_authoring is not None
        and _is_llm_authored_modality(proposed_authoring["modality"])
        and proposed_invented is not None
        and (not same_artifact_binding or previous_invented is None)
    ):
        draft = proposed_invented["draft"]
        if type(draft) is not str or sha256(draft.encode("utf-8")).hexdigest() != proposed_authoring["content_hash"]:
            raise ValueError(
                f"LLM-authored source {component_id!r} invented_source draft does not match its bound content hash. "
                "Rebind the source blob to stage the exact artifact bytes before requesting review."
            )
    if same_artifact_binding and proposed_invented is not None:
        if previous_invented is not None and _review_identity(previous_invented) != _review_identity(proposed_invented):
            raise ValueError(f"LLM-authored source {component_id!r} cannot change its invented_source review identity without rebinding")
        if previous_invented is not None and previous_invented["draft"] != proposed_invented["draft"]:
            raise ValueError(f"LLM-authored source {component_id!r} cannot change its invented_source draft without rebinding")
    options = dict(proposed.options)
    reconciled: list[InterpretationRequirement] = []
    for identity, proposed_requirement in proposed_index.items():
        requirement_id, kind, _user_term = identity
        shell = _pending_authoring_shell(proposed_requirement)
        previous_requirement = previous_index[identity] if identity in previous_index else None
        if kind is InterpretationKind.SOURCE_DATA_CONTRACT:
            if identity in omitted_server_rows and previous_requirement is not None and previous_requirement["status"] != "resolved":
                reconciled.append(previous_requirement.copy())
                continue
            # The acknowledged artifact binds the contract semantics and
            # demand FIELD SET, which are facts about the whole graph rather
            # than about this source's own options, so this per-source
            # reconciliation cannot judge graph drift. It can and must
            # validate the accepted-value/hash pair and require the proposed
            # source to retain the resolver-stamped guarantee before
            # preserving current authority. The pending-site enumerator
            # recomputes live graph demand on every read.
            if previous is None or previous_requirement is None or previous_requirement["status"] != "resolved":
                reconciled.append(shell)
                continue
            _require_resolved_review_coherence(previous_requirement, component_id=component_id, component_type="source")
            acknowledged_fields = resolved_source_data_contract_fields(previous_requirement)
            if acknowledged_fields is None:
                raise InterpretationReviewIntegrityError(
                    f"resolved interpretation requirement {requirement_id!r} evidence drifted",
                    component_id=component_id,
                    component_type="source",
                    kind=InterpretationKind.SOURCE_DATA_CONTRACT,
                )
            proposed_guaranteed_fields = _observed_source_guaranteed_fields(proposed.options)
            if proposed_guaranteed_fields is None or not frozenset(acknowledged_fields) <= proposed_guaranteed_fields:
                reconciled.append(shell)
                continue
            reconciled.append(previous_requirement.copy())
            continue
        if kind is not InterpretationKind.INVENTED_SOURCE:
            if previous_requirement is not None and previous_requirement["status"] == "resolved":
                raise ValueError(f"review kind {kind.value!r} cannot target source {component_id!r}")
            reconciled.append(shell)
            continue
        if same_artifact_binding and previous_requirement is not None and previous_requirement["status"] != "resolved":
            # Preserve the event link along with the exact pending draft. A
            # harmless options edit must not turn a requestable card into an
            # orphan while the source artifact is unchanged.
            reconciled.append(previous_requirement.copy())
            continue
        if previous is None or previous_requirement is None or previous_requirement["status"] != "resolved":
            reconciled.append(shell)
            continue

        _require_resolved_review_coherence(previous_requirement, component_id=component_id, component_type="source")
        if previous_authoring is None or proposed_authoring is None:
            raise ValueError("invented_source review requires reconstructible source_authoring metadata")
        stored_artifact = _resolved_review_hash(previous_requirement, kind)
        if stored_artifact != previous_authoring["content_hash"]:
            raise InterpretationReviewIntegrityError(
                f"resolved interpretation requirement {requirement_id!r} hash drifted",
                component_id=component_id,
                component_type="source",
                kind=InterpretationKind.INVENTED_SOURCE,
            )
        # Accepted invented-source review follows coherent authored bytes for
        # this named source and plugin. Pending drafts still require the exact
        # blob/path binding above, because they have no accepted proof to carry.
        if same_reviewed_content and source_read_settings(previous) == source_read_settings(proposed):
            reconciled.append(previous_requirement.copy())
            options[SOURCE_AUTHORING_KEY] = dict(previous_authoring)
        else:
            options[SOURCE_AUTHORING_KEY] = {**proposed_authoring, "review_event_id": None, "resolved_kind": None}
            reconciled.append(shell)

    if reconciled:
        options[INTERPRETATION_REQUIREMENTS_KEY] = reconciled
    elif INTERPRETATION_REQUIREMENTS_KEY in options:
        del options[INTERPRETATION_REQUIREMENTS_KEY]
    return options


def _identical_json_value(left: Any, right: Any) -> bool:
    """Exact equality of two thawed JSON values: same types, key order and float bits.

    Plain ``==`` is too loose to decide "nothing changed": ``1 == True``,
    ``1 == 1.0`` and ``0.0 == -0.0`` all hold, and dict equality ignores key
    order, yet each of those differences survives into persisted bytes.
    """
    if type(left) is not type(right):
        return False
    if type(left) is dict:
        return list(left) == list(right) and all(_identical_json_value(left[key], right[key]) for key in left)
    if type(left) is list:
        return len(left) == len(right) and all(_identical_json_value(a, b) for a, b in zip(left, right, strict=True))
    if type(left) is float:
        return bool(left.hex() == right.hex())
    return bool(left == right)


def _kept_unless_reconciled_differently[SpecT: (NodeSpec, SourceSpec)](spec: SpecT, reconciled: Mapping[str, Any]) -> SpecT:
    """Return ``spec`` itself when reconciliation reproduced its options exactly.

    The reconcilers start from ``dict(spec.options)``, so every key they did not
    rewrite still holds the original object and is settled by identity; only
    the few rewritten keys (review rows, rendered prompt, approval hash,
    authoring metadata) are thawed and compared. That is far cheaper than the
    ``replace`` it avoids, which re-validates and re-freezes every option.
    Otherwise the result is ``replace(spec, options=reconciled)``, as before.
    """
    original = spec.options
    if list(original) == list(reconciled) and all(
        reconciled[key] is original[key] or _identical_json_value(deep_thaw(reconciled[key]), deep_thaw(original[key])) for key in original
    ):
        return spec
    return replace(spec, options=reconciled)


# The approvals that say "this is what the step holds": each stores the hash of what the user was shown.
_CONTENT_BOUND_NODE_REVIEWS: Final[frozenset[InterpretationKind]] = frozenset(
    {
        InterpretationKind.LLM_PROMPT_TEMPLATE,
        InterpretationKind.LLM_MODEL_CHOICE,
        InterpretationKind.PIPELINE_DECISION,
    }
)

_ReviewIdentity = tuple[str, InterpretationKind, str]


def _open_row_for_present_content(
    node: NodeSpec, row: InterpretationRequirement, kind: InterpretationKind
) -> InterpretationRequirement | None:
    """The pending form of ``row`` with what the step holds now, or ``None`` when there is nothing to show."""
    pending = _pending_authoring_shell(row)
    if kind is InterpretationKind.LLM_PROMPT_TEMPLATE:
        draft = prompt_review_draft_from_options(node.options)
    elif kind is InterpretationKind.LLM_MODEL_CHOICE:
        draft = _node_str_option(node, "model")
    elif kind is InterpretationKind.PIPELINE_DECISION:
        # The card reads the values from the step. What the LLM wrote was about other values.
        draft = NO_LLM_TEXT_DRAFT
    else:
        return pending
    if not draft:
        return None
    pending["draft"] = draft
    return pending


def _unfit_review_rows(
    node: NodeSpec, state: CompositionState, *, graph: _OutputStreamGraph | None = None
) -> dict[_ReviewIdentity, InterpretationRequirement]:
    """The approvals on ``node`` that are not about what it holds now, each in its open form.

    Only a well-formed approval is judged. A damaged row, and a row whose
    present content cannot be named, are left to the readers that refuse them.
    ``graph`` is the stream graph of ``state``, for a caller that judges every step.
    """
    if INTERPRETATION_REQUIREMENTS_KEY not in node.options:
        return {}
    try:
        rows = _requirements(node.options) or ()
    except (KeyError, TypeError, ValueError):
        return {}
    unfit: dict[_ReviewIdentity, InterpretationRequirement] = {}
    for row in rows:
        kind = InterpretationKind(row["kind"])
        if kind not in _CONTENT_BOUND_NODE_REVIEWS or not resolved_review_evidence_is_coherent(row, kind):
            continue
        if kind is not InterpretationKind.PIPELINE_DECISION and node.plugin != "llm":
            continue
        if kind is InterpretationKind.LLM_MODEL_CHOICE and _node_str_option(node, "profile") is not None:
            continue  # the operator's profile chose the model
        approved = row[resolved_review_evidence_field(kind)]
        if not is_lower_sha256_hex(approved):
            continue
        try:
            present = _node_review_artifact(node, state, kind=kind, user_term=row["user_term"], graph=graph)
            pending = None if approved == present else _open_row_for_present_content(node, row, kind)
        except (KeyError, TypeError, ValueError):
            continue
        if pending is not None:
            unfit[_review_identity(row)] = pending
    return unfit


def _with_rows(node: NodeSpec, replacements: Mapping[_ReviewIdentity, InterpretationRequirement]) -> NodeSpec:
    if not replacements:
        return node
    stored = node.options[INTERPRETATION_REQUIREMENTS_KEY]
    rows = [
        replacements[identity] if (identity := _review_identity(row)) in replacements else kept
        for kept, row in zip(stored, _requirements(node.options) or (), strict=True)
    ]
    return replace(node, options={**node.options, INTERPRETATION_REQUIREMENTS_KEY: rows})


def keep_matching_shield_decisions(
    current: CompositionState, chosen: CompositionState, *, documents_only: bool = False
) -> CompositionState:
    """A revert or fork can select a pending version of the exact inputs since acknowledged."""
    before = {n.id: n for n in current.nodes}
    old_graph = _output_stream_graph(current.nodes, current.sources)
    graph = _output_stream_graph(chosen.nodes, chosen.sources)
    replacements: dict[str, NodeSpec] = {}
    for node in chosen.nodes:
        if documents_only and not _document_model(node):
            continue
        if node.id not in before or not _llm_has_shield_recommendation(node):
            continue
        prior = before[node.id]
        for row in _standing_decision_rows(prior):
            if _standing_term(row) != PROMPT_SHIELD_USER_TERM or not resolved_review_evidence_is_coherent(
                row, InterpretationKind.PIPELINE_DECISION
            ):
                continue
            if row["accepted_artifact_hash"] != _prompt_shield_artifact_hash(prior, current, graph=old_graph):
                continue
            if row["accepted_artifact_hash"] != _prompt_shield_artifact_hash(node, chosen, graph=graph):
                continue
            for identity, target in _validated_review_index(node.options).items():
                if identity[1:] == _review_identity(row)[1:] and target["status"] == "pending":
                    replacements[node.id] = _with_rows(node, {identity: row})
    if not replacements:
        return chosen
    return replace(chosen, nodes=tuple(replacements[n.id] if n.id in replacements else n for n in chosen.nodes))


def with_unfit_reviews_open(node: NodeSpec, state: CompositionState) -> NodeSpec:
    """``node`` of ``state`` as its reviews stand: an approval of other content counts as not given.

    The user approved what the card showed. When the step holds something
    else, the approval is not about it, so the decision is open again with the
    present content as its draft. Nothing is approved here and nothing is
    stored: the answer follows from the draft each time it is read. The same
    object comes back when every approval fits.
    """
    return _with_rows(node, _unfit_review_rows(node, state))


_UnfitReviews = dict[str, dict[_ReviewIdentity, InterpretationRequirement]]


def _unfit_reviews_by_step(
    state: CompositionState,
    *,
    graph: _OutputStreamGraph | None = None,
) -> _UnfitReviews:
    """:func:`_unfit_review_rows` of every step that has any."""
    if not any(INTERPRETATION_REQUIREMENTS_KEY in node.options for node in state.nodes):
        return {}
    stream_graph = _output_stream_graph(state.nodes, state.sources) if graph is None else graph
    found = {node.id: _unfit_review_rows(node, state, graph=stream_graph) for node in state.nodes}
    return {node_id: rows for node_id, rows in found.items() if rows}


def _with_reviews_open(state: CompositionState, unfit: _UnfitReviews) -> CompositionState:
    if not unfit:
        return state
    return replace(state, nodes=tuple(_with_rows(node, unfit[node.id]) if node.id in unfit else node for node in state.nodes))


def open_unfit_reviews(state: CompositionState, *, graph: _OutputStreamGraph | None = None) -> CompositionState:
    """``state`` with :func:`with_unfit_reviews_open` applied to every step; the same object when nothing changes."""
    return _with_reviews_open(state, _unfit_reviews_by_step(state, graph=graph))


def _with_earlier_unfit_reviews_open(
    proposed: CompositionState,
    earlier: _UnfitReviews,
    *,
    graph: _OutputStreamGraph,
) -> CompositionState:
    """Open in ``proposed`` the approvals that already did not fit before this write, and no others.

    An approval that stops fitting with this write is judged by the
    reconciliation itself.
    """
    if not earlier:
        return proposed
    still_unfit: _UnfitReviews = {}
    for node in proposed.nodes:
        if node.id in earlier:
            rows = _unfit_review_rows(node, proposed, graph=graph)
            still_unfit[node.id] = {identity: row for identity, row in rows.items() if identity in earlier[node.id]}
    return _with_reviews_open(proposed, {node_id: rows for node_id, rows in still_unfit.items() if rows})


def reconcile_authoritative_reviews(
    previous: CompositionState,
    proposed: CompositionState,
    *,
    turn_start: CompositionState | None,
) -> CompositionState:
    """Rehydrate only coherent, still-applicable server-owned review evidence.

    A decision the write leaves out stays owed (:func:`_decisions_left_out`),
    measured against ``previous`` and against ``turn_start``, the draft the
    user last saw: between two writes of one turn the user has decided
    nothing. ``turn_start`` is ``None`` only for a caller that has no turn.
    The note of owed decisions in ``proposed`` comes from here alone.

    Every source and node is reconciled (and so validated) exactly as before.
    A component whose reconciled options reproduce its own options exactly is
    kept as the same object, and when every component is kept the result is
    ``proposed`` itself, so instance identity — and the content-hash memo on
    it — survives a no-op reconciliation.

    ``previous`` is the stored state. A pipeline_decision review in it whose
    term this release does not register cannot be carried forward or
    re-hashed, so it is refused with
    :class:`UnregisteredStoredDecisionReviewError` before any component is
    reconciled, never left behind.

    An approval that already did not fit in ``previous`` is an open decision
    (:func:`open_unfit_reviews`): the write goes through and carries it open.
    """
    refuse_unregistered_stored_decision_reviews(previous)
    previous_graph = _output_stream_graph(previous.nodes, previous.sources)
    proposed_graph = _output_stream_graph(proposed.nodes, proposed.sources)
    unfit = _unfit_reviews_by_step(previous, graph=previous_graph)
    proposed = _with_earlier_unfit_reviews_open(proposed, unfit, graph=proposed_graph)
    opened_previous = _with_reviews_open(previous, unfit)
    earlier_drafts = [(opened_previous, previous_graph)]
    if turn_start is not None and turn_start is not previous:
        refuse_unregistered_stored_decision_reviews(turn_start)
        turn_start_graph = _output_stream_graph(turn_start.nodes, turn_start.sources)
        earlier_drafts.append((open_unfit_reviews(turn_start, graph=turn_start_graph), turn_start_graph))
    previous = opened_previous
    _refuse_unfit_decision_rows(previous, proposed)
    previous_sources = previous.sources
    reconciled_sources: dict[str, SourceSpec] = {}
    for source_name, source in proposed.sources.items():
        source_options = _reconcile_source_options(
            previous_sources[source_name] if source_name in previous_sources else None,
            source,
            component_id=source_component_id(source_name),
        )
        reconciled_sources[source_name] = _kept_unless_reconciled_differently(source, source_options)
    previous_nodes = {node.id: node for node in previous.nodes}
    left_out = _decisions_left_out(earlier_drafts, proposed, proposed_graph)
    reconciled_nodes: list[NodeSpec] = []
    for node in proposed.nodes:
        node_options = _reconcile_node_options(
            previous_nodes[node.id] if node.id in previous_nodes else None,
            node,
            left_out_decisions=left_out.rows[node.id] if node.id in left_out.rows else (),
            previous_state=previous,
            previous_graph=previous_graph,
            proposed_state=proposed,
            proposed_graph=proposed_graph,
        )
        reconciled_nodes.append(_kept_unless_reconciled_differently(node, node_options))
    metadata = proposed.metadata
    if metadata.owed_decisions != left_out.owed_decisions:
        metadata = replace(metadata, owed_decisions=left_out.owed_decisions)
    if (
        metadata is proposed.metadata
        and all(reconciled_sources[name] is source for name, source in proposed.sources.items())
        and all(reconciled is node for reconciled, node in zip(reconciled_nodes, proposed.nodes, strict=True))
    ):
        return proposed
    return replace(
        proposed,
        sources=reconciled_sources,
        nodes=tuple(reconciled_nodes),
        metadata=metadata,
    )


def model_choice_artifact_hash(model: str) -> str:
    """Canonical artifact hash for an operator-reviewed model identifier."""
    if type(model) is not str or not model.strip():
        raise ValueError("model_choice_artifact_hash requires a non-empty model identifier")
    return stable_hash(model)
