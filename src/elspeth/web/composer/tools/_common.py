"""Shared toolkit for the composer-tool plane modules.

Centralises:

- ``ToolResult`` (the canonical response shape every handler returns) and the
  leaf response helpers (``_failure_result`` / ``_discovery_result`` /
  ``_mutation_result`` / ``_rejection_only_validation`` / ``_attach_post_call_hints``).
- Validation-delta and graph-repair-suggestion synthesis used by
  ``ToolResult.to_dict`` and the high-level ``diff_states`` reporter.
- The Pydantic mutation-argument validator and merge-patch helper used by every
  per-resource mutation handler.
- Base serialisation helpers for source/node/output/edge — leaves that the
  repair-suggestion generator and downstream pipeline-state serialiser both consume.
- The TypedDicts shared across pipeline-state, edge-contract, and repair payloads.

Layer: L3 (application). Imports from L0 contracts and the ``web.composer.state`` /
``web.composer.protocol`` / ``web.catalog.protocol`` / ``web.execution.schemas``
surfaces only — no sibling-plane imports.
"""

from __future__ import annotations

# Slice 4 — additional imports for shared validation/repair helpers.
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Any, Final, Literal, NotRequired, TypedDict, assert_never, cast

from pydantic import BaseModel, ConfigDict, JsonValue
from pydantic import ValidationError as PydanticValidationError
from pydantic_core import ErrorDetails
from sqlalchemy import Engine

from elspeth.contracts.blobs_inline import is_widened_blob_ref
from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.contracts.composer_effect_receipts import ComposerToolCall, ProposalAcceptance
from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.composer_paths import McpConfiguredRootAuthority
from elspeth.contracts.composer_state import (
    CompositionEdgePayload,
    CompositionJsonObject,
    CompositionMetadataPayload,
    CompositionNodePayload,
    CompositionOutputPayload,
    CompositionSourcePayload,
    NodeType,
    ReviewedSourceRecord,
)
from elspeth.contracts.emitted_option import emitted_option_values, env_placeholders_in
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError
from elspeth.contracts.freeze import deep_thaw, freeze_fields
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.contracts.http_header_values import is_admissible_http_header_value
from elspeth.contracts.open_mappings import PluginOptions
from elspeth.contracts.plugin_assistance import ComposerHint, ComposerHintWire
from elspeth.contracts.plugin_protocols import PluginConfigProtocol
from elspeth.contracts.plugin_semantics import SemanticEdgeContract
from elspeth.contracts.secrets import DeferredSecretValueValidation, WebSecretResolver
from elspeth.contracts.session_operation import SessionOperationContext
from elspeth.contracts.sink import FILE_SINK_PLUGINS
from elspeth.contracts.trust_boundary import observation_boundary
from elspeth.core.config import TriggerConfig
from elspeth.core.secrets import (
    collect_credential_field_violations,
    collect_disallowed_secret_ref_markers,
    collect_secret_ref_marker_sites,
    deferred_secret_value_validation,
    parse_secret_ref_marker,
    redact_secret_refs_for_validation,
)
from elspeth.engine.orchestrator.preflight import check_config_value_sources
from elspeth.plugins.infrastructure.config_base import (
    APPEND_OUTPUT_COLLISION_POLICIES,
    WRITE_OUTPUT_COLLISION_POLICIES,
    PluginConfig,
    PluginConfigError,
)
from elspeth.plugins.infrastructure.validation import (
    UnknownPluginTypeError,
    get_sink_config_model,
    get_source_config_model,
    get_transform_config_model,
)
from elspeth.web.catalog.policy_view import PluginNotEnabledError, PolicyCatalogView
from elspeth.web.catalog.protocol import CatalogService, PluginKind
from elspeth.web.catalog.schemas import PluginSchemaInfo, PluginSummary
from elspeth.web.composer._producer_resolver import published_success_connection
from elspeth.web.composer._state_json import project_composition_json_object
from elspeth.web.composer._validation_probe import is_deferred_blob_error, is_inline_content_reference
from elspeth.web.composer.hint_requirements import validate_hint_requirements
from elspeth.web.composer.plugin_policy_disclosure import (
    WEB_PROHIBITED_PLUGIN_EXPLANATION,
    ProhibitedPluginDisclosure,
    prohibited_plugin_section,
)
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.redaction import redact_source_storage_path
from elspeth.web.composer.state import (
    CandidateReviewReferenceFacts,
    CompositionState,
    MissingRequiredControl,
    NodeSpec,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
    ValidationEntry,
    ValidationEntryDict,
    ValidationSummary,
    _coalesce_branch_connections,
    _coalesce_branch_names,
    _restore_text,
    _serialize_composition_metadata,
    _serialize_composition_node,
    _serialize_composition_output,
    _serialize_composition_source,
    aggregation_trigger_error_detail,
)
from elspeth.web.composer.state import _serialize_composition_edge as _serialize_edge
from elspeth.web.composer.state_comparison import is_reordered, nodes_by_id, reordered_branches, same_value
from elspeth.web.composer.tool_result_envelope import APPLIED_COMPONENT_KEYS, ValidationGuidance
from elspeth.web.execution.schemas import ValidationResult
from elspeth.web.interpretation_state import (
    DISPLAY_TITLE_MAX_LENGTH,
    INTERPRETATION_REQUIREMENTS_KEY,
    PENDING_INTERPRETATION_AUTHORING_TEXT,
    SOURCE_AUTHORING_KEY,
    SOURCE_COMPONENT_ID,
    AuthoredReviewRow,
    InterpretationRequirement,
    UnknownInterpretationRequirementError,
    composer_pipeline_decision_user_term_error,
    is_server_staged_review,
    parse_interpretation_requirements,
    project_planner_context_interpretation_requirement,
    prompt_review_draft_from_options,
    refuse_unregistered_stored_decision_review,
    resolved_review_evidence_is_coherent,
    serialize_authoring_review_options,
    source_name_from_component_id,
    strip_authoring_options,
)
from elspeth.web.paths import (
    NESTED_LOCAL_PATH_OPTION_KEYS,
    SINK_LOCAL_PATH_OPTION_KEYS,
    SOURCE_LOCAL_PATH_OPTION_KEYS,
    allowed_sink_directories,
    allowed_source_directories,
    is_local_path_value,
    require_mcp_root_context,
    resolve_data_path,
    resolve_sink_data_path,
    source_file_lacks_binding,
)
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot, PluginId, PluginUnavailableReason
from elspeth.web.secrets.ref_policy import (
    allowed_secret_ref_fields,
    allowed_secret_ref_fields_text,
    emitted_option_values_for_secret_placement,
)
from elspeth.web.secrets.wiring_policy import SecretWiringPolicy
from elspeth.web.sessions.protocol import SessionOperationAuthority
from elspeth.web.validation import (
    INTERPRETATION_PLACEHOLDER_RE,
    _validate_accepted_value_content,
)


class EmptyToolArgumentsModel(BaseModel):
    """Complete public admission for tools with no advertised arguments."""

    model_config = ConfigDict(extra="forbid")


_FULL_STATE_COMPONENT_ALIASES: Final[tuple[str, ...]] = ("", "full", "all", "pipeline")
_FULL_STATE_COMPONENT_ALIAS_SET: Final[frozenset[str]] = frozenset(_FULL_STATE_COMPONENT_ALIASES)
_RUNTIME_OWNED_LLM_OPTION_KEYS: Final[frozenset[str]] = frozenset({"approved_prompt_artifact_hash"})
_SOURCE_BLOB_REF_OPTION_KEY: Final[str] = "blob_ref"
_SOURCE_BLOBS_OPTION_KEY: Final[str] = "blobs"
_SERVER_OWNED_SOURCE_OPTION_KEYS: Final[frozenset[str]] = frozenset(
    {
        SOURCE_AUTHORING_KEY,
        _SOURCE_BLOB_REF_OPTION_KEY,
        _SOURCE_BLOBS_OPTION_KEY,
    }
)
_RESOLVER_OWNED_INTERPRETATION_REQUIREMENT_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "id",
        "status",
        "event_id",
        "accepted_value",
        "accepted_artifact_hash",
        "resolved_prompt_template_hash",
        "settled_by_opt_out",
    }
)
_AUTHOR_OWNED_INTERPRETATION_REQUIREMENT_FIELD_ORDER: Final[tuple[str, ...]] = (
    "kind",
    "user_term",
    "draft",
)
_AUTHOR_OWNED_INTERPRETATION_REQUIREMENT_FIELDS: Final[frozenset[str]] = frozenset(_AUTHOR_OWNED_INTERPRETATION_REQUIREMENT_FIELD_ORDER)
_SOURCE_INTERPRETATION_KINDS: Final = frozenset({InterpretationKind.INVENTED_SOURCE, InterpretationKind.SOURCE_DATA_CONTRACT})


def _source_review_owner_error(tool_name: str, index: int, kind: InterpretationKind) -> str:
    repair = (
        "Remove this row. The server adds it when applicable."
        if kind in (InterpretationKind.LLM_PROMPT_TEMPLATE, InterpretationKind.LLM_MODEL_CHOICE)
        else "Move this row to its owning node and retry."
    )
    return (
        f"{tool_name} options.interpretation_requirements[{index}] kind {kind.value} is owned by a node. "
        f"Source review rows may only be invented_source or source_data_contract. {repair}"
    )


_AUTHOR_OWNED_INTERPRETATION_REQUIREMENT_FIELDS_TEXT: Final[str] = (
    ", ".join(
        (
            *_AUTHOR_OWNED_INTERPRETATION_REQUIREMENT_FIELD_ORDER[:-1],
            f"and {_AUTHOR_OWNED_INTERPRETATION_REQUIREMENT_FIELD_ORDER[-1]}",
        )
    )
    + ", with optional display_title (a non-empty string of at most 200 characters)"
)
_INTERPRETATION_REVIEW_FOLLOWUP: Final[str] = (
    "Author only vague_term and registered pipeline_decision rows; never author invented_source, "
    "llm_prompt_template, llm_model_choice or source_data_contract rows. Remove any such row; the server owns it and adds it when applicable. "
    "Where request_interpretation_review is offered, call it as the review ownership rules direct; on a "
    "proposal-only surface the rows you author ride in the proposal and there is no review call."
)
_INTERPRETATION_REQUIREMENTS_OWNERSHIP_SCHEMA_NOTE: Final[str] = (
    " Inside interpretation_requirements, only "
    + _AUTHOR_OWNED_INTERPRETATION_REQUIREMENT_FIELDS_TEXT
    + " are authorable. display_title is a concise human-readable approval name. "
    "Resolver-owned fields are not settable: "
    + ", ".join(sorted(_RESOLVER_OWNED_INTERPRETATION_REQUIREMENT_FIELDS))
    + ". Omit those fields. Author only vague_term and registered pipeline_decision rows; never author "
    "invented_source, llm_prompt_template, llm_model_choice or source_data_contract rows. Remove any such row; the server owns it and adds it when applicable. "
    "Where request_interpretation_review is offered, call it as the review ownership rules direct; on a "
    "proposal-only surface the rows you author ride in the proposal and there is no review call."
)
_LLM_OPTIONS_OWNERSHIP_SCHEMA_NOTE: Final[str] = (
    " Runtime-owned LLM option fields are not settable: "
    + ", ".join(sorted(_RUNTIME_OWNED_LLM_OPTION_KEYS))
    + ". Omit them; ELSPETH re-derives them during review reconciliation or execution."
    + _INTERPRETATION_REQUIREMENTS_OWNERSHIP_SCHEMA_NOTE
)
_BLOB_INLINE_REF_OWNERSHIP_SCHEMA_NOTE: Final[str] = (
    f" The {INTERPRETATION_REQUIREMENTS_KEY} option root is not settable on any source, node, or output path. "
    "On source paths, these server/resolver-owned roots are also not settable: "
    + ", ".join(sorted(_SERVER_OWNED_SOURCE_OPTION_KEYS))
    + ". Bind sources with set_source_from_blob or set_source_from_blobs instead. "
    "When field_path targets an LLM node, its runtime-owned top-level option is also not settable: "
    + ", ".join(sorted(_RUNTIME_OWNED_LLM_OPTION_KEYS))
    + ". For author-owned LLM option edits use patch_node_options, or upsert_node for a full node edit; "
    "blob wiring cannot author those values."
)
_OUTPUT_OPTIONS_OWNERSHIP_SCHEMA_NOTE: Final[str] = (
    f" The {INTERPRETATION_REQUIREMENTS_KEY} option root is not settable on outputs. "
    "Stage an authorable review on its source or node instead."
)


def _authored_interpretation_requirement_id(
    *,
    component_id: str,
    user_term: str,
    source: bool = False,
) -> str:
    """Project the ID using user_term.strip() only; preserve internal spaces and case."""
    normalized_user_term = user_term.strip()
    return f"source_review:{normalized_user_term}" if source else f"{normalized_user_term}:{component_id}"


def _source_review_requirement_id(user_term: str) -> str:
    """Return the canonical source-review ID for one normalized review term."""
    return _authored_interpretation_requirement_id(
        component_id="source",
        user_term=user_term,
        source=True,
    )


def _prompt_template_review_requirement_id(node_id: str) -> str:
    """Return the canonical ID used by prompt-template auto-staging."""
    return f"prompt_template_review:{node_id}"


def _model_choice_review_requirement_id(node_id: str) -> str:
    """Return the canonical ID used by model-choice auto-staging."""
    return f"model_choice_review:{node_id}"


def _pending_interpretation_requirement(
    *,
    requirement_id: str,
    kind: InterpretationKind,
    user_term: str,
    draft: str,
    display_title: str | None = None,
) -> InterpretationRequirement:
    """Return a pending interpretation-review requirement row."""
    requirement: InterpretationRequirement = {
        "id": requirement_id,
        "kind": kind.value,
        "user_term": user_term,
        "status": "pending",
        "draft": draft,
        "event_id": None,
        "accepted_value": None,
        "accepted_artifact_hash": None,
        "resolved_prompt_template_hash": None,
    }
    if display_title is not None:
        requirement["display_title"] = display_title
    return requirement


def _requirement_matches_field_value(requirement: Mapping[str, Any], field_value: str) -> bool:
    """True when ``requirement``'s draft/resolved hash already matches ``field_value``.

    Polymorphic by status: pending requirements carry the raw ``draft``
    string and compare equal; resolved requirements carry the stable hash
    of the accepted value in ``resolved_prompt_template_hash`` (a
    historical field name retained across kinds — the field is the
    universal resolved-value hash, not prompt-template-specific).
    """
    status = requirement["status"] if "status" in requirement else None
    if status == "pending":
        return "draft" in requirement and requirement["draft"] == field_value
    if status != "resolved":
        return False
    return "resolved_prompt_template_hash" in requirement and requirement["resolved_prompt_template_hash"] == stable_hash(field_value)


def _trusted_requirement_id_for_kind(
    existing_options: Mapping[str, Any] | None,
    kind: InterpretationKind,
) -> str | None:
    """Return one unambiguous trusted current ID for an auto-staged kind."""
    if existing_options is None:
        return None
    try:
        existing_requirements = parse_interpretation_requirements(existing_options)
    except (KeyError, TypeError, ValueError):
        return None
    if existing_requirements is None:
        return None
    matching_ids = [requirement["id"] for requirement in existing_requirements if requirement["kind"] == kind.value]
    return matching_ids[0] if len(matching_ids) == 1 else None


@observation_boundary(
    tier=3,
    source="composer/LLM-authored node or source options mapping (Tier-3) whose "
    "interpretation_requirements entry is an untyped list of untyped rows: an untrusted "
    "upsert_node / patch_node_options / set_source payload, a YAML import, or a sessions.db round-trip",
    source_param="options",
    suppresses=("R1", "R5"),
    invariant="returns a shallow copy of options carrying the requirement list; a non-list "
    "interpretation_requirements value and a non-mapping row both abstain (the row is copied through "
    "unchanged for the admission validators to reject), never raises",
)
def _options_with_pending_requirement(
    options: Mapping[str, Any],
    *,
    requirement: InterpretationRequirement,
    replace_kind: InterpretationKind | None = None,
    current_field_value: str | None = None,
    existing_options: Mapping[str, Any] | None = None,
) -> Mapping[str, Any]:
    """Append or refresh a pending requirement without mutating ``options``.

    When ``replace_kind`` matches an existing requirement and
    ``current_field_value`` already equals that requirement's draft (or
    resolved hash), the existing requirement is kept — the call is
    idempotent so re-issuing the same mutation does not churn the review
    state. Otherwise the existing requirement of ``replace_kind`` is
    replaced with the supplied one. When ``options`` carries no requirement
    of ``replace_kind`` but ``existing_options`` does, the supplied one is
    inserted at that stored position rather than appended.
    """
    requirements_value = options[INTERPRETATION_REQUIREMENTS_KEY] if INTERPRETATION_REQUIREMENTS_KEY in options else None
    if requirements_value is not None and not isinstance(requirements_value, (list, tuple)):
        return dict(options)

    stored_position: int | None = None
    if replace_kind is not None:
        trusted_id = _trusted_requirement_id_for_kind(existing_options, replace_kind)
        if trusted_id is not None:
            requirement = {**requirement, "id": trusted_id}
            # A trusted ID means these stored options parsed and hold that row exactly once.
            stored_requirements = None if existing_options is None else parse_interpretation_requirements(existing_options)
            stored_position = [stored["id"] for stored in stored_requirements or ()].index(trusted_id)

    requirements: list[object] = list(requirements_value or ())
    if replace_kind is not None:
        next_requirements: list[object] = []
        replaced = False
        for existing in requirements:
            if not isinstance(existing, Mapping) or "kind" not in existing or existing["kind"] != replace_kind.value:
                next_requirements.append(existing)
                continue
            if current_field_value is not None and _requirement_matches_field_value(existing, current_field_value):
                next_requirements.append(existing)
                replaced = True
                continue
            next_requirements.append(requirement)
            replaced = True
        if replaced:
            patched = dict(options)
            patched[INTERPRETATION_REQUIREMENTS_KEY] = next_requirements
            return patched

    if stored_position is None:
        requirements.append(requirement)
    else:
        # The author left a server-staged row out (the exact-arguments read
        # does not offer the prompt review on a step with parts). It goes back
        # where it is stored, so writing a read back is not a reorder.
        requirements.insert(min(stored_position, len(requirements)), requirement)
    patched = dict(options)
    patched[INTERPRETATION_REQUIREMENTS_KEY] = requirements
    return patched


@observation_boundary(
    tier=3,
    source="composer/LLM-authored node options mapping (Tier-3) whose prompt values are "
    "untyped: an untrusted upsert_node / patch_node_options payload, a YAML import, or a "
    "sessions.db round-trip",
    source_param="options",
    suppresses=("R1", "R5"),
    invariant="returns options unchanged when the node is not an llm node or carries no reviewable "
    "prompt surface, otherwise a copy with the review requirement staged whose draft is the "
    "prompt_template, shortened to PROMPT_SURFACE_REVIEW_MAX_CHARS with an inline marker when longer, "
    "for a single-prompt node and the rendered multi-query prompt surface "
    "(per-query templates, system prompt, node-level template) for a multi-query node; never raises",
)
def _options_with_default_prompt_template_review(
    *,
    node_id: str,
    plugin: str | None,
    options: Mapping[str, Any],
    existing_options: Mapping[str, Any] | None = None,
) -> Mapping[str, Any]:
    """Ensure LLM-authored prompt templates carry a Class 3 review gate.

    The reviewed text is what the model will actually receive: the
    ``prompt_template`` for a single-prompt node, shortened to
    ``PROMPT_SURFACE_REVIEW_MAX_CHARS`` with an inline marker when longer, and for a multi-query node
    the rendered prompt SURFACE — every query's template override, the shared
    ``system_prompt`` and the node-level template with its in-use status
    (:func:`prompt_review_draft_from_options`). Using that same text as the
    idempotency key means an edit to a query template or the system prompt
    re-stages the review, while re-issuing an identical mutation does not
    churn it (session 94f6f00c: the card attested a node-level prompt that
    every query overrode, and a repair to the live per-query prompt was
    never re-reviewed).
    """
    if plugin != "llm":
        return options
    draft = prompt_review_draft_from_options(options)
    if draft is None:
        return options
    requirement = _pending_interpretation_requirement(
        requirement_id=_prompt_template_review_requirement_id(node_id),
        kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
        user_term=f"llm_prompt_template:{node_id}",
        draft=draft,
    )
    return _options_with_pending_requirement(
        options,
        requirement=requirement,
        replace_kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
        current_field_value=draft,
        existing_options=existing_options,
    )


@observation_boundary(
    tier=3,
    source="composer/LLM-authored node options mapping (Tier-3) whose model value is untyped: an "
    "untrusted upsert_node / patch_node_options payload, a YAML import, or a sessions.db round-trip",
    source_param="options",
    suppresses=("R1", "R5"),
    invariant="returns options unchanged when the node is not an llm node or carries no non-empty "
    "string model, otherwise a copy with the review requirement staged; never raises",
)
def _options_with_default_model_choice_review(
    *,
    node_id: str,
    plugin: str | None,
    options: Mapping[str, Any],
    existing_options: Mapping[str, Any] | None = None,
) -> Mapping[str, Any]:
    """Ensure LLM-authored model choices carry a review gate.

    Algorithmic enforcement of the "every model choice must be surfaced
    to the user" contract — every state mutation that sets ``options.model``
    on an LLM node MUST stage a pending interpretation requirement of
    kind ``llm_model_choice``. Mirrors
    :func:`_options_with_default_prompt_template_review` so the composer
    cannot ship a model identifier without surfacing it for review.

    The surfacing is provider-agnostic and unconditional. Whether the
    model id is also enforced by a live catalog (currently OpenRouter
    via ``CatalogValueSource`` in
    ``elspeth.plugins.transforms.llm.providers.openrouter``) is decided
    separately by the validator at preflight time — the operator's
    directive is "reliable surfacing", so we surface for every provider
    including operator-overridden ``base_url`` (chaos servers, private
    OpenAI-compatible gateways). The catalog SHA the choice was made
    against is captured separately on the audit ``runs`` row at
    execution time (``openrouter_catalog_sha256``), not here — that
    keeps the requirement shape symmetric with ``llm_prompt_template``
    (``draft == options.<field>`` invariant) and avoids leaking
    provider-specific metadata into a provider-agnostic surface.
    """
    if plugin != "llm":
        return options
    model = options["model"] if "model" in options else None
    if not isinstance(model, str) or not model:
        return options
    requirement = _pending_interpretation_requirement(
        requirement_id=_model_choice_review_requirement_id(node_id),
        kind=InterpretationKind.LLM_MODEL_CHOICE,
        user_term=f"llm_model_choice:{node_id}",
        draft=model,
    )
    return _options_with_pending_requirement(
        options,
        requirement=requirement,
        replace_kind=InterpretationKind.LLM_MODEL_CHOICE,
        current_field_value=model,
        existing_options=existing_options,
    )


