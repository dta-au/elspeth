from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Sequence
from dataclasses import replace
from typing import Annotated, Literal, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, field_validator
from sqlalchemy import Dialect

from elspeth.contracts import errors as contract_errors
from elspeth.contracts.blobs import ALLOWED_MIME_TYPES, BlobRecord
from elspeth.contracts.blobs_inline import (
    INLINE_BLOB_NOT_TEXT_CODE,
    INLINE_BLOB_NOT_TEXT_REPAIR,
    BlobInlineRef,
    ContentEncoding,
    inline_blob_total_refusal,
)
from elspeth.contracts.composer_interpretation import InterpretationKind, InterpretationSurfaceOrigin
from elspeth.contracts.enums import is_llm_authored_creation_modality
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.secrets import DeferredSecretValueValidation, WebSecretResolver
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationKind
from elspeth.contracts.trust_boundary import observation_boundary, trust_boundary
from elspeth.core.secrets import collect_credential_field_violations
from elspeth.plugins.sources.blob_rows import BlobRowsSourceConfig
from elspeth.web.async_workers import run_sync_in_worker
from elspeth.web.blobs.protocol import BlobNotFoundError, BlobServiceProtocol
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.catalog.schemas import PluginKind
from elspeth.web.compartments import CompositionIngressRecord, compartment_ingress_record, compartment_marking_header
from elspeth.web.composer.graph_recovery import checkpoint_identity_problems, qualify_editable_checkpoint
from elspeth.web.composer.inline_prompt_limit import INLINE_PROMPT_MAX_CHARACTERS, INLINE_PROMPT_MAX_WORDS, new_long_inline_prompt
from elspeth.web.composer.invariants import InvariantError
from elspeth.web.composer.no_tool_policy import is_pending_interpretation_handoff
from elspeth.web.composer.protocol import SOURCE_TEXT_EXPECTATION
from elspeth.web.composer.reviewed_source_authority import _canonical_blob_id
from elspeth.web.composer.state import (
    CompositionRestoreError,
    CompositionState,
    NodeSpec,
    OutputSpec,
    SourceSpec,
    llm_common_prompt_supplied,
    llm_queries_without_own_prompt,
    llm_system_prompt_supplied,
)
from elspeth.web.composer.tools import sources as source_tools
from elspeth.web.composer.tools._common import _options_with_default_prompt_template_review
from elspeth.web.composer.tools.blobs import (
    InlineContentMarker,
    _apply_inline_blob_marker,
    _file_inject_blob_binding_error,
    _inline_content_marker_blob_ids,
    _llm_authored_prompt_surface_error,
    _structured_prompt_template_refusal,
    prompt_file_size_error,
)
from elspeth.web.composer.tools.sources import SourceBlobRowsEntry
from elspeth.web.composer.yaml_generator import (
    PUBLIC_EXPORT_REDACTED_NODE_MARKER_PREFIX,
    PUBLIC_EXPORT_REDACTED_OUTPUT_MARKER_PREFIX,
    PUBLIC_EXPORT_REDACTED_SOURCE_MARKER_PREFIX,
    public_export_notice,
)
from elspeth.web.composer.yaml_importer import (
    MAX_RUNTIME_YAML_IMPORT_CHARS,
    RuntimeYamlImportError,
    composition_state_from_runtime_yaml,
)
from elspeth.web.composer_metadata import LibraryForkFacts, SharedImportFacts
from elspeth.web.composer_metadata import SharedImportFile as SharedImportFile
from elspeth.web.coordination.composer_progress_authority import (
    ComposerProgressIdentityInactive,
    ComposerProgressSessionUnavailable,
)
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.credential_guard import require_no_credential_material_in_state
from elspeth.web.execution._validation_materialization import (
    FILE_INJECT_ENTRY_RENAME_CONSEQUENCE,
    file_inject_state_refusals,
    llm_prompt_file_scalar_field,
    llm_prompt_surface_field,
)
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    INTERPRETATION_REVIEW_PENDING_CODE,
    InconsistentSessionDataError,
    InterpretationReviewCapacityError,
    InterpretationReviewIntegrityError,
    InterpretationReviewSite,
    _is_inline_prompt_blob,
    _source_authoring_metadata,
    composer_pipeline_decision_user_term_error,
    parse_interpretation_requirements,
    refuse_unregistered_stored_decision_reviews,
    stored_decision_review_refs,
    with_prompt_shield_reviews,
)
from elspeth.web.paths import (
    MAX_SESSION_RELATIVE_PATH_CHARS,
    SINK_LOCAL_PATH_OPTION_KEYS,
    SOURCE_LOCAL_PATH_OPTION_KEYS,
    SessionFolder,
    allowed_sink_directories,
    allowed_source_directories,
    managed_blob_directory,
    normalise_session_relative_path,
    resolve_data_path,
    resolve_sink_data_path,
    session_folder_path,
)
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot, PluginId, PluginUnavailableReason
from elspeth.web.secrets.ref_policy import allowed_secret_ref_fields
from elspeth.web.sessions.converters import preview_stored_graph
from elspeth.web.sessions.graph_recovery import GraphRecoveryTargetUnavailable, UnreadableCheckpoint, require_editable_stored_graph
from elspeth.web.sessions.http_group_reduction import (
    http_route_template,
    preserve_http_exception_context,
    reduce_for_http,
    route_session_operation,
)
from elspeth.web.sessions.inline_blob_preflight import (
    InlinePreflightState,
    inline_blob_refs,
    malformed_inline_blob_marker_paths,
    prepare_session_inline_blob_snapshot,
)
from elspeth.web.sessions.operation_receipts import operation_receipt_response_hash
from elspeth.web.sessions.prompt_file_review import PromptFileReviewStale, _surface_slots, prompt_file_binding_paths
from elspeth.web.sessions.protocol import (
    CompositionStateNotFoundError,
    CompositionStateRecord,
    OperationReceiptResult,
    OperationReceiptSettlementConflictError,
    PromptFileTooLargeError,
    SessionRecord,
    StateRevertReceiptResult,
    UnavailableCompositionStateVersion,
)
from elspeth.web.sessions.routes.operation_receipts import (
    OperationReceiptExpired,
    OperationReceiptLease,
    operation_receipt_lease_guard,
    raise_operation_receipt_failure,
    reserve_or_replay_operation_receipt,
)
from elspeth.web.sessions.schemas import (
    CompositionHeadResponse,
    CompositionStateVersionResponse,
    UnavailableCompositionStateVersionResponse,
)
from elspeth.web.sessions.validation_milestone import is_validation_milestone
from elspeth.web.validation import reject_credential_material

from .._helpers import (
    UTC,
    UUID,
    Any,
    APIRouter,
    ComposerPreferencesResponse,
    ComposerProgressSnapshot,
    CompositionStateResponse,
    Depends,
    GraphValidationError,
    HTTPException,
    Mapping,
    PluginConfigError,
    PluginNotFoundError,
    Query,
    Request,
    RevertStateRequest,
    SessionServiceProtocol,
    SessionsTelemetry,
    UpdateComposerPreferencesRequest,
    UserIdentity,
    ValidationResult,
    _composer_preferences_response,
    _get_composer_progress_registry,
    _get_session_compose_lock_registry,
    _log_last_resort_diagnostic,
    _record_composer_runtime_preflight_telemetry,
    _request_plugin_policy_context,
    _runtime_preflight_for_state,
    _state_data_from_composer_state,
    _state_from_record,
    _state_response,
    _unavailable_graph,
    _validation_entry_responses,
    _verify_session_ownership,
    datetime,
    generate_public_yaml,
    merge_composer_meta_updates,
    record_session_completed,
    record_session_switched,
    require_pipeline_user,
    slog,
)

router = APIRouter()


class LibraryForkMetaUpdates(TypedDict):
    library_fork: LibraryForkFacts


class SharedImportMetaUpdates(TypedDict):
    shared_import: SharedImportFacts


ComposerSeedMetaUpdates = LibraryForkMetaUpdates | SharedImportMetaUpdates


class SeedIngressUpdate(TypedDict):
    """The origin of an imported draft's text, after the facts of a fork or of a shared import; never both."""

    library_fork: NotRequired[LibraryForkFacts]
    shared_import: NotRequired[SharedImportFacts]
    ingress: CompositionIngressRecord


async def _surface_reverted_interpretation_reviews(
    service: SessionServiceProtocol,
    *,
    session_id: UUID,
    state_record: CompositionStateRecord,
    method: str = "POST",
    route: str | None = None,
) -> None:
    """Repair review-card debt for a fresh or replayed revert result."""
    from elspeth.web.composer.interpretation_surfacing import (
        has_pending_interpretation_review_surfacing_debt,
        surface_pending_interpretation_reviews_for_state,
    )

    state = _state_from_record(state_record)
    # Refuse unregistered decision terms before computing review debt or writing a card.
    refuse_unregistered_stored_decision_reviews(state)
    if not await has_pending_interpretation_review_surfacing_debt(
        state,
        sessions_service=service,
        session_id=str(session_id),
        current_state_id=str(state_record.id),
    ):
        return

    # The replay joiner released the operation's session lease before this
    # post-verification repair runs, and the settling caller's receipt lease
    # guard has already closed by the time it reaches here, so the repair
    # writes hold their own short COMPOSE authority (fenced by analogy with
    # the settling attempt).
    async with route_session_operation(
        await SessionOperationLease.acquire(
            service.session_operation_authority,
            session_id=session_id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        ),
        method=method,
        route=route,
    ) as repair_lease:
        await surface_pending_interpretation_reviews_for_state(
            state,
            sessions_service=service,
            session_id=str(session_id),
            current_state_id=str(state_record.id),
            # A revert or a copied session consults no LLM: the origin names the
            # server's own pass and the LLM provenance stays empty.
            surface_origin=InterpretationSurfaceOrigin.STATE_REVERT,
            model_identifier=None,
            model_version=None,
            provider=None,
            composer_skill_hash=None,
            only_missing_evidence=True,
            session_operation_context=repair_lease.context,
        )


async def open_cards_of_a_copied_session(service: SessionServiceProtocol, *, session_id: UUID, method: str, route: str | None) -> None:
    """Open the cards that a fork's copied draft still needs. The fork is committed, so a failure here only logs."""
    try:
        head = await service.get_current_state(session_id)
        if head is not None:
            await _surface_reverted_interpretation_reviews(service, session_id=session_id, state_record=head, method=method, route=route)
    except contract_errors.TIER_1_ERRORS:
        raise
    except Exception as failure:
        slog.warning("session.fork_review_surfacing_failed", session_id=str(session_id), exc_class=type(failure).__name__)


def _composition_plugin_policy_findings(
    state: CompositionState,
    catalog: PolicyCatalogView,
) -> list[tuple[str, str, PluginUnavailableReason]]:
    """Return closed current-policy findings without fetching plugin schemas."""
    components: list[tuple[str, PluginKind, str]] = [
        *((name, "source", source.plugin) for name, source in state.sources.items()),
        *((node.id, "transform", node.plugin) for node in state.nodes if node.plugin is not None),
        *((output.name, "sink", output.plugin) for output in state.outputs),
    ]
    findings: list[tuple[str, str, PluginUnavailableReason]] = []
    for component_id, kind, plugin_name in components:
        try:
            plugin_id = PluginId(kind, plugin_name)
        except ValueError:
            findings.append((component_id, f"{kind}:{plugin_name}", PluginUnavailableReason.NOT_INSTALLED))
            continue
        reason = catalog.unavailable_reason(plugin_id)
        if reason is not None:
            findings.append((component_id, str(plugin_id), reason))
    return findings


def _reject_imported_plugin_policy(
    state: CompositionState,
    catalog: PolicyCatalogView,
    snapshot: PluginAvailabilitySnapshot,
) -> None:
    findings = _composition_plugin_policy_findings(state, catalog)
    if not findings:
        return
    component_id, plugin_id, reason = findings[0]
    raise HTTPException(
        status_code=422,
        detail={
            "error_code": reason.value,
            "component_id": component_id,
            "plugin_id": plugin_id,
            "snapshot_fingerprint": snapshot.snapshot_hash,
        },
    )


def _reject_imported_protection_route(state: CompositionState, catalog: PolicyCatalogView) -> None:
    """Refuse a protection route before imported state can be stored."""

    error = next(
        (
            entry
            for entry in catalog.validate_composition_state(state).validation.errors
            if entry.error_code == "content_protection_error_route_shares_output"
        ),
        None,
    )
    if error is None:
        return
    raise HTTPException(
        status_code=422,
        detail={
            "error_code": "content_protection_error_route_shares_output",
            "component_id": error.component,
            "message": error.message,
        },
    )


class StateYamlRedaction(TypedDict):
    """Structured account of the public export's custody redaction.

    Mirrors the YAML header comment (``public_export_redaction_header``):
    the export is deliberately redacted — this names exactly what was
    stripped and how to re-bind it, instead of presenting the not-runnable
    YAML bare (elspeth-06f92da0d9). Names only, never blob UUIDs: the
    scrub ruling (2304d57fb, ``test_yaml_response_omits_source_blob_``
    ``identity_sidecar``) forbids blob identity beside the scrubbed YAML,
    which is why ``blob_linked_sources`` carries the sources whose
    verified blob linkage was stripped rather than the ids themselves.
    All three option lists include the paths of removed file markers.
    """

    stripped_source_options: dict[str, list[str]]
    stripped_node_options: dict[str, list[str]]
    stripped_output_options: dict[str, list[str]]
    blob_linked_sources: list[str]
    rebind_guidance: str


class StateYamlResponse(TypedDict):
    yaml: str
    # Omitted when the public projection stripped nothing.
    redaction: NotRequired[StateYamlRedaction]


class InlineBlobBindingRequest(BaseModel):
    """One file to re-attach as an inline-content marker at a field path."""

    model_config = ConfigDict(extra="forbid")

    blob_id: str
    encoding: ContentEncoding = "utf-8"


class SourceBlobRowsBindingRequest(BaseModel):
    """The files of one ``blob_rows`` source, in row order."""

    model_config = ConfigDict(extra="forbid")

    blob_ids: list[str] = Field(min_length=1)


