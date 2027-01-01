"""Composer sources plane — source-spec tool handlers and source-from-blob bridge."""

from __future__ import annotations

import codecs
import csv
import io
import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Literal, NamedTuple, TypedDict
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Engine, select

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.enums import CreationModality, is_llm_authored_creation_modality
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw, freeze_fields
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.open_mappings import PluginOptions, UnparsedObject
from elspeth.contracts.plugin_assistance import ComposerHint
from elspeth.contracts.trust_boundary import observation_boundary
from elspeth.plugins.sources.blob_rows import _ROW_FIELDS as _BLOB_ROWS_ROW_FIELDS
from elspeth.plugins.sources.csv_source import CSVSourceConfig
from elspeth.plugins.sources.field_normalization import declarable_field_name
from elspeth.plugins.sources.json_source import JSONSourceConfig
from elspeth.plugins.sources.text_source import TextSourceConfig
from elspeth.web.blobs.protocol import BlobContentMissingError
from elspeth.web.blobs.service import open_blob_custody_content, read_verified_custody_content
from elspeth.web.composer._validation_probe import is_inline_content_reference
from elspeth.web.composer.authority_hashing import project_composer_authority_payload
from elspeth.web.composer.csv_source_sample import count_file_rows
from elspeth.web.composer.inventory_response_contracts import PLUGIN_INVENTORY_RESPONSE_CONTRACT
from elspeth.web.composer.protocol import SOURCE_TEXT_EXPECTATION, ToolArgumentError
from elspeth.web.composer.redaction import (
    PatchSourceOptionsArgumentsModel,
    SetSourceArgumentsModel,
    SetSourceFromBlobArgumentsModel,
    SetSourceFromBlobsArgumentsModel,
)
from elspeth.web.composer.source_inspection import (
    BOUND_CSV_SETTINGS_CONFLICT_WARNING,
    BOUND_CSV_SETTINGS_INVALID_WARNING,
    SOURCE_INSPECTION_RESPONSE_CONTRACT,
    UNBOUND_CSV_LABEL_WARNING,
    SourceInspectionFacts,
    SourceInspectionWire,
    delimiter_for_filename,
    facts_to_dict,
    inspect_blob_content,
    inspect_csv_source_content,
)
from elspeth.web.composer.source_rebind_fit import (
    DamagedDocument,
    FileSample,
    JsonFormatMisfit,
    RebindFit,
    csv_rebind_fit,
    encoding_fit,
    json_format_misfit,
    json_rebind_fit,
    shown_encoding,
)
from elspeth.web.composer.state import (
    CompositionState,
    SourceSpec,
    validate_composer_source_name,
)
from elspeth.web.composer.tools._common import (
    _INTERPRETATION_REQUIREMENTS_OWNERSHIP_SCHEMA_NOTE,
    _SERVER_OWNED_SOURCE_OPTION_KEYS,
    _SOURCE_BLOB_REF_OPTION_KEY,
    _SOURCE_BLOBS_OPTION_KEY,
    _SOURCE_VALIDATION_FAILURE_DESCRIPTION,
    _STEP_DESCRIPTION_DESCRIPTION,
    _WEB_SOURCE_FILE_BINDING_MESSAGE,
    EmptyToolArgumentsModel,
    FailureRouteChoiceError,
    OmittedFailureRoute,
    ToolContext,
    ToolResult,
    _apply_merge_patch,
    _attach_post_call_hints,
    _canonical_interpretation_requirement_error,
    _canonicalize_authored_interpretation_requirements,
    _discovery_result,
    _echoed_metadata_note,
    _failure_result,
    _mutation_result,
    _normalize_echoed_interpretation_requirements,
    _options_with_pending_requirement,
    _path_policy_refusal_message,
    _pending_interpretation_requirement,
    _plugin_selection_violation,
    _prevalidate_source_for_context,
    _prohibited_section,
    _RejectionOperation,
    _resolver_owned_interpretation_requirement_error,
    _saved_graph_credential_wiring_contract_failure,
    _saved_graph_plugin_policy_failure,
    _saved_graph_rejection_result,
    _source_options_for_prevalidation,
    _source_review_requirement_id,
    _validate_source_path,
    resolve_failure_route_choice,
    review_reconciliation_failure_message,
    supplied_failure_route,
)
from elspeth.web.composer.tools.binding import bind_arguments
from elspeth.web.composer.tools.blob_mutation_responses import SET_SOURCE_FROM_BLOB_RESPONSE, SET_SOURCE_FROM_BLOBS_RESPONSE
from elspeth.web.composer.tools.blobs import (
    _BLOB_ID_UUID_ERROR,
    BlobToolRecord,
    _blob_row_to_tool_dict,
    _locked_read_ready_blob,
    _PreparedBlobCreate,
    _sync_get_blob,
)
from elspeth.web.composer.tools.declarations import (
    ToolDeclaration,
    ToolKind,
)
from elspeth.web.composer.tools.generation import (
    _csv_source_columns,
    _csv_source_delimiter,
    _csv_source_encoding,
    _csv_source_skip_rows,
)
from elspeth.web.composer.tools.graph_mutation_responses import CLEAR_SOURCE_RESPONSE, PATCH_SOURCE_OPTIONS_RESPONSE, SET_SOURCE_RESPONSE
from elspeth.web.credential_guard import CredentialMaterialRefused, require_no_credential_material
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    SOURCE_AUTHORING_KEY,
    SourceAuthoringMetadata,
    reconcile_authoritative_reviews,
    source_component_id,
)
from elspeth.web.provider_config_policy import (
    web_aws_s3_endpoint_url_policy_error,
)
from elspeth.web.resource_identity import canonical_resource_uuid
from elspeth.web.sessions.models import blobs_table

_INSPECT_SOURCE_MAX_BYTES = 8 * 1024
_INLINE_CSV_HEADER_READ_BYTES = 64 * 1024
_CSV_FIELD_MAX_CHARS = 64 * 1024
_CSV_MAX_COLUMNS = 4096
_INLINE_CSV_CANDIDATE_SCAN_LIMIT = 50
_SOURCE_OPTION_KEYS_NOTE: Final[str] = " Omit server-owned source options: " + ", ".join(sorted(_SERVER_OWNED_SOURCE_OPTION_KEYS)) + "."
_SOURCE_BINDING_NOTE: Final[str] = (
    " Each source takes blob_id. Only singular source takes inline_blob." + _INTERPRETATION_REQUIREMENTS_OWNERSHIP_SCHEMA_NOTE
)
_PIPELINE_SOURCE_OPTIONS_SCHEMA_NOTE: Final[str] = _SOURCE_OPTION_KEYS_NOTE + _SOURCE_BINDING_NOTE
_SOURCE_OPTIONS_OWNERSHIP_SCHEMA_NOTE: Final[str] = (
    _SOURCE_OPTION_KEYS_NOTE + " Use set_source_from_blob or set_source_from_blobs if offered." + _SOURCE_BINDING_NOTE
)


class _CsvContentBoundaryError(ValueError):
    """One redacted domain error for unsafe or malformed CSV content."""


class _CsvParseIncompleteError(_CsvContentBoundaryError):
    """The csv module could not complete a record from the supplied content
    because its input ended (e.g. an unterminated quoted field). Distinct from
    syntax and structural limit failures in ``_bounded_csv_rows``, which are
    true regardless of how much more content exists. A caller that knows its
    ``content`` is itself a bounded prefix of a larger file may treat this
    specific error as expected truncation rather than corruption.
    """


def _bounded_csv_rows(content: str, *, delimiter: str = ",") -> Iterator[list[str]]:
    """Yield CSV rows while containing parser and structural limit failures."""

    input_exhausted = False

    def _content_lines() -> Iterator[str]:
        nonlocal input_exhausted
        yield from io.StringIO(content)
        input_exhausted = True

    try:
        for row in csv.reader(_content_lines(), delimiter=delimiter, strict=True):
            if len(row) > _CSV_MAX_COLUMNS or any(len(cell) > _CSV_FIELD_MAX_CHARS or "\x00" in cell for cell in row):
                raise _CsvContentBoundaryError("CSV content exceeds bounded inspection limits")
            yield row
    except csv.Error as exc:
        error_type = _CsvParseIncompleteError if input_exhausted else _CsvContentBoundaryError
        raise error_type("CSV content exceeds bounded inspection limits") from exc


class InspectSourceArgumentsModel(BaseModel):
    blob_id: str
    encoding: str | None = Field(default=None, strict=True, min_length=1, max_length=128)

    model_config = ConfigDict(extra="forbid")


class ClearSourceArgumentsModel(BaseModel):
    source_name: str = Field(default="source", min_length=1)

    model_config = ConfigDict(extra="forbid")


