"""Canonical pending-interpretation policy and validation-only capability.

This module owns no engine, connection, transaction, or session-service handle.
The repository supplies locked immutable state and remains the sole DML owner.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, NotRequired, Protocol, TypedDict, cast, final
from uuid import UUID

from elspeth.contracts.blobs_inline import is_widened_blob_ref
from elspeth.contracts.composer_interpretation import (
    INTERPRETATION_HASH_DOMAIN_V2,
    InterpretationChoice,
    InterpretationKind,
    InterpretationSource,
)
from elspeth.contracts.composer_state import CompositionSourcesColumn
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.trust_boundary import observation_boundary, trust_boundary
from elspeth.web.composer.implicit_decisions import merge_implicit_decisions_meta
from elspeth.web.composer.source_demand import (
    build_source_data_contract_draft,
    parse_source_data_contract_accepted_fields,
    sample_header_for_source,
    source_data_contract_artifact_hash,
    stamp_source_options_with_guarantees,
)
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    PENDING_INTERPRETATION_AUTHORING_TEXT,
    PROMPT_TEMPLATE_PARTS_KEY,
    SOURCE_AUTHORING_KEY,
    SOURCE_COMPONENT_ID,
    DecisionValuesMissingError,
    InterpretationRequirement,
    approved_prompt_artifact_hash_from_options,
    current_source_data_contract_demand,
    llm_prompt_review_refusal,
    model_choice_artifact_hash,
    multi_query_prompt_surface_from_options,
    parse_interpretation_requirements,
    pipeline_decision_artifact_hash,
    pipeline_decision_facts,
    prompt_review_anchor_hash_from_options,
    prompt_review_draft_from_options,
    prompt_structure_hash_from_options,
    refuse_unregistered_stored_decision_review,
    source_name_from_component_id,
    validate_pipeline_decision_node_semantics,
    with_unfit_reviews_open,
)
from elspeth.web.sessions.converters import state_from_committed_record, state_from_record
from elspeth.web.sessions.inline_blob_preflight import InlinePreflightState, SessionInlineBlobSnapshot
from elspeth.web.sessions.interpretation_validation import (
    SessionInterpretationValidationInputs,
    validate_composition_state_with_interpretation_inputs,
)
from elspeth.web.sessions.prompt_file_review import (
    PromptReviewSnapshot,
    prompt_file_binding_paths,
    review_follows_opt_out,
)
from elspeth.web.sessions.protocol import (
    CompositionStateData,
    CompositionStateRecord,
    CompositionValidationError,
    InterpretationDecisionValuesMissingError,
    InterpretationDraftMismatchError,
    InterpretationNodeMissingError,
    InterpretationNodePluginMutatedError,
    InterpretationPlaceholderConsumedError,
    InterpretationResolveError,
    PendingInterpretationPolicy,
    ReviewedStateReader,
    SessionCompositionStateCreation,
    SessionPendingInterpretationCommand,
    SessionPendingInterpretationDecision,
    SessionPendingInterpretationSnapshot,
    SessionPendingInterpretationValidationCandidate,
    SessionPendingInterpretationValidationResult,
    SessionPendingInterpretationValidator,
)
from elspeth.web.validation import INTERPRETATION_PLACEHOLDER_RE

if TYPE_CHECKING:
    from elspeth.contracts.blobs import BlobRecord
    from elspeth.web.composer.state import CompositionState, NodeSpec
    from elspeth.web.execution.schemas import ValidationResult
    from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot


class _InterpretationHashDomainV2Payload(TypedDict):
    """Closed hash-domain payload for interpretation review events."""

    session_id: str
    composition_state_id: str | None
    affected_node_id: str
    tool_call_id: str
    user_term: str
    kind: str
    llm_draft: str
    accepted_value: str
    actor: str
    # None for a surface no LLM raised (state revert, YAML import, E2E seed).
    model_identifier: str | None
    model_version: str | None
    provider: str | None
    composer_skill_hash: str | None


class _ReviewRequirementIdentity(TypedDict):
    """The part of a pending review row that says what the review is about."""

    id: str
    kind: str
    user_term: str
    draft: str


class _ReviewedContentIdentity(TypedDict):
    """What one interpretation event reviews; ``stable_hash`` of it is the identity. The kind decides the last four keys."""

    version: Literal[1]
    kind: str
    affected_node_id: str
    user_term: str
    requirement: NotRequired[_ReviewRequirementIdentity]
    artifact_hash: NotRequired[str]
    prompt_structure_hash: NotRequired[str]
    legacy_prompt_hash: NotRequired[str]


def _interpretation_hash_domain_v2(
    *,
    session_id: str,
    composition_state_id: str | None,
    affected_node_id: str,
    tool_call_id: str,
    user_term: str,
    kind: str,
    llm_draft: str,
    accepted_value: str,
    actor: str,
    model_identifier: str | None,
    model_version: str | None,
    provider: str | None,
    composer_skill_hash: str | None,
    context: str,
) -> _InterpretationHashDomainV2Payload:
    domain_dict: _InterpretationHashDomainV2Payload = {
        "session_id": session_id,
        "composition_state_id": composition_state_id,
        "affected_node_id": affected_node_id,
        "tool_call_id": tool_call_id,
        "user_term": user_term,
        "kind": kind,
        "llm_draft": llm_draft,
        "accepted_value": accepted_value,
        "actor": actor,
        "model_identifier": model_identifier,
        "model_version": model_version,
        "provider": provider,
        "composer_skill_hash": composer_skill_hash,
    }
    if set(domain_dict.keys()) != INTERPRETATION_HASH_DOMAIN_V2:
        raise AssertionError(
            f"{context}: domain dict keys {set(domain_dict.keys())!r} drifted from "
            f"INTERPRETATION_HASH_DOMAIN_V2 {INTERPRETATION_HASH_DOMAIN_V2!r}"
        )
    return domain_dict


@trust_boundary(
    tier=3,
    source=(
        "composer-authored nested values persisted inside composition-state rows — "
        "CompositionStateRecord freezes its containers but does not promote the nested "
        "option/source shapes it couriers"
    ),
    source_param="value",
    suppresses=("R5",),
    invariant="raises InterpretationPlaceholderConsumedError when the value is not a mapping; never coerces or defaults",
    test_ref=("tests/unit/web/sessions/test_interpretation_trust_boundaries.py::test_require_mapping_rejects_non_mapping"),
    test_fingerprint="c317fd5bd9c3ee59b637d72483ee43dfddeee80883c34cecb11bd3115702f565",
)
def _require_mapping(value: object, *, message: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise InterpretationPlaceholderConsumedError(message)
    return value


@final
class StoredDraft:
    """One stored record, and the draft it restores to.

    A reader that judges a review needs both: the stored step, and the whole
    draft the approval is measured against. It takes this one object, so the
    two always belong together. The draft is restored when it is first asked
    for and at most once; a record that cannot be restored is refused each
    time it is asked for.

    The object lives for one action. A write makes a new record, and the new
    record needs an object of its own.
    """

    __slots__ = ("__draft", "__record")

    def __init__(self, record: CompositionStateRecord) -> None:
        if type(record) is not CompositionStateRecord:
            raise TypeError("a stored draft is read from an exact CompositionStateRecord")
        self.__record = record
        self.__draft: CompositionState | None = None

    @property
    def record(self) -> CompositionStateRecord:
        return self.__record

    def restored_draft(self) -> CompositionState:
        if self.__draft is None:
            self.__draft = state_from_committed_record(self.__record)
        return self.__draft

    def of(self, record: CompositionStateRecord) -> StoredDraft:
        """This object when ``record`` is the same stored version read again, else a new one for ``record``."""
        return self if record.id == self.__record.id and record == self.__record else StoredDraft(record)


def _find_llm_transform_node(
    stored: StoredDraft,
    *,
    affected_node_id: str,
    context: str,
    model_choice: bool = False,
) -> Mapping[str, Any]:
    state = stored.record
    if state.nodes is None:
        raise InterpretationNodeMissingError(f"{context}: composition state has no nodes; node {affected_node_id!r} is not present")
    for node in state.nodes:
        if node["id"] != affected_node_id:
            continue
        opened_rows = _rows_with_unfit_reviews_open(stored, node_id=affected_node_id)
        if opened_rows is not None:
            node = {**node, "options": {**node["options"], INTERPRETATION_REQUIREMENTS_KEY: opened_rows}}
        node_type = node["node_type"] if "node_type" in node else None
        if node_type != "transform" or "plugin" not in node:
            raise InterpretationNodePluginMutatedError(
                f"{context}: node {affected_node_id!r} has no LLM discriminator; expected node_type='transform' with plugin='llm'"
            )
        node_plugin = node["plugin"]
        if node_plugin != "llm":
            raise InterpretationNodePluginMutatedError(
                f"{context}: node {affected_node_id!r} has plugin {node_plugin!r}; only llm nodes carry interpretation review state"
            )
        options = _require_mapping(
            node["options"] if "options" in node else None,
            message=f"{context}: node {affected_node_id!r} has no options mapping",
        )
        refusal = llm_prompt_review_refusal(options, model_choice=model_choice)
        if refusal is not None:
            raise InterpretationPlaceholderConsumedError(f"{context}: node {affected_node_id!r} {refusal}")
        return node
    raise InterpretationNodeMissingError(f"{context}: node {affected_node_id!r} is not present in the composition state's nodes")


def _find_interpretation_review_node(
    stored: StoredDraft,
    *,
    affected_node_id: str,
    context: str,
) -> Mapping[str, Any]:
    state = stored.record
    if state.nodes is None:
        raise InterpretationNodeMissingError(f"{context}: composition state has no nodes; node {affected_node_id!r} is not present")
    for node in state.nodes:
        if node["id"] == affected_node_id:
            opened_rows = _rows_with_unfit_reviews_open(stored, node_id=affected_node_id)
            if opened_rows is None:
                return node
            return {**node, "options": {**node["options"], INTERPRETATION_REQUIREMENTS_KEY: opened_rows}}
    raise InterpretationNodeMissingError(f"{context}: node {affected_node_id!r} is not present in the composition state's nodes")


def _rows_with_unfit_reviews_open(stored: StoredDraft, *, node_id: str) -> list[InterpretationRequirement] | None:
    """The review rows of a stored step as :func:`with_unfit_reviews_open` reads them, or ``None`` when they stay as stored.

    A card and its answer both find the open row through it.
    """
    options = next((node["options"] for node in stored.record.nodes or () if node["id"] == node_id and "options" in node), None)
    if options is None or type(options) not in (dict, MappingProxyType) or INTERPRETATION_REQUIREMENTS_KEY not in options:
        return None
    try:
        rows = parse_interpretation_requirements(options) or ()
    except (KeyError, TypeError, ValueError):
        return None  # a damaged row is refused by the reader that needs it
    if not any(row["status"] == "resolved" for row in rows):
        return None
    draft = stored.restored_draft()
    spec = next(candidate for candidate in draft.nodes if candidate.id == node_id)
    opened = with_unfit_reviews_open(spec, draft)
    if opened is spec:
        return None
    return list(parse_interpretation_requirements(opened.options) or ())


def _find_node_spec_from_state_record(
    stored: StoredDraft,
    *,
    affected_node_id: str,
    context: str,
) -> tuple[NodeSpec, CompositionState]:
    state = stored.restored_draft()
    target = next((node for node in state.nodes if node.id == affected_node_id), None)
    if target is None:
        raise InterpretationNodeMissingError(f"{context}: node {affected_node_id!r} is not present in the composition state's nodes")
    return target, state


def _pipeline_decision_artifact_hash_from_state_record(
    stored: StoredDraft,
    *,
    affected_node_id: str,
    user_term: str,
) -> str:
    """Compute the canonical pipeline-decision artifact hash from a record DTO.

    Bridge between the persistence layer (dict-shaped nodes on
    :class:`CompositionStateRecord`) and the canonical hash function on
    :class:`NodeSpec`. Both write and read paths use the same projection
    helpers under the hood, so an interpretation_resolve event stores
    exactly the hash that preflight will recompute later.
    """

    target, state = _find_node_spec_from_state_record(
        stored,
        affected_node_id=affected_node_id,
        context="_pipeline_decision_artifact_hash_from_state_record",
    )
    return pipeline_decision_artifact_hash(target, state, user_term=user_term)


def _require_decision_values(stored: StoredDraft, *, affected_node_id: str, user_term: str) -> None:
    """Refuse to accept a decision whose card had not every value to show."""
    target, state = _find_node_spec_from_state_record(
        stored,
        affected_node_id=affected_node_id,
        context="resolve_interpretation_event",
    )
    try:
        pipeline_decision_facts(target, state, user_term=user_term)
    except DecisionValuesMissingError as exc:
        raise InterpretationDecisionValuesMissingError(component_id=exc.component_id, missing=exc.missing, refusal=exc.refusal) from exc


def _validate_pipeline_decision_semantics_from_state_record(
    stored: StoredDraft,
    *,
    affected_node_id: str,
    user_term: str,
    draft: str | None,
    context: str,
) -> None:
    target, state = _find_node_spec_from_state_record(
        stored,
        affected_node_id=affected_node_id,
        context=context,
    )
    validate_pipeline_decision_node_semantics(
        node=target,
        all_nodes=state.nodes,
        user_term=user_term,
        draft=draft,
        context=context,
    )


@trust_boundary(
    tier=3,
    source=(
        "composer-authored options.interpretation_requirements value persisted inside "
        "composition-state node/source options and read back from sessions storage"
    ),
    source_param="requirements_value",
    suppresses=("R5",),
    invariant=(
        "raises InterpretationPlaceholderConsumedError when the requirements value is not a "
        "list/tuple, an entry is not a mapping, a user_term is not a string, or there is not "
        "exactly one pending matching requirement; never defaults a malformed shape"
    ),
    test_ref=("tests/unit/web/sessions/test_interpretation_trust_boundaries.py::test_matching_pending_requirement_index_rejects_non_list"),
    test_fingerprint="6baf14f68736f1ca77f5a1b6b3450db0aebc5d44337d6646d54f7523b75e9bc3",
)
def _matching_pending_requirement_index(
    requirements_value: object,
    *,
    kind: InterpretationKind,
    user_term: str,
    context: str,
) -> tuple[list[dict[str, Any]], int]:
    if not isinstance(requirements_value, (list, tuple)):
        raise InterpretationPlaceholderConsumedError(f"{context}: options.interpretation_requirements is not a list")
    normalized_user_term = user_term.strip()
    requirements: list[dict[str, Any]] = []
    matching_indexes: list[int] = []
    for index, requirement_value in enumerate(requirements_value):
        if not isinstance(requirement_value, Mapping):
            raise InterpretationPlaceholderConsumedError(f"{context}: interpretation requirement entry is not a mapping")
        requirement = dict(requirement_value)
        requirement_kind = requirement["kind"] if "kind" in requirement else InterpretationKind.VAGUE_TERM.value
        requirement_term = requirement["user_term"]
        if type(requirement_term) is not str:
            raise InterpretationPlaceholderConsumedError(f"{context}: interpretation requirement user_term is invalid")
        requirement_status = requirement["status"] if "status" in requirement else None
        if requirement_term.strip() == normalized_user_term and requirement_status == "pending" and requirement_kind == kind.value:
            matching_indexes.append(index)
        requirements.append(requirement)
    if len(matching_indexes) != 1:
        raise InterpretationPlaceholderConsumedError(
            f"{context}: does not contain exactly one pending {kind.value!r} requirement for {user_term!r}; found {len(matching_indexes)}"
        )
    return requirements, matching_indexes[0]


def _review_requirement_identity(
    options: Mapping[str, Any],
    *,
    kind: InterpretationKind,
    user_term: str,
    context: str,
) -> _ReviewRequirementIdentity:
    requirements, matching_index = _matching_pending_requirement_index(
        options[INTERPRETATION_REQUIREMENTS_KEY] if INTERPRETATION_REQUIREMENTS_KEY in options else None,
        kind=kind,
        user_term=user_term,
        context=context,
    )
    requirement = requirements[matching_index]
    requirement_id = requirement["id"] if "id" in requirement else None
    draft = requirement["draft"] if "draft" in requirement else None
    if type(requirement_id) is not str or not requirement_id:
        raise InterpretationPlaceholderConsumedError(f"{context}: review requirement id is missing or invalid")
    if type(draft) is not str:
        raise InterpretationPlaceholderConsumedError(f"{context}: review requirement draft is missing or invalid")
    return {
        "id": requirement_id,
        "kind": kind.value,
        "user_term": user_term.strip(),
        "draft": draft,
    }


@trust_boundary(
    tier=3,
    source=(
        "composer-authored options.interpretation_requirements value persisted inside "
        "composition-state node/source options and read back from sessions storage"
    ),
    source_param="requirements_value",
    suppresses=("R5",),
    invariant=(
        "raises InterpretationPlaceholderConsumedError when a PRESENT requirements value is not "
        "a list/tuple, an entry is not a mapping, or a vague_term entry's user_term is not a "
        "string; None (absent) is the legitimate legacy/unstaged case and returns False — a "
        "malformed value is never silently routed to the legacy arm"
    ),
    test_ref=(
        "tests/unit/web/sessions/test_interpretation_trust_boundaries.py::test_has_matching_vague_term_requirement_rejects_malformed_value"
    ),
    test_fingerprint="59dfeae2f6ebcac673f880e762d171bea173c3e31df18db78834d65d061c6214",
)
def _has_matching_vague_term_requirement(
    requirements_value: object,
    *,
    user_term: str,
    context: str,
    require_pending: bool,
) -> bool:
    """Strict discriminator between the structured and legacy vague-term arms.

    ``True`` — a well-formed vague_term requirement row matches ``user_term``
    (and is pending, when ``require_pending``). ``False`` — the value is
    absent (``None``) or holds no matching row: the legitimate legacy /
    other-kinds case. Malformed shapes RAISE instead of reading as ``False``,
    so corruption can never masquerade as "legacy node" and slip into the
    ``prompt_template`` fallback (the bug class this replaces: the previous
    inline ``isinstance(...) and any(...)`` scans silently classified a
    non-list value or non-mapping row as legacy).
    """
    if requirements_value is None:
        return False
    if not isinstance(requirements_value, (list, tuple)):
        raise InterpretationPlaceholderConsumedError(f"{context}: options.interpretation_requirements is not a list")
    normalized_user_term = user_term.strip()
    found = False
    for requirement in requirements_value:
        if not isinstance(requirement, Mapping):
            raise InterpretationPlaceholderConsumedError(f"{context}: interpretation requirement entry is not a mapping")
        requirement_kind = requirement["kind"] if "kind" in requirement else InterpretationKind.VAGUE_TERM.value
        if requirement_kind != InterpretationKind.VAGUE_TERM.value:
            continue
        requirement_term = requirement["user_term"] if "user_term" in requirement else None
        if type(requirement_term) is not str:
            raise InterpretationPlaceholderConsumedError(f"{context}: interpretation requirement user_term is invalid")
        if requirement_term.strip() != normalized_user_term:
            continue
        if require_pending:
            requirement_status = requirement["status"] if "status" in requirement else None
            if requirement_status != "pending":
                continue
        found = True
    return found


def _vague_term_placeholders(prompt_template: str, *, user_term: str) -> list[re.Match[str]]:
    """The ``{{interpretation:<term>}}`` places of one term, for the open card and for its accept alike."""
    term = user_term.strip()
    return [match for match in INTERPRETATION_PLACEHOLDER_RE.finditer(prompt_template) if match.group(1).strip() == term]


def _reviewed_content_identity(
    stored: StoredDraft,
    *,
    kind: InterpretationKind,
    affected_node_id: str,
    user_term: str,
    context: str,
) -> str:
    """Canonical identity of the exact content one interpretation event reviews.

    The event row's immutable ``composition_state_id`` is the storage anchor;
    this projection derives the kind-specific reviewed artifact from that
    state. It deliberately excludes unrelated composition fields so a later
    state version can reuse an event only while the reviewed content is
    unchanged.
    """

    state_record = stored.record
    domain: _ReviewedContentIdentity = {
        "version": 1,
        "kind": kind.value,
        "affected_node_id": affected_node_id,
        "user_term": user_term.strip(),
    }
    if kind is InterpretationKind.INVENTED_SOURCE:
        source_name = source_name_from_component_id(affected_node_id)
        if source_name is None:
            raise InterpretationNodeMissingError(
                f"{context}: invented_source must target a source component ({SOURCE_COMPONENT_ID!r} or {SOURCE_COMPONENT_ID!r}:<name>)"
            )
        sources = _require_mapping(
            state_record.sources,
            message=f"{context}: invented_source requires a persisted sources mapping",
        )
        source = _require_mapping(
            sources[source_name] if source_name in sources else None,
            message=f"{context}: invented_source requires persisted source {source_name!r}",
        )
        options = _require_mapping(
            source["options"] if "options" in source else None,
            message=f"{context}: invented_source requires source.options",
        )
        authoring = _require_mapping(
            options[SOURCE_AUTHORING_KEY] if SOURCE_AUTHORING_KEY in options else None,
            message=f"{context}: invented_source requires source.options.{SOURCE_AUTHORING_KEY}",
        )
        content_hash = authoring["content_hash"] if "content_hash" in authoring else None
        if type(content_hash) is not str or not content_hash:
            raise InterpretationPlaceholderConsumedError(f"{context}: source.options.{SOURCE_AUTHORING_KEY}.content_hash must be populated")
        domain["requirement"] = _review_requirement_identity(
            options,
            kind=kind,
            user_term=user_term,
            context=context,
        )
        domain["artifact_hash"] = content_hash
        return stable_hash(domain)

    if kind is InterpretationKind.SOURCE_DATA_CONTRACT:
        # The reviewed artifact binds the current contract version,
        # fail-closed consequence, and backtraced demand FIELD SET — the
        # fields are recomputed server-side from the state record, never read
        # from the event text. The sample header is illustrative card evidence
        # and is deliberately outside the identity: a re-read sample must not
        # abandon or unstick a card whose demanded fields are unchanged. No
        # staged requirement row participates either — the card derives from
        # graph demand, so there may legitimately be none at surfacing time.
        _source_name, demand = _source_data_contract_demand_from_state_record(
            state_record,
            affected_node_id=affected_node_id,
            context=context,
        )
        domain["artifact_hash"] = source_data_contract_artifact_hash(demand)
        return stable_hash(domain)

    if kind is InterpretationKind.PIPELINE_DECISION:
        node = _find_interpretation_review_node(
            stored,
            affected_node_id=affected_node_id,
            context=context,
        )
    else:
        node = _find_llm_transform_node(
            stored,
            affected_node_id=affected_node_id,
            context=context,
            model_choice=kind is InterpretationKind.LLM_MODEL_CHOICE,
        )
    options = _require_mapping(
        node["options"] if "options" in node else None,
        message=f"{context}: node {affected_node_id!r} options is not a mapping",
    )

    if kind is InterpretationKind.VAGUE_TERM:
        raw_requirements = options[INTERPRETATION_REQUIREMENTS_KEY] if INTERPRETATION_REQUIREMENTS_KEY in options else None
        structured_match = _has_matching_vague_term_requirement(
            raw_requirements,
            user_term=user_term,
            context=context,
            require_pending=False,
        )
        if structured_match:
            requirement_identity = _review_requirement_identity(
                options,
                kind=kind,
                user_term=user_term,
                context=context,
            )
            structure_hash = prompt_structure_hash_from_options(options)
            if structure_hash is None:
                raise InterpretationPlaceholderConsumedError(
                    f"{context}: structured vague-term review requires options.{PROMPT_TEMPLATE_PARTS_KEY}"
                )
            # ``prompt_structure_hash_from_options`` returned non-None above,
            # which means ``_prompt_parts`` already parsed this exact value:
            # every part is a mapping with a valid ``kind``, and every
            # interpretation_ref part carries a non-empty ``requirement_id``
            # (interpretation_state._prompt_parts raises otherwise). Direct
            # reads are therefore the honest form — re-checking shapes here
            # would be defensive revalidation of a just-proven contract.
            parts = options[PROMPT_TEMPLATE_PARTS_KEY]
            if not any(part["kind"] == "interpretation_ref" and part["requirement_id"] == requirement_identity["id"] for part in parts):
                raise InterpretationPlaceholderConsumedError(
                    f"{context}: structured vague-term review has no prompt part for its requirement"
                )
            domain["requirement"] = requirement_identity
            domain["prompt_structure_hash"] = structure_hash
        else:
            prompt_template = options["prompt_template"] if "prompt_template" in options else None
            if type(prompt_template) is not str:
                raise InterpretationPlaceholderConsumedError(f"{context}: legacy vague-term review requires options.prompt_template")
            # Without a requirement row the placeholder is the only thing the
            # review can settle. A prompt that no longer holds it is not a site.
            if not _vague_term_placeholders(prompt_template, user_term=user_term):
                raise InterpretationPlaceholderConsumedError(f"{context}: options.prompt_template no longer holds the reviewed term")
            domain["legacy_prompt_hash"] = stable_hash(prompt_template)
        return stable_hash(domain)

    domain["requirement"] = _review_requirement_identity(
        options,
        kind=kind,
        user_term=user_term,
        context=context,
    )
    if kind is InterpretationKind.LLM_PROMPT_TEMPLATE:
        structure_hash = prompt_review_anchor_hash_from_options(options)
        if structure_hash is None:
            prompt_template = options["prompt_template"] if "prompt_template" in options else None
            marker = is_widened_blob_ref(deep_thaw(prompt_template))
            if type(prompt_template) is not str and (marker is None or marker.mode != "inline_content"):
                raise InterpretationPlaceholderConsumedError(f"{context}: llm_prompt_template review requires options.prompt_template")
            structure_hash = stable_hash(prompt_template)
        domain["artifact_hash"] = structure_hash
    elif kind is InterpretationKind.LLM_MODEL_CHOICE:
        model = options["model"] if "model" in options else None
        if type(model) is not str or not model:
            raise InterpretationPlaceholderConsumedError(f"{context}: llm_model_choice review requires a non-empty options.model")
        domain["artifact_hash"] = model_choice_artifact_hash(model)
    elif kind is InterpretationKind.PIPELINE_DECISION:
        domain["artifact_hash"] = _pipeline_decision_artifact_hash_from_state_record(
            stored,
            affected_node_id=affected_node_id,
            user_term=user_term,
        )
    else:
        raise AssertionError(f"unhandled InterpretationKind {kind!r}")
    return stable_hash(domain)


def _source_data_contract_demand_from_state_record(
    state_record: CompositionStateRecord,
    *,
    affected_node_id: str,
    context: str,
) -> tuple[str, tuple[str, ...]]:
    """Resolve ``(source_name, demand)`` for a data-contract review target.

    The demand set is computed server-side from the state record through the
    single shared derivation (``current_source_data_contract_demand``) — the
    planner may REQUEST the review, but the field set always comes from the
    graph. Raises typed interpretation errors (never bare ValueError) so the
    tool handler's ARG_ERROR routing keeps working: an ineligible source
    (composer-authored content) or an empty demand means there is nothing to
    acknowledge and no card may exist for it.
    """
    source_name = source_name_from_component_id(affected_node_id)
    if source_name is None:
        raise InterpretationNodeMissingError(
            f"{context}: source_data_contract must target a source component ({SOURCE_COMPONENT_ID!r} or {SOURCE_COMPONENT_ID!r}:<name>)"
        )
    state = state_from_committed_record(state_record)
    if source_name not in state.sources:
        raise InterpretationNodeMissingError(f"{context}: source_data_contract requires persisted source {source_name!r}")
    if SOURCE_AUTHORING_KEY in state.sources[source_name].options:
        raise InterpretationPlaceholderConsumedError(
            f"{context}: source {source_name!r} carries composer-authored content ({SOURCE_AUTHORING_KEY}); "
            "its guarantees derive from content, so no forward-looking data contract applies"
        )
    demand = current_source_data_contract_demand(state, source_name)
    if not demand:
        raise InterpretationPlaceholderConsumedError(f"{context}: source {source_name!r} has no outstanding data-contract demand")
    return source_name, demand


@trust_boundary(
    tier=3,
    source=(
        "composer-authored node options (interpretation_requirements, prompt_template_parts) "
        "persisted inside composition-state rows and read back from sessions storage"
    ),
    source_param="options",
    suppresses=("R5",),
    invariant=(
        "raises InterpretationPlaceholderConsumedError on any malformed structured-interpretation "
        "shape (non-list requirements, non-mapping entries, invalid ids/terms, non-list "
        "prompt_template_parts, malformed parts); returns None only for the legitimate "
        "no-structured-state cases, never for malformed ones"
    ),
    test_ref=(
        "tests/unit/web/sessions/test_interpretation_trust_boundaries.py"
        "::test_patch_structured_interpretation_prompt_rejects_non_list_requirements"
    ),
    test_fingerprint="0aa1a62f40c40d1820b942378ecd90ee7eef0544d0c8a370460459c465d1cdf4",
)
def _patch_structured_interpretation_prompt(
    *,
    options: Mapping[str, Any],
    affected_node_id: str,
    user_term: str,
    accepted_value: str,
    event_id: str | None = None,
    llm_draft: str | None = None,
) -> dict[str, object] | None:
    """Resolve structured interpretation metadata, returning patched options.

    ``None`` means the node does not carry structured interpretation state and
    the caller should fall back to the legacy sentinel-string path.
    """

    if INTERPRETATION_REQUIREMENTS_KEY not in options:
        return None
    requirements_value = options[INTERPRETATION_REQUIREMENTS_KEY]
    if not isinstance(requirements_value, (list, tuple)):
        raise InterpretationPlaceholderConsumedError(
            f"_patch_llm_transform_prompt: node {affected_node_id!r} options.interpretation_requirements is not a list"
        )

    matching_indexes: list[int] = []
    normalized_user_term = user_term.strip()
    requirements: list[dict[str, Any]] = []
    requirements_by_id: dict[str, Mapping[str, Any]] = {}
    for index, requirement_value in enumerate(requirements_value):
        if not isinstance(requirement_value, Mapping):
            raise InterpretationPlaceholderConsumedError(
                f"_patch_llm_transform_prompt: node {affected_node_id!r} interpretation requirement entry is not a mapping"
            )
        requirement = dict(requirement_value)
        requirement_id = requirement["id"]
        requirement_term = requirement["user_term"]
        if type(requirement_id) is not str or not requirement_id:
            raise InterpretationPlaceholderConsumedError(
                f"_patch_llm_transform_prompt: node {affected_node_id!r} interpretation requirement id is invalid"
            )
        if type(requirement_term) is not str:
            raise InterpretationPlaceholderConsumedError(
                f"_patch_llm_transform_prompt: node {affected_node_id!r} interpretation requirement user_term is invalid"
            )
        if requirement_id in requirements_by_id:
            raise InterpretationPlaceholderConsumedError(
                f"_patch_llm_transform_prompt: duplicate interpretation requirement id {requirement_id!r}"
            )
        requirements_by_id[requirement_id] = requirement
        requirement_kind = requirement["kind"] if "kind" in requirement else InterpretationKind.VAGUE_TERM.value
        requirement_status = requirement["status"] if "status" in requirement else None
        if (
            requirement_term.strip() == normalized_user_term
            and requirement_status == "pending"
            and requirement_kind == InterpretationKind.VAGUE_TERM.value
        ):
            matching_indexes.append(index)
        requirements.append(requirement)

    # A node can legitimately carry interpretation_requirements for OTHER kinds
    # (the prompt-template and model-choice auto-stagers add one each to every
    # LLM node) while its vague term is wired by a legacy
    # ``{{interpretation:<term>}}`` placeholder. When no pending vague_term
    # requirement matches this user_term, the structured path does not apply —
    # fall back to the legacy placeholder path rather than demanding
    # prompt_template_parts the node never needed.
    if not matching_indexes:
        return None
    if len(matching_indexes) != 1:
        raise InterpretationPlaceholderConsumedError(
            f"_patch_llm_transform_prompt: node {affected_node_id!r} does not contain exactly one pending "
            f"interpretation requirement for {user_term!r}; found {len(matching_indexes)}"
        )

    # The vague term is structured (a matching requirement exists); the prompt
    # parts that carry its substitution are now required.
    parts_value = options[PROMPT_TEMPLATE_PARTS_KEY] if PROMPT_TEMPLATE_PARTS_KEY in options else None
    if not isinstance(parts_value, (list, tuple)):
        raise InterpretationPlaceholderConsumedError(
            f"_patch_llm_transform_prompt: node {affected_node_id!r} options.prompt_template_parts is required for structured interpretation resolution"
        )

    matching_index = matching_indexes[0]
    matching_requirement = requirements[matching_index]
    matching_requirement_id = matching_requirement["id"]
    if llm_draft is not None:
        current_draft = matching_requirement["draft"] if "draft" in matching_requirement else None
        if type(current_draft) is not str or current_draft != llm_draft:
            raise InterpretationPlaceholderConsumedError(
                f"_patch_llm_transform_prompt: vague_term event draft no longer matches "
                f"the current review requirement on node {affected_node_id!r}"
            )

    rendered: list[str] = []
    matched_ref_count = 0
    for part_value in parts_value:
        if not isinstance(part_value, Mapping):
            raise InterpretationPlaceholderConsumedError(
                f"_patch_llm_transform_prompt: node {affected_node_id!r} prompt_template_parts entry is not a mapping"
            )
        kind = part_value["kind"]
        if kind == "text":
            text = part_value["text"]
            if type(text) is not str:
                raise InterpretationPlaceholderConsumedError(
                    f"_patch_llm_transform_prompt: node {affected_node_id!r} text prompt part is not a string"
                )
            rendered.append(text)
            continue
        if kind != "interpretation_ref":
            raise InterpretationPlaceholderConsumedError(
                f"_patch_llm_transform_prompt: node {affected_node_id!r} unknown prompt part kind {kind!r}"
            )
        requirement_id = part_value["requirement_id"]
        if type(requirement_id) is not str or requirement_id not in requirements_by_id:
            raise InterpretationPlaceholderConsumedError(
                f"_patch_llm_transform_prompt: node {affected_node_id!r} prompt part references unknown interpretation requirement"
            )
        stored_requirement = requirements_by_id[requirement_id]
        if requirement_id == matching_requirement_id:
            matched_ref_count += 1
            rendered.append(accepted_value)
            continue
        stored_status = stored_requirement["status"] if "status" in stored_requirement else None
        if stored_status == "resolved":
            accepted = stored_requirement["accepted_value"] if "accepted_value" in stored_requirement else None
            if type(accepted) is not str:
                raise InterpretationPlaceholderConsumedError(
                    f"_patch_llm_transform_prompt: resolved interpretation requirement {requirement_id!r} has no accepted value"
                )
            rendered.append(accepted)
            continue
        rendered.append(PENDING_INTERPRETATION_AUTHORING_TEXT)

    # Defense-in-depth backstop: the matched requirement must be referenced by
    # at least one ``interpretation_ref`` part, or the accepted value never
    # lands in the rendered prompt — a "resolved" review whose decision silently
    # never reaches the runtime, i.e. the exact audit divergence the
    # auditability principle forbids (ARCHITECTURE.md §Design Principles).
    # Unreachable once the staging gate (vague_term_wiring_count) holds;
    # present so a bypass crashes loudly instead of corrupting the prompt.
    if matched_ref_count == 0:
        raise InterpretationPlaceholderConsumedError(
            f"_patch_llm_transform_prompt: node {affected_node_id!r} prompt_template_parts contains no "
            f"interpretation_ref part referencing the resolved requirement {matching_requirement_id!r}; "
            "the accepted interpretation value would be silently dropped from the prompt"
        )

    new_template = "".join(rendered)
    updated_requirement = dict(matching_requirement)
    updated_requirement["status"] = "resolved"
    if event_id is not None:
        updated_requirement["event_id"] = event_id
    updated_requirement["accepted_value"] = accepted_value
    # The requirement-level hash attests THIS requirement's accepted value, not
    # the full render: the render changes again when a sibling vague term
    # resolves, and reconciliation must be able to re-verify every resolved
    # requirement against state that survives those later resolutions. The
    # full-render hash lives at node level (options.approved_prompt_artifact_hash).
    updated_requirement["resolved_prompt_template_hash"] = stable_hash(accepted_value)
    requirements[matching_index] = updated_requirement

    patched_options = dict(options)
    patched_options["prompt_template"] = new_template
    patched_options["approved_prompt_artifact_hash"] = approved_prompt_artifact_hash_from_options(patched_options)
    patched_options[INTERPRETATION_REQUIREMENTS_KEY] = requirements
    return patched_options


@trust_boundary(
    tier=3,
    source=(
        "composer-authored node options and prompt text carried by CompositionStateRecord; "
        "its owned envelope freezes containers without validating nested option values"
    ),
    source_param="state",
    suppresses=("R5",),
    invariant=(
        "raises InterpretationPlaceholderConsumedError if the target LLM node has missing or "
        "non-mapping options, or a missing or non-string prompt_template; never coerces malformed "
        "content or replaces it with a fabricated prompt"
    ),
    test_ref=("tests/unit/web/sessions/test_interpretation_trust_boundaries.py::test_patch_llm_transform_prompt_rejects_malformed_options"),
    test_fingerprint="a6e4c9a4f2daa5bf9f74ddfd6d5dc7d805042174d328d7a50b029e026805605e",
)
def _patch_llm_transform_prompt(
    state: CompositionStateRecord,
    *,
    affected_node_id: str,
    user_term: str,
    accepted_value: str,
    event_id: str | None = None,
    llm_draft: str | None = None,
) -> Sequence[Mapping[str, Any]]:
    """Return a new ``nodes`` JSON sequence with the LLM transform's prompt
    template patched to embed ``accepted_value`` for ``user_term``.

    The prompt-template patch convention: the LLM transform's
    ``options.prompt_template`` field contains exactly one
    ``{{interpretation:<term>}}`` placeholder that the LLM writes when it
    first stages the LLM transform. This helper substitutes the placeholder
    with the user's ``accepted_value`` and writes the result back into
    ``options.prompt_template``.

    The ``prompt_template`` field lives **inside the node's ``options``
    mapping** because that is the shape ``CompositionState.NodeSpec``
    consumes (``node.options["prompt_template"]``) and the shape
    ``yaml_generator.generate_pipeline_dict`` emits to the runtime engine.
    The LLM discriminator is the production ``CompositionState.to_dict()``
    shape: ``node_type == "transform"`` and ``plugin == "llm"``.

    Raises typed :class:`InterpretationResolveError` subclasses when:

    * the affected node is not present in ``state.nodes``;
    * the affected node is not a transform node with ``plugin == 'llm'``;
    * the affected node has no ``options`` mapping;
    * ``options.prompt_template`` is missing or not a string;
    * the prompt template does not contain the expected placeholder;
    * the placeholder appears more than once in the template;

    The helper is pure (no DB IO). It is called from
    :meth:`SessionServiceImpl.resolve_interpretation_event` BEFORE the
    composition-state UPDATE so any raise short-circuits the resolve
    transaction cleanly.
    """
    if state.nodes is None:
        raise InterpretationNodeMissingError(
            f"_patch_llm_transform_prompt: composition state has no nodes; node {affected_node_id!r} is not present"
        )

    patched_nodes: list[Mapping[str, Any]] = []
    found = False
    for node in state.nodes:
        if node["id"] != affected_node_id:
            patched_nodes.append(node)
            continue

        found = True

        node_type = node["node_type"] if "node_type" in node else None
        if node_type != "transform" or "plugin" not in node:
            raise InterpretationNodePluginMutatedError(
                f"_patch_llm_transform_prompt: node {affected_node_id!r} has no LLM discriminator; "
                "expected node_type='transform' with plugin='llm'"
            )

        node_plugin = node["plugin"]
        if node_plugin != "llm":
            raise InterpretationNodePluginMutatedError(
                f"_patch_llm_transform_prompt: node {affected_node_id!r} has plugin "
                f"{node_plugin!r}; only llm nodes carry interpretation placeholders"
            )

        # The state envelope is owned; these nested options and prompt text
        # are composer-authored content. CompositionStateRecord freezes the
        # containers without proving these option shapes. Reject malformed
        # content explicitly before constructing the patched node.
        if "options" not in node:
            raise InterpretationPlaceholderConsumedError(
                f"_patch_llm_transform_prompt: node {affected_node_id!r} has no options "
                f"mapping; expected options.prompt_template carrying the placeholder"
            )
        options_value = node["options"]
        if not isinstance(options_value, Mapping):
            raise InterpretationPlaceholderConsumedError(
                f"_patch_llm_transform_prompt: node {affected_node_id!r} options is not a mapping; "
                "expected options.prompt_template carrying the placeholder"
            )
        options: Mapping[str, Any] = options_value

        if "prompt_template" not in options:
            raise InterpretationPlaceholderConsumedError(
                f"_patch_llm_transform_prompt: node {affected_node_id!r} has no options.prompt_template field"
            )

        template_value = options["prompt_template"]
        if not isinstance(template_value, str):
            raise InterpretationPlaceholderConsumedError(
                f"_patch_llm_transform_prompt: node {affected_node_id!r} options.prompt_template is not a string"
            )
        template = template_value

        structured_options = _patch_structured_interpretation_prompt(
            options=options,
            affected_node_id=affected_node_id,
            user_term=user_term,
            accepted_value=accepted_value,
            event_id=event_id,
            llm_draft=llm_draft,
        )
        if structured_options is not None:
            patched_node = dict(node)
            patched_node["options"] = structured_options
            patched_nodes.append(patched_node)
            continue

        placeholder_matches = _vague_term_placeholders(template, user_term=user_term)
        placeholder = f"{{{{interpretation:{user_term}}}}}"
        if not placeholder_matches:
            raise InterpretationPlaceholderConsumedError(
                f"_patch_llm_transform_prompt: node {affected_node_id!r} options.prompt_template does not contain placeholder {placeholder!r}"
            )

        # Count occurrences. Exactly one is required; more is a structural
        # error (the LLM emitted an ambiguous template; we cannot know which
        # site the user resolution should bind to).
        if len(placeholder_matches) != 1:
            raise InterpretationPlaceholderConsumedError(
                f"_patch_llm_transform_prompt: placeholder {placeholder!r} appears "
                f"{len(placeholder_matches)} times in node {affected_node_id!r}'s options.prompt_template; "
                f"the placeholder must appear exactly once"
            )
        placeholder_match = placeholder_matches[0]

        # Patch is a single span replacement; we already verified exactly one
        # matching placeholder so this is unambiguous. The resolved string is written
        # back into ``options.prompt_template`` so it lands on
        # ``NodeSpec.options`` after ``state_from_record`` and flows into the
        # runtime YAML emitted by ``generate_pipeline_dict``. The same helper
        # also writes the resolved-prompt-template hash into
        # ``options.approved_prompt_artifact_hash`` (the cross-DB anchor
        # the LLM transform plugin reads at execution time to populate the
        # Landscape ``calls.approved_prompt_artifact_hash`` column).
        new_template = f"{template[: placeholder_match.start()]}{accepted_value}{template[placeholder_match.end() :]}"
        patched_node = dict(node)
        patched_options = dict(options)
        patched_options["prompt_template"] = new_template
        patched_node["options"] = patched_options
        patched_nodes.append(patched_node)

    if not found:
        raise InterpretationNodeMissingError(
            f"_patch_llm_transform_prompt: node {affected_node_id!r} is not present in the composition state's nodes"
        )

    return patched_nodes


def _repended_file_prompt_requirements(
    raw_requirements: Sequence[Any], parsed: Sequence[InterpretationRequirement], *, draft: str
) -> list[Any]:
    """Requirements with any RESOLVED ``llm_prompt_template`` review returned to pending on ``draft``.

    Used only for a node with a prompt FILE after a vague-term resolve
    re-renders its ``prompt_template``. The prompt requirement attests the
    prompt SKELETON, so a vague-term resolve keeps it resolved
    (elspeth-e51216d305), and that rule stands for inline-only nodes. A file
    approval instead binds the rendered surface its card showed, so after the
    re-render that approval no longer attests what runs: admission refuses and
    no card is pending. Re-pending in the resolve's own transaction lets the
    next surfacing pass issue a fresh card and snapshot of the rendered surface.
    ``parsed`` is the owned parse of ``raw_requirements`` (same order); every
    other row is carried through unchanged.
    """
    if len(raw_requirements) != len(parsed):
        raise AuditIntegrityError("interpretation requirements parse disagrees with the stored rows")
    repended: list[Any] = []
    for raw, requirement in zip(raw_requirements, parsed, strict=True):
        if requirement["kind"] == InterpretationKind.LLM_PROMPT_TEMPLATE.value and requirement["status"] == "resolved":
            pending = dict(raw)
            pending["status"] = "pending"
            pending["draft"] = draft
            pending["event_id"] = None
            pending["accepted_value"] = None
            pending["resolved_prompt_template_hash"] = None
            if "accepted_artifact_hash" in pending:
                pending["accepted_artifact_hash"] = None
            repended.append(pending)
        else:
            repended.append(raw)
    return repended


def _resolve_vague_term(
    stored: StoredDraft,
    *,
    surfacing: StoredDraft | None,
    event_id: str,
    affected_node_id: str,
    user_term: str,
    llm_draft: str,
    accepted_value: str,
) -> tuple[CompositionSourcesColumn | None, list[Mapping[str, Any]], str | None]:
    state_record = stored.record
    live_node = _find_llm_transform_node(
        stored,
        affected_node_id=affected_node_id,
        context="resolve_interpretation_event",
    )
    live_options = _require_mapping(
        live_node["options"],
        message=f"resolve_interpretation_event: node {affected_node_id!r} options is not a mapping",
    )
    requirements_value = live_options[INTERPRETATION_REQUIREMENTS_KEY] if INTERPRETATION_REQUIREMENTS_KEY in live_options else None
    has_structured_site = _has_matching_vague_term_requirement(
        requirements_value,
        user_term=user_term,
        context="resolve_interpretation_event",
        require_pending=True,
    )
    if not has_structured_site:
        if surfacing is None:
            raise InterpretationPlaceholderConsumedError("resolve_interpretation_event: legacy vague-term review has no surfacing state")
        surfacing_node = _find_llm_transform_node(
            surfacing,
            affected_node_id=affected_node_id,
            context="resolve_interpretation_event",
        )
        surfacing_options = _require_mapping(
            surfacing_node["options"],
            message=f"resolve_interpretation_event: surfacing node {affected_node_id!r} options is not a mapping",
        )
        surfacing_template = surfacing_options["prompt_template"] if "prompt_template" in surfacing_options else None
        live_template = live_options["prompt_template"] if "prompt_template" in live_options else None
        if surfacing_template != live_template:
            raise InterpretationPlaceholderConsumedError(
                "resolve_interpretation_event: legacy vague-term prompt no longer matches the review surface"
            )
    patched_nodes = _patch_llm_transform_prompt(
        state_record,
        affected_node_id=affected_node_id,
        user_term=user_term,
        accepted_value=accepted_value,
        event_id=event_id,
        llm_draft=llm_draft,
    )
    patched_node = next(n for n in patched_nodes if n["id"] == affected_node_id)
    artifact_hash = approved_prompt_artifact_hash_from_options(patched_node["options"])

    final_nodes: list[Mapping[str, Any]] = []
    for n in patched_nodes:
        if n["id"] == affected_node_id:
            node_with_hash = dict(n)
            options_with_hash = dict(n["options"])
            options_with_hash["approved_prompt_artifact_hash"] = artifact_hash
            if prompt_file_binding_paths(options_with_hash):
                # A prompt file's approval binds the rendered surface: re-review it.
                parsed = parse_interpretation_requirements(options_with_hash)
                draft_after = prompt_review_draft_from_options(options_with_hash)
                if parsed is not None and draft_after is not None:
                    options_with_hash[INTERPRETATION_REQUIREMENTS_KEY] = _repended_file_prompt_requirements(
                        options_with_hash[INTERPRETATION_REQUIREMENTS_KEY], parsed, draft=draft_after
                    )
            node_with_hash["options"] = options_with_hash
            final_nodes.append(node_with_hash)
        else:
            final_nodes.append(n)
    # Vague-term review patches only nodes; the sources map is carried forward
    # unchanged. The legacy singular ``source`` column is dead.
    return state_record.sources, final_nodes, artifact_hash


@observation_boundary(
    tier=3,
    source="composer/LLM-authored composition state re-read from session storage (CompositionStateRecord)",
    source_param="surfacing_state_record",
    suppresses=("R5",),
    invariant=(
        "returns the live options.prompt_template_parts structure hash only when the node and a "
        "mapping-shaped options are both present; returns None (never raises) when the surfacing "
        "state, the node, or its options are absent or malformed — the documented legacy-node "
        "fallback contract, with the rendered-text comparison owned by the caller"
    ),
)
def _surfacing_prompt_structure_hash(
    surfacing_state_record: CompositionStateRecord | None,
    *,
    affected_node_id: str,
) -> str | None:
    """Skeleton hash of the prompt the user reviewed at surfacing time.

    The ``llm_prompt_template`` review approves the LLM-authored prompt
    *skeleton* (text segments + the requirement each slot references), which
    :func:`prompt_structure_hash` deliberately makes invariant under
    interpretation resolution. Comparing this surfacing skeleton to the live
    skeleton at resolve time distinguishes a benign vague-term bake (skeleton
    unchanged → accept) from a genuine prompt edit (skeleton changed → reject as
    stale).

    Returns ``None`` when the surfacing state, the affected node, or its prompt
    parts are unavailable (legacy no-parts nodes) — the caller then falls back
    to rendered-text equality.
    """
    if surfacing_state_record is None:
        return None
    nodes = surfacing_state_record.nodes or ()
    if not nodes:
        return None
    # Widened to ``object`` deliberately (via an annotated local, not a
    # ``cast`` call — a call expression would detach the loop variable from the
    # ``source_param`` derivation this boundary declares). ``nodes`` is
    # ANNOTATED as a sequence of mappings, but ``_row_to_state_record`` builds
    # it straight from the session storage JSON column with no shape
    # validation, so that annotation is a contract this Tier-3 boundary must
    # parse rather than a guarantee it may trust (ADR-032). Without the
    # widening mypy proves the guard below unreachable from the annotation
    # alone — which is exactly the assumption being checked.
    unshaped_nodes: Sequence[object] = nodes
    for node in unshaped_nodes:
        # ``Mapping``, NOT ``dict``: composition state is deep-frozen on the way
        # in (``deep_freeze`` rewrites every dict to ``MappingProxyType``, which
        # is not a ``dict`` subclass). Testing for ``dict`` here skips every
        # frozen node, silently yielding ``None`` and failing the skeleton
        # comparison the caller makes against it.
        if not isinstance(node, Mapping):
            continue
        if "id" not in node or node["id"] != affected_node_id:
            continue
        options = node["options"] if "options" in node else None
        if not isinstance(options, Mapping):
            # Options absent or not a mapping
            return None
        try:
            return prompt_review_anchor_hash_from_options(options)
        except (TypeError, KeyError, ValueError):
            # Malformed ``prompt_template_parts`` is exactly the "prompt parts
            # unavailable" case this function's docstring and its
            # ``@observation_boundary`` invariant both promise to answer with
            # ``None``: the caller then falls back to rendered-text equality.
            # ``_prompt_parts`` raises TypeError/ValueError on a bad part shape
            # and KeyError on a part missing ``text``/``requirement_id``, and
            # none of that is reachable by the caller as a typed failure — it
            # would surface as an unhandled 500 on a composer review flow that
            # has a documented soft fallback. Returning the sentinel here is the
            # explicit error result, not a swallowed error.
            return None
    return None


def _resolve_prompt_template_review(
    stored: StoredDraft,
    *,
    event_id: str,
    affected_node_id: str,
    user_term: str,
    accepted_value: str,
    surfacing_structure_hash: str | None,
    file_snapshot: PromptReviewSnapshot | None = None,
) -> tuple[CompositionSourcesColumn | None, list[Mapping[str, Any]], str | None]:
    state_record = stored.record
    node = _find_llm_transform_node(
        stored,
        affected_node_id=affected_node_id,
        context="resolve_interpretation_event",
    )
    options = _require_mapping(
        node["options"],
        message=f"resolve_interpretation_event: node {affected_node_id!r} options is not a mapping",
    )
    prompt_template = options["prompt_template"] if "prompt_template" in options else None
    marker = is_widened_blob_ref(deep_thaw(prompt_template))
    if (
        type(prompt_template) is not str
        and multi_query_prompt_surface_from_options(options) is None
        and (marker is None or marker.mode != "inline_content")
    ):
        raise InterpretationPlaceholderConsumedError(
            f"resolve_interpretation_event: node {affected_node_id!r} options.prompt_template is not a string"
        )
    # Acceptance gate: the user is approving the prompt SKELETON the LLM authored
    # (text segments + the requirement each slot references). For a structured
    # node (prompt_template_parts present) the skeleton hash is invariant under
    # vague-term resolution — resolving a sibling vague_term first rewrites the
    # rendered options.prompt_template but PRESERVES the parts — so we gate on
    # skeleton equality, NOT rendered-text equality. Gating on rendered text
    # permanently bricked this review whenever a sibling vague_term was resolved
    # first (elspeth-e51216d305: the frozen surfacing draft could never again
    # equal the post-bake template). A genuine prompt edit changes the skeleton
    # and is still rejected as stale. Legacy no-parts nodes have no skeleton;
    # they fall back to the original rendered-text equality.
    live_structure_hash = prompt_review_anchor_hash_from_options(options)
    if live_structure_hash is not None or surfacing_structure_hash is not None:
        if live_structure_hash != surfacing_structure_hash:
            raise InterpretationPlaceholderConsumedError(
                "resolve_interpretation_event: llm_prompt_template prompt skeleton no longer matches the structure the review approved"
            )
    elif accepted_value != prompt_review_draft_from_options(options):
        # Unstructured single-prompt node: accepted_as_drafted carries the event's
        # review draft, which is the one derivation
        # (``prompt_review_draft_from_options``) — ``prompt_template`` itself
        # up to the review bound, its shortened display beyond it. The
        # accepted value is never written into the prompt.
        raise InterpretationPlaceholderConsumedError(
            "resolve_interpretation_event: llm_prompt_template accepted value must equal the current prompt review draft"
        )
    requirements, matching_index = _matching_pending_requirement_index(
        options[INTERPRETATION_REQUIREMENTS_KEY] if INTERPRETATION_REQUIREMENTS_KEY in options else None,
        kind=InterpretationKind.LLM_PROMPT_TEMPLATE,
        user_term=user_term,
        context="resolve_interpretation_event",
    )
    # The event and runtime node share the effective artifact identity. The
    # requirement separately attests the authored surface/skeleton, so resolving
    # a vague-term slot does not invalidate the approval of that skeleton.
    requirement = dict(requirements[matching_index])
    requirement["status"] = "resolved"
    requirement["event_id"] = event_id
    requirement["accepted_value"] = accepted_value
    artifact_hash = _refresh_prompt_review_evidence(options, cast(InterpretationRequirement, requirement), file_snapshot=file_snapshot)
    requirements[matching_index] = requirement

    final_nodes: list[Mapping[str, Any]] = []
    for current_node in state_record.nodes or ():
        if current_node["id"] == affected_node_id:
            patched_node = dict(current_node)
            patched_options = dict(options)
            patched_options["approved_prompt_artifact_hash"] = artifact_hash
            patched_options[INTERPRETATION_REQUIREMENTS_KEY] = requirements
            patched_node["options"] = patched_options
            final_nodes.append(patched_node)
        else:
            final_nodes.append(current_node)
    # Prompt-template review patches only node review metadata; the sources map
    # is carried forward unchanged. The legacy singular ``source`` column is dead.
    return state_record.sources, final_nodes, artifact_hash


def _refresh_prompt_review_evidence(
    options: Mapping[str, Any], requirement: InterpretationRequirement, *, file_snapshot: PromptReviewSnapshot | None
) -> str | None:
    """Use the same authored anchor and effective artifact for card and editor approvals."""
    anchor = prompt_review_anchor_hash_from_options(options)
    prompt = options["prompt_template"] if "prompt_template" in options else None
    requirement["resolved_prompt_template_hash"] = anchor if anchor is not None else stable_hash(prompt)
    return file_snapshot.effective_artifact_hash if file_snapshot is not None else approved_prompt_artifact_hash_from_options(options)


def resolved_prompt_review_matches_anchor(state_record: CompositionStateRecord, *, affected_node_id: str) -> bool:
    """Whether every resolved prompt-template review on the node still attests its options.

    The same derivation the execution drift guard applies and the editor-save
    refresh writes. A save must not re-anchor a review that already drifted:
    that would turn unseen text into approved text.
    """
    options = next(node["options"] for node in state_record.nodes or () if node["id"] == affected_node_id)
    resolved = [
        item
        for item in parse_interpretation_requirements(options) or ()
        if item["kind"] == InterpretationKind.LLM_PROMPT_TEMPLATE.value and item["status"] == "resolved"
    ]
    if not resolved:
        return True
    anchor = prompt_review_anchor_hash_from_options(options)
    prompt = options["prompt_template"] if "prompt_template" in options else None
    expected = anchor if anchor is not None else stable_hash(prompt)
    return all(item["resolved_prompt_template_hash"] == expected for item in resolved)


def _refresh_resolved_prompt_template_review(
    state_record: CompositionStateRecord, *, affected_node_id: str, file_snapshot: PromptReviewSnapshot
) -> list[Mapping[str, Any]]:
    """Refresh a previously accepted card after the owner saves its sole file."""
    nodes: list[Mapping[str, Any]] = []
    for node in state_record.nodes or ():
        if node["id"] != affected_node_id:
            nodes.append(node)
            continue
        options = dict(node["options"])
        requirements: list[InterpretationRequirement] = list(parse_interpretation_requirements(options) or ())
        matching = [
            item for item in requirements if item["kind"] == InterpretationKind.LLM_PROMPT_TEMPLATE.value and item["status"] == "resolved"
        ]
        if len(matching) != 1:
            raise InterpretationPlaceholderConsumedError("editor save requires one resolved prompt review")
        options["approved_prompt_artifact_hash"] = _refresh_prompt_review_evidence(options, matching[0], file_snapshot=file_snapshot)
        options[INTERPRETATION_REQUIREMENTS_KEY] = requirements
        nodes.append({**node, "options": options})
    return nodes


def _resolve_invented_source(
    state_record: CompositionStateRecord,
    *,
    event_id: str,
    affected_node_id: str,
    user_term: str,
    llm_draft: str,
    accepted_value: str,
) -> tuple[CompositionSourcesColumn, Sequence[Mapping[str, Any]] | None, None]:
    source_name = source_name_from_component_id(affected_node_id)
    if source_name is None:
        raise InterpretationNodeMissingError(
            "resolve_interpretation_event: invented_source must target a source component "
            f"({SOURCE_COMPONENT_ID!r} or {SOURCE_COMPONENT_ID!r}:<name>)"
        )
    sources_map: CompositionSourcesColumn = _require_mapping(
        state_record.sources,
        message="resolve_interpretation_event: invented_source requires a persisted sources mapping",
    )
    source = _require_mapping(
        sources_map[source_name] if source_name in sources_map else None,
        message=f"resolve_interpretation_event: invented_source requires persisted source {source_name!r}",
    )
    options = _require_mapping(
        source["options"] if "options" in source else None,
        message="resolve_interpretation_event: invented_source requires source.options",
    )
    source_authoring = _require_mapping(
        options[SOURCE_AUTHORING_KEY] if SOURCE_AUTHORING_KEY in options else None,
        message=f"resolve_interpretation_event: invented_source requires source.options.{SOURCE_AUTHORING_KEY}",
    )
    content_hash = source_authoring["content_hash"] if "content_hash" in source_authoring else None
    if type(content_hash) is not str or not content_hash:
        raise InterpretationPlaceholderConsumedError(
            f"resolve_interpretation_event: source.options.{SOURCE_AUTHORING_KEY}.content_hash must be populated"
        )
    requirements, matching_index = _matching_pending_requirement_index(
        options[INTERPRETATION_REQUIREMENTS_KEY] if INTERPRETATION_REQUIREMENTS_KEY in options else None,
        kind=InterpretationKind.INVENTED_SOURCE,
        user_term=user_term,
        context="resolve_interpretation_event",
    )
    requirement = dict(requirements[matching_index])
    draft = requirement["draft"] if "draft" in requirement else None
    if type(draft) is str and draft != llm_draft:
        raise InterpretationPlaceholderConsumedError(
            "resolve_interpretation_event: invented_source event draft does not match the source review requirement draft"
        )
    requirement["status"] = "resolved"
    requirement["event_id"] = event_id
    requirement["accepted_value"] = accepted_value
    requirement["accepted_artifact_hash"] = content_hash
    requirements[matching_index] = requirement

    patched_authoring = dict(source_authoring)
    patched_authoring["review_event_id"] = event_id
    patched_authoring["resolved_kind"] = InterpretationKind.INVENTED_SOURCE.value
    patched_options = dict(options)
    patched_options[SOURCE_AUTHORING_KEY] = patched_authoring
    patched_options[INTERPRETATION_REQUIREMENTS_KEY] = requirements
    patched_source = dict(source)
    patched_source["options"] = patched_options
    # Splice only the reviewed source back into the sources map. Preserve the
    # unchecked sibling entries as held by the record.
    patched_sources: dict[object, object] = dict(sources_map.items())
    patched_sources[source_name] = patched_source
    return patched_sources, state_record.nodes, None


def _resolve_pipeline_decision_review(
    stored: StoredDraft,
    *,
    event_id: str,
    affected_node_id: str,
    user_term: str,
    llm_draft: str,
    accepted_value: str,
) -> tuple[CompositionSourcesColumn | None, list[Mapping[str, Any]], None]:
    # The event's term is stored data. A term this release does not register
    # can never be hashed or resolved, so refuse it typed before the semantic
    # check would raise an untyped ValueError.
    refuse_unregistered_stored_decision_review(
        kind=InterpretationKind.PIPELINE_DECISION, user_term=user_term, component_id=affected_node_id
    )
    state_record = stored.record
    node = _find_interpretation_review_node(
        stored,
        affected_node_id=affected_node_id,
        context="resolve_interpretation_event",
    )
    options = _require_mapping(
        node["options"] if "options" in node else None,
        message=f"resolve_interpretation_event: node {affected_node_id!r} options is not a mapping",
    )
    requirements, matching_index = _matching_pending_requirement_index(
        options[INTERPRETATION_REQUIREMENTS_KEY] if INTERPRETATION_REQUIREMENTS_KEY in options else None,
        kind=InterpretationKind.PIPELINE_DECISION,
        user_term=user_term,
        context="resolve_interpretation_event",
    )
    requirement = dict(requirements[matching_index])
    draft = requirement["draft"] if "draft" in requirement else None
    if type(draft) is str and draft != llm_draft:
        raise InterpretationPlaceholderConsumedError(
            "resolve_interpretation_event: pipeline_decision event draft does not match the node review requirement draft"
        )
    _require_decision_values(stored, affected_node_id=affected_node_id, user_term=user_term)
    _validate_pipeline_decision_semantics_from_state_record(
        stored,
        affected_node_id=affected_node_id,
        user_term=user_term,
        draft=draft,
        context="resolve_interpretation_event",
    )
    decision_hash = _pipeline_decision_artifact_hash_from_state_record(
        stored,
        affected_node_id=affected_node_id,
        user_term=user_term,
    )
    requirement["status"] = "resolved"
    requirement["event_id"] = event_id
    requirement["accepted_value"] = accepted_value
    requirement["accepted_artifact_hash"] = decision_hash
    requirements[matching_index] = requirement

    final_nodes: list[Mapping[str, Any]] = []
    for current_node in state_record.nodes or ():
        if current_node["id"] == affected_node_id:
            patched_node = dict(current_node)
            patched_options = dict(options)
            patched_options[INTERPRETATION_REQUIREMENTS_KEY] = requirements
            patched_node["options"] = patched_options
            final_nodes.append(patched_node)
        else:
            final_nodes.append(current_node)
    # Pipeline-decision review patches only node review metadata; the sources map
    # is carried forward unchanged. The legacy singular ``source`` column is dead.
    return state_record.sources, final_nodes, None


def _resolve_model_choice_review(
    stored: StoredDraft,
    *,
    event_id: str,
    affected_node_id: str,
    user_term: str,
    llm_draft: str,
    accepted_value: str,
) -> tuple[CompositionSourcesColumn | None, list[Mapping[str, Any]], None]:
    """Resolve an ``llm_model_choice`` review on an LLM node.

    Parallel to :func:`_resolve_pipeline_decision_review`. The reviewed
    artifact is the LLM node's ``options.model`` identifier, which the
    composer authored and the mutation-time auto-stager
    (:func:`elspeth.web.interpretation_state._options_with_default_model_choice_review`)
    surfaced for review. Resolving stamps the requirement and writes
    ``accepted_value`` into ``options.model`` so the audit record (what the
    operator approved) and the runnable pipeline (what executes) cannot
    diverge:

    * ``accepted_as_drafted`` — ``accepted_value`` equals the existing
      ``options.model`` (the drafted identifier); the write is idempotent.
    * ``amended`` — ``accepted_value`` is the operator's substituted model
      identifier; the write applies it so the node runs the approved model.

    No prompt-template patch occurs (model choice is a different field than
    the prompt), so the resolved-prompt-template hash is ``None``.
    """
    state_record = stored.record
    node = _find_interpretation_review_node(
        stored,
        affected_node_id=affected_node_id,
        context="resolve_interpretation_event",
    )
    plugin = node["plugin"] if "plugin" in node else None
    if plugin != "llm":
        # Tier 1 invariant: an llm_model_choice requirement is only ever
        # auto-staged on an llm node. A resolve targeting any other plugin
        # means our own state is corrupt — fail loud, do not coerce.
        raise AuditIntegrityError(
            f"resolve_interpretation_event: llm_model_choice review targets node "
            f"{affected_node_id!r} with plugin {plugin!r}; expected 'llm'"
        )
    options = _require_mapping(
        node["options"] if "options" in node else None,
        message=f"resolve_interpretation_event: node {affected_node_id!r} options is not a mapping",
    )
    requirements, matching_index = _matching_pending_requirement_index(
        options[INTERPRETATION_REQUIREMENTS_KEY] if INTERPRETATION_REQUIREMENTS_KEY in options else None,
        kind=InterpretationKind.LLM_MODEL_CHOICE,
        user_term=user_term,
        context="resolve_interpretation_event",
    )
    requirement = dict(requirements[matching_index])
    draft = requirement["draft"] if "draft" in requirement else None
    if type(draft) is str and draft != llm_draft:
        raise InterpretationPlaceholderConsumedError(
            "resolve_interpretation_event: llm_model_choice event draft does not match the node review requirement draft"
        )
    requirement["status"] = "resolved"
    requirement["event_id"] = event_id
    requirement["accepted_value"] = accepted_value
    # Read-side drift guard (_validate_model_choice_review) recomputes
    # stable_hash(options.model) and compares it to this field, so the
    # resolved requirement must carry the hash of the accepted model. The
    # field is named for the prompt-template case but is reused here as the
    # model-choice review's anchor hash (mirroring _resolve_prompt_template_review).
    requirement["resolved_prompt_template_hash"] = model_choice_artifact_hash(accepted_value)
    requirements[matching_index] = requirement

    final_nodes: list[Mapping[str, Any]] = []
    for current_node in state_record.nodes or ():
        if current_node["id"] == affected_node_id:
            patched_node = dict(current_node)
            patched_options = dict(options)
            patched_options[INTERPRETATION_REQUIREMENTS_KEY] = requirements
            patched_options["model"] = accepted_value
            patched_node["options"] = patched_options
            final_nodes.append(patched_node)
        else:
            final_nodes.append(current_node)
    # Model-choice review patches only node options; the sources map is
    # carried forward unchanged. The legacy singular ``source`` column is dead.
    return state_record.sources, final_nodes, None


def _resolve_source_data_contract(
    state_record: CompositionStateRecord,
    *,
    settled_by_opt_out: bool,
    event_id: str,
    affected_node_id: str,
    user_term: str,
    llm_draft: str,
    accepted_value: str,
) -> tuple[CompositionSourcesColumn, Sequence[Mapping[str, Any]] | None, None]:
    """Resolve a ``source_data_contract`` acknowledgement (elspeth-da68332faf).

    Mirrors :func:`_resolve_invented_source` structurally, with two deliberate
    differences rooted in John's rulings:

    * The acknowledged field set is the server-recomputed demand backtrace at
      resolution time — NEVER a field list read from the event or the planner.
      The caller's surfacing-vs-live identity gate has already proven the live
      demand matches what the card showed, so the stamp is exactly what the
      user acknowledged.
    * The requirement row is UPSERTED rather than patched-from-pending: the
      card derives from graph demand (a demand can arise from a node mutation
      long after bind), so a pending row need not pre-exist on the source.

    Resolution stamps the demand into ``schema.guaranteed_fields`` (observed
    mode preserved — participate-but-open), which the source then enforces
    per row: a row without a promised field is rejected like any invalid row
    of that source, and the run goes on (ADR-016).
    """
    reviewed_fields = parse_source_data_contract_accepted_fields(llm_draft)
    source_name = source_name_from_component_id(affected_node_id)
    if source_name is None:
        raise InterpretationNodeMissingError(
            "resolve_interpretation_event: source_data_contract must target a source component "
            f"({SOURCE_COMPONENT_ID!r} or {SOURCE_COMPONENT_ID!r}:<name>)"
        )
    sources_map: CompositionSourcesColumn = _require_mapping(
        state_record.sources,
        message="resolve_interpretation_event: source_data_contract requires a persisted sources mapping",
    )
    source = _require_mapping(
        sources_map[source_name] if source_name in sources_map else None,
        message=f"resolve_interpretation_event: source_data_contract requires persisted source {source_name!r}",
    )
    options = _require_mapping(
        source["options"] if "options" in source else None,
        message="resolve_interpretation_event: source_data_contract requires source.options",
    )
    _same_source_name, demand = _source_data_contract_demand_from_state_record(
        state_record,
        affected_node_id=affected_node_id,
        context="resolve_interpretation_event",
    )
    if reviewed_fields != demand:
        raise InterpretationPlaceholderConsumedError(
            "resolve_interpretation_event: source_data_contract card fields no longer match the current demand"
        )
    stamped_options = stamp_source_options_with_guarantees(options, demand)
    if stamped_options is None:
        raise InterpretationPlaceholderConsumedError(
            f"resolve_interpretation_event: source {source_name!r} schema cannot carry a guarantee stamp "
            "(explicit schema.fields, non-observed mode, or malformed schema block)"
        )

    requirement_row: InterpretationRequirement = {
        "id": f"source-data-contract-{source_name}",
        "kind": InterpretationKind.SOURCE_DATA_CONTRACT.value,
        "user_term": user_term.strip(),
        "status": "resolved",
        "draft": llm_draft,
        "event_id": event_id,
        "accepted_value": accepted_value,
        "accepted_artifact_hash": source_data_contract_artifact_hash(demand),
        "resolved_prompt_template_hash": None,
        "settled_by_opt_out": settled_by_opt_out,
    }
    # Validated accessor, not a hand walk: a malformed persisted row is a
    # Tier-1 audit anomaly and crashes here rather than being coerced.
    parsed_rows = parse_interpretation_requirements(options)
    requirements = list(parsed_rows) if parsed_rows is not None else []
    replaced = False
    for index, existing in enumerate(requirements):
        if InterpretationKind(existing["kind"]) is InterpretationKind.SOURCE_DATA_CONTRACT:
            requirement_row["id"] = existing["id"]
            if "display_title" in existing:
                requirement_row["display_title"] = existing["display_title"]
            requirements[index] = requirement_row
            replaced = True
            break
    if not replaced:
        requirements.append(requirement_row)

    patched_options = dict(stamped_options)
    patched_options[INTERPRETATION_REQUIREMENTS_KEY] = requirements
    patched_source = dict(source)
    patched_source["options"] = patched_options
    # Splice only the acknowledged source back; sibling sources keep their own
    # independent review authority.
    patched_sources: dict[object, object] = dict(sources_map.items())
    patched_sources[source_name] = patched_source
    return patched_sources, state_record.nodes, None


def _pending_interpretation_validation_candidate_digest(
    base_state: CompositionStateRecord,
    data: CompositionStateData,
) -> str:
    """Bind a validation result to the exact repository-created candidate."""
    return stable_hash(
        {
            "base_state_id": str(base_state.id),
            "sources": deep_thaw(data.sources),
            "nodes": deep_thaw(data.nodes),
            "edges": deep_thaw(data.edges),
            "outputs": deep_thaw(data.outputs),
            "metadata": deep_thaw(data.metadata_),
            "composer_meta": deep_thaw(data.composer_meta),
        }
    )


# Runtime-equivalent preflight for interpretation-resolution state writes:
# A fifth frozen content reader is supplied only for inline-marker states.
# Bound at app wiring over ``validate_pipeline`` with the app's settings and
# secret resolver — the sessions layer never imports the execution stack.
class SessionRuntimePreflight(Protocol):
    def __call__(
        self,
        state: CompositionState,
        user_id: str | None,
        session_id: str,
        plugin_snapshot: PluginAvailabilitySnapshot | None,
        blob_get_content: Callable[[UUID], tuple[BlobRecord, bytes]] | None = None,
    ) -> ValidationResult: ...


@final
class _SessionPendingInterpretationValidator:
    """Exact validation capability retaining closed profile facts and preflight evidence."""

    __slots__ = (
        "__expected_anchor",
        "__expected_live",
        "__inline_blob_snapshot",
        "__read_reviewed_state",
        "__runtime_preflight",
        "__session_id",
        "__user_id",
        "__validation_inputs",
    )

    def __init__(
        self,
        *,
        validation_inputs: SessionInterpretationValidationInputs,
        read_reviewed_state: ReviewedStateReader,
        runtime_preflight: SessionRuntimePreflight | None = None,
        inline_blob_snapshot: SessionInlineBlobSnapshot | None = None,
        expected_anchor: CompositionStateRecord | None = None,
        expected_live: CompositionStateRecord | None = None,
        session_id: str,
        user_id: str | None,
    ) -> None:
        if type(validation_inputs) is not SessionInterpretationValidationInputs:
            raise TypeError("pending interpretation validation_inputs must be exact SessionInterpretationValidationInputs")
        if type(session_id) is not str or not session_id:
            raise TypeError("pending interpretation session_id must be a nonblank exact string")
        if user_id is not None and type(user_id) is not str:
            raise TypeError("pending interpretation user_id must be an exact string or None")
        if runtime_preflight is not None and not callable(runtime_preflight):
            raise TypeError("pending interpretation runtime_preflight must be callable")
        self.__validation_inputs = validation_inputs
        self.__read_reviewed_state = read_reviewed_state
        self.__runtime_preflight = runtime_preflight
        self.__inline_blob_snapshot = inline_blob_snapshot
        self.__expected_anchor = expected_anchor
        self.__expected_live = expected_live
        self.__session_id = session_id
        self.__user_id = user_id

    def assert_source_state(self, snapshot: SessionPendingInterpretationSnapshot) -> None:
        """Refuse a candidate derived from different locked state rows.

        The expected pair is the service's STORED preflight read
        (``_preflight_state_pair(graph_review="stored")``): the raw rows the
        inline blob snapshot and validation came from. ``snapshot`` holds the
        coordination repository's raw locked reads (``_verified_state``),
        which never project a committed graph review, so both sides are the
        same kind of record and strict equality proves they are the same rows.
        """
        if self.__expected_anchor is not None and snapshot.anchor_state != self.__expected_anchor:
            raise AuditIntegrityError("pending interpretation anchor changed after inline blob snapshot")
        if self.__expected_live is not None and snapshot.live_state != self.__expected_live:
            raise AuditIntegrityError("pending interpretation live state changed after inline blob snapshot")

    @property
    def inline_blob_snapshot(self) -> SessionInlineBlobSnapshot | None:
        """Expose immutable preflight evidence to the DB-owning repository."""
        return self.__inline_blob_snapshot

    @property
    def read_reviewed_state(self) -> ReviewedStateReader:
        """Expose the reader of committed graph reviews to the DB-owning repository."""
        return self.__read_reviewed_state

    def __call__(
        self,
        candidate: SessionPendingInterpretationValidationCandidate,
    ) -> SessionPendingInterpretationValidationResult:
        if type(candidate) is not SessionPendingInterpretationValidationCandidate:
            raise TypeError("pending interpretation validation candidate must be exact")
        data = candidate.data
        candidate_state = state_from_record(
            replace(
                candidate.base_state,
                source=None,
                sources=data.sources,
                nodes=data.nodes,
                edges=data.edges,
                outputs=data.outputs,
                metadata_=data.metadata_,
                composer_meta=data.composer_meta,
                is_valid=False,
                validation_errors=None,
            )
        )
        validation = validate_composition_state_with_interpretation_inputs(candidate_state, self.__validation_inputs).validation
        messages: tuple[str, ...] = tuple(error.message for error in validation.errors)
        is_valid = validation.is_valid
        # The persisted ``is_valid`` contract is the full runtime-preflight
        # verdict (elspeth-155947ca47): when the authoring gate passes and a
        # runtime preflight is wired, its verdict is merged in so an
        # interpretation-resolution row never claims validity over engine
        # stages the authoring validator cannot see.
        if is_valid and self.__runtime_preflight is not None:
            inline_snapshot = self.__inline_blob_snapshot
            if inline_snapshot is not None:
                if not inline_snapshot.assert_covers(InlinePreflightState.from_composition_state(candidate_state)):
                    raise AuditIntegrityError("pending interpretation candidate introduced an unprepared inline blob marker")
                runtime = self.__runtime_preflight(
                    candidate_state, self.__user_id, self.__session_id, self.__validation_inputs.plugin_snapshot, inline_snapshot.content
                )
            else:
                runtime = self.__runtime_preflight(
                    candidate_state, self.__user_id, self.__session_id, self.__validation_inputs.plugin_snapshot
                )
            if not runtime.is_valid:
                is_valid = False
                messages = (*messages, *(error.message for error in runtime.errors))
        return SessionPendingInterpretationValidationResult(
            candidate_digest=candidate.digest,
            is_valid=is_valid,
            validation_errors=messages or None,
        )


def _pending_validation_error_records(
    validation: SessionPendingInterpretationValidationResult,
) -> tuple[CompositionValidationError, ...] | None:
    """Adapt digest-bound message authority only when preparing persistence."""
    if validation.validation_errors is None:
        return None
    return tuple(CompositionValidationError(message=message, error_code=None, component=None) for message in validation.validation_errors)


@final
@dataclass(frozen=True, slots=True)
class _PreparedPendingInterpretation:
    command: SessionPendingInterpretationCommand
    validator: _SessionPendingInterpretationValidator

    def __post_init__(self) -> None:
        if type(self.command) is not SessionPendingInterpretationCommand:
            raise TypeError("prepared pending interpretation command must be exact")
        if type(self.validator) is not _SessionPendingInterpretationValidator:
            raise TypeError("prepared pending interpretation validator must be exact")


@final
class _SessionPendingInterpretationPlanner:
    """Canonical reconciliation planner; it can request validation but cannot perform DML."""

    @staticmethod
    @trust_boundary(
        tier=3,
        source="composer-authored options retained in the pending interpretation state snapshot",
        source_param="snapshot",
        suppresses=("R1", "R5"),
        invariant="Malformed non-null interpretation requirements raise InterpretationPlaceholderConsumedError before a review decision is produced.",
        test_ref="tests/unit/web/sessions/test_interpretation_trust_boundaries.py::test_pending_interpretation_plan_rejects_malformed_requirements",
        test_fingerprint="587d212c8d829339aa25f3272c58f0e9d45cd95b80a44c0b1f724bc41ae81885",
    )
    def plan(
        command: SessionPendingInterpretationCommand,
        snapshot: SessionPendingInterpretationSnapshot,
        validator: SessionPendingInterpretationValidator,
        *,
        policy: PendingInterpretationPolicy = PendingInterpretationPolicy.RECONCILE,
    ) -> SessionPendingInterpretationDecision:
        if type(policy) is not PendingInterpretationPolicy:
            raise TypeError("pending interpretation policy must be exact")
        if type(validator) is _SessionPendingInterpretationValidator:
            validator.assert_source_state(snapshot)
        event_id = command.event_id
        composition_state_id = command.composition_state_id
        affected_node_id = command.affected_node_id
        tool_call_id = command.tool_call_id
        user_term = command.user_term
        kind = command.kind
        llm_draft = command.llm_draft
        model_identifier = command.model_identifier
        model_version = command.model_version
        provider = command.provider
        composer_skill_hash = command.composer_skill_hash
        now = command.created_at
        sid = str(snapshot.anchor_state.session_id)
        state_record = snapshot.anchor_state
        anchor = StoredDraft(state_record)
        live = anchor.of(snapshot.live_state)
        nodes = state_record.nodes
        sources = state_record.sources
        if kind is InterpretationKind.INVENTED_SOURCE:
            source_name = source_name_from_component_id(affected_node_id)
            if source_name is None:
                raise ValueError(
                    "create_pending_interpretation_event: invented_source must target a source component "
                    f"({SOURCE_COMPONENT_ID!r} or {SOURCE_COMPONENT_ID!r}:<name>), got {affected_node_id!r}"
                )
            source = sources[source_name] if sources is not None and source_name in sources else None
            if type(source) not in (dict, MappingProxyType):
                raise ValueError(f"create_pending_interpretation_event: invented_source requires persisted source {source_name!r}")
            source = cast("Mapping[str, Any]", source)
            source_options = source["options"] if "options" in source else None
            if type(source_options) not in (dict, MappingProxyType):
                raise ValueError(f"create_pending_interpretation_event: invented_source requires source.options.{SOURCE_AUTHORING_KEY}")
            source_options = cast("Mapping[str, Any]", source_options)
            if SOURCE_AUTHORING_KEY not in source_options:
                raise ValueError(f"create_pending_interpretation_event: invented_source requires source.options.{SOURCE_AUTHORING_KEY}")
            source_authoring = source_options[SOURCE_AUTHORING_KEY]
            if type(source_authoring) not in (dict, MappingProxyType):
                raise ValueError(f"create_pending_interpretation_event: source.options.{SOURCE_AUTHORING_KEY} must be a mapping")
            source_authoring = cast("Mapping[str, Any]", source_authoring)
            content_hash = source_authoring["content_hash"] if "content_hash" in source_authoring else None
            if type(content_hash) is not str or not content_hash:
                raise ValueError(
                    f"create_pending_interpretation_event: source.options.{SOURCE_AUTHORING_KEY}.content_hash must be populated"
                )
            try:
                requirements, matching_index = _matching_pending_requirement_index(
                    source_options[INTERPRETATION_REQUIREMENTS_KEY] if INTERPRETATION_REQUIREMENTS_KEY in source_options else None,
                    kind=kind,
                    user_term=user_term,
                    context="create_pending_interpretation_event",
                )
            except InterpretationPlaceholderConsumedError as exc:
                raise InterpretationPlaceholderConsumedError(
                    "create_pending_interpretation_event: source.options.interpretation_requirements "
                    f"must contain exactly one pending {kind.value!r} requirement for {user_term!r}"
                ) from exc
            draft = requirements[matching_index]["draft"] if "draft" in requirements[matching_index] else None
            if type(draft) is not str or draft != llm_draft:
                raise InterpretationDraftMismatchError(
                    "create_pending_interpretation_event: invented_source event draft does not match the source review requirement draft"
                )
        elif kind is InterpretationKind.PIPELINE_DECISION:
            if nodes is None:
                raise ValueError(
                    f"create_pending_interpretation_event: composition state {composition_state_id!s} has no nodes; "
                    f"affected_node_id {affected_node_id!r} is not present"
                )
            node = _find_interpretation_review_node(
                anchor,
                affected_node_id=affected_node_id,
                context="create_pending_interpretation_event",
            )
            options = _require_mapping(
                node["options"] if "options" in node else None,
                message=f"create_pending_interpretation_event: node {affected_node_id!r} options is not a mapping",
            )
            try:
                requirements, matching_index = _matching_pending_requirement_index(
                    options[INTERPRETATION_REQUIREMENTS_KEY] if INTERPRETATION_REQUIREMENTS_KEY in options else None,
                    kind=kind,
                    user_term=user_term,
                    context="create_pending_interpretation_event",
                )
            except InterpretationPlaceholderConsumedError as exc:
                raise InterpretationPlaceholderConsumedError(
                    "create_pending_interpretation_event: node options.interpretation_requirements "
                    f"must contain exactly one pending {kind.value!r} requirement for {user_term!r}"
                ) from exc
            draft = requirements[matching_index]["draft"] if "draft" in requirements[matching_index] else None
            if type(draft) is not str or draft != llm_draft:
                raise InterpretationDraftMismatchError(
                    "create_pending_interpretation_event: pipeline_decision event draft does not match the node review requirement draft"
                )
            _validate_pipeline_decision_semantics_from_state_record(
                anchor,
                affected_node_id=affected_node_id,
                user_term=user_term,
                draft=draft,
                context="create_pending_interpretation_event",
            )
        elif kind is InterpretationKind.SOURCE_DATA_CONTRACT:
            # No staged requirement row participates (the card derives
            # from graph demand). The writer boundary instead proves
            # the draft IS the server-computed canonical card for this
            # state: demand recomputed from the persisted record and
            # the sample header re-read, so a planner-supplied or
            # stale field list is structurally impossible to persist.
            _boundary_source_name, boundary_demand = _source_data_contract_demand_from_state_record(
                state_record,
                affected_node_id=affected_node_id,
                context="create_pending_interpretation_event",
            )
            boundary_state = state_from_committed_record(state_record)
            expected_draft = build_source_data_contract_draft(
                boundary_demand,
                sample_header_for_source(boundary_state.sources[_boundary_source_name]),
            )
            if llm_draft != expected_draft:
                raise InterpretationDraftMismatchError(
                    "create_pending_interpretation_event: source_data_contract event draft does not match "
                    "the server-computed data-contract card for the current state"
                )
        else:
            if nodes is None:
                raise ValueError(
                    f"create_pending_interpretation_event: composition state {composition_state_id!s} has no nodes; "
                    f"affected_node_id {affected_node_id!r} is not present"
                )
            node = _find_llm_transform_node(
                anchor,
                affected_node_id=affected_node_id,
                context="create_pending_interpretation_event",
                model_choice=kind is InterpretationKind.LLM_MODEL_CHOICE,
            )
            options = _require_mapping(
                node["options"],
                message=f"create_pending_interpretation_event: node {affected_node_id!r} options is not a mapping",
            )
            if kind is InterpretationKind.VAGUE_TERM:
                requirements_value = options.get(INTERPRETATION_REQUIREMENTS_KEY)
                has_structured_match = _has_matching_vague_term_requirement(
                    requirements_value,
                    user_term=user_term,
                    context="create_pending_interpretation_event",
                    require_pending=True,
                )
                if has_structured_match:
                    requirements, matching_index = _matching_pending_requirement_index(
                        requirements_value,
                        kind=kind,
                        user_term=user_term,
                        context="create_pending_interpretation_event",
                    )
                    matched_requirement = requirements[matching_index]
                    current_draft = matched_requirement["draft"] if "draft" in matched_requirement else None
                    if type(current_draft) is not str or current_draft != llm_draft:
                        raise InterpretationDraftMismatchError(
                            "create_pending_interpretation_event: vague_term event draft does not match "
                            "the current review requirement draft"
                        )
            elif kind is InterpretationKind.LLM_PROMPT_TEMPLATE:
                prompt_template = options["prompt_template"] if "prompt_template" in options else None
                marker = is_widened_blob_ref(deep_thaw(prompt_template))
                if (
                    type(prompt_template) is not str
                    and multi_query_prompt_surface_from_options(options) is None
                    and (marker is None or marker.mode != "inline_content")
                ):
                    raise ValueError(
                        f"create_pending_interpretation_event: node {affected_node_id!r} options.prompt_template is not a string"
                    )
                # The review draft is the one derivation the auto-stager uses:
                # the prompt SURFACE for a multi-query node (the node-level
                # template alone may never be sent), ``prompt_template``
                # bounded for display otherwise.
                if llm_draft != prompt_review_draft_from_options(options):
                    raise InterpretationDraftMismatchError(
                        "create_pending_interpretation_event: llm_prompt_template event draft must match the current prompt review draft"
                    )
                try:
                    _matching_pending_requirement_index(
                        options[INTERPRETATION_REQUIREMENTS_KEY] if INTERPRETATION_REQUIREMENTS_KEY in options else None,
                        kind=kind,
                        user_term=user_term,
                        context="create_pending_interpretation_event",
                    )
                except InterpretationPlaceholderConsumedError as exc:
                    raise InterpretationPlaceholderConsumedError(
                        "create_pending_interpretation_event: node options.interpretation_requirements "
                        f"must contain exactly one pending {kind.value!r} requirement for {user_term!r}"
                    ) from exc

        surfacing_identity = _reviewed_content_identity(
            anchor,
            kind=kind,
            affected_node_id=affected_node_id,
            user_term=user_term,
            context="create_pending_interpretation_event",
        )
        live_state = snapshot.live_state
        try:
            current_identity = _reviewed_content_identity(
                live,
                kind=kind,
                affected_node_id=affected_node_id,
                user_term=user_term,
                context="create_pending_interpretation_event",
            )
        except InterpretationResolveError:
            # A newer durable state can remove or structurally consume this
            # review site while an older surfacer waits for the session lock.
            # The stale call must not mint a card, but it still owns
            # reconciliation of any card for the historical site.
            stale = tuple(
                site.event.id
                for site in snapshot.pending_sites
                if type(site.event.user_term) is str and site.event.user_term.strip() == user_term.strip()
            )
            if not stale:
                # The state-commit supersession sweep may have already retired
                # this site's card in the commit that extinguished it. Return
                # that terminal row for the same reason the supersede arm below
                # returns one: a successful state commit's advisory surfacer
                # must not turn into an error response.
                for superseded_event in snapshot.superseded_events:
                    superseded_term = superseded_event.user_term
                    if type(superseded_term) is str and superseded_term.strip() == user_term.strip():
                        return SessionPendingInterpretationDecision(result_event_id=superseded_event.id)
                raise
            return SessionPendingInterpretationDecision(
                result_event_id=stale[0],
                superseded_event_ids=stale,
            )

        # Some reviews keep their card in a session that asks for none; they
        # stay pending until a person decides (``review_follows_opt_out``).
        review_disabled = snapshot.review_disabled and review_follows_opt_out(
            live_state, node_id=affected_node_id, kind=kind, user_term=user_term
        )
        matching_event_id: UUID | None = None
        rows_to_supersede: list[UUID] = []
        for site in snapshot.pending_sites:
            pending_user_term = site.event.user_term
            if type(pending_user_term) is not str:
                raise AuditIntegrityError("create_pending_interpretation_event: pending review has malformed user_term")
            if pending_user_term.strip() != user_term.strip():
                continue
            if site.surfacing_state is None:
                raise AuditIntegrityError("create_pending_interpretation_event: pending review has no same-session surfacing state")
            pending_identity = _reviewed_content_identity(
                live.of(site.surfacing_state),
                kind=kind,
                affected_node_id=affected_node_id,
                user_term=pending_user_term,
                context="create_pending_interpretation_event",
            )
            if kind is InterpretationKind.SOURCE_DATA_CONTRACT:
                pending_draft = site.event.llm_draft
                if type(pending_draft) is not str:
                    raise AuditIntegrityError("create_pending_interpretation_event: pending source_data_contract review has no draft")
                pending_fields = parse_source_data_contract_accepted_fields(pending_draft)
                _pending_source_name, pending_demand = _source_data_contract_demand_from_state_record(
                    site.surfacing_state,
                    affected_node_id=affected_node_id,
                    context="create_pending_interpretation_event",
                )
                if pending_fields != pending_demand:
                    raise AuditIntegrityError(
                        "create_pending_interpretation_event: pending source_data_contract review draft disagrees "
                        "with its immutable surfacing-state demand"
                    )
            if (
                policy is PendingInterpretationPolicy.RECONCILE
                and not review_disabled
                and matching_event_id is None
                and pending_identity == current_identity
                # Same requirement anchor, but the card's stored file snapshot
                # shows a surface that no longer runs: superseded and re-issued.
                and not site.file_snapshot_stale
            ):
                matching_event_id = site.event.id
            else:
                rows_to_supersede.append(site.event.id)
        if matching_event_id is None and surfacing_identity != current_identity:
            raise InterpretationPlaceholderConsumedError(
                "create_pending_interpretation_event: reviewed content no longer matches the current composition state"
            )
        if matching_event_id is not None:
            return SessionPendingInterpretationDecision(
                result_event_id=matching_event_id,
                superseded_event_ids=tuple(rows_to_supersede),
            )

        if not review_disabled:
            return SessionPendingInterpretationDecision(
                result_event_id=event_id,
                superseded_event_ids=tuple(rows_to_supersede),
                insert_event=True,
                choice=InterpretationChoice.PENDING,
                interpretation_source=InterpretationSource.USER_APPROVED,
            )

        domain_dict = _interpretation_hash_domain_v2(
            session_id=sid,
            composition_state_id=str(composition_state_id),
            affected_node_id=affected_node_id,
            tool_call_id=tool_call_id,
            user_term=user_term,
            kind=kind.value,
            llm_draft=llm_draft,
            accepted_value=llm_draft,
            actor="composer-llm",
            model_identifier=model_identifier,
            model_version=model_version,
            provider=provider,
            composer_skill_hash=composer_skill_hash,
            context="create_pending_interpretation_event",
        )
        resolved_hash: str | None
        final_nodes: Sequence[Mapping[str, Any]] | None
        if kind is InterpretationKind.VAGUE_TERM:
            final_sources, final_nodes, resolved_hash = _resolve_vague_term(
                live,
                surfacing=live,
                event_id=str(event_id),
                affected_node_id=affected_node_id,
                user_term=user_term,
                llm_draft=llm_draft,
                accepted_value=llm_draft,
            )
        elif kind is InterpretationKind.LLM_PROMPT_TEMPLATE:
            final_sources, final_nodes, resolved_hash = _resolve_prompt_template_review(
                live,
                event_id=str(event_id),
                affected_node_id=affected_node_id,
                user_term=user_term,
                accepted_value=llm_draft,
                surfacing_structure_hash=_surfacing_prompt_structure_hash(
                    live_state,
                    affected_node_id=affected_node_id,
                ),
            )
        elif kind is InterpretationKind.INVENTED_SOURCE:
            final_sources, final_nodes, resolved_hash = _resolve_invented_source(
                live_state,
                event_id=str(event_id),
                affected_node_id=affected_node_id,
                user_term=user_term,
                llm_draft=llm_draft,
                accepted_value=llm_draft,
            )
        elif kind is InterpretationKind.SOURCE_DATA_CONTRACT:
            final_sources, final_nodes, resolved_hash = _resolve_source_data_contract(
                live_state,
                settled_by_opt_out=True,
                event_id=str(event_id),
                affected_node_id=affected_node_id,
                user_term=user_term,
                llm_draft=llm_draft,
                accepted_value=llm_draft,
            )
        elif kind is InterpretationKind.PIPELINE_DECISION:
            final_sources, final_nodes, resolved_hash = _resolve_pipeline_decision_review(
                live,
                event_id=str(event_id),
                affected_node_id=affected_node_id,
                user_term=user_term,
                llm_draft=llm_draft,
                accepted_value=llm_draft,
            )
        elif kind is InterpretationKind.LLM_MODEL_CHOICE:
            final_sources, final_nodes, resolved_hash = _resolve_model_choice_review(
                live,
                event_id=str(event_id),
                affected_node_id=affected_node_id,
                user_term=user_term,
                llm_draft=llm_draft,
                accepted_value=llm_draft,
            )
        else:  # pragma: no cover - closed enum
            raise AssertionError(f"unhandled InterpretationKind {kind!r}")
        reviewed_live_state = snapshot.reviewed_live_state
        if reviewed_live_state is None:
            raise AuditIntegrityError("a review decided without the user needs the reviewed session head")
        patched_state = CompositionStateData(
            sources=final_sources,
            nodes=final_nodes,
            edges=live_state.edges,
            outputs=live_state.outputs,
            metadata_=live_state.metadata_,
            is_valid=False,
            validation_errors=None,
            composer_meta=merge_implicit_decisions_meta(
                reviewed_live_state.composer_meta,
                state_from_record(replace(live_state, source=None, sources=final_sources, nodes=final_nodes)),
            )
            if kind is InterpretationKind.SOURCE_DATA_CONTRACT
            else reviewed_live_state.composer_meta,
        )
        candidate = SessionPendingInterpretationValidationCandidate(
            digest=_pending_interpretation_validation_candidate_digest(live_state, patched_state),
            base_state=live_state,
            data=patched_state,
        )
        validation = validator(candidate)
        if type(validation) is not SessionPendingInterpretationValidationResult or validation.candidate_digest != candidate.digest:
            raise AuditIntegrityError("pending interpretation validation result is not bound to its candidate")
        patched_state = replace(
            patched_state,
            is_valid=validation.is_valid,
            validation_errors=_pending_validation_error_records(validation),
        )
        return SessionPendingInterpretationDecision(
            result_event_id=event_id,
            superseded_event_ids=tuple(rows_to_supersede),
            insert_event=True,
            choice=InterpretationChoice.OPTED_OUT,
            accepted_value=llm_draft,
            resolved_at=now,
            arguments_hash=stable_hash(domain_dict),
            hash_domain_version="v2",
            interpretation_source=InterpretationSource.AUTO_INTERPRETED_OPT_OUT,
            approved_prompt_artifact_hash=(
                resolved_hash if kind in (InterpretationKind.LLM_PROMPT_TEMPLATE, InterpretationKind.VAGUE_TERM) else None
            ),
            ensure_opt_out_marker=True,
            appended_state=SessionCompositionStateCreation(
                id=uuid.uuid4(),
                data=patched_state,
                provenance="interpretation_resolve",
                created_at=now,
                derived_from_state_id=live_state.id,
            ),
        )