class SinkPathBindingRequest(BaseModel):
    """A sink path to author below one of the target session's own folders."""

    model_config = ConfigDict(extra="forbid")

    folder: SessionFolder
    relative_path: str = Field(max_length=MAX_SESSION_RELATIVE_PATH_CHARS)

    # The bound path is written into the state after the imported YAML's
    # credential guard has run, so it needs its own.
    @field_validator("relative_path")
    @classmethod
    def _reject_credential_relative_path(cls, value: str) -> str:
        reject_credential_material(value)
        return value


class ImportStateYamlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    yaml: str = Field(min_length=1, max_length=MAX_RUNTIME_YAML_IMPORT_CHARS)
    source_blob_ids: dict[str, str] | None = None
    # Key: canonical inline-ref field path (``source:<name>.options.<f>...``,
    # ``node:<id>.options...`` or ``output:<name>.options...``).
    inline_blob_bindings: dict[str, InlineBlobBindingRequest] | None = None
    # Key: source name.
    source_blob_rows: dict[str, SourceBlobRowsBindingRequest] | None = None
    # Key: output name -> sink path option key (``path``/``file``/``persist_directory``).
    sink_path_bindings: dict[str, dict[str, SinkPathBindingRequest]] | None = None
    # Queries of a step whose export left files out that are meant to use the
    # step's common prompt: field paths as in ``inline_blob_bindings``. This
    # only answers the import's question; nothing of it is stored.
    common_prompt_queries: frozenset[str] = frozenset()


class SeedCompositionStateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: dict[str, Any]


@trust_boundary(
    tier=3,
    source="web-authored source options from a pasted/seeded composition state",
    source_param="options",
    suppresses=("R1", "R5"),
    invariant=(
        "missing or non-string path values are skipped (False); a hostile string value "
        "raises ValueError from path resolution rather than being coerced"
    ),
    test_ref="tests/unit/web/sessions/routes/composer/test_state_boundaries.py::test_source_options_reference_blob_storage_raises_on_nul_byte_path",
    test_fingerprint="b8fe8c2cfa05ee4a2ab7637e8c981a22226fee2b38657b770c649d13e96310ac",
)
def _source_options_reference_blob_storage(options: Mapping[str, Any], *, data_dir: str) -> bool:
    blob_root = managed_blob_directory(data_dir)
    for key in SOURCE_LOCAL_PATH_OPTION_KEYS:
        value = options.get(key)
        if not isinstance(value, str):
            continue
        resolved = resolve_data_path(value, data_dir)
        if resolved.is_relative_to(blob_root):
            return True
    return False


def _unusable_source_path(source_name: str) -> HTTPException:
    return HTTPException(status_code=400, detail=f"Source '{source_name}' has a path that no file can have.")


# Exporter-authored marker line (see yaml_generator's
# PUBLIC_EXPORT_REDACTED_SOURCE_MARKER_PREFIX — the prefix bytes are the
# shared authority). Source names are runtime-valid component ids, so the
# bounded \S{1,64} capture admits every legitimate name and nothing
# multi-token; anything else in the pasted text is ignored.
_REDACTED_SOURCE_MARKER_RE = re.compile(
    # An options= line asks for inline files, never for the source's data.
    "^" + re.escape(PUBLIC_EXPORT_REDACTED_SOURCE_MARKER_PREFIX) + r"(\S{1,64}) stripped=[\w,-]+[ \t\r]*$",
    re.MULTILINE,
)


def _redaction_marker_source_names(yaml_text: str) -> frozenset[str]:
    """Source names the pasted document's own export marker declares redacted.

    Tier-3 parse of untrusted pasted text, scoped to the exact marker lines
    ELSPETH's public exporter emits. A document with no marker (hand-written
    YAML, hand-stripped marker) yields the empty set and the import falls
    back to the pre-existing behaviour: the strict preflight refuses the
    degraded state and it persists ``is_valid=False``.
    """
    return frozenset(_REDACTED_SOURCE_MARKER_RE.findall(yaml_text))


_FILE_MARKER_KINDS = {
    PUBLIC_EXPORT_REDACTED_NODE_MARKER_PREFIX: "node",
    PUBLIC_EXPORT_REDACTED_SOURCE_MARKER_PREFIX: "source",
    PUBLIC_EXPORT_REDACTED_OUTPUT_MARKER_PREFIX: "output",
}
_FILE_MARKER_RE = re.compile(
    "^(" + "|".join(map(re.escape, _FILE_MARKER_KINDS)) + r")(\S{1,64}) stripped=[a-z,-]+(?: options=(.*))?[ \t\r]*$",
    re.MULTILINE,
)
_EXPORTED_LIST_POSITION_RE = re.compile(r"\[(\d+)\]")

IMPORT_PROMPT_FILES_MISSING_CODE = "import_prompt_files_missing"


@observation_boundary(
    tier=3,
    source="pasted runtime YAML text carrying the public exporter's comment lines",
    source_param="yaml_text",
    suppresses=("R5",),
    invariant=(
        "returns, for each component a file marker names, the option paths its lines list, or None when one of them lists none "
        "or its list is not a JSON list of strings, and what is wrong with each such list; text without marker lines yields "
        "empty mappings; never raises"
    ),
)
def _redaction_marker_options(yaml_text: str) -> tuple[dict[str, frozenset[str] | None], dict[str, str]]:
    """File options by the component prefix used in inline_blob_bindings.

    ``None`` means that the line does not say which options. Paths are returned
    in the form ``inline_blob_bindings`` uses: list positions between dots.
    A damaged list does not say it either, and the second mapping names the damage.
    """
    marked: dict[str, frozenset[str] | None] = {}
    damaged: dict[str, str] = {}
    for prefix, name, listed in (match.groups() for match in _FILE_MARKER_RE.finditer(yaml_text)):
        kind = _FILE_MARKER_KINDS[prefix]
        if kind != "node" and listed is None:
            continue  # Top-level storage notice.
        component = f"{kind}:{name}"
        options: frozenset[str] | None = None
        if listed is not None:
            try:
                parsed = json.loads(listed)
            except (ValueError, RecursionError):
                parsed = None
            if not isinstance(parsed, list) or not parsed:
                damaged[component] = "invalid options list"
            elif wrong := [str(index) for index, path in enumerate(parsed, start=1) if not isinstance(path, str)]:
                damaged[component] = f"invalid options entry {wrong[0]}"
            else:
                options = frozenset(_EXPORTED_LIST_POSITION_RE.sub(r".\1", path) for path in parsed)
        earlier = marked.get(component, frozenset())
        marked[component] = None if options is None or earlier is None else earlier | options
    return marked, damaged


class ImportMissingSource(BaseModel):
    """A source the import refuses until it gets an uploaded file."""

    name: str
    # ``file``: one id in ``source_blob_ids``; ``files``: a list in ``source_blob_rows``.
    takes: Literal["file", "files"]
    # The path the YAML still holds, if any, so that the user recognises the file.
    path: str | None


class ImportMissingPrompt(BaseModel):
    """A file option grouped by step id or by the source or output label."""

    step: str
    field_path: str
    role: Literal["query", "common", "system", "other"]
    # The query's or the option's own name.
    name: str
    # A query of a step that has a common prompt: the import refuses it until it is answered.
    has_common_prompt: bool
    # False for a common prompt that no query needs.
    needed: bool


class ImportMissingOutput(BaseModel):
    """An output without the path its plugin requires, bound through ``sink_path_bindings``."""

    name: str
    option: str


class ImportMissingFilesResponse(BaseModel):
    """What a YAML document lacks before it can be imported and run in this session."""

    sources: list[ImportMissingSource]
    prompts: list[ImportMissingPrompt]
    outputs: list[ImportMissingOutput]
    # A prompt question cannot account for files the marker did not name.
    steps_without_names: list[str]


def _has_option_at(spec: SourceSpec | NodeSpec | OutputSpec, option_path: str) -> bool:
    """Whether a dotted option path holds a non-null value."""
    value: object = spec.options
    for part in option_path.split("."):
        if isinstance(value, Mapping):
            value = value[part] if part in value else None
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)) and part.isdecimal() and int(part) < len(value):
            value = value[int(part)]
        else:
            return False
    return value is not None


def _step_missing_prompts(node: NodeSpec, lost: frozenset[str] | None) -> list[ImportMissingPrompt]:
    """The options of one step that hold nothing and, by the export's comment line, may have held a file.

    ``lost`` is ``None`` when the line names the step only: then every prompt
    of an LLM step without text counts, and other steps yield nothing. The one
    answer for the check before an import and for the refusal during it.
    """

    def missing(option_path: str, role: Literal["query", "common", "system", "other"], name: str, needed: bool) -> ImportMissingPrompt:
        return ImportMissingPrompt(
            step=node.id,
            field_path=f"node:{node.id}.options.{option_path}",
            role=role,
            name=name,
            has_common_prompt=role == "query" and llm_common_prompt_supplied(node.options),
            needed=needed,
        )

    found: list[ImportMissingPrompt] = []
    prompt_paths: set[str] = set()
    if node.plugin == "llm":
        unprompted = llm_queries_without_own_prompt(node.options)
        if lost is not None:
            # A renamed or removed query leaves its file unaccounted for. Ask about every
            # query without a prompt of its own, keeping the other files on the same line.
            stale = {path for path in lost if path.startswith("queries.") and not _has_option_at(node, path.rpartition(".")[0])}
            if stale:
                lost = (lost - stale).union(path for path, _label in unprompted)
        prompt_paths = {"system_prompt", "prompt_template", *(option_path for option_path, _label in unprompted)}
        may_be_lost = prompt_paths if lost is None else prompt_paths & lost
        if "system_prompt" in may_be_lost and not llm_system_prompt_supplied(node):
            found.append(missing("system_prompt", "system", "system_prompt", True))
        if "prompt_template" in may_be_lost and not llm_common_prompt_supplied(node.options):
            has_queries = _has_option_at(node, "queries")
            every_query_has_its_own = all(option_path in may_be_lost for option_path, _label in unprompted)
            found.append(missing("prompt_template", "common", "prompt_template", not (has_queries and every_query_has_its_own)))
        found.extend(missing(option_path, "query", label, True) for option_path, label in unprompted if option_path in may_be_lost)
    for option_path in sorted((lost or frozenset()) - prompt_paths):
        if not _has_option_at(node, option_path):
            found.append(missing(option_path, "other", option_path, True))
    return found


def _source_lacks_its_file(state: CompositionState, source_name: str, *, yaml_text: str, data_dir: str, session_id: str) -> bool:
    """Whether the import would refuse this source for want of a file: the import's own guards are asked."""
    alone = replace(state, sources={source_name: state.sources[source_name]})
    try:
        _reject_redacted_sources_without_rebind(alone, yaml_text=yaml_text)
        _reject_unbound_blob_storage_sources(alone, data_dir=data_dir)
        _reject_disallowed_source_paths(alone, data_dir=data_dir, session_id=session_id)
    except HTTPException:
        return True
    return False


def _source_path_text(source: SourceSpec) -> str | None:
    values = (source.options[key] for key in SOURCE_LOCAL_PATH_OPTION_KEYS if key in source.options)
    return next((value for value in values if isinstance(value, str) and value.strip()), None)


def _outputs_without_path(state: CompositionState, catalog: PolicyCatalogView) -> list[ImportMissingOutput]:
    """Outputs that lack a path option their plugin's own schema requires."""
    found: list[ImportMissingOutput] = []
    for output in state.outputs:
        schema = catalog.get_schema("sink", output.plugin).json_schema
        required = schema["required"] if "required" in schema else ()
        found.extend(
            ImportMissingOutput(name=output.name, option=option)
            for option in SINK_LOCAL_PATH_OPTION_KEYS
            if option in required and not _has_option_at(output, option)
        )
    return found


def _files_missing_from_import(
    state: CompositionState, *, yaml_text: str, catalog: PolicyCatalogView, data_dir: str, session_id: str
) -> ImportMissingFilesResponse:
    marked, damaged = _checked_marker_options(state, yaml_text)
    prompts = [
        prompt for node in state.nodes if f"node:{node.id}" in marked for prompt in _step_missing_prompts(node, marked[f"node:{node.id}"])
    ]
    components: list[tuple[str, str, SourceSpec | OutputSpec]] = [
        *(("source", name, source) for name, source in state.sources.items()),
        *(("output", output.name, output) for output in state.outputs),
    ]
    for kind, name, spec in components:
        component = f"{kind}:{name}"
        for path in sorted(marked.get(component) or ()):
            if not _has_option_at(spec, path):
                prompts.append(
                    ImportMissingPrompt(
                        step=f"{kind} {name}",
                        field_path=f"{component}.options.{path}",
                        role="system" if spec.plugin == "llm" and path == "system_prompt" else "other",
                        name=path,
                        has_common_prompt=False,
                        needed=True,
                    )
                )
    return ImportMissingFilesResponse(
        sources=[
            ImportMissingSource(name=name, takes="files" if source.plugin == "blob_rows" else "file", path=_source_path_text(source))
            for name, source in state.sources.items()
            if _source_lacks_its_file(state, name, yaml_text=yaml_text, data_dir=data_dir, session_id=session_id)
        ],
        prompts=prompts,
        outputs=_outputs_without_path(state, catalog),
        steps_without_names=[
            key.removeprefix("node:").replace(":", " ", 1) + (f" ({damaged[key]})" if key in damaged else "")
            for key, paths in marked.items()
            if paths is None
        ],
    )


def _checked_marker_options(state: CompositionState, yaml_text: str) -> tuple[dict[str, frozenset[str] | None], dict[str, str]]:
    marked, damaged = _redaction_marker_options(yaml_text)
    absent = marked.keys() - {
        *(f"node:{node.id}" for node in state.nodes),
        *(f"source:{name}" for name in state.sources),
        *(f"output:{output.name}" for output in state.outputs),
    }
    if absent:
        names = _bounded_field_path_list(tuple(sorted(absent)), limit=_LOST_PROMPT_LIMIT)
        raise HTTPException(
            status_code=400,
            detail=(
                f"The document has no matching component for {names}. "
                "If you renamed it, rename it in the comment line too. If you removed it, delete the line."
            ),
        )
    return marked, damaged