# Keep header advice intact when it passes through the YAML import error envelope.
MAX_IMPORT_ERROR_CHARS = 2_000

# Suggestions for the author. Only an explicit retry supplies new values.
_PLAIN_HEADER_SUGGESTIONS = {
    "\u2010": "-",  # hyphen
    "\u2011": "-",  # non-breaking hyphen
    "\u2012": "-",  # figure dash
    "\u2013": "-",  # en dash
    "\u2014": "-",  # em dash
    "\u2015": "-",  # horizontal bar
    "\u2018": "'",  # left single quotation mark
    "\u2019": "'",  # right single quotation mark / apostrophe
    "\u201a": "'",  # single low-9 quotation mark
    "\u201b": "'",  # single high-reversed-9 quotation mark
    "\u201c": '"',  # left double quotation mark
    "\u201d": '"',  # right double quotation mark
    "\u201e": '"',  # double low-9 quotation mark
    "\u201f": '"',  # double high-reversed-9 quotation mark
    "\u2032": "'",  # prime
    "\u2033": '"',  # double prime
    "\u2026": "...",  # horizontal ellipsis
    "\u00a0": " ",  # no-break space
    "\u2009": " ",  # thin space
    "\u202f": " ",  # narrow no-break space
    # Latin letters without an ASCII decomposition in Unicode.
    "ß": "ss",
    "ẞ": "SS",
    "æ": "ae",
    "Æ": "AE",
    "œ": "oe",
    "Œ": "OE",
    "ø": "o",
    "Ø": "O",
    "ð": "d",
    "Ð": "D",
    "þ": "th",
    "Þ": "TH",
    "\N{LATIN SMALL LETTER DOTLESS I}": "i",
    "ŋ": "ng",
    "Ŋ": "NG",
}


def _plain_header_suggestion(char: str) -> str:
    if char in _PLAIN_HEADER_SUGGESTIONS:
        return _PLAIN_HEADER_SUGGESTIONS[char]
    if char.isspace():
        return " "
    if unicodedata.category(char) == "Cf" or unicodedata.category(char).startswith("M"):
        return ""
    if char.isalpha():
        letters = "".join(
            _PLAIN_HEADER_SUGGESTIONS.get(base, base)
            for base in unicodedata.normalize("NFKD", char)
            if not unicodedata.category(base).startswith("M")
        )
        if letters.isascii() and letters.isalpha():
            return letters
        # Unicode names a base for e.g. LATIN SMALL LETTER L WITH STROKE
        # even though the character has no Unicode decomposition.
        name = unicodedata.name(char, "")
        for prefix in ("LATIN SMALL LETTER ", "LATIN CAPITAL LETTER "):
            if name.startswith(prefix):
                base, separator, _ = name.removeprefix(prefix).partition(" WITH ")
                if separator and len(base) == 1 and base.isalpha():
                    return base.lower() if prefix == "LATIN SMALL LETTER " else base
    return "-"


def scrape_header_refusal(node_id: str, plugin: str | None, options: PluginOptions) -> str | None:
    """Explain invalid header text without quoting the submitted value."""
    if plugin != "web_scrape" or "http" not in options:
        return None
    http = options["http"]
    if not isinstance(http, Mapping):
        return None
    fields: list[str] = []
    problems: list[str] = []
    prefix = f"Step {node_id} (web_scrape) needs visible ASCII in HTTP headers. "
    suffix = " Remove leading and trailing spaces and retry."
    # Stop accumulating details once even the substitutions alone won't fit.
    # Still check both fields so the short rule names every field to correct.
    suggestion_chars = 0
    for header in ("scraping_reason", "abuse_contact"):
        if header not in http:
            continue
        value = http[header]
        if type(value) is not str or is_admissible_http_header_value(value):
            continue
        fields.append(f"http.{header}")
        if suggestion_chars > MAX_IMPORT_ERROR_CHARS:
            continue
        changes: dict[str, str] = {}
        for char in value:
            if " " <= char <= "~" or char in changes:
                continue
            replacement = _plain_header_suggestion(char)
            suggestion = f"U+{ord(char):04X} with {replacement!r}"
            suggestion_chars += len(suggestion)
            if suggestion_chars > MAX_IMPORT_ERROR_CHARS:
                break
            changes[char] = suggestion
        advice = ", ".join(changes.values())
        problems.append(f"http.{header}: replace {advice}." if advice else f"http.{header}: remove surrounding spaces.")
    if not fields:
        return None
    message = prefix + " ".join(problems) + suffix
    if suggestion_chars > MAX_IMPORT_ERROR_CHARS or len(message) > MAX_IMPORT_ERROR_CHARS:
        return (
            prefix + "In " + " and ".join(fields) + ", use plain letters wherever possible (replace U+00E9 with 'e', U+00DF with 'ss'). "
            "Remove format characters and combining marks. Replace tabs and other whitespace with plain spaces. "
            "Use plain ASCII punctuation and replace remaining non-ASCII or control characters with '-'." + suffix
        )
    return message


def _options_with_default_llm_reviews(
    *,
    node_id: str,
    plugin: str | None,
    options: Mapping[str, Any],
    existing_options: Mapping[str, Any] | None = None,
) -> Mapping[str, Any]:
    """Apply every default review auto-stager for an LLM node, in order.

    Prompt and model review staging leave other plugins' options unchanged.

    Adding a new default auto-stager here is the canonical extension point —
    callers stay on the composite and acquire the new gate automatically.
    """
    staged = _options_with_default_prompt_template_review(
        node_id=node_id,
        plugin=plugin,
        options=options,
        existing_options=existing_options,
    )
    staged = _options_with_default_model_choice_review(
        node_id=node_id,
        plugin=plugin,
        options=staged,
        existing_options=existing_options,
    )
    return staged


class _SemanticEdgeContractPayload(TypedDict):
    """Wire shape for a serialized SemanticEdgeContract.

    Mirrors composer_mcp.server._SemanticEdgeContractPayload and
    web.execution.schemas.SemanticEdgeContractResponse exactly so HTTP,
    MCP, and ToolResult surfaces stay identical modulo transport
    envelope. If a field changes here, change it in all three places.
    """

    from_id: str
    to_id: str
    consumer_plugin: str
    producer_plugin: str | None
    producer_field: str
    consumer_field: str
    outcome: str
    requirement_code: str


class _FullPipelineStateInspectionPayload(TypedDict):
    """Inspection payload documenting how a full-state alias resolved."""

    requested_component: str | None
    resolved_component: Literal["full"]
    accepted_full_state_aliases: list[str]


class _DiagnosticSourceStatePayload(TypedDict):
    """A diagnostic source, including an explicit description even when absent from storage."""

    plugin: str
    on_success: str
    options: CompositionJsonObject
    on_validation_failure: str
    description: str | None


class _SetPipelineSourcePayload(_DiagnosticSourceStatePayload):
    """A source of the exact ``set_pipeline`` arguments. A blob-backed one names its blob instead of a path."""

    blob_id: NotRequired[str]


class _DiagnosticOutputStatePayload(TypedDict):
    """A diagnostic sink, with an explicit description unlike the execution view."""

    sink_name: str
    plugin: str
    options: CompositionJsonObject
    on_write_failure: str
    description: str | None


class _FullPipelineStatePayload(TypedDict):
    """Full diagnostic state, with source names and values retained from stored state."""

    sources: dict[str, _DiagnosticSourceStatePayload]
    nodes: list[_SetPipelineNodePayload]
    outputs: list[_DiagnosticOutputStatePayload]
    edges: list[CompositionEdgePayload]
    metadata: CompositionMetadataPayload
    inspection: _FullPipelineStateInspectionPayload


class _GraphRepairSuggestion(TypedDict):
    """One constant-size hint for duplicate consumers. The errors name connections and readers.

    Facts only (Composer invariant 1): no server-proposed names, no gate, no
    tool calls, no node payloads. The model builds the repair from the skill.
    """

    code: str
    reason: str


class ToolValidationPayload(TypedDict):
    """Displayed Stage 1 validation, possibly bounded for this response."""

    is_valid: bool
    errors: list[ValidationEntryDict]
    warnings: list[ValidationEntryDict]
    suggestions: list[ValidationEntryDict]
    semantic_contracts: list[_SemanticEdgeContractPayload]
    graph_repair_suggestions: list[_GraphRepairSuggestion]


class _ValidationDeltaPayload(TypedDict):
    """Changes against the full Stage 1 validation, not the bounded display."""

    new_errors: list[ValidationEntryDict]
    resolved_errors: list[ValidationEntryDict]
    new_warnings: list[ValidationEntryDict]
    resolved_warnings: list[ValidationEntryDict]


def _semantic_contracts_payload(
    contracts: tuple[SemanticEdgeContract, ...],
) -> list[_SemanticEdgeContractPayload]:
    """Serialize a SemanticEdgeContract tuple to JSON-friendly dicts.

    Centralized so ToolResult.to_dict emits one consistent shape.
    (preview_pipeline no longer
    co-emits it: its data stopped carrying a copy of the envelope's
    validation in elspeth-e405ad7cd2 R4.)

    SemanticEdgeContract intentionally has no .to_dict() of its own:
    serialization happens at consumption sites so L0 stays free of
    JSON-encoding concerns. (See composer_mcp/server.py for the same
    pattern.)
    """
    return [
        _SemanticEdgeContractPayload(
            from_id=sc.from_id,
            to_id=sc.to_id,
            consumer_plugin=sc.consumer_plugin,
            producer_plugin=sc.producer_plugin,
            producer_field=sc.producer_field,
            consumer_field=sc.consumer_field,
            outcome=sc.outcome.value,
            requirement_code=sc.requirement.requirement_code,
        )
        for sc in contracts
    ]


def _compute_validation_delta(
    before: ValidationSummary,
    after: ValidationSummary,
) -> _ValidationDeltaPayload:
    """Compute new/resolved entries between two validation states.

    Compares by (component, message) tuple since ValidationEntry
    instances are recreated on each validate() call (no stable identity).
    """
    before_errors = {(e.component, e.message) for e in before.errors}
    after_errors = {(e.component, e.message) for e in after.errors}
    before_warnings = {(w.component, w.message) for w in before.warnings}
    after_warnings = {(w.component, w.message) for w in after.warnings}

    new_errors = [e.to_dict() for e in after.errors if (e.component, e.message) not in before_errors]
    resolved_errors = [e.to_dict() for e in before.errors if (e.component, e.message) not in after_errors]
    new_warnings = [w.to_dict() for w in after.warnings if (w.component, w.message) not in before_warnings]
    resolved_warnings = [w.to_dict() for w in before.warnings if (w.component, w.message) not in after_warnings]

    return {
        "new_errors": new_errors,
        "resolved_errors": resolved_errors,
        "new_warnings": new_warnings,
        "resolved_warnings": resolved_warnings,
    }


def _reserved_connection_names(state: CompositionState) -> set[str]:
    """Collect existing route/connection/sink names a repair branch must avoid."""
    names: set[str] = {output.name for output in state.outputs}
    for source in state.sources.values():
        names.add(source.on_success)
        if source.on_validation_failure != "discard":
            names.add(source.on_validation_failure)

    for node in state.nodes:
        names.add(node.input)
        # DERIVED, not restated. An implicit self-publisher (a non-terminal
        # coalesce, an aggregation omitting on_success, every queue) publishes
        # under its own node id, so that id IS an occupied connection name.
        # Reading ``node.on_success`` alone left a DANGLING one unreserved --
        # a consumed publisher is covered by its consumer's ``input`` above,
        # which is why the hole only opens when nothing consumes it -- and the
        # duplicate-consumer fork repair then minted a branch name equal to
        # that id, producing a fresh ``duplicate_connection_producer`` the
        # moment the planner applied its own repair (elspeth-8190d4e4cf family).
        published = published_success_connection(node)
        if published is not None:
            names.add(published)
        if node.on_error is not None and node.on_error != "discard":
            names.add(node.on_error)
        if node.routes is not None:
            names.update(node.routes.values())
        if node.fork_to is not None:
            names.update(node.fork_to)
        if node.branches is not None:
            names.update(_coalesce_branch_names(node.branches))
            names.update(_coalesce_branch_connections(node.branches))
    return names


_DUPLICATE_CONSUMER_REASON: Final = (
    "One connection feeds one processing node; each duplicate_connection_consumer error names its connection and readers. "
    "A routing_only rewire preserves a transform's options."
)


def _duplicate_consumer_repair_suggestions(
    validation: ValidationSummary,
) -> list[_GraphRepairSuggestion]:
    """Emit the reason once if any duplicate-consumer error is shown."""
    duplicate_found = False
    for error in validation.errors:
        if error.error_code != "duplicate_connection_consumer":
            continue
        if not error.component.startswith("connection:"):
            raise AssertionError(f"duplicate_connection_consumer error has component {error.component!r}; the validator names a connection")
        duplicate_found = True
    if not duplicate_found:
        return []
    return [{"code": "duplicate_connection_consumer", "reason": _DUPLICATE_CONSUMER_REASON}]


def _graph_repair_suggestions(
    validation: ValidationSummary,
) -> list[_GraphRepairSuggestion]:
    """Return structured graph repair suggestions for validation failures."""
    return _duplicate_consumer_repair_suggestions(validation)


ToolResultData = Mapping[str, object] | Sequence[object] | BaseModel
"""The admitted in-memory shapes, including containers frozen by ``ToolResult``."""

_DATA_CONTAINER_TYPES: Final[tuple[type, ...]] = (dict, MappingProxyType, list, tuple)
_MAPPING_TYPES: Final[tuple[type, ...]] = (dict, MappingProxyType)


class _SetPipelineArgumentsPayload(TypedDict):
    """The exact ``set_pipeline`` arguments of one graph: ``source`` for the default source alone, else ``sources``."""

    nodes: list[_SetPipelineNodePayload]
    edges: list[CompositionEdgePayload]
    outputs: list[_DiagnosticOutputStatePayload]
    metadata: CompositionMetadataPayload
    source: NotRequired[_SetPipelineSourcePayload]
    sources: NotRequired[dict[str, _SetPipelineSourcePayload]]


class PromptReviewIdentity(TypedDict):
    node_id: str
    kind: str
    user_term: str


class AppliedComponentEcho(TypedDict, total=False):
    """The post-change components a successful incremental mutation echoes (``_applied_component_echo``).

    Every key is optional and present only when non-empty; the key set is the
    registry's ``APPLIED_COMPONENT_KEYS`` and the constructor refuses any other.
    """

    source: _SetPipelineSourcePayload
    sources: dict[str, _SetPipelineSourcePayload]
    nodes: list[_SetPipelineNodePayload]
    outputs: list[_DiagnosticOutputStatePayload]
    edges: list[CompositionEdgePayload]
    prompt_reviews: list[PromptReviewIdentity]


type _RuntimePreflightValue = None | bool | str | tuple[str, ...] | list[_RuntimePreflightValue] | dict[str, _RuntimePreflightValue]
"""Python-mode ``ValidationResult.model_dump()`` values, including check node tuples.

``ValidationResult`` owns the nested keys and field omission rules.
"""


class _ToolResultFraming(TypedDict):
    success: bool
    validation: ToolValidationPayload
    affected_nodes: list[str]
    # Copied from the admitted CompositionState, not the raw tool data.
    version: int


class _ToolResultDataField(TypedDict):
    # The thawed root is a plain dict, list, or a Pydantic model. Nested
    # members may also be models or other opaque values. The declaration
    # selects any tighter response admission separately.
    data: NotRequired[dict[str, object] | list[object] | BaseModel]


class ToolResultAugmentations(TypedDict):
    """Optional observations and repair context forwarded after the data field."""

    runtime_preflight: NotRequired[dict[str, _RuntimePreflightValue]]
    validation_delta: NotRequired[_ValidationDeltaPayload]
    post_call_hints: NotRequired[list[ComposerHintWire]]
    plugin_schemas: NotRequired[dict[str, dict[str, JsonValue]]]
    validation_guidance: NotRequired[ValidationGuidance]
    applied_component: NotRequired[AppliedComponentEcho]
    draft_changes: NotRequired[list[str]]


class ToolResultPayload(_ToolResultFraming, _ToolResultDataField, ToolResultAugmentations):
    """The producer envelope, before admission, disclosure or audit projection."""


def _require_tool_result_data(value: object) -> None:
    """Nominal admission (ADR-032): exact container types or a pydantic model; a dict subclass is refused."""
    if value is None or isinstance(value, BaseModel) or type(value) in _DATA_CONTAINER_TYPES:
        return
    raise AuditIntegrityError(f"ToolResult.data is not a closed payload shape: {type(value).__name__}")


def _exact_mapping(value: object) -> Mapping[str, object] | None:
    """The value when it is EXACTLY a dict or mappingproxy; a subclass or anything else yields None.

    ``isinstance`` gives mypy the narrowing; the ``type(...) in`` test gives the
    nominal exactness ADR-032 asks for (a dict subclass is an impostor here).
    """
    if isinstance(value, (dict, MappingProxyType)) and type(value) in _MAPPING_TYPES:
        return value
    return None


def _require_validation_guidance(value: object) -> None:
    if value is None:
        return
    mapping = _exact_mapping(value)
    if mapping is None or "codes" not in mapping or _exact_mapping(mapping["codes"]) is None:
        raise AuditIntegrityError("ToolResult.validation_guidance must carry a 'codes' mapping")


def _require_applied_component(value: object) -> None:
    if value is None:
        return
    mapping = _exact_mapping(value)
    if mapping is None:
        raise AuditIntegrityError(f"ToolResult.applied_component is not a mapping: {type(value).__name__}")
    extra = sorted(set(mapping) - set(APPLIED_COMPONENT_KEYS))
    if extra:
        raise AuditIntegrityError(f"ToolResult.applied_component keys outside the registry: {extra}")


def _require_plugin_schemas(value: object) -> None:
    if value is None:
        return
    mapping = _exact_mapping(value)
    if mapping is None or any(_exact_mapping(schema) is None for schema in mapping.values()):
        raise AuditIntegrityError("ToolResult.plugin_schemas must map '<kind>/<plugin>' to a schema mapping")


@dataclass(frozen=True, slots=True)
class ToolResult:
    """Result of a tool execution.

    Attributes:
        success: Whether the operation succeeded.
        updated_state: Full state after mutation (or original if success=False).
        validation: Stage 1 validation result for the updated state.
        affected_nodes: Node IDs changed or with changed edges.
        data: Optional data payload for discovery tools.
        prior_validation: Validation from before the mutation. When set,
            to_dict() includes a ``validation_delta`` showing new and
            resolved entries so the agent can focus on what changed.
        post_call_hints: Forward-looking coaching hints from the plugin
            that was just configured. Resolved by the catalog from
            ``BaseX.get_post_call_hints`` (see
            ``contracts/plugin_assistance.py``). Advisory only — not
            part of any audit hash. ``to_dict`` emits this field
            *only when non-empty* so existing tool consumers see no
            schema change.
        plugin_schemas: Inline ``get_plugin_schema`` payloads for every
            plugin a validation error carries in its structural
            ``ValidationEntry.plugin_identity`` (stamped by the producer of
            a plugin-option rejection; never read from the message).
            Populated only on failed mutations (``success=False``) for the
            option-shape tools by ``execute_tool``. Keys are ``"<kind>/<plugin>"``
            strings sorted deterministically. ``to_dict`` emits this
            field *only when non-empty*. Eliminates the second
            round-trip the LLM would otherwise burn calling
            ``get_plugin_schema`` separately after each rejection.
        validation_guidance: Inline repair guidance for a failed mutation —
            the closed catalogue's ``(explanation, suggested_fix)`` for every
            resolvable ``error_code`` in ``validation.errors``, plus the
            ``explain_validation_error`` pointer when some entry resolved to
            nothing. Built by ``generation.build_validation_guidance`` and
            populated only on failed mutations by ``execute_tool``. Every
            value is STATIC catalogue text; nothing per-request rides here.
            ``to_dict`` emits this field *only when non-empty*. Saves the
            turn the LLM would otherwise burn calling
            ``explain_validation_error`` after a rejection — the same trade
            ``plugin_schemas`` makes for option-shape failures.
        applied_component: Post-finalizer projection of the components a
            successful mutation applied — the exact ``set_pipeline``
            arguments ``get_pipeline_state(component="set_pipeline_arguments")``
            serves, narrowed to what the mutation touched (see
            ``_applied_component_echo``). Populated only on successful
            incremental mutations by ``_mutation_result``; never on failures
            and never on a full replacement. ``to_dict`` emits this field
            *only when set*. Eliminates the ``get_pipeline_state`` round-trip
            the LLM would otherwise burn to see what the server stored.
        approval_notes: Facts that whoever approves this call must see, one
            line each and never graph or file data. When the call becomes a
            proposal, they end its summary, which the approver and the
            planner both read. ``to_dict`` never emits this field: a result
            that is applied carries the same facts in ``post_call_hints``.
    """

    success: bool
    updated_state: CompositionState
    validation: ValidationSummary
    affected_nodes: tuple[str, ...]
    data: ToolResultData | None = None
    prior_validation: ValidationSummary | None = None
    runtime_preflight: ValidationResult | None = None
    post_call_hints: tuple[ComposerHint, ...] = ()
    plugin_schemas: Mapping[str, Mapping[str, JsonValue]] | None = None
    validation_guidance: ValidationGuidance | None = None
    applied_component: AppliedComponentEcho | None = None
    draft_changes: tuple[str, ...] | None = None
    # Present only for a returned admission refusal. Its ordered public
    # payload is in data. The category is a Python and audit fact.
    argument_error_category: ToolArgumentErrorCategory | None = None
    approval_notes: tuple[str, ...] = ()
    _validation_snapshot_hash: str | None = field(default=None, compare=False, repr=False)
    # True when this failure envelope deliberately withheld the pre-mutation
    # state's validate() entries (full-replacement rejections,
    # elspeth-e89e6bf47a). normalize_tool_result_validation honors it so a
    # snapshot change cannot reattach the withheld stale-state errors.
    # Private framing — never serialized by to_dict().
    _state_validation_withheld: bool = field(default=False, compare=False, repr=False)
    # The bounded validation summary a state-inspection page sends in place of
    # ``validation`` when the full block leaves the page no room
    # (``state_inspection.bounded_state_inspection``). Wire only: ``validation``
    # stays complete, because a successful result's validation is the next
    # mutation's delta base. normalize_tool_result_validation refuses to
    # revalidate a result that carries one.
    _wire_validation: ValidationSummary | None = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        # Admission before freezing: a refusal must leave nothing half-frozen behind.
        if self.argument_error_category is not None and (
            type(self.argument_error_category) is not ToolArgumentErrorCategory
            or self.success
            or self.affected_nodes
            or not self._state_validation_withheld
            or _exact_mapping(self.data) is None
        ):
            raise ValueError("Inconsistent argument refusal result")
        _require_tool_result_data(self.data)
        _require_plugin_schemas(self.plugin_schemas)
        _require_validation_guidance(self.validation_guidance)
        _require_applied_component(self.applied_component)
        if self.draft_changes is not None and (
            type(self.draft_changes) is not tuple or any(type(s) is not str for s in self.draft_changes)
        ):
            raise AuditIntegrityError("ToolResult.draft_changes requires a tuple of strings")
        validate_hint_requirements(self.post_call_hints)
        freeze_fields(self, "affected_nodes", "post_call_hints", "approval_notes")
        if self.data is not None:
            freeze_fields(self, "data")
        if self.plugin_schemas is not None:
            freeze_fields(self, "plugin_schemas")
        if self.validation_guidance is not None:
            freeze_fields(self, "validation_guidance")
        if self.applied_component is not None:
            freeze_fields(self, "applied_component")

    def to_dict(self, *, include_data: bool = True) -> ToolResultPayload:
        """Serialize to a dict suitable for LLM tool response.

        Validation entries are serialized as structured dicts with
        component, message, and severity fields (B2 requirement).

        When prior_validation is set, includes a validation_delta with
        new_errors, resolved_errors, new_warnings, resolved_warnings to
        help the agent focus on what changed rather than re-reading the
        full validation state.
        """

        shown = self.validation if self._wire_validation is None else self._wire_validation
        result: ToolResultPayload = {
            "success": self.success,
            "validation": {
                "is_valid": shown.is_valid,
                "errors": [e.to_dict() for e in shown.errors],
                "warnings": [e.to_dict() for e in shown.warnings],
                "suggestions": [e.to_dict() for e in shown.suggestions],
                "semantic_contracts": _semantic_contracts_payload(
                    shown.semantic_contracts,
                ),
                "graph_repair_suggestions": _graph_repair_suggestions(shown),
            },
            "affected_nodes": list(self.affected_nodes),
            "version": self.updated_state.version,
        }
        if include_data and self.data is not None:
            result["data"] = deep_thaw(self.data)

        if self.runtime_preflight is not None:
            result["runtime_preflight"] = self.runtime_preflight.model_dump()

        if self.prior_validation is not None:
            result["validation_delta"] = _compute_validation_delta(
                self.prior_validation,
                self.validation,
            )

        if self.post_call_hints:
            result["post_call_hints"] = [hint.to_wire() for hint in self.post_call_hints]

        if self.plugin_schemas:
            result["plugin_schemas"] = deep_thaw(self.plugin_schemas)

        if self.validation_guidance:
            result["validation_guidance"] = deep_thaw(self.validation_guidance)

        if self.applied_component:
            result["applied_component"] = deep_thaw(self.applied_component)
        if self.draft_changes is not None:
            result["draft_changes"] = list(self.draft_changes)

        return result