def _handle_list_sources(
    _validated: EmptyToolArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    return _discovery_result(
        state,
        {
            "available": context.catalog.list_sources(),
            "prohibited": _prohibited_section(context.catalog.list_prohibited_sources()),
        },
    )


_LIST_SOURCES_DECLARATION = ToolDeclaration(
    name="list_sources",
    response_contract=PLUGIN_INVENTORY_RESPONSE_CONTRACT,
    binding=bind_arguments(EmptyToolArgumentsModel, _handle_list_sources, label="list_sources arguments"),
    kind=ToolKind.DISCOVERY,
    description=(
        "List available source plugins. Each entry summarizes its options in `config_fields` "
        "(name, type, required, description, default per option), usage guidance, "
        "and `secret_requirements`. "
        "The result's `prohibited` array names any source categorically banned from "
        "the web authoring surface by security policy, with its closed reason and "
        "explanation — cite it when a user asks why a specific plugin is unavailable. "
        "If the request carries `authoring_aids.discovery_digest`, that is the plugin index: call this listing "
        "only for a fact it lacks. Call get_plugin_schema for a chosen plugin's option contract and hints."
    ),
    json_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    cacheable=True,
)


def _handle_set_source(
    validated: SetSourceArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    result = _execute_set_source(validated, state, context)
    if not result.success:
        return result
    source_name = validated.source_name
    if source_name not in result.updated_state.sources:
        return result
    source = result.updated_state.sources[source_name]
    return _attach_post_call_hints(
        result,
        context.catalog,
        plugin_type="source",
        tool_name="set_source",
        plugin_name=source.plugin,
        config_snapshot=source.options,
    )


_SET_SOURCE_DECLARATION = ToolDeclaration(
    name="set_source",
    response_contract=SET_SOURCE_RESPONSE,
    binding=bind_arguments(SetSourceArgumentsModel, _handle_set_source, label="set_source arguments"),
    kind=ToolKind.MUTATION,
    description=(
        "Set or replace a named pipeline source. A drawn output edge follows a new output or disappears for a processing connection."
    ),
    json_schema={
        "type": "object",
        "properties": {
            "source_name": {
                "type": "string",
                "description": "Stable source root name. Defaults to 'source'.",
            },
            "plugin": {"type": "string", "description": "Source plugin name."},
            "on_success": {
                "type": "string",
                "description": ("Published connection. Match a downstream 'input', 'branches' value or 'sink_name' by name, not node ID."),
            },
            "options": {
                "type": "object",
                "description": "Plugin-specific config." + _SOURCE_OPTIONS_OWNERSHIP_SCHEMA_NOTE,
            },
            "on_validation_failure": {
                "type": ["string", "null"],
                "description": _SOURCE_VALIDATION_FAILURE_DESCRIPTION,
            },
            "description": {
                "type": ["string", "null"],
                "description": _STEP_DESCRIPTION_DESCRIPTION,
            },
        },
        "required": ["plugin", "on_success", "options"],
        "additionalProperties": False,
    },
    augments_on_failure=True,
)


_MIME_TO_SOURCE: dict[str, tuple[str, dict[str, str]]] = {
    "text/csv": ("csv", {}),
    "application/json": ("json", {}),
    "application/x-jsonlines": ("json", {"format": "jsonl"}),
    "application/jsonl": ("json", {"format": "jsonl"}),
    "text/jsonl": ("json", {"format": "jsonl"}),
    "text/plain": ("text", {}),
}


def _delimiter_extra_for_csv_blob(
    plugin: str,
    filename: str,
    caller_options: Mapping[str, Any],
) -> dict[str, str]:
    """Derive a filename-implied csv delimiter for a blob-backed source.

    ``_MIME_TO_SOURCE`` keys only on MIME type, so a ``.tsv`` file uploaded as
    ``text/csv`` binds the ``csv`` plugin with no delimiter and parses as one
    column at runtime. ``inspect_blob_content`` already reports the tab via
    :func:`delimiter_for_filename`; reuse that single rule so inspection and
    binding agree. Inject only a fixed tab and only when (a) the bound plugin is
    ``csv``, (b) the filename means tab, and (c) the caller/LLM did not already
    supply a delimiter (never clobber an explicit one).
    """
    if plugin != "csv" or "delimiter" in caller_options:
        return {}
    delimiter = delimiter_for_filename(filename)
    return {"delimiter": delimiter} if delimiter is not None else {}


def _type_implied_options(plugin: str, mime_type: str) -> dict[str, str]:
    """Options the stored type of a file states for the plugin that reads it."""
    if mime_type not in _MIME_TO_SOURCE:
        return {}
    mime_plugin, mime_options = _MIME_TO_SOURCE[mime_type]
    return mime_options if mime_plugin == plugin else {}


def _file_implied_options(
    plugin: str,
    *,
    mime_type: str,
    filename: str,
    caller_options: UnparsedObject,
) -> dict[str, str]:
    """Options the stored file implies for the plugin that reads it, however the plugin was chosen.

    JSON Lines under a name such as ``orders.json`` needs ``format: jsonl``:
    without it the source goes by the name and reads one JSON document. A
    value the caller gave stands; ``None`` is no value.
    """
    implied = {
        key: value
        for key, value in _type_implied_options(plugin, mime_type).items()
        if key not in caller_options or caller_options[key] is None
    }
    return {**implied, **_delimiter_extra_for_csv_blob(plugin, filename, caller_options)}


class SourceBlobPayload(TypedDict):
    """LLM/audit-safe source blob metadata for set_pipeline/set_source_from_blob."""

    blob_id: str
    filename: str
    mime_type: str
    size_bytes: int
    content_hash: str | None


@dataclass(frozen=True, slots=True)
class _ResolvedSourceBlob:
    plugin: str
    options: Mapping[str, Any]
    payload: SourceBlobPayload
    creation_modality: CreationModality

    def __post_init__(self) -> None:
        # ``options`` is the resolved-source pipeline-options mapping; it
        # may carry nested dicts/lists from the composer YAML and is
        # mutable through the attribute reference without a freeze guard,
        # defeating ``frozen=True``. ``payload`` is a SourceBlobPayload
        # TypedDict whose declared fields are all scalars (str / int /
        # str | None) — the dict itself is a container so we deep-freeze
        # both for symmetry rather than relying on caller discipline to
        # keep payload scalar-only forever.
        freeze_fields(self, "options", "payload")


def _source_blob_payload(blob: BlobToolRecord) -> SourceBlobPayload:
    """Return source-blob metadata without leaking storage_path."""
    return {
        "blob_id": blob["id"],
        "filename": blob["filename"],
        "mime_type": blob["mime_type"],
        "size_bytes": blob["size_bytes"],
        "content_hash": blob["content_hash"],
    }


def _source_authoring_options(
    creation_modality: CreationModality,
    content_hash_value: str | None,
    *,
    created_by: str,
) -> dict[str, SourceAuthoringMetadata]:
    """Review files the model saved, including selections from a message."""
    if created_by != "assistant":
        return {}
    if creation_modality is CreationModality.VERBATIM:
        creation_modality = CreationModality.DISAMBIGUATED
    if content_hash_value is None:
        raise AuditIntegrityError("LLM-authored blob-backed source requires non-null content_hash for source authoring metadata")
    return {
        SOURCE_AUTHORING_KEY: {
            "modality": creation_modality.value,
            "content_hash": content_hash_value,
            "review_event_id": None,
            "resolved_kind": None,
        }
    }


@dataclass(frozen=True, slots=True)
class SourceEncodingError:
    message: str


def decode_review_file(blob_id: str, data: bytes) -> str | SourceEncodingError:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        return SourceEncodingError(f"Blob '{blob_id}' is not valid UTF-8 text ({exc.reason} at byte offset {exc.start}).")


def _source_blob_review_user_term(*, mime_type: str, content: str) -> str:
    """Choose the stable Class 2 review term for an LLM-authored source blob."""
    if mime_type != "text/csv":
        return "inline_source_data"
    try:
        header = next(_bounded_csv_rows(content), ())
    except _CsvContentBoundaryError:
        return "inline_source_data"
    if len(header) == 1 and header[0].strip().lower() == "url":
        return "inline_source_url_list"
    return "inline_source_data"


def _options_with_source_blob_review(
    options: Mapping[str, Any],
    *,
    mime_type: str,
    content: str,
    existing_options: Mapping[str, Any] | None = None,
) -> Mapping[str, Any]:
    """Ensure LLM-authored blob-backed sources carry a Class 2 review gate."""
    if SOURCE_AUTHORING_KEY not in options:
        return options
    if "\x00" in content:
        raise ToolArgumentError(code="semantic_rule", argument="content", expected=SOURCE_TEXT_EXPECTATION, actual_type="invalid value")
    user_term = _source_blob_review_user_term(mime_type=mime_type, content=content)
    requirement = _pending_interpretation_requirement(
        requirement_id=_source_review_requirement_id(user_term),
        kind=InterpretationKind.INVENTED_SOURCE,
        user_term=user_term,
        draft=content,
    )
    return _options_with_pending_requirement(
        options,
        requirement=requirement,
        replace_kind=InterpretationKind.INVENTED_SOURCE,
        existing_options=existing_options,
    )


@observation_boundary(
    tier=3,
    source="composer/LLM-authored source options mapping (Tier-3) whose schema block shape is unproven",
    source_param="options",
    suppresses=("R5",),
    invariant="returns a stamped copy or None to abstain; every malformed-shape branch abstains, never raises",
)
def _schema_options_with_guarantees(
    options: Mapping[str, Any],
    guaranteed_fields: Sequence[str],
) -> Mapping[str, Any] | None:
    """Merge derived ``guaranteed_fields`` into the options' schema block.

    Returns ``None`` to ABSTAIN (stamp nothing). Abstention rules, in order
    (elspeth-da68332faf):

    - ``columns``/``field_mapping`` present: those options move row keys off
      the observed header, so a header-derived guarantee can be unreachable —
      ``check_declared_fields_reachable`` would then fail a bind that is green
      today (the bind-regression trap).
    - author already declared ``schema.guaranteed_fields`` or ``schema.fields``:
      the author's claim stands; never silently widen it.
    - schema block is not a mapping, or its mode is not ``observed``: malformed
      or explicit-schema configs belong to validation, not to this stamp.

    The existing schema block is extended in place-shape (mode and sibling keys
    preserved), never replaced wholesale.
    """
    if "columns" in options or "field_mapping" in options:
        return None
    schema_key = "schema" if "schema" in options else ("schema_config" if "schema_config" in options else "schema")
    raw_schema = options[schema_key] if schema_key in options else None
    if raw_schema is None:
        schema: dict[str, Any] = {"mode": "observed"}
    elif isinstance(raw_schema, Mapping):
        schema = dict(raw_schema)
    else:
        return None
    if "guaranteed_fields" in schema or "fields" in schema:
        return None
    if "mode" not in schema:
        schema["mode"] = "observed"
    if schema["mode"] != "observed":
        return None
    schema["guaranteed_fields"] = list(guaranteed_fields)
    return {**options, schema_key: schema}


def _derived_csv_guarantee_fields(content: str, *, delimiter: str) -> tuple[str, ...] | None:
    """Derive the per-row-verified guaranteed-field set from CSV content, or abstain.

    Two filters, both all-or-nothing:

    1. NAME: every header must have a declarable canonical row key
       (``declarable_field_name``), with no two headers collapsing onto one
       key — a partial ``guaranteed_fields`` is a complete-claim violation
       (SchemaConfig docstring, contracts/schema.py), the documented worst
       option.
    2. PER-ROW PRESENCE, derived from the runtime authority rather than
       restated: ``verify_source_guaranteed_fields``
       (engine/executors/source_guaranteed_fields.py, ADR-016) checks KEY
       PRESENCE on each VALID emitted row (``row_data.keys()`` — an
       empty-string value is data, not absence), and the csv source
       materializes a valid row as ``dict(zip(headers, values))`` ONLY when
       the record's cell count equals the header count — a ragged record is
       QUARANTINED by column-count validation (csv_source.py, "expected N
       fields, got M") and never reaches the guarantee check. So every row
       this content will ever emit as valid carries every header key; the
       content evidence per-row verification needs is that at least one
       record WOULD emit as a valid row. Zero such records (header-only or
       all-ragged content) is no evidence — abstain rather than guarantee a
       source that emits nothing. The premise "valid rows carry all header
       keys" is pinned against the real csv plugin by
       ``test_ragged_row_premise_quarantine_not_padding`` — if the source
       ever starts padding short rows instead, that pin fails and this
       derivation must become an intersection over emitted-row key sets.

    Row iteration mirrors the source's ``next_nonblank_record``: only an
    EMPTY record (a blank physical line, ``[]``) is skipped — a ``,,,`` record
    is a real row of empty values, and it can be the header row exactly as it
    would be at runtime.
    """
    header: tuple[str, ...] | None = None
    saw_valid_data_row = False
    for record in _bounded_csv_rows(content, delimiter=delimiter):
        if not record:
            continue
        if header is None:
            header = tuple(record)
            continue
        if len(record) == len(header):
            saw_valid_data_row = True
    if header is None or not saw_valid_data_row:
        return None
    fields: list[str] = []
    seen: set[str] = set()
    for cell in header:
        name = declarable_field_name(cell)
        if name is None or name in seen:
            return None
        seen.add(name)
        fields.append(name)
    return tuple(fields)


def _model_authored_columns(state: CompositionState, source_name: str) -> bool:
    """Whether the model wrote the file of a saved source itself. Text it saved from a message is only a sample."""
    if source_name not in state.sources:
        return False
    options = state.sources[source_name].options
    return SOURCE_AUTHORING_KEY in options and bool(options[SOURCE_AUTHORING_KEY]["modality"] != CreationModality.DISAMBIGUATED)


@observation_boundary(
    tier=3,
    source="composer/LLM-authored source options (Tier-3) and decoded blob content bytes",
    source_param="options",
    suppresses=("R5",),
    invariant="returns the stamped options or the caller's options unchanged; every malformed-shape branch abstains, never raises",
)
def _options_with_derived_guarantees(
    options: Mapping[str, Any],
    *,
    plugin: str,
    mime_type: str,
    content: str,
) -> Mapping[str, Any]:
    """Auto-declare ``schema.guaranteed_fields`` from LLM-authored bound CSV content.

    A source guarantees what it knows (elspeth-da68332faf) — and evidence
    class decides what it knows (John's ruling, 2026-08-27): ONLY a
    model-generated file qualifies. A selection from a message is a sample,
    just like an uploaded header.

    Scope is deliberately CSV-only — JSON/JSONL/text ABSTAIN, because a
    sampled key-union is not per-row evidence and ADR-016 asserts guaranteed
    fields per row at runtime.

    Evidence must be read the way the runtime will read it: a non-comma
    ``delimiter`` is honoured; a non-UTF-8 ``encoding`` option abstains
    (bind-time content was decoded as UTF-8, so the runtime's view could
    differ); a configured ``skip_rows`` abstains (the runtime header would be
    a different record than the one read here); unparseable CSV content
    abstains via the explicit ``return options`` — the unchanged options ARE
    the abstention outcome.
    """
    if SOURCE_AUTHORING_KEY not in options or options[SOURCE_AUTHORING_KEY]["modality"] == CreationModality.DISAMBIGUATED:
        return options
    if plugin != "csv" or mime_type != "text/csv":
        return options
    encoding = options["encoding"] if "encoding" in options else None
    if encoding is not None and (not isinstance(encoding, str) or encoding.lower().replace("-", "").replace("_", "") != "utf8"):
        return options
    if "skip_rows" in options and options["skip_rows"]:
        return options
    delimiter = options["delimiter"] if "delimiter" in options else ","
    if not isinstance(delimiter, str) or len(delimiter) != 1:
        return options
    try:
        fields = _derived_csv_guarantee_fields(content, delimiter=delimiter)
    except _CsvContentBoundaryError:
        return options
    if fields is None:
        return options
    stamped = _schema_options_with_guarantees(options, fields)
    return options if stamped is None else stamped


def _manual_source_authoring_error(*, tool_name: str) -> str:
    """Return the source-options error for caller-supplied source_authoring."""
    return (
        f"{tool_name} must not be called with '{SOURCE_AUTHORING_KEY}' in source.options. "
        "source_authoring is reserved for ELSPETH's blob provenance writer and is stamped only when "
        "a source is bound through set_source_from_blob, source.blob_id, sources.<name>.blob_id or source.inline_blob."
    )


def _reject_manual_source_authoring(
    options: Mapping[str, Any],
    *,
    tool_name: str = "set_source_from_blob",
) -> str | None:
    """Reject caller-supplied source_authoring outside provenance stamping."""
    if SOURCE_AUTHORING_KEY not in options:
        return None
    return _manual_source_authoring_error(tool_name=tool_name)


def _drop_echoed_source_authoring(
    options: Mapping[str, Any],
    *,
    stored_options: Mapping[str, Any] | None,
) -> tuple[Mapping[str, Any], bool]:
    """Drop a supplied source_authoring block that exactly echoes stored state.

    A planner doing read-modify-write over a serialized state echoes the
    server-stamped ``source_authoring`` block, which
    :func:`_reject_manual_source_authoring` would reject even though the
    write asserts nothing new (elspeth-c67fbbbd83, session 2e0c8ea3 seq 19).
    When the supplied block ``stable_hash``-matches the STORED block
    (deep-thawed, the ``_reviewed_source_options`` precedent), the key is
    DROPPED from the caller's options — never passed through, because a
    forged block on a source with no stored counterpart would otherwise
    survive ``reconcile_authoritative_reviews``, which only restores over
    resolved, hash-matched requirements. Any difference from the stored
    block — ``review_event_id`` alone included — is left for the reject
    gate, so the provenance-forgery guard is untouched for non-matching
    values.

    Returns the (possibly rewritten) options and whether the key was dropped.
    """
    if SOURCE_AUTHORING_KEY not in options or stored_options is None or SOURCE_AUTHORING_KEY not in stored_options:
        return options, False
    supplied_hash = stable_hash(deep_thaw(options[SOURCE_AUTHORING_KEY]))
    stored_hash = stable_hash(deep_thaw(stored_options[SOURCE_AUTHORING_KEY]))
    if supplied_hash != stored_hash:
        return options, False
    return {key: value for key, value in options.items() if key != SOURCE_AUTHORING_KEY}, True


_GUARANTEE_SCHEMA_OPTION_KEYS: Final[tuple[str, str]] = ("schema", "schema_config")


def _supplied_guarantee_fields(options: Mapping[str, Any], schema_key: str) -> tuple[bool, Any]:
    """Return (present, value) for ``options[schema_key]["guaranteed_fields"]``."""
    raw_schema = _schema_block(options, schema_key)
    if raw_schema is None or "guaranteed_fields" not in raw_schema:
        return False, None
    return True, raw_schema["guaranteed_fields"]


def _effective_schema_entry(
    key: str,
    supplied_schema: Mapping[str, Any],
    stored_schema: Mapping[str, Any] | None,
) -> Any:
    """Merge-patch view of one schema entry: supplied wins, ``None`` deletes."""
    if key in supplied_schema:
        return supplied_schema[key]
    if stored_schema is not None and key in stored_schema:
        return stored_schema[key]
    return None


@observation_boundary(
    tier=3,
    source="a source options mapping (planner-supplied, or persisted composer state re-read verbatim) whose schema block shape is unproven",
    source_param="options",
    suppresses=("R5",),
    invariant="returns the mapping-shaped schema block or None for every absent or malformed shape; never raises",
)
def _schema_block(options: Mapping[str, Any] | None, schema_key: str) -> Mapping[str, Any] | None:
    """Return ``options[schema_key]`` when it is a mapping, else ``None``."""
    if options is None or schema_key not in options:
        return None
    raw_schema = options[schema_key]
    return raw_schema if isinstance(raw_schema, Mapping) else None


@observation_boundary(
    tier=3,
    source="LLM-supplied source options/patch mapping (Tier-3) merged over stored composer state",
    source_param="supplied_options",
    suppresses=("R5",),
    invariant="pure shape classification: returns False for every malformed or explicit-contract shape; never raises",
)
def _guarantee_stamp_is_card_owned(
    supplied_options: Mapping[str, Any],
    *,
    stored_options: Mapping[str, Any] | None,
    schema_key: str,
) -> bool:
    """Whether the ask-the-user data-contract flow owns this guarantee stamp.

    The dual of the card-eligibility shape rules
    (:func:`_schema_options_with_guarantees` / ``backtraced_source_demand``):
    only an OBSERVED-mode schema with no declared ``fields`` — on options
    without ``columns``/``field_mapping`` — can carry the user-promise stamp
    a data-contract card writes, so only that shape is planner-forbidden.
    An explicit schema contract (``fields`` declared, or a non-observed
    mode) is a different evidence class: the runtime enforces it per row,
    the demand backtrace never asks a card for it, and Stage-1 validation
    owns its honesty. Judged on the MERGE-PATCH RESULT
    (supplied wins, explicit ``None`` deletes), so a patch cannot dodge the
    guard by omitting context the stored options already carry.
    """
    for structural_key in ("columns", "field_mapping"):
        if structural_key in supplied_options:
            if supplied_options[structural_key] is not None:
                return False
        elif stored_options is not None and structural_key in stored_options:
            return False
    supplied_schema = _schema_block(supplied_options, schema_key)
    if supplied_schema is None:
        return False
    stored_schema = _schema_block(stored_options, schema_key)
    if _effective_schema_entry("fields", supplied_schema, stored_schema) is not None:
        return False
    effective_mode = _effective_schema_entry("mode", supplied_schema, stored_schema)
    return effective_mode is None or effective_mode == "observed"


def _planner_guarantee_stamp_error(
    supplied_options: Mapping[str, Any],
    *,
    stored_options: Mapping[str, Any] | None,
    llm_authored: bool,
    tool_name: str,
    inherit_missing_shape: bool,
) -> str | None:
    """Reject a planner-authored OBSERVED-mode guarantee stamp on non-hash-bound content.

    Evidence class decides who may declare ``schema.guaranteed_fields``
    (:func:`_options_with_derived_guarantees`):

    * LLM-authored content — exact bytes are content-hash-bound; the
      author's schema claim stands (``llm_authored=True`` exempts).
    * An explicit schema contract (``fields`` declared / non-observed
      mode) — runtime-enforced per row, card-ineligible; validation owns
      it, the guard abstains (:func:`_guarantee_stamp_is_card_owned`).
    * An OBSERVED-mode stamp on uploaded or path-bound content — the
      header is a SAMPLE and the stamp is the USER'S recorded promise,
      written server-side when the source_data_contract review is
      acknowledged — never by the planner. A planner-authored stamp here
      silently extinguishes the ask-the-user demand (elspeth-1dddcfee3a):
      landing after ``request_interpretation_review`` it kills the review
      site under a persisted pending card (elspeth-d73139155a); landing
      before it, no card is ever minted and the user acknowledges nothing.

    Echo tolerance (the elspeth-c67fbbbd83 posture): a supplied value that
    ``stable_hash``-matches the STORED stamp under the same schema key
    asserts nothing new — a planner doing read-modify-write over serialized
    state echoes the acknowledged stamp verbatim — and passes. Any other
    supplied value (a deletion via explicit ``None`` included) rejects.
    """
    if llm_authored:
        return None
    for schema_key in _GUARANTEE_SCHEMA_OPTION_KEYS:
        present, supplied_value = _supplied_guarantee_fields(supplied_options, schema_key)
        if not present:
            continue
        if not _guarantee_stamp_is_card_owned(
            supplied_options,
            stored_options=stored_options if inherit_missing_shape else None,
            schema_key=schema_key,
        ):
            continue
        if stored_options is not None:
            stored_present, stored_value = _supplied_guarantee_fields(stored_options, schema_key)
            if (
                stored_present
                and _guarantee_stamp_is_card_owned(stored_options, stored_options=None, schema_key=schema_key)
                and stable_hash(deep_thaw(supplied_value)) == stable_hash(deep_thaw(stored_value))
            ):
                continue
        return (
            f"{tool_name} must not author '{schema_key}.guaranteed_fields' on this source: its content is "
            "not LLM-authored (uploaded or path-bound), so its header is a sample and the observed-mode "
            "guarantee stamp is the user's own recorded promise. Either request the data-contract review "
            "with request_interpretation_review (kind=source_data_contract) and let the user acknowledge "
            "it when the intended source and demanding consumers are already saved with a pending review site "
            "(the review reads the saved graph, never this rejected candidate; the stamp is written server-side "
            "on acknowledgement), or declare an explicit runtime "
            "contract instead (schema mode 'flexible'/'fixed' with 'fields'), which validation enforces "
            "per row."
        )
    return None


def _reject_manual_source_blobs(
    options: Mapping[str, Any],
    *,
    tool_name: str,
) -> str | None:
    """Reject a caller-supplied plural ``blobs`` list outside the resolver.

    The plural blob_rows binding is resolver-owned (elspeth-0c6a343921):
    ``set_source_from_blobs`` resolves every entry field from the session's
    authoritative blob records and stages the file review. A generic
    writer carrying ``blobs`` would author that custody by assertion, so
    the key is reserved everywhere except resolver output (run admission
    independently re-verifies modality and entry facts as the backstop).
    """
    if _SOURCE_BLOBS_OPTION_KEY not in options:
        return None
    return (
        f"{tool_name} must not be called with '{_SOURCE_BLOBS_OPTION_KEY}' in source options. "
        "The plural blob binding is resolved from session blob records by set_source_from_blobs; "
        "bind or rebind blobs through that tool instead of authoring the list directly."
    )


def _source_component_id(source_name: str) -> str:
    """Return the legacy/default or named source component identifier."""
    return source_component_id(source_name)


def _validate_source_name_argument(source_name: str) -> None:
    """Raise ARG_ERROR for invalid LLM-supplied source names."""
    try:
        validate_composer_source_name(source_name)
    except ValueError as exc:
        raise ToolArgumentError(
            code="semantic_rule",
            argument="source_name",
            expected="a valid composer source name",
            actual_type="str",
        ) from exc


def _resolve_source_blob(
    *,
    blob_id: str,
    explicit_plugin: str | None,
    caller_options: Mapping[str, Any],
    rejection_operation: _RejectionOperation,
    on_validation_failure: str,
    state: CompositionState,
    context: ToolContext,
    session_engine: Engine | None,
    session_id: str | None,
    tool_name: str = "set_source_from_blob",
    source_name: str = "source",
    keeping_options: bool = False,
    existing_options: Mapping[str, Any] | None = None,
) -> _ResolvedSourceBlob | ToolResult:
    """Resolve an existing ready blob into authoritative source options."""
    if type(rejection_operation) is not _RejectionOperation:
        raise AuditIntegrityError("Source blob resolution requires an owned rejection operation")

    def _failure_result(
        rejected_state: CompositionState,
        message: str,
        *,
        error_code: str,
        plugin_identity: tuple[str, str] | None = None,
    ) -> ToolResult:
        return rejection_operation.reject(
            rejected_state,
            message,
            error_code=error_code,
            rejected_component=_source_component_id(source_name),
            plugin_identity=plugin_identity,
        )

    manual_authoring_error = _reject_manual_source_authoring(caller_options, tool_name=tool_name)
    if manual_authoring_error is not None:
        return _failure_result(state, manual_authoring_error, error_code="interpretation_requirements_invalid")
    manual_blob_ref_error = _reject_manual_source_blob_ref(caller_options, tool_name=tool_name)
    if manual_blob_ref_error is not None:
        return _failure_result(state, manual_blob_ref_error, error_code="plugin_options_invalid")
    manual_blobs_error = _reject_manual_source_blobs(caller_options, tool_name=tool_name)
    if manual_blobs_error is not None:
        return _failure_result(state, manual_blobs_error, error_code="plugin_options_invalid")
    if session_engine is None or session_id is None:
        return _failure_result(state, "Blob tools require session context.", error_code="source_binding_context_unavailable")
    selector = canonical_resource_uuid(blob_id)
    if selector is None:
        return _failure_result(state, _BLOB_ID_UUID_ERROR, error_code="source_blob_identity_invalid")
    blob_id = selector
    blob = _sync_get_blob(session_engine, blob_id, session_id)
    if blob is None:
        return _failure_result(state, f"Blob '{blob_id}' not found.", error_code="source_blob_unavailable")

    if blob["status"] != "ready":
        return _failure_result(state, f"Blob is not ready (status: {blob['status']}).", error_code="source_blob_unavailable")

    if explicit_plugin:
        plugin = explicit_plugin
    elif blob["mime_type"] not in _MIME_TO_SOURCE:
        return _failure_result(
            state,
            f"Cannot infer source plugin for MIME type '{blob['mime_type']}'. Please specify the 'plugin' parameter explicitly.",
            error_code="source_blob_plugin_required",
        )
    else:
        plugin, _mime_options = _MIME_TO_SOURCE[blob["mime_type"]]

    if plugin == "csv" and "delimiter" in caller_options and is_inline_content_reference(deep_thaw(caller_options["delimiter"])):
        return _failure_result(
            state,
            "A CSV delimiter cannot come from a file. Write the character into the source options.",
            error_code="plugin_options_invalid",
        )

    creation_modality = CreationModality(blob["creation_modality"])
    guarantee_stamp_error = _planner_guarantee_stamp_error(
        caller_options,
        stored_options=existing_options,
        llm_authored=is_llm_authored_creation_modality(creation_modality),
        tool_name=tool_name,
        inherit_missing_shape=False,
    )
    if guarantee_stamp_error is not None:
        return _failure_result(state, guarantee_stamp_error, error_code="source_data_contract_required")
    merged_options: Mapping[str, Any] = {
        **caller_options,
        **_file_implied_options(plugin, mime_type=blob["mime_type"], filename=blob["filename"], caller_options=caller_options),
        "path": blob["storage_path"],
        _SOURCE_BLOB_REF_OPTION_KEY: blob["id"],
        "mode": "bind_source",
        **_source_authoring_options(creation_modality, blob["content_hash"], created_by=blob["created_by"]),
    }
    bound_content: bytes | None = None
    if SOURCE_AUTHORING_KEY in merged_options or plugin == "json":
        # Row + bytes must be observed as ONE version under the session
        # custody lock: an unlocked read racing update_blob's in-transaction
        # file swap pairs the stale committed hash with the new bytes and
        # escalates a false BlobIntegrityError (elspeth-3d1d1fcb6c).
        fresh_blob, data = _locked_read_ready_blob(
            session_engine,
            session_id,
            blob_id,
            data_dir=context.data_dir,
            session_operation_context=context.session_operation_context,
            session_operation_authority=context.session_operation_authority,
        )
        if fresh_blob is None:
            return _failure_result(state, f"Blob '{blob_id}' not found.", error_code="source_blob_unavailable")
        if fresh_blob["status"] != "ready":
            return _failure_result(state, f"Blob is not ready (status: {fresh_blob['status']}).", error_code="source_blob_unavailable")
        if data is None:
            return _failure_result(state, f"Blob storage file missing for '{blob_id}'.", error_code="source_blob_unavailable")
        if fresh_blob["content_hash"] != blob["content_hash"]:
            # A full update committed between the metadata fetch that pinned
            # ``merged_options`` (content_hash / authoring metadata) and this
            # locked read.  Binding would author a source whose pinned hash
            # disagrees with its reviewed content — fail recoverably instead.
            return _failure_result(
                state,
                f"Blob '{blob_id}' content changed while binding the source; retry the tool call.",
                error_code="source_blob_changed",
            )
        bound_content = data
        if SOURCE_AUTHORING_KEY in merged_options:
            content = decode_review_file(blob_id, data)
            if isinstance(content, SourceEncodingError):
                return _failure_result(state, content.message, error_code="source_blob_encoding_invalid")
            merged_options = _options_with_source_blob_review(
                merged_options,
                mime_type=blob["mime_type"],
                content=content,
                existing_options=existing_options,
            )
            merged_options = _options_with_derived_guarantees(
                merged_options,
                plugin=plugin,
                mime_type=blob["mime_type"],
                content=content,
            )
    canonical_error = _canonical_interpretation_requirement_error(merged_options, tool_name=tool_name, source=True)
    if canonical_error is not None:
        return _failure_result(
            state,
            canonical_error,
            error_code="interpretation_requirements_invalid",
        )
    plugin_error = _plugin_selection_violation(context, "source", plugin)
    if plugin_error is not None:
        return _failure_result(state, plugin_error.message, error_code=plugin_error.error_code.value)
    context.catalog.get_schema("source", plugin)
    prevalidation_error = _prevalidate_source_for_context(
        context,
        plugin,
        merged_options,
        on_validation_failure,
        source_name=source_name,
    )
    if prevalidation_error is not None:
        return _failure_result(
            state,
            prevalidation_error[0] + _data_key_advice(plugin, merged_options, mime_type=blob["mime_type"]),
            error_code=prevalidation_error[1],
            plugin_identity=("source", plugin),
        )

    if plugin == "json" and bound_content is not None:
        format_error = _json_format_error(
            merged_options,
            bound_content,
            on_validation_failure=on_validation_failure,
            reading=f"Source '{source_name}' would read blob '{blob_id}'",
            kept=keeping_options,
        )
        if format_error is not None:
            return _failure_result(state, format_error, error_code="source_options_file_mismatch")

    return _ResolvedSourceBlob(
        plugin=plugin,
        options=merged_options,
        payload=_source_blob_payload(blob),
        creation_modality=creation_modality,
    )


def _data_key_advice(plugin: str, options: PluginOptions, *, mime_type: str) -> str:
    """The two ways out when ``data_key`` meets a file stored as JSON Lines, whoever set the format."""
    if plugin != "json" or _type_implied_options(plugin, mime_type) != {"format": "jsonl"}:
        return ""
    if "data_key" not in options or options["data_key"] is None or options["format"] != "jsonl":
        return ""
    return " The file is stored as JSON Lines. If it is one JSON document, send format 'json'; otherwise leave data_key out."


_RETRY_OPTIONS: Final = "Nothing was changed. Retry with all source options except blob_ref, including schema,"
_JSON_MISFIT_TEXTS: Final[Mapping[JsonFormatMisfit, tuple[str, str, str]]] = MappingProxyType(
    {
        "not_one_document": (
            "json",
            "the file is not one JSON document",
            "Send format 'jsonl'{without} to read it line by line. If it is meant to be one document, it is damaged: tell the user instead",
        ),
        "one_document": ("jsonl", "the file is one JSON document", "Send format 'json'"),
        "one_object": (
            "json",
            "the file is one JSON object and not a list",
            "Send data_key with the name of the list that holds the rows. If it holds none, this source cannot read it as rows",
        ),
        "one_object_line": (
            "json",
            "the file is one JSON object and not a list",
            "Send format 'jsonl' if the object is one row, or data_key with the name of the list that holds the rows",
        ),
    }
)


def _json_format_error(options: PluginOptions, data: bytes, *, on_validation_failure: str, reading: str, kept: bool = False) -> str | None:
    """Why the format the source will use cannot read the file, with the way out.

    It does not matter whether the call, the stored type, the earlier options
    or the file name decided the format. The caller corrects it, never the server.
    ``reading`` begins the message: which source would read which file.
    """
    config = JSONSourceConfig.from_dict(
        {**deep_thaw(_source_options_for_prevalidation(options)), "on_validation_failure": on_validation_failure}
    )
    misfit = json_format_misfit(config, data, kept=kept)
    if kept:
        if misfit == "not_one_document":
            return f"The file contains JSON Lines. {_RETRY_OPTIONS} set format to 'jsonl' and omit data_key."
        if misfit == "one_document":
            return f"The file is one JSON document. {_RETRY_OPTIONS} and set format to 'json'."
        if misfit == "one_object":
            message = f"The file is one JSON object. {_RETRY_OPTIONS} and set format to 'json'. Send data_key for the list of rows."
            return message + " If it holds none, this source cannot read it as rows."
    if misfit is None:
        return None
    if type(misfit) is DamagedDocument:
        return (
            f"{reading} with format '{config.format or 'json'}', but the file looks like one JSON document and {misfit.fault}. Nothing was changed. "
            "Format 'jsonl' would lose rows. Have the file corrected; if it is the user's, tell them."
        )
    used, holds, way_out = _JSON_MISFIT_TEXTS[misfit]
    without = "" if config.data_key is None else " without data_key"
    return f"{reading} with format '{used}', but {holds}. Nothing was changed. {way_out.format(without=without)}."


def _manual_source_blob_ref_error(*, tool_name: str, inline_blob_supported: bool = False) -> str:
    """Return the source-options error for tools that reject manual blob_ref."""
    if inline_blob_supported:
        bind_path = "set_source_from_blob, source.blob_id, or source.inline_blob"
    elif tool_name == "set_pipeline":
        bind_path = "sources.<name>.blob_id"
    else:
        bind_path = "set_source_from_blob"
    return (
        f"Use {bind_path} to bind a blob to the source. "
        f"{tool_name} must not be called with '{_SOURCE_BLOB_REF_OPTION_KEY}' in source.options "
        "because it cannot enforce that 'path' equals the blob's canonical storage_path."
    )


def _reject_manual_source_blob_ref(
    options: Mapping[str, Any],
    *,
    tool_name: str,
    inline_blob_supported: bool = False,
) -> str | None:
    """Reject caller-supplied blob_ref outside authoritative blob-binding tools."""
    if _SOURCE_BLOB_REF_OPTION_KEY not in options:
        return None
    return _manual_source_blob_ref_error(tool_name=tool_name, inline_blob_supported=inline_blob_supported)


def _execute_set_source(
    validated: SetSourceArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Set or replace the pipeline source."""
    plugin = validated.plugin
    options: Mapping[str, Any] = validated.options
    source_name = validated.source_name
    _validate_source_name_argument(source_name)

    # Echo tolerance (elspeth-c67fbbbd83): server-owned metadata that exactly
    # matches the stored source is an echo from a read-modify-write, not a
    # forgery attempt — reduce/drop it before the reserved-key gates below.
    stored_source_options = state.sources[source_name].options if source_name in state.sources else None
    options, requirement_echo = _normalize_echoed_interpretation_requirements(
        options,
        stored_options=stored_source_options,
    )
    options, authoring_echo = _drop_echoed_source_authoring(
        options,
        stored_options=stored_source_options,
    )

    # Stage A validates the untrusted compact shell before any plugin work.
    review_metadata_error = _resolver_owned_interpretation_requirement_error(
        options,
        tool_name="set_source",
        component_id=_source_component_id(source_name),
        source=True,
    )
    if review_metadata_error is not None:
        return _saved_graph_rejection_result(
            state,
            review_metadata_error,
            error_code="interpretation_requirements_invalid",
            rejected_component=_source_component_id(source_name),
        )
    options = _canonicalize_authored_interpretation_requirements(
        options,
        component_id=_source_component_id(source_name),
        source=True,
        existing_options=stored_source_options,
    )
    canonical_error = _canonical_interpretation_requirement_error(options, tool_name="set_source", source=True)
    if canonical_error is not None:
        return _saved_graph_rejection_result(
            state,
            canonical_error,
            error_code="interpretation_requirements_invalid",
            rejected_component=_source_component_id(source_name),
        )

    endpoint_policy_error = web_aws_s3_endpoint_url_policy_error(plugin, options)
    if endpoint_policy_error is not None:
        return _saved_graph_rejection_result(
            state, endpoint_policy_error, error_code="aws_s3_endpoint_url_not_allowed", rejected_component=_source_component_id(source_name)
        )

    plugin_error = _plugin_selection_violation(context, "source", plugin)
    if plugin_error is not None:
        return _saved_graph_plugin_policy_failure(state, plugin_error, component=None, rejected_component=_source_component_id(source_name))
    context.catalog.get_schema("source", plugin)

    # Reject manual blob_ref injection.  The canonical write path for a
    # blob-backed source is set_source_from_blob, which forces the path to
    # the blob's authoritative storage_path.  set_source with a hand-crafted
    # blob_ref + path lets the caller persist a path that disagrees with the
    # blob's canonical storage_path, breaking runtime resolution and
    # composer/runtime agreement.
    manual_blob_ref_error = _reject_manual_source_blob_ref(options, tool_name="set_source")
    if manual_blob_ref_error is not None:
        return _saved_graph_rejection_result(
            state, manual_blob_ref_error, error_code="plugin_options_invalid", rejected_component=_source_component_id(source_name)
        )
    manual_authoring_error = _reject_manual_source_authoring(options, tool_name="set_source")
    if manual_authoring_error is not None:
        return _saved_graph_rejection_result(
            state,
            manual_authoring_error,
            error_code="interpretation_requirements_invalid",
            rejected_component=_source_component_id(source_name),
        )
    manual_blobs_error = _reject_manual_source_blobs(options, tool_name="set_source")
    if manual_blobs_error is not None:
        return _saved_graph_rejection_result(
            state, manual_blobs_error, error_code="plugin_options_invalid", rejected_component=_source_component_id(source_name)
        )
    guarantee_stamp_error = _planner_guarantee_stamp_error(
        options,
        stored_options=stored_source_options,
        llm_authored=_model_authored_columns(state, source_name),
        tool_name="set_source",
        inherit_missing_shape=False,
    )
    if guarantee_stamp_error is not None:
        return _saved_graph_rejection_result(
            state, guarantee_stamp_error, error_code="source_data_contract_required", rejected_component=_source_component_id(source_name)
        )
    credential_error = _saved_graph_credential_wiring_contract_failure(
        state,
        component_id=_source_component_id(source_name),
        component_type="source",
        plugin_type="source",
        plugin_name=plugin,
        options=options,
    )
    if credential_error is not None:
        return credential_error

    # S2: Validate source path allowlist
    path_error = _validate_source_path(
        options,
        context.data_dir,
        session_id=context.session_id,
        require_data_dir=context.require_data_dir_for_paths,
        mcp_root_authority=context.mcp_root_authority,
    )
    if path_error is not None:
        return _saved_graph_rejection_result(
            state,
            _path_policy_refusal_message(
                context,
                _WEB_SOURCE_FILE_BINDING_MESSAGE,
            ),
            error_code="source_path_policy_invalid",
            rejected_component=_source_component_id(source_name),
        )

    try:
        on_vf = resolve_failure_route_choice(
            supplied_failure_route(validated.on_validation_failure)
            if "on_validation_failure" in validated.model_fields_set
            else OmittedFailureRoute(previous=state.sources[source_name].on_validation_failure if source_name in state.sources else None),
            field="on_validation_failure",
        ).value
    except FailureRouteChoiceError as exc:
        return _saved_graph_rejection_result(
            state, str(exc), error_code="failure_route_required", rejected_component=_source_component_id(source_name)
        )
    prevalidation_error = _prevalidate_source_for_context(
        context,
        plugin,
        options,
        on_vf,
        source_name=source_name,
    )
    if prevalidation_error is not None:
        return _saved_graph_rejection_result(
            state,
            prevalidation_error[0],
            error_code=prevalidation_error[1],
            rejected_component=_source_component_id(source_name),
            plugin_identity=("source", plugin),
        )

    source = SourceSpec(
        plugin=plugin,
        on_success=validated.on_success,
        options=options,
        on_validation_failure=on_vf,
        description=validated.description,
    )
    proposed_state, edge_hints = _replace_source(state, source_name, source)
    try:
        new_state = reconcile_authoritative_reviews(state, proposed_state, turn_start=context.turn_start_state)
    except (KeyError, TypeError, ValueError) as exc:
        return _saved_graph_rejection_result(
            state,
            review_reconciliation_failure_message(exc, retry_hint="Re-inspect the pipeline and retry."),
            error_code="review_reconciliation_failed",
            rejected_component=None,
        )
    affected = (_source_component_id(source_name),)
    echo_note = _echoed_metadata_note(requirement_echo=requirement_echo, authoring_echo=authoring_echo)
    data = {"server_owned_metadata_note": echo_note} if echo_note is not None else None
    return _mutation_result(new_state, affected, data=data, post_call_hints=edge_hints)


def _replace_source(state: CompositionState, source_name: str, source: SourceSpec) -> tuple[CompositionState, tuple[ComposerHint, ...]]:
    """Keep drawn output routes in sync with the source's explicit on_success."""
    proposed_state = state.with_named_source(source_name, source)
    edge_hints: list[ComposerHint] = []
    if source_name in state.sources and state.sources[source_name].on_success != source.on_success:
        outputs = {output.name for output in state.outputs}
        # Only a drawn sink route mirrors on_success. A connection name is not a node ID.
        edges = []
        for edge in state.edges:
            if edge.from_node != source_name or edge.edge_type != "on_success" or edge.to_node not in outputs:
                edges.append(edge)
            elif source.on_success in outputs:
                edges.append(replace(edge, to_node=source.on_success))
                if edge.to_node != source.on_success:
                    edge_hints.append(ComposerHint(f"Edge {edge.id!r} moved from {edge.to_node!r} to {source.on_success!r}."))
            else:
                edge_hints.append(ComposerHint(f"Removed edge {edge.id!r} to {edge.to_node!r}."))
        proposed_state = replace(proposed_state, edges=tuple(edges))
    return proposed_state, tuple(edge_hints)


# Options a file binding writes itself, or that record facts about the bound file's content.
_FILE_BOUND_OPTION_KEYS: Final[frozenset[str]] = frozenset(
    {"path", _SOURCE_BLOB_REF_OPTION_KEY, "mode", _SOURCE_BLOBS_OPTION_KEY, SOURCE_AUTHORING_KEY, INTERPRETATION_REQUIREMENTS_KEY}
)


def _source_kept_by_rebind(stored: SourceSpec | None, *, plugin: str) -> SourceSpec | None:
    """The stored source, narrowed to the options a same-plugin rebind keeps when the call omits ``options``.

    Supplied options replace the stored ones whole, so callers use this only
    for an omitted slot. Another plugin's options never carry over. ``None``
    when nothing is kept.
    """
    if stored is None or stored.plugin != plugin:
        return None
    # The source's own routing field supplies the previous choice on omission.
    kept = {
        key: deep_thaw(value)
        for key, value in stored.options.items()
        if key not in _FILE_BOUND_OPTION_KEYS and key != "on_validation_failure"
    }
    return replace(stored, options=kept) if kept else None


def _source_kept_by_single_blob_rebind(
    stored: SourceSpec | None, *, blob_id: str, explicit_plugin: str | None, context: ToolContext
) -> SourceSpec | None:
    """Keep every stored layout setting.

    Returns nothing when the file cannot be bound: the resolver refuses it.
    """
    selector = canonical_resource_uuid(blob_id)
    if stored is None or selector is None or context.session_engine is None or context.session_id is None:
        return None
    blob = _sync_get_blob(context.session_engine, selector, context.session_id)
    if blob is None:
        return None
    plugin = explicit_plugin
    if not plugin:
        if blob["mime_type"] not in _MIME_TO_SOURCE:
            return None
        plugin, _mime_options = _MIME_TO_SOURCE[blob["mime_type"]]
    kept_source = _source_kept_by_rebind(stored, plugin=plugin)
    if kept_source is None:
        return None
    kept = deep_thaw(kept_source.options)

    earlier_id = stored.options[_SOURCE_BLOB_REF_OPTION_KEY] if _SOURCE_BLOB_REF_OPTION_KEY in stored.options else None
    # An observed-mode guarantee is a promise about one file's columns.
    if (
        earlier_id != selector
        or SOURCE_AUTHORING_KEY in stored.options
        or is_llm_authored_creation_modality(CreationModality(blob["creation_modality"]))
    ):
        for schema_key in _GUARANTEE_SCHEMA_OPTION_KEYS:
            if _guarantee_stamp_is_card_owned(kept, stored_options=None, schema_key=schema_key):
                kept[schema_key] = {key: value for key, value in kept[schema_key].items() if key != "guaranteed_fields"}
    return replace(kept_source, options=kept)


def _rebind_reads_another_file(stored: SourceSpec, resolved: _ResolvedSourceBlob, *, context: ToolContext) -> bool:
    """Whether the bound bytes differ from the ones the stored options were set for, as far as the records show."""
    earlier_id = stored.options[_SOURCE_BLOB_REF_OPTION_KEY] if _SOURCE_BLOB_REF_OPTION_KEY in stored.options else None
    if earlier_id == resolved.payload["blob_id"]:
        # Only an authored source records which version of its file it was bound to.
        earlier_authoring = stored.options[SOURCE_AUTHORING_KEY] if SOURCE_AUTHORING_KEY in stored.options else None
        authoring = resolved.options[SOURCE_AUTHORING_KEY] if SOURCE_AUTHORING_KEY in resolved.options else None
        return authoring is not None and (earlier_authoring is None or earlier_authoring["content_hash"] != authoring["content_hash"])
    if type(earlier_id) is not str or context.session_engine is None or context.session_id is None:
        return True
    earlier = _sync_get_blob(context.session_engine, earlier_id, context.session_id)
    return earlier is None or earlier["content_hash"] != resolved.payload["content_hash"]


def _check_kept_options(
    resolved: _ResolvedSourceBlob,
    *,
    on_validation_failure: str,
    source_name: str,
    state: CompositionState,
    context: ToolContext,
) -> tuple[ToolResult | None, str | None]:
    def refuse(message: str, error_code: str) -> tuple[ToolResult, None]:
        rejected = _source_component_id(source_name)
        return _saved_graph_rejection_result(state, message, error_code=error_code, rejected_component=rejected), None

    note = f"The kept options of source '{source_name}' were not checked against the new file: its start does not show whether they fit."
    if resolved.plugin not in ("csv", "json", "text"):
        return None, note
    if context.session_engine is None or context.session_id is None:
        raise AuditIntegrityError("A resolved source blob requires the session context it was resolved in")
    blob_id = resolved.payload["blob_id"]
    # Row and bytes as one version: an update may commit while this call runs.
    blob, data = _locked_read_ready_blob(
        context.session_engine,
        context.session_id,
        blob_id,
        data_dir=context.data_dir,
        session_operation_context=context.session_operation_context,
        session_operation_authority=context.session_operation_authority,
    )
    if blob is None or data is None:
        return refuse(f"Blob '{blob_id}' is no longer available.", "source_blob_unavailable")
    if blob["content_hash"] != resolved.payload["content_hash"]:
        return refuse(f"Blob '{blob_id}' content changed while binding the source; retry the tool call.", "source_blob_changed")
    sample = FileSample(
        content=data[:_INSPECT_SOURCE_MAX_BYTES], filename=blob["filename"], mime_type=blob["mime_type"], size_bytes=blob["size_bytes"]
    )
    config = {**deep_thaw(_source_options_for_prevalidation(resolved.options)), "on_validation_failure": on_validation_failure}
    encoding_is_open = False
    if resolved.plugin == "csv":
        csv_config = CSVSourceConfig.from_dict(config)
        fit = csv_rebind_fit(csv_config, sample)
        encoding_is_open = encoding_fit(csv_config.encoding, sample) != RebindFit(checked=True)
    elif resolved.plugin == "text":
        fit = encoding_fit(TextSourceConfig.from_dict(config).encoding, sample)
    else:
        fit = json_rebind_fit(JSONSourceConfig.from_dict(config), sample)
    if fit.misfits in (("encoding",), ("delimiter", "encoding")):
        shown = shown_encoding(sample)
        encoding = "the file's encoding" if shown is None else repr(shown)
        message = f"The kept encoding cannot read the new file. {_RETRY_OPTIONS} and set encoding to {encoding}."
        if shown is None:
            message += " The sample cannot identify the file's encoding."
        message += " If the encoding is right and the file is damaged, send the same encoding."
        if "delimiter" in fit.misfits:
            message += f" To split the columns, set delimiter to {delimiter_for_filename(sample.filename) or ','!r}."
        return refuse(message, "source_options_file_mismatch")
    if fit.misfits:
        advice = ""
        if "delimiter" in fit.misfits:
            delimiter = delimiter_for_filename(sample.filename) or ","
            if fit.misfits == ("delimiter",):
                message = "Nothing was changed. The kept delimiter does not split the file. "
                message += f"To split the columns, send all options except blob_ref and set delimiter to {delimiter!r}. "
                message += "To keep one column, send all options except blob_ref with the original delimiter."
                return refuse(message, "source_options_file_mismatch")
            advice = f" To split the columns, send options with delimiter {delimiter!r}."
        if encoding_is_open:
            shown = shown_encoding(sample)
            advice += (
                " The sample cannot identify the file's encoding. Send the file's actual encoding"
                if shown is None
                else f" The file reads as {shown!r}. Send this encoding"
            )
            advice += " and a schema matching its columns with all other source options except blob_ref."
        return refuse(
            f"Source '{source_name}' was not rebound: its kept settings ({', '.join(fit.misfits)}) do not fit the new file. "
            f"Nothing was changed. Look at the new file, then call again and send options for it.{advice}",
            "source_options_file_mismatch",
        )
    enc = None if fit.checked or "encoding" not in config or encoding_fit(config["encoding"], sample).checked else shown_encoding(sample)
    return None, None if fit.checked else note + (f" Reads as {enc}. Resend options except blob_ref with encoding={enc}." if enc else "")


def _dropped_guarantee(stored: SourceSpec | None, source: SourceSpec) -> bool:
    """Whether the stored source promised columns and the rebound one does not."""
    return stored is not None and any(
        _supplied_guarantee_fields(stored.options, key)[1] and not _supplied_guarantee_fields(source.options, key)[0]
        for key in _GUARANTEE_SCHEMA_OPTION_KEYS
    )


def _rebind_cautions(
    source_name: str, source: SourceSpec, *, kept: SourceSpec | None, stored: SourceSpec | None, caution: str | None
) -> tuple[ComposerHint, ...]:
    """What the caller, and whoever approves the call, must know before relying on the kept options."""
    if kept is None:
        return ()
    cautions = [] if caution is None else [ComposerHint(caution, requires_tools=frozenset())]
    if _dropped_guarantee(stored, source):
        cautions.append(
            ComposerHint(
                f"The column promise of source '{source_name}' (guaranteed_fields) was dropped: it was given for the earlier file.",
                requires_tools=frozenset(),
            )
        )
    return tuple(cautions)


def _rebind_hints(
    source_name: str,
    source: SourceSpec,
    *,
    kept: SourceSpec | None,
    cautions: tuple[ComposerHint, ...] = (),
) -> tuple[ComposerHint, ...]:
    """Fact lines for what a rebind kept: option names only, and never the description's text."""
    hints: list[ComposerHint] = []
    if kept is not None:
        names = sorted(
            k for k in kept.options if k not in ("delimiter", "format") or (k in source.options and kept.options[k] == source.options[k])
        )
        if names:
            hints.append(
                ComposerHint(f"Source '{source_name}' kept its stored options ({', '.join(names)}); send options to replace them all.")
            )
        hints.extend(cautions)
    if source.description is not None:
        hints.append(
            ComposerHint(
                f"Source '{source_name}' kept its stored description; it may still describe the earlier file.",
                requires_tools=frozenset(),
            )
        )
    return tuple(hints)


def _execute_set_source_from_blob(
    validated: SetSourceFromBlobArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Bind the pipeline source to an existing blob.

    An omitted failure route preserves the existing named source's choice.
    A new source requires an explicit non-empty choice.
    """
    source_name = validated.source_name
    _validate_source_name_argument(source_name)

    # Echo tolerance (elspeth-c67fbbbd83): server-owned metadata that exactly
    # matches the stored source is an echo from a read-modify-write, not a
    # forgery attempt — reduce/drop it before the reserved-key gates. The
    # resolver re-stamps source_authoring from the authoritative blob record
    # regardless, so the drop loses nothing.
    stored_source = state.sources[source_name] if source_name in state.sources else None
    stored_source_options = stored_source.options if stored_source is not None else None
    # Omitted options keep the stored ones; supplied options replace them whole.
    kept = (
        None
        if "options" in validated.model_fields_set
        else _source_kept_by_single_blob_rebind(stored_source, blob_id=validated.blob_id, explicit_plugin=validated.plugin, context=context)
    )
    caller_options, requirement_echo = _normalize_echoed_interpretation_requirements(
        validated.options if kept is None else deep_thaw(kept.options),
        stored_options=stored_source_options,
    )
    caller_options, authoring_echo = _drop_echoed_source_authoring(
        caller_options,
        stored_options=stored_source_options,
    )

    # Caller options merge into the bound source's options, so a forged
    # "resolved" INVENTED_SOURCE requirement here would bypass human review even
    # though the blob path also re-stamps a pending requirement — guard at the
    # boundary rather than relying on that downstream overwrite.
    review_metadata_error = _resolver_owned_interpretation_requirement_error(
        caller_options,
        tool_name="set_source_from_blob",
        component_id=_source_component_id(source_name),
        source=True,
    )
    if review_metadata_error is not None:
        return _saved_graph_rejection_result(
            state,
            review_metadata_error,
            error_code="interpretation_requirements_invalid",
            rejected_component=_source_component_id(source_name),
        )
    caller_options = _canonicalize_authored_interpretation_requirements(
        caller_options,
        component_id=_source_component_id(source_name),
        source=True,
        existing_options=stored_source_options,
    )
    endpoint_policy_error = web_aws_s3_endpoint_url_policy_error(validated.plugin, caller_options)
    if endpoint_policy_error is not None:
        return _saved_graph_rejection_result(
            state, endpoint_policy_error, error_code="aws_s3_endpoint_url_not_allowed", rejected_component=_source_component_id(source_name)
        )

    try:
        on_vf = resolve_failure_route_choice(
            supplied_failure_route(validated.on_validation_failure)
            if "on_validation_failure" in validated.model_fields_set
            else OmittedFailureRoute(previous=state.sources[source_name].on_validation_failure if source_name in state.sources else None),
            field="on_validation_failure",
        ).value
    except FailureRouteChoiceError as exc:
        return _saved_graph_rejection_result(
            state, str(exc), error_code="failure_route_required", rejected_component=_source_component_id(source_name)
        )
    resolved = _resolve_source_blob(
        blob_id=validated.blob_id,
        keeping_options=kept is not None,
        rejection_operation=_RejectionOperation.SAVED_GRAPH,
        explicit_plugin=validated.plugin,
        caller_options=caller_options,
        on_validation_failure=on_vf,
        state=state,
        context=context,
        session_engine=context.session_engine,
        session_id=context.session_id,
        tool_name="set_source_from_blob",
        source_name=source_name,
        existing_options=state.sources[source_name].options if source_name in state.sources else None,
    )
    if isinstance(resolved, ToolResult):
        return resolved

    endpoint_policy_error = web_aws_s3_endpoint_url_policy_error(resolved.plugin, resolved.options)
    if endpoint_policy_error is not None:
        return _saved_graph_rejection_result(
            state, endpoint_policy_error, error_code="aws_s3_endpoint_url_not_allowed", rejected_component=_source_component_id(source_name)
        )

    note = None
    if kept is not None and _rebind_reads_another_file(state.sources[source_name], resolved, context=context):
        refusal, note = _check_kept_options(resolved, on_validation_failure=on_vf, source_name=source_name, state=state, context=context)
        if refusal is not None:
            return refusal

    # The tool takes no description, so a rebind keeps the stored one.
    source = SourceSpec(
        plugin=resolved.plugin,
        on_success=validated.on_success,
        options=resolved.options,
        on_validation_failure=on_vf,
        description=state.sources[source_name].description if source_name in state.sources else None,
    )
    proposed_state, edge_hints = _replace_source(state, source_name, source)
    try:
        new_state = reconcile_authoritative_reviews(state, proposed_state, turn_start=context.turn_start_state)
    except (KeyError, TypeError, ValueError) as exc:
        return _saved_graph_rejection_result(
            state,
            review_reconciliation_failure_message(exc, retry_hint="Re-inspect the pipeline and retry."),
            error_code="review_reconciliation_failed",
            rejected_component=None,
        )
    echo_note = _echoed_metadata_note(requirement_echo=requirement_echo, authoring_echo=authoring_echo)
    data = {"server_owned_metadata_note": echo_note} if echo_note is not None else {}
    cautions = _rebind_cautions(source_name, source, kept=kept, stored=stored_source, caution=note)
    bound = _mutation_result(
        new_state,
        (_source_component_id(source_name),),
        data={**data, "source_blob": resolved.payload},
        post_call_hints=(*_rebind_hints(source_name, source, kept=kept, cautions=cautions), *edge_hints),
    )
    return replace(bound, approval_notes=tuple(caution.text for caution in cautions))


class SourceBlobRowsEntry(TypedDict):
    """One ``blob_rows`` file entry, in ``_resolve_source_blobs``'s shape."""

    blob_id: str
    payload_ref: str
    filename: str
    mime_type: str
    size_bytes: int


class WrittenFile(NamedTuple):
    filename: str
    mime_type: str
    content: str


def _written_files_draft(files: Sequence[WrittenFile]) -> str:
    """Return one plain text for review, in binding order. Only a later transform decides how to parse a CSV."""
    labels: list[str] = []
    units: set[str | None] = set()
    total = 0
    for name, mime, text in files:
        count: int | None
        note = " with content, header included if there is one" if mime == "text/csv" else ""
        if mime in ("text/plain", "text/csv"):
            unit = "line"
            count = sum(1 for line in io.StringIO(text, newline=None) if mime == "text/plain" or line.strip())
        else:
            unit = "row"
            reader = SourceSpec(
                plugin="json",
                on_success="",
                options={"schema": {"mode": "observed"}, **_MIME_TO_SOURCE[mime][1]},
                on_validation_failure="discard",
            )
            count = count_file_rows(reader, name, text)
        units.add(unit if count is not None else None)
        total += count or 0
        label = "rows couldn't be counted" if count is None else f"{count} {unit}{'s' if count != 1 else ''}{note}"
        labels.append(f"{name}: {label}")
    if len(files) > 1 and len(units) == 1 and None not in units:
        labels.insert(0, f"{len(files)} files, {total} {units.pop()}{'s' if total != 1 else ''} in total")
    return "\n".join([*labels, *(f"\n--- {f.filename} ---\n{f.content}" for f in files)])


def _written_files_authoring(draft: str) -> dict[str, SourceAuthoringMetadata]:
    return _source_authoring_options(CreationModality.DISAMBIGUATED, sha256(draft.encode()).hexdigest(), created_by="assistant")


def _resolve_source_blobs(
    *,
    blob_ids: Sequence[str],
    caller_options: Mapping[str, Any],
    on_validation_failure: str,
    state: CompositionState,
    context: ToolContext,
    session_engine: Engine | None,
    session_id: str | None,
    source_name: str,
) -> tuple[Mapping[str, Any], tuple[SourceBlobPayload, ...]] | ToolResult:
    """Resolve a bounded blob-id list into authoritative blob_rows options.

    The PLURAL binding (elspeth-0c6a343921): every persisted ``blobs`` entry
    field comes from the session's authoritative blob record, never from LLM
    assertions, and the WHOLE list is validated before any composition
    mutation — one malformed, missing, duplicated, foreign, non-ready, or
    inconsistent member fails the complete call. Only files saved by the
    model are read for review.
    """
    manual_authoring_error = _reject_manual_source_authoring(caller_options, tool_name="set_source_from_blobs")
    if manual_authoring_error is not None:
        return _saved_graph_rejection_result(
            state,
            manual_authoring_error,
            error_code="interpretation_requirements_invalid",
            rejected_component=_source_component_id(source_name),
        )
    manual_blob_ref_error = _reject_manual_source_blob_ref(caller_options, tool_name="set_source_from_blobs")
    if manual_blob_ref_error is not None:
        return _saved_graph_rejection_result(
            state, manual_blob_ref_error, error_code="plugin_options_invalid", rejected_component=_source_component_id(source_name)
        )
    manual_blobs_error = _reject_manual_source_blobs(caller_options, tool_name="set_source_from_blobs")
    if manual_blobs_error is not None:
        return _saved_graph_rejection_result(
            state, manual_blobs_error, error_code="plugin_options_invalid", rejected_component=_source_component_id(source_name)
        )
    if session_engine is None or session_id is None:
        return _saved_graph_rejection_result(
            state,
            "Blob tools require session context.",
            error_code="source_binding_context_unavailable",
            rejected_component=_source_component_id(source_name),
        )
    seen_ids: set[str] = set()
    canonical_ids: list[str] = []
    for blob_id in blob_ids:
        normalized = canonical_resource_uuid(blob_id)
        if normalized is None:
            return _saved_graph_rejection_result(
                state, _BLOB_ID_UUID_ERROR, error_code="source_blob_identity_invalid", rejected_component=_source_component_id(source_name)
            )
        if normalized in seen_ids:
            return _saved_graph_rejection_result(
                state,
                f"Duplicate blob id '{blob_id}' in blob_ids.",
                error_code="source_blob_duplicate",
                rejected_component=_source_component_id(source_name),
            )
        seen_ids.add(normalized)
        canonical_ids.append(normalized)

    entries: list[SourceBlobRowsEntry] = []
    payloads: list[SourceBlobPayload] = []
    seen_hashes: dict[str, str] = {}
    written: list[WrittenFile] = []
    for blob_id in canonical_ids:
        blob = _sync_get_blob(session_engine, blob_id, session_id)
        if blob is None:
            return _saved_graph_rejection_result(
                state,
                f"Blob '{blob_id}' not found.",
                error_code="source_blob_unavailable",
                rejected_component=_source_component_id(source_name),
            )
        if blob["status"] != "ready":
            return _saved_graph_rejection_result(
                state,
                f"Blob '{blob_id}' is not ready (status: {blob['status']}).",
                error_code="source_blob_unavailable",
                rejected_component=_source_component_id(source_name),
            )
        content_hash_value = blob["content_hash"]
        if content_hash_value is None:
            raise AuditIntegrityError(f"Ready blob '{blob_id}' has no canonical content hash.")
        if content_hash_value in seen_hashes:
            return _saved_graph_rejection_result(
                state,
                f"Blob '{blob_id}' has the same content as blob '{seen_hashes[content_hash_value]}'; entries must be unique documents.",
                error_code="source_blob_duplicate",
                rejected_component=_source_component_id(source_name),
            )
        seen_hashes[content_hash_value] = blob["id"]
        entries.append(
            {
                "blob_id": blob["id"],
                "payload_ref": content_hash_value,
                "filename": blob["filename"],
                "mime_type": blob["mime_type"],
                "size_bytes": blob["size_bytes"],
            }
        )
        payloads.append(_source_blob_payload(blob))
        if blob["created_by"] == "assistant":
            fresh, data = _locked_read_ready_blob(
                session_engine,
                session_id,
                blob_id,
                data_dir=context.data_dir,
                session_operation_context=context.session_operation_context,
                session_operation_authority=context.session_operation_authority,
            )
            if fresh is None or data is None or fresh["content_hash"] != content_hash_value:
                return _saved_graph_rejection_result(
                    state,
                    f"Reconnect file '{blob_id}' to review its current contents.",
                    error_code="source_blob_review_required",
                    rejected_component=_source_component_id(source_name),
                )
            content = decode_review_file(blob_id, data)
            if isinstance(content, SourceEncodingError):
                return _saved_graph_rejection_result(
                    state, content.message, error_code="source_blob_encoding_invalid", rejected_component=_source_component_id(source_name)
                )
            written.append(WrittenFile(blob["filename"], blob["mime_type"], content))

    merged_options: dict[str, Any] = {**caller_options, _SOURCE_BLOBS_OPTION_KEY: entries}
    if written:
        draft = _written_files_draft(written)
        merged_options = dict(
            _options_with_source_blob_review(
                {**merged_options, **_written_files_authoring(draft)},
                mime_type="text/plain",
                content=draft,
                existing_options=state.sources[source_name].options if source_name in state.sources else None,
            )
        )
    # A source guarantees what it knows: blob_rows fabricates EVERY row as a
    # literal dict of exactly the plugin's five fixed custody fields
    # (blob_rows.py load(), the row construction at :226-232 over _ROW_FIELDS)
    # — the guarantee is PLUGIN-CONTRACT truth, complete by construction, not
    # a sample-header inference, so it sits outside John's uploaded-source
    # exclusion (adjudicated 2026-08-27). The declaration lives at
    # this bind seam rather than inside the plugin file to avoid
    # source_file_hash/corpus churn — possible future cleanup.
    stamped = _schema_options_with_guarantees(merged_options, _BLOB_ROWS_ROW_FIELDS)
    if stamped is not None:
        merged_options = dict(stamped)
    elif "schema" not in merged_options and "schema_config" not in merged_options:
        merged_options["schema"] = {"mode": "observed"}
    canonical_error = _canonical_interpretation_requirement_error(merged_options, tool_name="set_source_from_blobs", source=True)
    if canonical_error is not None:
        return _saved_graph_rejection_result(
            state, canonical_error, error_code="interpretation_requirements_invalid", rejected_component=_source_component_id(source_name)
        )
    plugin_error = _plugin_selection_violation(context, "source", "blob_rows")
    if plugin_error is not None:
        return _saved_graph_plugin_policy_failure(state, plugin_error, component=None, rejected_component=_source_component_id(source_name))
    context.catalog.get_schema("source", "blob_rows")
    prevalidation_error = _prevalidate_source_for_context(
        context,
        "blob_rows",
        merged_options,
        on_validation_failure,
        source_name=source_name,
    )
    if prevalidation_error is not None:
        return _saved_graph_rejection_result(
            state,
            prevalidation_error[0],
            error_code=prevalidation_error[1],
            rejected_component=_source_component_id(source_name),
            plugin_identity=("source", "blob_rows"),
        )
    return merged_options, tuple(payloads)


def _execute_set_source_from_blobs(
    validated: SetSourceFromBlobsArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Bind one or more existing blobs to a blob_rows source, atomically."""
    source_name = validated.source_name
    _validate_source_name_argument(source_name)

    # Echo tolerance (elspeth-c67fbbbd83): reduce/drop server-owned metadata
    # that exactly matches the stored source before the reserved-key gates.
    stored_source = state.sources[source_name] if source_name in state.sources else None
    stored_source_options = stored_source.options if stored_source is not None else None
    # Omitted options keep the stored ones; supplied options replace them whole.
    kept = None if "options" in validated.model_fields_set else _source_kept_by_rebind(stored_source, plugin="blob_rows")
    caller_options, requirement_echo = _normalize_echoed_interpretation_requirements(
        validated.options if kept is None else deep_thaw(kept.options),
        stored_options=stored_source_options,
    )
    caller_options, authoring_echo = _drop_echoed_source_authoring(
        caller_options,
        stored_options=stored_source_options,
    )

    review_metadata_error = _resolver_owned_interpretation_requirement_error(
        caller_options,
        tool_name="set_source_from_blobs",
        component_id=_source_component_id(source_name),
        source=True,
    )
    if review_metadata_error is not None:
        return _saved_graph_rejection_result(
            state,
            review_metadata_error,
            error_code="interpretation_requirements_invalid",
            rejected_component=_source_component_id(source_name),
        )
    caller_options = _canonicalize_authored_interpretation_requirements(
        caller_options,
        component_id=_source_component_id(source_name),
        source=True,
        existing_options=stored_source_options,
    )
    guarantee_stamp_error = _planner_guarantee_stamp_error(
        caller_options,
        stored_options=stored_source_options,
        llm_authored=False,
        tool_name="set_source_from_blobs",
        inherit_missing_shape=False,
    )
    if guarantee_stamp_error is not None:
        return _saved_graph_rejection_result(
            state, guarantee_stamp_error, error_code="source_data_contract_required", rejected_component=_source_component_id(source_name)
        )
    try:
        on_vf = resolve_failure_route_choice(
            supplied_failure_route(validated.on_validation_failure)
            if "on_validation_failure" in validated.model_fields_set
            else OmittedFailureRoute(previous=state.sources[source_name].on_validation_failure if source_name in state.sources else None),
            field="on_validation_failure",
        ).value
    except FailureRouteChoiceError as exc:
        return _saved_graph_rejection_result(
            state, str(exc), error_code="failure_route_required", rejected_component=_source_component_id(source_name)
        )
    resolved = _resolve_source_blobs(
        blob_ids=validated.blob_ids,
        caller_options=caller_options,
        on_validation_failure=on_vf,
        state=state,
        context=context,
        session_engine=context.session_engine,
        session_id=context.session_id,
        source_name=source_name,
    )
    if isinstance(resolved, ToolResult):
        return resolved
    merged_options, payloads = resolved

    # The tool takes no description, so a rebind keeps the stored one.
    source = SourceSpec(
        plugin="blob_rows",
        on_success=validated.on_success,
        options=merged_options,
        on_validation_failure=on_vf,
        description=state.sources[source_name].description if source_name in state.sources else None,
    )
    proposed_state, edge_hints = _replace_source(state, source_name, source)
    try:
        new_state = reconcile_authoritative_reviews(state, proposed_state, turn_start=context.turn_start_state)
    except (KeyError, TypeError, ValueError) as exc:
        return _saved_graph_rejection_result(
            state,
            review_reconciliation_failure_message(exc, retry_hint="Re-inspect the pipeline and retry."),
            error_code="review_reconciliation_failed",
            rejected_component=None,
        )
    echo_note = _echoed_metadata_note(requirement_echo=requirement_echo, authoring_echo=authoring_echo)
    data = {"server_owned_metadata_note": echo_note} if echo_note is not None else {}
    return _mutation_result(
        new_state,
        (_source_component_id(source_name),),
        data={**data, "source_blobs": list(payloads)},
        post_call_hints=(*_rebind_hints(source_name, source, kept=kept), *edge_hints),
    )


_REBIND_OPTIONS_NOTE: Final[str] = (
    "Rebinding with the same plugin: omit 'options' to reuse settings except file-specific ones. "
    "Check what was kept. The binding and reviews follow the new file. Supplied options replace all settings."
    " Set on_validation_failure outside options. A drawn output edge follows on_success or disappears for a processing connection."
)
_REBIND_FIT_NOTE: Final[str] = (
    "Inspect first. If refused, check the named setting and send options for the new file. "
    "Stored delimiters and formats stay. Column guarantees can drop. Check unverified settings yourself."
)

_SET_SOURCE_FROM_BLOBS_DECLARATION = ToolDeclaration(
    name="set_source_from_blobs",
    response_contract=SET_SOURCE_FROM_BLOBS_RESPONSE,
    binding=bind_arguments(SetSourceFromBlobsArgumentsModel, _execute_set_source_from_blobs, label="set_source_from_blobs arguments"),
    kind=ToolKind.BLOB_MUTATION,
    description=(
        "Wire one or more READY session blobs as a blob_rows source: one blob becomes one row "
        "carrying its payload hash and bounded metadata, in the given order. Every entry field "
        "is resolved from the session's authoritative records — never pass document content. "
        "Use this for pasted/uploaded binary documents (jpeg/png/pdf) feeding "
        "aws_textract_inline_analysis (directly, or via pdf_rasterize for multipage PDFs); "
        "route each format to its configured consumer. "
        "Files you saved share one review card per source, including at YAML import. User uploads need no file review. "
        f"{_REBIND_OPTIONS_NOTE}"
    ),
    json_schema={
        "type": "object",
        "properties": {
            "blob_ids": {
                "type": "array",
                "items": {"type": "string", "description": "Ready session blob ID."},
                "minItems": 1,
                "maxItems": 1000,
                "description": "Blob IDs in authoring order (becomes source-row order). No duplicates.",
            },
            "source_name": {
                "type": "string",
                "description": "Source root name to bind. Defaults to 'source'.",
            },
            "on_success": {
                "type": "string",
                "description": ("Published connection. Match a downstream 'input', 'branches' value or 'sink_name' by name, not node ID."),
                "examples": ["documents"],
            },
            "on_validation_failure": {
                "type": ["string", "null"],
                "description": _SOURCE_VALIDATION_FAILURE_DESCRIPTION,
            },
            "options": {
                "type": "object",
                "description": ("Optional blob_rows config (e.g. schema)." + _SOURCE_OPTIONS_OWNERSHIP_SCHEMA_NOTE),
            },
        },
        "required": ["blob_ids", "on_success"],
        "additionalProperties": False,
    },
    blob_store_only=False,
    augments_on_failure=True,
)


_SET_SOURCE_FROM_BLOB_DECLARATION = ToolDeclaration(
    name="set_source_from_blob",
    response_contract=SET_SOURCE_FROM_BLOB_RESPONSE,
    binding=bind_arguments(SetSourceFromBlobArgumentsModel, _execute_set_source_from_blob, label="set_source_from_blob arguments"),
    kind=ToolKind.BLOB_MUTATION,
    description=(
        "Wire a blob as the pipeline source. Resolves the blob's storage path "
        "internally and infers the source plugin from its MIME type. "
        "Use 'options' for plugin-specific config (e.g., 'column' and 'schema' for text sources). "
        f"{_REBIND_OPTIONS_NOTE} {_REBIND_FIT_NOTE}"
    ),
    json_schema={
        "type": "object",
        "properties": {
            "blob_id": {"type": "string", "description": "Blob ID to use as source."},
            "source_name": {
                "type": "string",
                "description": "Source root name to bind. Defaults to 'source'.",
            },
            "plugin": {
                "type": "string",
                "description": "Source plugin override (e.g. 'csv'). Inferred from MIME type if omitted.",
            },
            "on_success": {
                "type": "string",
                "description": ("Published connection. Match a downstream 'input', 'branches' value or 'sink_name' by name, not node ID."),
                "examples": ["raw_url_rows", "csv_rows", "fetched_text"],
            },
            "on_validation_failure": {
                "type": ["string", "null"],
                "description": _SOURCE_VALIDATION_FAILURE_DESCRIPTION,
            },
            "options": {
                "type": "object",
                "description": (
                    "Plugin-specific config (merged with blob path). Required fields vary by plugin: "
                    "text sources need 'column' (output field name) and 'schema' (e.g., {mode: 'observed'})."
                    + _SOURCE_OPTIONS_OWNERSHIP_SCHEMA_NOTE
                ),
            },
        },
        "required": ["blob_id", "on_success"],
        "additionalProperties": False,
    },
    blob_store_only=False,
    augments_on_failure=True,
)


def _first_nonempty_csv_row(content: str, *, delimiter: str = ",") -> tuple[str, ...] | None:
    """Return the first non-empty CSV row, if any."""
    for row in _bounded_csv_rows(content, delimiter=delimiter):
        if any(cell.strip() for cell in row):
            return tuple(row)
    return None


def _first_nonempty_csv_row_of_blob(storage: Path, *, session_id: str, blob_id: str) -> tuple[str, ...] | Literal["unreadable"] | None:
    """Return the CSV header of one stored blob from a bounded prefix of its own file."""
    with open_blob_custody_content(storage, session_id=session_id, blob_id=blob_id) as handle:
        try:
            return _first_nonempty_csv_row_in_window(handle.read(_INLINE_CSV_HEADER_READ_BYTES + 1))
        except (UnicodeDecodeError, _CsvContentBoundaryError):
            return "unreadable"


def _first_nonempty_csv_row_in_window(raw: bytes) -> tuple[str, ...] | None:
    """Return a candidate CSV header from a bounded file prefix.

    Takes one byte past ``_INLINE_CSV_HEADER_READ_BYTES`` solely to tell apart
    two situations that both start out looking like a parse failure:

    * The file genuinely ends within the window and the parser still can't
      complete a record. The caller checks the stored bytes for corruption.
    * The file continues past the window and its first record (typically a
      long quoted cell) simply straddles the boundary, so the truncated
      prefix ends mid-record. This is expected truncation of an otherwise
      well-formed CSV, not corruption, so the header is reported as
      undeterminable (``None``) rather than as a parse failure.

    Structural limit violations (oversized cell/row, embedded NUL) are never
    swallowed here regardless of truncation: a cell that already exceeds the
    limit within the visible prefix only gets longer with more data, so it is
    a genuine finding either way.

    The same window-edge-truncation reasoning applies to decoding: a
    multi-byte UTF-8 character straddling the window boundary is not
    corruption either, so the trailing partial sequence is decoded with
    ``final=not truncated_by_window`` — an incremental decoder buffers (and
    silently drops) a dangling partial sequence at the end of input rather
    than raising, but still raises immediately on bytes that are invalid
    UTF-8 regardless of what follows, and still raises on any incomplete
    sequence when the file's real EOF was reached (``final=True``).
    """
    truncated_by_window = len(raw) > _INLINE_CSV_HEADER_READ_BYTES
    content = raw[:_INLINE_CSV_HEADER_READ_BYTES]
    decoder = codecs.getincrementaldecoder("utf-8")()
    text = decoder.decode(content, final=not truncated_by_window)
    try:
        return _first_nonempty_csv_row(text)
    except _CsvParseIncompleteError:
        if truncated_by_window:
            return None
        raise


def _is_header_only_csv(content: str) -> tuple[str, ...] | None:
    """Return the sole CSV row when content is header-only, otherwise None."""
    header: tuple[str, ...] | None = None
    for row in _bounded_csv_rows(content):
        if not any(cell.strip() for cell in row):
            continue
        if header is not None:
            return None
        header = tuple(row)
    return header


@dataclass(frozen=True, slots=True)
class _InlineCsvSourceRefusal:
    error_code: Literal["inline_source_csv_inspection_failed", "inline_source_comparison_incomplete", "inline_source_content_conflict"]
    message: str


def _header_only_inline_csv_conflict(
    prepared: _PreparedBlobCreate,
    *,
    session_engine: Engine,
    session_id: str,
) -> _InlineCsvSourceRefusal | None:
    """Distinguish inspection/comparison refusals from a matching uploaded CSV."""
    if prepared.mime_type != "text/csv":
        return None
    try:
        header = _is_header_only_csv(prepared.content_bytes.decode("utf-8"))
    except _CsvContentBoundaryError:
        return _InlineCsvSourceRefusal(
            error_code="inline_source_csv_inspection_failed",
            message="Refusing inline CSV because it exceeds bounded CSV inspection limits.",
        )
    if header is None:
        return None

    with session_engine.connect() as conn:
        rows = conn.execute(
            select(blobs_table)
            .where(
                blobs_table.c.session_id == session_id,
                blobs_table.c.mime_type == "text/csv",
                blobs_table.c.status == "ready",
                blobs_table.c.created_by == "user",
                blobs_table.c.size_bytes > len(prepared.content_bytes),
            )
            .limit(_INLINE_CSV_CANDIDATE_SCAN_LIMIT + 1)
        ).fetchall()

    if len(rows) > _INLINE_CSV_CANDIDATE_SCAN_LIMIT:
        return _InlineCsvSourceRefusal(
            error_code="inline_source_comparison_incomplete",
            message=(
                "Refusing header-only inline CSV because the ready uploaded CSV candidate scan limit was exceeded. "
                "Use source.blob_id or sources.<name>.blob_id, or call list_blobs then set_source_from_blob where offered."
            ),
        )

    matches: list[BlobToolRecord] = []
    for row in rows:
        blob = _blob_row_to_tool_dict(row)
        try:
            candidate_header = _first_nonempty_csv_row_of_blob(Path(blob["storage_path"]), session_id=session_id, blob_id=blob["id"])
            if candidate_header == header or candidate_header == "unreadable":
                with open_blob_custody_content(Path(blob["storage_path"]), session_id=session_id, blob_id=blob["id"]) as handle:
                    read_verified_custody_content(handle, blob_id=blob["id"], expected_hash=blob["content_hash"], prefix_bytes=1)
        except (BlobContentMissingError, OSError) as exc:
            raise AuditIntegrityError(
                f"Ready uploaded blob '{blob['id']}' storage_path could not be read during set_pipeline inline CSV custody check"
            ) from exc
        if candidate_header == header:
            matches.append(blob)

    if not matches:
        return None

    choices = ", ".join(f"{blob['filename']} ({blob['id']}, {blob['size_bytes']} bytes)" for blob in matches)
    return _InlineCsvSourceRefusal(
        error_code="inline_source_content_conflict",
        message=(
            "Refusing header-only inline CSV for set_pipeline because ready uploaded CSV blob(s) "
            f"with matching headers already exist in this session: {choices}. "
            "Use source.blob_id or sources.<name>.blob_id, or call list_blobs then set_source_from_blob where offered."
        ),
    )


def _inspect_source_precondition(state: CompositionState, context: ToolContext) -> ToolResult | None:
    if context.session_engine is None or context.session_id is None:
        return _failure_result(state, "Blob tools require session context.")
    return None


def _bound_csv_inspection_answer(
    state: CompositionState,
    blob_id: str,
    blob: BlobToolRecord,
    data: bytes,
    generic_facts: SourceInspectionFacts,
) -> tuple[SourceInspectionFacts, int | None, str | None] | None:
    bound = [
        source
        for source in state.sources.values()
        if source.plugin == "csv"
        and source.options.get(_SOURCE_BLOB_REF_OPTION_KEY) == blob_id
        and source.options.get("columns") is not None
    ]
    if not bound:
        return None
    inspections: dict[tuple[tuple[str, ...], str, int, str], SourceInspectionFacts] = {}
    invalid = False
    for source in bound:
        try:
            columns = _csv_source_columns(source.options)
            if columns is None:
                raise ValueError("explicit CSV columns are absent")
            settings = (
                columns,
                _csv_source_delimiter(source.options),
                _csv_source_skip_rows(source.options),
                codecs.lookup(_csv_source_encoding(source)).name,
            )
            if settings not in inspections:
                inspections[settings] = inspect_csv_source_content(
                    content=data,
                    filename=blob["filename"],
                    mime_type=blob["mime_type"],
                    columns=settings[0],
                    delimiter=settings[1],
                    skip_rows=settings[2],
                    blob_id=UUID(blob_id),
                    content_hash=blob["content_hash"],
                    total_size_bytes=blob["size_bytes"],
                    encoding=settings[3],
                )
        except (LookupError, ValueError):
            invalid = True
    if invalid or len(inspections) != 1:
        counts = {len(settings[0]) for settings in inspections} or {len(generic_facts.observed_headers or ())}
        count = next(iter(counts)) if len(counts) == 1 else None
        warning = BOUND_CSV_SETTINGS_CONFLICT_WARNING if len(inspections) > 1 else BOUND_CSV_SETTINGS_INVALID_WARNING
        return generic_facts, count, warning
    settings, configured = next(iter(inspections.items()))
    return configured, len(settings[0]), None


def _execute_inspect_source(
    validated: InspectSourceArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Inspect a blob-backed source and return bounded structural facts.

    Mirrors the lifecycle and integrity guards of ``_execute_get_blob_content``
    (only ``ready`` blobs are readable; SHA-256 verified; UnicodeDecodeError
    surfaced as tool-failure) but returns ``SourceInspectionFacts`` rather
    than raw content. Samples up to 100 rows within the first 8 KiB and streams the full file to verify its integrity hash.

    Facts include inferred types, URL candidates, warnings, redacted identity
    and headers. CSV labels can be first-record values.
    """
    assert context.session_engine is not None and context.session_id is not None, "inspect_source requires admitted session context"

    blob_id = canonical_resource_uuid(validated.blob_id)
    if blob_id is None:
        return _failure_result(state, _BLOB_ID_UUID_ERROR)
    blob, data = _locked_read_ready_blob(
        context.session_engine,
        context.session_id,
        blob_id,
        data_dir=context.data_dir,
        session_operation_context=context.session_operation_context,
        session_operation_authority=context.session_operation_authority,
        prefix_bytes=_INSPECT_SOURCE_MAX_BYTES,
    )
    if blob is None:
        return _failure_result(state, f"Blob '{blob_id}' not found.")

    blob_status = blob["status"]
    if blob_status != "ready":
        return _failure_result(
            state,
            f"Blob '{blob_id}' is not readable — status is '{blob_status}', expected 'ready'.",
        )
    if data is None:
        return _failure_result(state, f"Blob storage file missing for '{blob_id}'.")

    facts = inspect_blob_content(
        content=data,
        filename=blob["filename"],
        mime_type=blob["mime_type"],
        blob_id=UUID(blob_id),
        content_hash=blob["content_hash"],
        total_size_bytes=blob["size_bytes"],
    )
    bound_answer = _bound_csv_inspection_answer(state, blob_id, blob, data, facts)
    if bound_answer is None and validated.encoding is not None:
        if facts.source_kind != "csv":
            return _failure_result(state, "Explicit encoding is supported only for CSV or TSV source inspection.")
        try:
            encoding = codecs.lookup(validated.encoding).name
            # Validate the external codec against the bounded bytes before the
            # owned facts builder. Non-text codecs and unsupported error modes
            # are user input errors; facts-builder invariant failures still raise.
            data.decode(encoding, errors="replace")
        except (LookupError, ValueError):
            return _failure_result(state, "CSV inspection requires a supported text encoding.")
        facts = inspect_csv_source_content(
            content=data,
            filename=blob["filename"],
            mime_type=blob["mime_type"],
            delimiter=delimiter_for_filename(blob["filename"]) or ",",
            skip_rows=0,
            blob_id=UUID(blob_id),
            content_hash=blob["content_hash"],
            total_size_bytes=blob["size_bytes"],
            encoding=encoding,
            warn_on_decode_error=True,
        )
        facts = replace(
            facts,
            warnings=(
                *facts.warnings,
                f"csv_explicit_encoding: {encoding}; applies only to this bounded inspection and does not configure the pipeline source",
            ),
        )
    if bound_answer is not None:
        facts, column_count, warning = bound_answer
    else:
        column_count = len(facts.observed_headers or ()) if facts.source_kind == "csv" else None
        warning = UNBOUND_CSV_LABEL_WARNING if facts.source_kind == "csv" else None
    facts_wire = facts_to_dict(facts)
    warnings = list(facts.warnings)
    if warning is not None:
        warnings.append(warning)
    facts_payload: SourceInspectionWire = {
        "source_kind": facts_wire["source_kind"],
        "redacted_identity": facts_wire["redacted_identity"],
        "byte_range_inspected": facts_wire["byte_range_inspected"],
        "sample_row_count": facts_wire["sample_row_count"],
        "observed_headers": None if bound_answer is not None else facts_wire["observed_headers"],
        "inferred_types": None if bound_answer is not None and warning is not None else facts_wire["inferred_types"],
        "url_candidates": None,
        "warnings": warnings,
        "runtime_headers": None if bound_answer is not None else facts_wire["runtime_headers"],
        "field_name_mapping": None if bound_answer is not None else facts_wire["field_name_mapping"],
        "observed_column_count": column_count,
        "url_candidate_count": None if bound_answer is not None and warning is not None else len(facts.url_candidates),
    }
    try:
        require_no_credential_material(facts_payload, (), surface="composer_source_inspection")
    except CredentialMaterialRefused as exc:
        return _failure_result(
            state,
            exc.detail,
            error_code="credential_material_rejected",
        )
    return _discovery_result(state, facts_payload)


_INSPECT_SOURCE_DECLARATION = ToolDeclaration(
    name="inspect_source",
    response_contract=SOURCE_INSPECTION_RESPONSE_CONTRACT,
    binding=bind_arguments(
        InspectSourceArgumentsModel, _execute_inspect_source, label="inspect_source arguments", precondition=_inspect_source_precondition
    ),
    kind=ToolKind.BLOB_DISCOVERY,
    description=(
        "Return bounded structural facts about a blob-backed source: `source_kind`, "
        "`observed_headers`, `runtime_headers`, `field_name_mapping` (raw CSV labels to runtime row keys), "
        "`sample_row_count`, `inferred_types` (lexical scalar-type observations per column, not runtime coercions), "
        "`observed_column_count`, `url_candidates` (always null), `url_candidate_count`, and `warnings`, "
        "plus `byte_range_inspected` (the byte window "
        "inspected) and `redacted_identity` (`filename`, `mime_type`, `byte_size`, `blob_id`, "
        "`content_hash_prefix` — nothing secret). Samples up to 100 rows within the first 8 KiB and "
        "streams the full file to verify its integrity hash. Use this "
        "before declaring a fixed CSV/JSON schema. CSV labels are the first record and can be values when no bound source names the columns. "
        "When a bound source names columns, file labels and URL text are withheld while their counts and configured-name type hints remain. "
        "For headered CSV, declare runtime_headers exactly (case_study_ becomes case_study), or the source field_mapping target; "
        "field_name_mapping preserves the raw-label provenance and headerless columns are carried as written. "
        "Expect null runtime_headers outside CSV/TSV. If null for CSV/TSV, check warnings about names, parsing, "
        "truncation or encoding before declaring fields. "
        "For CSV/TSV, pass encoding when the intended source encoding is known (for example utf-8-sig for a UTF-8 BOM). "
        "This selects only the inspection's decoding; configure the same encoding on the source separately. "
        "Uploaded/path-bound headers are samples, not guaranteed_fields: use a flexible/fixed schema with "
        "non-optional fields for a runtime contract, or source_data_contract review and user acknowledgement "
        "for observed-mode guarantees. Numbers and numeric strings can look alike. Check runtime types and convert "
        "as needed before a numeric gate or value_transform."
    ),
    json_schema={
        "type": "object",
        "properties": {
            "blob_id": {
                "type": "string",
                "description": "ID of the blob to inspect.",
            },
            "encoding": {
                "type": ["string", "null"],
                "minLength": 1,
                "maxLength": 128,
                "description": "Explicit CSV/TSV text encoding for this bounded inspection only. Use null for default blob inspection.",
            },
        },
        "required": ["blob_id"],
        "additionalProperties": False,
    },
)


def _patched_json_format_error(options: PluginOptions, source: SourceSpec, *, source_name: str, context: ToolContext) -> str | None:
    """``_json_format_error`` for the file a source is bound to; without the file there is nothing to say."""
    if context.session_engine is None or context.session_id is None:
        return None
    blob_id = options[_SOURCE_BLOB_REF_OPTION_KEY]
    blob, data = _locked_read_ready_blob(
        context.session_engine,
        context.session_id,
        blob_id,
        data_dir=context.data_dir,
        session_operation_context=context.session_operation_context,
        session_operation_authority=context.session_operation_authority,
    )
    if blob is None or data is None:
        return None
    return _json_format_error(
        options,
        data,
        on_validation_failure=source.on_validation_failure,
        reading=f"Source '{source_name}' would read blob '{blob_id}'",
    )


def _execute_patch_source_options(
    validated: PatchSourceOptionsArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Apply a merge-patch to the current source options."""
    source_name = validated.source_name
    if source_name not in state.sources:
        return _saved_graph_rejection_result(
            state,
            f"No source named '{source_name}' configured to patch.",
            error_code="source_not_found",
            rejected_component=_source_component_id(source_name),
        )
    current_source = state.sources[source_name]
    # The plugin comes from persisted state, not from this request: resolve
    # it through the request's policy view before anything downstream
    # (prevalidation, the plugin_identity stamp) may assume it resolves. A
    # plugin removed or renamed between deployments, or no longer authorized
    # by this snapshot, is a policy rejection — the same one set_source gives
    # — never a raise out of the schema augmentation (elspeth-e405ad7cd2 R8-fix1).
    plugin_error = _plugin_selection_violation(context, "source", current_source.plugin)
    if plugin_error is not None:
        return _saved_graph_plugin_policy_failure(state, plugin_error, component=None, rejected_component=_source_component_id(source_name))
    context.catalog.get_schema("source", current_source.plugin)
    patch: Mapping[str, Any] = validated.patch

    # Echo tolerance (elspeth-c67fbbbd83): a patch echoing the stored
    # server-owned metadata verbatim asserts nothing new — reduce/drop it
    # before the reserved-key gates. The merge-patch then leaves the stored
    # values untouched.
    patch, requirement_echo = _normalize_echoed_interpretation_requirements(
        patch,
        stored_options=current_source.options,
    )
    patch, authoring_echo = _drop_echoed_source_authoring(
        patch,
        stored_options=current_source.options,
    )

    manual_authoring_error = _reject_manual_source_authoring(patch, tool_name="patch_source_options")
    if manual_authoring_error is not None:
        return _saved_graph_rejection_result(
            state,
            manual_authoring_error,
            error_code="interpretation_requirements_invalid",
            rejected_component=_source_component_id(source_name),
        )
    manual_blobs_error = _reject_manual_source_blobs(patch, tool_name="patch_source_options")
    if manual_blobs_error is not None:
        return _saved_graph_rejection_result(
            state, manual_blobs_error, error_code="plugin_options_invalid", rejected_component=_source_component_id(source_name)
        )
    # Checked on the PATCH delta like the forged-requirement gate below: an
    # echoed stamp asserts nothing new; a new or changed one is the silent
    # stamp the evidence-class ruling forbids (elspeth-1dddcfee3a).
    guarantee_stamp_error = _planner_guarantee_stamp_error(
        patch,
        stored_options=current_source.options,
        llm_authored=_model_authored_columns(state, source_name),
        tool_name="patch_source_options",
        inherit_missing_shape=True,
    )
    if guarantee_stamp_error is not None:
        return _saved_graph_rejection_result(
            state, guarantee_stamp_error, error_code="source_data_contract_required", rejected_component=_source_component_id(source_name)
        )
    # Check the LLM-supplied PATCH delta (not the merged result): a patch that
    # carries a forged "resolved" INVENTED_SOURCE requirement is the live review
    # bypass vector. Checking the delta — mirroring patch_node_options — leaves a
    # legitimately-resolved requirement already in stored options untouched.
    review_metadata_error = _resolver_owned_interpretation_requirement_error(
        patch,
        tool_name="patch_source_options",
        component_id=_source_component_id(source_name),
        source=True,
    )
    if review_metadata_error is not None:
        return _saved_graph_rejection_result(
            state,
            review_metadata_error,
            error_code="interpretation_requirements_invalid",
            rejected_component=_source_component_id(source_name),
        )
    patch = _canonicalize_authored_interpretation_requirements(
        patch,
        component_id=_source_component_id(source_name),
        source=True,
        existing_options=current_source.options,
    )
    if _SOURCE_BLOB_REF_OPTION_KEY in patch:
        return _saved_graph_rejection_result(
            state,
            "Cannot patch 'blob_ref' on a source. Re-bind via set_source_from_blob to change the underlying blob.",
            error_code="source_binding_locked",
            rejected_component=_source_component_id(source_name),
        )

    # Lock the (path, blob_ref) pair on blob-backed sources.  Once
    # set_source_from_blob has bound a source to a blob, the path is the
    # blob's canonical storage_path and is not patchable: any divergence
    # breaks runtime path resolution and composer/runtime agreement.
    # Replace the binding via a fresh set_source_from_blob instead of patching it.
    if _SOURCE_BLOB_REF_OPTION_KEY in current_source.options:
        forbidden_keys = {"path"} & patch.keys()
        if forbidden_keys:
            return _saved_graph_rejection_result(
                state,
                "Cannot patch "
                f"{sorted(forbidden_keys)} on a blob-backed source. "
                "The 'path' is bound to the referenced blob's canonical "
                "storage_path. Re-bind via set_source_from_blob to change the underlying blob.",
                error_code="source_binding_locked",
                rejected_component=_source_component_id(source_name),
            )

    new_options = _apply_merge_patch(current_source.options, dict(patch))
    canonical_error = _canonical_interpretation_requirement_error(new_options, tool_name="patch_source_options", source=True)
    if canonical_error is not None:
        return _saved_graph_rejection_result(
            state,
            canonical_error,
            error_code="interpretation_requirements_invalid",
            rejected_component=_source_component_id(source_name),
        )
    endpoint_policy_error = web_aws_s3_endpoint_url_policy_error(current_source.plugin, new_options)
    if endpoint_policy_error is not None:
        return _saved_graph_rejection_result(
            state, endpoint_policy_error, error_code="aws_s3_endpoint_url_not_allowed", rejected_component=_source_component_id(source_name)
        )
    credential_error = _saved_graph_credential_wiring_contract_failure(
        state,
        component_id=_source_component_id(source_name),
        component_type="source",
        plugin_type="source",
        plugin_name=current_source.plugin,
        options=new_options,
    )
    if credential_error is not None:
        return credential_error

    # S2: Validate patched source paths against allowlist
    path_error = _validate_source_path(
        new_options,
        context.data_dir,
        session_id=context.session_id,
        require_data_dir=context.require_data_dir_for_paths,
        mcp_root_authority=context.mcp_root_authority,
    )
    if path_error is not None:
        return _saved_graph_rejection_result(
            state,
            _path_policy_refusal_message(
                context,
                _WEB_SOURCE_FILE_BINDING_MESSAGE,
            ),
            error_code="source_path_policy_invalid",
            rejected_component=_source_component_id(source_name),
        )

    # Pre-validate patched options against config model
    prevalidation_error = _prevalidate_source_for_context(
        context,
        current_source.plugin,
        new_options,
        current_source.on_validation_failure,
        source_name=source_name,
    )
    if prevalidation_error is not None:
        return _saved_graph_rejection_result(
            state,
            prevalidation_error[0],
            error_code=prevalidation_error[1],
            rejected_component=_source_component_id(source_name),
            plugin_identity=("source", current_source.plugin),
        )
    if current_source.plugin == "json" and _SOURCE_BLOB_REF_OPTION_KEY in new_options and {"format", "data_key"} & patch.keys():
        format_error = _patched_json_format_error(new_options, current_source, source_name=source_name, context=context)
        if format_error is not None:
            return _saved_graph_rejection_result(
                state, format_error, error_code="source_options_file_mismatch", rejected_component=_source_component_id(source_name)
            )

    new_source = replace(current_source, options=new_options)
    proposed_state = state.with_named_source(source_name, new_source)
    # Rehydrate server-owned review evidence over the merged options — the
    # same post-build step patch_node_options runs. Without it, an echoed
    # requirement row reduced to its pending shell above would persist as
    # PENDING and silently downgrade an already-resolved review.
    try:
        new_state = reconcile_authoritative_reviews(state, proposed_state, turn_start=context.turn_start_state)
    except (KeyError, TypeError, ValueError) as exc:
        return _saved_graph_rejection_result(
            state,
            review_reconciliation_failure_message(exc, retry_hint="Re-inspect the pipeline and retry."),
            error_code="review_reconciliation_failed",
            rejected_component=None,
        )
    data = None
    echo_note = _echoed_metadata_note(requirement_echo=requirement_echo, authoring_echo=authoring_echo)
    if echo_note is not None:
        data = {"server_owned_metadata_note": echo_note}

    previous_content = project_composer_authority_payload(state.to_dict())
    reconciled_content = project_composer_authority_payload(new_state.to_dict())
    reconciled_content["version"] = state.version
    # Compare the complete reconciled content, including review evidence.
    # Standard JSON preserves bool/int/float distinctions that Python
    # equality and RFC 8785 hashes can erase; the projection retains
    # meaningful source and branch order while sorting ordinary mappings.
    unchanged = json.dumps(previous_content, sort_keys=True, allow_nan=False) == json.dumps(
        reconciled_content, sort_keys=True, allow_nan=False
    )
    if unchanged:
        return _mutation_result(state, (), data=data)
    return _mutation_result(new_state, (_source_component_id(source_name),), data=data)


def _handle_patch_source_options(
    validated: PatchSourceOptionsArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    result = _execute_patch_source_options(validated, state, context)
    if not result.success:
        return result
    source_name = validated.source_name
    if source_name not in result.updated_state.sources:
        return result
    source = result.updated_state.sources[source_name]
    # Hints speak only about the option keys this patch touched.
    return _attach_post_call_hints(
        result,
        context.catalog,
        plugin_type="source",
        tool_name="patch_source_options",
        plugin_name=source.plugin,
        config_snapshot={key: source.options[key] for key in validated.patch if key in source.options},
    )


_PATCH_SOURCE_OPTIONS_DECLARATION = ToolDeclaration(
    name="patch_source_options",
    response_contract=PATCH_SOURCE_OPTIONS_RESPONSE,
    binding=bind_arguments(PatchSourceOptionsArgumentsModel, _handle_patch_source_options, label="patch_source_options arguments"),
    kind=ToolKind.MUTATION,
    description="Apply a shallow merge-patch to a named source's options. "
    "Keys in the patch overwrite existing keys. "
    "Keys set to null are deleted. Missing keys are unchanged.",
    json_schema={
        "type": "object",
        "properties": {
            "source_name": {
                "type": "string",
                "description": "Source root name to patch. Defaults to 'source'.",
            },
            "patch": {
                "type": "object",
                "description": "Merge-patch to apply to source options." + _SOURCE_OPTIONS_OWNERSHIP_SCHEMA_NOTE,
            },
        },
        "required": ["patch"],
        "additionalProperties": False,
    },
    augments_on_failure=True,
)


def _execute_clear_source(
    validated: ClearSourceArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Remove the pipeline source."""
    del context  # unused; signature uniformity with the other handlers.
    source_name = validated.source_name
    new_state = state.without_named_source(source_name)
    if new_state is None:
        return _saved_graph_rejection_result(
            state,
            f"No source named '{source_name}' configured to clear.",
            error_code="source_not_found",
            rejected_component=_source_component_id(source_name),
        )
    if source_name != "source":
        references = [edge.id for edge in state.edges if edge.from_node == source_name or edge.to_node == source_name]
        if references:
            return _saved_graph_rejection_result(
                state,
                f"Edges reference this source: {', '.join(references)}. "
                "Repoint each with upsert_edge using the same ID or remove it with remove_edge, then retry clear_source.",
                error_code="source_still_referenced",
                rejected_component=_source_component_id(source_name),
            )
    return _mutation_result(new_state, (_source_component_id(source_name),))


_CLEAR_SOURCE_DECLARATION = ToolDeclaration(
    name="clear_source",
    response_contract=CLEAR_SOURCE_RESPONSE,
    binding=bind_arguments(ClearSourceArgumentsModel, _execute_clear_source, label="clear_source arguments"),
    kind=ToolKind.MUTATION,
    description=(
        "Clear a source. Before clearing a named source, repoint its edges with upsert_edge or remove them with remove_edge. "
        "Clearing the default 'source' leaves its edges in place for reconfiguration."
    ),
    json_schema={
        "type": "object",
        "properties": {
            "source_name": {
                "type": "string",
                "description": "Source root name to clear. Defaults to 'source'.",
                "minLength": 1,
                "default": "source",
            },
        },
        "required": [],
        "additionalProperties": False,
    },
)


TOOLS_IN_MODULE: tuple[ToolDeclaration, ...] = (
    _LIST_SOURCES_DECLARATION,
    _SET_SOURCE_DECLARATION,
    _PATCH_SOURCE_OPTIONS_DECLARATION,
    _CLEAR_SOURCE_DECLARATION,
    _SET_SOURCE_FROM_BLOB_DECLARATION,
    _SET_SOURCE_FROM_BLOBS_DECLARATION,
    _INSPECT_SOURCE_DECLARATION,
)
"""Every tool declared in this module, in stable order.

``_dispatch.py`` aggregates this tuple alongside every other plane's
TOOLS_IN_MODULE to build the registered-tool universe."""