def _reject_unanswered_lost_prompts(
    state: CompositionState,
    *,
    marked: Mapping[str, frozenset[str] | None],
    damaged: Mapping[str, str],
    common_prompt_queries: frozenset[str],
) -> None:
    """400 a query that would use the common prompt only because its own file was left out.

    Without its file such a query has no template, which is also how a query
    says that it uses the step's common prompt. The document cannot tell the
    two apart, so the importer has to say which it is: bind a file, or list the
    query in ``common_prompt_queries``. A step without a common prompt needs no
    question here: it is saved as a draft that cannot run, and the draft check
    names each query (``llm_user_prompt_missing``).
    """
    answerable = {
        f"node:{node.id}.options.{option_path}"
        for node in state.nodes
        if node.plugin == "llm" and llm_common_prompt_supplied(node.options)
        for option_path, _label in llm_queries_without_own_prompt(node.options)
    }
    unanswered = [
        prompt
        for node in state.nodes
        if f"node:{node.id}" in marked
        for prompt in _step_missing_prompts(node, marked[f"node:{node.id}"])
        if prompt.has_common_prompt and prompt.field_path not in common_prompt_queries
    ]
    unknown = sorted(common_prompt_queries - answerable)
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=(
                "common_prompt_queries may only name queries that have no prompt of their own, in a step that has a "
                f"common prompt. Not such a query: {_bounded_field_path_list(tuple(unknown), limit=_LOST_PROMPT_LIMIT)}."
            ),
        )
    if not unanswered:
        return
    reason = (
        "This export says that the step lost prompt files, but not which queries they belonged to."
        if any(marked[f"node:{prompt.step}"] is None for prompt in unanswered)
        else "The export left out the prompt files of these queries."
    )
    steps = dict.fromkeys(prompt.step for prompt in unanswered)
    if problems := [f"{_bounded_field_path_list((step,))}: {damaged[key]}" for step in steps if (key := f"node:{step}") in damaged]:
        reason += f" Its file comment is damaged ({'; '.join(problems)})."
    fields = _bounded_field_path_list(tuple(prompt.field_path for prompt in unanswered), limit=_LOST_PROMPT_LIMIT)
    raise HTTPException(
        status_code=400,
        detail={
            "error_code": IMPORT_PROMPT_FILES_MISSING_CODE,
            "message": (
                f"{reason} Without an answer they would all use the step's common prompt. For each one, choose its file "
                f"(inline_blob_bindings) or say that it uses the common prompt (common_prompt_queries): {fields}. "
                "Nothing was imported."
            ),
        },
    )


def _reject_redacted_sources_without_rebind(state: CompositionState, *, yaml_text: str) -> None:
    """400 the path-ABSENT redacted-export shape with re-bind guidance.

    The public export deliberately strips source path/blob linkage
    (elspeth-06f92da0d9). Re-importing that shape without ``source_blob_ids``
    used to sail through Stage-1 and strand the user with a raw Pydantic
    "path Field required" from the strict lane; the export's own marker lets
    this guard name the real remedy instead. Runs AFTER
    ``_state_with_imported_source_blobs`` and
    ``_state_with_imported_source_blob_rows`` so a supplied re-bind counts
    (a ``blob_rows`` source's re-bound ``blobs`` list included), and accepts a
    hand-re-added path option (the path guards downstream still police its
    value).
    """
    marked = _redaction_marker_source_names(yaml_text)
    if not marked:
        return
    for source_name, source in state.sources.items():
        if source_name not in marked:
            continue
        if "blob_ref" in source.options:
            continue
        if any(key in source.options for key in SOURCE_LOCAL_PATH_OPTION_KEYS):
            continue
        if source.plugin == "blob_rows" and "blobs" in source.options:
            # Re-bound through source_blob_rows.
            continue
        raise HTTPException(
            status_code=400,
            detail=(
                f"Source '{source_name}' was custody-redacted at export: its local path / blob linkage was "
                "stripped, so this YAML is not runnable as-is. Upload the source data to this session and "
                f'include source_blob_ids={{"{source_name}": "<blob id>"}} with the import.'
            ),
        )


@trust_boundary(
    tier=3,
    source="pasted/seeded CompositionState carrying web-authored source options",
    source_param="state",
    suppresses=("R1",),
    invariant=(
        "raises HTTPException 400 for any source whose options reference managed blob storage "
        "without a blob_ref binding; blob_ref-bound and non-blob sources pass"
    ),
    test_ref="tests/unit/web/sessions/routes/composer/test_state_boundaries.py::test_reject_unbound_blob_storage_sources_raises_400_on_unbound_blob_path",
    test_fingerprint="36cb5dc337b093240d7028a644ba3088509f3b4760f6f694a78a59024afc995f",
)
def _reject_unbound_blob_storage_sources(state: CompositionState, *, data_dir: str) -> None:
    for source_name, source in state.sources.items():
        if source.options.get("blob_ref") is not None:
            continue
        try:
            in_blob_storage = _source_options_reference_blob_storage(source.options, data_dir=data_dir)
        except ValueError as exc:
            raise _unusable_source_path(source_name) from exc
        if in_blob_storage:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Source '{source_name}' points at session blob storage but has no source_blob_ids entry. "
                    "Upload the blob into this session and include source_blob_ids for replay imports."
                ),
            )


@trust_boundary(
    tier=3,
    source="pasted/seeded CompositionState carrying web-authored source options",
    source_param="state",
    suppresses=("R1", "R5"),
    invariant=(
        "raises HTTPException 400 for any string source path outside the source allowlist; missing or non-string path values are skipped"
    ),
    test_ref=(
        "tests/unit/web/sessions/routes/composer/test_state_boundaries.py::test_reject_disallowed_source_paths_raises_400_outside_allowlist"
    ),
    test_fingerprint="2a73310e1ab04480348b8533732615a322b9d47cdfc3a2ca634947af3d8e4b4f",
)
def _reject_disallowed_source_paths(state: CompositionState, *, data_dir: str, session_id: str) -> None:
    allowed_dirs = allowed_source_directories(data_dir, session_id=session_id)
    for source_name, source in state.sources.items():
        for key in SOURCE_LOCAL_PATH_OPTION_KEYS:
            value = source.options.get(key)
            if not isinstance(value, str):
                continue
            try:
                resolved = resolve_data_path(value, data_dir)
            except ValueError as exc:
                raise _unusable_source_path(source_name) from exc
            if not any(resolved.is_relative_to(directory) for directory in allowed_dirs):
                raise HTTPException(
                    status_code=400,
                    detail=f"Path traversal blocked: source '{source_name}' {key}='{value}' resolves outside allowed directories",
                )


def _reject_fabricated_secret_literals(
    state: CompositionState,
    *,
    secret_service: WebSecretResolver | None,
    user_id: str,
) -> None:
    """Reject literal credential values in pasted YAML before persistence.

    The composer's tool-call surface (``set_source``, ``patch_node_options``,
    ``set_output``) already rejects a fabricated ("typed the value directly
    instead of wiring a secret_ref") credential *before* persistence, via
    ``_credential_wiring_contract_failure`` in ``composer/tools/_common.py``:
    the mutation handler returns the unchanged state, so the literal is never
    written into CompositionState. Pasted YAML bypasses those handlers
    entirely (it reconstructs the state directly from the parsed document),
    so it has no equivalent gate -- without this check a literal credential
    would sail straight through ``_state_data_from_composer_state``'s
    ``persist_invalid`` policy: written to the DB as plaintext and echoed back
    verbatim in this response's ``sources``/``nodes``/``outputs`` fields,
    regardless of whether the state is later flagged ``is_valid=False``.

    Checking (and rejecting outright, before any persistence) here is
    stricter than the tool-call path affords today -- deliberately so, since
    this is a new, paste-facing entry point. It reuses the same field-name
    predicate and the same audit-hygiene discipline (name the field, never
    the value) as the runtime-preflight ``fabricated_secret`` check in
    ``elspeth.web.execution.validation``, so a legitimately wired
    ``{secret_ref: NAME}`` marker or declared ``${NAME}`` env-inventory
    marker is never mistaken for a fabricated literal.

    Beyond the heuristic name/suffix predicate, each component also feeds its
    plugin-specific credential fields (via ``allowed_secret_ref_fields`` --
    the database sink's whole-DSN ``url`` being the canonical case) so a
    pasted DSN with an embedded password is rejected here exactly as the
    ``set_source``/``set_output`` tool gate rejects it, rather than slipping
    past the suffix predicate and persisting plaintext.
    """
    env_ref_names: frozenset[str] = frozenset()
    if secret_service is not None:
        env_ref_names = frozenset(item.name for item in secret_service.list_refs(user_id))

    violations: dict[str, list[str]] = {}
    for source_name, source in state.sources.items():
        fields = collect_credential_field_violations(
            source.options,
            env_ref_names,
            additional_credential_fields=allowed_secret_ref_fields("source", source.plugin),
        )
        if fields:
            violations[f"source:{source_name}"] = fields
    for node in state.nodes:
        node_plugin_fields = allowed_secret_ref_fields("transform", node.plugin) if node.plugin is not None else frozenset()
        from elspeth.web.credential_guard import field_mapper_credential_options_projection

        fields = collect_credential_field_violations(
            field_mapper_credential_options_projection(node.options)
            if node.node_type == "transform" and node.plugin == "field_mapper"
            else node.options,
            env_ref_names,
            additional_credential_fields=node_plugin_fields,
        )
        if fields:
            violations[f"node:{node.id}"] = fields
    for output in state.outputs:
        fields = collect_credential_field_violations(
            output.options,
            env_ref_names,
            additional_credential_fields=allowed_secret_ref_fields("sink", output.plugin),
        )
        if fields:
            violations[f"sink:{output.name}"] = fields

    if violations:
        components = "; ".join(f"{component}: {', '.join(fields)}" for component, fields in violations.items())
        raise HTTPException(
            status_code=400,
            detail=(
                f"Pasted YAML contains a literal value in credential-bearing field(s) -- {components}. "
                "Wire each credential through the Secrets panel (produces a {secret_ref: NAME} marker) "
                "instead of pasting the value directly."
            ),
        )


async def _import_review_text(request: Request, blob: BlobRecord, context: SessionOperationContext) -> str:
    current, data = await run_sync_in_worker(_import_blob_service(request).read_blob_content_sync, blob.id, context)
    if _ready_blob_content_hash(current) != _ready_blob_content_hash(blob):
        raise HTTPException(status_code=409, detail="The file changed. Reconnect it and try again.")
    text = source_tools.decode_review_file(str(blob.id), data)
    if isinstance(text, source_tools.SourceEncodingError):
        raise HTTPException(status_code=400, detail=text.message)
    if "\x00" in text:
        raise HTTPException(status_code=400, detail=SOURCE_TEXT_EXPECTATION)
    return text


async def _state_with_imported_source_blobs(
    state: CompositionState,
    *,
    source_blob_ids: Mapping[str, str] | None,
    request: Request,
    session_id: UUID,
    session_operation_context: SessionOperationContext,
) -> CompositionState:
    if not source_blob_ids:
        return state

    sources = dict(state.sources)
    requested_blobs: list[tuple[str, UUID]] = []
    for source_name, blob_id_raw in source_blob_ids.items():
        if source_name not in sources:
            raise HTTPException(status_code=400, detail=f"source_blob_ids references unknown source '{source_name}'")
        try:
            blob_id = UUID(blob_id_raw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"source_blob_ids.{source_name} must be a UUID") from exc
        requested_blobs.append((source_name, blob_id))

    for source_name, blob_id in requested_blobs:
        blob = await _ready_import_blob(
            blob_id,
            request=request,
            session_id=session_id,
            session_operation_context=session_operation_context,
        )
        source = sources[source_name]
        options = dict(source.options)
        for key in SOURCE_LOCAL_PATH_OPTION_KEYS:
            if key in options:
                del options[key]
        options["path"] = blob.storage_path
        options["blob_ref"] = str(blob.id)
        if blob.created_by == "assistant":
            text = await _import_review_text(request, blob, session_operation_context)
            authoring = source_tools._source_authoring_options(blob.creation_modality, blob.content_hash, created_by=blob.created_by)
            options = dict(source_tools._options_with_source_blob_review({**options, **authoring}, mime_type=blob.mime_type, content=text))
        sources[source_name] = SourceSpec(
            plugin=source.plugin,
            on_success=source.on_success,
            options=options,
            on_validation_failure=source.on_validation_failure,
            description=source.description,
        )

    return CompositionState(
        sources=sources,
        nodes=state.nodes,
        edges=state.edges,
        outputs=state.outputs,
        metadata=state.metadata,
        version=state.version,
    )


def _parse_import_blob_id(raw: str, *, where: str) -> UUID:
    try:
        return UUID(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"{where} must be a UUID") from exc


def _import_blob_service(request: Request) -> BlobServiceProtocol:
    service: BlobServiceProtocol | None = request.app.state.blob_service
    if service is None:
        raise HTTPException(status_code=409, detail="Blob service unavailable for YAML import")
    return service


def _import_blob_batch(
    service: BlobServiceProtocol, ids: tuple[UUID, ...], context: SessionOperationContext
) -> dict[UUID, BlobRecord] | None:
    """Fall back to individual reads in request order if a file is missing."""
    try:
        return {blob.id: blob for blob in service.get_blobs_sync(ids, context)}
    except BlobNotFoundError:
        return None


async def _ready_import_blob(
    blob_id: UUID,
    *,
    request: Request,
    session_id: UUID,
    batch: Mapping[UUID, BlobRecord] | None = None,
    session_operation_context: SessionOperationContext,
) -> BlobRecord:
    """Return this session's ready blob; the one fetch-and-check every import re-bind uses.

    Ownership first so a missing blob and another session's blob stay
    indistinguishable (404). A pending or error blob has no settled bytes to
    bind (409): the export side of this round trip and the blob
    download/preview routes already refuse a non-ready blob.
    """
    if batch is None:
        blob_service = _import_blob_service(request)
        try:
            blob = await blob_service.get_blob(blob_id, session_operation_context=session_operation_context)
        except BlobNotFoundError:
            raise HTTPException(status_code=404, detail="Blob not found") from None
    else:
        blob = batch[blob_id]
    if blob.session_id != session_id:
        raise HTTPException(status_code=404, detail="Blob not found")
    if blob.status != "ready":
        raise HTTPException(status_code=409, detail="Blob is not ready")
    return blob