class _StateDiffCollectionChanges(TypedDict):
    added: list[str]
    removed: list[str]
    modified: list[str]


class _StateDiffBody(TypedDict):
    from_version: int
    sources_changed: bool
    metadata_changed: bool
    nodes: _StateDiffCollectionChanges
    edges: _StateDiffCollectionChanges
    outputs: _StateDiffCollectionChanges
    baseline_kind: NotRequired[Literal["request_start", "last_validated"]]
    sources: NotRequired[_StateDiffCollectionChanges]
    order_changed: NotRequired[list[str]]


class _StateDiffPayload(_StateDiffBody):
    warnings_introduced: list[str]
    warnings_resolved: list[str]
    total_changes: int


def _differs[Component](
    old: Component,
    new: Component,
    serialize: Callable[[Component], CompositionSourcePayload | CompositionNodePayload | CompositionEdgePayload | CompositionOutputPayload],
) -> bool:
    """Whether two components differ; an edit keeps the components that it does not touch."""
    return old is not new and not same_value(serialize(old), serialize(new))


def diff_states(
    baseline: CompositionState,
    current: CompositionState,
    *,
    baseline_validation: ValidationSummary | None = None,
    baseline_kind: Literal["request_start", "last_validated"] | None = None,
    current_validation: ValidationSummary | None = None,
) -> _StateDiffPayload:
    """Compare two composition states and return a structured change summary.

    Reports added, removed, and modified sources/nodes/edges/outputs, the
    collections in another order, and metadata changes. A merge whose branches
    are in another order is a modified node. Used by the diff_pipeline tool.

    Args:
        baseline_validation: Pre-computed validation for the baseline state.
        baseline_kind: Surface-selected baseline label; omitted on MCP.
        current_validation: Pre-computed validation for the current state.
    """
    # No ``to_version``: the handler passes ``current`` as the result's state,
    # so the envelope's own ``version`` IS the "to" side and a copy under
    # ``data`` would be a twin — the same shape 3a20129be removed from
    # get_pipeline_state one file away (systems seat SYS-R3-5).
    # ``from_version`` stays: it is a fact the envelope does not carry.
    changes: _StateDiffBody = {
        "from_version": baseline.version,
        "sources_changed": False,
        "metadata_changed": False,
        "nodes": {"added": [], "removed": [], "modified": []},
        "edges": {"added": [], "removed": [], "modified": []},
        "outputs": {"added": [], "removed": [], "modified": []},
    }

    if baseline_kind is not None:
        changes["baseline_kind"] = baseline_kind

    baseline_names = set(baseline.sources)
    current_names = set(current.sources)
    modified_sources = sorted(
        name
        for name in baseline_names & current_names
        if _differs(baseline.sources[name], current.sources[name], _serialize_composition_source)
    )
    if baseline_names != current_names or modified_sources:
        changes["sources_changed"] = True
        changes["sources"] = {
            "added": sorted(current_names - baseline_names),
            "removed": sorted(baseline_names - current_names),
            "modified": modified_sources,
        }

    # Metadata
    if (baseline.metadata.name, baseline.metadata.description) != (current.metadata.name, current.metadata.description):
        changes["metadata_changed"] = True

    # Identities get the same text proof as in the state writer.
    reordered_nodes = reordered_branches(baseline, current)
    baseline_nodes = {_restore_text(nid, "node.id"): nodes for nid, nodes in nodes_by_id(baseline).items()}
    current_nodes = {_restore_text(nid, "node.id"): nodes for nid, nodes in nodes_by_id(current).items()}
    for nid in current_nodes:
        if nid not in baseline_nodes:
            changes["nodes"]["added"].append(nid)
        elif (
            nid in reordered_nodes
            or len(baseline_nodes[nid]) != len(current_nodes[nid])
            or any(
                _differs(old, new, _serialize_composition_node) for old, new in zip(baseline_nodes[nid], current_nodes[nid], strict=True)
            )
        ):
            changes["nodes"]["modified"].append(nid)
    for nid in baseline_nodes:
        if nid not in current_nodes:
            changes["nodes"]["removed"].append(nid)

    # Edges
    baseline_edges = {_restore_text(e.id, "edge.id"): e for e in baseline.edges}
    current_edges = {_restore_text(e.id, "edge.id"): e for e in current.edges}
    for eid in current_edges:
        if eid not in baseline_edges:
            changes["edges"]["added"].append(eid)
        elif _differs(baseline_edges[eid], current_edges[eid], _serialize_edge):
            changes["edges"]["modified"].append(eid)
    for eid in baseline_edges:
        if eid not in current_edges:
            changes["edges"]["removed"].append(eid)

    # Outputs
    baseline_outputs = {_restore_text(o.name, "output.name"): o for o in baseline.outputs}
    current_outputs = {_restore_text(o.name, "output.name"): o for o in current.outputs}
    for name in current_outputs:
        if name not in baseline_outputs:
            changes["outputs"]["added"].append(name)
        elif _differs(baseline_outputs[name], current_outputs[name], _serialize_composition_output):
            changes["outputs"]["modified"].append(name)
    for name in baseline_outputs:
        if name not in current_outputs:
            changes["outputs"]["removed"].append(name)

    reordered = [
        collection
        for collection, old, new in (
            ("sources", baseline.sources, current.sources),
            ("nodes", baseline_nodes, current_nodes),
            ("edges", baseline_edges, current_edges),
            ("outputs", baseline_outputs, current_outputs),
        )
        # An added name is a change of its own, wherever it stands.
        if is_reordered(old, [name for name in new if name in old])
    ]
    if reordered:
        changes["order_changed"] = reordered

    # Validation delta — reuse pre-computed validations when available
    if baseline_validation is None:
        baseline_validation = baseline.validate()
    if current_validation is None:
        current_validation = current.validate()
    baseline_warnings = {e.message for e in baseline_validation.warnings}
    current_warnings = {e.message for e in current_validation.warnings}
    warnings_introduced = sorted(current_warnings - baseline_warnings)
    warnings_resolved = sorted(baseline_warnings - current_warnings)

    # Summary stats
    total = sum(
        len(group["added"]) + len(group["removed"]) + len(group["modified"])
        for group in (changes["nodes"], changes["edges"], changes["outputs"])
    )
    total += int(changes["sources_changed"]) + int(changes["metadata_changed"]) + len(reordered)

    return {
        **changes,
        "warnings_introduced": warnings_introduced,
        "warnings_resolved": warnings_resolved,
        "total_changes": total,
    }


def _validate_mutation_arguments[ModelT: BaseModel](model: type[ModelT], arguments: object, argument_name: str) -> ModelT:
    try:
        return model.model_validate(arguments)
    except PydanticValidationError as exc:
        raise ToolArgumentError(
            argument=argument_name,
            expected=f"object conforming to {model.__name__}",
            actual_type=type(exc).__name__,
            code="model_validation",
            category=ToolArgumentErrorCategory.MODEL_VALIDATION,
        ) from exc


def _attach_post_call_hints(
    result: ToolResult,
    catalog: CatalogService,
    *,
    plugin_type: PluginKind,
    tool_name: str,
    plugin_name: str | None,
    config_snapshot: Mapping[str, object],
) -> ToolResult:
    """Resolve postscript hints from the catalog and attach them to a successful result.

    No-ops when the mutation failed (we don't second-guess validation
    errors with coaching), when ``plugin_name`` is ``None`` (gates,
    coalesces — no plugin to resolve against), or when the plugin's
    ``get_post_call_hints`` returns an empty tuple (no hint to attach,
    so emit a result that doesn't carry the optional field at all).

    See ``contracts/plugin_assistance.py`` for the discipline and
    ``ToolResult.to_dict`` for the emission rule.
    """
    if not result.success or plugin_name is None:
        return result
    hints = catalog.post_call_hints(
        plugin_type=plugin_type,
        plugin_name=plugin_name,
        tool_name=tool_name,
        config_snapshot=config_snapshot,
    )
    if not hints:
        return result
    return replace(result, post_call_hints=(*result.post_call_hints, *hints))


def _discovery_result(state: CompositionState, data: Any) -> ToolResult:
    """Build a result with unchanged composition state, including blob-only writes."""
    validation = state.validate()
    return ToolResult(
        success=True,
        updated_state=state,
        validation=validation,
        affected_nodes=(),
        data=data,
    )


class _RejectionOperation(Enum):
    """The state whose findings belong to one refused operation."""

    CANDIDATE = "candidate"
    SAVED_GRAPH = "saved_graph"

    def reject(
        self,
        state: CompositionState,
        error_msg: str,
        *,
        error_code: str,
        rejected_component: str | None,
        plugin_identity: tuple[str, str] | None = None,
        review_reference: CandidateReviewReferenceFacts | None = None,
        missing_controls: tuple[MissingRequiredControl, ...] = (),
    ) -> ToolResult:
        if type(error_code) is not str or not error_code.strip():
            raise AuditIntegrityError("Rejection operation requires a nonempty producer-owned error code")
        return _build_rejection_result(
            state,
            error_msg,
            operation=self,
            error_code=error_code,
            rejected_component=rejected_component,
            plugin_identity=plugin_identity,
            review_reference=review_reference,
            missing_controls=missing_controls,
        )


def _candidate_rejection_result(
    state: CompositionState,
    error_msg: str,
    *,
    error_code: str,
    rejected_component: str | None,
    plugin_identity: tuple[str, str] | None = None,
    review_reference: CandidateReviewReferenceFacts | None = None,
    missing_controls: tuple[MissingRequiredControl, ...] = (),
) -> ToolResult:
    """Refuse a candidate without attaching findings from the saved graph."""
    return _RejectionOperation.CANDIDATE.reject(
        state,
        error_msg,
        error_code=error_code,
        rejected_component=rejected_component,
        plugin_identity=plugin_identity,
        review_reference=review_reference,
        missing_controls=missing_controls,
    )


def _saved_graph_rejection_result(
    state: CompositionState,
    error_msg: str,
    *,
    error_code: str,
    rejected_component: str | None,
    plugin_identity: tuple[str, str] | None = None,
    review_reference: CandidateReviewReferenceFacts | None = None,
) -> ToolResult:
    """Refuse work on the saved graph while retaining its standing findings."""
    return _RejectionOperation.SAVED_GRAPH.reject(
        state,
        error_msg,
        error_code=error_code,
        rejected_component=rejected_component,
        plugin_identity=plugin_identity,
        review_reference=review_reference,
    )


def _build_rejection_result(
    state: CompositionState,
    error_msg: str,
    *,
    operation: _RejectionOperation,
    error_code: str | None,
    rejected_component: str | None,
    plugin_identity: tuple[str, str] | None,
    review_reference: CandidateReviewReferenceFacts | None,
    missing_controls: tuple[MissingRequiredControl, ...] = (),
) -> ToolResult:
    match operation:
        case _RejectionOperation.SAVED_GRAPH:
            validation = _prepend_rejection_entry(
                state.validate(),
                error_msg,
                error_code=error_code,
                plugin_identity=plugin_identity,
                rejected_component=rejected_component,
                review_reference=review_reference,
                missing_controls=missing_controls,
            )
        case _RejectionOperation.CANDIDATE:
            validation = _rejection_only_validation(
                error_msg,
                error_code=error_code,
                plugin_identity=plugin_identity,
                rejected_component=rejected_component,
                review_reference=review_reference,
                missing_controls=missing_controls,
            )
        case _:
            raise AuditIntegrityError("Unknown rejection operation")
    return ToolResult(
        success=False,
        updated_state=state,
        validation=validation,
        affected_nodes=(),
        _state_validation_withheld=operation is _RejectionOperation.CANDIDATE,
    )


def _failure_result(
    state: CompositionState,
    error_msg: str,
    *,
    error_code: str | None = None,
    with_state_validation: bool = True,
    plugin_identity: tuple[str, str] | None = None,
    rejected_component: str | None = None,
    review_reference: CandidateReviewReferenceFacts | None = None,
) -> ToolResult:
    """Build a ToolResult for a failed mutation.

    The rejection reason (``error_msg``) leads ``validation.errors`` as a
    synthetic ``ValidationEntry`` with component ``"rejected_mutation"``.

    ``with_state_validation`` decides whether ``state.validate()`` of the
    *unchanged* state follows it. Default True: for discovery tools and
    incremental mutations the standing state is what survives the rejection,
    and restricted planner surfaces rely on failure results to disclose its
    errors (see the pipeline-state disclosure tests). Full-replacement
    rejections (``set_pipeline``) pass False: there the unchanged state's
    errors are phantom repair targets — on an empty session they read
    ``no_source_configured`` / ``no_sinks_configured`` for a candidate whose
    source and sinks were configured correctly, and the raw-result surfaces
    (freeform chat tool messages, composer MCP responses) serialize
    ``ToolResult.to_dict()`` verbatim (elspeth-e89e6bf47a; tutorial session
    38e3e7f8 burned its repair budget on exactly that noise).

    ``plugin_identity`` records the ``(kind, plugin)`` this rejection is about,
    for the in-process planner consumer that attaches the plugin's contract.
    Pass it ONLY when the identity has already been resolved through the
    request's policy view — the caller knows; the message does not, and cannot
    be made to. Omitting it costs an enrichment, never correctness.
    """
    # Legacy producer families are migrated in subsequent bounded packets.
    return _build_rejection_result(
        state,
        error_msg,
        operation=_RejectionOperation.SAVED_GRAPH if with_state_validation else _RejectionOperation.CANDIDATE,
        error_code=error_code,
        rejected_component=rejected_component,
        plugin_identity=plugin_identity,
        review_reference=review_reference,
    )


REVIEW_RECONCILIATION_FAILURE_PREFIX: Final[str] = "Authoritative interpretation-review reconciliation failed"


def review_reconciliation_failure_message(exc: BaseException, *, retry_hint: str) -> str:
    """Name the invariant that failed inside ``reconcile_authoritative_reviews``.

    Ten distinct invariants raise out of that call — duplicate review
    identity, missing ``event_id`` / ``accepted_value``, a drifted artifact
    hash, an ``invented_source`` review on a transform node, a vague-term
    review that cannot round-trip without ``prompt_template_parts``, and the
    rest. Every ``set_pipeline`` / ``upsert_node`` / ``splice_transform`` /
    ``patch_node_options`` / ``patch_source_options`` boundary used to
    discard the exception and answer with one identical "re-inspect and
    retry" sentence, which names no repair. Session f33fa7c3 (2026-09-01)
    wedged on exactly that: the planner resubmitted a byte-identical payload
    twice and was rejected identically, the REPAIR_BLIND_REPEAT shape of the
    2026-08-19 withdrawal.

    Interpolating is redaction-safe. ``reconcile_authoritative_reviews``
    reads only the composition's own options — the raise sites quote pipeline
    identifiers (node ids, server-owned requirement ids), closed
    ``InterpretationKind`` values, and planner-authored user terms. None of
    them can reach row content, and the surrounding boundary already quotes
    rejected option keys and VALUES from plugin prevalidation (the
    ``_prevalidate_plugin_options`` message family).
    """
    if isinstance(exc, UnknownInterpretationRequirementError):
        retry_hint = (
            "Repair the rejected candidate's prompt_template_parts using one of its exact valid requirement IDs, "
            "or add the intended authorable requirement shell to that candidate. "
            "Node requirement IDs use user_term.strip() + ':' + node_id; internal spaces, case and punctuation "
            "are unchanged. Re-emit the intended candidate; the current saved graph does not contain a rejected new node."
        )
    reason = str(exc).strip().rstrip(".")
    if not reason:
        return f"{REVIEW_RECONCILIATION_FAILURE_PREFIX}. {retry_hint}"
    return f"{REVIEW_RECONCILIATION_FAILURE_PREFIX}: {reason}. {retry_hint}"


def build_plugin_schemas_for_failure(
    result: ToolResult,
    catalog: CatalogService,
    *,
    schema_unavailable_message: Callable[[PluginSchemaInfo], str | None] | None = None,
) -> Mapping[str, Mapping[str, JsonValue]] | None:
    """Build the ``plugin_schemas`` augmentation dict for a failed mutation.

    Reads ``ValidationEntry.plugin_identity`` from every entry in
    ``result.validation.errors`` (the leading ``rejected_mutation`` entry and
    any state-level errors that follow). The identity is a structural fact
    the PRODUCER stamped at the moment it built the failure, from the plugin
    it had already resolved through the request's policy view — never
    recovered from ``message``. Those messages quote model-authored text in
    three places (rejected option VALUES in the details tail, option KEYS in
    the secret_ref-placement head, the component NAME in the ``set_pipeline``
    attribution prefix), and each was enough to plant a plugin identity that
    no validator had admitted; ``catalog.get_schema`` on such a name raised
    out of ``execute_tool`` as a model-triggerable 500. Three successive
    message parsers were each defeated by a different one of those, so the
    parser is deleted rather than re-anchored (elspeth-f60d638661).

    Fails closed on absence: an entry with ``plugin_identity=None`` attaches
    nothing, whatever its message says. The model cannot plant an identity
    through message text because no text is read.

    Every distinct ``(kind, plugin)`` pair is resolved through
    ``catalog.get_schema`` and dumped with owned hint objects for storage
    and offer-specific projection, as with a discrete ``get_plugin_schema``
    tool call. When ``schema_unavailable_message`` is
    supplied, plugins hidden by the same availability gate as
    ``get_plugin_schema`` are omitted rather than inlining a forbidden
    schema. Keys are ``"<kind>/<plugin>"``, sorted, deduplicated.

    Returns ``None`` when the result is successful or when no entry carries
    an identity. The caller is responsible for restricting the call to
    declarations that set ``augments_on_failure=True`` (gated by
    ``_registry.should_augment_with_plugin_schemas``).

    Trust tier: server-controlled response shaping. A stamped identity was
    resolved by the producer, so ``catalog.get_schema`` raising here is a
    Tier-1 anomaly (a producer stamped a name it never resolved) —
    propagate, do not silently omit.
    """
    if result.success:
        return None
    discovered: dict[tuple[str, str], Mapping[str, Any]] = {}
    for entry in result.validation.errors:
        if entry.plugin_identity is None:
            continue
        kind, plugin_name = entry.plugin_identity
        key = (kind, plugin_name)
        if key in discovered:
            continue
        schema = catalog.get_schema(cast(PluginKind, kind), plugin_name)
        if schema_unavailable_message is not None and schema_unavailable_message(schema) is not None:
            continue
        discovered[key] = schema.model_dump()
    if not discovered:
        return None
    return {f"{kind}/{plugin_name}": payload for (kind, plugin_name), payload in sorted(discovered.items())}


def rejected_component_ref(component_type: str, component_id: str) -> str:
    """The canonical validation-component ref for a component a rejection is about.

    ``source`` ids already carry the canonical form (``source`` /
    ``source:<name>``, minted by ``source_component_id``); node and output ids
    are bare and take the ``node:`` / ``output:`` prefix. This is the one
    place the ``rejected_component`` grammar is minted for rejections, so the
    prose prefix (:func:`rejected_component_prefix`) and the structural fact
    cannot disagree (elspeth-e405ad7cd2, F10).
    """
    # ``component_type`` arrives in two vocabularies: the component family
    # (``source`` / ``node`` / ``output``, what the mutation tools pass) and the
    # plugin kind (``transform`` / ``sink``, what the credential payload's
    # ``components[].component_type`` historically carried). Both map onto the
    # same three ref families.
    if component_type == "source":
        return component_id
    if component_type in {"node", "transform"}:
        return f"node:{component_id}"
    if component_type in {"output", "sink"}:
        return f"output:{component_id}"
    raise AuditIntegrityError(f"unknown component_type {component_type!r} for a rejection subject")


def rejected_component_prefix(rejected_component: str) -> str:
    """The message prefix a set_pipeline rejection about one component carries.

    Use the same component identity for the human-readable label and the
    structured validation reference.
    """
    if rejected_component.startswith("node:"):
        return f"Node '{rejected_component.removeprefix('node:')}': "
    if rejected_component.startswith("edge:"):
        return f"Edge '{rejected_component.removeprefix('edge:')}': "
    if rejected_component.startswith("output:"):
        return f"Output '{rejected_component.removeprefix('output:')}': "
    if rejected_component == "source":
        return "Source 'source': "
    if rejected_component.startswith("source:"):
        return f"Source '{rejected_component.removeprefix('source:')}': "
    raise AuditIntegrityError(f"not a validation-component ref: {rejected_component!r}")


def _prepend_rejection_entry(
    base: ValidationSummary,
    error_msg: str,
    *,
    error_code: str | None = None,
    plugin_identity: tuple[str, str] | None = None,
    rejected_component: str | None = None,
    review_reference: CandidateReviewReferenceFacts | None = None,
    missing_controls: tuple[MissingRequiredControl, ...] = (),
) -> ValidationSummary:
    """Return a ValidationSummary with a leading rejected_mutation entry.

    Preserves all non-error fields (warnings, suggestions,
    edge_contracts, semantic_contracts) verbatim. ``is_valid`` is
    forced to False because a rejection entry is by construction a
    high-severity error.
    """
    rejection = ValidationEntry(
        component="rejected_mutation",
        message=error_msg,
        severity="high",
        error_code=error_code,
        plugin_identity=plugin_identity,
        rejected_component=rejected_component,
        review_reference=review_reference,
        missing_controls=missing_controls,
    )
    return ValidationSummary(
        is_valid=False,
        errors=(rejection, *base.errors),
        warnings=base.warnings,
        suggestions=base.suggestions,
        edge_contracts=base.edge_contracts,
        semantic_contracts=base.semantic_contracts,
    )


def _rejection_only_validation(
    error_msg: str,
    *,
    error_code: str | None = None,
    plugin_identity: tuple[str, str] | None = None,
    rejected_component: str | None = None,
    review_reference: CandidateReviewReferenceFacts | None = None,
    missing_controls: tuple[MissingRequiredControl, ...] = (),
) -> ValidationSummary:
    """Return a ValidationSummary holding only a rejected_mutation entry.

    Full-replacement rejections leave the state untouched AND replace it
    wholesale on success, so every field derived from validating that state
    (errors, warnings, suggestions, contracts) describes a state the caller
    is not editing and is withheld (elspeth-e89e6bf47a). ``is_valid`` is
    False because a rejection entry is by construction a high-severity
    error.
    """
    rejection = ValidationEntry(
        component="rejected_mutation",
        message=error_msg,
        severity="high",
        error_code=error_code,
        plugin_identity=plugin_identity,
        rejected_component=rejected_component,
        review_reference=review_reference,
        missing_controls=missing_controls,
    )
    return ValidationSummary(is_valid=False, errors=(rejection,))


# Key under which a merged rejection envelope reports the components it
# collected but did not list. Present only when the cap actually truncated,
# so a reader never has to distinguish "no overflow" from "not counted".
COMPONENTS_WITHHELD_KEY: Final[str] = "components_withheld"


def _merged_component_rejection_result(
    results: Sequence[ToolResult],
    *,
    components_withheld: int,
) -> ToolResult:
    """Merge one full-replacement candidate's per-component rejections.

    A full-replacement candidate is validated component by component; each
    failing component produces its own single-entry rejection envelope. This
    joins them into ONE envelope so a single repair turn names every defective
    component instead of the first (elspeth-4fad98a453): three defective
    components used to cost three turns, which is deterministic
    REPAIR_EXHAUSTED against the default repair budget.

    The FIRST failing component's envelope is the base — its ``data`` payload
    (including the credential-rejection repair block) and its leading entry
    stay exactly what a single-component rejection would have produced, so
    ordering is stable. Each feeder must be failed and lead with a
    ``rejected_mutation`` entry. Later components
    contribute their rejection entries only. ``components_withheld`` records
    the components the caller's reporting cap dropped; truncation is never
    silent.
    """
    if not results:
        raise AssertionError("Component rejection merge requires at least one result")
    for result in results:
        if result.success or not result.validation.errors or result.validation.errors[0].component != "rejected_mutation":
            raise AssertionError("Component rejection feeder must fail with a leading rejected_mutation entry")
    base = results[0]
    entries = tuple(entry for result in results for entry in result.validation.errors if entry.component == "rejected_mutation")
    data = base.data
    merged_data: Any = data
    if components_withheld:
        # KEEP `isinstance(..., Mapping)`. `ToolResult.__post_init__` runs
        # `freeze_fields(self, "data")`, so `base.data` is a MappingProxyType,
        # never an exact dict. Converging this on the house `type(x) is dict`
        # scalar idiom makes the test permanently False, sends every merge to
        # the else branch, and drops independent repair details from the
        # rejection envelope the model receives. Pinned by
        # tests/unit/web/composer/test_frozen_state_nominal_type_guards.py::
        # test_merged_component_rejection_keeps_the_whole_data_payload_of_a_frozen_result
        merged_data = (
            {**data, COMPONENTS_WITHHELD_KEY: components_withheld}
            if isinstance(data, Mapping)
            else {COMPONENTS_WITHHELD_KEY: components_withheld}
        )
    return replace(
        base,
        validation=ValidationSummary(is_valid=False, errors=entries),
        data=merged_data,
    )


def _mutation_result(
    new_state: CompositionState,
    affected: tuple[str, ...],
    *,
    prior_validation: ValidationSummary | None = None,
    data: Any = None,
    post_call_hints: tuple[ComposerHint, ...] = (),
    full_replacement: bool = False,
    component_echo: bool = True,
    edge_origins: tuple[str, ...] = (),
    catalog: PolicyCatalogView | None = None,
) -> ToolResult:
    """Build a ToolResult for a successful mutation.

    ``post_call_hints`` is the (possibly empty) tuple returned by the
    catalog's ``post_call_hints`` method for the just-configured
    plugin. Tool handlers compute it before calling here so the hint
    surface participates in the same envelope as ``validation`` and
    ``affected_nodes``. See ``contracts/plugin_assistance.py`` for
    the discipline; ``ToolResult.to_dict`` emits the field only when
    non-empty.

    ``affected`` is also what scopes the applied-component echo, so every
    mutating tool gets it from the identifiers it already reports — node ids,
    source component ids, and sink names — with no per-tool wiring.
    ``full_replacement`` suppresses that echo for the whole-document authoring
    tools (``set_pipeline``): there every component
    is affected, so the echo would be the whole-state read it exists to
    replace, and the model already holds those bytes verbatim in the call it
    just made.

    ``component_echo=False`` suppresses it for a call whose own ``data``
    reports exactly what changed (``upsert_node`` with ``routing_only``):
    there the echo would restate the step's unchanged options, up to its
    16 KiB cap, and building it serialises the whole graph first.

    ``catalog`` is for a caller that normalizes the result through
    :func:`normalize_tool_result_validation` immediately (the set_pipeline
    candidate builder). Without it the envelope carries the provisional
    ``new_state.validate()``, which normalization unconditionally discards and
    replaces with the request-scoped profile authority's result — a whole-graph
    walk whose output no one reads. With it the envelope is built from that
    authority directly and stamped with its snapshot hash, so normalization
    returns it unchanged: one authoritative walk instead of a discarded
    provisional walk plus the authoritative one. Policy lowering is unaffected:
    the authority still validates its own executable representation.
    Equivalent to normalizing the provisional envelope because a successful
    mutation's validation never carries ``rejected_mutation`` entries.
    """
    validation_snapshot_hash: str | None = None
    if catalog is None:
        validation = new_state.validate()
    else:
        validation = catalog.validate_composition_state(new_state).validation
        validation_snapshot_hash = catalog.snapshot.snapshot_hash
    echo = None if full_replacement or not component_echo else _applied_component_echo(new_state, affected, edge_origins)
    if echo == ECHO_OMITTED:
        # The graph has no exact set_pipeline form, or the component is over the ceiling.
        echo = None
        post_call_hints = (*post_call_hints, _ECHO_OMITTED_HINT)
    return ToolResult(
        success=True,
        updated_state=new_state,
        validation=validation,
        affected_nodes=affected,
        prior_validation=prior_validation,
        data=data,
        post_call_hints=post_call_hints,
        applied_component=echo,
        _validation_snapshot_hash=validation_snapshot_hash,
    )


def _apply_merge_patch(
    target: Mapping[str, Any],
    patch: dict[str, Any],
) -> dict[str, Any]:
    """Shallow merge-patch: overwrite or delete top-level keys in target."""
    result = dict(target)
    for key, value in patch.items():
        if value is None:
            # Delete-if-present: a None patch value removes the key. Access the
            # key directly (R9 remediation) rather than pop-with-default; the
            # membership guard preserves the silent no-op on an absent key.
            if key in result:
                del result[key]
        else:
            result[key] = value
    return result


def _serialize_source(source: SourceSpec) -> _DiagnosticSourceStatePayload:
    """Serialize a SourceSpec for diagnostic inspection.

    A DIAGNOSTIC view: ``options`` is emitted verbatim, server-owned keys
    (``source_authoring``, ``blob_ref``) included. Both inspection arms of
    ``get_pipeline_state`` land here — the whole-document
    ``_serialize_full_pipeline_state`` and the ``component="source"`` slice
    — and neither is a ``set_pipeline`` payload. The round-trippable
    projection is a separate component the tool schema names,
    ``get_pipeline_state(component="set_pipeline_arguments")``
    (``_serialize_set_pipeline_arguments``), which rebinds a blob-backed
    source through ``blob_id``.

    Keeping ``source_authoring`` here is the scoping elspeth-c67fbbbd83
    chose, not an oversight it missed. The leak that cost a planner turn
    was the per-turn state context block, projected by
    ``prompts.project_server_owned_option_metadata``; stripping this view
    would not have prevented it. Nor would a strip buy round-trippability:
    a blob-bound source replayed verbatim rejects on ``blob_ref`` first,
    because that guard cannot enforce ``path`` against the blob's canonical
    storage_path. Echoing the block costs nothing in any case —
    ``_drop_echoed_source_authoring`` accepts an exact echo of the stored
    value, and only a non-matching one rejects.
    """
    stored = _serialize_composition_source(source)
    return {
        "plugin": stored["plugin"],
        "on_success": stored["on_success"],
        "options": stored["options"],
        "on_validation_failure": stored["on_validation_failure"],
        "description": stored["description"] if "description" in stored else None,
    }


def _serialize_node(node: NodeSpec) -> _SetPipelineNodePayload:
    """Serialize a NodeSpec to the exact node payload for LLM consumption.

    Includes all fields (even None) so the LLM sees the full schema.

    Typed rather than ``dict[str, Any]`` because the envelope census reports
    ``_SetPipelineNodePayload``'s keys as this function's wire (through
    ``_serialize_set_pipeline_node``). While the type was only asserted over
    the result, a key added to the literal below shipped while the census kept
    reporting the TypedDict's — measured: 22 keys on the wire against 21
    censused, gate green, mypy clean (red-team RED5-2). The annotation is what
    holds the two equal; consumers wanting a plain mapping widen at their own
    call site.
    """
    stored = _serialize_composition_node(node)
    return {
        "id": stored["id"],
        "node_type": stored["node_type"],
        "plugin": stored["plugin"],
        "input": stored["input"],
        "on_success": stored["on_success"],
        "on_error": stored["on_error"],
        "options": stored["options"],
        "condition": stored["condition"] if "condition" in stored else None,
        "routes": stored["routes"] if "routes" in stored else None,
        "fork_to": stored["fork_to"] if "fork_to" in stored else None,
        "branches": stored["branches"] if "branches" in stored else None,
        "policy": stored["policy"] if "policy" in stored else None,
        "merge": stored["merge"] if "merge" in stored else None,
        "trigger": stored["trigger"] if "trigger" in stored else None,
        "output_mode": stored["output_mode"] if "output_mode" in stored else None,
        "expected_output_count": stored["expected_output_count"] if "expected_output_count" in stored else None,
        "timeout_seconds": stored["timeout_seconds"] if "timeout_seconds" in stored else None,
        "description": stored["description"] if "description" in stored else None,
        "scope_name": stored["scope_name"] if "scope_name" in stored else None,
        "scope_opener": stored["scope_opener"] if "scope_opener" in stored else None,
        "scope_policy": stored["scope_policy"] if "scope_policy" in stored else None,
    }


def _serialize_output(output: OutputSpec) -> _DiagnosticOutputStatePayload:
    """Serialize an OutputSpec for diagnostic inspection."""
    stored = _serialize_composition_output(output)
    return {
        "sink_name": stored["name"],
        "plugin": stored["plugin"],
        "options": stored["options"],
        "on_write_failure": stored["on_write_failure"],
        "description": stored["description"] if "description" in stored else None,
    }


def _serialize_full_pipeline_state(state: CompositionState, *, requested_component: str | None) -> _FullPipelineStatePayload:
    """Serialize the full state and expose accepted full-state spellings."""
    return {
        "sources": {name: _serialize_source(source) for name, source in state.sources.items()},
        "nodes": [_serialize_node(node) for node in state.nodes],
        "outputs": [_serialize_output(o) for o in state.outputs],
        "edges": [_serialize_edge(e) for e in state.edges],
        "metadata": _serialize_composition_metadata(state.metadata),
        "inspection": {
            "requested_component": requested_component,
            "resolved_component": "full",
            "accepted_full_state_aliases": list(_FULL_STATE_COMPONENT_ALIASES),
        },
    }


# Slice 4 additions — shared validation/repair helpers, file-sink collision-policy
# cluster, and source-validation policy strings. Pulled to ``_common`` so the
# per-plane files (sources/transforms/sinks/outputs/sessions) can avoid importing
# each other.

_DEFAULT_SOURCE_VALIDATION_FAILURE: Final[str] = "discard"

_SOURCE_VALIDATION_FAILURE_DESCRIPTION: Final[str] = (
    "Explicit non-empty failure choice required for new sources. 'discard' records the drop; "
    "Any other value, including 'quarantine', must match a configured output/sink name. "
    "a named route must satisfy sink and required-control policy. Omit only to preserve the same existing source's choice. "
    "Null/empty is invalid; no server default is supplied."
)

_STEP_DESCRIPTION_DESCRIPTION: Final[str] = (
    "One short sentence of plain prose saying what this step does, shown to reviewers "
    "on the Spec tab. Supply it for new steps. Preserve it during routing-only edits or explicit "
    "content-preservation requests; refresh it only when the requested change includes the step's "
    "purpose or description. Informational only — never affects validation or execution."
)

# The settings check of an aggregation trigger (core/config.py) admits exactly these two keys.
_TRIGGER_CONDITION_DESCRIPTION: Final[str] = (
    "Boolean expression over row['batch_count'] and row['batch_age_seconds']; do not use end_of_source here."
)


class FailureRouteChoiceError(ValueError):
    """Owned, value-free feedback for an absent ordinary failure choice."""


@dataclass(frozen=True, slots=True, kw_only=True)
class OmittedFailureRoute:
    """Keep the route of the same existing component, if it has one."""

    previous: str | None = None


@dataclass(frozen=True, slots=True)
class ExplicitNullFailureRoute:
    """Null was authored, independently of any existing route."""


@dataclass(frozen=True, slots=True)
class SuppliedFailureRoute:
    """Authored text, not yet normalized or checked for a usable choice."""

    text: str


type FailureRouteIntent = OmittedFailureRoute | ExplicitNullFailureRoute | SuppliedFailureRoute
type FailureRouteField = Literal["on_error", "on_validation_failure", "on_write_failure"]


def supplied_failure_route(value: str | None) -> ExplicitNullFailureRoute | SuppliedFailureRoute:
    """Project an admitted value only after establishing field presence."""
    return ExplicitNullFailureRoute() if value is None else SuppliedFailureRoute(value)


@dataclass(frozen=True, slots=True)
class DiscardFailureRoute:
    @property
    def value(self) -> Literal["discard"]:
        return "discard"


@dataclass(frozen=True, slots=True)
class NamedFailureRoute:
    """An open destination spelling, not proof of graph eligibility."""

    value: str


type ResolvedFailureRoute = DiscardFailureRoute | NamedFailureRoute


def resolve_failure_route_choice(
    intent: FailureRouteIntent,
    *,
    field: FailureRouteField,
) -> ResolvedFailureRoute:
    """Preserve only omitted updates; never invent a row-loss policy."""
    match intent:
        case OmittedFailureRoute(previous=route):
            pass
        case ExplicitNullFailureRoute():
            route = None
        case SuppliedFailureRoute(text=route):
            pass
        case _:
            assert_never(intent)
    if route is None or not route.strip():
        raise FailureRouteChoiceError(
            f"{field} requires an explicit non-empty failure choice. "
            "Supply 'discard' or an eligible named route; null and empty values are not choices."
        )
    if route != route.strip():
        raise FailureRouteChoiceError(
            f"{field} has leading or trailing whitespace. Remove it and retry with 'discard' or an eligible named route."
        )
    return DiscardFailureRoute() if route == "discard" else NamedFailureRoute(route)


def _build_credential_wiring_contract_failure(
    state: CompositionState,
    *,
    component_id: str,
    component_type: str,
    operation: _RejectionOperation,
    error_code: str | None,
    plugin_type: PluginKind | None = None,
    plugin_name: str | None = None,
    options: Any,
) -> ToolResult | None:
    """Reject literal credentials before a mutation writes them into state.

    The returned message advertises the *inline* secret_ref form first
    because that is the only path that works for new nodes:

    - ``set_pipeline`` is atomic, so a node whose options omit a required
      credential field fails pydantic validation and the whole mutation
      rolls back — meaning ``wire_secret_ref`` cannot be used to attach
      the secret post-hoc (the node never lands in state).
    - ``collect_credential_field_violations`` short-circuits on
      ``{secret_ref: NAME}`` markers and ``set_pipeline`` validates those
      deferred fields without resolving their values, so passing the marker
      inline in the node's options is the supported new-node path.

    The post-hoc ``wire_secret_ref`` sequence is still documented as
    the secondary path for nodes that already exist in state.
    """
    plugin_specific_fields = (
        allowed_secret_ref_fields(plugin_type, plugin_name) if plugin_type is not None and plugin_name is not None else frozenset()
    )
    if component_type == "node" and plugin_type == "transform" and plugin_name == "field_mapper":
        from elspeth.web.credential_guard import field_mapper_credential_options_projection

        options = field_mapper_credential_options_projection(options)
    fields = tuple(
        dict.fromkeys(
            collect_credential_field_violations(
                options,
                additional_credential_fields=plugin_specific_fields,
            )
        )
    )
    if not fields:
        return None

    credential_fields = tuple(f"{component_id}:{field}" for field in fields)
    field_list = ", ".join(credential_fields)
    repair_sequence = ("list_secret_refs", "validate_secret_ref", "wire_secret_ref")
    repair_text = "list_secret_refs -> validate_secret_ref -> wire_secret_ref"
    inline_instruction = (
        "Set `<field>: {secret_ref: NAME}` directly in the node's options "
        "when calling set_pipeline / upsert_node. (The marker is handled "
        "without resolving its value during option validation and resolved at "
        "execution time.) This "
        "rejection left pipeline state unchanged: repair by re-issuing only "
        "the rejected call with the marker substituted for the literal "
        "value — do not rebuild the pipeline from scratch. For a component "
        "already in state, patching just that component "
        "(patch_source_options / patch_node_options / patch_output_options) "
        "with the marker is the minimal correction."
    )
    post_hoc_instruction = f"Alternatively, after the node already exists in state, call {repair_text} to attach the marker post-hoc."
    error_msg = (
        f"Credential field(s) contain literal value(s): {field_list}. "
        f"Literal credential values were not stored. {inline_instruction} "
        f"{post_hoc_instruction}"
    )
    # The builder already receives the subject structurally (``component_type``
    # + ``component_id``), so it stamps ``rejected_component`` itself — every
    # caller, incremental tools included, gets attribution with no edit
    # (elspeth-e405ad7cd2, F10 round 2).
    subject = rejected_component_ref(component_type, component_id)
    result = _build_rejection_result(
        state,
        error_msg,
        operation=operation,
        error_code=error_code,
        rejected_component=subject,
        plugin_identity=None,
        review_reference=None,
    )
    return replace(
        result,
        data={
            "credential_fields": credential_fields,
            "components": (
                {
                    "component_id": component_id,
                    "component_type": component_type,
                    "fields": fields,
                },
            ),
            "repair": {
                "inline_form": {
                    "instruction": inline_instruction,
                    "example_options": {field: {"secret_ref": "<NAME>"} for field in fields},
                },
                "post_hoc_form": {
                    "instruction": post_hoc_instruction,
                    "tool_sequence": repair_sequence,
                },
            },
        },
    )


def _candidate_credential_wiring_contract_failure(
    state: CompositionState,
    *,
    component_id: str,
    component_type: str,
    plugin_type: PluginKind | None = None,
    plugin_name: str | None = None,
    options: Any,
) -> ToolResult | None:
    """Refuse a candidate's literal credentials before storing any effect."""
    return _build_credential_wiring_contract_failure(
        state,
        component_id=component_id,
        component_type=component_type,
        operation=_RejectionOperation.CANDIDATE,
        error_code="credential_literal_forbidden",
        plugin_type=plugin_type,
        plugin_name=plugin_name,
        options=options,
    )


def _saved_graph_credential_wiring_contract_failure(
    state: CompositionState,
    *,
    component_id: str,
    component_type: str,
    plugin_type: PluginKind | None = None,
    plugin_name: str | None = None,
    options: Any,
) -> ToolResult | None:
    """Refuse literal credentials while retaining the surviving saved graph."""
    return _build_credential_wiring_contract_failure(
        state,
        component_id=component_id,
        component_type=component_type,
        operation=_RejectionOperation.SAVED_GRAPH,
        error_code="credential_literal_forbidden",
        plugin_type=plugin_type,
        plugin_name=plugin_name,
        options=options,
    )


def _credential_wiring_contract_failure(
    state: CompositionState,
    *,
    component_id: str,
    component_type: str,
    plugin_type: PluginKind | None = None,
    plugin_name: str | None = None,
    options: Any,
    with_state_validation: bool = True,
) -> ToolResult | None:
    """Legacy credential operation for producer families awaiting migration."""
    return _build_credential_wiring_contract_failure(
        state,
        component_id=component_id,
        component_type=component_type,
        operation=_RejectionOperation.SAVED_GRAPH if with_state_validation else _RejectionOperation.CANDIDATE,
        error_code=None,
        plugin_type=plugin_type,
        plugin_name=plugin_name,
        options=options,
    )