def _ready_blob_content_hash(blob: BlobRecord) -> str:
    if blob.content_hash is None:
        raise AuditIntegrityError(f"Ready blob '{blob.id}' has no canonical content hash")
    return blob.content_hash


def _require_imported_prompt_size(field_path: str, blob: BlobRecord) -> None:
    size_error = prompt_file_size_error(field_path, blob.size_bytes)
    if size_error is not None:
        raise HTTPException(
            status_code=413,
            detail={"error_code": PromptFileTooLargeError.error_code, "message": f"{size_error} Nothing was imported."},
        )


async def _check_pasted_inline_prompt_files(
    state: CompositionState,
    *,
    request: Request,
    session_id: UUID,
    session_operation_context: SessionOperationContext,
) -> None:
    """Check pasted LLM prompt markers against session-scoped blob metadata before publication."""
    for node in state.nodes:
        if node.plugin != "llm":
            continue
        for field_path, blob_id in _inline_content_marker_blob_ids(deep_thaw(node.options), f"node:{node.id}.options"):
            if llm_prompt_file_scalar_field(field_path) is None:
                continue
            blob = await _ready_import_blob(
                blob_id,
                request=request,
                session_id=session_id,
                session_operation_context=session_operation_context,
            )
            if blob.mime_type not in ALLOWED_MIME_TYPES:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error_code": INLINE_BLOB_NOT_TEXT_CODE,
                        "message": f"Blob '{blob.id}' is not inline text. {INLINE_BLOB_NOT_TEXT_REPAIR}",
                    },
                )
            _require_imported_prompt_size(field_path, blob)


async def _state_with_imported_inline_blobs(
    state: CompositionState,
    *,
    inline_blob_bindings: Mapping[str, InlineBlobBindingRequest] | None,
    request: Request,
    session_id: UUID,
    session_operation_context: SessionOperationContext,
) -> CompositionState:
    """Re-attach inline-content file markers the public projection removed.

    Each marker is rebuilt in the canonical writer's shape
    (``wire_blob_inline_ref``) from this session's blob record, so its
    ``sha256`` is the copy's own content hash. This request field is also
    open to the ordinary pasted-YAML route, so it is a second write path for
    inline markers: it refuses everything the canonical writer refuses by
    running the writer's own checks (``_llm_authored_prompt_surface_error``
    and ``_apply_inline_blob_marker``), and additionally refuses an occupied
    leaf. The version is unchanged: this completes the imported graph, it is
    not an edit of it.
    """
    if not inline_blob_bindings:
        return state

    requested: list[tuple[str, UUID, ContentEncoding]] = [
        (field_path, _parse_import_blob_id(binding.blob_id, where=f"inline_blob_bindings.{field_path}.blob_id"), binding.encoding)
        for field_path, binding in inline_blob_bindings.items()
    ]
    for field_path, blob_id, encoding in requested:
        blob = await _ready_import_blob(
            blob_id,
            request=request,
            session_id=session_id,
            session_operation_context=session_operation_context,
        )
        content_hash = _ready_blob_content_hash(blob)
        if blob.mime_type not in ALLOWED_MIME_TYPES:
            raise HTTPException(
                status_code=400,
                detail={
                    "error_code": INLINE_BLOB_NOT_TEXT_CODE,
                    "message": f"Blob '{blob.id}' is not inline text. {INLINE_BLOB_NOT_TEXT_REPAIR}",
                },
            )
        try:
            ref = BlobInlineRef(field_path=field_path, blob_id=blob.id, sha256=content_hash, encoding=encoding)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"inline_blob_bindings path '{field_path}' is not a valid option field path "
                    "(source:<name>.options.<field>, node:<id>.options.<field> or output:<name>.options.<field>)"
                ),
            ) from None
        node_id = ref.field_path.partition(".options.")[0].removeprefix("node:")
        node = next((item for item in state.nodes if item.id == node_id), None)
        if node is not None and node.plugin == "llm":
            _require_imported_prompt_size(ref.field_path, blob)
        if node is not None and node.plugin == "llm" and llm_prompt_file_scalar_field(ref.field_path) is not None and encoding != "utf-8":
            raise HTTPException(
                status_code=400,
                detail={"error_code": "inline_blob_field_path_invalid", "message": "File-backed LLM prompts require UTF-8 text."},
            )
        if (
            node is not None
            and node.plugin == "llm"
            and llm_prompt_surface_field(ref.field_path) is not None
            and llm_prompt_file_scalar_field(ref.field_path) is None
        ):
            raise HTTPException(
                status_code=400,
                detail={
                    "error_code": "inline_blob_field_path_invalid",
                    "message": "File-backed LLM prompts bind only to prompt_template, system_prompt, or a query template.",
                },
            )
        if ref.field_path == f"node:{node_id}.options.prompt_template" and node is not None and node.plugin == "llm":
            patch_marker: dict[str, JsonValue] = {"blob_ref": str(blob.id), "mode": "inline_content", "sha256": content_hash}
            structured_error = _structured_prompt_template_refusal(node_id, node.options, {"prompt_template": patch_marker})
            if structured_error is not None:
                raise HTTPException(
                    status_code=400,
                    detail={"error_code": "prompt_template_parts_required", "message": structured_error},
                )
        prompt_surface_error = _llm_authored_prompt_surface_error(
            state,
            ref.field_path,
            blob_id=blob.id,
            creation_modality=blob.creation_modality,
        )
        if prompt_surface_error is not None:
            raise HTTPException(status_code=400, detail=prompt_surface_error)
        file_inject_blob_error = _file_inject_blob_binding_error(
            state,
            ref.field_path,
            blob_id=blob.id,
            created_by=blob.created_by,
            creation_modality=blob.creation_modality,
        )
        if file_inject_blob_error is not None:
            raise HTTPException(status_code=400, detail=file_inject_blob_error)
        marker: InlineContentMarker = {"blob_ref": str(blob.id), "mode": "inline_content", "sha256": content_hash}
        if encoding != "utf-8":
            marker["encoding"] = encoding
        try:
            rebound = _apply_inline_blob_marker(state, ref.field_path, marker, replace_existing=False)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"inline_blob_bindings path '{field_path}': {exc}") from None
        if node is not None and node.plugin == "llm" and llm_prompt_file_scalar_field(ref.field_path) is not None:
            rebound = replace(
                rebound,
                nodes=tuple(
                    replace(
                        item,
                        options=_options_with_default_prompt_template_review(
                            node_id=item.id,
                            plugin=item.plugin,
                            options=item.options,
                            existing_options=node.options,
                        ),
                    )
                    if item.id == node_id
                    else item
                    for item in rebound.nodes
                ),
            )
        state = replace(rebound, version=state.version)
    return state


async def _state_with_imported_source_blob_rows(
    state: CompositionState,
    *,
    source_blob_rows: Mapping[str, SourceBlobRowsBindingRequest] | None,
    request: Request,
    session_id: UUID,
    session_operation_context: SessionOperationContext,
) -> CompositionState:
    """Re-attach a ``blob_rows`` source's file list, one entry per blob in order.

    Every entry field comes from this session's blob record, in the shape
    ``set_source_from_blobs`` writes (``_resolve_source_blobs``).
    """
    requested: list[tuple[str, list[UUID]]] = []
    for name, spec in state.sources.items():
        if spec.plugin == "blob_rows" and "blobs" in spec.options:
            try:
                supplied = BlobRowsSourceConfig.model_validate(
                    {"blobs": deep_thaw(spec.options["blobs"]), "schema": {"mode": "observed"}, "on_validation_failure": "discard"}
                )
                requested.append((name, [UUID(row.blob_id) for row in supplied.blobs]))
            except ValidationError as exc:
                raise HTTPException(status_code=400, detail="Supply the files through source_blob_rows.") from exc
    for source_name, binding in (source_blob_rows or {}).items():
        if source_name not in state.sources:
            raise HTTPException(status_code=400, detail=f"source_blob_rows references unknown source '{source_name}'")
        source = state.sources[source_name]
        if source.plugin != "blob_rows":
            raise HTTPException(status_code=400, detail=f"source_blob_rows.{source_name} binds files to a source that is not blob_rows")
        if "blobs" in source.options:
            raise HTTPException(status_code=400, detail=f"source_blob_rows.{source_name}: the source already carries a blobs list")
        blob_ids = [
            _parse_import_blob_id(raw, where=f"source_blob_rows.{source_name}.blob_ids[{index}]")
            for index, raw in enumerate(binding.blob_ids)
        ]
        if len(set(blob_ids)) != len(blob_ids):
            raise HTTPException(status_code=400, detail=f"source_blob_rows.{source_name} lists the same blob more than once")
        requested.append((source_name, blob_ids))

    if not requested:
        return state
    ids = tuple(dict.fromkeys(blob_id for _, group in requested for blob_id in group))
    batch = await run_sync_in_worker(_import_blob_batch, _import_blob_service(request), ids, session_operation_context)
    sources = dict(state.sources)
    for source_name, blob_ids in requested:
        entries: list[SourceBlobRowsEntry] = []
        written: list[source_tools.WrittenFile] = []
        seen_hashes: set[str] = set()
        for blob_id in blob_ids:
            blob = await _ready_import_blob(
                blob_id,
                request=request,
                session_id=session_id,
                batch=batch,
                session_operation_context=session_operation_context,
            )
            content_hash = _ready_blob_content_hash(blob)
            if blob.created_by == "assistant":
                text = await _import_review_text(request, blob, session_operation_context)
                written.append(source_tools.WrittenFile(blob.filename, blob.mime_type, text))
            elif is_llm_authored_creation_modality(blob.creation_modality):
                raise HTTPException(
                    status_code=400,
                    detail=f"source_blob_rows.{source_name}: blob '{blob.id}' is LLM-authored but has inconsistent provenance.",
                )
            if content_hash in seen_hashes:
                raise HTTPException(
                    status_code=400,
                    detail=f"source_blob_rows.{source_name} lists two files with the same content; entries must be unique documents",
                )
            seen_hashes.add(content_hash)
            entries.append(
                {
                    "blob_id": str(blob.id),
                    "payload_ref": content_hash,
                    "filename": blob.filename,
                    "mime_type": blob.mime_type,
                    "size_bytes": blob.size_bytes,
                }
            )
        source = sources[source_name]
        options = deep_thaw(source.options)
        if "blobs" in options and options["blobs"] != entries:
            raise HTTPException(status_code=400, detail="The file list does not match the session files.")
        options["blobs"] = entries
        if written:
            draft = await run_sync_in_worker(source_tools._written_files_draft, written)
            options = dict(
                source_tools._options_with_source_blob_review(
                    {**options, **source_tools._written_files_authoring(draft)}, mime_type="text/plain", content=draft
                )
            )
        sources[source_name] = replace(source, options=options)
    return replace(state, sources=sources)


def _state_with_imported_sink_paths(
    state: CompositionState,
    *,
    sink_path_bindings: Mapping[str, Mapping[str, SinkPathBindingRequest]] | None,
    data_dir: str,
    session_id: UUID,
) -> CompositionState:
    """Author each bound sink path below this session's own ``outputs``/``blobs`` folder.

    The shared-graph import passes the sharer's session-relative sink paths
    here; this request field is also open to the ordinary pasted-YAML route,
    so it can only ever produce a path inside the CALLER's session folders.
    ``relative_path`` is normalised and refused (400) when it is empty,
    absolute, holds ``..`` or a backslash, or resolves outside the session's
    sink directories (a symlink, say). An unknown output or option, and an
    option that already carries a value, are refused too. The path is written
    in the absolute form the same-user fork writes. The version is unchanged:
    this completes the imported graph, it is not an edit of it.
    """
    if not sink_path_bindings:
        return state

    outputs_by_name = {output.name: index for index, output in enumerate(state.outputs)}
    allowed = allowed_sink_directories(data_dir, session_id=str(session_id))
    outputs = list(state.outputs)
    for output_name, options in sink_path_bindings.items():
        if output_name not in outputs_by_name:
            raise HTTPException(status_code=400, detail=f"sink_path_bindings references unknown output '{output_name}'")
        index = outputs_by_name[output_name]
        rebuilt = deep_thaw(outputs[index].options)
        for option, binding in options.items():
            where = f"sink_path_bindings.{output_name}.{option}"
            if option not in SINK_LOCAL_PATH_OPTION_KEYS:
                raise HTTPException(
                    status_code=400,
                    detail=f"{where}: the option must be one of {', '.join(SINK_LOCAL_PATH_OPTION_KEYS)}",
                )
            if option in rebuilt and rebuilt[option] is not None:
                raise HTTPException(status_code=400, detail=f"{where}: the sink already carries a value for this option")
            try:
                relative_path = normalise_session_relative_path(binding.relative_path)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"{where}: {exc}") from None
            target = str(session_folder_path(data_dir, binding.folder, session_id=str(session_id), relative_path=relative_path))
            resolved = resolve_sink_data_path(target, data_dir, session_id=str(session_id))
            if not any(resolved.is_relative_to(directory) for directory in allowed):
                raise HTTPException(status_code=400, detail=f"{where}: the path resolves outside this session's folders")
            rebuilt[option] = target
        outputs[index] = replace(outputs[index], options=rebuilt)
    return replace(state, outputs=tuple(outputs))