@dataclass(frozen=True, slots=True)
class PluginPolicyViolation:
    error_code: PluginUnavailableReason
    message: str


# Plain-language cause per unavailability reason. Each names the DISTINCT
# deployment reality (not installed vs installed-but-not-enabled vs missing
# credential ...) so the composer model can tell the user exactly why a
# capability cannot be used and what an operator would change — instead of
# echoing a bare policy code.
_PLUGIN_UNAVAILABLE_EXPLANATIONS: Final[dict[PluginUnavailableReason, str]] = {
    PluginUnavailableReason.NOT_AUTHORIZED: (
        "the plugin is installed but not turned on in this deployment's plugin policy; an operator must enable it"
    ),
    PluginUnavailableReason.NOT_INSTALLED: "no plugin with this name is installed in this deployment",
    PluginUnavailableReason.LOCAL_REQUIREMENT_MISSING: (
        "the plugin is installed but a local requirement it depends on is missing in this deployment"
    ),
    PluginUnavailableReason.CREDENTIAL_MISSING: (
        "the plugin is turned on but the credential it needs is not configured in this deployment"
    ),
    PluginUnavailableReason.PROFILE_UNAVAILABLE: (
        "the plugin is installed but not turned on in this deployment — no operator profile is "
        "configured for it; an operator must enable one before it can be used"
    ),
    PluginUnavailableReason.WEB_SURFACE_PROHIBITED: WEB_PROHIBITED_PLUGIN_EXPLANATION,
}


def _plugin_unavailable_message(plugin_type: PluginKind, reason: PluginUnavailableReason) -> str:
    return f"{plugin_type} plugin selection is unavailable ({reason.value}): {_PLUGIN_UNAVAILABLE_EXPLANATIONS[reason]}"


def _prohibited_section(items: Sequence[PluginSummary]) -> tuple[ProhibitedPluginDisclosure, ...]:
    """Shape ``PolicyCatalogView.list_prohibited_*`` entries for chat discovery.

    Every ``item`` here already cleared ``PolicyCatalogView._prohibited`` —
    i.e. it carries ``PluginUnavailableReason.WEB_SURFACE_PROHIBITED``, the
    one closed reason this section ever names (R2-F18 / elspeth-28a695d7f4).
    Reuses the same static policy prose the attempt path
    (``_plugin_unavailable_message``) already shows on a rejected
    ``set_source`` — no new disclosure surface, just an earlier one, so a
    user naming a prohibited plugin gets the reason without first trying and
    failing.
    """
    return prohibited_plugin_section(items)


# gate/coalesce/row_union/queue are built-in node_types wired with plugin=null —
# they do not exist in the plugin registry, and answering a registry probe for
# them with "not installed" invites a false honest decline ("this deployment
# cannot merge branches"). These names are closed composer vocabulary, safe to
# echo.
_STRUCTURAL_NODE_TYPE_GUIDANCE: Final[dict[str, str]] = {
    "coalesce": (
        "'coalesce' is not a plugin — it is a built-in node_type that needs no plugin. Wire it as a "
        "node with node_type='coalesce', plugin=null, branches mapping each branch name to its "
        "incoming connection, policy (e.g. 'require_all') and merge (e.g. 'union'); downstream nodes "
        "read the coalesce node id as their input. SHAPE SELECTION: for same-input assessments "
        "with compatible node-wide model, system prompt and sampling settings, prefer one llm node's queries map (multi_query) "
        "when separate nodes or calls were not requested. Preserve requested branches even with "
        "the same input; use fork/coalesce for different branch settings, independent inputs or processing chains."
    ),
    "gate": (
        "'gate' is not a plugin — it is a built-in node_type that needs no plugin. Wire it as a node "
        "with node_type='gate', plugin=null, a `condition` row expression and routes for both 'true' and 'false' "
        "or for the returned text labels. Route to 'fork' with fork_to=[...] to fan a row out to several branches. "
        "Set node-level `on_error` to a declared sink or 'discard' for unroutable rows. "
        "In a group, you can name the step that closes it to count the row as lost. "
        "Required-control coverage still applies. Never author on_error as an edge."
    ),
    "row_union": (
        "'row_union' is not a plugin — it is a built-in node_type that needs no plugin. Wire it as a "
        "node with node_type='row_union', plugin=null, at least two ordered `branches` mapping each "
        "fork branch alias to its incoming connection, `input` equal to the first mapped connection "
        "as a serialization placeholder, and `on_success` naming a downstream processing connection. "
        "It has fixed require_all N-to-N semantics: it waits for every branch, then releases every "
        "original row unchanged in declared branch order; an optional finite positive "
        "`timeout_seconds` is supported."
    ),
    "queue": (
        "'queue' is not a plugin — it is a built-in node_type that needs no plugin, used for fan-in: "
        "a node with node_type='queue', plugin=null whose id doubles as its connection name; upstream "
        "nodes point on_success at it and one downstream node reads it as input."
    ),
}


def _plugin_selection_violation(
    context: ToolContext,
    plugin_type: PluginKind,
    name: str,
) -> PluginPolicyViolation | None:
    """Validate a new plugin selection against one request policy view.

    ``name`` is Tier-3 (an LLM tool-call argument), so the exact-``str`` check
    is fail-closed on purpose: a ``str`` subclass whose ``__eq__`` / ``__hash__``
    disagree with its bytes would otherwise reach the registry and catalog
    lookups below under one identity and be compared under another.
    """
    if type(name) is not str:
        return PluginPolicyViolation(
            error_code=PluginUnavailableReason.NOT_INSTALLED,
            message=_plugin_unavailable_message(plugin_type, PluginUnavailableReason.NOT_INSTALLED),
        )
    if plugin_type == "transform" and name in _STRUCTURAL_NODE_TYPE_GUIDANCE:
        return PluginPolicyViolation(
            error_code=PluginUnavailableReason.NOT_INSTALLED,
            message=_STRUCTURAL_NODE_TYPE_GUIDANCE[name],
        )
    try:
        plugin_id = PluginId(plugin_type, name)
    except ValueError:
        return PluginPolicyViolation(
            error_code=PluginUnavailableReason.NOT_INSTALLED,
            message=_plugin_unavailable_message(plugin_type, PluginUnavailableReason.NOT_INSTALLED),
        )
    reason = context.catalog.unavailable_reason(plugin_id)
    if reason is not None:
        return PluginPolicyViolation(
            error_code=reason,
            message=_plugin_unavailable_message(plugin_type, reason),
        )
    return None


class ComposerCatalogInternalError(RuntimeError):
    """A policy-admitted plugin failed its catalog schema probe."""


def _validate_plugin_name(
    context: ToolContext,
    plugin_type: PluginKind,
    name: str,
) -> PluginPolicyViolation | None:
    """Legacy selection plus schema probe for producer families not yet migrated."""
    violation = _plugin_selection_violation(context, plugin_type, name)
    if violation is not None:
        return violation
    assert type(name) is str
    try:
        context.catalog.get_schema(plugin_type, name)
    except PluginNotEnabledError:
        return PluginPolicyViolation(
            error_code=PluginUnavailableReason.LOCAL_REQUIREMENT_MISSING,
            message=_plugin_unavailable_message(plugin_type, PluginUnavailableReason.LOCAL_REQUIREMENT_MISSING),
        )
    except (ValueError, KeyError) as exc:
        raise ComposerCatalogInternalError("plugin catalog schema probe failed") from exc
    return None


def _plugin_policy_failure(
    state: CompositionState,
    violation: PluginPolicyViolation,
    *,
    component: str | None = None,
    with_state_validation: bool = True,
    rejected_component: str | None = None,
) -> ToolResult:
    message = violation.message if component is None else f"{component}: {violation.message}"
    return _failure_result(
        state,
        message,
        error_code=violation.error_code.value,
        with_state_validation=with_state_validation,
        rejected_component=rejected_component,
    )


def _candidate_plugin_policy_failure(
    state: CompositionState,
    violation: PluginPolicyViolation,
    *,
    component: str | None,
    rejected_component: str | None,
) -> ToolResult:
    message = violation.message if component is None else f"{component}: {violation.message}"
    return _candidate_rejection_result(
        state,
        message,
        error_code=violation.error_code.value,
        rejected_component=rejected_component,
    )


def _saved_graph_plugin_policy_failure(
    state: CompositionState,
    violation: PluginPolicyViolation,
    *,
    component: str | None,
    rejected_component: str | None,
) -> ToolResult:
    message = violation.message if component is None else f"{component}: {violation.message}"
    return _saved_graph_rejection_result(
        state,
        message,
        error_code=violation.error_code.value,
        rejected_component=rejected_component,
    )


def _validate_aggregation_trigger(trigger: Any) -> str | None:
    """Return an error message if an aggregation trigger does not match runtime settings."""
    if trigger is None:
        return None
    try:
        TriggerConfig.model_validate(trigger)
    except PydanticValidationError as exc:
        return f"Invalid aggregation trigger: {aggregation_trigger_error_detail(exc)}"
    return None


def _path_policy_refusal_message(context: ToolContext, web_message: str) -> str:
    """Keep file-authoring repair guidance specific to the owning route."""
    if context.mcp_root_authority is not None or (context.data_dir is None and context.require_data_dir_for_paths):
        return "Local file paths require configured data root authority and must remain within the configured data root (--data-dir)."
    return web_message


_WEB_SOURCE_FILE_BINDING_MESSAGE = (
    "Source file path options (path or file) cannot be used in Composer. Use set_source_from_blob; "
    "upload the file first if it is not already in this session's files."
)


def _validate_source_path(
    options: Mapping[str, Any],
    data_dir: str | None,
    *,
    session_id: str | None,
    require_data_dir: bool = False,
    mcp_root_authority: McpConfiguredRootAuthority | None = None,
) -> str | None:
    """Validate local sources under the owned MCP root or Web blob subtree.

    Returns an error message if validation fails, None if OK.
    Uses Path.resolve() + is_relative_to() to defeat ../ traversal.
    """
    require_mcp_root_context(mcp_root_authority, data_dir=data_dir, session_id=session_id)
    if session_id is not None and mcp_root_authority is None and source_file_lacks_binding(options):
        return _WEB_SOURCE_FILE_BINDING_MESSAGE
    if mcp_root_authority is None and data_dir is None and not require_data_dir:
        # No confinement applies on this route, so the lexical path gate has
        # nothing to protect; plugin option validation owns malformed values and
        # carries the catalogued repair guidance.
        return None
    for key in SOURCE_LOCAL_PATH_OPTION_KEYS:
        if key in options:
            if not is_local_path_value(options[key]):
                return "Source local path must be a nonempty string without NUL"
            if mcp_root_authority is not None:
                resolved = resolve_data_path(options[key], str(mcp_root_authority.root))
                if not resolved.is_relative_to(mcp_root_authority.root):
                    return "Source local path is outside the configured data root"
                continue
            if data_dir is None:
                if not require_data_dir:
                    return None
                return (
                    "Path violation (S2): source path options require data_dir "
                    "for allowlist enforcement. Bind uploaded files through "
                    "set_source_from_blob or provide the dispatcher data_dir."
                )
            allowed = allowed_source_directories(data_dir, session_id=session_id)
            resolved = resolve_data_path(options[key], data_dir)
            if not any(resolved.is_relative_to(d) for d in allowed):
                return (
                    f"Path violation (S2): '{options[key]}' is outside the "
                    f"allowed directories. Source file paths "
                    f"must be under this session's {data_dir}/blobs/<session>/ subtree."
                )
    return None


def _validate_sink_path(
    options: dict[str, Any],
    data_dir: str | None,
    *,
    session_id: str | None,
    require_data_dir: bool = False,
    mcp_root_authority: McpConfiguredRootAuthority | None = None,
) -> str | None:
    """Validate that sink path options are under allowed output directories.

    Returns an error message if validation fails, None if OK.
    Mirrors _validate_source_path but uses _allowed_sink_directories.
    Web writes are confined to the caller's own session subtrees;
    ``session_id=None`` grants no Web paths. MCP has separate root authority.
    """
    require_mcp_root_context(mcp_root_authority, data_dir=data_dir, session_id=session_id)
    if mcp_root_authority is not None:
        for key in SINK_LOCAL_PATH_OPTION_KEYS:
            if key in options:
                if not is_local_path_value(options[key]):
                    return "Output local path must be a nonempty string without NUL"
                if not resolve_data_path(options[key], str(mcp_root_authority.root)).is_relative_to(mcp_root_authority.root):
                    return "Output local path is outside the configured data root"
        return None
    if data_dir is None:
        if require_data_dir and any(key in options for key in SINK_LOCAL_PATH_OPTION_KEYS):
            return "Output local paths require configured data root authority"
        return None

    allowed = allowed_sink_directories(data_dir, session_id=session_id)

    for key in SINK_LOCAL_PATH_OPTION_KEYS:
        if key in options:
            if not is_local_path_value(options[key]):
                return "Output local path must be a nonempty string without NUL"
            resolved = resolve_sink_data_path(options[key], data_dir, session_id=session_id)
            if not any(resolved.is_relative_to(d) for d in allowed):
                return (
                    f"Path violation (S2): '{key}' value '{options[key]}' is outside the "
                    f"allowed directories. Sink output paths "
                    f"must be under this session's {data_dir}/outputs/<session>/ "
                    f"or {data_dir}/blobs/<session>/ subtree."
                )
    return None


def _validate_transform_provider_config_path(
    options: Mapping[str, Any],
    data_dir: str | None,
    *,
    session_id: str | None,
    require_data_dir: bool = False,
    mcp_root_authority: McpConfiguredRootAuthority | None = None,
) -> str | None:
    """Validate nested provider_config path options are under allowed dirs.

    A transform may carry a local persist_directory under
    ``options["provider_config"]`` (no shipped plugin does since 0.8.18). It is
    a read/write target like a sink, so
    it is confined to the allowed sink directories — including the per-session
    blob confinement (elspeth-bdc17cfdb1): a persist_directory pointed at
    another session's blob subtree would disclose that session's data on read
    as well as corrupt it on write. Non-RAG transforms have no provider_config
    dict and are skipped cleanly.

    Returns an error message if validation fails, None if OK.
    """
    require_mcp_root_context(mcp_root_authority, data_dir=data_dir, session_id=session_id)
    provider_config = options["provider_config"] if "provider_config" in options else None
    if not isinstance(provider_config, Mapping):
        return None

    for key in NESTED_LOCAL_PATH_OPTION_KEYS:
        if key not in provider_config:
            continue
        value = provider_config[key]
        # A null nested path must be skipped, not resolved — Path(None) raises.
        # Mirrors the runtime siblings (service/validation) which guard on
        # ``value is not None`` before resolving.
        if value is None:
            continue
        if not is_local_path_value(value):
            return "Provider local path must be a nonempty string without NUL"
        if mcp_root_authority is not None:
            if not resolve_data_path(value, str(mcp_root_authority.root)).is_relative_to(mcp_root_authority.root):
                return "Provider local path is outside the configured data root"
            continue
        if data_dir is None:
            if require_data_dir:
                return "Provider local paths require configured data root authority"
            continue
        allowed = allowed_sink_directories(data_dir, session_id=session_id)
        resolved = resolve_sink_data_path(value, data_dir, session_id=session_id)
        if not any(resolved.is_relative_to(d) for d in allowed):
            return (
                f"Path violation (S2): provider_config '{key}' value "
                f"'{value}' is outside the allowed directories. "
                f"Transform provider paths must be under this session's "
                f"{data_dir}/outputs/<session>/ or {data_dir}/blobs/<session>/ subtree."
            )
    return None


_DEFERRED_FIELD_SHAPE_PLACEHOLDER: Final[str] = "deferred value withheld from authoring validation"


def _value_source_error(config: object, plugin_type: PluginKind, plugin_name: str) -> str | None:
    """Format the config's ``VALUE_SOURCES`` findings, or None when it declares none/passes."""
    findings = check_config_value_sources(config, component_id=plugin_name)
    if not findings:
        return None
    return f"Invalid options for {plugin_type} '{plugin_name}': " + "; ".join(f.reason for f in findings)


def _deferred_value_source_error(
    config_cls: type[PluginConfigProtocol],
    options: dict[str, Any],
    deferred_keys: set[str],
    plugin_type: PluginKind,
    plugin_name: str,
) -> str | None:
    """Enforce knowable declarations when a deferred value prevents construction.

    A deferred field (``secret_ref`` marker, ``inline_content`` blob) is withheld
    before construction, so a config model that requires it cannot be built and
    the caller's normal value-source pass is unreachable. Catalog membership does
    not depend on that field, though: ``check_config_value_sources`` only reads
    the field names a declaration names. Build a SHAPE-ONLY config with
    ``model_construct`` — no validators run, so nothing here can invent a verdict
    about the deferred content — and run the declarations against the authored
    values.

    ``model_construct`` is deliberate, not a shortcut past validation: the caller
    has already established that every non-deferred field validates. Filling the
    deferred keys keeps every attribute present, because ``_read_field`` reads
    without a default and treats a missing declared field as a plugin contract
    bug. A finding ON a deferred key is dropped: its real value lives in a blob
    or a secret store, so its catalog membership is unknowable here and claiming
    otherwise would reject valid authoring. The shaped config is read by the
    declarations and discarded — it never reaches CompositionState.
    """
    if not issubclass(config_cls, PluginConfig):
        # ``PluginConfigProtocol`` promises only from_dict/model_json_schema.
        # Building without validation needs the pydantic model API, which only
        # ELSPETH's own PluginConfig base guarantees (ADR-032: narrow nominally
        # against a class we define, never structurally). A config model from
        # outside that tree cannot be shaped here, so its declarations stay
        # unknowable while a field is deferred — the same answer this path gave
        # before, and not a claim that they pass.
        return None

    # After-model validators cannot run while a nested blob string is deferred.
    # Emitted-value declarations can still inspect the authored sibling options
    # without inventing blob contents or relaxing placeholder protection.
    for path, value, reason in emitted_option_values(config_cls, options):
        if env_placeholders_in(value):
            return f"Invalid options for {plugin_type} '{plugin_name}': {path} must not contain environment-variable placeholders; {reason}"

    shaped_options = dict(options)
    for key in deferred_keys:
        shaped_options[key] = _DEFERRED_FIELD_SHAPE_PLACEHOLDER
    shaped = config_cls.model_construct(**shaped_options)
    findings = tuple(
        finding for finding in check_config_value_sources(shaped, component_id=plugin_name) if finding.field_name not in deferred_keys
    )
    if not findings:
        return None
    return f"Invalid options for {plugin_type} '{plugin_name}': " + "; ".join(f.reason for f in findings)


def _deferred_nested_blob_key(error: ErrorDetails) -> str | None:
    """Identify only a deferred string value at a nested mapping or list path.

    Keep sibling, container and extra-field errors. No replacement content is
    invented. Integer positions retain the authored list order.
    """
    location = error["loc"]
    if (
        len(location) > 1
        and type(location[0]) is str
        and all(type(part) in (str, int) for part in location)
        and error["type"] == "string_type"
        and is_inline_content_reference(error["input"])
    ):
        return location[0]
    return None


def _prevalidate_plugin_options(
    plugin_type: PluginKind,
    plugin_name: str,
    options: dict[str, Any],
    *,
    injected_fields: dict[str, Any] | None = None,
) -> str | None:
    """Pre-validate plugin options against the plugin's config model.

    Catches missing required options (e.g., schema, operations) and
    malformed values (e.g., invalid field specs) BEFORE storing them in
    CompositionState. Returns None if valid, or a descriptive error
    message suitable for returning to the LLM agent.

    The plugin's own Pydantic config model is the authority — this
    function asks the plugin what it needs rather than hardcoding
    knowledge about individual plugins.

    Secret-ref markers (``{"secret_ref": "NAME"}``) are withheld from the
    primary config-model validation and field-level errors on those fields are
    filtered because they ARE provisioned. If a model-level validator needs to
    observe paired or conditional credential presence, validation is retried
    with the shared non-secret placeholder. Real secret values remain
    unavailable to authoring and are resolved only at execution time.

    Args:
        plugin_type: "source", "transform", or "sink".
        plugin_name: Plugin name (e.g., "csv", "value_transform").
        options: Options dict as provided by the LLM agent.
        injected_fields: Synthetic values for fields that come from
            other parts of the pipeline spec (e.g., on_validation_failure
            for sources). Merged into options for validation only —
            not stored.
    """
    secret_ref_placement_error = _secret_ref_placement_error(plugin_type, plugin_name, options)
    if secret_ref_placement_error is not None:
        return secret_ref_placement_error

    try:
        if plugin_type == "source":
            config_cls = get_source_config_model(plugin_name, options)
        elif plugin_type == "transform":
            config_cls = get_transform_config_model(plugin_name, options)
        elif plugin_type == "sink":
            config_cls = get_sink_config_model(plugin_name)
        else:
            # PluginKind is Literal["source", "transform", "sink"] — unreachable.
            raise AssertionError(f"_prevalidate_plugin_options: unexpected plugin_type={plugin_type!r}")
    except UnknownPluginTypeError:
        return f"Unknown {plugin_type} plugin '{plugin_name}'. Call list_{plugin_type}s to see available {plugin_type} plugins."
    except ValueError as exc:
        # Config model selection raised (e.g. unknown LLM provider) — surface it.
        return f"Invalid options for {plugin_type} '{plugin_name}': {exc}"

    if config_cls is None:
        return None

    # Options may contain frozen containers (MappingProxyType, tuple) from
    # CompositionState.  Thaw them so Pydantic receives plain dicts/lists.
    merged = deep_thaw(options)
    if injected_fields:
        for k, v in injected_fields.items():
            if k not in merged:
                merged[k] = v
    if plugin_type == "transform" and plugin_name == "llm":
        _mask_pending_interpretation_placeholders_for_authoring_validation(merged)
        # Deferred query templates stop model validators from running. Retain
        # the knowable fallback prerequisite without inventing template text.
        queries = merged["queries"] if "queries" in merged else None
        query_entries = queries.values() if type(queries) is dict else queries if type(queries) is list else ()
        prompt_template = merged["prompt_template"] if "prompt_template" in merged else None
        if prompt_template is None and any(
            type(query) is dict and ("template" not in query or query["template"] is None) for query in query_entries
        ):
            return f"Invalid options for {plugin_type} '{plugin_name}': prompt_template: Field required"

    # Withhold secret_ref markers from the primary validation pass. A
    # secret-ref'd field IS provisioned (the user called wire_secret_ref, or
    # operator-profile lowering injected the credential as a scoped marker),
    # just deferred to execution time. The canonical parser accepts both the
    # bare {"secret_ref"} form and the scoped {"secret_ref", "secret_scope"}
    # form profile lowering emits.
    placeholder_options = redact_secret_refs_for_validation(merged)
    has_secret_ref = bool(collect_secret_ref_marker_sites(merged))
    secret_ref_keys: set[str] = set()
    for key, value in list(merged.items()):
        if parse_secret_ref_marker(value) is not None:
            secret_ref_keys.add(key)
            del merged[key]

    # Strip widened blob_ref(inline_content) markers before validation.  Like
    # secret_ref, these fields are provisioned but deferred to runtime
    # resolution; bind_source remains source-only and is deliberately not
    # stripped here.
    blob_inline_ref_keys: set[str] = set()
    for key, value in list(merged.items()):
        shape = is_widened_blob_ref(value)
        if shape is not None and shape.mode == "inline_content":
            blob_inline_ref_keys.add(key)
            del merged[key]
            del placeholder_options[key]

    try:
        config = config_cls.from_dict(merged, plugin_name=plugin_name)
    except PluginConfigError as exc:
        cause = exc.__cause__
        nested_blob_keys = (
            {key for error in cause.errors() if (key := _deferred_nested_blob_key(error)) is not None}
            if isinstance(cause, PydanticValidationError)
            else set()
        )
        if not has_secret_ref and not blob_inline_ref_keys and not nested_blob_keys:
            # No secret refs were stripped — report the error as-is.
            msg = exc.cause if exc.cause is not None else str(exc)
            return f"Invalid options for {plugin_type} '{plugin_name}': {msg}"

        if has_secret_ref:
            # A missing deferred credential can prevent Pydantic from running
            # EVERY model validator, so the primary error shape cannot tell us
            # whether unrelated model-level errors exist. Retry with the same
            # non-secret placeholder used by export preflight regardless of the
            # primary error locations. A successful retry yields a real config
            # that must continue into value-source validation below.
            try:
                with deferred_secret_value_validation(DeferredSecretValueValidation()):
                    config = config_cls.from_dict(placeholder_options, plugin_name=plugin_name)
            except PluginConfigError as placeholder_exc:
                # Inline blob content is another deferred value, but it has no
                # type-safe generic placeholder. Preserve its established
                # field-level filtering while retaining every unrelated error
                # discovered after the secret placeholder unblocked validation.
                placeholder_cause = placeholder_exc.__cause__
                if isinstance(placeholder_cause, PydanticValidationError):
                    placeholder_nested_keys = {
                        key for error in placeholder_cause.errors() if (key := _deferred_nested_blob_key(error)) is not None
                    }
                    if blob_inline_ref_keys or placeholder_nested_keys:
                        remaining = [
                            error
                            for error in placeholder_cause.errors()
                            if not (error["loc"] and error["loc"][0] in blob_inline_ref_keys)
                            and not is_deferred_blob_error(error, placeholder_cause.errors())
                        ]
                        if not remaining:
                            return _deferred_value_source_error(
                                config_cls,
                                placeholder_options,
                                secret_ref_keys | blob_inline_ref_keys | placeholder_nested_keys,
                                plugin_type,
                                plugin_name,
                            )
                        lines = "; ".join(f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in remaining)
                        return f"Invalid options for {plugin_type} '{plugin_name}': {lines}"
                msg = placeholder_exc.cause if placeholder_exc.cause is not None else str(placeholder_exc)
                return f"Invalid options for {plugin_type} '{plugin_name}': {msg}"

        if not has_secret_ref:
            # Only inline blob refs were withheld. Filter out field-level
            # errors on those deferred fields while retaining every unrelated
            # validation failure.
            if not isinstance(cause, PydanticValidationError):
                # ValueError path (model validators) — can't filter per-field.
                msg = exc.cause if exc.cause is not None else str(exc)
                return f"Invalid options for {plugin_type} '{plugin_name}': {msg}"

            remaining = [
                e
                for e in cause.errors()
                if not (e["loc"] and e["loc"][0] in blob_inline_ref_keys) and not is_deferred_blob_error(e, cause.errors())
            ]
            if not remaining:
                return _deferred_value_source_error(
                    config_cls, placeholder_options, blob_inline_ref_keys | nested_blob_keys, plugin_type, plugin_name
                )

            # Re-format only the non-deferred errors.
            lines = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in remaining)
            return f"Invalid options for {plugin_type} '{plugin_name}': {lines}"

    # Construction passed type/required validation. Now enforce the config's
    # VALUE_SOURCES declarations (e.g. OpenRouter ``model`` catalog membership)
    # at authoring time — the same structured check the bundle walker runs at
    # instantiation (engine/orchestrator/preflight.py). This catches a
    # hallucinated catalog value here, with an actionable ``list_models`` hint,
    # instead of letting it slip through prevalidation. Catalog membership is a
    # value-source concern, deliberately NOT enforced in config construction.
    return _value_source_error(config, plugin_type, plugin_name)


@observation_boundary(
    tier=3,
    source="composer/LLM-authored llm node options mapping (Tier-3) whose prompt_template value is "
    "untyped, taken from an untrusted upsert_node / patch_node_options payload before plugin "
    "config prevalidation",
    source_param="options",
    suppresses=("R1", "R5"),
    invariant="rewrites options['prompt_template'] in place only when it is present and holds a str; "
    "any other shape (absent, non-str, or already resolved) is left untouched, never raises",
)
def _mask_pending_interpretation_placeholders_for_authoring_validation(
    options: dict[str, Any],
) -> None:
    """Allow unresolved interpretation placeholders during composer authoring.

    ``{{interpretation:<term>}}`` is a Phase 5b composer-review token, not a
    runtime Jinja variable. The LLM must be able to stage a pending LLM node
    carrying that token so ``request_interpretation_review`` can create the
    audit row and the user can resolve it. Runtime remains strict: execution
    rejects unresolved placeholders before YAML generation, and resolved
    prompts validate through the normal LLM config path.
    """

    if "approved_prompt_artifact_hash" in options:
        return
    prompt_template = options.get("prompt_template")
    if not isinstance(prompt_template, str):
        return
    options["prompt_template"] = INTERPRETATION_PLACEHOLDER_RE.sub(
        PENDING_INTERPRETATION_AUTHORING_TEXT,
        prompt_template,
    )


# Advisories served through the ``_mutation_result`` data channel (under the
# ``server_owned_metadata_note`` key) when echoed server-owned metadata was
# accepted and re-derived rather than rejected (elspeth-c67fbbbd83).
_ECHOED_REVIEW_METADATA_NOTE: Final[str] = (
    "interpretation_requirements rows matching the server's stored review state "
    "were accepted as an echo; resolver-owned review metadata is re-derived "
    "server-side and does not need to be sent back. Omit those rows (or send "
    "only pending {kind, user_term, draft} shells with optional display_title) on future writes."
)
_ECHOED_SOURCE_AUTHORING_NOTE: Final[str] = (
    "source_authoring matched the server's stored provenance block exactly and "
    "was ignored: it is server-stamped and does not need to be sent back. Omit "
    "source_authoring from future writes."
)


def _echoed_metadata_note(*, requirement_echo: bool, authoring_echo: bool = False) -> str | None:
    """Compose the advisory for echoed server-owned metadata, or ``None``."""
    notes: list[str] = []
    if authoring_echo:
        notes.append(_ECHOED_SOURCE_AUTHORING_NOTE)
    if requirement_echo:
        notes.append(_ECHOED_REVIEW_METADATA_NOTE)
    return " ".join(notes) if notes else None


@observation_boundary(
    tier=3,
    source="the untrusted composer tool-call delta's options mapping (Tier-3) whose "
    "interpretation_requirements entry carries rows the planner echoed back from a serialized state",
    source_param="options",
    suppresses=("R1", "R5"),
    invariant="returns (options, False) unchanged for every echoed row that does not hash-match a "
    "stored row, so a row this boundary cannot read is left verbatim for the admission gate to "
    "reject; never raises",
)
def _normalize_echoed_interpretation_requirements(
    options: Mapping[str, Any],
    *,
    stored_options: Mapping[str, Any] | None,
) -> tuple[Mapping[str, Any], bool]:
    """Reduce echoed server-owned requirement rows back to author shells.

    A planner doing read-modify-write over a serialized state echoes the
    stored ``interpretation_requirements`` rows — the canonical persisted rows
    or the reduced planner-context projection
    (:func:`project_planner_context_interpretation_requirement`). Those rows
    carry resolver-owned fields, so
    :func:`_resolver_owned_interpretation_requirement_error` would reject the
    whole call even though the write asserts nothing new
    (elspeth-c67fbbbd83). An echoed row that EXACTLY matches a stored row
    (``stable_hash``-equal to the deep-thawed canonical row or to its
    planner-context projection) is therefore reduced to its author-owned
    pending shell ``{kind, user_term, draft}`` with optional ``display_title``: the shell passes admission,
    canonicalization re-keys it to the stored id, and
    ``reconcile_authoritative_reviews`` restores the resolved server row —
    the same round trip a well-behaved planner performs by hand. Any row that
    does NOT match — a single differing field included — is left verbatim for
    the gate to reject, so the elspeth-4496f61e30 forgery guard is untouched
    for non-matching values, and a forged "resolved" row on a component with
    no stored counterpart never matches anything. A server-staged
    required-control row is never normalized to a shell; the separate
    boundary drops its exact echo and keeps the stored row.

    Returns the (possibly rewritten) options and whether any row was reduced.
    """
    if stored_options is None or INTERPRETATION_REQUIREMENTS_KEY not in options:
        return options, False
    if INTERPRETATION_REQUIREMENTS_KEY not in stored_options:
        return options, False
    supplied_rows = options[INTERPRETATION_REQUIREMENTS_KEY]
    if type(supplied_rows) is not list:
        return options, False
    shells_by_echo_hash: dict[str, dict[str, Any]] = {}
    for stored in parse_interpretation_requirements(stored_options) or ():
        kind = stored["kind"]
        user_term = stored["user_term"]
        draft = stored["draft"]
        if draft is None:
            continue
        shell = {"kind": kind, "user_term": user_term, "draft": draft}
        if "display_title" in stored:
            shell["display_title"] = stored["display_title"]
        shells_by_echo_hash[stable_hash(deep_thaw(stored))] = shell
        shells_by_echo_hash[stable_hash(project_planner_context_interpretation_requirement(stored))] = shell
    if not shells_by_echo_hash:
        return options, False
    normalized_rows: list[object] = []
    normalized_any = False
    for supplied in supplied_rows:
        if isinstance(supplied, Mapping):
            echo_hash = stable_hash(deep_thaw(supplied))
            matched_shell = shells_by_echo_hash[echo_hash] if echo_hash in shells_by_echo_hash else None
            if matched_shell is not None:
                normalized_rows.append(dict(matched_shell))
                normalized_any = True
                continue
        normalized_rows.append(supplied)
    if not normalized_any:
        return options, False
    return {**options, INTERPRETATION_REQUIREMENTS_KEY: normalized_rows}, True


@observation_boundary(
    tier=3,
    source="model-supplied composer node options payload",
    source_param="options",
    suppresses=("R1", "R5"),
    invariant=(
        "only an exact echo of a stored server-staged row is dropped; changed model rows remain for admission; "
        "malformed stored rows raise, and so does a stored decision review whose term is not registered"
    ),
)
def _server_staged_requirement_boundary(
    options: Mapping[str, object], *, stored_options: Mapping[str, object] | None, node_id: str
) -> tuple[Mapping[str, object], str | None]:
    if stored_options is None or INTERPRETATION_REQUIREMENTS_KEY not in options:
        return options, None
    if INTERPRETATION_REQUIREMENTS_KEY not in stored_options:
        return options, None
    try:
        stored_rows = parse_interpretation_requirements(stored_options)
    except (KeyError, TypeError, ValueError) as exc:
        raise AuditIntegrityError(f"Malformed stored review on node {node_id!r}", damaged_session_state=True) from exc
    echoes: dict[str, str] = {}
    for stored in stored_rows or ():
        term = stored["user_term"]
        refuse_unregistered_stored_decision_review(kind=InterpretationKind(stored["kind"]), component_id=node_id, user_term=term)
        if not is_server_staged_review(stored["kind"], term):
            continue
        shell = {
            "kind": stored["kind"],
            "user_term": term,
            "draft": stored["draft"],
        }
        if "display_title" in stored:
            shell["display_title"] = stored["display_title"]
        for view in (stored, project_planner_context_interpretation_requirement(stored), shell):
            echoes[stable_hash(deep_thaw(view))] = term
    if not echoes:
        return options, None
    supplied_rows = options[INTERPRETATION_REQUIREMENTS_KEY]
    if supplied_rows == []:
        term = next(iter(echoes.values()))
        return options, (
            f"Node '{node_id}' carries a server-staged review ({term}) that only the user can resolve, on its card. "
            "interpretation_requirements [] would clear it. Nothing was changed. To edit the node, "
            "re-send it without interpretation_requirements; the review is kept."
        )
    if not isinstance(supplied_rows, list):
        return options, None
    kept = [row for row in supplied_rows if not isinstance(row, Mapping) or stable_hash(deep_thaw(row)) not in echoes]
    if len(kept) == len(supplied_rows):
        return options, None
    rewritten = dict(options)
    if kept:
        rewritten[INTERPRETATION_REQUIREMENTS_KEY] = kept
    else:
        del rewritten[INTERPRETATION_REQUIREMENTS_KEY]
    return rewritten, None


# Single letters from other scripts that render like a Latin letter, and two
# digits that render like letters, mapped to that letter (lower case). This is a
# fixed subset for one comparison, not a general confusables table: characters
# outside it compare as themselves.
_RESERVED_TERM_LOOKALIKES = str.maketrans(
    {
        "\u0430": "a",
        "\u0441": "c",
        "\u0501": "d",
        "\u0435": "e",
        "\u0261": "g",
        "\u04bb": "h",
        "\u0456": "i",
        "\u0458": "j",
        "\u043a": "k",
        "\u04cf": "l",
        "\u043e": "o",
        "\u0440": "p",
        "\u051b": "q",
        "\u0455": "s",
        "\u0443": "y",
        "\u0445": "x",
        "\u051d": "w",
        "\u03b1": "a",
        "\u03b5": "e",
        "\u03b9": "i",
        "\u03ba": "k",
        "\u03bd": "v",
        "\u03bf": "o",
        "\u03c1": "p",
        "\u03c4": "t",
        "\u03c5": "u",
        "\u03c7": "x",
        "\u0131": "i",
        "\u0269": "i",
        "\u0251": "a",
        "\u0142": "l",
        "0": "o",
        "1": "l",
    }
)
# Letters with no visible glyph (Hangul and braille fillers).
_INVISIBLE_LETTERS = frozenset("\u115f\u1160\u3164\uffa0\u2800")


def _reserved_term_skeleton(term: str) -> str:
    """Fold a term for comparison with the reserved server terms.

    Compatibility forms are decomposed, invisible and combining characters are
    dropped, case is folded, and the fixed look-alike letters above map to
    their Latin letter. Every other character is kept as itself, so a term in
    another script, or one that mixes scripts, does not match.
    """
    kept = "".join(
        char
        for char in unicodedata.normalize("NFKD", term)
        if unicodedata.category(char) not in {"Cf", "Mn", "Me", "Cc", "Zs"} and not char.isspace() and char not in _INVISIBLE_LETTERS
    )
    return kept.casefold().translate(_RESERVED_TERM_LOOKALIKES)


@observation_boundary(
    tier=3,
    source="the untrusted composer tool-call delta's options mapping (Tier-3) whose "
    "interpretation_requirements entry is an untyped list of untyped rows authored by the planner",
    source_param="options",
    suppresses=("R1", "R5"),
    invariant="returns an admission error string for every row shape it does not accept and None "
    "only for a fully accepted list; never raises, so a malformed delta becomes a recoverable "
    "tool rejection rather than a terminal failure in the candidate_finalizer seam",
)
def _resolver_owned_interpretation_requirement_error(
    options: Mapping[str, Any],
    *,
    tool_name: str,
    component_id: str | None = None,
    source: bool = False,
) -> str | None:
    """Validate the complete authoring shape for ``interpretation_requirements``.

    Composer input may supply only the compact unresolved shell
    ``{kind, user_term, draft}`` with optional ``display_title``. Identity, status, event linkage, accepted
    values, and artifact hashes are all resolver-owned even when the supplied
    value is null. Presence is therefore the authority violation; inspecting
    or reflecting the untrusted value would create a tool-error leak channel.

    This check is PLUGIN-AGNOSTIC and must guard every write path to a spec's
    ``options`` — both LLM-node options (``vague_term`` / ``llm_prompt_template``
    / ``llm_model_choice`` requirements) and SOURCE options
    (``invented_source`` requirements). The read side that decides whether an
    LLM-authored ("invented") source still needs human review
    (``interpretation_state._pending_source_sites``) trusts a self-reported
    ``status == "resolved"`` + ``accepted_artifact_hash`` match without
    consulting the events DB, so this write-boundary guard is the only real
    defence against a forged "resolved" requirement. Apply it to the
    LLM-SUPPLIED delta (full options on a create, the ``patch`` on a merge) so a
    legitimately-resolved requirement already in stored state is not re-flagged.
    """
    if INTERPRETATION_REQUIREMENTS_KEY not in options:
        return None
    requirements_value = options[INTERPRETATION_REQUIREMENTS_KEY]
    malformed_error = (
        f"{tool_name} options.{INTERPRETATION_REQUIREMENTS_KEY} must be a list of "
        "review entry objects, each carrying non-empty string fields "
        f"{_AUTHOR_OWNED_INTERPRETATION_REQUIREMENT_FIELDS_TEXT}. Omit the field entirely "
        "when no review is being staged. "
        f"{_INTERPRETATION_REVIEW_FOLLOWUP}"
    )
    if type(requirements_value) is not list:
        return malformed_error

    seen_kind_terms: set[tuple[str, str]] = set()
    seen_normalized_user_terms: set[str] = set()
    seen_projected_ids: set[str] = set()
    owner_error: str | None = None
    collision_error = (
        f"{tool_name} options.{INTERPRETATION_REQUIREMENTS_KEY} contains duplicate or "
        "colliding interpretation requirement identities. Each authored row must "
        "have a unique normalized kind/user_term and server-projected ID; remove "
        "duplicate or colliding rows and retry."
    )
    registration_error: str | None = None
    for index, requirement in enumerate(requirements_value):
        if not isinstance(requirement, Mapping):
            return malformed_error
        status = requirement["status"] if "status" in requirement else None
        if type(status) is str and status == "resolved":
            # Preserve the established repair text for the common resolved-row
            # exploit without reflecting arbitrary untrusted status values.
            return (
                f"{tool_name} options.{INTERPRETATION_REQUIREMENTS_KEY}[{index}] includes "
                "resolver-owned status 'resolved'. Composer tool input may stage pending "
                f"review requirements only. Omit resolver-owned fields and retry {tool_name} "
                f"with exactly {_AUTHOR_OWNED_INTERPRETATION_REQUIREMENT_FIELDS_TEXT}. "
                f"{_INTERPRETATION_REVIEW_FOLLOWUP}"
            )
        resolver_owned_fields = sorted(field for field in _RESOLVER_OWNED_INTERPRETATION_REQUIREMENT_FIELDS if field in requirement)
        if resolver_owned_fields:
            field_names = ", ".join(resolver_owned_fields)
            return (
                f"{tool_name} options.{INTERPRETATION_REQUIREMENTS_KEY}[{index}] includes "
                f"resolver-owned field(s): {field_names}. Composer tool input may supply "
                f"only {_AUTHOR_OWNED_INTERPRETATION_REQUIREMENT_FIELDS_TEXT}. Omit resolver-owned "
                f"fields and retry {tool_name}. {_INTERPRETATION_REVIEW_FOLLOWUP}"
            )
        if set(requirement) - {"display_title"} != _AUTHOR_OWNED_INTERPRETATION_REQUIREMENT_FIELDS:
            return malformed_error
        if "display_title" in requirement:
            display_title = requirement["display_title"]
            if type(display_title) is not str or not display_title.strip() or len(display_title) > DISPLAY_TITLE_MAX_LENGTH:
                return malformed_error
        kind = requirement["kind"]
        user_term = requirement["user_term"]
        draft = requirement["draft"]
        if (
            type(kind) is not str
            or not kind.strip()
            or type(user_term) is not str
            or not user_term.strip()
            or type(draft) is not str
            or not draft.strip()
        ):
            return malformed_error
        try:
            parsed_kind = InterpretationKind(kind)
        except ValueError:
            return malformed_error
        if source and parsed_kind not in (*_SOURCE_INTERPRETATION_KINDS, InterpretationKind.PIPELINE_DECISION) and owner_error is None:
            owner_error = _source_review_owner_error(tool_name, index, parsed_kind)
        if parsed_kind is InterpretationKind.VAGUE_TERM:
            try:
                _validate_accepted_value_content(draft)
            except ValueError as exc:
                return (
                    f"{tool_name} refused the term definition in {INTERPRETATION_REQUIREMENTS_KEY}[{index}].draft. "
                    f"It cannot be approved because {exc}. Send a plain-text definition and keep template expressions in the prompt."
                )
        if parsed_kind in (InterpretationKind.PIPELINE_DECISION, InterpretationKind.INVENTED_SOURCE) and "\x00" in draft:
            return f"Remove NUL (U+0000) from {INTERPRETATION_REQUIREMENTS_KEY}[{index}].draft and retry {tool_name}."
        if parsed_kind is InterpretationKind.PIPELINE_DECISION:
            current_registration_error = composer_pipeline_decision_user_term_error(
                user_term=user_term,
                context=f"{tool_name} options.{INTERPRETATION_REQUIREMENTS_KEY}[{index}]",
            )
            if registration_error is None:
                registration_error = current_registration_error
        normalized_user_term = user_term.strip()
        kind_term = (kind, normalized_user_term)
        if kind_term in seen_kind_terms:
            return collision_error
        seen_kind_terms.add(kind_term)
        if component_id is None and normalized_user_term in seen_normalized_user_terms:
            # Without a component ID the exact projection suffix is unknown,
            # but the projection omits kind, so equal normalized terms always
            # collide for every component.
            return collision_error
        seen_normalized_user_terms.add(normalized_user_term)
        if component_id is not None:
            projected_id = _authored_interpretation_requirement_id(
                component_id=component_id,
                user_term=user_term,
                source=source,
            )
            if projected_id in seen_projected_ids:
                return collision_error
            seen_projected_ids.add(projected_id)
    return registration_error or owner_error