@router.get(
    "/{session_id}/composer-progress",
    response_model=ComposerProgressSnapshot,
)
async def get_composer_progress(
    session_id: UUID,
    request: Request,
    user: Annotated[UserIdentity, Depends(require_pipeline_user)],
) -> ComposerProgressSnapshot:
    """Return the latest provider-safe composer progress for a session."""
    session = await _verify_session_ownership(session_id, user, request)
    registry = _get_composer_progress_registry(request)
    # The durable authority re-checks committed identity and ownership inside
    # its own snapshot, so access revoked or a session archived between the
    # checks above and that read is denied there. Answer as the next request
    # would be answered anyway: the opaque 401 the per-request token check
    # gives a revoked principal (auth/session_token.py), and the
    # non-disclosing 404 the ownership check gives. Never a server error for
    # an expected concurrent access change.
    try:
        return await registry.get_latest(str(session.id), user.user_id)
    except ComposerProgressIdentityInactive:
        raise HTTPException(status_code=401, detail="Invalid token") from None
    except ComposerProgressSessionUnavailable:
        raise HTTPException(status_code=404, detail="Session not found") from None


@router.get(
    "/{session_id}/composer/preferences",
    response_model=ComposerPreferencesResponse,
)
async def get_composer_preferences(
    session_id: UUID,
    request: Request,
    user: Annotated[UserIdentity, Depends(require_pipeline_user)],
) -> ComposerPreferencesResponse:
    session = await _verify_session_ownership(session_id, user, request)
    service: SessionServiceProtocol = request.app.state.session_service
    prefs = await service.get_composer_preferences(session.id)
    return _composer_preferences_response(prefs)


@router.patch(
    "/{session_id}/composer/preferences",
    response_model=ComposerPreferencesResponse,
)
async def update_composer_preferences(
    session_id: UUID,
    body: UpdateComposerPreferencesRequest,
    request: Request,
    user: Annotated[UserIdentity, Depends(require_pipeline_user)],
) -> ComposerPreferencesResponse:
    session = await _verify_session_ownership(session_id, user, request)
    service: SessionServiceProtocol = request.app.state.session_service
    # B2 (load-bearing): the service returns ``(prior, current)`` so
    # Phase 8b's per-session ``composer.session.switched_total``
    # counter can read ``from_mode=transition.prior.trust_mode``
    # without a route-handler read-before-write (which would open a
    # TOCTOU window — see plan §"Option not taken — read-before-write
    # from the route handler"). The PATCH response shape is unchanged;
    # we only project ``current`` into the response model.
    # Deliberately NO session-operation lease here: the preferences writer is
    # serialized on the per-session write lock, not the compose lease, so a
    # mid-plan trust downgrade can land while a compose turn is in flight
    # (elspeth-01d4c6e683; see the service docstring).
    transition = await service.update_composer_preferences(
        session.id,
        trust_mode=body.trust_mode,
        density_default=body.density_default,
        actor=f"user:{user.user_id}",
    )

    # The awaited service return is the commit boundary. Everything below
    # observes that durable transition and must not turn it into a retryable
    # request failure. Cancellation and process-control exceptions still
    # propagate because only ordinary Exception failures are downgraded.
    if transition.prior.trust_mode != transition.current.trust_mode:
        try:
            telemetry: SessionsTelemetry = request.app.state.sessions_telemetry
            record_session_switched(
                telemetry,
                from_mode=transition.prior.trust_mode,
                to_mode=transition.current.trust_mode,
            )
        except Exception as telemetry_error:
            _log_last_resort_diagnostic(
                slog.error,
                "composer_preferences_postcommit_telemetry_failed",
                session_id=str(session.id),
                exc_class=type(telemetry_error).__name__,
            )

    return _composer_preferences_response(transition.current)


@router.get("/{session_id}/state")
async def get_current_state(
    session_id: UUID,
    request: Request,
    user: Annotated[UserIdentity, Depends(require_pipeline_user)],
) -> CompositionStateResponse | None:
    """Get the published composition state."""
    session = await _verify_session_ownership(session_id, user, request)
    service = request.app.state.session_service
    catalog, _snapshot = _request_plugin_policy_context(request, user)
    graph_read = await service.read_current_composition_graph(session.id)
    if graph_read.hydration_error is not None:
        raise await _unavailable_graph(service, session.id, graph_read.head, graph_read.hydration_error)
    state = graph_read.record
    composition = _state_from_record(state) if state is not None else None
    if state is None:
        return None
    response = _state_response(state, policy_catalog=catalog)
    # Suggestions belong to this graph version, so reload recomputes the
    # same Stage-1 advice used after composing.
    if composition is None:
        raise AuditIntegrityError("A decoded current graph lacks its composition")
    validation = await run_sync_in_worker(composition.validate)
    response.validation_warnings = _validation_entry_responses(validation.warnings)
    response.validation_suggestions = _validation_entry_responses(validation.suggestions)
    return response


@router.get("/{session_id}/state/head", response_model=CompositionHeadResponse)
async def get_composition_head(
    session_id: UUID,
    request: Request,
    user: Annotated[UserIdentity, Depends(require_pipeline_user)],
) -> CompositionHeadResponse:
    """Read the owned head identity without loading potentially damaged graph data."""
    session = await _verify_session_ownership(session_id, user, request)
    service: SessionServiceProtocol = request.app.state.session_service
    head = await service.get_composition_head(session.id)
    return CompositionHeadResponse(state_id=str(head.state_id) if head.state_id is not None else None, version=head.version)


def _state_version_response(
    record: CompositionStateRecord | UnavailableCompositionStateVersion, *, policy_catalog: PolicyCatalogView | None = None
) -> CompositionStateVersionResponse | UnavailableCompositionStateVersionResponse:
    """Project a history row without widening single-state or receipt responses."""
    if isinstance(record, UnavailableCompositionStateVersion):
        return UnavailableCompositionStateVersionResponse(
            id=str(record.id),
            session_id=str(record.session_id),
            version=record.version,
            created_at=record.created_at,
            error_type=record.error_type,
        )
    response = _state_response(record, policy_catalog=policy_catalog, degrade_unbindable_custody=True)
    return CompositionStateVersionResponse(
        **response.model_dump(), is_milestone=is_validation_milestone(record), is_unfinished=record.is_unfinished
    )


@router.get(
    "/{session_id}/state/versions",
    response_model=list[CompositionStateVersionResponse | UnavailableCompositionStateVersionResponse],
)
async def get_state_versions(
    session_id: UUID,
    request: Request,
    user: Annotated[UserIdentity, Depends(require_pipeline_user)],
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    newest: bool = False,
) -> list[CompositionStateVersionResponse | UnavailableCompositionStateVersionResponse]:
    """Get composition state versions for a session."""
    session = await _verify_session_ownership(session_id, user, request)
    service: SessionServiceProtocol = request.app.state.session_service
    catalog, _snapshot = _request_plugin_policy_context(request, user)
    versions = await service.get_state_history_page(session.id, limit=limit, offset=offset, newest=newest)
    return [_state_version_response(v, policy_catalog=catalog) for v in versions]


@router.post(
    "/{session_id}/state/revert",
    response_model=CompositionStateResponse,
)
async def revert_state(
    session_id: UUID,
    body: RevertStateRequest,
    request: Request,
    user: Annotated[UserIdentity, Depends(require_pipeline_user)],
) -> CompositionStateResponse:
    """Revert the pipeline to a prior composition state version (R1).

    Append a copy of the selected checkpoint, or an empty draft when no
    checkpoint is usable. Record which version the user left behind.
    """
    session = await _verify_session_ownership(session_id, user, request)
    service = request.app.state.session_service

    method = request.method
    route = http_route_template(request)

    async def _replay(result: OperationReceiptResult) -> CompositionStateResponse:
        """Project the stored response for an already-terminal revert.

        MUST stay side-effect-free. This runs BEFORE the response-hash
        integrity check in reserve_or_replay_operation_receipt, so anything
        written here would mutate audit-primary interpretation_events under a
        projection not yet proven to match the stored response -- inserting
        new review rows and superseding existing pending ones, then failing
        verification afterwards. The surfacing debt a replayed revert may
        still owe is repaired in _repair_reverted_surfacing_debt, which runs
        only after that check.
        """
        if type(result) is not StateRevertReceiptResult:
            raise AuditIntegrityError("State revert replay has a non-state result locator")
        replay_state = await service.get_state_in_session(result.state_id, session.id)
        # Receipt replay commits to durable state only. Live policy findings
        # can change independently; GET /state reports the current policy.
        return _state_response(replay_state)

    async def _repair_reverted_surfacing_debt(result: OperationReceiptResult) -> None:
        """Repair the post-commit surfacing this revert's settlement owed.

        revert_state_for_operation_receipt terminalizes the operation in the
        same transaction that writes the reverted state, but the surfacing
        pass runs after it. An attempt that dies in between leaves the
        operation terminal, so every retry lands here -- and without this the
        reverted state keeps pending interpretation_requirements with no event
        row, so no review card renders and /execute fails closed with nothing
        the user can resolve.

        The debt is computed per site against durable evidence in ANY
        resolution status (``only_missing_evidence=True``), so this repairs
        only genuinely missing sites and writes nothing once the settling
        attempt -- or a prior replay -- covered them.

        Identity comes from the operation's own result locator, re-resolved
        here rather than closed over from _replay: after_verified receives the
        same locator replay does, not the record replay fetched.
        """
        if type(result) is not StateRevertReceiptResult:
            raise AuditIntegrityError("State revert replay has a non-state result locator")
        replay_state = await service.get_state_in_session(result.state_id, session.id)
        await _surface_reverted_interpretation_reviews(
            service,
            session_id=session.id,
            state_record=replay_state,
            method=method,
            route=route,
        )

    # ``after_verified`` rides BOTH lookups. This one is the terminal-replay
    # probe -- the very path whose settlement may have died between the
    # revert transaction and its surfacing pass -- so leaving the repair off
    # it would make the H1 repair dead on exactly the path that owes it.
    pending = await reserve_or_replay_operation_receipt(
        service=service,
        session_id=session.id,
        kind="state_revert",
        request=body,
        replay=_replay,
        after_verified=_repair_reverted_surfacing_debt,
        reserve_if_absent=False,
        takeover_expired=False,
    )
    if pending is not None and not isinstance(pending, (OperationReceiptLease, OperationReceiptExpired)):
        return pending

    compose_lock = await _get_session_compose_lock_registry(request).get_lock(str(session.id))
    # Resolve the user-supplied target only after entering the same compose
    # exclusion domain as accept/compose. The writer rechecks eligibility
    # under its own lock after the receipt reservation.
    replay_only_reason: str | None = None
    async with compose_lock:
        # Fence the version being left behind without requiring it to decode.
        expected_current = await service.get_composition_head(session.id)
        if "expected_current_state_id" in body.model_fields_set and body.expected_current_state_id != expected_current.state_id:
            replay_only_reason = "The saved graph changed. Reload this session before reverting."
        elif body.state_id == "empty":
            if expected_current.state_id is None:
                raise HTTPException(status_code=409, detail="This session already has no checkpoint.")
            # An identical request may have just committed the first usable
            # checkpoint. Join or replay it outside the lock, but never reserve
            # a new reset (or take over an expired one) against that version.
            if await service.has_revert_target(session.id):
                replay_only_reason = "An editable checkpoint is available. Select it instead of an empty draft."
        else:
            try:
                revert_target = await service.get_state(body.state_id, visible_session_id=session.id)
                require_editable_stored_graph(revert_target)
            except UnreadableCheckpoint as exc:
                raise await _unavailable_graph(service, session.id, exc.head, type(exc).__name__) from exc
            except InconsistentSessionDataError:
                # Corrupt pending evidence must still stop the operation.
                await service.refuse_unregistered_pending_decision_events(session.id)
                raise
            except CompositionStateNotFoundError:
                raise HTTPException(status_code=404, detail="State not found") from None
            except GraphRecoveryTargetUnavailable as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None
        if replay_only_reason is None:
            await service.refuse_unregistered_pending_decision_events(session.id)

    reservation_error: BaseException | None = None
    try:
        if replay_only_reason is not None:
            reserved = await reserve_or_replay_operation_receipt(
                service=service,
                session_id=session.id,
                kind="state_revert",
                request=body,
                replay=_replay,
                after_verified=_repair_reverted_surfacing_debt,
                reserve_if_absent=False,
                takeover_expired=False,
            )
        else:
            reserved = await reserve_or_replay_operation_receipt(
                service=service,
                session_id=session.id,
                kind="state_revert",
                request=body,
                replay=_replay,
                after_verified=_repair_reverted_surfacing_debt,
            )
    except BaseException as error:
        reserved = None
        reservation_error = error
    if reservation_error is not None:
        with preserve_http_exception_context(reservation_error):
            raise reduce_for_http(reservation_error, method=method, route=route)
    if reserved is None or isinstance(reserved, OperationReceiptExpired):
        if replay_only_reason is not None:
            raise HTTPException(status_code=409, detail=replay_only_reason)
        raise AuditIntegrityError("State revert operation was not reserved")
    if not isinstance(reserved, OperationReceiptLease):
        return reserved

    lease_guard = operation_receipt_lease_guard(service=service, lease=reserved)
    try:
        async with compose_lock:
            try:
                new_state = await service.revert_state_for_operation_receipt(
                    reserved.fence,
                    state_id=body.state_id,
                    expected_current_state_id=expected_current.state_id,
                    expected_current_state_version=expected_current.version if expected_current.state_id is not None else None,
                    actor="composer_route",
                    response_hash_factory=lambda record: operation_receipt_response_hash(_state_response(record)),
                    session_operation_context=reserved.session_operation_context,
                )
            except CompositionStateNotFoundError:
                raise HTTPException(status_code=404, detail="State not found") from None
            except GraphRecoveryTargetUnavailable as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None
            except OperationReceiptSettlementConflictError:
                failure = await service.fail_operation_receipt(
                    reserved.fence,
                    failure_code="stale_conflict",
                    actor="composer_route",
                    session_operation_context=reserved.session_operation_context,
                )
                raise_operation_receipt_failure(failure)
    finally:
        guard_error: BaseException | None = None
        try:
            await lease_guard.finish_active_exception()
        except BaseException as error:
            guard_error = error
        if guard_error is not None:
            with preserve_http_exception_context(guard_error):
                raise reduce_for_http(guard_error, method=method, route=route)

    await _surface_reverted_interpretation_reviews(
        service,
        session_id=session.id,
        state_record=new_state,
        method=method,
        route=route,
    )
    # With reviews switched off the pass above settles its cards in a version of
    # its own, and the next message must build on that one.
    new_state = await service.get_current_state(session.id) or new_state

    return _state_response(new_state)