@observation_boundary(
    tier=3,
    source="a component options mapping (Tier-3) whose interpretation_requirements entry is an "
    "untyped list of untyped rows: composer tool-call output, trusted proposal replay, reviewed "
    "settlement, or a sessions.db round-trip",
    source_param="options",
    suppresses=("R1", "R5"),
    invariant="returns the canonical-invariant error string for every row shape it does not accept "
    "and None only for a fully accepted list; never raises",
)
def _canonical_interpretation_requirement_error(
    options: Mapping[str, Any],
    *,
    tool_name: str,
    source: bool = False,
) -> str | None:
    """Enforce the canonical per-component interpretation-review invariant.

    This is stage B of authoring admission. Unlike the raw compact-shell gate,
    it is unconditional: public writes, trusted proposal replay, reviewed
    sources, and internal reconciliation must all pass after canonicalization,
    merging, and automatic review staging.
    """
    if INTERPRETATION_REQUIREMENTS_KEY not in options:
        return None

    error = f"{tool_name}: interpretation_requirements_invalid: canonical interpretation requirements failed invariant validation."
    try:
        requirements = parse_interpretation_requirements(options)
    except (KeyError, TypeError, ValueError):
        return error
    if requirements is None:
        return error

    seen_ids: set[str] = set()
    seen_kind_terms: set[tuple[str, str]] = set()
    owner_error: str | None = None
    for index, requirement in enumerate(requirements):
        requirement_id = requirement["id"]
        kind = InterpretationKind(requirement["kind"])
        kind_term = (kind.value, requirement["user_term"].strip())
        if requirement_id in seen_ids or kind_term in seen_kind_terms:
            return error
        seen_ids.add(requirement_id)
        seen_kind_terms.add(kind_term)
        if source and kind not in (*_SOURCE_INTERPRETATION_KINDS, InterpretationKind.PIPELINE_DECISION) and owner_error is None:
            owner_error = _source_review_owner_error(tool_name, index, kind)

        if requirement["status"] == "pending":
            if type(requirement["draft"]) is not str or not requirement["draft"].strip():
                return error
            if (
                requirement["event_id"] is not None
                or requirement["accepted_value"] is not None
                or requirement["accepted_artifact_hash"] is not None
                or requirement["resolved_prompt_template_hash"] is not None
            ):
                return error
            continue

        if type(requirement["event_id"]) is not str or not requirement["event_id"].strip():
            return error
        if type(requirement["accepted_value"]) is not str:
            return error
        if not resolved_review_evidence_is_coherent(requirement, kind):
            return error

    return owner_error


def _composition_canonical_interpretation_requirement_error(
    state: CompositionState,
    *,
    tool_name: str,
) -> str | None:
    """Apply canonical invariant B to every review-bearing component."""
    for source in state.sources.values():
        error = _canonical_interpretation_requirement_error(
            source.options,
            tool_name=tool_name,
            source=True,
        )
        if error is not None:
            return error
    for node in state.nodes:
        error = _canonical_interpretation_requirement_error(
            node.options,
            tool_name=tool_name,
        )
        if error is not None:
            return error
    for output in state.outputs:
        if INTERPRETATION_REQUIREMENTS_KEY in output.options:
            return f"{tool_name}: interpretation_requirements_invalid: canonical interpretation requirements failed invariant validation."
    return None


@observation_boundary(
    tier=3,
    source="the STORED component's options mapping (Tier-3) re-read from sessions.db storage or a "
    "YAML import, consulted only to recover the id a prior pending row already carries for the same "
    "(kind, user_term)",
    source_param="existing_options",
    suppresses=("R1", "R5"),
    invariant="every row of existing_options that is not an exact-str kind/user_term/id triple is "
    "skipped, and an ambiguous (kind, user_term) yields no id at all — a stored row this boundary "
    "cannot read only costs id continuity and never raises. The AssertionErrors below are control-"
    "dependent on the ALREADY-ADMITTED options argument, not on existing_options",
)
def _canonicalize_authored_interpretation_requirements(
    options: Mapping[str, Any],
    *,
    component_id: str,
    source: bool = False,
    existing_options: Mapping[str, Any] | None = None,
) -> Mapping[str, Any]:
    """Fill resolver-owned pending identity after authoring admission.

    Callers must run :func:`_resolver_owned_interpretation_requirement_error`
    against the untrusted delta first. This function is the trusted transition
    from the compact authoring shell to the canonical persisted pending shape;
    the resolver's later resolved output never passes back through authoring
    admission.
    """
    if INTERPRETATION_REQUIREMENTS_KEY not in options:
        return options
    requirements = options[INTERPRETATION_REQUIREMENTS_KEY]
    if type(requirements) is not list:
        raise AssertionError("interpretation requirements must be admitted before canonicalization")
    existing_ids: dict[tuple[str, str], str] = {}
    ambiguous_existing_keys: set[tuple[str, str]] = set()
    existing_requirements = (
        existing_options[INTERPRETATION_REQUIREMENTS_KEY]
        if existing_options is not None and INTERPRETATION_REQUIREMENTS_KEY in existing_options
        else None
    )
    if isinstance(existing_requirements, (list, tuple)):
        for existing in existing_requirements:
            if not isinstance(existing, Mapping):
                continue
            existing_kind = existing.get("kind")
            existing_user_term = existing.get("user_term")
            existing_id = existing.get("id")
            if type(existing_kind) is not str or not existing_kind.strip():
                continue
            if type(existing_user_term) is not str or not existing_user_term.strip():
                continue
            if type(existing_id) is not str or not existing_id.strip():
                continue
            key = (existing_kind, existing_user_term.strip())
            if key in existing_ids and existing_ids[key] != existing_id:
                ambiguous_existing_keys.add(key)
                continue
            existing_ids[key] = existing_id
    for key in ambiguous_existing_keys:
        del existing_ids[key]

    canonical_requirements: list[InterpretationRequirement] = []
    for requirement in requirements:
        if not isinstance(requirement, Mapping):
            raise AssertionError("interpretation requirement entries must be admitted before canonicalization")
        kind = requirement["kind"]
        user_term = requirement["user_term"]
        if type(kind) is not str or type(user_term) is not str:
            raise AssertionError("interpretation requirement kind/user_term must be admitted before canonicalization")
        persisted_user_term = str(user_term)
        existing_key = (kind, persisted_user_term.strip())
        requirement_id = (
            existing_ids[existing_key]
            if existing_key in existing_ids
            else _authored_interpretation_requirement_id(
                component_id=component_id,
                user_term=persisted_user_term,
                source=source,
            )
        )
        draft = requirement["draft"]
        if type(draft) is not str:
            raise AssertionError("interpretation requirement draft must be admitted before canonicalization")
        display_title = requirement["display_title"] if "display_title" in requirement else None
        if display_title is not None and type(display_title) is not str:
            raise AssertionError("interpretation requirement display_title must be admitted before canonicalization")
        canonical_requirements.append(
            _pending_interpretation_requirement(
                requirement_id=requirement_id,
                kind=InterpretationKind(kind),
                user_term=persisted_user_term,
                draft=draft,
                display_title=display_title,
            )
        )
    canonical_options = dict(options)
    canonical_options[INTERPRETATION_REQUIREMENTS_KEY] = canonical_requirements
    return canonical_options


def _runtime_owned_llm_option_error(
    plugin_name: str | None,
    options: Mapping[str, Any],
    *,
    tool_name: str,
    interpretation_requirements_are_internal: bool = False,
    component_id: str | None = None,
) -> str | None:
    """Reject composer-authored writes to runtime-owned LLM audit fields.

    Two checks: (1) the LLM-only runtime-owned option keys
    (``_RUNTIME_OWNED_LLM_OPTION_KEYS``, e.g. ``approved_prompt_artifact_hash``
    at the top level), gated on ``plugin_name == "llm"``; and (2) the
    plugin-agnostic resolver-owned interpretation-requirement check, which also
    guards source write paths via
    :func:`_resolver_owned_interpretation_requirement_error`.
    """
    if not interpretation_requirements_are_internal:
        interpretation_error = _resolver_owned_interpretation_requirement_error(
            options,
            tool_name=tool_name,
            component_id=component_id,
        )
        if interpretation_error is not None:
            return interpretation_error
    if plugin_name != "llm":
        return None
    supplied = sorted(key for key in _RUNTIME_OWNED_LLM_OPTION_KEYS if key in options)
    if supplied:
        field_names = ", ".join(supplied)
        return (
            f"{tool_name} options include runtime-owned LLM option(s): {field_names}. "
            f"Omit {field_names} and retry {tool_name} with only the author-owned option change; "
            "ELSPETH re-derives these audit-link fields during review reconciliation or execution."
        )

    return None


def _secret_ref_placement_error(
    plugin_type: PluginKind,
    plugin_name: str,
    options: dict[str, Any],
) -> str | None:
    """Return a policy error for secret_ref markers in non-credential fields.

    A marker inside an option whose value is written to output is refused
    whatever its own key, with that option's declared reason.
    """
    secret_ref_placement_violations = collect_disallowed_secret_ref_markers(
        options,
        additional_allowed_fields=allowed_secret_ref_fields(plugin_type, plugin_name),
        emitted_option_values=emitted_option_values_for_secret_placement(plugin_type, plugin_name, options),
    )
    if not secret_ref_placement_violations:
        return None

    parts: list[str] = []
    key_violations = [v for v in secret_ref_placement_violations if v.emitted_reason is None]
    if key_violations:
        violation_text = ", ".join(f"{v.field_path} -> {v.secret_name}" for v in key_violations)
        allowed_text = allowed_secret_ref_fields_text(plugin_type, plugin_name)
        parts.append(
            f"Invalid secret_ref placement for {plugin_type} '{plugin_name}': {violation_text}; "
            "only credential-bearing fields may carry secret_ref markers. "
            f"Allowed credential-bearing fields: {allowed_text}."
        )
    parts.extend(
        f"Invalid secret_ref placement for {plugin_type} '{plugin_name}': {v.field_path} -> {v.secret_name} "
        f"is inside an option whose value is written to output ({v.emitted_reason}); a secret reference "
        "cannot be placed in such an option. Use a literal non-secret value there."
        for v in secret_ref_placement_violations
        if v.emitted_reason is not None
    )
    return " ".join(parts)


_WEB_ONLY_SOURCE_KEYS = frozenset({"blob_ref", SOURCE_AUTHORING_KEY})


def _source_options_for_prevalidation(options: Mapping[str, Any]) -> dict[str, Any]:
    """Strip source blob-binding metadata before plugin config validation."""
    filtered = strip_authoring_options(options)
    for key in _WEB_ONLY_SOURCE_KEYS:
        if key in filtered:
            del filtered[key]
    blob_ref = options["blob_ref"] if "blob_ref" in options else None
    mode = options["mode"] if "mode" in options else None
    if blob_ref is not None and mode == "bind_source" and "mode" in filtered:
        del filtered["mode"]
    return filtered


def _sink_required_option_keys(plugin_name: str) -> frozenset[str]:
    """Return the option keys this sink's own config model marks required.

    Read from ``model_json_schema()`` — the accessor ``PluginConfigProtocol``
    actually declares — rather than from ``model_fields``, which the protocol
    does not promise. It returns keys in the option namespace:
    ``TextSinkConfig``/``DocumentSinkConfig`` name the
    attribute ``schema_config`` but the option key is ``schema``, and the JSON
    Schema carries the latter.
    """
    config_model = get_sink_config_model(plugin_name)
    if config_model is None:
        return frozenset()
    json_schema = config_model.model_json_schema()
    required = json_schema["required"] if "required" in json_schema else ()
    return frozenset(key for key in required if type(key) is str)


def _missing_output_options_repair_error(
    *,
    sink_name: str,
    plugin_name: str,
    on_write_failure: str,
    validation_error: str | None,
) -> str:
    """State the facts of an omitted-options refusal without authoring options.

    The caller prefixes the output name and classifies the validation error.
    The message names the keys the sink's own config model requires (true on
    every path) and the rejection this call actually received. It names no
    path-dependent key itself: the explicit file-write policy keys are required
    only where the caller enforces them, and that rejection says so when it is
    the one received. It builds no output object, path or schema value, and
    names no tool: the refusal reaches receivers whose offer may not include one.
    """
    required_keys = _sink_required_option_keys(plugin_name)
    required = f" Sink '{plugin_name}' requires option keys: {', '.join(sorted(required_keys))}." if required_keys else ""
    detail = f" Empty options were rejected: {validation_error}" if validation_error is not None else ""
    return f"Missing options.{required}{detail}"


def validate_composer_file_sink_collision_policy(
    plugin_name: str,
    options: Mapping[str, Any],
    *,
    require_explicit: bool,
) -> str | None:
    """Require generated runnable file sinks to choose collision behavior."""
    if not require_explicit or plugin_name not in FILE_SINK_PLUGINS:
        return None

    if "collision_policy" not in options:
        return (
            f"File sink '{plugin_name}' must set collision_policy explicitly. "
            "Use 'fail_if_exists' to refuse a taken output path, "
            "'auto_increment' to choose a free sibling path, or "
            "'append_or_create' with mode='append'."
        )

    # mode is a safety-critical operator decision (truncate vs. append) — same
    # rationale as the collision_policy presence check above.  Mirroring
    # ``csv_sink.py:57`` / ``json_sink.py:63``'s ``Field(default="write")``
    # via ``options.get("mode", "write")`` here would silently paper over
    # every upstream null source — LLM omission, operator omission,
    # merge-patch strip, incomplete fixture — none of which is a correct
    # state for a runnable file sink at this validator's call sites.  The
    # operator-supplied options must name ``mode`` explicitly so the
    # write-vs-append branch selection below is authoritative rather than
    # inferred.  Closes I3 review finding (2026-05-24).
    if "mode" not in options:
        return (
            f"File sink '{plugin_name}' must set mode explicitly. "
            "Use 'write' to create or replace the file, or 'append' to "
            "add rows to an existing file."
        )

    mode = options["mode"]
    policy = options["collision_policy"]
    if mode == "append":
        if policy not in APPEND_OUTPUT_COLLISION_POLICIES:
            return f"File sink '{plugin_name}' with mode='append' must use collision_policy='append_or_create'."
    else:
        if policy not in WRITE_OUTPUT_COLLISION_POLICIES:
            return (
                f"File sink '{plugin_name}' with mode='write' must use "
                "collision_policy='fail_if_exists' or collision_policy='auto_increment'."
            )

    return None


def _prevalidate_source(
    plugin_name: str,
    options: Mapping[str, Any],
    on_validation_failure: str = _DEFAULT_SOURCE_VALIDATION_FAILURE,
) -> str | None:
    """Pre-validate source options, injecting on_validation_failure and filtering web-only keys."""
    filtered = _source_options_for_prevalidation(options)
    return _prevalidate_plugin_options(
        "source",
        plugin_name,
        filtered,
        injected_fields={"on_validation_failure": on_validation_failure},
    )


def _prevalidate_source_for_context(
    context: ToolContext,
    plugin_name: str,
    options: Mapping[str, Any],
    on_validation_failure: str = _DEFAULT_SOURCE_VALIDATION_FAILURE,
    *,
    source_name: str = "source",
) -> tuple[str, str] | None:
    """Validate one candidate source through the shared profile adapter.

    Profile lowering is an in-memory validation projection only.  The caller
    persists its original authored ``options``; this helper validates the
    corresponding executable provider binding without returning or exposing
    that private projection. Rejections carry ``(message, error_code)`` so
    policy failures keep their diagnosis through feedback and audit redaction.
    """
    if "on_validation_failure" in options and options["on_validation_failure"] != on_validation_failure:
        return (
            f"Invalid options for source '{plugin_name}': options.on_validation_failure conflicts with "
            "the source routing field on_validation_failure",
            "plugin_options_invalid",
        )
    profile_options = {
        **deep_thaw(options),
        "on_validation_failure": on_validation_failure,
    }
    candidate = CompositionState(
        sources={
            source_name: SourceSpec(
                plugin=plugin_name,
                on_success="discard",
                options=profile_options,
                on_validation_failure=on_validation_failure,
            )
        },
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )
    try:
        profile_validation = context.catalog.validate_composition_state(candidate)
    except ValueError as exc:
        return f"Invalid options for source '{plugin_name}': {exc}", "plugin_options_invalid"
    blocking = tuple(
        finding for finding in profile_validation.policy_findings if finding.stage in {"plugin_enablement", "operator_profile_options"}
    )
    if blocking:
        finding = blocking[0]
        return f"Invalid options for source '{plugin_name}': {finding.error_code} — {finding.message}", finding.error_code
    executable_source = profile_validation.executable_state.sources[source_name]
    if type(executable_source.on_validation_failure) is not str or executable_source.on_validation_failure != on_validation_failure:
        return f"Invalid options for source '{plugin_name}': profile lowering changed on_validation_failure", "plugin_options_invalid"
    executable_options = deep_thaw(executable_source.options)
    if "on_validation_failure" in executable_options:
        executable_on_validation_failure = executable_options.pop("on_validation_failure")
        if type(executable_on_validation_failure) is not str or executable_on_validation_failure != on_validation_failure:
            return f"Invalid options for source '{plugin_name}': profile lowering changed on_validation_failure", "plugin_options_invalid"
    error = _prevalidate_source(plugin_name, executable_options, on_validation_failure)
    return (error, "plugin_options_invalid") if error is not None else None


def _prevalidate_transform(plugin_name: str, options: Mapping[str, Any]) -> str | None:
    """Pre-validate transform options."""
    return _prevalidate_plugin_options("transform", plugin_name, strip_authoring_options(options))


def _prevalidate_transform_for_context(
    context: ToolContext,
    plugin_name: str,
    options: Mapping[str, Any],
) -> tuple[str, str] | None:
    """Validate one transform, returning ``(message, error_code)`` on rejection.

    The projection contains only the subject being checked. Synthetic source
    or sink plugins would add unrelated enablement failures and prevent profile
    lowering even when this transform is available. Whole-graph validation is
    the caller's responsibility, not this option prevalidation helper's.
    """
    candidate = CompositionState(
        source=None,
        nodes=(
            NodeSpec(
                id="profile_prevalidation",
                node_type="transform",
                plugin=plugin_name,
                input="profile_prevalidation_in",
                on_success="profile_prevalidation_out",
                on_error="discard",
                options=options,
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )
    try:
        profile_validation = context.catalog.validate_composition_state(candidate)
    except ValueError as exc:
        # The profile adapter dispatches provider-specific config models
        # (llm get_config_model) BEFORE the guarded prevalidation core — a
        # Tier-3-authored unknown provider raised straight through the
        # candidate boundary (pack pressure-suite run 2 grader escape;
        # planner path degraded it to the unrepairable
        # CANDIDATE_CONSTRUCTION_ERROR, non-planner tool paths 500'd).
        # Mirror the core's own idiom: surface it as an options message.
        return f"Invalid options for transform '{plugin_name}': {exc}", "plugin_options_invalid"
    blocking = tuple(
        finding for finding in profile_validation.policy_findings if finding.stage in {"plugin_enablement", "operator_profile_options"}
    )
    if blocking:
        # Carry the finding's own explanation — the bare error_code alone
        # (e.g. "profile_unavailable") tells neither the model nor the user
        # what is actually switched off.
        finding = blocking[0]
        return f"Invalid options for transform '{plugin_name}': {finding.error_code} — {finding.message}", finding.error_code
    alias = options["profile"] if "profile" in options else plugin_name
    if type(alias) is not str:
        return f"Invalid options for transform '{plugin_name}': profile must be a string", "plugin_options_invalid"
    error = _prevalidate_transform(plugin_name, profile_validation.executable_state.nodes[0].options)
    return (error, "plugin_options_invalid") if error is not None else None


def _prevalidate_sink(plugin_name: str, options: dict[str, Any]) -> str | None:
    """Pre-validate sink options."""
    return _prevalidate_plugin_options("sink", plugin_name, options)


# Type aliases shared by ``_dispatch`` and ``generation`` (and any plane that
# needs to talk about runtime-preflight callables or generic tool handlers).

RuntimePreflight = Callable[[CompositionState], ValidationResult]


@dataclass(frozen=True, slots=True)
class ReviewedSourceAuthority:
    """Session-bound private authority for reusing already-reviewed sources.

    This object is deliberately not a serialisable planner or event payload.
    The owned-state commit path constructs it, and the candidate boundary
    accepts it only for the same session and an exact reviewed source record.
    """

    session_id: str
    reviewed_anchor_hash: str
    reviewed_sources: Mapping[str, ReviewedSourceRecord]
    verified_blob_paths: Mapping[str, str]

    def __post_init__(self) -> None:
        if type(self.session_id) is not str or not self.session_id:
            raise TypeError("ReviewedSourceAuthority.session_id must be a non-empty exact str")
        if type(self.reviewed_anchor_hash) is not str or not re.fullmatch(r"[0-9a-f]{64}", self.reviewed_anchor_hash):
            raise TypeError("ReviewedSourceAuthority.reviewed_anchor_hash must be a SHA-256 hash")
        if type(self.reviewed_sources) not in (dict, MappingProxyType):
            raise TypeError("ReviewedSourceAuthority.reviewed_sources must be a mapping")
        if any(type(stable_id) is not str or not stable_id for stable_id in self.reviewed_sources):
            raise TypeError("ReviewedSourceAuthority.reviewed_sources keys must be non-empty exact strings")
        if any(type(source) not in (dict, MappingProxyType) for source in self.reviewed_sources.values()):
            raise TypeError("ReviewedSourceAuthority.reviewed_sources values must be mappings")
        if type(self.verified_blob_paths) not in (dict, MappingProxyType):
            raise TypeError("ReviewedSourceAuthority.verified_blob_paths must be a mapping")
        if any(
            type(locator) is not str or not locator.startswith("blob:") or type(storage_path) is not str or not storage_path
            for locator, storage_path in self.verified_blob_paths.items()
        ):
            raise TypeError("ReviewedSourceAuthority.verified_blob_paths is malformed")
        freeze_fields(self, "reviewed_sources", "verified_blob_paths")


@dataclass(frozen=True, slots=True)
class ToolContext:
    """Immutable per-call context threaded through every ``execute_tool``
    dispatch.

    Collapsing the previously-divergent kwarg surfaces of the six sync tool
    registries (and the three hardcoded ``if tool_name == ...`` branches for
    ``preview_pipeline`` / ``diff_pipeline`` / ``set_pipeline``) into a
    single frozen dataclass means every handler takes the same shape:
    ``(arguments, state, context) -> ToolResult``. The previous per-registry
    kwarg gymnastics is reduced to "the handler reads what it needs off
    ``context``".

    Fields:
        catalog: The catalog service the tool consults for plugin metadata.
        data_dir: Base data directory enforced for S2 path allowlist checks
            on source/sink options. ``None`` when the caller is not a web
            request (legacy direct tests).
        require_data_dir_for_paths: Fail closed when a source-local path
            option appears without ``data_dir``. Enabled for audited web/LLM
            dispatches.
        require_explicit_file_sink_policy: Require an explicit mode and
            collision policy even when dispatch has no Web data directory.
        session_engine: SQLAlchemy engine for the session database. Required
            for blob tools to perform synchronous lookups; ``None`` for
            non-session callers.
        session_id: Current session ID. Required for blob tools.
        secret_service: ``WebSecretResolver`` (L0 protocol from
            ``elspeth.contracts.secrets``) — the auth-scoped resolver
            surface composer tools consult.  Production wiring passes
            ``ScopedSecretResolver`` (``elspeth.web.secrets.service``),
            which binds the deployment's ``auth_provider_type`` so the
            composer plane never has to know about it.  Required for
            secret tools (``list_secret_refs`` / ``validate_secret_ref``
            / ``wire_secret_ref``); ``None`` for non-secret-aware callers.
        secret_wiring_policy: Server-authored secret→destination allowlist
            (elspeth-f3c1aafd25). ``wire_secret_ref`` denies every wiring
            not covered by an exact rule; ``None`` is the deny-by-default
            posture, never an allow.
        user_id: Current user ID. Required for secret tools.
        baseline: Baseline state for ``diff_pipeline`` comparisons.
        baseline_kind: Optional surface label for that comparison state.
        current_validation: Pre-computed validation of the live state, used
            by ``diff_pipeline`` so its delta is computed against the same
            ValidationSummary the caller is already holding.
        runtime_preflight: Optional callback for runtime-equivalent
            preflight, applied only to ``preview_pipeline``. Pre-computed in
            the async compose loop and injected here as a cheap synchronous
            callback so ``execute_tool`` stays synchronous.
        structural_preflight: Optional callback for the interpretation-
            tolerant (authoring-masked) preflight, applied only to
            ``preview_pipeline`` and only wired by callers whose strict
            Stage-2 result is handoff-shaped (invalid with the
            ``interpretation_review_pending`` blocker). Same precompute-
            then-close-over shape as ``runtime_preflight``. The handler
            surfaces it as the additive ``data["structural_preview"]``
            block (elspeth-229e9e8195); it never participates in
            ``is_valid``.
        max_blob_storage_per_session_bytes: Configured per-session blob
            storage quota for assistant-created session artifacts. Defaults
            to ``None`` (no override) so the blob plane can fall back to its
            historical BlobServiceImpl-compatible value for direct tests
            and non-web callers.
        user_message_id: Provenance pointer for blob writes that record
            ``created_from_message_id``. Only handlers that actually persist
            a new blob row read it.
        user_message_content: Triggering user chat-message content. Blob
            writers use this to distinguish byte-identical user-authored
            content from composer-authored content.
        composer_model_identifier: Requested composer model identifier for
            LLM-authored blob provenance.
        composer_model_version: Provider-returned model/version string when
            available, falling back to the requested model.
        composer_provider: Composer LLM provider name.
        composer_skill_hash: SHA-256 hash of the composer skill markdown used
            for the request.
        tool_arguments_hash: Canonical audited hash of the tool-call
            arguments that produced an LLM-authored blob.
        reviewed_source_authority: Private session-bound reviewed source
            authority. Generic/manual callers leave this unset and therefore
            remain subject to the normal fail-closed custody checks.
        effect_origin: The exact Composer call or accepting proposal allowed
            to make a new durable effect. Read-only tools and previews may
            omit it.
        _interpretation_requirements_are_internal: Private server-owned
            allowance for revalidating a proposal that already crossed the
            public compact-shell admission boundary. Public tool arguments
            cannot set context fields.
    """

    catalog: PolicyCatalogView
    plugin_snapshot: PluginAvailabilitySnapshot
    data_dir: str | None = None
    mcp_root_authority: McpConfiguredRootAuthority | None = None
    require_data_dir_for_paths: bool = False
    require_explicit_file_sink_policy: bool = field(default=False, kw_only=True)
    session_engine: Engine | None = None
    session_id: str | None = None
    current_state_id: str | None = None
    session_operation_context: SessionOperationContext | None = None
    session_operation_authority: SessionOperationAuthority | None = None
    secret_service: WebSecretResolver | None = None
    secret_wiring_policy: SecretWiringPolicy | None = None
    user_id: str | None = None
    baseline: CompositionState | None = None
    baseline_kind: Literal["request_start", "last_validated"] | None = None
    current_validation: ValidationSummary | None = None
    runtime_preflight: RuntimePreflight | None = None
    structural_preflight: RuntimePreflight | None = None
    max_blob_storage_per_session_bytes: int | None = None
    user_message_id: str | None = None
    user_message_content: str | None = None
    composer_model_identifier: str | None = None
    composer_model_version: str | None = None
    composer_provider: str | None = None
    composer_skill_hash: str | None = None
    tool_arguments_hash: str | None = None
    reviewed_source_authority: ReviewedSourceAuthority | None = None
    effect_origin: ComposerToolCall | ProposalAcceptance | None = None
    _interpretation_requirements_are_internal: bool = False

    def __post_init__(self) -> None:
        require_mcp_root_context(self.mcp_root_authority, data_dir=self.data_dir, session_id=self.session_id)
        if type(self.require_explicit_file_sink_policy) is not bool:
            raise TypeError("require_explicit_file_sink_policy must be a bool")
        if self.mcp_root_authority is not None and (
            self.data_dir is not None
            or self.session_engine is not None
            or self.session_operation_context is not None
            or self.session_operation_authority is not None
            or self.reviewed_source_authority is not None
            or self.effect_origin is not None
        ):
            raise ValueError("MCP root authority cannot carry Web session custody")

    @property
    def explicit_file_sink_policy_required(self) -> bool:
        """A direct caller may tighten admission but cannot relax rooted writes."""
        return self.require_explicit_file_sink_policy or self.data_dir is not None or self.mcp_root_authority is not None

    @property
    def turn_start_state(self) -> CompositionState | None:
        """The draft this user turn started from, for every caller that has a turn."""
        return self.baseline if self.baseline_kind == "request_start" else None

    @property
    def executing_proposal_id(self) -> str | None:
        origin = self.effect_origin
        return str(origin.proposal_id) if type(origin) is ProposalAcceptance else None

    def require_effect_origin(self) -> ComposerToolCall | ProposalAcceptance:
        origin = self.effect_origin
        if type(origin) is ComposerToolCall or type(origin) is ProposalAcceptance:
            return origin
        raise AuditIntegrityError("Composer blob mutation requires an exact effect origin")


ToolHandler = Callable[
    [dict[str, Any], CompositionState, ToolContext],
    ToolResult,
]


def normalize_tool_result_validation(
    result: ToolResult,
    catalog: PolicyCatalogView,
) -> ToolResult:
    """Normalize a result through the request-scoped profile authority once.

    Handlers remain small state-transition functions and may construct their
    provisional envelope with ``CompositionState.validate()``. Candidate
    builders may call this authority before dispatch so they can make an
    honest accept/reject decision. The outward dispatch boundary calls it
    again to verify the result, but reuses validation already produced for
    the same immutable plugin-availability snapshot. A different snapshot
    always revalidates.
    """
    snapshot_hash = catalog.snapshot.snapshot_hash
    if result._validation_snapshot_hash == snapshot_hash:
        return result
    if result._wire_validation is not None:
        # The summary was sized for one snapshot's validation; sending it beside
        # another snapshot's would disagree, and dropping it would exceed the page budget.
        raise FrameworkBugError("A bounded state-inspection page cannot be revalidated under another plugin snapshot")
    rejections = tuple(entry for entry in result.validation.errors if entry.component == "rejected_mutation")
    if rejections and result._state_validation_withheld:
        # Full-replacement rejection: updated_state is the untouched input
        # state whose validate() entries the producer deliberately withheld,
        # so re-validating it here would reattach exactly those stale-state
        # errors (elspeth-e89e6bf47a). The rejection entries are
        # snapshot-independent.
        return replace(
            result,
            validation=ValidationSummary(is_valid=False, errors=rejections),
            _validation_snapshot_hash=snapshot_hash,
        )
    shared = catalog.validate_composition_state(result.updated_state).validation
    if rejections:
        shared = replace(
            shared,
            is_valid=False,
            errors=(*rejections, *shared.errors),
        )
    return replace(result, validation=shared, _validation_snapshot_hash=snapshot_hash)


class _SetPipelineNodePayload(TypedDict):
    """The node projection includes nullable keys that the state writer omits."""

    id: str
    node_type: NodeType
    plugin: str | None
    input: str
    on_success: str | None
    on_error: str | None
    options: CompositionJsonObject
    condition: str | None
    routes: dict[str, str] | None
    fork_to: list[str] | None
    branches: list[str] | dict[str, str] | None
    policy: str | None
    merge: str | None
    trigger: CompositionJsonObject | None
    output_mode: str | None
    expected_output_count: int | None
    timeout_seconds: int | float | None
    description: str | None
    scope_name: str | None
    scope_opener: str | None
    scope_policy: str | None


def _serialize_authoring_options(options: Mapping[str, Any]) -> CompositionJsonObject:
    """Strip all resolver-owned review fields from public authoring shells.

    On a step with ``prompt_template_parts`` the prompt-review row is left out
    altogether. Its ``draft`` is written when the review is staged and never
    refreshed, so after a term is amended it holds superseded wording, which
    the model then sent back as the step's prompt. The server derives that
    step's prompt text from the parts and re-stages the review itself, so the
    row gives the model nothing to act on. A step without parts keeps the row.
    Stored state is never built from this projection.
    """
    serialized = serialize_authoring_review_options(options)
    if INTERPRETATION_REQUIREMENTS_KEY in serialized:
        requirements = parse_interpretation_requirements(options)
        if requirements is None:
            raise TypeError("Authoring interpretation requirements must be an array")
        server_derives_prompt = "prompt_template_parts" in serialized and serialized["prompt_template_parts"] is not None
        shells: list[AuthoredReviewRow] = []
        for requirement in requirements:
            if server_derives_prompt and requirement["kind"] == InterpretationKind.LLM_PROMPT_TEMPLATE.value:
                continue
            shell: AuthoredReviewRow = {
                "kind": requirement["kind"],
                "user_term": requirement["user_term"],
                "draft": requirement["draft"],
            }
            if "display_title" in requirement:
                shell["display_title"] = requirement["display_title"]
            shells.append(shell)
        serialized[INTERPRETATION_REQUIREMENTS_KEY] = shells
    return project_composition_json_object(serialized, "authoring options")


def _serialize_set_pipeline_node(node: NodeSpec) -> _SetPipelineNodePayload:
    """The node payload with authoring-only options, the shape the census attributes to this name.

    No ``cast``: ``_serialize_node`` is annotated with this very TypedDict, so
    the attribution is derived from what mypy holds the producer to rather than
    asserted over it (red-team RED5-2).
    """
    payload = _serialize_node(node)
    payload["options"] = _serialize_authoring_options(node.options)
    return payload


_ROW_UNION_INTRINSIC_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {
        "row_union_config_invalid",
        "row_union_branches_invalid",
        "row_union_branch_invalid",
        "row_union_input_mismatch",
        "row_union_on_success_invalid",
        "row_union_timeout_invalid",
    }
)

_MUTATION_BLOCKING_INVARIANT_CODES: Final[frozenset[str]] = _ROW_UNION_INTRINSIC_ERROR_CODES | {
    "row_union_on_success_must_be_connection",
    # Coalesce options have no runtime contract and are dropped by YAML
    # lowering; rejecting the mutation prevents misleading state from ever
    # persisting through either upsert_node or set_pipeline.
    "coalesce_config_invalid",
    # Same for gate options outside the web-only authoring metadata set:
    # GateSettings has no options field, so upsert_node, set_pipeline and
    # patch_node_options must refuse them rather than persist inert config.
    "gate_config_invalid",
    "node_timeout_unsupported",
    # A plugin on a gate or coalesce must never persist: upsert_node's
    # post-call hint lookup would resolve the authored token against the
    # transform catalog, and downstream readers of ``plugin or node_type``
    # would classify the node by it (state.structural_node_plugin_error).
    "structural_node_plugin_forbidden",
}


def _post_mutation_invariant_error(
    proposed_state: CompositionState,
) -> tuple[str, str] | None:
    """Return an invariant a mutation must not persist.

    Composer permits incomplete topology during incremental authoring, so a
    mutation cannot require the entire pipeline to validate. This shared
    preflight selects only intrinsic node-shape and namespace invariants whose
    persistence would make later generic mutation tools violate their own
    contracts. Callers return the original state on failure, giving the tools
    one rollback discipline without weakening ordinary validation telemetry.
    """
    for entry in proposed_state.validate().errors:
        if entry.error_code in _MUTATION_BLOCKING_INVARIANT_CODES:
            assert entry.error_code is not None
            return entry.message, entry.error_code
    return None


def _row_union_node_contract_error(
    node: NodeSpec,
    *,
    output_names: frozenset[str] = frozenset(),
) -> tuple[str, str] | None:
    """Return the first intrinsic row-union authoring failure.

    Reuse ``CompositionState.validate`` as the contract authority rather than
    maintaining a second structural validator in the tool layer. Topology
    findings (unreachable branches and a not-yet-consumed output connection)
    remain incremental-authoring telemetry. A configured sink target is
    rejected here because row_union v1 may release only to processing.
    """
    if node.node_type != "row_union":
        return None
    if node.on_success in output_names:
        return (
            (
                f"row_union '{node.id}' on_success '{node.on_success}' names a sink. "
                "A released group must continue on a processing connection."
            ),
            "row_union_on_success_must_be_connection",
        )
    probe = CompositionState(
        source=None,
        nodes=(node,),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )
    for entry in probe.validate().errors:
        if entry.component == f"node:{node.id}" and entry.error_code in _ROW_UNION_INTRINSIC_ERROR_CODES:
            assert entry.error_code is not None
            return entry.message, entry.error_code
    return None


def _serialize_set_pipeline_source(
    source: SourceSpec,
    *,
    allow_blob_binding: bool,
) -> tuple[_SetPipelineSourcePayload | None, str | None]:
    options = _serialize_authoring_options(source.options)
    blob_ref = source.options["blob_ref"] if "blob_ref" in source.options else None
    if blob_ref is not None:
        if not allow_blob_binding:
            return None, "named or multiple blob-backed sources cannot round-trip through set_pipeline v1"
        if type(blob_ref) is not str or not blob_ref.strip() or is_widened_blob_ref(blob_ref):
            return None, "the default source has a non-scalar blob identity that set_pipeline v1 cannot bind safely"
        for key in ("path", "blob_ref", "mode", SOURCE_AUTHORING_KEY):
            if key in options:
                del options[key]
        return (
            {
                "plugin": source.plugin,
                "on_success": source.on_success,
                "blob_id": blob_ref,
                "options": options,
                "on_validation_failure": source.on_validation_failure,
                "description": source.description,
            },
            None,
        )
    path_value = source.options["path"] if "path" in source.options else None
    if (
        "blob_ref" in source.options
        or SOURCE_AUTHORING_KEY in source.options
        or ("mode" in source.options and source.options["mode"] == "bind_source")
        or (type(path_value) is str and "/blobs/" in path_value)
    ):
        return None, "the blob-backed source is missing a scalar blob identity that set_pipeline v1 can bind safely"
    return (
        {
            "plugin": source.plugin,
            "on_success": source.on_success,
            "options": options,
            "on_validation_failure": source.on_validation_failure,
            "description": source.description,
        },
        None,
    )


def _serialize_set_pipeline_arguments(state: CompositionState) -> tuple[_SetPipelineArgumentsPayload | None, str | None]:
    """Build the exact public authoring payload accepted by set_pipeline."""
    try:
        payload: _SetPipelineArgumentsPayload = {
            "nodes": [_serialize_set_pipeline_node(node) for node in state.nodes],
            "edges": [_serialize_edge(edge) for edge in state.edges],
            "outputs": [
                {
                    **_serialize_output(output),
                    "options": _serialize_authoring_options(output.options),
                }
                for output in state.outputs
            ],
            "metadata": _serialize_composition_metadata(state.metadata),
        }
    except (KeyError, TypeError, ValueError):
        return None, "resolved authoring review state is not safely reconstructible"
    if set(state.sources) == {"source"}:
        try:
            source_payload, error = _serialize_set_pipeline_source(
                state.sources["source"],
                allow_blob_binding=True,
            )
        except (KeyError, TypeError, ValueError):
            return None, "resolved authoring review state is not safely reconstructible"
        if error is not None:
            return None, error
        assert source_payload is not None
        payload["source"] = source_payload
        return payload, None

    serialized_sources: dict[str, _SetPipelineSourcePayload] = {}
    for source_name, source in state.sources.items():
        try:
            source_payload, error = _serialize_set_pipeline_source(
                source,
                allow_blob_binding=False,
            )
        except (KeyError, TypeError, ValueError):
            return None, "resolved authoring review state is not safely reconstructible"
        if error is not None:
            return None, error
        assert source_payload is not None
        serialized_sources[source_name] = source_payload
    payload["sources"] = serialized_sources
    return payload, None


# Ceiling on one applied-component echo, canonically encoded. Sized against
# the provider-payload budget family in ``planner_authoring_aids`` (8 KiB
# expression grammar, 28 KiB discovery digest, 48 KiB plugin contract) rather
# than the blob-reading caps: this is a provider response surface, not a file
# read. The echo replaces a ``get_pipeline_state`` call whose payload is the
# WHOLE state in the wider diagnostic serialization, so the cap bounds a
# pathological single response — it is not a parsimony budget.
_APPLIED_COMPONENT_ECHO_MAX_CANONICAL_BYTES: Final[int] = 16 * 1024
ECHO_OMITTED: Final = "omitted"
_ECHO_OMITTED_HINT: Final = ComposerHint(
    "The applied_component echo is omitted for this graph; get_pipeline_state for the component shows what was stored.",
    requires_tools=frozenset({"get_pipeline_state"}),
)


def _applied_component_echo(
    state: CompositionState,
    affected: tuple[str, ...],
    edge_origins: tuple[str, ...],
) -> AppliedComponentEcho | Literal["omitted"] | None:
    """Project the components a successful mutation applied, post-finalizer.

    Alongside identities of structured prompt reviews, the echo gives the exact ``set_pipeline`` arguments that
    ``get_pipeline_state(component="set_pipeline_arguments")`` already serves
    to this same surface, narrowed to the components named in ``affected``
    plus the edges on their endpoints. After a successful mutation the model
    knows THAT it worked and which errors remain, but not what the server
    stored where it transformed the input — canonicalized routes, merged
    defaults, reconciled sink-mirror edges. Echoing the applied component
    closes that gap without the model spending a ``get_pipeline_state`` turn
    reading the whole document back.

    Component scope is the natural bound: an incremental mutation touches one
    component and the edges on it. Full-replacement mutations do not echo at
    all (see ``_mutation_result``'s ``full_replacement``) — there "the applied
    component" is the entire document, which is the whole-state read this
    exists to avoid.

    Returns ``None`` when nothing resolves (a removal whose subject is gone
    from the new state), and ``ECHO_OMITTED`` when a component resolves but the
    state cannot be represented as exact ``set_pipeline`` arguments or the
    canonical projection exceeds ``_APPLIED_COMPONENT_ECHO_MAX_CANONICAL_BYTES``
    (the caller says so in one hint line). An oversized echo is dropped WHOLE, never
    truncated: half a component reads as a complete one and would author a
    wrong repair.
    """
    if not affected:
        return None
    state_node_ids = {node.id for node in state.nodes}
    state_output_names = {output.name for output in state.outputs}
    source_names: list[str] = []
    node_ids: set[str] = set()
    output_names: set[str] = set()
    for component in affected:
        # Source component ids are a closed spelling ('source' / 'source:<name>'),
        # so they resolve first exactly as _execute_get_pipeline_state resolves
        # its 'source' argument ahead of node and output lookup.
        source_name = source_name_from_component_id(component)
        if source_name is not None:
            if source_name in state.sources and source_name not in source_names:
                source_names.append(source_name)
            continue
        # A drawn edge names a source by its plain key. A step of the same name is shown beside it.
        if component in edge_origins and component in state.sources and component not in source_names:
            source_names.append(component)
        if component in state_node_ids:
            node_ids.add(component)
        elif component in state_output_names:
            output_names.add(component)
    if not (source_names or node_ids or output_names):
        # A removal whose subject is gone: nothing to echo, and no projection is built.
        return None

    payload, round_trip_error = _serialize_set_pipeline_arguments(state)
    if round_trip_error is not None:
        # The public authoring payload is unavailable for this state; the
        # model can still get the diagnostic view (and the exact reason) from
        # get_pipeline_state. An echo is never worth a second projection.
        return ECHO_OMITTED
    assert payload is not None
    # Storage-path redaction runs on the full authoring payload before the echo
    # is narrowed: same bytes redacted, and the echo is then assembled directly
    # in its closed shape (AppliedComponentEcho) with no round-trip through an
    # open dict.
    redacted = redact_source_storage_path(dict(payload))

    echo: AppliedComponentEcho = {}
    if "source" in redacted and SOURCE_COMPONENT_ID in source_names:
        echo["source"] = redacted["source"]
    if "sources" in redacted:
        serialized_sources = redacted["sources"]
        selected = {name: serialized_sources[name] for name in source_names if name in serialized_sources}
        if selected:
            echo["sources"] = selected
    nodes = [node for node in payload["nodes"] if node["id"] in node_ids]
    if nodes:
        echo["nodes"] = nodes
    outputs = [output for output in payload["outputs"] if output["sink_name"] in output_names]
    if outputs:
        echo["outputs"] = outputs
    # Sink-targeting edges name an OUTPUT on one endpoint, so the endpoint set
    # spans all three component kinds. These edges are the mirror the mutation
    # tools reconcile server-side (_reconcile_node_sink_mirror_edges); without
    # them the echo would restate bytes the model already authored and hide the
    # one thing it did not write.
    edge_endpoints = node_ids | output_names | set(source_names)
    edges = [edge for edge in payload["edges"] if edge["from_node"] in edge_endpoints or edge["to_node"] in edge_endpoints]
    if edges:
        echo["edges"] = edges
    # Keep the identity alongside the writable fields. A staged draft may
    # predate a term amendment and must never be offered for write-back.
    reviews = [
        PromptReviewIdentity(node_id=node.id, kind=row["kind"], user_term=row["user_term"])
        for node in state.nodes
        if node.id in node_ids and "prompt_template_parts" in node.options and node.options["prompt_template_parts"] is not None
        for row in parse_interpretation_requirements(node.options) or ()
        if row["kind"] == InterpretationKind.LLM_PROMPT_TEMPLATE.value
    ]
    if reviews:
        echo["prompt_reviews"] = reviews
    if not echo:
        return None

    if len(canonical_json(echo).encode("utf-8")) > _APPLIED_COMPONENT_ECHO_MAX_CANONICAL_BYTES:
        return ECHO_OMITTED
    return echo