_IMPORT_REVIEW_DEBT_TIMEOUT_DETAIL = "Review-debt check did not complete within the configured bound; import aborted."
_SEED_REVIEW_DEBT_TIMEOUT_DETAIL = "Review-debt check did not complete within the configured bound; seed aborted."


async def _review_debt_sites_off_loop(
    state: CompositionState,
    *,
    request: Request,
    timeout_detail: str,
    surface_origin: InterpretationSurfaceOrigin | None = None,
) -> tuple[InterpretationReviewSite, ...]:
    """Run the pure review-debt check off the event loop, bounded (elspeth-e5a38115a6).

    ``unsurfaceable_pending_interpretation_review_sites`` is CPU-bound — it
    validates the composition several times — and both import routes call it
    under the session's COMPOSE lease and compose lock. Called inline, it held
    the loop for its whole duration, so one long import stalled every other
    request on the deployment and outlived its own lease. It now runs on the
    shared worker pool like the runtime preflight and under the same bound
    (``composer_runtime_preflight_timeout_seconds``: one knob for "a static
    check on the request path took too long"). The refusal is static: the
    state under check is untrusted input on both routes, so nothing from it
    reaches the detail. The worker's own exceptions propagate unchanged, so
    each caller's malformed-metadata arm still sees the classes it handles.
    """
    from elspeth.web.composer.interpretation_surfacing import unsurfaceable_pending_interpretation_review_sites

    try:
        check = unsurfaceable_pending_interpretation_review_sites
        return await asyncio.wait_for(
            run_sync_in_worker(check, state) if surface_origin is None else run_sync_in_worker(check, state, surface_origin=surface_origin),
            timeout=request.app.state.settings.composer_runtime_preflight_timeout_seconds,
        )
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail=timeout_detail) from exc


@router.post(
    "/{session_id}/state/yaml",
    response_model=CompositionStateResponse,
)
async def import_state_yaml(
    session_id: UUID,
    body: ImportStateYamlRequest,
    request: Request,
    user: Annotated[UserIdentity, Depends(require_pipeline_user)],
) -> CompositionStateResponse:
    """Seed a session's composition state from exported runtime YAML."""
    session = await _verify_session_ownership(session_id, user, request)
    try:
        return await seed_state_from_runtime_yaml(session=session, body=body, request=request, user=user)
    except BaseExceptionGroup as error:
        seed_error = error
    with preserve_http_exception_context(seed_error):
        raise reduce_for_http(seed_error, method=request.method, route=http_route_template(request))


def _runtime_yaml_import_error(exc: RuntimeYamlImportError) -> HTTPException:
    detail = {"error_code": exc.error_code, "message": str(exc)} if exc.error_code is not None else str(exc)
    return HTTPException(status_code=400, detail=detail)


class ImportMissingFilesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    yaml: str = Field(min_length=1, max_length=MAX_RUNTIME_YAML_IMPORT_CHARS)


@router.post(
    "/{session_id}/state/yaml/missing-files",
    response_model=ImportMissingFilesResponse,
)
async def list_files_missing_from_import(
    session_id: UUID,
    body: ImportMissingFilesRequest,
    request: Request,
    user: Annotated[UserIdentity, Depends(require_pipeline_user)],
) -> ImportMissingFilesResponse:
    """Say which files and output paths a YAML import needs in this session. Stores nothing."""
    session = await _verify_session_ownership(session_id, user, request)
    catalog, plugin_snapshot = _request_plugin_policy_context(request, user)
    try:
        state = await run_sync_in_worker(composition_state_from_runtime_yaml, body.yaml)
    except RuntimeYamlImportError as exc:
        raise _runtime_yaml_import_error(exc) from exc
    _reject_imported_plugin_policy(state, catalog, plugin_snapshot)
    _check_pasted_yaml_reviews(state)
    _reject_imported_protection_route(state, catalog)
    state = await run_sync_in_worker(require_draft_that_can_be_opened, state, dialect=request.app.state.session_engine.dialect)
    return await run_sync_in_worker(
        _files_missing_from_import,
        state,
        yaml_text=body.yaml,
        catalog=catalog,
        data_dir=str(request.app.state.settings.data_dir),
        session_id=str(session.id),
    )


def require_draft_that_can_be_opened(
    state: CompositionState,
    *,
    dialect: Dialect,
    remedy: str = "Correct the YAML file and import it again.",
    prompt_remedy: str | None = None,
) -> CompositionState:
    """Return the draft as it will open, or refuse it before anything is stored.

    Both ask ``qualify_editable_checkpoint``. An unfinished or faulty draft
    that can be opened passes.
    """
    try:
        stored = preview_stored_graph(state, dialect)
    except CompositionRestoreError:
        problems = []
    else:
        if qualify_editable_checkpoint(stored).eligible:
            excess = new_long_inline_prompt(None, stored)
            if excess is not None:
                node_id, field, words, characters = excess
                advice = prompt_remedy or (
                    f"Shorten the inline prompt to at most {INLINE_PROMPT_MAX_WORDS} words and "
                    f"{INLINE_PROMPT_MAX_CHARACTERS} prose characters. Alternatively, save the complete text "
                    f"in a UTF-8 text file, remove {field} from the step's YAML options and upload the file "
                    f'to the session. In the import request set inline_blob_bindings["node:{node_id}.options.{field}"] '
                    f'to {{"blob_id": "the uploaded file ID"}}. {remedy}'
                )
                raise HTTPException(
                    status_code=400,
                    detail=f"Step {node_id}, {field} has {words} words and {characters} prose characters. {advice}",
                )
            return stored
        problems = [f"{sentence.removesuffix('.')}." for _, sentence in checkpoint_identity_problems(stored)]
        queues = [node.id for node in stored.nodes if node.node_type == "queue"]
        if any(name != name.lower() for name in (*stored.sources, *(output.name for output in stored.outputs), *queues)):
            problems.append("Sources, outputs and queues take names in lower case, and two names may not differ only in capitals.")
    raise HTTPException(
        status_code=400,
        detail=" ".join(
            [
                "This pipeline was not imported, because it could not be opened afterwards.",
                *(problems or ["Its content cannot be stored as it is written."]),
                remedy,
            ]
        ),
    )


async def seed_state_from_runtime_yaml(
    *,
    session: SessionRecord,
    body: ImportStateYamlRequest,
    request: Request,
    user: UserIdentity,
    composer_meta_updates: ComposerSeedMetaUpdates | None = None,
) -> CompositionStateResponse:
    """Seed through the YAML import validators, stamping exact text ingress.

    Library forks and shared-graph imports use this same path and attach
    their provenance to the first state write. No second state or alternate
    graph importer exists.
    """
    service: SessionServiceProtocol = request.app.state.session_service
    # Everything that can raise before the body runs is resolved BEFORE the
    # lease exists: the lease self-renews until closed, and only the
    # try/finally below closes it, so a raise between acquire and that try
    # would refuse every later COMPOSE writer on this session until restart.
    catalog, plugin_snapshot = _request_plugin_policy_context(request, user)
    compose_lock = await _get_session_compose_lock_registry(request).get_lock(str(session.id))
    lease = await SessionOperationLease.acquire(
        service.session_operation_authority,
        session_id=session.id,
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id=service.session_operation_owner_instance_id,
        lease_seconds=service.session_operation_lease_seconds,
    )
    try:
        async with compose_lock:
            try:
                imported_state = await run_sync_in_worker(composition_state_from_runtime_yaml, body.yaml)
            except RuntimeYamlImportError as exc:
                raise _runtime_yaml_import_error(exc) from exc
            secret_service = request.app.state.scoped_secret_resolver
            env_ref_names = frozenset(item.name for item in secret_service.list_refs(str(user.user_id)))
            await run_sync_in_worker(
                require_no_credential_material_in_state,
                imported_state,
                surface="composer_yaml_import",
                env_ref_names=env_ref_names,
            )
            _reject_imported_plugin_policy(imported_state, catalog, plugin_snapshot)
            _check_pasted_yaml_reviews(imported_state)
            _reject_imported_protection_route(imported_state, catalog)
            marked, damaged = await run_sync_in_worker(_checked_marker_options, imported_state, body.yaml)
            await _check_pasted_inline_prompt_files(
                imported_state,
                request=request,
                session_id=session.id,
                session_operation_context=lease.context,
            )
            imported_state = await _state_with_imported_source_blobs(
                imported_state,
                source_blob_ids=body.source_blob_ids,
                request=request,
                session_id=session.id,
                session_operation_context=lease.context,
            )
            imported_state = await _state_with_imported_inline_blobs(
                imported_state,
                inline_blob_bindings=body.inline_blob_bindings,
                request=request,
                session_id=session.id,
                session_operation_context=lease.context,
            )
            imported_state = await _state_with_imported_source_blob_rows(
                imported_state,
                source_blob_rows=body.source_blob_rows,
                request=request,
                session_id=session.id,
                session_operation_context=lease.context,
            )
            imported_state = _state_with_imported_sink_paths(
                imported_state,
                sink_path_bindings=body.sink_path_bindings,
                data_dir=str(request.app.state.settings.data_dir),
                session_id=session.id,
            )
            # The bindings above add file markers and paths the scan before them
            # did not see. Scan the state as it will be stored, so the import
            # never saves a state the read side then refuses to open.
            await run_sync_in_worker(
                require_no_credential_material_in_state,
                imported_state,
                surface="composer_yaml_import",
                env_ref_names=env_ref_names,
            )
            imported_state = await run_sync_in_worker(
                require_draft_that_can_be_opened, imported_state, dialect=request.app.state.session_engine.dialect
            )
            _reject_redacted_sources_without_rebind(imported_state, yaml_text=body.yaml)
            _reject_unanswered_lost_prompts(
                imported_state,
                marked=marked,
                damaged=damaged,
                common_prompt_queries=body.common_prompt_queries,
            )
            _reject_unbound_blob_storage_sources(
                imported_state,
                data_dir=str(request.app.state.settings.data_dir),
            )
            _reject_disallowed_source_paths(
                imported_state,
                data_dir=str(request.app.state.settings.data_dir),
                session_id=str(session.id),
            )
            _reject_fabricated_secret_literals(
                imported_state,
                secret_service=secret_service,
                user_id=str(user.user_id),
            )
            _reject_file_inject_content_not_uploaded(imported_state)
            imported_state = await run_sync_in_worker(with_prompt_shield_reviews, imported_state, plugin_snapshot)
            # Import must be atomic with respect to review recoverability. Reuse
            # the generic Composer surfacer's own pure site-to-writer mapping so a
            # pending site that cannot become a consumable event is rejected before
            # the composition state is saved.
            from elspeth.web.composer.interpretation_surfacing import prepare_pending_interpretation_event_drafts_for_state

            try:
                unsurfaceable_sites = await _review_debt_sites_off_loop(
                    imported_state,
                    request=request,
                    timeout_detail=_IMPORT_REVIEW_DEBT_TIMEOUT_DETAIL,
                    surface_origin=InterpretationSurfaceOrigin.YAML_IMPORT,
                )
            except InterpretationReviewCapacityError as exc:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Imported YAML requires source data-contract analysis beyond the bounded work limit. "
                        "Reduce the source/required-field combination or declare explicit source schemas."
                    ),
                ) from exc
            except InterpretationReviewIntegrityError as exc:
                raise HTTPException(
                    status_code=400,
                    detail="Imported YAML contains malformed interpretation review metadata.",
                ) from exc
            except (InvariantError, KeyError, TypeError, ValueError) as exc:
                # These remain invariant failures for internally persisted state.
                # At this route the state is untrusted YAML, so reject statically
                # without echoing its field names or values.
                raise HTTPException(
                    status_code=400,
                    detail="Imported YAML contains malformed interpretation review metadata.",
                ) from exc
            if unsurfaceable_sites:
                site_labels = ", ".join(f"{site.component_id}:{site.kind.value}" for site in unsurfaceable_sites)
                if any(site.kind is InterpretationKind.VAGUE_TERM for site in unsurfaceable_sites):
                    advice = "Replace {{interpretation:<term>}} with the words you mean, then import again."
                    if any(site.kind is not InterpretationKind.VAGUE_TERM for site in unsurfaceable_sites):
                        advice += (
                            " Each other listed review marks a step that cannot be imported as written; repair or remove that step first."
                        )
                    raise HTTPException(status_code=400, detail=f"Reviews cannot be surfaced for {site_labels}. {advice}")
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Imported YAML contains pending interpretation review site(s) that cannot be surfaced: "
                        f"{site_labels}. Each listed step cannot be imported as written. Every prompt of such a step must be text, and a hand-written "
                        "interpretation_requirements entry must fit its step. Repair the step and import again."
                    ),
                )

            # A malformed prompt can also leave the step with no review site.
            for node in imported_state.nodes:
                if node.plugin != "llm":
                    continue
                for path, value in _surface_slots(node.options):
                    if value is not None and type(value) is not str and not _is_inline_prompt_blob(value):
                        raise HTTPException(status_code=400, detail=f"Step {node.id!r} needs text or a prompt file for {path}.")

            state_data, _validation = await _state_data_from_composer_state(
                imported_state,
                settings=request.app.state.settings,
                secret_service=request.app.state.scoped_secret_resolver,
                user_id=str(user.user_id),
                session_id=session.id,
                plugin_snapshot=plugin_snapshot,
                profile_registry=request.app.state.operator_profile_registry,
                catalog=request.app.state.catalog_service,
                runtime_preflight=None,
                preflight_exception_policy="persist_invalid",
                initial_version=imported_state.version,
                telemetry_source="compose",
            )
            interpretation_drafts = prepare_pending_interpretation_event_drafts_for_state(
                imported_state,
                surface_origin=InterpretationSurfaceOrigin.YAML_IMPORT,
                model_identifier=None,
                model_version=None,
                provider=None,
                composer_skill_hash=None,
            )
            ingress = compartment_ingress_record(body.yaml, own_compartment_id=request.app.state.settings.compartment_id)
            seed_meta_updates: SeedIngressUpdate = (
                {"ingress": ingress} if composer_meta_updates is None else {**composer_meta_updates, "ingress": ingress}
            )
            state_data = replace(
                state_data,
                composer_meta=merge_composer_meta_updates(state_data.composer_meta, seed_meta_updates),
            )
            try:
                response_state = await service.save_composition_state_with_interpretations(
                    session.id,
                    state_data,
                    provenance="session_seed",
                    interpretations=interpretation_drafts,
                    session_operation_context=lease.context,
                )
            except PromptFileReviewStale as exc:
                raise _import_prompt_file_review_refusal(imported_state, node_id=exc.node_id) from exc
            except PromptFileTooLargeError as exc:
                raise await _import_prompt_file_too_large_refusal(
                    imported_state,
                    exc,
                    request=request,
                    session_id=session.id,
                    session_operation_context=lease.context,
                ) from exc
            return _state_response(response_state, policy_catalog=catalog)
    finally:
        await lease.close()


# The validation code for a malformed marker (``<category>_inline_blob_content``), reused: same cause,
# reported here before anything is saved. ``inline_blob_not_text`` is reused by this route the same way.
IMPORT_MALFORMED_INLINE_BLOB_CODE = "malformed_inline_blob_content"
IMPORT_PROMPT_FILE_UNVERIFIED = "import_prompt_file_unverified"


_REFUSAL_FIELD_PATH_LIMIT = 5
# The import asks for an answer for each of these, so the message shows them all in any real step.
_LOST_PROMPT_LIMIT = 200
_REFUSAL_FIELD_PATH_UNSAFE = re.compile(r"[^A-Za-z0-9_.:-]")


def _bounded_field_path_list(field_paths: tuple[str, ...], *, limit: int = _REFUSAL_FIELD_PATH_LIMIT) -> str:
    """Render field paths for a refusal message: a fixed number of them, each whole.

    At most ``limit`` paths are shown, followed by the
    exact count of the rest; importing again after fixing those shown lists
    the next ones. A path is never cut, because the user has to find it in
    their YAML: its length is bounded only by the request that carried it.
    Every character outside letters, digits and ``_ . : -`` becomes ``?``, so
    a name can neither break the sentence nor carry markup, whitespace or
    control characters into it.
    """
    shown = [_REFUSAL_FIELD_PATH_UNSAFE.sub("?", field_path) for field_path in field_paths[:limit]]
    rendered = ", ".join(shown)
    remaining = len(field_paths) - len(shown)
    return f"{rendered} and {remaining} more" if remaining else rendered


def _prompt_file_field_paths(state: CompositionState, node_id: str | None) -> tuple[str, ...]:
    """The file-backed prompt fields of the node the card writer refused, as field paths."""
    if node_id is None:
        return ()
    return tuple(
        f"node:{node.id}.options.{path}"
        for node in state.nodes
        if node.id == node_id
        for path in prompt_file_binding_paths(deep_thaw(node.options))
    )


def _import_prompt_file_review_refusal(state: CompositionState, *, node_id: str | None) -> HTTPException:
    """Say why an imported prompt file's review card could not be written.

    The card writer refuses a file-backed prompt it holds no verified bytes
    for with ``PromptFileReviewStale``, the class an approval uses for "this
    file changed since it was reviewed; review it again". Nothing has been
    reviewed during an import, so that instruction names no step the user can
    take, and uncaught it was a 500. Each cause is reported under a code that
    names it, never as ``prompt_file_review_stale``. The whole import rolls
    back either way: the state and its review cards commit together.

    Malformed reference (400): some ``blob_ref`` mapping in the YAML is not a
    complete file marker, so no file in the state could be read. The field
    paths are named; values are not echoed. A path is built from names the
    YAML's author chose (node ids, source and sink names, option keys), so
    the list is bounded by :func:`_bounded_field_path_list`.

    Unverified file (409): every marker is well-formed, but a prompt file's
    stored contents did not match its marker or could not be read back. The
    card writer stops at the first node it cannot verify and names it
    (``node_id``); that node's file-backed prompt fields are listed. Which of
    them failed, and whether a later node would also fail, is not known here
    without reading the files again, and the message says so.
    """
    malformed = malformed_inline_blob_marker_paths(InlinePreflightState.from_composition_state(state))
    if malformed:
        return HTTPException(
            status_code=400,
            detail={
                "error_code": IMPORT_MALFORMED_INLINE_BLOB_CODE,
                "message": (
                    "Imported YAML holds a file reference that is not a complete file marker at: "
                    f"{_bounded_field_path_list(malformed)}. "
                    "Nothing was imported. A file reference inside options needs blob_ref, mode: inline_content and the "
                    "file's sha256; or remove it from the YAML, import again and attach the file in this session."
                ),
            },
        )
    unverified = _prompt_file_field_paths(state, node_id)
    where = f" at: {_bounded_field_path_list(unverified)}" if unverified else ""
    return HTTPException(
        status_code=409,
        detail={
            "error_code": IMPORT_PROMPT_FILE_UNVERIFIED,
            "message": (
                f"Imported YAML binds a prompt file that could not be verified against its reference{where} (a file is "
                "missing, not ready, or its contents differ from the sha256 in the YAML), so its review could not be "
                "prepared. Later steps were not checked. Nothing was imported. Remove that file reference from the "
                "YAML and import again, then attach the file to the prompt in this session. An API caller can "
                "instead bind the file by id in inline_blob_bindings."
            ),
        },
    )


async def _import_prompt_file_too_large_refusal(
    state: CompositionState,
    exc: PromptFileTooLargeError,
    *,
    request: Request,
    session_id: UUID,
    session_operation_context: SessionOperationContext,
) -> HTTPException:
    """Refuse an import whose prompt file is over an inline size cap (413), never a 500.

    The card writer cannot prepare a review for a prompt file no run could
    use, and the state and its cards commit together, so nothing is
    imported. The code is the card writer's own (``prompt_file_too_large``,
    as the prompt-file save route reports it). For the pipeline total the
    message gives the figures every other site gives: the total of the
    imported state's file-held text, counted once per binding, the cap and
    the number of bindings, read from this session's blob records. If a
    bound file cannot be read here the figures are not known, and the
    message names the cap alone.
    """
    message = f"{exc} Nothing was imported."
    if exc.aggregate:
        figures = await _imported_inline_text_total(
            state, request=request, session_id=session_id, session_operation_context=session_operation_context
        )
        if figures is not None:
            total, bindings = figures
            message = f"{inline_blob_total_refusal(total, exc.limit_bytes, bindings)} Nothing was imported."
    return HTTPException(status_code=413, detail={"error_code": exc.error_code, "message": message})


async def _imported_inline_text_total(
    state: CompositionState,
    *,
    request: Request,
    session_id: UUID,
    session_operation_context: SessionOperationContext,
) -> tuple[int, int] | None:
    """``(total bytes, bindings)`` of the state's file-held text, per binding; None if a file cannot be read."""
    refs = inline_blob_refs(InlinePreflightState.from_composition_state(state))
    blob_service: BlobServiceProtocol | None = request.app.state.blob_service
    if not refs or blob_service is None:
        return None
    sizes: dict[UUID, int] = {}
    total = 0
    bindings = 0
    for ref in refs:
        if ref.blob_id not in sizes:
            try:
                record = await blob_service.get_blob(ref.blob_id, session_operation_context=session_operation_context)
            except BlobNotFoundError:
                return None
            if record.session_id != session_id:
                return None
            sizes[ref.blob_id] = record.size_bytes
        total += sizes[ref.blob_id]
        bindings += 1
    return total, bindings


def _reject_file_inject_content_not_uploaded(state: CompositionState) -> None:
    """Refuse an imported ``file_inject`` node whose content is not an attached upload.

    In the composer a ``file_inject`` entry admits only a user-uploaded file,
    and no ``default_content`` (``file_inject_state_refusals``, the predicate
    /validate and run admission apply). Literal content in pasted YAML would
    reach row data, and from there a prompt, with no review, so it is refused
    here with what a person can do about it. An ``inline_content`` marker is
    left untouched: which blob it names is judged where the blob is resolved.
    """
    refusals = file_inject_state_refusals(state)
    if not refusals:
        return
    refusal = refusals[0]
    if refusal.cause == "default_content":
        action = 'Remove default_content from the YAML and use on_miss: "null" (that string) or on_miss: "fail", then import again.'
    elif refusal.cause == "unaddressable_entry":
        action = f"Rename the entry in the YAML to a name of that form and import again. {FILE_INJECT_ENTRY_RENAME_CONSEQUENCE}"
    else:
        action = (
            f"Remove '{refusal.option_path}' from the YAML and import again, upload the file in this session, then attach it to that entry."
        )
    raise HTTPException(
        status_code=400,
        detail=(
            f"Imported YAML: file_inject node '{refusal.node_name}' option '{refusal.option_path}' is refused: "
            f"{refusal.problem}. In the composer, file_inject content must be a file the user uploaded. {action}"
        ),
    )


def _check_pasted_yaml_reviews(state: CompositionState) -> None:
    _reject_malformed_interpretation_requirements(state)
    _reject_unusable_interpretation_requirements(state)
    _reject_resolved_interpretation_requirements(state)


def _reject_malformed_interpretation_requirements(state: CompositionState) -> None:
    """Reject hand-written ``interpretation_requirements`` rows that this
    module's own schema would refuse, BEFORE persistence (elspeth-ae5160c3cb).

    Legitimate exports never carry requirement rows (``strip_authoring_options``
    removes them at export) and the importer's auto-stagers only emit
    well-formed rows, so any malformed row here was hand-written into the
    pasted document. Sources and nodes cross the same untrusted YAML boundary;
    checking only nodes would turn a malformed source row into a later 500.
    Rejecting outright is the same
    stricter-than-the-tool-path posture as ``_reject_fabricated_secret_literals``
    for this paste-facing entry point — and it guarantees the post-persist
    surfacing pass below can parse every row without a post-persist failure
    path. Audit hygiene: name the component, never echo row content.
    """
    components: list[tuple[str, SourceSpec | NodeSpec]] = [
        *((f"Source '{source_name}'", source) for source_name, source in state.sources.items()),
        *((f"Node '{node.id}'", node) for node in state.nodes),
    ]
    for component, spec in components:
        if isinstance(spec, SourceSpec):
            try:
                _source_authoring_metadata(spec.options)
            except (KeyError, TypeError, ValueError) as exc:
                raise HTTPException(
                    status_code=400,
                    detail=f"{component} carries malformed source_authoring metadata. Remove the source_authoring block and re-import.",
                ) from exc
        try:
            parse_interpretation_requirements(spec.options)
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{component} carries a malformed interpretation_requirements entry. "
                    "Remove the hand-written interpretation_requirements block and re-import; "
                    "the importer stages review requirements itself."
                ),
            ) from exc


def _reject_unusable_interpretation_requirements(state: CompositionState) -> None:
    """Refuse well-formed review rows that no reader of the saved state accepts.

    A ``pipeline_decision`` row needs a registered term: any other term can
    never be resolved, and every later load refuses the whole session for it.
    A sink holds no reviews: every later edit of the graph refuses a state
    in which one does. Refusing both here keeps the saved pipeline that was
    there. Audit hygiene: name the component, never echo row content.
    """
    for output in state.outputs:
        if INTERPRETATION_REQUIREMENTS_KEY in output.options:
            raise HTTPException(
                status_code=400,
                detail=f"Sink '{output.name}' carries interpretation_requirements, which only sources and nodes hold. "
                "Remove the block and re-import.",
            )
    components: list[tuple[str, SourceSpec | NodeSpec]] = [
        *((f"Source '{source_name}'", source) for source_name, source in state.sources.items()),
        *((f"Node '{node.id}'", node) for node in state.nodes),
    ]
    for component, spec in components:
        for ref in stored_decision_review_refs(spec, component_id=component):
            error = composer_pipeline_decision_user_term_error(user_term=ref.user_term, context=component)
            if error is not None:
                raise HTTPException(status_code=400, detail=error)


def _reject_resolved_interpretation_requirements(state: CompositionState) -> None:
    """Refuse hand-written ``status: resolved`` review rows in pasted YAML.

    A resolved row is resolver-owned evidence: it records that the user
    accepted a card, citing the interpretation event that did so. Pasted YAML
    carries no such event, and the run gate (``materialize_state_for_execution``)
    trusts a coherent resolved row without consulting the events table, so
    admitting one would let the document approve its own prompt and model
    reviews and persist review evidence for events that never happened. The
    Composer tool path refuses the same "resolver-owned status 'resolved'" at
    admission; this is that refusal at the paste-facing import boundary.

    Refused rather than demoted to a pending shell: legitimate exports never
    carry requirement rows (``strip_authoring_options``), so a resolved row is
    always hand-written, and silently rewriting pasted input would hide that.
    Hand-written PENDING rows stay importable. Must run after
    ``_reject_malformed_interpretation_requirements`` so every row parses.
    Audit hygiene: name the component, never echo row content.
    """
    components = [
        *((f"Source '{source_name}'", source.options) for source_name, source in state.sources.items()),
        *((f"Node '{node.id}'", node.options) for node in state.nodes),
    ]
    for component, options in components:
        requirements = parse_interpretation_requirements(options)
        if requirements is None:
            continue
        if any(requirement["status"] != "pending" for requirement in requirements):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{component} carries a hand-written interpretation_requirements entry with status "
                    "'resolved'. Imported YAML may stage pending review requirements only; remove the "
                    "resolved entry and re-import, then resolve the review cards in this session."
                ),
            )


@router.post(
    "/{session_id}/state/e2e-seed",
    response_model=CompositionStateResponse,
    include_in_schema=False,
)
async def seed_state_for_e2e(
    session_id: UUID,
    request: Request,
    user: Annotated[UserIdentity, Depends(require_pipeline_user)],
) -> CompositionStateResponse:
    """Test-only state seed endpoint for Playwright-managed E2E runs."""
    if not request.app.state.settings.e2e_state_seed_enabled:
        raise HTTPException(status_code=404, detail="Not found")

    session = await _verify_session_ownership(session_id, user, request)
    catalog, plugin_snapshot = _request_plugin_policy_context(request, user)
    service: SessionServiceProtocol = request.app.state.session_service
    # Body parse and lock lookup precede the self-renewing lease for the same
    # reason as import_state_yaml: only the try/finally below closes it.
    try:
        body = SeedCompositionStateRequest.model_validate(await request.json())
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Invalid seed request JSON") from exc
    compose_lock = await _get_session_compose_lock_registry(request).get_lock(str(session.id))
    lease = await SessionOperationLease.acquire(
        service.session_operation_authority,
        session_id=session.id,
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id=service.session_operation_owner_instance_id,
        lease_seconds=service.session_operation_lease_seconds,
    )
    try:
        async with compose_lock:
            # Client-supplied JSON: a composition that cannot be restored is the
            # caller's malformed input (400), not stored-data corruption.
            try:
                seeded_state = CompositionState.from_dict(body.state)
            except CompositionRestoreError as exc:
                raise HTTPException(status_code=400, detail="Invalid composition state JSON") from exc
            _reject_imported_plugin_policy(seeded_state, catalog, plugin_snapshot)
            _reject_malformed_interpretation_requirements(seeded_state)
            _reject_imported_protection_route(seeded_state, catalog)

            _reject_unbound_blob_storage_sources(
                seeded_state,
                data_dir=str(request.app.state.settings.data_dir),
            )
            _reject_disallowed_source_paths(
                seeded_state,
                data_dir=str(request.app.state.settings.data_dir),
                session_id=str(session.id),
            )
            _reject_fabricated_secret_literals(
                seeded_state,
                secret_service=request.app.state.scoped_secret_resolver,
                user_id=str(user.user_id),
            )
            _reject_file_inject_content_not_uploaded(seeded_state)
            _reject_unusable_interpretation_requirements(seeded_state)
            seeded_state = await run_sync_in_worker(with_prompt_shield_reviews, seeded_state, plugin_snapshot)
            from elspeth.web.composer.interpretation_surfacing import prepare_pending_interpretation_event_drafts_for_state

            try:
                unsurfaceable_sites = await _review_debt_sites_off_loop(
                    seeded_state,
                    request=request,
                    timeout_detail=_SEED_REVIEW_DEBT_TIMEOUT_DETAIL,
                )
            except (InvariantError, KeyError, TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail="Invalid composition state JSON") from exc
            if unsurfaceable_sites:
                raise HTTPException(status_code=400, detail="Composition state contains review debt that cannot be surfaced")

            state_data, _validation = await _state_data_from_composer_state(
                seeded_state,
                settings=request.app.state.settings,
                secret_service=request.app.state.scoped_secret_resolver,
                user_id=str(user.user_id),
                session_id=session.id,
                plugin_snapshot=plugin_snapshot,
                profile_registry=request.app.state.operator_profile_registry,
                catalog=request.app.state.catalog_service,
                runtime_preflight=None,
                preflight_exception_policy="persist_invalid",
                initial_version=seeded_state.version,
                telemetry_source="state_seed",
            )
            interpretation_drafts = prepare_pending_interpretation_event_drafts_for_state(
                seeded_state,
                surface_origin=InterpretationSurfaceOrigin.E2E_SEED,
                model_identifier=None,
                model_version=None,
                provider=None,
                composer_skill_hash=None,
            )
            state_record = await service.save_composition_state_with_interpretations(
                session.id,
                state_data,
                provenance="session_seed",
                interpretations=interpretation_drafts,
                session_operation_context=lease.context,
            )
            return _state_response(state_record, policy_catalog=catalog)
    finally:
        close_error: BaseExceptionGroup[BaseException] | None = None
        try:
            await lease.close()
        except BaseExceptionGroup as error:
            close_error = error
        if close_error is not None:
            with preserve_http_exception_context(close_error):
                raise reduce_for_http(close_error, method=request.method, route=http_route_template(request))


async def _require_yaml_export_preflight(
    state: CompositionState,
    *,
    request: Request,
    session_id: UUID,
    user_id: str,
    plugin_snapshot: PluginAvailabilitySnapshot,
    session_operation_context: SessionOperationContext,
) -> None:
    """Validate with verified inline bytes under the export's existing lease.

    The check knows the names of the user's secrets, never a value: it gets
    no resolver.
    """

    def metadata_hint(blob_id: UUID) -> tuple[str, str | None, int] | None:
        blob_service: BlobServiceProtocol = request.app.state.blob_service
        try:
            record = blob_service.get_blob_sync(blob_id, session_operation_context)
        except BlobNotFoundError:
            return None
        if type(record) is not BlobRecord:
            raise TypeError("BlobServiceProtocol.get_blob_sync() must return BlobRecord")
        if record.id != blob_id or record.session_id != session_id:
            raise AuditIntegrityError("YAML export inline blob metadata crossed a custody boundary")
        return record.status, record.content_hash, record.size_bytes

    def read_blob(blob_id: UUID) -> tuple[BlobRecord, bytes]:
        blob_service: BlobServiceProtocol = request.app.state.blob_service
        record, content = blob_service.read_blob_content_sync(blob_id, session_operation_context)
        if type(record) is not BlobRecord or type(content) is not bytes:
            raise TypeError("BlobServiceProtocol.read_blob_content_sync() must return BlobRecord and bytes")
        if record.id != blob_id:
            raise AuditIntegrityError("YAML export inline blob read returned a different identity")
        return record, content

    async def preflight() -> ValidationResult:
        snapshot = await run_sync_in_worker(
            prepare_session_inline_blob_snapshot,
            InlinePreflightState.from_composition_state(state),
            session_id=session_id,
            read_blob=read_blob,
            metadata_hint=metadata_hint,
        )
        secret_service: WebSecretResolver = request.app.state.scoped_secret_resolver
        secrets = await run_sync_in_worker(secret_service.list_refs, user_id)
        return await _runtime_preflight_for_state(
            state,
            settings=request.app.state.settings,
            secret_service=None,
            deferred_secret_values=DeferredSecretValueValidation(secret_names=frozenset(item.name for item in secrets)),
            user_id=None,
            session_id=session_id,
            plugin_snapshot=plugin_snapshot,
            profile_registry=request.app.state.operator_profile_registry,
            catalog=request.app.state.catalog_service,
            blob_get_content=snapshot.content if snapshot is not None else None,
        )

    try:
        runtime_validation = await asyncio.wait_for(
            preflight(),
            timeout=request.app.state.settings.composer_runtime_preflight_timeout_seconds,
        )
    except (
        TimeoutError,
        OSError,
        PluginConfigError,
        PluginNotFoundError,
        GraphValidationError,
    ) as exc:
        _record_composer_runtime_preflight_telemetry(
            "exception",
            source="yaml_export",
            exception_class=type(exc).__name__,
        )
        raise HTTPException(
            status_code=409,
            detail="Runtime preflight could not complete; YAML export aborted.",
        ) from exc
    _record_composer_runtime_preflight_telemetry(
        "passed" if runtime_validation.is_valid else "failed",
        source="yaml_export",
    )
    if not runtime_validation.is_valid:
        if is_pending_interpretation_handoff(runtime_validation):
            review = next(item for item in runtime_validation.readiness.blockers if item.code == INTERPRETATION_REVIEW_PENDING_CODE)
            decision = f"the decision for {review.component_id!r}" if review.component_id is not None else "each open decision"
            raise HTTPException(status_code=409, detail=f"Answer {decision} on its card in chat before exporting YAML.")
        raise HTTPException(
            status_code=409,
            detail="Current composition state failed runtime preflight. Fix validation errors before exporting YAML.",
        )


async def _verified_yaml_export_blob_ids(
    state: CompositionState,
    *,
    request: Request,
    session_id: UUID,
    session_operation_context: SessionOperationContext,
) -> dict[str, str]:
    """Verify every public-export blob sidecar entry against live custody."""
    source_blob_ids: dict[str, str] = {}
    parsed_blob_ids: list[tuple[str, SourceSpec, UUID]] = []
    for source_name, source in state.sources.items():
        if "blob_ref" not in source.options:
            continue
        blob_ref = _canonical_blob_id(source.options["blob_ref"], field_name="YAML export source blob_ref")
        source_blob_ids[source_name] = blob_ref
        parsed_blob_ids.append((source_name, source, UUID(blob_ref)))

    if not parsed_blob_ids:
        return source_blob_ids
    blob_service: BlobServiceProtocol = request.app.state.blob_service
    for name, source, blob_id in parsed_blob_ids:
        try:
            blob = await blob_service.get_blob(blob_id, session_operation_context=session_operation_context)
        except BlobNotFoundError:
            detail = f"Source '{name}' is missing its file. Upload a replacement and ask Composer to use it for '{name}' before exporting."
            raise HTTPException(status_code=409, detail=detail) from None
        # ``BlobServiceProtocol`` is structural, so an implementation could
        # hand back anything; ``BlobRecord`` is an owned, unsubclassed frozen
        # dataclass, so exact-type is the closed check (ADR-032) and it fails
        # closed — anything else aborts the export.
        if type(blob) is not BlobRecord:
            raise TypeError("BlobServiceProtocol.get_blob() must return BlobRecord")
        source_paths = {
            value for key in SOURCE_LOCAL_PATH_OPTION_KEYS if key in source.options and type(value := source.options[key]) is str
        }
        if (
            blob.id != blob_id
            or blob.session_id != session_id
            or blob.status != "ready"
            or type(storage_path := blob.storage_path) is not str
            or storage_path not in source_paths
        ):
            raise AuditIntegrityError("YAML export blob custody verification failed")
    return source_blob_ids


@router.get("/{session_id}/state/yaml")
async def get_state_yaml(
    session_id: UUID,
    request: Request,
    user: Annotated[UserIdentity, Depends(require_pipeline_user)],
) -> StateYamlResponse:
    """Get YAML representation of the current composition state (M1).

    Runs runtime preflight on the exact CompositionState reconstructed
    from the persisted record, then generates deterministic public YAML via
    generate_public_yaml() against that same snapshot. YAML export preflight
    deliberately does not receive the scoped secret resolver: export
    serializes secret_ref markers, and a rejected preflight response must
    not expose resolved secret values through plugin validation prose.
    The two operations see the same Python object — there is no re-fetch
    between preflight and serialization, so a state that passes the gate
    is byte-identical to the state that gets serialized.
    """
    session = await _verify_session_ownership(session_id, user, request)
    service: SessionServiceProtocol = request.app.state.session_service
    # The export records a composer-completion event, so this is a writer:
    # it takes COMPOSE authority and answers 409 while another compose is
    # live (elspeth-bf52d495a2, option A).
    lease = await SessionOperationLease.acquire(
        service.session_operation_authority,
        session_id=session.id,
        operation_kind=SessionOperationKind.COMPOSE,
        owner_instance_id=service.session_operation_owner_instance_id,
        lease_seconds=service.session_operation_lease_seconds,
    )
    try:
        graph_read = await service.read_current_composition_graph(session.id)
        if graph_read.hydration_error is not None:
            raise await _unavailable_graph(service, session.id, graph_read.head, graph_read.hydration_error)
        state_record = graph_read.record
        if state_record is None:
            raise HTTPException(status_code=404, detail="No composition state exists")
        state = _state_from_record(state_record)
        # Public YAML drops review rows. Check their terms before either
        # export branch builds the document or writes the event.
        refuse_unregistered_stored_decision_reviews(state)
        policy_catalog, plugin_snapshot = _request_plugin_policy_context(request, user)
        # Historical states must remain exportable in their authored, public form
        # even when a component is no longer enabled.  Do not instantiate or lower
        # such a component merely to serialize it for repair elsewhere.
        if not _composition_plugin_policy_findings(state, policy_catalog):
            await _require_yaml_export_preflight(
                state,
                request=request,
                session_id=session.id,
                user_id=str(user.user_id),
                plugin_snapshot=plugin_snapshot,
                session_operation_context=lease.context,
            )
        source_blob_ids = await _verified_yaml_export_blob_ids(
            state,
            request=request,
            session_id=session.id,
            session_operation_context=lease.context,
        )
        # elspeth-06f92da0d9: this route is the one consumer that hands the user a
        # document to keep, so it is where the deliberate custody redaction stops
        # being invisible — header first, then the bare projection. The marker
        # lives here rather than in ``generate_public_yaml`` because the MCP,
        # share, and acceptance-import consumers of that function must keep bare
        # bytes (see its docstring).
        compartment_header = compartment_marking_header(request.app.state.settings.compartment_id)
        export_redaction, header, guidance = public_export_notice(state)
        yaml_str = compartment_header + header + generate_public_yaml(state)

        # Audit-first and fence-first: a failed or stale COMPOSE authority
        # returns no YAML and emits no completion telemetry.
        await run_sync_in_worker(
            service.session_operation_authority.mutate,
            lease.context,
            lambda transaction: transaction.composer_completion.record_yaml_export(
                composition_state_id=state_record.id,
                actor=str(user.user_id),
                created_at=datetime.now(UTC),
            ),
        )

        # Phase 8 Sub-task 7c (telemetry-backfill: phase-6).
        # composer.session.completed_total — fires AFTER the audit
        # fenced audit transaction has committed. If that write raises,
        # control never reaches this line and the counter
        # stays at zero and the superset invariant (counter aggregates
        # over committed audit rows) is structurally enforced.
        record_session_completed(
            request.app.state.sessions_telemetry,
            completion_verb="export_yaml",
        )

        response: StateYamlResponse = {"yaml": yaml_str}
        if guidance:
            response["redaction"] = {
                "stripped_source_options": export_redaction["sources"],
                "stripped_node_options": export_redaction["nodes"],
                "stripped_output_options": export_redaction["outputs"],
                # Names from the custody-verified sidecar map; the UUID values
                # stay server-side (scrub ruling 2304d57fb).
                "blob_linked_sources": sorted(source_blob_ids),
                "rebind_guidance": guidance,
            }
        return response
    finally:
        close_error: BaseExceptionGroup[BaseException] | None = None
        try:
            await lease.close()
        except BaseExceptionGroup as error:
            close_error = error
        if close_error is not None:
            with preserve_http_exception_context(close_error):
                raise reduce_for_http(close_error, method=request.method, route=http_route_template(request))
