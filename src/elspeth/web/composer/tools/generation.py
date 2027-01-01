"""Composer generation plane — preview, diff, explain, plugin schema, proof diagnostics."""

from __future__ import annotations

import ast
import hmac
import json
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any, Final, Literal, TypedDict, assert_never, final
from uuid import UUID

from opentelemetry import metrics
from pydantic import BaseModel, ConfigDict, Field, JsonValue
from sqlalchemy import Engine

from elspeth.contracts.contract_builder import ContractBuilder
from elspeth.contracts.declaration_contracts import resolve_payload_schema_key_sets
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError
from elspeth.contracts.freeze import deep_thaw, freeze_fields
from elspeth.contracts.json_parser import DUPLICATE_JSON_KEY, parse_json_strict
from elspeth.contracts.plugin_assistance import ComposerHint, ComposerHintWire, PluginAssistanceExample
from elspeth.contracts.plugin_protocols import SinkProtocol, SourceProtocol, TransformProtocol
from elspeth.contracts.plugin_roles import require_output_declaring_plugin
from elspeth.contracts.schema import FieldDefinition, get_aggregation_contract_options, get_raw_schema_config
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.contracts.schema_contract_factory import create_contract_from_config
from elspeth.contracts.session_operation import SessionOperationContext
from elspeth.contracts.trust_boundary import observation_boundary, trust_boundary
from elspeth.contracts.value_source import get_catalog_values
from elspeth.core.config import _MAX_CONNECTION_NAME_LENGTH, _MAX_NODE_NAME_LENGTH, _RESERVED_EDGE_LABELS
from elspeth.core.expression_parser import ExpressionEvaluationError, ExpressionEvaluationKind, ExpressionParser
from elspeth.plugins.infrastructure.config_base import (
    APPEND_OUTPUT_COLLISION_POLICIES,
    WRITE_OUTPUT_COLLISION_POLICIES,
    PluginConfigError,
)
from elspeth.plugins.infrastructure.manager import (
    get_shared_plugin_manager,
    http_fetch_transform_names,
)
from elspeth.plugins.sources.field_normalization import check_declared_fields_reachable
from elspeth.plugins.sources.json_source import JSONSourceConfig
from elspeth.plugins.transforms.llm.model_catalog import (
    MODEL_CATALOG_OPENROUTER,
    OPENROUTER_LITELLM_PREFIX,
    read_litellm_model_list,
)
from elspeth.web.blobs.protocol import BlobIntegrityError
from elspeth.web.catalog.protocol import PluginKind
from elspeth.web.composer._producer_resolver import ProducerResolver, published_success_connection, source_producer_id
from elspeth.web.composer._validation_probe import is_inline_content_reference, prepare_validation_probe_options
from elspeth.web.composer.csv_source_sample import CSVSourceSample, sample_csv_source
from elspeth.web.composer.error_codes import EXACT_VALIDATION_EXPLANATION_FACTS as EXACT_VALIDATION_EXPLANATION_FACTS
from elspeth.web.composer.hint_requirements import validate_hint_requirements
from elspeth.web.composer.redaction import _JsonInteger, _OmittableString
from elspeth.web.composer.response_contracts import SelectedResponseContract
from elspeth.web.composer.source_inspection import (
    NESTED_FIELD_WARNING,
    ConfiguredJsonInspection,
    SourceInspectionFacts,
    derive_extra_column_risk,
    derive_required_header_mismatch_risk,
    inspect_blob_content,
    inspect_csv_source_content,
    inspect_json_source_content,
    inspect_text_source_content,
    runtime_resolved_observed_headers,
)
from elspeth.web.composer.state import (
    _LLM_SYSTEM_PROMPT_MISSING_EXPLANATION,
    _LLM_SYSTEM_PROMPT_MISSING_FIX,
    _LLM_USER_PROMPT_MISSING_EXPLANATION,
    _LLM_USER_PROMPT_MISSING_FIX,
    _PROMPT_TEMPLATE_UNDECLARED_ROW_FIELDS_EXPLANATION,
    _PROMPT_TEMPLATE_UNDECLARED_ROW_FIELDS_FIX,
    _QUERY_GENERATED_FIELDS_REQUIRED_EXPLANATION,
    _QUERY_GENERATED_FIELDS_REQUIRED_FIX,
    _QUERY_INPUT_COLUMNS_UNDECLARED_EXPLANATION,
    _QUERY_INPUT_COLUMNS_UNDECLARED_FIX,
    _TRANSFORM_DECLARED_NOT_GUARANTEED_EXPLANATION,
    _TRANSFORM_DECLARED_NOT_GUARANTEED_FIX,
    _TRANSFORM_OUTPUT_COLLISION_EXPLANATION,
    _TRANSFORM_OUTPUT_COLLISION_FIX,
    BATCH_VALUE_FIELD_TYPES,
    COMPOSER_COALESCE_MERGES,
    COMPOSER_COALESCE_POLICIES,
    COMPOSER_NODE_TYPES,
    NESTED_MERGE_FIELDS_REWIRE,
    CompositionState,
    NodeSpec,
    SourceSpec,
    ValidationEntryDict,
    _coalesce_branch_connections,
    _is_config_probe_exception,
    _runtime_nodes_downstream_of_connection,
    _source_options_have_schema,
    _validate_gate_expression,
)
from elspeth.web.composer.tool_result_envelope import ValidationCodeGuidance, ValidationGuidance
from elspeth.web.composer.tools._common import (
    _PLUGIN_UNAVAILABLE_EXPLANATIONS,
    _TRIGGER_CONDITION_DESCRIPTION,
    EmptyToolArgumentsModel,
    ToolContext,
    ToolResult,
    _discovery_result,
    _plugin_selection_violation,
    _saved_graph_plugin_policy_failure,
    _saved_graph_rejection_result,
    _source_options_for_prevalidation,
    diff_states,
)
from elspeth.web.composer.tools._generation_responses import (
    DIFF_PIPELINE_RESPONSE_CONTRACT,
    EXPLAIN_VALIDATION_ERROR_RESPONSE_CONTRACT,
    LIST_MODELS_RESPONSE_CONTRACT,
    PLUGIN_ASSISTANCE_RESPONSE_CONTRACT,
    PREVIEW_PIPELINE_RESPONSE_CONTRACT,
    ProofDiagnosticPayload,
    ProofEvidencePayload,
    StructuralCheckPayload,
    StructuralErrorPayload,
    StructuralPreviewPayload,
    _PluginAssistanceExamplePayload,
)
from elspeth.web.composer.tools._generation_schema_response import PLUGIN_SCHEMA_PROMISED_FIELDS, PLUGIN_SCHEMA_RESPONSE_CONTRACT
from elspeth.web.composer.tools.binding import bind_arguments
from elspeth.web.composer.tools.blobs import (
    BlobToolRecord,
    _locked_read_ready_blob,
)
from elspeth.web.composer.tools.declarations import (
    ToolDeclaration,
    ToolKind,
)
from elspeth.web.execution.schemas import CHECK_OUTCOME_SKIPPED_AFTER_FAILURE, ValidationResult
from elspeth.web.interpretation_state import (
    DISPLAY_TITLE_MAX_LENGTH,
    RAW_HTML_CLEANUP_REVIEW_DRAFT,
    RAW_HTML_CLEANUP_USER_TERM,
    REGISTERED_PIPELINE_DECISION_USER_TERMS,
    VAGUE_TERM_QUERY_OVERRIDE_REPAIR,
    materialize_state_for_authoring,
)
from elspeth.web.plugin_policy.models import PluginUnavailableReason
from elspeth.web.sessions.protocol import SessionOperationAuthority

_AUTHORING_VALIDATION_COUNTER = metrics.get_meter("elspeth.web.composer.tools").create_counter(
    "composer.authoring_validation.total",
    description="Total authoring (Stage 1) validation outcomes from preview_pipeline",
)


@trust_boundary(
    tier=3,
    source="CSV-source 'delimiter' option from external / LLM-authored composer source options",
    source_param="options",
    suppresses=("R1",),
    invariant="raises ValueError when 'delimiter' is present but not a single-character str; never coerces",
    test_ref="tests/unit/web/composer/test_generation_source_option_boundaries.py::test_csv_source_delimiter_rejects_non_string",
    test_fingerprint="70dcc85656bdccb86ef9d40258841bfbb2ef3123bbe836f9a7ca4266091d3716",
)
def _csv_source_delimiter(options: Mapping[str, Any]) -> str:
    raw = options.get("delimiter")
    if raw is None:
        return ","
    if type(raw) is not str:
        raise ValueError(f"csv source delimiter must be str when present; got {type(raw).__name__}")
    if len(raw) != 1:
        raise ValueError(f"csv source delimiter must be one character; got {raw!r}")
    return raw


@trust_boundary(
    tier=3,
    source="CSV-source 'skip_rows' option from external / LLM-authored composer source options",
    source_param="options",
    suppresses=("R1",),
    invariant="raises ValueError when 'skip_rows' is present but not a non-negative int; never coerces",
    test_ref="tests/unit/web/composer/test_generation_source_option_boundaries.py::test_csv_source_skip_rows_rejects_non_int",
    test_fingerprint="975c5318f2f88801e228ad4934c33851d6bf6ecb82891032a22d305ccf7b2f21",
)
def _csv_source_skip_rows(options: Mapping[str, Any]) -> int:
    raw = options.get("skip_rows")
    if raw is None:
        return 0
    if type(raw) is not int:
        raise ValueError(f"csv source skip_rows must be int when present; got {type(raw).__name__}")
    if raw < 0:
        raise ValueError(f"csv source skip_rows must be non-negative; got {raw}")
    return raw


@trust_boundary(
    tier=3,
    source="CSV-source 'columns' option from external / LLM-authored composer source options",
    source_param="options",
    suppresses=("R1", "R5"),
    invariant="raises ValueError when 'columns' is present but not a list/tuple of str; never coerces",
    test_ref="tests/unit/web/composer/test_generation_source_option_boundaries.py::test_csv_source_columns_rejects_non_sequence",
    test_fingerprint="b5bb902a03d873d14c816d002ab58e9dd8d99c5f51c2136166480bdaf6ac94e6",
)
def _csv_source_columns(options: Mapping[str, Any]) -> tuple[str, ...] | None:
    raw = options.get("columns")
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"csv source columns must be a list of strings when present; got {type(raw).__name__}")
    columns: list[str] = []
    for idx, item in enumerate(raw):
        if type(item) is not str:
            raise ValueError(f"csv source columns[{idx}] must be str; got {type(item).__name__}")
        columns.append(item)
    return tuple(columns)


@trust_boundary(
    tier=3,
    source="CSV-source 'field_mapping' option from external / LLM-authored composer source options",
    source_param="options",
    suppresses=("R5",),
    invariant="raises ValueError when 'field_mapping' is present but not a Mapping of str→str; never coerces",
    test_ref="tests/unit/web/composer/test_generation_field_mapping.py::test_csv_source_field_mapping_rejects_non_mapping",
    test_fingerprint="0b60b2320a348028e1b74cecfe0ed49335417a9844e7478f1a652eb2725e68ac",
)
def _csv_source_field_mapping(options: Mapping[str, Any]) -> dict[str, str] | None:
    raw = options["field_mapping"] if "field_mapping" in options else None
    if raw is None:
        return None
    # Accept any Mapping, not just dict: CompositionState options are deep-frozen,
    # so field_mapping arrives as a MappingProxyType. A `type(raw) is dict` check
    # wrongly rejects the frozen mapping (Tier-3 structural validation of external/
    # LLM-authored config — isinstance is the correct, subtype-aware guard here).
    if not isinstance(raw, Mapping):
        raise ValueError(f"csv source field_mapping must be a mapping when present; got {type(raw).__name__}")
    mapping: dict[str, str] = {}
    for key, value in raw.items():
        if type(key) is not str:
            raise ValueError(f"csv source field_mapping keys must be str; got {type(key).__name__}")
        if type(value) is not str:
            raise ValueError(f"csv source field_mapping[{key!r}] must be str; got {type(value).__name__}")
        mapping[key] = value
    return mapping


_EXPRESSION_GRAMMAR = """\
Expression Syntax Reference
===========================
Applies to gate conditions, value_transform expressions and LLM result_checks.

Variables:
  row      - The current row as a dict. Access fields via row['field_name'].

Field access:
  row['field_name']       Direct access (expression evaluation fails if missing)
  row.get('field_name')   Returns None if missing (NO default argument allowed)

Operators:
  ==, !=, <, >, <=, >=   Comparison
  is, is not              Identity (None checks only, e.g. row.get('x') is not None)
  and, or, not            Boolean logic
  in, not in              Membership test
  +, -, *, /, //, %       Arithmetic
  x if condition else y   Ternary conditional

Literals:
  Strings, numbers, and the constants True, False, None
  [..] lists, (..) tuples, {..} sets, {'k': v} dicts — consume sets inside expressions (e.g. membership or len); never store a set in a row value

Built-in functions (only these are allowed):
  len()       Length of a sequence or string
  abs()       Absolute value of a number
  lower()     Lowercase a string, e.g. lower(row['name'])
  upper()     Uppercase a string
  strip()     Trim whitespace (or given characters: strip(row['x'], 'z'))
  casefold()  For comparing without case
  starts_with(value, prefix)  Exact case-sensitive leading prefix; exactly two strings, no offsets or tuple prefixes
  word_count(value)  Whitespace-delimited token count of a string; punctuation within a token does not split it
  decimal_within(left, right, tolerance)  Inclusive absolute difference of numeric decimal spellings, no epsilon

decimal_within requires finite int/float values (not bool or strings) and a nonnegative tolerance.
It compares the values received; it does not recover source text or undo earlier binary-float arithmetic.
word_count scans the full string and temporarily splits on Python whitespace; empty/all-whitespace text gives zero.

Helpers are function-call form only — row['x'].lower(), .startswith(), .split() and slices are rejected.
int(), str(), float() and bool() are NOT available.
Types come from upstream (source, conversions, authored outputs). No field is cast, but
text % x formats x, and True/False count as 1/0.
A stored value_transform result cannot be a set: use a list. Its target type is
derived when the expression is provable over declared inputs; otherwise it is any.
Nested subscript results may be any.

Examples:
  row['confidence'] >= 0.85
  row['status'] == 'approved'
  row['category'] in ('A', 'B', 'C')
  row.get('optional_field') is not None
  row['score'] > 0.5 and row['status'] != 'rejected'
  len(row['name']) > 0

Forbidden:
  row.get('field', default)   Default values fabricate data — use 'is not None' test
  int(row['x'])               Type coercion — coerce at source schema instead
  row['x'] is row['y']        'is'/'is not' compare against None only
  Imports, lambdas, comprehensions, attribute access (except row.get)
"""


def get_expression_grammar() -> str:
    """Return the gate expression syntax reference."""
    return _EXPRESSION_GRAMMAR


class GetPluginSchemaArgumentsModel(BaseModel):
    plugin_type: PluginKind
    name: str

    model_config = ConfigDict(extra="forbid")


class ExplainValidationErrorArgumentsModel(BaseModel):
    error_text: str

    model_config = ConfigDict(extra="forbid")


class GetPluginAssistanceArgumentsModel(BaseModel):
    plugin_type: PluginKind
    plugin_name: str
    issue_code: str | None = None

    model_config = ConfigDict(extra="forbid")


class ListModelsArgumentsModel(BaseModel):
    provider: _OmittableString = None
    limit: _JsonInteger = Field(default=50, ge=1)

    model_config = ConfigDict(extra="forbid")


def _handle_get_plugin_schema(
    validated: GetPluginSchemaArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    plugin_type = validated.plugin_type
    name = validated.name
    policy_error = _plugin_selection_violation(context, plugin_type, name)
    if policy_error is not None:
        return _saved_graph_plugin_policy_failure(state, policy_error, component=None, rejected_component=None)
    schema = context.catalog.get_schema(plugin_type, name)
    return _discovery_result(state, schema)


_GET_PLUGIN_SCHEMA_DECLARATION = ToolDeclaration(
    response_contract=PLUGIN_SCHEMA_RESPONSE_CONTRACT,
    name="get_plugin_schema",
    binding=bind_arguments(GetPluginSchemaArgumentsModel, _handle_get_plugin_schema, label="get_plugin_schema arguments"),
    kind=ToolKind.DISCOVERY,
    description=(
        "Get a plugin's configuration schema. Both `data` shapes share "
        + ", ".join(f"`{field}`" for field in PLUGIN_SCHEMA_PROMISED_FIELDS)
        + ". Compact results add `plugin_id` and `schema_hash`. Full results add `name`, `plugin_type` and `description`. "
        "`usage_when_not_to_use` is binding on selection. It may come from a profile and is null if none applies. "
        "`web_config_authority` tells you how to configure the plugin (`user_configurable` — author raw `options` directly; "
        "`user_configurable_with_policy` — author raw `options` the same way; `operator_profiled` — supply "
        "`options.profile` and any other required public fields. Leave profile-managed settings alone)."
    ),
    json_schema={
        "type": "object",
        "properties": {
            "plugin_type": {
                "type": "string",
                "enum": ["source", "transform", "sink"],
                "description": "Plugin type.",
            },
            "name": {
                "type": "string",
                "description": "Plugin name (e.g. 'csv').",
            },
        },
        "required": ["plugin_type", "name"],
        "additionalProperties": False,
    },
    cacheable=True,
)


@dataclass(frozen=True, slots=True)
class ExpressionGrammarResponse:
    grammar: str


def _admit_expression_grammar(value: object) -> ExpressionGrammarResponse:
    if type(value) is ExpressionGrammarResponse:
        grammar = value.grammar
    elif isinstance(value, Mapping) and value.keys() == {"grammar"}:
        grammar = value["grammar"]
    else:
        raise FrameworkBugError("Malformed expression grammar response")
    if type(grammar) is not str:
        raise FrameworkBugError("Malformed expression grammar response")
    return ExpressionGrammarResponse(grammar)


def _encode_expression_grammar(value: ExpressionGrammarResponse) -> JsonValue:
    return {"grammar": value.grammar}


EXPRESSION_GRAMMAR_RESPONSE_CONTRACT = SelectedResponseContract(_admit_expression_grammar, _encode_expression_grammar)


def _handle_get_expression_grammar(
    _validated: EmptyToolArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    del context  # unused; signature uniformity with the other handlers.
    # A closed one-key payload, not the bare reference string: ``ToolResult``
    # admits only mapping / sequence / model payloads (elspeth-e405ad7cd2,
    # D2), and a scalar was the one discovery shape that slipped past the
    # scoped gate runs until the planner suite constructed this result.
    return _discovery_result(state, {"grammar": get_expression_grammar()})


_GET_EXPRESSION_GRAMMAR_DECLARATION = ToolDeclaration(
    response_contract=EXPRESSION_GRAMMAR_RESPONSE_CONTRACT,
    name="get_expression_grammar",
    binding=bind_arguments(EmptyToolArgumentsModel, _handle_get_expression_grammar, label="get_expression_grammar arguments"),
    kind=ToolKind.DISCOVERY,
    description=(
        "Get the expression syntax reference for gate conditions, value_transform expressions and LLM result_checks. "
        "The result carries the full reference text under `grammar`."
    ),
    json_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    cacheable=True,
)


# One suggested fix per plugin-unavailability reason. Every
# ``PluginUnavailableReason`` value is emitted as a tool ``error_code``
# (``_plugin_policy_failure`` -> ``_failure_result(..., error_code=reason.value)``),
# so the planner's redacted repair feedback can carry any of them — yet the whole
# family resolved to NOTHING through ``explain_validation_code`` until now: the
# model saw a bare token like ``credential_unavailable`` and had no way to learn
# whether to pick a different plugin, wait for an operator, or stop trying. This
# dict is TOTAL over the enum (a new reason KeyErrors here at import time rather
# than silently degrading to an unexplained code), and the *explanation* half is
# reused verbatim from ``_PLUGIN_UNAVAILABLE_EXPLANATIONS`` so the copy the model
# reads cannot drift from the copy the tool failure already carries.
_PLUGIN_UNAVAILABLE_FIXES: Final[dict[PluginUnavailableReason, str]] = {
    PluginUnavailableReason.NOT_AUTHORIZED: (
        "Pick a plugin from the live catalogue (list_sources / list_sinks / list_transforms return only usable ones) — "
        "re-emitting the same plugin cannot enable it. If the user needs this one specifically, say plainly that an "
        "operator must turn it on in this deployment's plugin policy."
    ),
    PluginUnavailableReason.NOT_INSTALLED: (
        "Pick an installed plugin from list_sources / list_sinks / list_transforms; check the name for a typo first. "
        "No change to the options can conjure a plugin this deployment does not have."
    ),
    PluginUnavailableReason.LOCAL_REQUIREMENT_MISSING: (
        "Pick a different plugin from the live catalogue, or tell the user an operator must install the missing "
        "requirement in this deployment — the pipeline itself cannot supply it."
    ),
    PluginUnavailableReason.CREDENTIAL_MISSING: (
        "Pick a plugin whose credential this deployment already holds, or tell the user an operator must configure "
        "this plugin's credential. Never invent a literal credential value or a secret_ref name to work around it."
    ),
    PluginUnavailableReason.PROFILE_UNAVAILABLE: (
        "Pick a plugin the live catalogue offers, or tell the user an operator must configure an operator profile "
        "for this one before it can be used."
    ),
    PluginUnavailableReason.WEB_SURFACE_PROHIBITED: (
        "Use an operator-controlled connector, allowlisted ingestion job, or batch/CLI runtime instead. This refusal is "
        "categorical: no option change, no credential, and no operator setting can make this plugin usable here, so do "
        "not re-emit it."
    ),
}


_LEGACY_PLUGIN_UNAVAILABLE_REASONS: Final = (
    PluginUnavailableReason.NOT_AUTHORIZED,
    PluginUnavailableReason.NOT_INSTALLED,
    PluginUnavailableReason.LOCAL_REQUIREMENT_MISSING,
    PluginUnavailableReason.CREDENTIAL_MISSING,
    PluginUnavailableReason.PROFILE_UNAVAILABLE,
    PluginUnavailableReason.WEB_SURFACE_PROHIBITED,
)


_DUPLICATE_NODE_FIX: Final = (
    "Resubmit the complete set_pipeline proposal with unique node ids. Keep each pending review's node id, type and plugin. "
    "Update every reference to the renamed node, including routes, edges and scope_opener. In a saved pipeline without "
    "reviews, removal by id removes every node with that id. Restore intended nodes and wiring."
)
_DUPLICATE_OUTPUT_FIX: Final = (
    "Resubmit the complete set_pipeline proposal with unique sink_name values and retarget routes and edges. "
    "In a saved pipeline, removing an output by sink_name removes every output with that sink_name. "
    "Restore the intended outputs, routes and edges."
)
_DUPLICATE_EDGE_FIX: Final = (
    "Resubmit the complete set_pipeline proposal with unique edge ids and preserve the intended routes. "
    "In a saved pipeline, removing an edge by id removes every edge with that id and can clear a mirrored sink route."
)
_SEPARATE_FORKS_FIX: Final = (
    "For separate barriers sharing a fork, place an unbound fan-out outside all bound regions. Give each barrier "
    "its own fork gate on a separate arm. Preserve each arm's processing and use globally unique branch names. "
    f"{NESTED_MERGE_FIELDS_REWIRE}"
)
_SOURCE_GUARANTEES_FIX: Final = (
    "Check the candidate's producers. Trace a missing field back through forwarding nodes to the node or source that creates it, "
    "and supply it there. Without explicit guaranteed_fields, declare the field as required in fields (fixed or flexible). "
    "required_fields alone gives no guarantee. Use flexible mode for uploads or paths. You must not author "
    "guaranteed_fields from samples. Header inference needs observed Composer-authored CSV (text/csv, UTF-8), "
    "skip_rows=0 and no columns, field_mapping, fields or guaranteed_fields overrides."
)
_INVALID_OPTIONS_FIX: Final = (
    "Correct the option the validator names in the rejected call, then send that call again complete. A rejected new "
    "component was not saved, so there is nothing to patch. Only a component get_pipeline_state shows can be edited in place."
)
_AGGREGATION_TRIGGER_FIX: Final = (
    "For EOF omit trigger or use {} (required for EOF-only plugins). If allowed, trigger.count is a "
    "positive integer. Respect get_plugin_schema's composer_hints row cap even at EOF."
)
_CONSUMER_REWIRE: Final = (
    "Update the input or mapped branch value and both sides of {x: x} for renamed branches. "
    "Match row_union input to its first branch connection. Update or remove affected edges, keeping genuine sink references. "
    "Keep downstream field requirements satisfied, including renamed nested fields."
)


_RESERVED_NAMES: Final[str] = ", ".join(f"'{label}'" for label in sorted(_RESERVED_EDGE_LABELS))
_CONNECTION_NAME_RULE: Final[str] = (
    f"of 1-{_MAX_CONNECTION_NAME_LENGTH} characters that starts with a letter, a digit or one underscore and uses only letters, "
    f"digits, underscores and hyphens. Do not use a reserved name ({_RESERVED_NAMES})"
)
_COALESCE_POLICIES: Final[str] = ", ".join(COMPOSER_COALESCE_POLICIES).replace("best_effort", "best_effort (requires timeout_seconds)")
_WRITE_POLICIES: Final[str] = " or ".join(f"'{policy}'" for policy in sorted(WRITE_OUTPUT_COLLISION_POLICIES))
_APPEND_POLICIES: Final[str] = " or ".join(f"'{policy}'" for policy in sorted(APPEND_OUTPUT_COLLISION_POLICIES))

_VALIDATION_ERROR_PATTERNS: Final[tuple[tuple[str, str, str], ...]] = (
    (
        r"diff_baseline_unavailable|No baseline available",
        "This surface supplied no usable comparison baseline; this does not establish whether saved revisions exist.",
        "Use get_pipeline_state for the current state. Request a diff again when this surface supplies its comparison baseline.",
    ),
    (
        r"Duplicate node ID: '(.+)'",
        "Two nodes have the same ID. Each node must have a unique identifier.",
        _DUPLICATE_NODE_FIX,
    ),
    (
        r"Duplicate output name: '(.+)'",
        "Two outputs have the same name. Each output must have a unique name.",
        _DUPLICATE_OUTPUT_FIX,
    ),
    (
        r"Duplicate edge ID: '(.+)'",
        "Two edges have the same ID. Each edge must have a unique identifier.",
        _DUPLICATE_EDGE_FIX,
    ),
    (
        r"Transform '(.+)' must not have '(.+)' field",
        "A transform node has a field that only gates should have (condition or routes).",
        "Set node_type to 'gate' if routing is needed, or remove the field.",
    ),
    (
        r"coalesce_config_invalid|Coalesce '(.+)' does not accept options",
        "A coalesce is a built-in structural node; it has no runtime options contract, so authored options cannot be preserved.",
        "Resubmit the complete set_pipeline proposal without coalesce options. Keep its input, branches, policy, "
        "merge, optional timeout_seconds and any on_success sink route.",
    ),
    (
        r"row_union_config_invalid",
        "A row_union contains plugin, options, routing, aggregation, or coalesce-only configuration that the structural barrier forbids.",
        "Keep only id, node_type='row_union', input, branches, on_success, and an optional finite positive timeout_seconds.",
    ),
    (
        r"row_union_name_invalid",
        "The row_union name does not satisfy the runtime identifier contract.",
        "Choose a name of 1-38 characters that starts with a letter and contains only letters, digits, underscores, "
        "and hyphens; do not use a reserved label or a name beginning with '__'.",
    ),
    (
        r"row_union_branches_invalid",
        "A row_union needs at least two declared fork branches.",
        "Provide an ordered branches mapping with at least two unique branch names and input connections.",
    ),
    (
        r"row_union_branch_invalid",
        "A row_union branch name or connection is empty or breaks the runtime name rules.",
        f"Give every branch a unique alias and a unique incoming connection, each a name {_CONNECTION_NAME_RULE}. "
        "Rename the matching fork_to branch, and every route or input that uses the old name, in the same proposal.",
    ),
    (
        r"row_union_input_mismatch",
        "The row_union adapter input does not equal the first declared branch connection.",
        "Set input to the first value in the ordered branches mapping.",
    ),
    (
        r"row_union_on_success_invalid",
        "A row_union must publish released rows through an on_success connection with a valid name.",
        f"Set on_success to a downstream processing connection {_CONNECTION_NAME_RULE}. Match an input or branches value.",
    ),
    (
        r"row_union_timeout_invalid",
        "The row_union timeout is not a finite positive number.",
        "Omit timeout_seconds or set it to a finite number greater than zero.",
    ),
    (
        r"row_union_branch_alias_unreachable",
        "A row_union branch alias does not match a fork branch declared upstream.",
        "Use the upstream gate's fork_to branch names as the row_union branches keys.",
    ),
    (
        r"row_union_branch_unreachable",
        "A row_union branch connection is not produced by the corresponding fork branch.",
        "Wire each branch transform's on_success to the matching row_union branches value.",
    ),
    (
        r"row_union_branch_not_downstream",
        "A row_union branch alias maps to a connection that is not downstream of that alias's own fork edge.",
        "Wire each branches[alias] value through processing that starts at the matching gate fork branch.",
    ),
    (
        r"row_union_branch_aggregation_invalid",
        "A transform-mode aggregation inside a fork branch loses the per-row identity required to satisfy the row_union group.",
        "Move the aggregation upstream of the fork that feeds the row_union, or downstream of its release — "
        "aggregators are banned inside every bound region regardless of output_mode (spec §7 rule 6, ruling 25).",
    ),
    (
        r"row_union_nested_fork_invalid",
        "A nested fork inside a row_union branch replaces the enclosing branch identity, so the require-all group cannot complete.",
        "Resubmit the complete set_pipeline proposal with fan-out outside all bound regions, before the row_union fork. "
        "Keep every branch of that fork wired to the union. Repeat bypassed processing that supplies readers' required fields.",
    ),
    (
        r"row_union_downstream_group_invalid",
        "A row_union release reaches a downstream early-trigger aggregation or correlated barrier that can split, "
        "drop, or duplicate members of the indivisible N-to-N group.",
        "For an aggregation, omit trigger or use trigger: {} so only end_of_source flushes, or move it upstream of "
        "the fork. For a downstream coalesce or row_union, move that barrier upstream of the fork or terminate the "
        "released group at a sink.",
    ),
    (
        r"row_union_schema_incompatible",
        "For the first long-format conflict, check 'row_union_schema' when present. Compare 'conflicting_fields' across "
        "'branches' by 'branch' and 'mode'. Fixed schemas need mutual structural compatibility (identical declarations suffice). "
        "Compare 'fields' by 'name', 'field_type', 'required' and 'nullable'. With either flexible, only different concrete "
        "types on shared fields conflict ('any' is compatible).",
        "Resubmit the complete set_pipeline proposal after tracing row_union_schema conflicts to candidate producers. "
        "Change the producing option or data, use a supported declaration matching the values, or convert before the union. "
        "Distinct names work if shapes agree. Check every branch pair.",
    ),
    (
        r"fork_branch_multiple_barriers",
        "Multiple barriers claim the same branch name. Each branch can join only one barrier.",
        "Resubmit the complete set_pipeline proposal with each barrier closing one bound fork's complete roster of at least two "
        "branches. Remove or replace each stray claim. Set row_union.input to the first branch connection. "
        f"{_SEPARATE_FORKS_FIX}",
    ),
    (
        r"fork_mixed_closure_invalid",
        "A fork routes some branches to a barrier and others to sinks or ordinary nodes. A fork is either fully "
        "bound (every branch reaches its one closer) or fully unbound (pure fan-out).",
        "Route every fork branch to the same coalesce/row_union, or route every branch to a sink or an ordinary node. "
        "For a partial merge, use nested forks: an outer fan-out whose branch contains its own fork and closer.",
    ),
    (
        r"fork_multiple_closers_invalid",
        "One fork's branches close at multiple barriers.",
        f"Resubmit the complete set_pipeline proposal with each bound fork's whole roster closing at one barrier. {_SEPARATE_FORKS_FIX}",
    ),
    (
        r"fork_roster_mismatch",
        "The barrier's declared branches do not equal the fork's declared branch list — whole-roster closure requires exact equality.",
        "Make the coalesce/row_union branches keys exactly the gate's fork_to list — same names, none added, none missing.",
    ),
    (
        r"bound_region_sink_inside",
        "A path inside a bound group (fork→coalesce/row_union, or scope opener→collector) reaches a sink "
        "before the group's closer, so a member could leave the group without settling.",
        "Route the in-region chain to the group's closer and move the sink after it; only the closer "
        "releases tokens out of a bound region.",
    ),
    (
        r"bound_region_undeclared_expand|Multi-row transform '(.+)' inside bound region",
        "A bound group cannot account for rows expanded without a declared scope.",
        "Resubmit the complete set_pipeline proposal with a batch-aware collector needing no flush window. Set scope_name, "
        "scope_opener (expander id) and scope_policy. Feed the expanding arm to the collector input. Retarget the enclosing "
        "closer to the collector's on_success. Match row_union input to its first branch connection.",
    ),
    (
        # Ordered before the unbound-fork entry: both headlines start
        # "Fork gate '...' inside bound region", and patterns match in list
        # order against raw text (specific-first).
        r"bound_region_row_union_fork|Fork gate '(.+)' inside bound region '(.+)' closes at row_union",
        "A fork inside a bound group closes at a row_union. A row_union passes the original branch "
        "tokens through instead of merging them, so every member of the enclosing group would arrive "
        "at the group's closer once per branch — violating the one-token-per-member guarantee "
        "(spec §7 rule 5).",
        "Close the in-group fork at a coalesce (which merges to one token per member), or move the "
        "fork and its row_union outside the group.",
    ),
    (
        r"bound_region_unbound_fork|Fork gate '(.+)' inside bound region '(.+)' is unbound",
        "A fork sits inside a bound group (a scope, or a fork→coalesce/row_union region) without a coalesce or "
        "row_union of its own, so its branches multiply the group's members with no roster accounting for them "
        "(spec §7 rule 5).",
        "Close the fork at a coalesce inside the group before the group's closer (a row_union cannot close "
        "an in-group fork — it passes branch tokens through instead of merging them), or move the fork outside the group.",
    ),
    (
        r"bound_region_aggregation_invalid",
        "An aggregation sits inside a bound group (fork→coalesce, fork→row_union, or scope). A batch flush "
        "consumes members the group's roster must account for, so losses inside the batch would be invisible.",
        "Move the aggregation before the group's opener or after its closer. Inside the region, "
        "use a scoped expansion with a collector that emits one summary per group.",
    ),
    (
        r"on_error_closer_out_of_region|names closer .* but .* is not inside that closer's bound region",
        "The row is outside the group closed by the step named in on_error. That group cannot count this row as lost.",
        "Use a sink name or 'discard'. Only a step in a group can name the step that closes it.",
    ),
    # ── Collector node kind (barrier-scopes spec §3, Task 12) ──────────────
    (
        r"collector_missing_scope|has no complete scope binding|no scopes: entry",
        "A collector is an EXPAND-group closer and requires a complete scope binding (spec §7 rule 1); "
        "without one it has no group to close.",
        "Set scope_name (the scope identifier), scope_opener (the multi-row transform that opens the "
        "group), and scope_policy ('require_all' or 'best_effort') on the collector node.",
    ),
    (
        r"collector_scope_policy_invalid|scope_policy .* is not a valid policy",
        "The collector's scope_policy is outside the closed group-arrival vocabulary.",
        "Set scope_policy to 'require_all' (a lost member fails the group) or 'best_effort' (the group "
        "settles with what arrived). There is no default — the author decides.",
    ),
    (
        r"scope_opener_unknown|scope_opener '(.+)' does not name a transform",
        "The collector's scope_opener does not name a transform node in the pipeline, so no expansion "
        "opens the group this collector would close.",
        "Set scope_opener to the multi-row transform (creates_tokens=True) whose expanded rows this "
        "collector reassembles, and declare that transform in the pipeline.",
    ),
    (
        r"scope_opener_not_multi_row|opener '(.+)' is not a multi-row transform",
        "The collector's scope_opener names a transform that does not expand rows (creates_tokens=False), "
        "so nothing opens the group this collector would close and no row can reach it.",
        "Set scope_opener to an expanding transform (for example json_explode or line_explode) — the one "
        "whose expanded rows this collector reassembles — or remove the collector if no expansion exists.",
    ),
    (
        r"collector_has_trigger_invalid|Collector '(.+)' does not accept 'trigger'",
        "A collector flushes on end_of_group only; count/timeout/condition triggers are inexpressible "
        "on a closer (a timeout would silently short the group).",
        "Remove the trigger field from the collector node. For early-trigger batching use an "
        "aggregation node outside any bound region instead.",
    ),
    (
        r"collector_has_on_error_invalid|Collector '(.+)' does not accept 'on_error'",
        "A collector failure is a whole-group verdict settled through the scope's group policy and nesting; "
        "there is no per-row collector error route.",
        "Remove on_error from the collector. Use scope_policy to choose require_all or best_effort group "
        "arrival semantics; nesting determines whether a failed group escalates outward or terminates.",
    ),
    (
        r"collector_missing_plugin|Collector '(.+)' is missing required field 'plugin'",
        "A collector node needs a batch-transform plugin to reassemble its group.",
        "Set plugin on the collector node to a batch-aware transform (the same plugin contract aggregations use).",
    ),
    (
        r"collector_plugin_not_batch_aware|is_batch_aware=False",
        "The collector's plugin is a row-level transform; collectors reuse the batch-transform plugin "
        "contract and flush the whole group as one batch.",
        "Set plugin to a batch-aware transform, or use a transform node if per-row processing was intended.",
    ),
    (
        r"collector_config_invalid|Collector '(.+)' does not accept field",
        "The collector node carries fields outside its shape (gate, coalesce, or aggregation fields).",
        "Re-emit the collector with only plugin/input/on_success/options plus its scope "
        "binding fields (scope_name/scope_opener/scope_policy).",
    ),
    (
        r"collector_on_success_dangling|Collector '(.+)' on_success '(.+)' is neither a sink",
        "The collector's flush destination resolves to neither a declared sink nor a connection any downstream node consumes.",
        "Set the collector's on_success to a declared sink name, downstream input or branches value.",
    ),
    (
        r"scope_name_duplicate|Scope name '(.+)' is declared twice",
        "Two collectors declare the same scope_name, so the scope identifier is ambiguous.",
        "Give each collector its own unique scope_name.",
    ),
    (
        r"scope_opener_duplicate|Transform '(.+)' opens two scopes",
        "Two collectors bind the same opener transform — one scope per opener.",
        "Point each collector's scope_opener at its own multi-row transform, or remove the duplicate collector.",
    ),
    (
        r"scope_name_invalid|Scope name '(.+)' (?:is reserved|contains invalid characters)|Scope name exceeds max length",
        "The collector's scope_name breaks the name rules, or is a reserved name.",
        f"Set scope_name to a name of 1-{_MAX_NODE_NAME_LENGTH} characters that starts with a letter and uses only letters, digits, "
        f"underscores and hyphens. Do not use a reserved name ({_RESERVED_NAMES}).",
    ),
    (
        r"node_scope_fields_unsupported|does not accept collector scope field",
        "A non-collector node carries scope_name/scope_opener/scope_policy, which bind an EXPAND group only on collector nodes.",
        "Remove the scope_* fields from this node, or re-emit it as node_type='collector' if it is the group's closer.",
    ),
    (
        r"gate_duplicate_fork_branch",
        "A gate declares the same fork branch name more than once, so the declared branch set is ambiguous.",
        "Remove duplicate entries from the gate's fork_to list while preserving the intended unique branch order.",
    ),
    (
        r"row_union_on_success_must_be_connection",
        "A row_union release target names a sink, but the barrier may only release into downstream processing.",
        "Set row_union.on_success to a connection consumed by a downstream node, then route that node to the sink.",
    ),
    (
        r"row_union_on_success_dangling",
        "No downstream node consumes the row_union release connection.",
        "Add a downstream processing node whose input equals row_union.on_success.",
    ),
    (
        r"aggregation_missing_plugin|Aggregation '(.+)' is missing required field 'plugin'",
        "An aggregation node needs a plugin to define its aggregation behaviour.",
        "Name the aggregation's plugin: a batch-aware transform from list_transforms.",
    ),
    (
        r"coalesce_branch_unreachable|branches .* are not reachable",
        "A coalesce branches mapping names an incoming connection that no runtime routing field produces. The usual cause is "
        "the WIRING AROUND the coalesce, not the coalesce itself: a branch transform's on_success routes past the coalesce "
        "(e.g. straight to a sink), so nothing arrives under the connection name the branches value claims. The rejection's "
        "'connectivity' facts, when present, carry 'unreachable_branches' — one record per broken branch, each naming the "
        "branch ('branch'), the connection it consumes that nothing produces ('consumed_connection'), and — only for a "
        "MAPPED branch, whose key differs from its value — when that branch's transform chain ends by publishing to a sink, "
        "the node that did it ('sink_lure', carrying 'node_id' and 'publishes_to_sink'). An identity branch (a list-form "
        "entry, or a key equal to its value) never carries 'sink_lure', so its absence there says nothing about the wiring; "
        "such a branch is unreachable only when its name is not a gate fork_to name, and 'coalesce_branch_alias_unreachable' "
        "fires alongside. Also carried: 'produced_connections', the connections the reachability check accepts, with sink "
        "names, the coalesce's own id and the fork keyword removed because they pass that check but are never a correct "
        "branch value. Membership in 'produced_connections' does NOT make a value correct for a given branch: the right "
        "value is whatever THAT branch's own transform publishes.",
        "Wire each fork branch end-to-end: the gate fork_to name is the branch transform's input; that transform's on_success "
        "must be a unique connection name (NOT a sink); the coalesce branches VALUE for that branch is exactly that connection. "
        "A branch with no transforms uses its fork branch name as the value. If a branches value names a connection nothing "
        "produces, repair that branch's transform — point its on_success at the branches value — rather than merely swapping "
        "the branches value for one of the produced_connections. Where a branch record carries 'sink_lure', that node_id IS "
        "the transform to repair: set its on_success to that record's 'consumed_connection' instead of the sink it currently "
        "publishes to.",
    ),
    (
        r"coalesce_branch_alias_unreachable",
        "A coalesce branches KEY — the branch alias; for list-form branches, the entry itself — is not a fork_to name on any "
        "gate. Arrival at a coalesce is tracked by fork branch name, so a key no gate forks can never be satisfied whatever "
        "its value names. No 'connectivity' facts accompany this code: compare every coalesce branches key against "
        "every gate's fork_to names yourself.",
        "Use the upstream gate's fork_to branch names, spelled exactly, as the coalesce branches keys (or list entries); do "
        "not invent an alias. Add a name to the gate's fork_to only when that fork genuinely lacks the branch. When "
        "'coalesce_branch_unreachable' fires for the same branch, fix the alias first — its record carries no 'sink_lure' "
        "for an identity branch.",
    ),
    (
        r"node_input_not_reachable|input '(.+)' is not reachable",
        "A node's input connection point is not produced by the runtime routing fields.",
        "Resubmit the complete set_pipeline proposal feeding this input from source.on_success, an upstream success "
        "connection or a gate route. A coalesce or aggregation without on_success publishes its id. Explicit coalesce "
        "on_success must name a sink. An unbound fork_to branch may feed a transform or gate input, or terminate at a matching sink. "
        "Update or remove affected edges.",
    ),
    (
        r"Unknown .+ plugin '(.+)'",
        "The specified plugin name is not available in the catalog.",
        "Use list_sources, list_transforms, or list_sinks to see available plugins.",
    ),
    (
        r"Path violation \(S2\).*[Ss]ource",
        "The source file path is outside the allowed directories.",
        "Source paths must be under the blobs/ directory. Upload a file first, then bind it by its blob_id.",
    ),
    (
        r"Path violation \(S2\).*[Ss]ink",
        "The sink output path is outside the allowed directories.",
        "Sink output paths must be under the outputs/ or blobs/ directory.",
    ),
    (
        r"Path violation \(S2\)",
        "A file path is outside the allowed directories.",
        "Source paths must be under the blobs/ directory. Sink output paths must be under the outputs/ or blobs/ directory.",
    ),
    (
        r"Invalid options for source '(.+)':",
        "The source plugin configuration is invalid. A required option may be missing or have an invalid value.",
        _INVALID_OPTIONS_FIX,
    ),
    (
        r"Invalid options for transform '(.+)':",
        "A transform node has invalid configuration. A required option may be missing or have an invalid value.",
        _INVALID_OPTIONS_FIX,
    ),
    (
        r"Invalid options for sink '(.+)':",
        "A sink output has invalid configuration. A required option may be missing (e.g. path for file-based sinks).",
        _INVALID_OPTIONS_FIX,
    ),
    # Contract-family entries are ORDER-SENSITIVE: the extras (locked-input)
    # messages and the sink-edge messages both start with "Schema contract
    # violation:", so the more specific patterns must precede the generic one.
    (
        r"sink_locked_extras|Extra fields rejected by sink input contract",
        "The sink schema is locked (mode: fixed) and the upstream producer emits extra fields the sink does not accept. "
        "The rejection's 'contract' facts, when present, name that edge in YOUR rejected candidate: 'producer' ('source', "
        "'source:<name>', or a node id) is the emitting end, 'consumer' is the sink written as 'output:<sink name>' (the "
        "sink's own name is the part after 'output:'), and 'extra_fields' are the field names the producer emits that the "
        "sink schema does not declare.",
        "Change ONLY that edge: relax the sink schema (mode: flexible), add every name in 'extra_fields' to the sink "
        "schema fields, or insert a field_mapper with select_only: true before the sink to drop them.",
    ),
    (
        r"locked_input_extras|Extra fields rejected by consumer input contract",
        "The consumer node's input schema is locked (mode: fixed) and the upstream producer emits fields it does not "
        "declare. The rejection's 'contract' facts, when present, name the edge in YOUR rejected candidate: 'consumer' is "
        "the locked node's id; 'producer' is 'source', 'source:<name>' (a named source) or a node id; 'extra_fields' are "
        "the field names the producer emits that the consumer schema does not declare.",
        "Change ONLY that edge: relax the consumer schema (mode: flexible), add every name in 'extra_fields' to the "
        "consumer schema's fields, or insert a field_mapper with select_only: true upstream to drop them — except when "
        "'consumer' is itself a field_mapper, where a second field_mapper is redundant: adjust upstream config instead so "
        "the extras are not emitted — the source's options when 'producer' is a source (its name is the part after "
        "'source:'; bare 'source' is the default), the node's options when it is a node id; a row_union producer emits "
        "what its arms emit, so change the emitting arm, not the row_union. Only without contract facts: set schema.mode: "
        "flexible on the rejected component.",
    ),
    # Rule C precedes Rule D: both headlines start "Transform ", and this pass
    # matches in list order (see the order-sensitivity note above). The two rules
    # carry distinct codes since elspeth-920bd88299 — one code served both, so
    # whichever text was written last was wrong for the other rule.
    #
    # Both entries import their prose from ``composer.state``, which is where the
    # rendered messages are built. That import is the ONLY thing keeping the
    # planner's two paths in agreement: the repair turn sees this catalogue and
    # never the message, while a tool call sees the message and never this
    # catalogue, so a second copy here drifts silently and did.
    (
        r"transform_declared_output_not_guaranteed|Transform output guarantee violation:",
        _TRANSFORM_DECLARED_NOT_GUARANTEED_EXPLANATION,
        _TRANSFORM_DECLARED_NOT_GUARANTEED_FIX,
    ),
    (
        r"transform_contract_violation|Transform contract violation:",
        _TRANSFORM_OUTPUT_COLLISION_EXPLANATION,
        _TRANSFORM_OUTPUT_COLLISION_FIX,
    ),
    (
        r"semantic_contract_violation|Semantic contract violation:|Semantic contract:",
        "A consumer requires a field to satisfy a semantic contract (content kind, framing, or value type) that its upstream "
        "producer does not declare or actively conflicts with. The rejection's 'contract' facts, when present, name that "
        "edge: 'producer' ('source', 'source:<name>', or a node id) and 'consumer' (the requiring node's id).",
        "Call get_plugin_assistance for the consumer plugin to see which producers satisfy its semantic requirements, then "
        "change ONLY that edge: swap the producer, or route through a transform that produces the required content kind.",
    ),
    (
        r"contract_config_invalid|Invalid contract config:",
        "A schema or contract declaration failed to parse — malformed fields spec, required_fields/required_input_fields with "
        "the wrong shape (must be a list of strings), or an invalid mode.",
        "Re-emit ONLY the offending component's schema options. Field specs are single-key dicts like {'field_name': 'str'} or "
        "strings like 'field_name: str'; required_input_fields is a list of field-name strings; mode is one of observed, "
        "flexible, fixed.",
    ),
    (
        r"coalesce_schema_mode_mixed|mixed observed/explicit schemas",
        "A union coalesce has both observed and explicit branch schemas. Runtime cannot safely merge those modes because an "
        "observed branch may omit fields promised by an explicit branch.",
        "Keep the intended union row shape and make branch schemas homogeneous. Declare compatible fields on every branch's last node (mode: flexible). All-observed does not resolve an independent shared-field type conflict.",
    ),
    (
        r"coalesce_union_type_incompatible|[Ii]ncompatible types for field",
        "Union merge requires identical types for a shared field, including 'any'. When present, 'coalesce_union_type' "
        "names the 'field' and compares 'branch_a' and 'type_a' with 'branch_b' and 'type_b'.",
        "Resubmit the complete set_pipeline proposal with matching types or distinct field names. Trace each branch "
        "to its producer in your candidate. Change the producing option or data, use a supported declaration matching "
        "the values, or convert before the coalesce. Removing a declaration can leave a computed field in place.",
    ),
    (
        r"sink_contract_violation|Schema contract violation: '.*' -> 'output:[^']+'",
        "The sink lacks upstream guarantees. Check 'contract' when present for 'producer', 'consumer' (output:<name>) and 'missing_fields'.",
        "Resubmit the complete set_pipeline proposal after supplying missing fields or revising sink requirements and writing options. "
        "To make a field optional, remove it from required_fields and guaranteed_fields. Set required=false "
        "or, in shorthand, append '?' only if absent. "
        f"{_SOURCE_GUARANTEES_FIX} "
        "For saved pipelines, edit sink options, source options or node options and preview the pipeline, "
        "or have the user acknowledge an eligible source_data_contract review.",
    ),
    (
        r"schema_contract_violation|Schema contract violation:",
        "A node lacks upstream guarantees. Check 'contract' when present for 'producer', 'consumer' and 'missing_fields'.",
        "Resubmit the complete set_pipeline proposal after supplying missing inputs or correcting requirements. "
        "If batch_replicate creates copy_index, do not add it to the source. Remove it from the input schema and dependent "
        "lists including audit_fields. Keep a real input field in fixed or flexible mode. "
        f"{_SOURCE_GUARANTEES_FIX} "
        "For saved pipelines, edit source options or node options and preview the pipeline, "
        "or have the user acknowledge an eligible source_data_contract review.",
    ),
    # ── Closed structural node-shape codes ──────────────────────────────────
    # The planner repair feedback strips validation messages; these codes are
    # the only signal it carries, so each must be explainable here.
    (
        r"unknown[ _]node_type",
        f"The node_type is not one of the composer's node kinds: {', '.join(sorted(COMPOSER_NODE_TYPES))}. There is no 'fork' node_type.",
        "Keep your current pipeline shape and change ONLY the invalid node: forking is expressed with a GATE node — "
        "node_type='gate', condition='True', routes={'true': 'fork', 'false': 'fork'}, "
        "fork_to=['branch_a', 'branch_b'], on_error='discard'; each branch node reads one branch name as its input. "
        "Use COALESCE (branches + policy + merge) for N-to-one field merging: a downstream node consumes the coalesce id. "
        "Use row_union for require_all N-to-N reconvergence that releases every original branch row: branches maps fork aliases "
        "to arriving connections, input repeats the first branch value, and on_success names downstream processing.",
    ),
    (
        r"coalesce_on_success_must_be_sink|coalesce_on_success_unknown_sink|Coalesce on_success must point to a sink|Coalesce '(.+)' on_success references unknown sink",
        "A coalesce on_success may name only a sink. Otherwise match its ID to a downstream input or branches value. "
        "For coalesce_on_success_unknown_sink the rejection's 'connectivity' facts, when present, carry the offending value ('dangling_on_success') and the candidate's sink names ('declared_sinks').",
        "Either set the coalesce on_success to a sink name from outputs[] exactly (see declared_sinks), or leave on_success null and use the coalesce ID as a downstream input or branches value.",
    ),
    (
        r"coalesce_missing_branches|Coalesce '(.+)' is missing required field 'branches'",
        "A coalesce node must name the branch connections it rejoins.",
        "Set branches to a mapping of fork branch name -> the connection ARRIVING at the coalesce: the branch's last transform "
        "on_success (e.g. branches={'branch_a': 'a_done', 'branch_b': 'b_done'}), or the fork branch name itself only when that "
        "branch has no transforms. Add policy='require_all' and merge='union'.",
    ),
    (
        r"transform_missing_on_success|Transform '(.+)' is missing required field 'on_success'",
        "Every transform must route its successful rows somewhere.",
        "Set the transform's on_success to the next connection or sink name; preserve its separately chosen on_error policy. "
        "A transform on a fork branch that rejoins at a coalesce must publish the connection named by that "
        "coalesce's branches value for its branch — not a sink.",
    ),
    (
        r"transform_missing_on_error|Transform '(.+)' is missing required field 'on_error'",
        "Every transform must declare where failed rows go.",
        "Set the transform's on_error explicitly. 'discard' costs the failed row's CONTENT, not the record of it — the "
        "audit trail keeps the drop's terminal outcome, but nothing reaches a sink to inspect later. Route to a declared "
        "quarantine sink name instead when failed rows must stay inspectable.",
    ),
    (
        r"gate_missing_condition|Gate '(.+)' is missing required field 'condition'",
        "A gate condition must return a boolean or a text route label.",
        "Set condition to a row expression (call get_expression_grammar for syntax); a pure fan-out gate uses condition='True'.",
    ),
    (
        r"gate_missing_routes|Gate '(.+)' is missing required field 'routes'",
        "A gate node needs a routes mapping for its condition outcomes.",
        "Map 'true' and 'false' or each text label to a connection, sink or 'discard'. For fan-out, target 'fork' and set fork_to=[...].",
    ),
    (
        r"fork_branch_no_destination|fork branch '(.+)' with no destination",
        "Every gate fork_to branch name must match one downstream transform/gate input, an exact sink name, or a KEY in a "
        "coalesce/row_union branches mapping. Pure fan-out to independent outputs does not require coalesce.",
        "For independent branches, set each downstream transform/gate input to its gate fork_to name exactly, or use an "
        "exact sink name. Rename a branch and its consumer input together if needed. Use a barrier only when reconvergence "
        "is intended: key coalesce/row_union branches by the gate's fork branch names, with each value naming the connection "
        "arriving after that branch's transforms (their on_success), or the fork name when there are no transforms. Choose "
        "coalesce to merge branch fields into one row, or row_union to release every original branch row; row_union input "
        "repeats the first branches value and on_success names downstream processing.",
    ),
    (
        r"coalesce_policy_invalid|coalesce_merge_invalid|coalesce_policy_quorum_unsupported|coalesce_merge_select_unsupported|coalesce_best_effort_requires_timeout",
        "Coalesce policy and merge use the engine's closed vocabularies, narrowed to what the composer can make runnable.",
        f"Set policy to one of: {_COALESCE_POLICIES} — and merge to one of: {', '.join(COMPOSER_COALESCE_MERGES)}. The engine's quorum (needs quorum_count) and select (needs select_branch) cannot be authored here. For an A/B rejoin that combines branch fields into one row: policy='require_all', merge='union'.",
    ),
    (
        r"pipeline_decision_unregistered",
        "A pipeline_decision interpretation review may only use one of the registered decision kinds — novel decision terms can never be reviewed or resolved.",
        "Remove the unregistered pipeline_decision entry from the node's interpretation_requirements and record the rationale in metadata.description. "
        f"Registered kinds: {', '.join(sorted(REGISTERED_PIPELINE_DECISION_USER_TERMS))}.",
    ),
    (
        r"interpretation_requirements_invalid",
        "A node's interpretation_requirements entry is malformed. interpretation_requirements is a list of review entry objects, each carrying string fields kind, user_term, and draft; the server-owned id and status fields are filled automatically.",
        "Correct the malformed entry and send it again: each entry is an object {kind, user_term, draft} with non-empty string values and optional display_title "
        f"(a human-readable name of 1-{DISPLAY_TITLE_MAX_LENGTH} characters)"
        ' — e.g. {"kind": "pipeline_decision", "user_term": "prompt_injection_shield_recommendation", "draft": "<recommendation text>"} — and never author id, status, or resolved review metadata. Leave out only the server-owned reviews of an LLM prompt template and model choice; the server adds them when applicable. '
        "Leaving out a gate, web request identity or prompt shield decision does not settle it: it stays open until the user decides on its card.",
    ),
    (
        r"plugin_options_invalid",
        "A component option failed its plugin schema. Read the validator's message in 'detail' or the validation error's 'message' field to identify the option and requirement.",
        "Preserve the user's explicit names, values, types and interface requirements when applying the validator's repair. "
        "A schema-valid spelling does not authorize changing those requirements. If the plugin cannot express them, report "
        "the concrete capability gap and supported alternatives instead of silently changing the request. "
        "If 'detail' or validation.errors[].message requires a deployment value, use the value the user supplied for this deployment or ask for it. "
        "If neither field identifies the option, call get_plugin_schema(<plugin_type>, <plugin_name>) "
        "for exact option shapes and allowed values, fix only the offending options, and re-emit. Common traps: an llm node "
        "must declare the row fields its template reads; [] is for intentional whole-row or computed-key reads and a "
        "field-scoped shield cannot credit it. Observed source schemas report lexical types; created fields use output "
        "declarations or derived types. Declarations use carried field names; template filters and tests must exist; "
        "the llm profile must be one of the enum aliases from get_plugin_schema.",
    ),
    (
        r"transform_on_success_dangling|aggregation_on_success_dangling|source_on_success_dangling|is neither a sink nor a known connection",
        "Match on_success to a sink name, downstream input or branches value. "
        "The rejection's 'connectivity' facts, when present, name the exact mismatch in YOUR rejected candidate: "
        "'dangling_on_success' is the value that matched nothing; 'declared_sinks' and 'consumable_connections' are the only valid destinations.",
        "Re-emit with on_success set to one of the connectivity facts' declared_sinks or consumable_connections, copied exactly — "
        "for a straight source-to-sink pipeline the source's on_success must equal the outputs[].sink_name byte-for-byte. "
        "Change nothing else. Only without connectivity facts: call get_pipeline_state to list the CURRENT saved state's sink names "
        "and node input connections (note it shows the saved state, not a rejected candidate).",
    ),
    (
        r"gate_on_error_unknown_sink",
        "A gate's on_error takes 'discard' or a sink. Only the step closing the row's group may also be named. "
        "The group counts that row as lost. The rejection's "
        "'connectivity' facts carry the offending value as 'dangling_on_error' and the candidate's sink names as "
        "'declared_sinks'.",
        "Set the gate's on_error='discard', or copy one of the connectivity facts' declared_sinks "
        "exactly. For a group loss, correct the name of the step that closes the group. "
        "Preserve the user's retention choices and required-control coverage. Gate evaluation-error routing "
        "is configured on the gate node; do not add an on_error edge.",
    ),
    (
        r"transform_on_error_unknown_sink|references unknown sink",
        "Use 'discard' or a sink for on_error. In a group a transform or gate can name the step that closes it "
        "to count the row as lost. Aggregations cannot. Required-control coverage still applies. "
        "The rejection's 'connectivity' facts, when present, "
        "carry the offending value as 'dangling_on_error' and the candidate's sink names as 'declared_sinks'.",
        "Set on_error='discard', or point it at one of the connectivity facts' declared_sinks (outputs[].sink_name) exactly. "
        "For a transform or gate in a group, check the name of the step that closes it if the row should count as lost. "
        "Preserve the user's retention choices and required-control coverage.",
    ),
    (
        r"gate_route_labels_mismatch|route labels don't match",
        'A boolean gate condition routes on exactly the labels "true" and "false" — both must be present even when they share a destination. A number can never match a route label.',
        "If the condition returns a number, compare it with the intended value (for example len(row['items']) > 3) or return a "
        "string label. For a boolean condition, "
        'use routes={"true": <destination>, "false": <destination>}. For a pure fan-out gate: condition=\'True\', routes={"true": "fork", "false": "fork"}, fork_to=[<branch connections>], on_error=\'discard\'. Only string-returning conditions may use custom route labels.',
    ),
    (
        r"gate_condition_ignores_stated_threshold",
        "Historical planner heuristic: request prose appeared to state a routing comparison while every authored gate "
        "had a constant condition. That one-nudge check is retired; this stored code does not establish the request's "
        "meaning or prove that the graph is wrong.",
        "Compare the actual request with the authored condition and route destinations. If conditional routing was "
        "intended, ask the planner to author that rule; if fan-out was intended, retain it. A constant fan-out sends "
        "every row to every branch. This historical diagnostic no longer triggers an automatic second authoring attempt.",
    ),
    (
        r"review_reconciliation_failed|Authoritative interpretation-review reconciliation failed",
        "The submitted interpretation-review payload could not be reconciled. This can be an unknown reference "
        "or duplicate review identity in a NEW candidate, or incoherent evidence for an existing resolved review; "
        "the code alone does not establish prior approval. Read the rejection message or structured review_reference facts for the specific invariant. "
        "An unknown prompt reference must match a requirement ID in that same candidate, not a review in the saved graph.",
        "For an unknown reference, repair the rejected candidate using the exact valid requirement IDs named in the "
        "message or review_reference.valid_requirement_ids. If that list is empty, add the intended authorable requirement shell first. "
        "Node requirement IDs are user_term.strip() + ':' + node_id: preserve internal spaces, case and punctuation. "
        "Keep the intended new node and its requirement shells, then re-emit the corrected candidate. "
        "Only if the message identifies existing resolved-review evidence, call get_pipeline_state with "
        'component="set_pipeline_arguments" and preserve that authoritative material while applying the intended change. '
        "Never author server-owned fields inside interpretation_requirements (id, status, event_id, accepted_value, "
        "resolved_prompt_template_hash); each shell carries only {kind, user_term, draft} plus optional display_title.",
    ),
    (
        r"vague_term_query_override|Pending vague_term review is bypassed by a query template",
        "A query on the node has its own template, so the node-level reviewed slot would not reach it.",
        VAGUE_TERM_QUERY_OVERRIDE_REPAIR,
    ),
    (
        r"vague_term_unwired|Pending vague_term review is not wired for resolution",
        "The pipeline stages a pending vague_term interpretation requirement that nothing can resolve: no "
        "prompt_template_parts interpretation_ref references the requirement's id. A legacy "
        "{{interpretation:...}} placeholder does NOT count once a requirement row is staged — the staged row "
        "disables the legacy fallback, so the mixed form is unresolvable by construction. Committed, it would "
        "produce a review the operator can approve but never resolve, and the execution gate would block Run "
        "on it forever with no card offered.",
        "Wire the requirement into the node's prompt: author prompt_template_parts as an ordered list of parts "
        'where exactly one entry is {"kind": "interpretation_ref", "requirement_id": "<the requirement id named '
        'in the rejection>"} and the surrounding text lives in {"kind": "text", "text": ...} parts. '
        "Or drop the interpretation_requirements row and write the term as plain prose, with no "
        "{{interpretation:<user_term>}} placeholder. Do not restage the review; the repair is wiring.",
    ),
    (
        r"interpretation_review_draft_malformed|cleanup review draft is malformed",
        "Historical cleanup-draft diagnostic: an earlier implementation rejected review drafts that did not contain specific phrases. "
        "That prose predicate is retired; this stored code does not establish a defect in the current review or mapping.",
        "Keep the registered pipeline_decision user_term and describe the intended cleanup in the draft. "
        "Check the actual field_mapper mapping against the declared web_scrape raw fields. Preserve review provenance "
        "and artifact binding when repairing a candidate.",
    ),
    (
        r"interpretation_review_contract_unsatisfied|drops web-scrape raw field",
        "A cleanup node that drops web-scrape raw fields (field_mapper with select_only=true) must stage an interpretation review recording that decision before the pipeline is accepted. "
        "The structured pipeline_decision kind and registered user_term identify the review; the actual mapping and declared producer fields determine its effects.",
        "On the cleanup field_mapper node, add options.interpretation_requirements — a SIBLING of mapping, never inside it. "
        f"Use kind 'pipeline_decision' and user_term {RAW_HTML_CLEANUP_USER_TERM!r} exactly. "
        "Write the draft in your own words to describe the fields being dropped. Example review row: "
        f'{{"kind": "pipeline_decision", "user_term": "{RAW_HTML_CLEANUP_USER_TERM}", "draft": "{RAW_HTML_CLEANUP_REVIEW_DRAFT}"}}. '
        "Then re-emit the FULL set_pipeline call with that requirement in place; rejected set_pipeline calls do not persist partial nodes.",
    ),
    (
        r"file_sink_write_policy_invalid|must set collision_policy explicitly|must set mode explicitly",
        "File sinks require an explicit write policy: options.mode and options.collision_policy must both be present and consistent.",
        f"Set options.mode='write' with collision_policy {_WRITE_POLICIES}, or options.mode='append' with collision_policy "
        f"{_APPEND_POLICIES}, on every file-based outputs[] entry. A document sink or a JSON array file cannot append; for JSON use format='jsonl'.",
    ),
    (
        r"no_source_configured|No source configured",
        "The pipeline has no source; every pipeline reads rows from one source or from a map of named sources. "
        "set_pipeline is a full replacement, so source: null never means 'keep the existing source'.",
        "Include a source block in the set_pipeline call — plugin, on_success connection, and options with a schema. "
        "On rebuild keep each input's binding. Copy its ID from get_pipeline_state or list_blobs into "
        "source.blob_id or sources.<name>.blob_id. Only source accepts inline_blob.",
    ),
    (
        r"no_sinks_configured|No sinks configured",
        "The pipeline has no outputs; rows must land in at least one sink.",
        "Include at least one outputs[] entry — sink_name, plugin, and options (file-based sinks need a path under outputs/).",
    ),
    (
        r"source_name_invalid",
        "A named source uses an invalid name.",
        f"Choose a lowercase source name of 1-{_MAX_NODE_NAME_LENGTH} characters that starts with a letter and uses only letters, "
        f"digits, underscores and hyphens. Do not use a reserved name ({_RESERVED_NAMES}). Rename the source key and update "
        "every edge that names the source.",
    ),
    (
        r"reserved_node_id|Reserved node id|reserved source producer namespace",
        "The id 'source' and the 'source:<name>' namespace are reserved for pipeline sources; no node or queue may use them.",
        "Rename the node to a descriptive id (e.g. 'clean_rows') and update every routing field that referenced the old id.",
    ),
    (
        r"duplicate_node_id|Duplicate node ID",
        "Two nodes share the same id; node ids must be unique.",
        _DUPLICATE_NODE_FIX,
    ),
    (
        r"duplicate_output_name|Duplicate output name",
        "Two outputs share the same sink name; sink names must be unique.",
        _DUPLICATE_OUTPUT_FIX,
    ),
    (
        r"duplicate_edge_id|Duplicate edge ID",
        "Two edges share the same id.",
        _DUPLICATE_EDGE_FIX,
    ),
    (
        r"edge_unknown_node|references unknown node",
        "An endpoint is missing or invalid for the edge's direction.",
        "Resubmit the complete set_pipeline proposal with the edge corrected or dropped. Use existing endpoints, "
        "sources only as origins (from_node) and sinks only as destinations (to_node). For a saved pipeline, "
        "correct the edge's from_node or to_node, or remove the edge by id. Check mirrored sink routes.",
    ),
    (
        r"duplicate_connection_producer|Duplicate producer for connection",
        "Different components publish rows to the same connection name. Only a queue may have more than one producer.",
        "Rename one producer's on_success (or route/fork_to target) to a distinct connection name and point the intended "
        "consumer's input at it. To join a fork's branches, use a coalesce or row_union. To send independent producers to one "
        "reader, keep the shared name and add a queue whose id and input are both that name.",
    ),
    (
        r"duplicate_connection_consumer|Duplicate consumer for connection",
        "Multiple inputs or mapped branches claim the same connection, even if both belong to one barrier.",
        "Resubmit the complete set_pipeline proposal with distinct connections per input or mapped branch. "
        "For copies use a fork_to gate outside all bound regions, before the barrier's originating fork when one exists. "
        "Use a transform or gate "
        "per arm. Repeat bypassed processing needed for readers' required fields. Keep mappings on their own arms and "
        "row_union input equal to its first branch connection.",
    ),
    (
        r"connection_sink_name_overlap|Connection names overlap with sink names|collides with a sink of the same name",
        "A connection and a sink share a name, making routing ambiguous.",
        "Resubmit the complete set_pipeline proposal with an unused connection name. Update matching on_success, routes or implicit ids. "
        "For ordinary connections, rename the producer's on_success or routes destination and every consumer's corresponding input "
        "to the same unused name, distinct from all outputs[].sink_name values. "
        "Rename a queue's id and own input together. For branches update fork_to and the barrier branch key or list entry. "
        f"{_CONSUMER_REWIRE}",
    ),
    (
        r"gate_condition_invalid",
        "A gate's condition expression failed to parse or uses disallowed syntax.",
        "Set condition to a valid row expression (call get_expression_grammar for the syntax); a pure fan-out gate uses condition='True'.",
    ),
    (
        r"aggregation_missing_on_error|Aggregation '(.+)' is missing required field 'on_error'",
        "Every aggregation must declare where failed rows go.",
        "Set the aggregation's on_error explicitly. 'discard' costs the failed batch's rows' CONTENT, not the record of "
        "them — the audit trail keeps each row's terminal outcome and failure reason, but nothing reaches a sink to "
        "inspect later. Route to a declared quarantine sink name instead when failed rows must stay inspectable.",
    ),
    (
        r"aggregation_output_mode_invalid",
        "An aggregation's output_mode is not one of the allowed values.",
        "Set output_mode to 'transform' (the default). Use 'passthrough' only for a batch plugin whose catalogue aggregation_output_modes includes it, meaning one flushed row per buffered row.",
    ),
    (
        r"batch_transform_misplaced",
        "The plugin cannot use this node type, trigger or output mode. A collector has no aggregation flush window.",
        "Check list_transforms and get_plugin_schema. Resubmit the complete set_pipeline proposal using row-level transforms. "
        "Keep collector scope and wiring. Use a batch-aware collector needing no flush window and omit trigger, output_mode and on_error. "
        "To retain the refused plugin, wire it downstream outside all bound regions as node_type='aggregation' with explicit on_error. "
        "Use output_mode='transform' unless aggregation_output_modes lists passthrough (one row per buffered row). "
        f"{_AGGREGATION_TRIGGER_FIX}",
    ),
    (
        r"batch_required_fields_invalid",
        "A batch-aware plugin cannot enforce the row-mode required_input_fields option; batch input requirements use its schema contract.",
        "Remove required_input_fields from the rejected node's options. Declare batch input requirements with "
        "schema.required_fields using the plugin's documented schema shape; call get_plugin_schema for the "
        "transform plugin to inspect that contract, then re-emit the corrected node.",
    ),
    (
        r"batch_value_field_not_numeric",
        f"batch_distribution_profile.value_field must reference a numeric ({'/'.join(BATCH_VALUE_FIELD_TYPES)}) field, but the upstream schema declares a non-numeric type.",
        "Point value_field at a numeric field, or use batch_top_k for categorical distributions.",
    ),
    (
        r"queue_config_invalid",
        "A queue node's shape is invalid — a queue's id must equal its input, with no plugin, routing, or options beyond a description.",
        "Re-emit the queue with id == input and only a description in options, and point each producer's on_success at the "
        "queue id. Or remove the queue node and give its consumer the producer's connection as input.",
    ),
    (
        r"structural_node_plugin_forbidden",
        "A gate or coalesce node carries a plugin; those are built-in node_types that take no plugin.",
        "Re-emit the node with plugin=null. If you meant a plugin-driven step, use node_type='transform' or 'aggregation' with that plugin instead.",
    ),
    (
        r"queue_no_consumer",
        "A queue has no downstream consumer; exactly one node input or mapped branch must read it.",
        "Give one downstream node input='<queue id>', or remove the queue.",
    ),
    (
        r"queue_name_collision|collides with a source of the same name",
        "A queue's id collides with a source name; source and queue names must be globally unique.",
        "Resubmit the complete set_pipeline proposal with an unused queue name distinct from source and sink names. Set the queue's "
        "id and its own input to that name and retarget every producer feeding the queue. "
        f"{_CONSUMER_REWIRE}",
    ),
    (
        r"aggregation_trigger_invalid|trigger is invalid",
        "An aggregation's trigger failed to parse.",
        "Resubmit the complete set_pipeline proposal. If the plugin works only after complete source exhaustion, leave the "
        "trigger out. Otherwise keep only the trigger keys that the user asked for and a count that the plugin's row cap needs, "
        "and correct them. "
        f"trigger.timeout_seconds is a positive number. trigger.condition is a {_TRIGGER_CONDITION_DESCRIPTION} "
        "For any other plugin leave the trigger out only if the user did not ask for an early flush and no row cap needs one. "
        f"{_AGGREGATION_TRIGGER_FIX}",
    ),
    (
        r"web_scrape_http_identity_invalid",
        "web_scrape.http identity fields (abuse_contact, scraping_reason) carry a placeholder or undeliverable value; these ship "
        "as HTTP headers to the scraped host and must be real operator-supplied identity.",
        "Ask the operator for the deployment's abuse contact email and scraping reason, or leave the http block for the operator "
        "to fill — never invent an email or domain.",
    ),
    (
        r"prompt_template_unbound_variables|prompt render context does not define",
        "A prompt_template interpolates bare variable names the render context does not define — templates see row data only "
        "as 'row.<field>' and lookup data as 'lookup.<key>', so rendering raises 'Undefined variable' at runtime and none of "
        "the row's data reaches the model.",
        "Rewrite each bare name as '{{ row.<name> }}' (e.g. '{{ text }}' becomes '{{ row.text }}'), or '{{ lookup.<key> }}' for "
        "lookup data, or remove the reference. In a single-prompt template, <name> is a field the upstream schema provides and "
        "required_input_fields declares. In a query's template, <name> is a key of that query's input_fields; read any other "
        "declared column as '{{ row.source_row.<column> }}'.",
    ),
    (
        r"query_template_unbound_row_fields|input_fields binds only",
        "A multi-query LLM template references 'row.<variable>' names the query never binds — each query renders with 'row' "
        "holding exactly its input_fields variables plus 'source_row', so an unbound reference raises 'Undefined variable' "
        "at runtime and that query fails for every row.",
        "Bind each missing name in that query's input_fields (template variable → row column), rename the reference to a "
        "variable the query already binds, or use '{{ row.source_row.<column> }}' for a source column also declared in the node's required_input_fields.",
    ),
    # Ordered AFTER the two unbound-name entries deliberately: this code's
    # headline is "reads ... under 'row'", which neither of their patterns
    # matches, and matching runs in LIST ORDER against raw text. Serves the
    # state.py constants rather than a copy — the tool-call surface returns
    # the message and never this catalogue, the planner's repair turn gets
    # this catalogue and never the message, so a second copy drifts silently
    # (elspeth-920bd88299).
    (
        r"prompt_template_undeclared_row_fields|required_input_fields does not declare",
        _PROMPT_TEMPLATE_UNDECLARED_ROW_FIELDS_EXPLANATION,
        _PROMPT_TEMPLATE_UNDECLARED_ROW_FIELDS_FIX,
    ),
    # Plugin-unavailability family. Exact-code patterns only (``re.escape``, no
    # alternation): these codes are short and generic, and a loose pattern here
    # would shadow an unrelated entry above. They sit LAST so every message-shaped
    # pattern above still wins on a full validation message.
    *(
        (
            re.escape(reason.value),
            f"The pipeline names a plugin that cannot be used in this deployment: {_PLUGIN_UNAVAILABLE_EXPLANATIONS[reason]}.",
            _PLUGIN_UNAVAILABLE_FIXES[reason],
        )
        for reason in _LEGACY_PLUGIN_UNAVAILABLE_REASONS
    ),
)


# The closed validation codes the planner's redacted repair feedback can carry
# (see ``pipeline_planner._allowlisted_candidate_feedback``). Every entry MUST
# resolve through :func:`explain_validation_code` — the explain tool's fallback
# advertises this list and its fuzzy route scans for these substrings, so a
# dead entry would route the model to a code that then explains nothing
# (test_closed_code_catalogue_is_fully_explainable pins the invariant).
_LEGACY_VALIDATION_ERROR_CODES: Final[tuple[str, ...]] = (
    "unknown_node_type",
    "coalesce_on_success_must_be_sink",
    "coalesce_missing_branches",
    "coalesce_config_invalid",
    "coalesce_policy_invalid",
    "coalesce_merge_invalid",
    # Branch ALIASES must be gate fork_to names — the coalesce twin of
    # row_union_branch_alias_unreachable, and the code that co-fires whenever
    # an identity branch is coalesce_branch_unreachable.
    "coalesce_branch_alias_unreachable",
    "row_union_config_invalid",
    "row_union_name_invalid",
    "row_union_branches_invalid",
    "row_union_branch_invalid",
    "row_union_input_mismatch",
    "row_union_on_success_invalid",
    "row_union_timeout_invalid",
    "row_union_branch_alias_unreachable",
    "row_union_branch_unreachable",
    "row_union_branch_not_downstream",
    "row_union_branch_aggregation_invalid",
    "row_union_nested_fork_invalid",
    "row_union_downstream_group_invalid",
    "row_union_schema_incompatible",
    "row_union_on_success_must_be_connection",
    "row_union_on_success_dangling",
    # Cross-node barrier topology: mirrors the engine's "each fork branch can
    # only join at one barrier" rule for coalesce/coalesce, coalesce/row_union
    # and row_union/row_union claims.
    "fork_branch_multiple_barriers",
    # Whole-roster fork closure (spec §7 rule 2 / ruling 23): a fork is fully
    # bound (every branch reaches its one closer, rosters equal) or fully
    # unbound (pure fan-out) — never a mix, and never split across closers.
    "fork_mixed_closure_invalid",
    "fork_multiple_closers_invalid",
    "fork_roster_mismatch",
    # Bound-region SESE walk (spec §7 rule 4): the sink-inside-region limb
    # only — the backward walk and no-path limb are Stage-1 abstentions.
    "bound_region_sink_inside",
    # Spec §7 rule 6 (ruling 25): aggregators banned inside coalesce-bound
    # branches — the row_union twin (row_union_branch_aggregation_invalid,
    # above) stays for its narrower transform-mode-only shape.
    "bound_region_aggregation_invalid",
    "gate_duplicate_fork_branch",
    "transform_missing_on_success",
    "transform_missing_on_error",
    "transform_on_success_dangling",
    "transform_on_error_unknown_sink",
    "gate_on_error_unknown_sink",
    "aggregation_on_success_dangling",
    "source_on_success_dangling",
    "gate_missing_condition",
    "gate_missing_routes",
    "gate_route_labels_mismatch",
    "fork_branch_no_destination",
    "pipeline_decision_unregistered",
    "interpretation_requirements_invalid",
    "plugin_options_invalid",
    # ── Schema-contract family (2026-07-22 codeless-rejection closure) ──────
    # Edge-level members carry SchemaContractDetail facts; coalesce mode
    # conflicts carry the coalesce id and branch groups in the validation row.
    "schema_contract_violation",
    "sink_contract_violation",
    "locked_input_extras",
    "sink_locked_extras",
    "transform_contract_violation",
    "transform_declared_output_not_guaranteed",
    "semantic_contract_violation",
    "contract_config_invalid",
    "coalesce_schema_mode_mixed",
    "coalesce_union_type_incompatible",
    # ── Structural rejections (same closure sweep) ──────────────────────────
    "no_source_configured",
    "no_sinks_configured",
    "source_name_invalid",
    "reserved_node_id",
    "duplicate_node_id",
    "duplicate_output_name",
    "duplicate_edge_id",
    "edge_unknown_node",
    "duplicate_connection_producer",
    "duplicate_connection_consumer",
    "connection_sink_name_overlap",
    "gate_condition_invalid",
    "aggregation_missing_plugin",
    "aggregation_missing_on_error",
    "aggregation_output_mode_invalid",
    "batch_transform_misplaced",
    "batch_required_fields_invalid",
    "batch_value_field_not_numeric",
    "queue_config_invalid",
    # ── Collector node kind (barrier-scopes spec §3, Task 12) ──────────────
    # Intrinsic collector/scope-binding shape plus the cross-collector scope
    # checks and the decidable half of §7 rule 8 (escalate with provably no
    # enclosing bound group — full membership stays with Stage 2).
    "collector_missing_scope",
    "collector_scope_policy_invalid",
    "scope_opener_unknown",
    "scope_opener_not_multi_row",
    "collector_has_trigger_invalid",
    "collector_has_on_error_invalid",
    "collector_missing_plugin",
    "collector_plugin_not_batch_aware",
    "collector_config_invalid",
    "collector_on_success_dangling",
    "scope_name_duplicate",
    "scope_opener_duplicate",
    "scope_name_invalid",
    "node_scope_fields_unsupported",
    "structural_node_plugin_forbidden",
    "queue_no_consumer",
    "queue_name_collision",
    "coalesce_branch_unreachable",
    "node_input_not_reachable",
    "coalesce_on_success_unknown_sink",
    "aggregation_trigger_invalid",
    "web_scrape_http_identity_invalid",
    # ── Prompt-context binding guard (R2-F17 compounding; elspeth-bea314a89b) ─
    # A prompt_template interpolating names outside {row, lookup} crashes at
    # render under StrictUndefined and sends no row data to the model.
    "prompt_template_unbound_variables",
    # ── Multi-query row-binding guard (elspeth-bea314a89b follow-up) ───────
    # A multi-query template referencing row.<name> outside that query's
    # input_fields + {source_row} fails that query at render for every row.
    "query_template_unbound_row_fields",
    # ── Single-prompt declaration guard (elspeth-a9ba80cb0b) ──────────────
    # A single-prompt template reading row.<field> outside a declared,
    # non-empty required_input_fields: the reference escapes the node's
    # input contract, so nothing obliges a producer to supply the field.
    "prompt_template_undeclared_row_fields",
    # ── Pre-application semantic rejections (tutorial op 1152d7e3 closure) ──
    # Previously codeless _failure_result sites: the planner saw only the
    # 'validation_error' placeholder while the actionable message was redacted.
    "interpretation_review_contract_unsatisfied",
    "interpretation_review_draft_malformed",
    # ── Unwired vague_term guard (session 4c42a794, 2026-09-01) ────────────
    # set_pipeline committed a pending vague_term with no resolvable prompt
    # wiring; the review was approvable but never resolvable and the execution
    # gate blocked Run forever. The staging tool's guard now also runs at the
    # node-authoring doors, and its rejection carries this code.
    "vague_term_unwired",
    "vague_term_query_override",
    # ── Authoritative review reconciliation (session f33fa7c3, 2026-09-01) ─
    # Ten invariants inside reconcile_authoritative_reviews shared one opaque
    # message and no code, so explain_validation_error fell through to its
    # no-match branch and the planner blind-repeated an identical payload.
    "review_reconciliation_failed",
    "file_sink_write_policy_invalid",
    # ── Nodeless-revision guard (same closure; proposal 3cb6532e) ──────────
    # A revision candidate netting zero transform nodes drew one coded nudge
    # instead of silently shipping a passthrough with aspirational metadata.
    # ── Historical stated-threshold heuristic (R2-F17, retired) ──────────
    # Retain the stored code and legacy match order. The prose-derived
    # planner rejection is retired; constant fan-out remains structurally legal.
    "gate_condition_ignores_stated_threshold",
    # ── Plugin-unavailability family (same sweep) ──────────────────────────
    # Historical expansion only. New policy members get direct records from
    # their owner's explanation and fix mappings, never new legacy regexes.
    *(reason.value for reason in _LEGACY_PLUGIN_UNAVAILABLE_REASONS),
)


@dataclass(frozen=True, slots=True)
class DirectValidationGuidance:
    """Owned machine-code guidance, independent of legacy prose matching."""

    code: str
    explanation: str
    suggested_fix: str


def _direct_plugin_policy_guidance() -> tuple[DirectValidationGuidance, ...]:
    """New policy reasons require their owner's explanation and repair text."""
    return tuple(
        DirectValidationGuidance(
            reason.value,
            f"The pipeline names a plugin that cannot be used in this deployment: {_PLUGIN_UNAVAILABLE_EXPLANATIONS[reason]}.",
            _PLUGIN_UNAVAILABLE_FIXES[reason],
        )
        for reason in PluginUnavailableReason
        if reason not in _LEGACY_PLUGIN_UNAVAILABLE_REASONS
    )


_DIRECT_VALIDATION_GUIDANCE: Final = (
    DirectValidationGuidance(
        "checkpoint_ineligible",
        "The complete graph cannot be saved for editing: a source, node and output share a name, an edge id is blank, a "
        "queue's id is not its own input, or a value is not plain JSON. Nothing was saved.",
        "Resubmit the complete set_pipeline proposal. Give every source, node and output a name no other component uses, and "
        "update each route, input and edge that used the old name. Give every edge a non-blank id. Re-emit a queue with "
        "id == input. Use only JSON values in options.",
    ),
    DirectValidationGuidance(
        "node_id_collides_with_source_or_sink",
        "The named node has the same name as an output or a source. Sources, nodes and outputs share one set of names.",
        "Give the node an unused id. Update each input, branches value, edge and scope_opener that used the old id for the node. "
        "A queue's own input and the routes that feed it change with its id. Leave the routes and edges that meant the source "
        "or output as they are.",
    ),
    DirectValidationGuidance(
        "coalesce_branches_invalid",
        "A coalesce needs at least two different branches, and each branch name and connection must be a string.",
        "Set branches to every branch of the gate that forks these rows, each name once. If the rows are not forked, remove "
        "the coalesce and route the previous step's on_success to where the coalesce sent them.",
    ),
    DirectValidationGuidance(
        "node_id_invalid",
        "A node id breaks the name rules, or is a reserved name.",
        f"Choose an id of 1-{_MAX_NODE_NAME_LENGTH} characters that starts with a letter and uses only letters, digits, "
        "underscores and hyphens; a queue's id is lowercase. Do not use 'source', a 'source:' prefix or a reserved name "
        f"({_RESERVED_NAMES}). Update every route, input, edge and scope_opener that used the old id.",
    ),
    DirectValidationGuidance(
        "output_name_invalid",
        "An output's sink_name breaks the name rules, or is a reserved name.",
        f"Choose a lowercase sink_name of 1-{_MAX_NODE_NAME_LENGTH} characters that starts with a letter, a digit or one "
        "underscore and uses only letters, digits, underscores and hyphens. Do not use a reserved name "
        f"({_RESERVED_NAMES}) or 'discard'. Update every route and edge that names the output.",
    ),
    DirectValidationGuidance(
        "connection_label_invalid",
        "A routing label is missing, blank, or invalid for its field.",
        f"Use a name {_CONNECTION_NAME_RULE}; 'fork' is valid only as a route destination. Name the intended connection or sink, "
        "or omit the field where allowed. Never name a connection 'discard'. Rename both ends together. List each branch once.",
    ),
    DirectValidationGuidance(
        "contract_probe_failed",
        "Preview could not construct a pass-through transform to verify which input fields reach its output.",
        "Inspect the named transform and check its plugin options. Run execution validation to verify the downstream field requirements.",
    ),
    DirectValidationGuidance(
        "collector_nested_output_invalid",
        "A nested collector must emit exactly one row per enclosing member.",
        "Configure the collector to emit one summary per group. Move replication after the merge.",
    ),
    DirectValidationGuidance(
        "inline_prompt_too_long",
        "New or changed inline LLM prompt text exceeds 100 words or 1,000 prose characters.",
        "Put the complete text in a UTF-8 text file and bind the file. In set_pipeline, use an inline_blob member at the prompt field.",
    ),
    DirectValidationGuidance(
        "edge_not_found",
        "The requested edge is not present in the saved composition. No removal was applied.",
        "Inspect the current edges and retry the intended exact edge ID. Preserve unrelated nodes, routes and edges; do not remove a different edge to silence this refusal.",
    ),
    DirectValidationGuidance(
        "edge_not_lowerable",
        "The proposed producer kind, edge type and destination kind do not express a supported runtime route.",
        "Inspect the producer, destination and route kind, then choose the supported route that preserves the intended pipeline behavior. Edges between processing nodes are advisory; they do not replace scalar input or output connections. Preserve intentional gate and coalesce policies.",
    ),
    DirectValidationGuidance(
        "edge_route_conflict",
        "Another edge already expresses the same sink-routing slot. The new competing edge was not applied.",
        "Inspect the current routing edges and update the existing intended slot edge instead of adding a competing edge ID. Preserve unrelated edges and the user's route choices; different fork destinations may occupy distinct slots.",
    ),
    DirectValidationGuidance(
        "edge_field_type_incompatible",
        "A consumer's required or optional field type cannot be satisfied by the producer's declared type. An int satisfies float, and an LLM number binds float; other types do not widen automatically.",
        "Match the actual producer type or convert upstream on a field every arriving row carries. A type_coerce input declares the old arriving type; its conversion determines the output type consumed downstream. A declaration alone does not convert a value.",
    ),
    DirectValidationGuidance(
        "queries_patch_omits_existing",
        "A patch_node_options patch sent a queries value without a query the node already has. "
        "A patch replaces queries whole, so that query would have been removed.",
        "To change one query, restate every query the node has in the patch, each complete. "
        "To remove a query, send the whole node with upsert_node.",
    ),
    DirectValidationGuidance(
        "quarantine_unknown_output",
        "The source on_validation_failure names an output that is not declared.",
        "Declare the intended quarantine output and reference its name in on_validation_failure, "
        "or choose 'discard' only if discarding invalid source rows is intended.",
    ),
    DirectValidationGuidance(
        "server_owned_review_protected",
        "A change would have removed, cleared or replaced a review the server staged on a node. Only the user resolves it, on its card.",
        "Re-send the node without interpretation_requirements (the review is kept), keep its node type and plugin, and do not remove the node while the review is pending.",
    ),
    # elspeth-d2e3f29d10: the aggregation error edge is wired, so a ghost
    # aggregation on_error sink is refused by the DAG builder too.
    DirectValidationGuidance(
        "aggregation_on_error_unknown_sink",
        "An aggregation's on_error names where every input row of a FAILED batch goes, and may only be 'discard' or "
        "an existing sink name. The rejection's 'connectivity' facts carry the offending value as 'dangling_on_error' "
        "and the candidate's sink names as 'declared_sinks'.",
        "Set the aggregation's on_error='discard', or copy one of the connectivity facts' declared_sinks exactly. It "
        "cannot name a coalesce, row_union or collector. Aggregations run outside groups.",
    ),
    DirectValidationGuidance(
        "gate_missing_on_error",
        "Every gate must say where a row goes if its condition cannot be evaluated or its result is not one of the routes.",
        "Keep id, input, condition, routes and any fork_to. Set on_error to a sink to keep rows or 'discard' for no output. "
        "In a group, name the step that closes it to count the row as lost. Ask the user if unsure. "
        "Resend the whole gate if you can edit nodes, otherwise the whole graph.",
    ),
    DirectValidationGuidance(
        "failure_route_required",
        "This ordinary component has no explicit non-empty failure choice. Composer does not choose a route for it.",
        "Supply the component's failure field with 'discard' or an eligible named route. Existing sink and required-control "
        "restrictions still apply. Null/empty is invalid. Omit the field only when updating the same component to preserve "
        "its existing choice; full replacement and new components require an explicit choice.",
    ),
    DirectValidationGuidance(
        "aggregation_expected_output_count_mode_invalid",
        "expected_output_count is only applicable to aggregation output_mode='transform'.",
        "For passthrough, omit expected_output_count. If transformed output is intended, choose "
        "output_mode='transform' and specify the expected count. These modes have different row semantics; "
        "choose according to the intended pipeline behavior.",
    ),
    # Multi-query declaration guard (elspeth-a10d15055b): serves the state.py
    # constants, whose FIX is the plugin layer's remedy, rather than a copy.
    DirectValidationGuidance(
        "query_input_columns_undeclared",
        _QUERY_INPUT_COLUMNS_UNDECLARED_EXPLANATION,
        _QUERY_INPUT_COLUMNS_UNDECLARED_FIX,
    ),
    DirectValidationGuidance(
        "query_generated_fields_required",
        _QUERY_GENERATED_FIELDS_REQUIRED_EXPLANATION,
        _QUERY_GENERATED_FIELDS_REQUIRED_FIX,
    ),
    # Gate analogue of coalesce_config_invalid: GateSettings has no options
    # field, so lowering drops every non-metadata gate option.
    DirectValidationGuidance(
        "gate_config_invalid",
        "A gate is a built-in structural node; it has no runtime options contract, so authored options other than "
        "review metadata cannot be preserved and would silently disappear before the pipeline runs.",
        "Remove the named keys from the gate's options. Express the routing decision in the gate's condition and "
        "routes and on_error (plus fork_to when a route targets 'fork'), not in options.",
    ),
    DirectValidationGuidance(
        "node_not_found",
        "The requested saved node is not present in this composition.",
        "Inspect the current pipeline and select the intended existing node ID. If a new node is intended, author it explicitly with upsert_node before referring to it.",
    ),
    DirectValidationGuidance(
        "node_routing_patch_invalid",
        "The options patch contains node routing fields, which are not plugin options.",
        "Use upsert_node with routing_only=true to change a transform's input, on_success or on_error without its options; for routes, fork_to or any other kind, send the whole node with upsert_node. Preserve the user's failure choice; gates use on_error only for their supported error route.",
    ),
    DirectValidationGuidance(
        "routing_only_edit_invalid",
        "A routing-only upsert_node carried a field it does not change, a null route, or a node that is not a transform.",
        "Send id, node_type 'transform', input and only the routes that change. Use patch_node_options for options; send the whole step with upsert_node for anything else.",
    ),
    DirectValidationGuidance(
        "pipeline_cycle",
        "A cycle occurs when following routes brings rows back to a node they already passed through.",
        "Find the route that closes the cycle: a node's on_success, on_error, routes destination or fork_to branch, "
        "or the node id an aggregation or coalesce publishes when it has no on_success. "
        "Point that route at a sink or at a connection read by a node further downstream, as that node type and field allow, "
        "or rewire the consuming input. Never route rows to a node's own input or an upstream connection.",
    ),
    DirectValidationGuidance(
        "splice_ids_not_distinct",
        "A splice needs distinct predecessor, successor and inserted-node IDs.",
        "Inspect the intended path and name its existing predecessor and successor separately. Choose a distinct inserted-node ID without replacing either endpoint.",
    ),
    DirectValidationGuidance(
        "splice_topology_unsupported",
        "The requested splice is not an unambiguous direct source-or-transform to transform path, or its replay topology is not canonical.",
        "Inspect the current nodes, scalar routes and visual edges. Select an existing direct linear path supported by splice_transform, preserving intentional branches and error routes; do not delete unrelated graph objects to force a splice.",
    ),
    DirectValidationGuidance(
        "splice_replay_conflict",
        "The inserted-node ID is already in use. Only an identical splice can be replayed without advancing the version.",
        "To change the description, repeat the stored on_error value exactly. For an identical replay, inspect and resend "
        "the existing node's definition. For a different transform, use a distinct ID and path to preserve the existing splice.",
    ),
    DirectValidationGuidance(
        "splice_derivation_conflict",
        "The splice cannot derive a bounded nonconflicting connection or visual edge identifier for the proposed inserted node.",
        "Inspect the existing graph and choose an intentional nonconflicting inserted-node ID, then retry the same intended path. Preserve existing nodes, connections and edges.",
    ),
    # Leading entry of a splice_transform rejection; the planner's redacted
    # repair feedback resolves it by code like every other entry.
    DirectValidationGuidance(
        "splice_validation_failed",
        "The inserted transform passed its own option checks, but the pipeline that results from inserting it fails "
        "context-aware validation, and splice_transform requires that whole result to validate. The rejected_mutation "
        "entries that follow this one name each error the insertion added, attributed to the component it concerns in "
        "rejected_component. An entry that shares its error_code with an error the pipeline already had may be that "
        "error, reworded. When no rejected_mutation entry follows, the insertion added no error: the errors were there "
        "before the splice. Nothing was mutated. If you repeated an insertion, the step is still in place and unchanged.",
        "Repair each error the insertion added: fix the inserted node's options (for a schema_contract_violation, "
        "remove or satisfy the fields it names) or splice at a position whose producer supplies those fields. Existing "
        "errors, even reworded, block retries unless the insertion fixes them. Repair them first or, for a new "
        "insertion where no node configuration is invalid, add the step with upsert_node and use upsert_node with routing_only=true to re-point "
        "the successor's input. Split any drawn edge with two upsert_edge calls, reusing its ID for the first.",
    ),
    DirectValidationGuidance(
        "batch_dependency_refused",
        "This call needs a new component or connection that an earlier refused call in the same batch did not create. "
        "The saved pipeline is unchanged by this dependent call; independent calls may still succeed.",
        "Inspect the saved pipeline, repair the refused prerequisite in a new turn, then retry the dependent change. "
        "Use splice_transform only for its supported direct-transform-edge topology.",
    ),
    # Prompt-role presence (session 60ab6a67): a composer-authored llm node
    # carries BOTH roles. Serves the state.py constants rather than a copy —
    # the rejection message ends with the same FIX, and the planner's redacted
    # repair turn sees only this record.
    DirectValidationGuidance(
        "llm_system_prompt_missing",
        _LLM_SYSTEM_PROMPT_MISSING_EXPLANATION,
        _LLM_SYSTEM_PROMPT_MISSING_FIX,
    ),
    DirectValidationGuidance(
        "llm_user_prompt_missing",
        _LLM_USER_PROMPT_MISSING_EXPLANATION,
        _LLM_USER_PROMPT_MISSING_FIX,
    ),
    # Field-name spelling rule (operator ruling 2026-09-25). A code after the
    # historical closure, so it gets a direct record, never a legacy regex.
    # Stage 1 (Rule S) emits the code with SchemaContractDetail facts.
    DirectValidationGuidance(
        "field_name_header_spelling",
        "A declaration names a field by the HEADER spelling of a field its producer carries. Sources normalize every "
        "external header to a lowercase identifier (spaces and punctuation to '_', a leading digit prefixed with '_', a "
        "Python keyword suffixed with '_': 'Name' -> 'name', 'First Name' -> 'first_name'), and rows are keyed by that "
        "normalized name. A row LOOKUP (row['Name'] in an expression or template, a field_mapper mapping source) resolves "
        "either spelling, but a DECLARATION — a schema field, required_input_fields, a column option such as url_field, "
        "query_field, blob_ref_field or a type_coerce conversions[].field, a sink's custom headers key, or a created name "
        "such as a value_transform target — is compared as written, so the header spelling never meets the field. The "
        "rejection's 'contract' facts, when present, name the upstream node ('producer') and the rejected node "
        "('consumer') and list the header-spelled names in 'missing_fields'.",
        "Rewrite each name in 'missing_fields' as the carried name the refusal gives: the normalized header, the source field_mapping target ({name: b} means declare b), or the headerless column as written. Change the options of the rejected "
        "consumer ('output:<sink name>' is an output). For a created target, the "
        "carried name OVERWRITES the arriving field; if you meant a new field, choose a name that does not normalize "
        "to an arriving field. Never add a field_mapper to restore the header spelling to satisfy this — declare the "
        "carried name instead.",
    ),
    DirectValidationGuidance(
        "field_name_lookup_unreachable",
        "A template reads a declared field by a spelling other than its declared name (row['Score_Text'] under "
        "required_input_fields [score_text], a multi-query input_fields column, a RAG query_template read). Such a "
        "lookup resolves only when the arriving row records that spelling as the field's original source header, and "
        "no row reaching this node can: on every path the field comes from a headerless source (columns recorded as "
        "written), a source field_mapping or a rename (the target records the name it was renamed from), a node that "
        "creates it, or a statistics-style aggregation or collector (every field it emits records its own name), or a "
        "transform renames the field that header names away. The template fails every row.",
        "Rewrite the lookup to the declared name the message names (row['score_text'] or row.score_text) in "
        "the rejected node's options. Do not rename the field back or add a field_mapper to recreate the "
        "header spelling.",
    ),
    DirectValidationGuidance(
        "source_data_contract_required",
        "An uploaded or path-bound source header is sample evidence. An observed-mode guaranteed_fields "
        "stamp is the user's recorded data promise and cannot be authored by the planner. The rejected "
        "proposal was not applied; the saved graph remains unchanged.",
        "Remove the newly authored schema.guaranteed_fields from the rejected proposal, or echo the stored "
        "acknowledged stamp unchanged. Either declare a runtime-enforced schema with mode 'flexible' or "
        "'fixed' and non-optional fields using the source's runtime field names, then retry the proposal; "
        "or retain observed mode and call request_interpretation_review (where offered) with (kind='source_data_contract', "
        "affected_node_id='source' or 'source:<name>', user_term='source_data_contract'), omitting llm_draft (pass null if required), "
        "only when the intended source and demanding consumers are already saved and have a pending "
        "source data-contract review site. The review reads the current saved graph, never the rejected "
        "candidate; if that graph is still a scaffold, repair the full candidate with an explicit runtime "
        "contract instead. Ask the user to acknowledge the server-computed field promise. The server writes the stamp "
        "on acknowledgement. A rejected replacement is not the current saved graph: retain the requested "
        "input binding and evaluation transforms when repairing it.",
    ),
    DirectValidationGuidance(
        "output_not_found",
        "The requested output is not in the current saved graph. The requested change was not applied.",
        "Inspect the current outputs and use the intended existing name. Create an output with set_output only "
        "when that is the user's intended change; do not create or remove a different destination to silence this refusal.",
    ),
    DirectValidationGuidance(
        "source_binding_ambiguous",
        "The candidate supplies competing source bindings. No replacement was applied.",
        "Supply one source or one named sources map. Each named input may select a blob_id. For source, choose "
        "either an existing blob_id or new inline_blob content, never both.",
    ),
    DirectValidationGuidance(
        "source_binding_locked",
        "The requested option patch would change a server-owned source blob binding. The saved source was retained.",
        "Rebind the intended artifact through set_source_from_blob or set_source_from_blobs as appropriate. "
        "Preserve its content and review provenance; do not clear the source merely to silence this refusal.",
    ),
    DirectValidationGuidance(
        "source_not_found",
        "The requested source is not in the current saved graph. The requested change was not applied.",
        "Inspect the current named sources and select the intended existing name. Create or rebind a source only "
        "when that is the user's intended operation; do not replace a different input to silence this refusal.",
    ),
    DirectValidationGuidance(
        "source_path_policy_invalid",
        "The Web Composer does not accept source file paths. The candidate was not applied.",
        "Upload the file if it is missing from this session. Use set_source_from_blob (where offered) or set "
        "source.blob_id or sources.<name>.blob_id to the file's ID in the proposal. In standalone MCP, use a path inside the configured data root.",
    ),
    DirectValidationGuidance(
        "sink_path_policy_invalid",
        "The sink destination is outside this session's permitted output locations. The candidate was not applied.",
        "Use a relative destination under outputs/ for the current session. Preserve the sink's purpose, output format "
        "and explicit failure policy; do not guess a server filesystem root.",
    ),
    DirectValidationGuidance(
        "provider_config_path_policy_invalid",
        "A transform's local provider path is outside this session's permitted storage locations.",
        "Use a session-local relative path under outputs/ for the provider's local store, or the supported authenticated "
        "blob binding where applicable. Keep the transform's purpose and do not guess an absolute server directory.",
    ),
    DirectValidationGuidance(
        "aws_s3_endpoint_url_not_allowed",
        "The Web Composer does not permit an authored AWS S3 endpoint override.",
        "Remove endpoint_url from the source or sink options and retain the intended authorized S3 location. Use the "
        "deployment's served profile or supported AWS binding rather than supplying a replacement endpoint.",
    ),
    DirectValidationGuidance(
        "llm_authored_inline_blob_content",
        "LLM-authored blob content cannot replace the reviewable text or model selection of an LLM node.",
        "Author the reviewable prompt text or served model/profile binding through its declared options and review "
        "requirements. Use user-uploaded content only through a supported inline-reference surface; do not change blob provenance.",
    ),
    DirectValidationGuidance(
        "file_inject_content_not_uploaded",
        "In the composer, file_inject content must be a file the user uploaded: anything else is refused for this "
        "plugin, and so is default_content. The candidate was not applied.",
        "Tell the user to save the text as a file and upload it. Once it is uploaded, find it with list_blobs / "
        "get_blob_metadata and attach it: for an entry that is already saved, wire_blob_inline_ref (where offered) at "
        "node:<node_id>.options.files.<entry_name>.content; when the call creates the node or the entry, set that "
        'entry\'s content to {"blob_ref": "<blob_id>", "mode": "inline_content", "sha256": "<content_hash>"} with the '
        'blob\'s id and content_hash. Instead of default_content use on_miss: "null" (that string) or on_miss: "fail" and handle the '
        "miss downstream. An entry name must start with a letter or '_' and contain only letters, digits, '_' and '-'.",
    ),
    DirectValidationGuidance(
        "source_binding_context_unavailable",
        "The source binding requires session or storage context that this operation did not receive. No candidate was saved.",
        "Retain the intended candidate and source artifact. Report the missing session/storage context and retry only "
        "through a surface that supplies it; do not replace the source with invented empty data.",
    ),
    DirectValidationGuidance(
        "inline_source_csv_inspection_failed",
        "The inline CSV could not be inspected within the bounded CSV grammar and size limits. No uploaded-file conflict was established.",
        "Keep the intended input content. Correct malformed CSV or use the supported uploaded-file binding for input "
        "that exceeds inline inspection limits; do not silently truncate rows or assume that matching uploaded data exists.",
    ),
    DirectValidationGuidance(
        "inline_source_comparison_incomplete",
        "The ready uploaded CSV candidate scan exceeded its fixed limit, so the inline-source comparison did not finish.",
        "Identify the intended input through list_blobs and bind it as the source by its exact blob_id. "
        "Keep the intended artifact; an incomplete comparison does not prove a matching upload or a content conflict.",
    ),
    DirectValidationGuidance(
        "inline_source_content_conflict",
        "The inline source contains only headers and a larger ready uploaded CSV has matching headers. Its data rows were not verified by this check.",
        "Inspect the intended complete input artifact and bind its ready uploaded blob when appropriate, or re-supply "
        "all intended literal rows. Do not replace the intended data with column names or infer verified rows from this header comparison.",
    ),
    DirectValidationGuidance(
        "credential_literal_forbidden",
        "Candidate options contain literal credential material. The literal values were not stored.",
        "Discover an authorized secret reference and replace each named credential field with its inline secret_ref "
        "marker in the rejected call. Do not echo credential values or rebuild unrelated pipeline components.",
    ),
    DirectValidationGuidance(
        "blob_quota_exceeded",
        "The call needed more stored content than a limit allows, and the message names which: an inline file over the "
        "per-file limit, the call's inline files over the pipeline total for file-held text, or the session's blob "
        "storage quota. The change was not applied.",
        "For a file or pipeline-total limit, shorten or remove the files the message names. For the session quota, reuse "
        "an appropriate ready artifact or resolve the session storage limit before retrying. Do not silently drop rows "
        "or text to make it fit.",
    ),
    DirectValidationGuidance(
        "source_blob_identity_invalid",
        "The source binding does not name a valid canonical blob identifier.",
        "Use the exact blob_id returned by authenticated blob discovery for the intended source artifact; do not invent "
        "or reconstruct an identifier from a filename or storage path.",
    ),
    DirectValidationGuidance(
        "source_blob_unavailable",
        "The source artifact is missing, not ready, or has unavailable stored bytes.",
        "Inspect the intended artifact's current readiness through authenticated blob discovery. Keep the requested "
        "binding and resolve its availability before retrying; do not fabricate a replacement or assume an empty input.",
    ),
    DirectValidationGuidance(
        "source_blob_duplicate",
        "The plural binding repeats a blob identity or canonical document content. No source replacement was applied.",
        "Remove the duplicate entries while preserving every distinct intended input and its order. Use authenticated "
        "blob discovery to select the intended artifacts; do not invent identities or change their content.",
    ),
    DirectValidationGuidance(
        "source_blob_review_required",
        "The plural binding contains LLM-authored content whose interpretation review is not established by this flow.",
        "Use a supported set_source_from_blob flow to stage the intended artifact's review where its content is "
        "representable. Otherwise preserve the artifact and report the limitation; never relabel provenance or drop review.",
    ),
    DirectValidationGuidance(
        "source_blob_plugin_required",
        "The artifact's MIME type does not determine a supported source plugin.",
        "Choose an explicit source plugin from the served catalog whose input format matches the intended artifact, "
        "then retry the same binding with that plugin and its declared options.",
    ),
    DirectValidationGuidance(
        "source_blob_changed",
        "The artifact changed while its source binding was being checked. The attempted binding was not applied.",
        "Re-read the intended artifact's current metadata and content evidence, then retry the binding against that "
        "version. Do not keep a stale hash or change unrelated graph structure.",
    ),
    DirectValidationGuidance(
        "source_file_review_required",
        "This source file needs the user's row review before it can run.",
        "Follow the message: bind the intended file through set_source_from_blob (where offered), then have the user review its rows. "
        "Upload a finished output first when it is not already in the session's files.",
    ),
    DirectValidationGuidance(
        "source_file_review_stale",
        "The rows of this source file were approved, and the file is now missing or holds other content.",
        "Follow the message: reconnect the file the user means to the named source, or create a new file and connect it. "
        "The user then reviews the rows again. Do not restore the old approval.",
    ),
    DirectValidationGuidance(
        "content_protection_error_route_shares_output",
        "A content-protection step sends rejected rows to an output its successful rows can also reach.",
        "Follow the refusal message: send rejected rows to a separate output or discard them. Remove the step only when "
        "the message offers that choice. If the user requested the shared route, explain that it does not work and ask which "
        "offered route they want; do not choose silently. If you introduced it, correct it with an offered route and say so. "
        "Do not change a threshold or another control setting to preserve the shared route.",
    ),
    DirectValidationGuidance(
        "outputs_share_write_target",
        "Two outputs name the same file or object, and at least one of them would replace or refuse what the other wrote.",
        "Give each output named in the message its own options.path (key for aws_s3, blob_path for azure_blob). If the user wants one "
        "shared file, set options.mode='append' with collision_policy='append_or_create' on every one of them, where the message offers it. "
        "Or merge them into one output that all steps route to.",
    ),
    DirectValidationGuidance(
        "input_copy_requires_one_source",
        "Copying the input for resume requires a single source.",
        "Remove snapshot_for_resume from each source or use one source.",
    ),
    DirectValidationGuidance(
        "source_options_file_mismatch",
        "The settings named in the message do not fit the source's file. The call sent them, it kept the source's stored "
        "options, or they follow from the file's stored type or name. Nothing was changed.",
        "Look at the file, then make the call again and send options that describe it. Except in a patch, options you send "
        "replace all the stored ones, so repeat those you still need. Ask the user when the file does not settle a value.",
    ),
    DirectValidationGuidance(
        "source_blob_encoding_invalid",
        "The selected source artifact is not valid UTF-8 text for this binding.",
        "Use an artifact with the source plugin's supported encoding and format, preserving the intended data. Do not "
        "silently coerce bytes or discard undecodable content.",
    ),
    DirectValidationGuidance(
        "secret_context_unavailable",
        "Required authenticated secret-service context is unavailable for this request. The saved graph was retained.",
        "Retain the intended graph and reference. Report the missing secret-service or user context and retry only "
        "through a surface that supplies it. Rewriting the graph or inventing a secret cannot supply this context.",
    ),
    DirectValidationGuidance(
        "secret_target_required",
        "The secret wiring operation did not select one existing destination.",
        "Inspect the saved graph and supply its intended exact target_id: the node ID or output name, or the source "
        "name when multiple sources are configured. Preserve unrelated components and the intended reference.",
    ),
    DirectValidationGuidance(
        "secret_target_unsupported",
        "The selected node cannot receive plugin credential options.",
        "Select the intended existing source, transform/aggregation/collector plugin node, or output. Do not change "
        "a structural node's kind or replace unrelated components merely to make a credential destination.",
    ),
    DirectValidationGuidance(
        "missing_secret_ref",
        "The intended secret reference does not currently resolve for this authenticated request. This does not "
        "establish that the reference is absent.",
        "Use list_secret_refs and validate_secret_ref to inspect the intended reference's current availability and "
        "reported reason where present. Use the existing secret-management workflow for user-owned references when "
        "appropriate, or ask the operator to resolve deployment prerequisites when needed. Do not invent names, literal "
        "credentials or environment interpolation, or assume availability grants destination authorization.",
    ),
    DirectValidationGuidance(
        "unauthorized_secret_ref",
        "The deployment has not authorized this exact secret/component/plugin/option destination.",
        "Preserve the intended graph and explain the destination refusal. An operator must authorize the exact "
        "destination through the server-authored secret wiring policy if it is required. Availability checks and "
        "repeated wiring attempts cannot grant that authority; do not silently remove or substitute the reference.",
    ),
    DirectValidationGuidance(
        "disallowed_secret_ref",
        "An option does not permit secret_ref markers under the credential-placement policy.",
        "Use the intended credential-bearing option allowed by the existing placement policy, still subject to exact "
        "destination authorization. Do not paste a literal credential into a noncredential field or rewrite unrelated "
        "components to silence the refusal.",
    ),
    *_direct_plugin_policy_guidance(),
)


def _build_validation_guidance_index(
    patterns: tuple[tuple[str, str, str], ...],
    legacy_codes: tuple[str, ...],
    direct_records: tuple[DirectValidationGuidance, ...],
) -> Mapping[str, tuple[str, str, str] | DirectValidationGuidance]:
    index: dict[str, tuple[str, str, str] | DirectValidationGuidance] = {}
    for code in legacy_codes:
        if code in index:
            raise AssertionError(f"duplicate legacy validation code: {code}")
        for record in patterns:
            if re.search(record[0], code):
                index[code] = record
                break
        else:
            raise AssertionError(f"unresolved legacy validation code: {code}")
    for direct in direct_records:
        if direct.code in index:
            kind = "duplicate" if isinstance(index[direct.code], DirectValidationGuidance) else "collision"
            raise AssertionError(f"{kind} validation code: {direct.code}")
        index[direct.code] = direct
    return MappingProxyType(index)


_VALIDATION_GUIDANCE_BY_CODE: Final = _build_validation_guidance_index(
    _VALIDATION_ERROR_PATTERNS,
    # Historical public alias: runtime also emits corresponding prose.
    (
        *_LEGACY_VALIDATION_ERROR_CODES,
        "on_error_closer_out_of_region",
        "diff_baseline_unavailable",
        "coalesce_policy_quorum_unsupported",
        "coalesce_best_effort_requires_timeout",
        "coalesce_merge_select_unsupported",
    ),
    _DIRECT_VALIDATION_GUIDANCE,
)
_CLOSED_VALIDATION_ERROR_CODES: Final = tuple(_VALIDATION_GUIDANCE_BY_CODE)


def validation_guidance_items() -> Iterable[tuple[str, tuple[str, str]]]:
    """Read the unified catalogue without depending on regex spellings."""
    for code, record in _VALIDATION_GUIDANCE_BY_CODE.items():
        if isinstance(record, DirectValidationGuidance):
            yield code, (record.explanation, record.suggested_fix)
        else:
            yield code, (record[1], record[2])


def _extract_validator_expected_hint(error_text: str) -> str | None:
    """Pull the ``Expected ...`` span out of a validator error string.

    Pydantic and our schema-spec validators frequently emit errors like
    ``"Field spec at index 0 is a dict with 2 keys. Expected single-key
    dict like {'field_name': 'type'} or a string like 'field_name: type'."``.
    The static catalogue fix below the substring discards that hint, so
    the model only sees ``"Use get_pipeline_state ... patch_source_options"``
    — which doesn't tell it what shape to actually emit. Returning the
    ``Expected ...`` span verbatim lets the caller append it to
    ``suggested_fix`` so the model can copy the shape directly.

    The hint terminates at the next sentence boundary (``.`` followed by
    whitespace or end-of-string) so a trailing ``"Got X. Other noise."``
    doesn't get swept up.
    """
    idx = error_text.find("Expected ")
    if idx == -1:
        return None
    rest = error_text[idx:]
    end = len(rest)
    for i, ch in enumerate(rest):
        if ch == "." and (i + 1 == len(rest) or rest[i + 1].isspace()):
            end = i + 1
            break
    return rest[:end].strip()


def _augment_with_expected_hint(fix: str, error_text: str) -> str:
    """Append the validator ``Expected ...`` hint to ``fix`` when present."""
    hint = _extract_validator_expected_hint(error_text)
    if hint is None:
        return fix
    return f"{fix} {hint}"


def explain_validation_code(code: str) -> tuple[str, str] | None:
    """Resolve a closed validation ``error_code`` to ``(explanation, suggested_fix)``.

    The one-shot pipeline planner's repair feedback strips raw validation
    messages before returning a rejection to the model — a redaction boundary,
    since a raw message can quote plugin names, option values, or row content
    (see ``pipeline_planner._allowlisted_candidate_feedback``). The closed
    ``error_code`` selects an exact catalogue record. Legacy codes retain their
    original first-match record; new codes carry direct guidance. Prose belongs
    to the public ``explain_validation_error`` tool, not this boundary.

    Returns ``None`` when no exact code exists, so callers attach nothing rather
    than a misleading generic. The ``_augment_with_expected_hint`` span is
    intentionally NOT applied: there is no error_text to mine an ``Expected …``
    hint from — only the bare code.
    """
    if type(code) is not str or not code:
        return None
    record = _VALIDATION_GUIDANCE_BY_CODE.get(code)
    if record is None:
        return None
    if isinstance(record, DirectValidationGuidance):
        return record.explanation, record.suggested_fix
    return record[1], record[2]


def _exact_validation_explanation(code: str) -> tuple[str, str] | None:
    """Resolve exact closed codes, including facts only supplied on request."""
    inline = explain_validation_code(code)
    if inline is not None:
        return inline
    if code not in EXACT_VALIDATION_EXPLANATION_FACTS:
        return None
    return EXACT_VALIDATION_EXPLANATION_FACTS[code], "Use the original diagnostic for details specific to this occurrence."


_LEADING_CODE: Final = re.compile(r"(\w+):\s")


def _explanation_by_code(error_text: str) -> tuple[str, str, str] | None:
    """``(code, explanation, fix)`` when ``error_text`` is a code, one entry as JSON with its ``error_code``, or ``code: message``.

    The code names the fault; the message can fit the explanation of another.
    A code elsewhere in the text does not count: a node, a field or an option
    value may have the name of one.
    """
    text = error_text.strip()
    entry, _ = parse_json_strict(text)
    leading = _LEADING_CODE.match(text)
    code, message = text, text
    if type(entry) is dict and "error_code" in entry:
        code = entry["error_code"]
        message = entry["message"] if "message" in entry else ""
    elif leading is not None:
        code = leading[1]
    if type(code) is not str or type(message) is not str:
        return None
    guidance = _exact_validation_explanation(code)
    if guidance is None:
        return None
    explanation, fix = guidance
    return code, explanation, _augment_with_expected_hint(fix, message)


# Static usage line, never per-request data. Live planners called
# explain_validation_error with junk ({"error_text": "ValidationError"})
# because nothing said the exact code string is the lookup key. Kept
# deliberately free of topology hints — mid-repair suggestions have derailed
# otherwise-converging repairs.
#
# Public because BOTH repair surfaces advertise the tool with these exact
# bytes: the planner's redacted feedback (pipeline_planner) and the freeform
# tool envelope (tools._dispatch). Two copies would drift, and the parity
# suite pins the string.
EXPLAIN_VALIDATION_ERROR_GUIDANCE: Final[str] = "To expand any code, call explain_validation_error with the exact code string."
"""Planner-surface pointer: there the catalogue text rides inline on each entry, so no container is named."""

EXPLAIN_TOOL_GUIDANCE: Final[str] = (
    "To expand an entry not listed under 'validation_guidance.codes', pass its exact error_code as error_text to explain_validation_error."
)
"""Freeform-envelope pointer for entries with facts supplied only on request."""


def build_validation_guidance(codes: Iterable[str | None]) -> ValidationGuidance | None:
    """Resolve a failed envelope's error codes to inline catalogue guidance.

    The freeform twin of the planner's ``_allowlisted_candidate_feedback``
    enrichment: the two surfaces read the SAME closed catalogue, so a model
    on either one gets the repair text without spending a turn on
    ``explain_validation_error``. Same rationale as the ``plugin_schemas``
    augmentation that already rides these envelopes.

    Every value is STATIC catalogue text — a public constant, never
    per-request data. :func:`_augment_with_expected_hint` is deliberately NOT
    applied, for the reason :func:`explain_validation_code` gives: there is
    no ``error_text`` here to mine an ``Expected …`` hint from, only the bare
    code. The mapping is also keyed BY code, so one entry serves every error
    sharing it; splicing a per-entry message span into a per-code entry would
    make N colliding entries whose text depended on which one was visited
    last. Static text keeps all callers reading identical catalogue bytes.

    Custody: this rides ``ToolResult.validation_guidance``, declared
    ``_SafeResponseEnvelope`` in the redaction manifest, so the audit
    projection collapses it to ``<redacted-response-mapping>`` exactly as it
    collapses ``validation.errors[].message``. The provider sees the full
    text; persistence sees a placeholder.

    Advertise ``explain_tool`` if and only if at least one entry has a code
    resolvable only on request and no entry has a code that resolves neither
    inline nor on request. Codeless entries neither add nor suppress the pointer.

    Returns ``None`` for an envelope with no error entries at all, so a
    success carries no key.
    """
    resolved: dict[str, ValidationCodeGuidance] = {}
    saw_entry = False
    any_on_request = False
    any_unresolved_code = False
    for code in codes:
        saw_entry = True
        if code is None:
            continue
        guidance = explain_validation_code(code)
        if guidance is None:
            if _exact_validation_explanation(code) is None:
                any_unresolved_code = True
            else:
                any_on_request = True
            continue
        explanation, suggested_fix = guidance
        resolved[code] = ValidationCodeGuidance(explanation=explanation, suggested_fix=suggested_fix)
    if not saw_entry:
        return None
    payload = ValidationGuidance(codes=resolved)
    if any_on_request and not any_unresolved_code:
        payload["explain_tool"] = EXPLAIN_TOOL_GUIDANCE
    return payload


class _ExplanationWithoutCodePayload(TypedDict):
    error_text: str
    explanation: str
    suggested_fix: str


class _ExplanationWithCodePayload(TypedDict):
    error_text: str
    error_code: str
    explanation: str
    suggested_fix: str


def _explanation_without_code_payload(error_text: str, explanation: str, suggested_fix: str) -> _ExplanationWithoutCodePayload:
    return {"error_text": error_text, "explanation": explanation, "suggested_fix": suggested_fix}


def _explanation_with_code_payload(error_text: str, error_code: str, explanation: str, suggested_fix: str) -> _ExplanationWithCodePayload:
    return {"error_text": error_text, "error_code": error_code, "explanation": explanation, "suggested_fix": suggested_fix}


def _execute_explain_validation_error(
    validated: ExplainValidationErrorArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Explain a validation error with human-readable diagnosis and fix."""
    validation = context.catalog.validate_composition_state(state).validation
    error_text = validated.error_text
    # Runtime merge reasons are not validation error codes. Keep this exact
    # reason separate from the closed build-time code registry.
    if error_text == "union_field_collision":
        return ToolResult(
            success=True,
            updated_state=state,
            validation=validation,
            affected_nodes=(),
            data=_explanation_without_code_payload(
                error_text,
                "A union merge encountered more than one value for the same field and its runtime collision policy failed that merge group.",
                "Inspect the contributing branches in run diagnostics and give independent results distinct field names. The collision policy is external runtime configuration; Composer cannot author it.",
            ),
        )
    named = _explanation_by_code(error_text)
    if named is not None:
        named_code, explanation, fix = named
        return ToolResult(
            success=True,
            updated_state=state,
            validation=validation,
            affected_nodes=(),
            data=_explanation_with_code_payload(error_text, named_code, explanation, fix),
        )
    for record in _VALIDATION_ERROR_PATTERNS:
        pattern, explanation, fix = record
        if re.search(pattern, error_text):
            # A legacy regex owns only the codes bound to this exact record by
            # the catalogue. Shared prose is not identity, and another code in
            # the input must not override the first matching regex's diagnosis.
            codes = [code for code, guidance in _VALIDATION_GUIDANCE_BY_CODE.items() if guidance is record]
            matched_code = next(
                (code for code in codes if code.lower() in error_text.lower()),
                codes[0] if len(codes) == 1 else None,
            )
            suggested_fix = _augment_with_expected_hint(fix, error_text)
            return ToolResult(
                success=True,
                updated_state=state,
                validation=validation,
                affected_nodes=(),
                data=(
                    _explanation_with_code_payload(error_text, matched_code, explanation, suggested_fix)
                    if matched_code is not None
                    else _explanation_without_code_payload(error_text, explanation, suggested_fix)
                ),
            )
    # Fuzzy route: live planners pass junk like "ValidationError" or
    # "node:X ValidationError validation_error" instead of the message or the
    # bare code. A closed code buried in noise (any case) still resolves —
    # the direct pattern pass above is case-sensitive, so this catches e.g.
    # an upper-cased code echoed from a log line.
    lowered = error_text.lower()
    for code in _CLOSED_VALIDATION_ERROR_CODES:
        if code.lower() in lowered:
            guidance = explain_validation_code(code)
            if guidance is None:  # pragma: no cover — catalogue invariant is test-pinned
                continue
            explanation, fix = guidance
            return ToolResult(
                success=True,
                updated_state=state,
                validation=validation,
                affected_nodes=(),
                data=_explanation_with_code_payload(error_text, code, explanation, _augment_with_expected_hint(fix, error_text)),
            )
    # No match at all — teach usage instead of an unhelpful generic. The codes
    # are a public static catalogue, so listing them leaks nothing — but ONLY
    # inside ``suggested_fix``: a ``known_codes`` array here (117 entries)
    # exceeds RESPONSE_PROJECTION_MAX_CONTAINER_WIDTH (64) and collapses the
    # whole persisted audit row to a ``response_projection_limit`` stub
    # (elspeth-3e28029d2f). Keep listing the inline catalogue here. An exact-only
    # request starts with the code from the original diagnostic.
    return ToolResult(
        success=True,
        updated_state=state,
        validation=validation,
        affected_nodes=(),
        data=_explanation_without_code_payload(
            error_text,
            "The text does not match any known validation message or closed error_code.",
            _augment_with_expected_hint(
                "Call explain_validation_error with the exact error_code string from the rejection "
                "feedback's validation.errors[].error_code. Closed codes: " + ", ".join(_CLOSED_VALIDATION_ERROR_CODES) + ".",
                error_text,
            ),
        ),
    )


_EXPLAIN_VALIDATION_ERROR_DECLARATION = ToolDeclaration(
    name="explain_validation_error",
    response_contract=EXPLAIN_VALIDATION_ERROR_RESPONSE_CONTRACT,
    binding=bind_arguments(
        ExplainValidationErrorArgumentsModel, _execute_explain_validation_error, label="explain_validation_error arguments"
    ),
    kind=ToolKind.DISCOVERY,
    description="Get a human-readable explanation of a validation error "
    "with suggested fixes. Pass the entry's `error_code` first. A full `message` "
    "or embedded code can also match. Returns the `error_text` echoed, an `explanation`, a "
    "`suggested_fix`, and — when the text matched a closed code — the `error_code`.",
    json_schema={
        "type": "object",
        "properties": {
            "error_text": {
                "type": "string",
                "description": "Prefer the exact error_code. You can also pass the full message.",
            },
        },
        "required": ["error_text"],
        "additionalProperties": False,
    },
    cacheable=True,
)


class _PluginAssistancePayload(TypedDict):
    plugin_type: PluginKind
    plugin_name: str
    issue_code: str | None
    summary: str | None
    suggested_fixes: list[str]
    examples: list[_PluginAssistanceExamplePayload]
    composer_hints: list[ComposerHintWire]


def _serialize_plugin_assistance_hint(hint: ComposerHint) -> ComposerHintWire:
    return hint.to_wire()


def _serialize_plugin_assistance_example(example: PluginAssistanceExample) -> _PluginAssistanceExamplePayload:
    """Serialize a PluginAssistanceExample for LLM consumption.

    Mirrors the serialize-at-the-boundary pattern used by
    ``_semantic_edge_contract_to_payload`` (composer_mcp/server.py) and
    ``serialize_semantic_contracts`` (web/execution/_semantic_helpers.py):
    L0 contract types intentionally have no ``.to_dict()``; the rendering
    site owns the JSON shape so contracts stay free of encoding concerns.
    """
    return {
        "title": example.title,
        "before": deep_thaw(example.before) if example.before is not None else None,
        "after": deep_thaw(example.after) if example.after is not None else None,
    }


def _execute_get_plugin_assistance(
    validated: GetPluginAssistanceArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Return plugin-owned guidance for a source, transform, or sink.

    Dual-use by ``issue_code``:

    * ``issue_code is None`` (or absent) — discovery-time guidance. The
      plugin returns a one-line ``summary`` and ``composer_hints``
      (also available from get_plugin_schema for that plugin).
      ``examples`` may also be populated here — it is plugin-defined,
      not exclusive to failure mode (e.g. ``llm`` publishes a worked
      ``queries`` exemplar in discovery mode).
    * ``issue_code is not None`` — failure-time guidance. The
      semantic validator emits ``requirement_code`` values like
      ``line_explode.source_field.line_framed_text``; the agent echoes
      that code in to retrieve ``suggested_fixes`` + example
      before/after configs.

    When the plugin has no assistance to publish, returns success with
    a "no assistance published" payload (summary=None, empty lists)
    rather than failing — the absence is itself a useful signal.

    Unavailable selections return the policy owner's refusal. Invalid
    arguments belong to the owned argument model; admitted catalog or
    manager inconsistencies propagate through their fault owners.
    """
    return _get_plugin_assistance_admitted(validated, state, context)


def _get_plugin_assistance_admitted(
    validated: GetPluginAssistanceArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    plugin_type = validated.plugin_type
    plugin_name = validated.plugin_name
    issue_code = validated.issue_code

    policy_error = _plugin_selection_violation(context, plugin_type, plugin_name)
    if policy_error is not None:
        return _saved_graph_plugin_policy_failure(state, policy_error, component=None, rejected_component=None)
    context.catalog.get_schema(plugin_type, plugin_name)

    manager = get_shared_plugin_manager()
    plugin_cls: type[SourceProtocol] | type[TransformProtocol] | type[SinkProtocol]
    if plugin_type == "source":
        plugin_cls = manager.get_source_by_name(plugin_name)
    elif plugin_type == "transform":
        plugin_cls = manager.get_transform_by_name(plugin_name)
    else:
        plugin_cls = manager.get_sink_by_name(plugin_name)

    assistance = plugin_cls.get_agent_assistance(issue_code=issue_code)
    if assistance is not None:
        assistance = context.catalog.project_agent_assistance(plugin_type, plugin_name, assistance)

    if assistance is None:
        payload: _PluginAssistancePayload = {
            "plugin_type": plugin_type,
            "plugin_name": plugin_name,
            "issue_code": issue_code,
            "summary": None,
            "suggested_fixes": [],
            "examples": [],
            "composer_hints": [],
        }
        return _discovery_result(state, payload)

    hints = validate_hint_requirements(assistance.composer_hints)
    payload = {
        "plugin_type": plugin_type,
        "plugin_name": assistance.plugin_name,
        "issue_code": assistance.issue_code,
        "summary": assistance.summary,
        "suggested_fixes": list(assistance.suggested_fixes),
        "examples": [_serialize_plugin_assistance_example(ex) for ex in assistance.examples],
        "composer_hints": [_serialize_plugin_assistance_hint(hint) for hint in hints],
    }
    return _discovery_result(state, payload)


_GET_PLUGIN_ASSISTANCE_DECLARATION = ToolDeclaration(
    name="get_plugin_assistance",
    response_contract=PLUGIN_ASSISTANCE_RESPONSE_CONTRACT,
    binding=bind_arguments(GetPluginAssistanceArgumentsModel, _execute_get_plugin_assistance, label="get_plugin_assistance arguments"),
    kind=ToolKind.DISCOVERY,
    description=(
        "Retrieve plugin-owned guidance for a source, transform, or sink. "
        "Two modes by ``issue_code``:\n"
        "  * Omit ``issue_code`` (or pass null) to get discovery-time guidance "
        "    — a `summary` of the plugin and its `composer_hints`. "
        "Check get_plugin_schema for profile-specific hints. `examples` "
        "    may also be populated in this mode — it is plugin-defined, not exclusive "
        "    to failure mode.\n"
        "  * Pass an ``issue_code`` (validators emit these as requirement_code "
        "    on semantic_contracts entries) to get failure-time guidance — "
        "    `summary`, `suggested_fixes` (strings), and `examples` with a `title`. "
        "Either `before` or `after` can be null.\n"
        "Every result names the `plugin_name` and `plugin_type` it describes; a plugin with no published "
        "guidance returns `summary` null and empty lists."
    ),
    json_schema={
        "type": "object",
        "properties": {
            "plugin_type": {
                "type": "string",
                "enum": ["source", "transform", "sink"],
                "description": "Plugin family. 'source', 'transform', or 'sink'.",
            },
            "plugin_name": {
                "type": "string",
                "description": "Plugin name (e.g. 'csv', 'web_scrape', 'database').",
            },
            "issue_code": {
                "type": ["string", "null"],
                "description": (
                    "Optional. Stable issue identifier owned by the plugin "
                    "for failure-time guidance. Omit or pass null for "
                    "discovery-time guidance."
                ),
            },
        },
        "required": ["plugin_type", "plugin_name"],
        "additionalProperties": False,
    },
    cacheable=True,
)


@dataclass(frozen=True, slots=True)
class AuditInfoResponse:
    enabled: Literal[True]
    composer_modifiable: Literal[False]
    summary: str
    audit_export_summary: str


class _AuditInfoPayload(TypedDict):
    """Fixed dictionary emitted before selected response admission."""

    enabled: Literal[True]
    composer_modifiable: Literal[False]
    summary: str
    audit_export_summary: str


_AUDIT_INFO_PAYLOAD_KEYS = frozenset[str]().union(*resolve_payload_schema_key_sets(_AuditInfoPayload))


def _admit_audit_info(value: object) -> AuditInfoResponse:
    if type(value) is AuditInfoResponse:
        enabled = value.enabled
        modifiable = value.composer_modifiable
        summary = value.summary
        export = value.audit_export_summary
    elif isinstance(value, Mapping) and value.keys() == _AUDIT_INFO_PAYLOAD_KEYS:
        enabled = value["enabled"]
        modifiable = value["composer_modifiable"]
        summary = value["summary"]
        export = value["audit_export_summary"]
    else:
        raise FrameworkBugError("Malformed audit information response")
    if enabled is not True or modifiable is not False or type(summary) is not str or type(export) is not str:
        raise FrameworkBugError("Malformed audit information response")
    return AuditInfoResponse(enabled, modifiable, summary, export)


def _encode_audit_info(value: AuditInfoResponse) -> JsonValue:
    return {
        "enabled": value.enabled,
        "composer_modifiable": value.composer_modifiable,
        "summary": value.summary,
        "audit_export_summary": value.audit_export_summary,
    }


AUDIT_INFO_RESPONSE_CONTRACT = SelectedResponseContract(_admit_audit_info, _encode_audit_info)


def _execute_get_audit_info(
    _validated: EmptyToolArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Return constant facts about the Landscape audit trail.

    Audit is mandatory (`LandscapeSettings` rejects `enabled=false` at
    config validation time) and the backend URL is operator-managed via
    `WebSettings.get_landscape_url()` — security fix S1, see
    `web/composer/yaml_generator.py:179`. Letting the composer set the
    audit backend would let a user prompt redirect the audit trail to an
    attacker DB, disable encryption, or split audit across stores.

    The returned payload is a constant — no `WebSettings` access — so
    operator-internal config (URL, backend type, encryption-key env var)
    never reaches the LLM context. The model paraphrases `summary`; it
    does not need the URL itself.
    """
    del context  # unused; signature uniformity with the other handlers.
    payload: _AuditInfoPayload = {
        "enabled": True,
        "composer_modifiable": False,
        "summary": (
            "Landscape audit is mandatory and always on for every pipeline run. "
            "The audit backend (database type, location, encryption) is configured "
            "by the operator at deploy time. Composer cannot change it. "
            "When a user asks for 'audit logging', 'SQLite audit', or similar: "
            "acknowledge that audit is already enabled for every run, do NOT add a "
            "sink shape for it, and do NOT silently remove an audit-shaped node by "
            "treating it as 'unconnected'. To inspect past runs, point the user at "
            "the Landscape MCP forensic tools."
        ),
        "audit_export_summary": (
            "A separate optional feature ('landscape.export') can copy each run's "
            "audit data to an additional sink for offline review. This is also "
            "operator-configured and is not currently composer-controllable. If a "
            "user asks for 'export the audit data to a file', explain that this is "
            "an operator-side configuration and is not part of the pipeline the "
            "composer is building."
        ),
    }
    return _discovery_result(state, payload)


_GET_AUDIT_INFO_DECLARATION = ToolDeclaration(
    response_contract=AUDIT_INFO_RESPONSE_CONTRACT,
    name="get_audit_info",
    binding=bind_arguments(EmptyToolArgumentsModel, _execute_get_audit_info, label="get_audit_info arguments"),
    kind=ToolKind.DISCOVERY,
    description=(
        "Return facts about ELSPETH's Landscape audit trail. Call this BEFORE "
        "answering any user question that mentions audit logging, audit "
        "database, SQLite/Postgres audit, audit backend, audit export, "
        "Landscape, or 'how do I record what the pipeline did'. Audit is "
        "mandatory and operator-managed; the composer cannot configure the "
        "backend. "
        "Returns `enabled`, the `composer_modifiable` flag, a canonical "
        "`summary` to paraphrase, and `audit_export_summary` (the optional "
        "operator-configured export feature, also not composer-controllable). "
        "Does NOT return the audit URL/path/DSN — "
        "that is operator-internal and intentionally not surfaced to the LLM."
    ),
    json_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    cacheable=True,
)


class _ModelListPayload(TypedDict):
    models: list[str]
    count: int
    truncated: bool


class _ModelProvidersPayload(TypedDict):
    providers: dict[str, int]
    total_models: int
    hint: str


def _require_list_models_catalog(_state: CompositionState, _context: ToolContext) -> None:
    """Surface catalog faults before admitting arguments, as on the raw path."""
    read_litellm_model_list()


def _execute_list_models(
    validated: ListModelsArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """List available LLM model identifiers.

    Without a provider filter, returns provider names and model counts
    to avoid dumping hundreds of entries. With a provider filter,
    returns matching model IDs capped at ``limit``.

    For ``provider="openrouter/"`` the slugs are read from the live
    OpenRouter catalog primed at boot (or the bundled litellm fallback
    when the primer hasn't run / is offline) via
    :func:`get_catalog_values` against :data:`MODEL_CATALOG_OPENROUTER` —
    the same catalog accessor the value-source compliance walker
    consults at preflight. Sharing one source of truth between the
    composer's discovery surface and the validator closes the
    "composer recommended a model the validator then rejects" loop
    that previously surfaced as ``ValueSourceValidationError`` on
    tutorial runs. Non-OpenRouter providers continue to be served from
    the bundled litellm list because no per-provider live primer exists
    yet.
    """
    del context  # unused; signature uniformity with the other handlers.
    all_models: list[str] = list(read_litellm_model_list())

    provider = validated.provider
    limit = validated.limit

    data: _ModelListPayload | _ModelProvidersPayload
    if provider is not None and type(provider) is str:
        normalised = provider.rstrip("/")
        if normalised == OPENROUTER_LITELLM_PREFIX.rstrip("/"):
            # Live-catalog read returns un-prefixed slugs already (e.g.
            # ``anthropic/claude-sonnet-4.5``) — exactly the form the
            # OpenRouterLLMProvider config field ``model`` expects and
            # the value-source walker compares against. No prefix strip
            # needed; the litellm fallback path inside
            # ``get_catalog_values`` already strips ``openrouter/`` from
            # its bundled list.
            filtered = sorted(get_catalog_values(MODEL_CATALOG_OPENROUTER))
        elif provider == "":
            # Empty string means "models without a provider prefix"
            filtered = [m for m in all_models if "/" not in m]
        else:
            filtered = [m for m in all_models if m.startswith(provider)]
        truncated = len(filtered) > limit
        data = {
            "models": filtered[:limit],
            "count": len(filtered),
            "truncated": truncated,
        }
    else:
        # Group by provider prefix to avoid token waste. ``providers`` is our
        # own freshly-constructed accumulator dict, not a Tier-3 boundary, so
        # the offensive-programming rule rejects ``providers.get(prefix, 0)``
        # as a defensive read on data we wrote. Initialize the slot
        # explicitly before increment instead.
        providers: dict[str, int] = {}
        for m in all_models:
            prefix = m.split("/", 1)[0] if "/" in m else ""
            if prefix not in providers:
                providers[prefix] = 0
            providers[prefix] += 1
        # Replace the bundled-litellm openrouter count with the live
        # catalog size so the unfiltered summary advertises the same
        # numbers a follow-up ``provider="openrouter/"`` filter will
        # return. The litellm bundled list and the live OpenRouter
        # catalog drift apart as Anthropic / OpenAI rotate model slugs;
        # advertising the bundled count would invite the composer to
        # request a "known" model that the validator then rejects.
        openrouter_key = OPENROUTER_LITELLM_PREFIX.rstrip("/")
        live_openrouter = get_catalog_values(MODEL_CATALOG_OPENROUTER)
        if openrouter_key in providers:
            bundled = providers[openrouter_key]
            providers[openrouter_key] = len(live_openrouter)
            total_models = len(all_models) - bundled + len(live_openrouter)
        else:
            providers[openrouter_key] = len(live_openrouter)
            total_models = len(all_models) + len(live_openrouter)
        data = {
            "providers": providers,
            "total_models": total_models,
            "hint": "Use provider parameter to list models for a specific provider. An empty string key means models without a provider prefix.",
        }

    return _discovery_result(state, data)


_LIST_MODELS_DECLARATION = ToolDeclaration(
    name="list_models",
    response_contract=LIST_MODELS_RESPONSE_CONTRACT,
    binding=bind_arguments(
        ListModelsArgumentsModel, _execute_list_models, label="list_models arguments", precondition=_require_list_models_catalog
    ),
    kind=ToolKind.DISCOVERY,
    description="List available LLM model identifiers. Without a provider "
    "filter, returns provider names and counts. With a provider filter, "
    "returns matching model IDs (capped at limit). For provider='openrouter/' "
    "the returned slugs are normalised to OpenRouter's HTTP API form "
    "(without the litellm-internal 'openrouter/' routing prefix) — these "
    "are the values to put directly in `model:`. Result `data` carries "
    "`providers` (provider name → model count) with `total_models` and a "
    "`hint` on narrowing the query when no filter is given, or `models` with "
    "`count` (matches found) and `truncated` (true when the limit cut the "
    "list) with a filter.",
    json_schema={
        "type": "object",
        "properties": {
            "provider": {
                "type": "string",
                "description": "Provider prefix to filter by (e.g. 'openrouter/', 'azure/'). "
                "Omit to get a provider summary instead of individual models.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "default": 50,
                "description": "Max models to return (default 50).",
            },
        },
        "required": [],
        "additionalProperties": False,
    },
    cacheable=True,
)


_BLOCKING_DIAGNOSTIC_CODES: Final[frozenset[str]] = frozenset(
    {
        "aggregation_numeric_value_field_type_mismatch_against_source_schema",
        "csv_duplicate_headers",
        "csv_fixed_schema_omits_observed_columns",
        "csv_source_blob_header_mismatch",
        "csv_source_field_resolution_error",
        "gate_expression_preview_memory_exhaustion",
        "gate_expression_type_mismatch_against_source_schema",
        "declared_input_type_mismatch_against_source_schema",
        "gate_expression_unbounded_string_amplification",
        "source_inspection_failed",
        "source_blob_unavailable",
    }
)
_MAX_PROOF_BLOB_SOURCES: Final[int] = 256
_MAX_DECLARED_INPUT_TYPE_PROOF_CHECKS: Final[int] = 25_000
_MAX_LISTED_TYPE_FINDINGS: Final[int] = 16
_TYPE_FINDING_CODES: Final[frozenset[str]] = frozenset(
    {
        "aggregation_numeric_value_field_type_mismatch_against_source_schema",
        "declared_input_type_mismatch_against_source_schema",
    }
)


@dataclass(frozen=True, slots=True)
class ResolvedProofBlob:
    """One custody-resolved blob with verified bounded content."""

    metadata: BlobToolRecord
    verified_prefix: bytes
    verified_content_hash: str
    total_size_bytes: int

    def __post_init__(self) -> None:
        if type(self.verified_prefix) is not bytes or len(self.verified_prefix) > 8 * 1024:
            raise TypeError("verified proof prefix must be exact bytes bounded to 8192 bytes")
        if type(self.verified_content_hash) is not str:
            raise TypeError("verified proof content hash must be an exact string")
        if type(self.total_size_bytes) is not int or self.total_size_bytes < len(self.verified_prefix):
            raise TypeError("verified proof total size must be an exact int no smaller than the prefix")
        stored_hash = self.metadata["content_hash"]
        if stored_hash is None:
            raise AuditIntegrityError("ready proof blob has null content_hash")
        if not hmac.compare_digest(stored_hash, self.verified_content_hash):
            raise BlobIntegrityError(
                self.metadata["id"],
                expected=stored_hash,
                actual=self.verified_content_hash,
            )
        if self.metadata["size_bytes"] != self.total_size_bytes:
            raise AuditIntegrityError("verified proof blob size differs from its custody metadata")


@final
@dataclass(frozen=True, slots=True)
class UnresolvedClaimedProofBlob:
    """Nominal marker that a reviewed sentinel's custody claim failed.

    ``@final`` is load-bearing, not decoration: ``_compute_proof_diagnostics_for_source``
    discriminates the closed ``ResolvedProofBlob | UnresolvedClaimedProofBlob | None``
    resolver union with the house ``type(x) is C`` idiom, which only narrows the
    negative branch to ``ResolvedProofBlob`` because this marker cannot be subclassed.
    """

    missing: bool = False


@final
@dataclass(frozen=True, slots=True)
class ComposerProofContext:
    """Complete dependencies for proof through the existing fenced blob reader.

    This carrier grants no authority; the reader still verifies the operation
    against the store under its normal custody lock.
    """

    session_engine: Engine
    session_id: str
    data_dir: str
    operation: SessionOperationContext
    authority: SessionOperationAuthority

    def __post_init__(self) -> None:
        if type(self.operation) is not SessionOperationContext or self.authority is None:
            raise AuditIntegrityError("Source proof requires the actual session operation context and authority")
        if self.operation.fence.session_id != self.session_id:
            raise AuditIntegrityError("Source proof context does not match the requested store")
        if not isinstance(self.session_engine, Engine):
            raise TypeError("Source proof requires a session Engine")
        if type(self.data_dir) is not str or not self.data_dir:
            raise TypeError("Source proof requires a storage root")


@final
@dataclass(frozen=True, slots=True)
class _AuthoritativeProofContext:
    """Resolver captured by the execution owner's exact custody factory."""

    resolve: Callable[[str], ResolvedProofBlob | UnresolvedClaimedProofBlob | None]


@final
@dataclass(frozen=True, slots=True)
class ProofNotApplicable:
    """No source claims scalar blob content; no proof was performed."""


def _require_complete_diagnostics(diagnostics: tuple[ProofDiagnosticPayload, ...]) -> None:
    """A held diagnostic has every field its type names, and its evidence says where it points."""
    for diagnostic in diagnostics:
        if diagnostic.keys() != ProofDiagnosticPayload.__annotations__.keys() or "source" not in diagnostic["evidence_locator"]:
            raise AuditIntegrityError("A source proof diagnostic lacks a required field")


@final
@dataclass(frozen=True, slots=True)
class ProofEvaluated:
    """Bounded proof diagnostics were evaluated, including configuration faults."""

    diagnostics: tuple[ProofDiagnosticPayload, ...]

    def __post_init__(self) -> None:
        _require_complete_diagnostics(self.diagnostics)
        freeze_fields(self, "diagnostics")


@final
@dataclass(frozen=True, slots=True)
class ProofUnavailable:
    """At least one claimed source could not supply verified ready evidence."""

    diagnostics: tuple[ProofDiagnosticPayload, ...]

    def __post_init__(self) -> None:
        _require_complete_diagnostics(self.diagnostics)
        if not any(d["code"] == "source_blob_unavailable" and d["severity"] == "blocking" for d in self.diagnostics):
            raise AuditIntegrityError("Unavailable source proof requires a blocking availability diagnostic")
        freeze_fields(self, "diagnostics")


class MalformedSourceProofClaim(ValueError):
    """A present scalar claim is invalid; raw authored values are never retained."""

    def __init__(self, source_name: str, reason: str) -> None:
        self.source_name = source_name
        self.reason = reason
        super().__init__(reason)


def _admit_source_proof_claims(state: CompositionState) -> tuple[tuple[str, SourceSpec, str], ...]:
    """Admit every present scalar identity before any metadata or byte read."""
    claims: list[tuple[str, SourceSpec, str]] = []
    for name, source in state.sources.items():
        if "blob_ref" not in source.options:
            continue
        raw = source.options["blob_ref"]
        if type(raw) is not str:
            raise MalformedSourceProofClaim(name, "The source blob claim must be an exact canonical UUID string.")
        try:
            parsed = UUID(raw)
        except ValueError:
            raise MalformedSourceProofClaim(name, "The source blob claim must be a canonical UUID string.") from None
        if str(parsed) != raw:
            raise MalformedSourceProofClaim(name, "The source blob claim must use canonical UUID spelling.")
        claims.append((name, source, raw))
    return tuple(claims)


def _warning_diagnostic(
    *,
    code: str,
    message: str,
    suggested_repair: str,
    evidence_locator: ProofEvidencePayload,
) -> ProofDiagnosticPayload:
    return {
        "code": code,
        "severity": "warning",
        "message": message,
        "suggested_repair": suggested_repair,
        "evidence_locator": evidence_locator,
    }


def _blocking_diagnostic(
    *,
    code: str,
    message: str,
    suggested_repair: str,
    evidence_locator: ProofEvidencePayload,
) -> ProofDiagnosticPayload:
    """Construct a blocking diagnostic dict and assert the code is registered.

    Offensive: a contributor who adds a new blocker without registering it in
    ``_BLOCKING_DIAGNOSTIC_CODES`` (and the matching skill-markdown vocabulary)
    crashes immediately rather than shipping an unrecognised code into the
    audit trail and the LLM's repair-message context.
    """
    if code not in _BLOCKING_DIAGNOSTIC_CODES:
        raise AssertionError(
            f"blocking diagnostic code {code!r} is not registered in "
            f"_BLOCKING_DIAGNOSTIC_CODES. Add it there (and to the skill-"
            f"markdown vocabulary the composer LLM consumes) before emitting "
            f"a blocking diagnostic with this code."
        )
    return {
        "code": code,
        "severity": "blocking",
        "message": message,
        "suggested_repair": suggested_repair,
        "evidence_locator": evidence_locator,
    }


def _csv_source_field_resolution_error_diagnostic(
    *,
    blob_id: str,
    facts: SourceInspectionFacts,
    exc: ValueError,
) -> ProofDiagnosticPayload:
    return _blocking_diagnostic(
        code="csv_source_field_resolution_error",
        message=(
            "CSV source header resolution failed before proof diagnostics could compare "
            "declared fields to observed headers. CSVSource would reject this shape at "
            "runtime, so preview_pipeline is blocking it for repair. The raw resolver "
            "error text and observed header values are withheld: header-resolution "
            "failure means a headerless or malformed CSV can make the first data row "
            "look like headers, so those values are treated as potential row content."
        ),
        suggested_repair=(
            "Set `encoding` to the file's text encoding, rename colliding or invalid CSV headers, correct field_mapping keys and "
            "values to match normalized source headers, or declare explicit `columns` "
            "for headerless input, then re-run preview_pipeline."
        ),
        evidence_locator={
            "source": "blob",
            "blob_id": blob_id,
            "error_class": type(exc).__name__,
            "observed_header_count": len(facts.observed_headers or ()),
            "observed_headers_redacted": True,
        },
    )


def _csv_source_schema_config_error_diagnostic(
    *,
    blob_id: str,
    facts: SourceInspectionFacts,
    exc: ValueError,
) -> ProofDiagnosticPayload:
    """Distinct repair guidance for a ``schema.*``-block parse failure.

    Shares the registered ``csv_source_field_resolution_error`` code (the
    composer LLM's repair vocabulary and the skill markdown are keyed on that
    code; adding a new code would silently half-wire the LLM contract), but the
    repair text points at the ``schema.*`` knob rather than at header /
    field_mapping / columns resolution. A failure from ``get_raw_schema_config``
    is a malformed *schema declaration* (bad ``schema.mode``, a malformed field
    spec, a non-bool required flag), NOT a header-resolution problem — so the
    generic field-resolution repair text would misdirect the operator and the
    LLM. The raw ``{exc}`` is NOT interpolated: it can quote observed header /
    field values that, under a failed header resolution, may be row content; the
    exception class is surfaced structurally instead and the repair text points
    at the ``schema.*`` knob.
    """
    return _blocking_diagnostic(
        code="csv_source_field_resolution_error",
        message=(
            "CSV source schema declaration failed to parse before proof diagnostics "
            "could compare declared fields to observed headers. CSVSource would reject "
            "this schema at runtime, so preview_pipeline is blocking it for repair. The "
            "raw parser error text and observed header values are withheld (they may "
            "carry row content for a headerless or malformed CSV)."
        ),
        suggested_repair=(
            "Correct the source `schema` block: `schema.mode` must be one of "
            "'fixed'/'flexible'/'observed', each entry in `schema.fields` must be a "
            "valid field spec (a 'name: type' string or a mapping with a str name and a "
            "bool required flag), then re-run preview_pipeline."
        ),
        evidence_locator={
            "source": "blob",
            "blob_id": blob_id,
            "error_class": type(exc).__name__,
            "observed_header_count": len(facts.observed_headers or ()),
            "observed_headers_redacted": True,
        },
    )


@observation_boundary(
    tier=3,
    source="The schema or schema_config block inside persisted source options",
    source_param="source",
    suppresses=("R5",),
    invariant=(
        "Observes the declared schema mode: returns the selected schema's mode lowercased only when "
        "that block is a mapping carrying a str mode, and None for every other shape. Never raises on "
        "any options content."
    ),
)
def _source_schema_mode(source: SourceSpec) -> str | None:
    # ``source.options`` is composer/user-authored config re-read from persisted
    # session state — Tier-3 origin (we authored the container, they authored the
    # values), so absence is recorded as ``None`` and shape is validated, never
    # coerced. Membership form (not ``.get``) makes the honest absence→None
    # explicit at the boundary.
    key = "schema" if "schema" in source.options else "schema_config"
    schema = source.options[key] if key in source.options else None
    if not isinstance(schema, Mapping):
        return None
    mode = schema["mode"] if "mode" in schema else None
    if type(mode) is not str:
        return None
    return mode.strip().lower()


@trust_boundary(
    tier=3,
    source="CSV-source 'encoding' option from external / LLM-authored composer source options",
    source_param="source",
    suppresses=("R5",),
    invariant="raises ValueError when 'encoding' is present but not a string; never coerces",
    test_ref="tests/unit/web/composer/test_generation_source_option_boundaries.py::test_csv_source_encoding_rejects_non_string",
    test_fingerprint="ec6ee4fdc8d51d3f5183e1b93e0b6d2b2a8db37aec294b222b81e6f1e5f4cf82",
)
def _csv_source_encoding(source: SourceSpec) -> str:
    encoding = source.options["encoding"] if "encoding" in source.options else "utf-8"
    if not isinstance(encoding, str):
        raise ValueError("CSV source encoding must be a string")
    return encoding


def _row_field_name(node: ast.AST) -> str | None:
    match node:
        case ast.Subscript(value=ast.Name(id="row"), slice=ast.Constant(value=str() as name)):
            return name
        case ast.Call(func=ast.Attribute(value=ast.Name(id="row"), attr="get"), args=[ast.Constant(value=str() as name)]):
            return name
        case _:
            return None


def _row_fields_referenced_by_condition(condition: str) -> tuple[str, ...]:
    tree = ast.parse(condition, mode="eval")
    return tuple(dict.fromkeys(name for part in ast.walk(tree) if (name := _row_field_name(part)) is not None))


def _always_evaluated(node: ast.AST) -> Iterator[ast.AST]:
    """Parts of the condition that a successful evaluation cannot skip."""
    yield node
    match node:
        case ast.BoolOp(values=[first, *_]):
            yield from _always_evaluated(first)
        case ast.IfExp(test=ast.Constant(value=value) as test, body=body, orelse=otherwise):
            yield from _always_evaluated(test)
            yield from _always_evaluated(body if value else otherwise)
        case ast.IfExp(test=test):
            yield from _always_evaluated(test)
        case ast.Compare(left=left, comparators=[right, *_]):
            yield from _always_evaluated(left)
            yield from _always_evaluated(right)
        case _:
            for child in ast.iter_child_nodes(node):
                yield from _always_evaluated(child)


def _fields_that_prevent_evaluation(tree: ast.Expression, row: PipelineRow) -> Iterator[tuple[str | None, ExpressionEvaluationKind]]:
    for node in _always_evaluated(tree.body):
        match node:
            case ast.BinOp(
                left=left,
                op=ast.Div() | ast.FloorDiv() | ast.Mod(),
                right=ast.Constant(value=0) | ast.UnaryOp(op=ast.USub() | ast.UAdd(), operand=ast.Constant(value=0)),
            ) if _is_number(left):
                yield None, "division_by_zero"
            case ast.Subscript():
                name = _row_field_name(node)
                if name is not None and name not in row:
                    yield name, "missing_key"
            case (
                ast.Compare(left=left, ops=[ast.Lt() | ast.LtE() | ast.Gt() | ast.GtE(), *_], comparators=[right, *_])
                | ast.BinOp(left=left, op=ast.Add() | ast.Sub() | ast.Div() | ast.FloorDiv(), right=right)
            ):
                for field, number in ((left, right), (right, left)):
                    if _is_number(number) and (name := _row_field_name(field)) is not None:
                        yield name, _failure_of_text_as_a_number(field, present=name in row)
            case ast.UnaryOp(op=ast.USub() | ast.UAdd(), operand=operand) if (name := _row_field_name(operand)) is not None:
                yield name, _failure_of_text_as_a_number(operand, present=name in row)


def _failure_of_text_as_a_number(field: ast.expr, *, present: bool) -> ExpressionEvaluationKind:
    # row['name'] fails at the lookup; row.get('name') gives None, which is no number either.
    return "missing_key" if isinstance(field, ast.Subscript) and not present else "incompatible_types"


def _is_number(node: ast.expr) -> bool:
    match node:
        case ast.UnaryOp(op=ast.USub() | ast.UAdd(), operand=ast.Constant(value=int() | float())):
            return True
        case ast.Constant(value=int() | float()):
            return True
        case _:
            return False


type _GateFailureKind = ExpressionEvaluationKind | Literal["no_route"]


@dataclass(frozen=True, slots=True)
class _GateSampleFailure:
    """A sampled row whose condition failed to produce a route."""

    row_index: int
    kind: _GateFailureKind


class _GateProbe:
    """One gate's verdict on each immutable sample row, shared with the route walk."""

    def __init__(self, condition: str, budget: _DeclaredInputTypeProofBudget) -> None:
        self.parser = ExpressionParser(condition)
        self.fields = _row_fields_referenced_by_condition(condition)
        self.amplifies = self.parser.has_string_amplification_risk()
        self.constant = self.parser.is_constant_expression()
        self.budget = budget
        self.results: dict[PipelineRow, tuple[str | None, ExpressionEvaluationKind | None]] = {}

    def evaluate(self, row: PipelineRow) -> tuple[str | None, ExpressionEvaluationKind | None]:
        if row not in self.results:
            self.budget.visit(4 + len(self.parser.expression) // 20)
            try:
                result = self.parser.evaluate(row)
            except ExpressionEvaluationError as exc:
                self.results[row] = None, exc.kind
            else:
                label = ("true" if result else "false") if type(result) is bool else result
                self.results[row] = label if type(label) is str else None, None
        return self.results[row]


def _route_failure_is_certain(result: ast.expr, gate: NodeSpec, row: PipelineRow, walks: _ProofWalks, source_name: str) -> bool:
    """Prove that a sampled route miss must recur for every row at this gate."""
    match result:
        case ast.IfExp(test=ast.Constant(value=value), body=body, orelse=otherwise):
            return _route_failure_is_certain(body if value else otherwise, gate, row, walks, source_name)
        case ast.Constant():
            return True
        case ast.Call() if (key := _row_field_name(result)) is not None and key not in row:
            return _source_field_reaches_connection_without_type_change(
                walks, gate.input, source_name=source_name, field_name=key, proof="absent"
            )
        case ast.BinOp(op=ast.Add(), left=ast.Constant(value=str() as prefix)):
            walks.budget.visit(len(gate.routes or ()))
            return not any(label.startswith(prefix) for label in gate.routes or ())
        case ast.BinOp(op=ast.Add(), right=ast.Constant(value=str() as suffix)):
            walks.budget.visit(len(gate.routes or ()))
            return not any(label.endswith(suffix) for label in gate.routes or ())
        case _:
            return False


def _gate_expression_type_diagnostics_for_observed_csv(
    state: CompositionState,
    source_name: str,
    walks: _ProofWalks,
    *,
    blob_id: str,
    rows: tuple[PipelineRow, ...],
    route_findings: list[ProofDiagnosticPayload],
) -> list[ProofDiagnosticPayload]:
    """Block only conditions that cannot route any row at the gate."""
    diagnostics: list[ProofDiagnosticPayload] = []
    for node in state.nodes:
        condition = node.condition
        if node.node_type != "gate" or condition is None or node.input not in walks.connections(source_name):
            continue
        probe = walks.gate(node)
        if probe is None:
            continue
        fields = probe.fields
        can_sample = bool(fields) and all(
            _source_field_reaches_connection_without_type_change(
                walks,
                node.input,
                source_name=source_name,
                field_name=rows[0].contract.find_name(name) or name,
                proof="some_value",
            )
            for name in fields
        )
        field = fields[0] if fields else None
        if can_sample and probe.amplifies:
            # THREAT-001: str repetition / printf-formatting over observed
            # (string-typed) fields allocates output linear in the literal,
            # per sampled row, inside the web process. Diagnose IN PLACE OF
            # evaluating — never evaluate, never silently skip.
            diagnostics.append(
                _blocking_diagnostic(
                    code="gate_expression_unbounded_string_amplification",
                    message=(
                        f"Gate '{node.id}' condition {condition!r} multiplies or %-formats a field that is "
                        "string-typed under this observed CSV source. String repetition and formatting "
                        "allocate output proportional to their inputs, so this expression is not evaluated "
                        "at preview. If the field is meant to be numeric, declare it in the source schema; "
                        "if string repetition/formatting is intended, it is not a routable gate condition."
                    ),
                    suggested_repair=(
                        "If the multiplied field is a number, declare it with an explicit numeric type in the source schema "
                        "or convert it with a type_coerce before the gate. If text is meant, compare the text itself "
                        "instead of a repeated or formatted copy. Then re-run preview_pipeline."
                    ),
                    evidence_locator={
                        "source": "blob",
                        "blob_id": str(blob_id),
                        "node_id": node.id,
                        "field": field,
                        "fields": list(fields),
                        "source_schema_mode": "observed",
                    },
                )
            )
            continue
        failures: list[_GateSampleFailure] = []
        # An empty field list may also mean a computed lookup. Only a complete
        # enumeration proves the result independent of the row.
        independent = not fields and not probe.amplifies and probe.parser.static_field_reads().complete
        sample = rows if can_sample else rows[:1] if independent else ()
        for row_index, row in enumerate(sample):
            try:
                label, failure = probe.evaluate(row)
                if failure is not None:
                    failures.append(_GateSampleFailure(row_index=row_index, kind=failure))
                elif _configured_gate_target(node, label) is None:
                    failures.append(_GateSampleFailure(row_index=row_index, kind="no_route"))
            except MemoryError:
                # Belt-and-braces behind the amplification predicate: a
                # resource event must not receive the schema-typing repair.
                # By the time this fires the process is already degraded, so
                # the diagnostic is best-effort — the predicate above is the
                # actual bound.
                diagnostics.append(
                    _blocking_diagnostic(
                        code="gate_expression_preview_memory_exhaustion",
                        message=(
                            f"Gate '{node.id}' condition {condition!r} exhausted memory while being "
                            "evaluated against sampled observed CSV rows at preview. This is a resource "
                            "failure, not a field-typing mismatch."
                        ),
                        suggested_repair=(
                            "Simplify the gate condition so it does not build large intermediate values, then re-run preview_pipeline."
                        ),
                        evidence_locator={
                            "source": "blob",
                            "blob_id": str(blob_id),
                            "node_id": node.id,
                            "field": field,
                            "fields": list(fields),
                            "sample_row_index": row_index,
                            "source_schema_mode": "observed",
                        },
                    )
                )
                break
        else:
            if sample and not failures:
                continue
            tree = ast.parse(condition, mode="eval")
            blocker = next(
                (
                    (name, kind)
                    for name, kind in _fields_that_prevent_evaluation(tree, rows[0])
                    if name is None
                    or all(
                        _source_field_reaches_connection_without_type_change(
                            walks,
                            node.input,
                            source_name=source_name,
                            field_name=spelling,
                            proof="text" if name in rows[0] else "absent",
                        )
                        for spelling in {name, rows[0].contract.find_name(name) or name}
                    )
                ),
                None,
            )
            reported_fields: tuple[str, ...]
            kind: _GateFailureKind
            if blocker is not None:
                # A finding explains the field that proves it, not the first error of the sample.
                name, kind = blocker
                reported_fields = () if name is None else (name,)
            elif failures:
                reported_fields, kind = fields, failures[0].kind
            else:
                continue
            blocking = can_sample and blocker is not None
            if kind == "no_route":
                blocking = independent or _route_failure_is_certain(tree.body, node, rows[0], walks, source_name)
            failed_index = failures[0].row_index if failures else None
            row = rows[failed_index] if failed_index is not None else rows[0]
            message, suggested_repair = _gate_failure_text_with_verdict(
                kind,
                node_id=node.id,
                condition=condition,
                # The name to declare in a schema is the runtime name; with several fields the one to type is unknown.
                field=(row.contract.find_name(reported_fields[0]) or reported_fields[0]) if len(reported_fields) == 1 else None,
                absent_fields=tuple(name for name in reported_fields if name not in row),
                blocking=blocking,
                every_sampled_row_fails=len(failures) == len(rows),
            )
            emit = _blocking_diagnostic if blocking else _warning_diagnostic
            evidence: ProofEvidencePayload = {
                "source": "blob",
                "blob_id": blob_id,
                "node_id": node.id,
                "field": reported_fields[0] if reported_fields else None,
                "fields": list(fields),
                "source_schema_mode": "observed",
            }
            route_findings.append(
                emit(
                    code="gate_expression_type_mismatch_against_source_schema",
                    message=message,
                    suggested_repair=suggested_repair,
                    # Without a failed row in the sample there is no row to name.
                    evidence_locator=evidence if failed_index is None else {**evidence, "sample_row_index": failed_index},
                )
            )
    return diagnostics


def _gate_failure_text_with_verdict(
    kind: _GateFailureKind,
    *,
    node_id: str,
    condition: str,
    field: str | None,
    absent_fields: tuple[str, ...],
    blocking: bool,
    every_sampled_row_fails: bool,
) -> tuple[str, str]:
    if kind == "no_route":
        if blocking:
            message = f"Gate '{node_id}' can match no configured route. No row gets through the gate."
        else:
            message = f"Gate '{node_id}' matched no configured route for a sampled row. "
            if every_sampled_row_fails:
                message += "The condition failed on every sampled row. Other rows may still match. "
            message += "A row that reaches the gate with an unmatched result leaves through on_error. This does not stop the run."
        return (
            message,
            "Check the field names and make the condition return a label in routes, or a boolean with matching true and false routes. Then preview again.",
        )
    message, repair = _gate_evaluation_failure_text(kind, node_id=node_id, condition=condition, field=field, absent_fields=absent_fields)
    if blocking:
        message += " This condition cannot be evaluated for any row of the source, so no row gets through the gate."
    elif every_sampled_row_fails:
        message += (
            " The condition fails on every sampled row. A row that reaches the gate and fails leaves through on_error. "
            "Whether the run succeeds without such rows is not certain, so this finding does not stop the run."
        )
    else:
        message += " A row that reaches the gate and fails leaves through on_error; this finding does not stop the run."
    return message, repair


_GATE_EVALUATION_WITHHELD_NOTE: Final[str] = (
    "(The raw evaluation error is withheld: it can quote sampled row values and the observed field/key set.)"
)


def _gate_evaluation_failure_text(
    kind: ExpressionEvaluationKind,
    *,
    node_id: str,
    condition: str,
    field: str | None,
    absent_fields: tuple[str, ...],
) -> tuple[str, str]:
    """Value-free ``(message, suggested_repair)`` for a sampled or proven gate failure.

    Dispatches on the closed ``ExpressionEvaluationKind`` so the text names the
    actual cause: only ``incompatible_types`` can be the observed-CSV
    string-typing problem that the numeric-field-type repair fixes. Every other
    kind would be mis-repaired by it (a misspelt field name is not cured by
    declaring a type).

    ``absent_fields`` are the field names the condition reads (operator-authored
    text, already quoted in the condition) that the failing sampled row does
    not carry. It
    separates, without any row value, a ``row.get()`` of a misspelt name (the
    ``None`` it yields cannot be compared, so the evaluator reports
    ``incompatible_types``) from a genuine string-vs-number mismatch; when it is
    non-empty the typing repair is offered only after the name check.

    Only ``kind`` and those names are used — never the evaluator text, which
    can quote row values and the observed key set.
    """
    subject = f"Gate '{node_id}' condition {condition!r}"
    match kind:
        case "incompatible_types":
            if absent_fields:
                names = ", ".join(repr(name) for name in absent_fields)
                return (
                    f"{subject} reads {names}, which the sampled row does not carry. "
                    "row.get() of an absent field yields None, so a comparison can fail with incompatible types. "
                    f"{_GATE_EVALUATION_WITHHELD_NOTE}",
                    f"Compare {names} with the source's field names (use inspect_source and for headered CSV check runtime_headers before field_mapping) "
                    "and correct a misspelt name in the gate condition. Only if every name is right and the field is "
                    "meant to be numeric, patch the source schema to declare it with an explicit numeric type, for "
                    "example schema.mode='fixed' or 'flexible' with schema.fields including <field>: int, then "
                    "re-run preview_pipeline.",
                )
            if field is not None and field.startswith("_"):
                declaration = (
                    f"A schema cannot declare {field!r}, because the name starts with an underscore. Give the column another name in "
                    "the source's field_mapping, read that name in the condition, and declare it with an explicit numeric type in "
                    "schema.fields under schema.mode='fixed' or 'flexible', then re-run preview_pipeline. "
                )
            else:
                declaration = (
                    "Patch the source schema to declare the compared field with an explicit numeric "
                    "type, for example schema.mode='fixed' or 'flexible' with schema.fields including "
                    f"{field + ': int' if field is not None else '<field>: int'}, then re-run preview_pipeline. "
                )
            return (
                f"{subject} mixes incompatible types. Observed CSV "
                "source values are strings unless the source schema declares explicit field types. "
                f"{_GATE_EVALUATION_WITHHELD_NOTE}",
                f"{declaration}"
                "If the field is meant to stay text, the incompatibility is elsewhere in the condition: check "
                "the operand and argument types of each comparison, function call and index in it, and correct "
                "the one that mixes types.",
            )
        case "missing_key":
            if absent_fields:
                names = ", ".join(repr(name) for name in absent_fields)
                description = (
                    "which is not a column of the source, neither by its runtime name nor by its header"
                    if len(absent_fields) == 1
                    else "none of which is a column of the source by runtime name or header"
                )
                return (
                    f"{subject} looks up a key that is not there. It reads {names}, {description}. {_GATE_EVALUATION_WITHHELD_NOTE}",
                    f"Compare {names} with the source's field names (use inspect_source, runtime_headers for headered CSV, then field_mapping). "
                    "Correct the name in the gate condition or the source's field_mapping, then re-run preview_pipeline.",
                )
            return (
                f"{subject} looks up a key that is not there. {_GATE_EVALUATION_WITHHELD_NOTE}",
                "Check the keys of the mapping in the condition, then re-run preview_pipeline.",
            )
        case "index_out_of_range":
            return (
                f"{subject} indexes past the end of a sequence value in the sampled rows. This is not a "
                f"field-typing mismatch. {_GATE_EVALUATION_WITHHELD_NOTE}",
                "Guard the index (check the length first) or use an index that exists in every sampled row, then re-run preview_pipeline.",
            )
        case "division_by_zero":
            return (
                f"{subject} divides by zero. This is not a field-typing mismatch. {_GATE_EVALUATION_WITHHELD_NOTE}",
                "Guard the divisor in the gate condition (for example require it to be non-zero before "
                "dividing), then re-run preview_pipeline.",
            )
        case "arithmetic_overflow":
            return (
                f"{subject} produced a number too large to represent during arithmetic. This is not a "
                f"field-typing mismatch. {_GATE_EVALUATION_WITHHELD_NOTE}",
                "Remove or shrink very large literals in the arithmetic, or compare the operands "
                "directly instead of computing with them, then re-run preview_pipeline.",
            )
        case "invalid_value":
            return (
                f"{subject} passed a sampled or literal value that a function in the condition cannot accept "
                f"(an invalid value, not a wrong declared type). {_GATE_EVALUATION_WITHHELD_NOTE}",
                "Check the arguments of the function call: for example decimal_within requires a "
                "non-negative tolerance and finite numbers. Correct the literal arguments or compare "
                "directly instead, then re-run preview_pipeline.",
            )
        case "non_finite_result":
            return (
                f"{subject} produced a non-finite result (NaN or infinity) for a sampled row. This is "
                f"not a field-typing mismatch. {_GATE_EVALUATION_WITHHELD_NOTE}",
                "Rework the arithmetic so it cannot yield NaN or infinity (guard the operands), then re-run preview_pipeline.",
            )
        case "result_too_large":
            return (
                f"{subject} makes a value that is too long for a sampled row, or whose length is not known before it is made: "
                "repeated, joined or %-formatted text or lists may be at most 4,194,304 characters or items longer than the longest "
                f"value they are made from, and a product of whole numbers may have 4,300 digits. {_GATE_EVALUATION_WITHHELD_NOTE}",
                "Compare the fields themselves instead of a repeated or combined copy, and use only text as a %-template. A step "
                "before the gate has the same limit for each operation, so keep long parts in separate fields. Then re-run "
                "preview_pipeline.",
            )
        case "unexpected_error":
            return (
                f"{subject} failed with an unexpected evaluation error against sampled observed CSV "
                "rows (this includes resource failures such as memory exhaustion). It is not a "
                f"field-typing mismatch. {_GATE_EVALUATION_WITHHELD_NOTE}",
                "Simplify the gate condition so it uses plain comparisons over the fields it needs and "
                "does not build large intermediate values, then re-run preview_pipeline.",
            )
        case _:
            assert_never(kind)


_NUMERIC_VALUE_FIELD_AGGREGATION_PLUGINS: Final[frozenset[str]] = frozenset(
    {
        "batch_distribution_profile",
        "batch_outlier_annotator",
        "batch_rank",
        "batch_stats",
        "batch_threshold_summary",
    }
)


def _pass_through_transform_plugin_names() -> frozenset[str]:
    """Names of registered transforms declaring ``passes_through_input=True``.

    Re-derived per call from the live registry (the ``_known_pass_through_plugins``
    discipline in state.py): a plugin registered after module import must be
    visible, and the read is a bounded scan over class attributes — no
    instantiation. ``cls.passes_through_input`` is read directly; a missing
    attribute is a framework bug and must crash loudly.
    """
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

    transforms = get_shared_plugin_manager().get_transforms()
    return frozenset(cls.name for cls in transforms if cls.passes_through_input)


@dataclass(frozen=True, slots=True)
class _TransformProof:
    written: Mapping[str, str | None]
    passes_through_input: bool

    def __post_init__(self) -> None:
        freeze_fields(self, "written")


def _probe_written_field_types(plugin: str, options: Mapping[str, Any]) -> _TransformProof | None:
    """Read the configured instance. Nullable or untyped writes have no proven type."""
    try:
        transform = get_shared_plugin_manager().create_transform(
            plugin,
            prepare_validation_probe_options(options, plugin=plugin),
        )
    except Exception as exc:
        if not _is_config_probe_exception(exc):
            raise
        return None
    try:
        declaring = require_output_declaring_plugin(transform)
        written = dict.fromkeys(transform.declared_created_fields) | {
            definition.name: None if definition.nullable else definition.field_type for definition in declaring.created_output_fields()
        }
        return _TransformProof(written, transform.passes_through_input)
    finally:
        transform.close()


class _ProofLimit(Exception):
    """Leave an unfinished CSV type check without giving a verdict."""


@dataclass(slots=True)
class _DeclaredInputTypeProofBudget:
    """Share work across sources. Count sixteen graph visits as one comparison.

    A gate sample costs four visits plus one for each twenty characters of
    the condition. These weights leave room for 500 steps with 40 fields
    or 500 simple gates over 100 rows.
    """

    checks_remaining: int = _MAX_DECLARED_INPUT_TYPE_PROOF_CHECKS
    exhausted: bool = False
    visits: int = 0

    def spend(self, cost: int = 1) -> None:
        if self.checks_remaining < cost:
            raise _ProofLimit
        self.checks_remaining -= cost

    def visit(self, count: int = 1) -> None:
        self.visits += count
        if self.visits >= 16:
            cost, self.visits = divmod(self.visits, 16)
            self.spend(cost)


_FieldProof = Literal["some_value", "text", "absent"]


class _ProofWalks:
    """Index readers once. Sources entering the same queue have the same downstream paths."""

    def __init__(self, state: CompositionState) -> None:
        self.budget = _DeclaredInputTypeProofBudget()
        self.sources = state.sources
        self.sinks = frozenset(output.name for output in state.outputs)
        self.resolver = ProducerResolver.build(source=None, sources=state.sources, nodes=state.nodes, sink_names=self.sinks)
        self.readers: dict[str, list[NodeSpec]] = {}
        self.required: dict[str, int] = {}
        for node in state.nodes:
            if node.node_type == "queue":
                continue
            inputs = set(_coalesce_branch_connections(node.branches)) if node.node_type in ("coalesce", "row_union") else {node.input}
            self.required[node.id] = len(inputs)
            for connection in inputs:
                self.readers.setdefault(connection, []).append(node)
        self.parents: dict[str, int] = {}
        self.transforms: dict[str, _TransformProof | None] = {}
        self.fields: dict[tuple[str, str, _FieldProof | None], set[str]] = {}
        self.configured: dict[tuple[str, str], _TransformProof | None] = {}
        self.inspections: dict[tuple[str, str], SourceInspectionFacts] = {}
        self.samples: dict[tuple[str, str, str], CSVSourceSample] = {}
        self.gates: dict[str, _GateProbe | None] = {}
        self.stopped_sources: dict[str, tuple[int, list[ProofDiagnosticPayload]]] = {}

    def gate(self, node: NodeSpec) -> _GateProbe | None:
        condition = node.condition
        if condition is None:
            return None
        if node.id not in self.gates:
            self.gates[node.id] = _GateProbe(condition, self.budget) if _validate_gate_expression(condition) is None else None
        return self.gates[node.id]

    def parent_count(self, connection: str) -> int:
        if connection not in self.parents:
            if connection in self.sinks:
                self.parents[connection] = len({p.producer_id for p in self.resolver.sink_producers(connection)})
            else:
                self.parents[connection] = len(self.resolver.queue_predecessors(connection)) or 1
        return self.parents[connection]

    def preserves(self, node: NodeSpec, field: str, proof: _FieldProof) -> bool:
        if node.node_type == "gate":
            return True
        if node.node_type in ("coalesce", "row_union"):
            return proof != "absent" and not (node.node_type == "coalesce" and node.merge == "nested")
        if node.node_type != "transform" or node.plugin is None:
            return False
        if proof == "absent" and node.plugin not in ("passthrough", "value_transform"):
            return False
        if node.id not in self.transforms:
            key = node.plugin, json.dumps(deep_thaw(node.options))
            if key not in self.configured:
                self.configured[key] = (
                    _probe_written_field_types(node.plugin, node.options) if node.plugin in _pass_through_transform_plugin_names() else None
                )
            self.transforms[node.id] = self.configured[key]
        transform = self.transforms[node.id]
        return (
            transform is not None
            and transform.passes_through_input
            and (field not in transform.written or (proof == "text" and transform.written[field] == "str"))
        )

    def connections(self, source_name: str, field: str = "", proof: _FieldProof | None = None) -> set[str]:
        """Propagate only established facts. No provisional negative can survive a cycle.

        Without a field proof, index structural reachability. A single producer
        suffices for a sample, but all producers must agree for a certainty.
        A merge needs every branch for either field proof.
        """
        start = self.sources[source_name].on_success
        key = (start, field, proof)
        if key in self.fields:
            return self.fields[key]
        reached: set[str] = set()
        arrivals: Counter[str] = Counter()
        branches: Counter[str] = Counter()
        pending = [start]
        while pending:
            connection = pending.pop()
            if connection in reached or connection in self.resolver.duplicate_connections:
                continue
            if proof in ("text", "absent"):
                arrivals[connection] += 1
                if arrivals[connection] < self.parent_count(connection):
                    continue
            reached.add(connection)
            if connection not in self.readers:
                continue
            for node in self.readers[connection]:
                self.budget.visit()
                if proof is not None:
                    branches[node.id] += 1
                    if branches[node.id] != self.required[node.id] or not self.preserves(node, field, proof):
                        continue
                elif node.id in branches:
                    continue
                else:
                    branches[node.id] = 1
                targets: set[str | None] = {*_all_gate_targets(node)} if node.node_type == "gate" else {published_success_connection(node)}
                if node.on_error is not None and node.on_error in self.sinks:
                    targets.add(node.on_error)
                if len(targets) > 1:
                    self.budget.visit(len(targets) - 1)
                pending.extend(target for target in targets if target is not None)
        self.fields[key] = reached
        return reached


def _source_field_reaches_connection_without_type_change(
    walks: _ProofWalks, connection_name: str, *, source_name: str, field_name: str, proof: _FieldProof = "text"
) -> bool:
    return connection_name in walks.connections(source_name, field_name, proof)


def _csv_field_severity(walks: _ProofWalks, target: str, *, source_name: str, field_name: str) -> Literal["blocking", "warning"] | None:
    if target in walks.connections(source_name, field_name, "text"):
        return "blocking"
    if target in walks.connections(source_name, field_name, "some_value"):
        return "warning"
    return None


def _sample_type(row: PipelineRow, name: str, inferred_types: Mapping[str, str] | None) -> str:
    header = row.contract.get_field(name).original_name
    return inferred_types[header] if inferred_types is not None and header in inferred_types else "unknown"


_UNCHANGED_ROWS_WARNING = " Rows of this source that arrive unchanged fail here. This finding does not stop the run."


def _numeric_aggregation_diagnostics_for_observed_csv(
    state: CompositionState,
    source_name: str,
    walks: _ProofWalks,
    *,
    blob_id: str,
    inferred_types: Mapping[str, str] | None,
    rows: tuple[PipelineRow, ...],
) -> list[ProofDiagnosticPayload]:
    """Check numeric batch plugins, wherever they stand.

    Keyed on the plugin alone: the placement rules already keep these plugins
    out of row-by-row steps, and a filter on the node kind would lose collectors.
    """
    diagnostics: list[ProofDiagnosticPayload] = []
    for node in state.nodes:
        if node.plugin not in _NUMERIC_VALUE_FIELD_AGGREGATION_PLUGINS or node.input not in walks.connections(source_name):
            continue
        options, _owner = get_aggregation_contract_options(node.options, owner=f"node:{node.id}")
        # ``options`` is the external-origin (composer/user-authored) node
        # options Mapping returned by the contract helper — Tier-3. Membership
        # form records honest absence→None; the following ``type() is`` check is
        # the boundary validation of the scalar value.
        value_field = options["value_field"] if "value_field" in options else None
        if type(value_field) is not str or not value_field or value_field.isspace():
            continue
        if rows[0].contract.find_field(value_field) is None:
            continue
        walks.budget.spend()
        severity = _csv_field_severity(walks, node.input, source_name=source_name, field_name=value_field)
        if severity is None:
            continue
        emit = _blocking_diagnostic if severity == "blocking" else _warning_diagnostic
        inferred_type = _sample_type(rows[0], value_field, inferred_types)
        node_kind = node.node_type
        scope_clause = (
            f" This {node_kind} closes an EXPAND scope, so the type_coerce node may sit either INSIDE the scope "
            f"(between the scope opener and the {node_kind}) or upstream of the scope opener — both are valid."
            if node_kind == "collector"
            else ""
        )
        diagnostics.append(
            emit(
                code="aggregation_numeric_value_field_type_mismatch_against_source_schema",
                message=(
                    f"{node_kind.capitalize()} '{node.id}' ({node.plugin}) uses numeric value_field '{value_field}', "
                    "but it is flowing from an observed CSV source. Observed CSV source values are strings "
                    "unless the source schema declares explicit field types or an upstream type_coerce node "
                    f"converts the field before it reaches the {node_kind}." + (_UNCHANGED_ROWS_WARNING if severity == "warning" else "")
                ),
                suggested_repair=(
                    "Patch the source schema to declare the batched field with an explicit numeric type "
                    f"(for example {value_field}: float), or insert a type_coerce node upstream of the {node_kind} "
                    f"with a conversions entry targeting the numeric type.{scope_clause} At that type_coerce node, "
                    f"a schema declaration for the consumed field {value_field} must match its arriving str value; "
                    "the conversions entry determines the output type. A value_transform may declare the output "
                    "type of a created target, or derive it from a provable expression. Declaring the post-coercion "
                    "type for the consumed field as its arriving type is rejected at the edge. If the "
                    "field is categorical and you want counts/frequencies, use batch_top_k instead of a numeric "
                    "batch plugin."
                ),
                evidence_locator={
                    "source": "blob",
                    "blob_id": str(blob_id),
                    "node_id": node.id,
                    # The detector knows the node's kind; carrying it here is what
                    # lets the preflight label the blocker correctly instead of
                    # guessing the kind back out of the diagnostic code
                    # (_proof_target, web/execution/service.py).
                    "node_type": node_kind,
                    "plugin": node.plugin,
                    "field": value_field,
                    "observed_type": "str",
                    "inferred_sample_type": inferred_type,
                    "source_runtime_type": "str",
                    "source_schema_mode": "observed",
                },
            )
        )

    return diagnostics


_INCOMPLETE_SAMPLE = "The CSV sample does not cover every row"


def _check_source_delivery(
    findings: list[ProofDiagnosticPayload], *, walks: _ProofWalks, source_name: str, sample: CSVSourceSample, position: int
) -> list[ProofDiagnosticPayload]:
    """Defer certain failures until we know whether another source can deliver."""
    certain = [finding for finding in findings if finding["severity"] == "blocking"]
    if not certain:
        return findings
    multiple = len(walks.sources) > 1
    if multiple and not sample.is_every_row:
        return _with_run_verdict(findings, _INCOMPLETE_SAMPLE)
    places = [finding["evidence_locator"] for finding in certain]
    reason = _reason_to_warn(
        steps=frozenset(place["node_id"] for place in places if "node_id" in place),
        outputs=frozenset(place["output_name"] for place in places if "output_name" in place),
        walks=walks,
        source=walks.sources[source_name],
        sample=sample,
    )
    if multiple and reason is None:
        walks.stopped_sources[source_name] = position, findings
        return []
    return _with_run_verdict(findings, reason)


def _with_run_verdict(
    findings: list[ProofDiagnosticPayload], reason: str | None, *, scope: str = "the source"
) -> list[ProofDiagnosticPayload]:
    verdict = (
        f" No row from {scope} reaches a success path, so the run cannot succeed."
        if reason is None
        else f" {reason}, so this finding does not stop the run."
    )
    return [
        {**finding, "severity": "blocking" if reason is None else "warning", "message": finding["message"] + verdict}
        if finding["severity"] == "blocking"
        else finding
        for finding in findings
    ]


def _reason_to_warn(
    *, steps: frozenset[str], outputs: frozenset[str], walks: _ProofWalks, source: SourceSpec, sample: CSVSourceSample
) -> str | None:
    """Return None only when every row must fail.

    Of a file that was read to its end the rows themselves are followed. Of a
    longer one nothing is known about the later rows: no way may lead past, and
    a row that the source refuses must not go to an output. A row that a step
    or gate sends to its ``on_error`` output counts as failed, as in the run.
    """
    # For a complete multi-source check, a direct output mismatch needs no further graph visits.
    if len(walks.sources) > 1 and source.on_success in outputs:
        return None
    readers = walks.readers

    def way_past(first_row: PipelineRow | None) -> str | None:
        """Follow one row, or any row for None, along each way that it can take."""
        pending: list[tuple[str, PipelineRow | None]] = [(source.on_success, first_row)]
        seen: set[tuple[str, bool]] = set()
        while pending:
            walks.budget.visit()
            connection, row = pending.pop()
            if connection in outputs or (connection, row is None) in seen:
                continue
            seen.add((connection, row is None))
            if connection in walks.sinks:
                return "Other rows may get through"
            if connection not in readers or len(readers[connection]) != 1:
                return "The route is unclear"
            reader = readers[connection][0]
            if reader.id in steps:
                continue
            if reader.node_type == "gate":
                probe = walks.gate(reader)
                # A constant condition reads no row, so any row shows what it does with an unknown one.
                known = sample.rows[0] if row is None and probe is not None and probe.constant else row
                targets = _gate_targets(reader, known, probe) if known is not None and probe is not None else None
                pending.extend((target, row) for target in (_all_gate_targets(reader) if targets is None else targets))
                continue
            published = published_success_connection(reader)
            if published is None:
                return "The route is unclear"
            pending.append((published, row if reader.plugin == "passthrough" else None))
        return None

    if sample.is_every_row:
        return next((reason for row in sample.rows if (reason := way_past(row)) is not None), None)
    if way_past(None) is not None:
        return "The check cannot tell where later rows go"
    if source.on_validation_failure != "discard":
        return "Rows the source refuses go to a rejection output"
    return None


def _all_gate_targets(gate: NodeSpec) -> tuple[str, ...]:
    """Every connection that the gate can send a row to."""
    routes = tuple((gate.routes or {}).values())
    return tuple(target for target in routes if target != "fork") + (tuple(gate.fork_to or ()) if "fork" in routes else ())


def _configured_gate_target(gate: NodeSpec, label: str | None) -> str | None:
    routes = gate.routes
    return routes[label] if routes is not None and label is not None and label in routes else None


def _gate_targets(gate: NodeSpec, row: PipelineRow, probe: _GateProbe) -> tuple[str, ...] | None:
    """The connections the gate sends the row to, none when the row fails its condition, and None when that is not known."""
    if probe.amplifies:
        return None
    try:
        label, failure = probe.evaluate(row)
    except MemoryError:
        return None
    if failure == "unexpected_error":
        return None
    target = _configured_gate_target(gate, label)
    if target is None:
        # The gate counts a result that names no route as a failed condition.
        return ()
    return tuple(gate.fork_to or ()) if target == "fork" else (target,)


@dataclass(frozen=True, slots=True)
class _DeclaredConcreteFields:
    """One component's concretely-typed declared input fields, or an abstention.

    ``schema_unparseable`` carries the Tier-3 parse outcome STRUCTURALLY rather
    than collapsing it into an empty ``fields`` tuple: "this component declares
    no concretely-typed field" and "this component's schema block could not be
    parsed at all" are different facts, and only the first is evidence about
    the pipeline. Conflating them would make the detector's abstention
    invisible to its own tests.
    """

    fields: tuple[FieldDefinition, ...]
    schema_unparseable: bool

    @property
    def abstains(self) -> bool:
        return self.schema_unparseable or not self.fields


def _declared_input_type_diagnostics_for_observed_csv(
    state: CompositionState,
    source_name: str,
    walks: _ProofWalks,
    *,
    blob_id: str,
    inferred_types: Mapping[str, str] | None,
    rows: tuple[PipelineRow, ...],
) -> list[ProofDiagnosticPayload]:
    """Check declared transform and output inputs against runtime CSV names."""
    diagnostics: list[ProofDiagnosticPayload] = []

    def _declared_concrete_fields(options: Mapping[str, Any], *, owner: str) -> _DeclaredConcreteFields:
        # ``options`` is composer/user-authored config re-read from persisted
        # session state — Tier-3 origin. A malformed schema block is
        # recoverable external input owned by the contract-config validation
        # rules, so this proof arm abstains rather than double-reporting — and
        # records that abstention in the returned value instead of returning a
        # bare empty tuple that reads identically to "nothing declared".
        try:
            schema_config = get_raw_schema_config(options, owner=owner)
        except ValueError:
            return _DeclaredConcreteFields(fields=(), schema_unparseable=True)
        if schema_config is None or not schema_config.fields:
            return _DeclaredConcreteFields(fields=(), schema_unparseable=False)
        return _DeclaredConcreteFields(
            fields=tuple(
                field_def
                for field_def in schema_config.fields
                if field_def.field_type not in ("str", "any") and rows[0].contract.find_field(field_def.name) is not None
            ),
            schema_unparseable=False,
        )

    def _mismatch_diagnostic(
        *,
        component_kind: Literal["Transform", "Output"],
        component_id: str,
        plugin: str | None,
        field_def: FieldDefinition,
        severity: Literal["blocking", "warning"],
    ) -> ProofDiagnosticPayload:
        observed: ProofEvidencePayload = {
            "source": "blob",
            "blob_id": blob_id,
            "plugin": plugin,
            "field": field_def.name,
            "declared_type": field_def.field_type,
            "observed_type": "str",
            "inferred_sample_type": _sample_type(rows[0], field_def.name, inferred_types),
            "source_runtime_type": "str",
            "source_schema_mode": "observed",
        }
        evidence: ProofEvidencePayload = (
            {**observed, "output_name": component_id} if component_kind == "Output" else {**observed, "node_id": component_id}
        )
        emit = _blocking_diagnostic if severity == "blocking" else _warning_diagnostic
        return emit(
            code="declared_input_type_mismatch_against_source_schema",
            message=(
                f"{component_kind} '{component_id}' ({plugin}) declares input field "
                f"'{field_def.name}' as {field_def.field_type}. Observed CSV source values are strings."
                + (
                    _UNCHANGED_ROWS_WARNING
                    if severity == "warning"
                    else f" '{field_def.name}' arrives as str, so each row that arrives fails this consumer's input validation at runtime."
                )
            ),
            suggested_repair=(
                "Patch the SOURCE schema to declare the field with the intended type "
                f"(for example schema.mode='flexible' with schema.fields including "
                f"{field_def.name}: {field_def.field_type} — the source coerces values at "
                "ingestion), or insert a type_coerce node upstream with a conversions "
                f"entry converting {field_def.name} to {field_def.field_type}, or declare "
                f"the field as {field_def.name}: str on this consumer if string values are "
                "acceptable. The consumed field's schema declaration must admit its arriving value; "
                "a type_coerce conversion determines its output type. A newly created value_transform target "
                "can separately have an authored or provable output type."
            ),
            evidence_locator=evidence,
        )

    reachable = walks.connections(source_name)
    consumers = [
        ("Transform", node.id, node.input, node.plugin, node.options)
        for node in state.nodes
        if node.node_type == "transform" and node.input in reachable
    ]
    consumers.extend(
        ("Output", output.name, output.name, output.plugin, output.options) for output in state.outputs if output.name in reachable
    )
    for kind, name, connection, plugin, options in consumers:
        step = kind == "Transform"
        declared = _declared_concrete_fields(options, owner=f"node:{name}" if step else f"output:{name}")
        if declared.abstains:
            continue
        for field_def in declared.fields:
            walks.budget.spend()
            severity = _csv_field_severity(walks, connection, source_name=source_name, field_name=field_def.name)
            if severity is not None:
                diagnostics.append(
                    _mismatch_diagnostic(
                        component_kind="Transform" if step else "Output",
                        component_id=name,
                        plugin=plugin,
                        field_def=field_def,
                        severity=severity,
                    )
                )
    return diagnostics


MISSING_SOURCE_FILE_REPAIR: Final = "Upload the file, then connect it."


def missing_source_file_message(source_name: str) -> str:
    return f"Source '{source_name}' is missing its file. Upload it again, then ask Composer to connect it to '{source_name}'."


def _compute_proof_diagnostics_for_source(
    state: CompositionState,
    *,
    walks: _ProofWalks,
    source_name: str,
    source: SourceSpec,
    blob_id: str,
    blob_resolver: Callable[[str], ResolvedProofBlob | UnresolvedClaimedProofBlob | None],
    declared_input_type_budget: _DeclaredInputTypeProofBudget,
) -> list[ProofDiagnosticPayload]:
    """Check one verified prefix for header, schema, gate and consumer findings.

    A source's own header check is independent of the shared CSV work budget.
    Route mismatches and typed consumers share the verdict for the whole run.
    """
    diagnostics: list[ProofDiagnosticPayload] = []

    resolved_blob = blob_resolver(blob_id)
    if type(resolved_blob) is UnresolvedClaimedProofBlob and resolved_blob.missing:
        return [
            _blocking_diagnostic(
                code="source_blob_unavailable",
                message=missing_source_file_message(source_name),
                suggested_repair=MISSING_SOURCE_FILE_REPAIR,
                evidence_locator={"source": "blob", "blob_id": blob_id},
            )
        ]
    if resolved_blob is None or type(resolved_blob) is UnresolvedClaimedProofBlob:
        return [
            _blocking_diagnostic(
                code="source_blob_unavailable",
                message="The claimed source content could not be verified as ready for this request.",
                suggested_repair=(
                    "Inspect the intended artifact through authenticated blob discovery and resolve its availability before retrying. "
                    "Retain the intended binding; do not fabricate or assume empty source content."
                ),
                evidence_locator={"source": "blob", "blob_id": blob_id},
            )
        ]
    if type(resolved_blob) is not ResolvedProofBlob:
        raise TypeError("Source proof resolver returned an unowned evidence type")
    blob = resolved_blob.metadata
    # ``blob`` is a BlobToolRecord (TypedDict produced by
    # ``_blob_row_to_tool_dict`` from a validated blobs row). Direct
    # subscript access is mandatory — a missing key is a Tier-1
    # contract violation in our own dict shape, not external data.
    if blob["status"] != "ready":
        raise AuditIntegrityError("Resolved source proof evidence is not ready")
    content = resolved_blob.verified_prefix
    total_size_bytes = resolved_blob.total_size_bytes

    def unconfigured_facts() -> SourceInspectionFacts:
        return inspect_blob_content(
            content=content,
            filename=blob["filename"],
            mime_type=blob["mime_type"],
            content_hash=blob["content_hash"],
            total_size_bytes=total_size_bytes,
        )

    json_inspection: ConfiguredJsonInspection | None = None
    if source.plugin == "text":
        facts = inspect_text_source_content(
            content=content,
            filename=blob["filename"],
            mime_type=blob["mime_type"],
            content_hash=blob["content_hash"],
            total_size_bytes=total_size_bytes,
        )
    elif source.plugin == "csv":
        if "delimiter" in source.options and is_inline_content_reference(deep_thaw(source.options["delimiter"])):
            return [
                _blocking_diagnostic(
                    code="csv_source_field_resolution_error",
                    message="A CSV delimiter cannot come from a file.",
                    suggested_repair="Write the character into the source options.",
                    evidence_locator={"source": "blob", "blob_id": blob_id},
                )
            ]
        # Parse the persisted options inside the same error boundary as the header.
        # Key by the exact options so different readings of one blob stay separate.
        try:
            csv_key = blob_id, json.dumps(deep_thaw(source.options), sort_keys=True)
            if csv_key not in walks.inspections:
                walks.inspections[csv_key] = inspect_csv_source_content(
                    content=content,
                    filename=blob["filename"],
                    mime_type=blob["mime_type"],
                    columns=_csv_source_columns(source.options),
                    delimiter=_csv_source_delimiter(source.options),
                    skip_rows=_csv_source_skip_rows(source.options),
                    content_hash=blob["content_hash"],
                    total_size_bytes=total_size_bytes,
                    encoding=_csv_source_encoding(source),
                )
            facts = walks.inspections[csv_key]
        except ValueError as exc:
            return [_csv_source_field_resolution_error_diagnostic(blob_id=blob_id, facts=unconfigured_facts(), exc=exc)]

    elif source.plugin == "json":
        try:
            json_config = JSONSourceConfig.from_dict(
                {
                    **deep_thaw(_source_options_for_prevalidation(source.options)),
                    "on_validation_failure": source.on_validation_failure,
                }
            )
            json_inspection = inspect_json_source_content(
                content=content,
                filename=blob["filename"],
                mime_type=blob["mime_type"],
                config=json_config,
                total_size_bytes=total_size_bytes,
                content_hash=blob["content_hash"],
            )
            facts = json_inspection.facts
        except (PluginConfigError, ValueError) as exc:
            diagnostics.append(
                _blocking_diagnostic(
                    code="source_inspection_failed",
                    message="Configured JSON source inspection failed; source options cannot support runtime record selection and field resolution.",
                    suggested_repair="Correct JSON format, data_key, encoding, field_mapping and schema options using get_plugin_schema, then preview again.",
                    evidence_locator={
                        "source": "blob",
                        "blob_id": str(blob_id),
                        "source_plugin": source.plugin,
                        "error_class": type(exc).__name__,
                    },
                )
            )
            return diagnostics

    else:
        facts = unconfigured_facts()

    # The source resolves its columns before it reads a row, whatever its schema says.
    field_mapping: dict[str, str] | None = None
    field_resolution_failed = False
    if source.plugin == "csv":
        try:
            field_mapping = _csv_source_field_mapping(source.options)
            headers = runtime_resolved_observed_headers(facts, field_mapping=field_mapping)
        except ValueError as exc:
            diagnostics.append(_csv_source_field_resolution_error_diagnostic(blob_id=blob_id, facts=facts, exc=exc))
            field_resolution_failed = True

    multiple = len(walks.sources) > 1
    destination = source.on_validation_failure

    def report_rejection(finding: ProofDiagnosticPayload) -> None:
        if multiple and destination == "discard":
            walks.stopped_sources[source_name] = len(diagnostics), [finding]
        elif multiple and destination in walks.sinks:
            diagnostics.extend(_with_run_verdict([finding], "This source sends every row to its rejection output"))
        else:
            diagnostics.append(finding)

    # 1. Fixed CSV schema omits observed columns + discard => silent all-row drop.
    if facts.source_kind in {"csv", "json", "jsonl"}:
        # ``source.options`` is composer/user-authored configuration re-read
        # from persisted session state — Tier-3 origin, not Tier-1. We authored
        # the container (``SourceSpec`` / the options Mapping) and the schema
        # that validated it at load time, but the *values* were authored by the
        # operator or the composer LLM. Persistence does not promote that to
        # Tier-1: the store is mutable (hand-edits, stale restore) and the
        # validating contract can drift between write and read, so re-reading it
        # here is a FRESH Tier-3 boundary, not a Tier-1 invariant check. A
        # ``ValueError`` from ``get_raw_schema_config`` is therefore recoverable
        # bad external-origin input — exactly like a malformed source row — and
        # is caught and turned into a per-blob blocking diagnostic
        # (quarantine-equivalent: record what we found, skip the dependent
        # schema-mismatch analysis for this blob) rather than being allowed to
        # escape and crash the preview_pipeline tool. This mirrors the
        # ``_csv_source_field_mapping`` try/except above. The ``derive_*_risk``
        # checks take the parsed fields of the ``SchemaConfig`` it returns.
        try:
            schema_config = get_raw_schema_config(source.options, owner=f"source:{source.plugin}")
        except ValueError as exc:
            diagnostics.append(
                _csv_source_schema_config_error_diagnostic(
                    blob_id=blob_id,
                    facts=facts,
                    exc=exc,
                )
            )
            # Parse failed and the diagnostic is the record. Fall through with a
            # ``None`` schema_config so the existing ``is not None`` guard skips
            # the schema-mismatch analysis for this blob, mirroring how
            # ``field_resolution_failed`` short-circuits dependent work below.
            schema_config = None
        if schema_config is not None and schema_config.mode in {"fixed", "flexible"}:
            declared = schema_config.fields or ()
            missing_declared: tuple[str, ...] = ()
            if not field_resolution_failed and source.plugin == "csv":
                missing_declared = derive_required_header_mismatch_risk(facts, declared, field_mapping=field_mapping)
                if multiple and missing_declared:
                    resolution = dict(zip(facts.observed_headers or (), headers, strict=True))
                    try:
                        columns = _csv_source_columns(source.options)
                        check_declared_fields_reachable(missing_declared, columns=columns, field_mapping=field_mapping)
                        contract = create_contract_from_config(schema_config, field_resolution=resolution)
                        ContractBuilder(contract).refuse_uninferable_width(headers, subject="CSV header")
                    except ValueError as exc:
                        return [_csv_source_field_resolution_error_diagnostic(blob_id=blob_id, facts=facts, exc=exc)]
            effect = "This source discards every row." if destination == "discard" else "Every row of this source fails validation."
            if missing_declared and (multiple or destination == "discard"):
                if not multiple:
                    effect = "Every row will fail validation; with on_validation_failure='discard', the run will terminate empty."
                observed_header_count = len(facts.observed_headers or ())
                report_rejection(
                    _blocking_diagnostic(
                        code="csv_source_blob_header_mismatch",
                        message=(
                            f"CSV source declares required field(s) {list(missing_declared)} "
                            f"but the bound blob's parsed header has {observed_header_count} column(s) "
                            "missing these required field names. Header values are redacted because "
                            "headerless CSV input can make the first data row look like headers. "
                            f"{effect} Either prepend a header row containing the declared field names or set "
                            "source options.columns to those names for headerless CSV input."
                        ),
                        suggested_repair=(
                            "For headered CSV, update the blob so line 1 contains the declared "
                            "schema field names. For headerless CSV, patch_source_options with "
                            "`columns` set to the declared field names, then re-run preview_pipeline. "
                            "Use the source schema's carried names, then preview the same pipeline."
                        ),
                        evidence_locator={
                            "source": "blob",
                            "blob_id": str(blob_id),
                            "declared_required_fields": list(missing_declared),
                            "observed_header_count": observed_header_count,
                            "observed_headers_redacted": True,
                            "source_plugin": source.plugin,
                        },
                    )
                )
            elif schema_config.mode == "fixed" and not field_resolution_failed:
                missing: tuple[str, ...] = ()
                if source.plugin == "csv":
                    missing = derive_extra_column_risk(facts, declared, field_mapping=field_mapping)
                    if missing and (multiple or destination == "discard"):
                        if not multiple:
                            effect = (
                                "Combined with on_validation_failure='discard', every row will be dropped because "
                                "each contains an undeclared column."
                            )
                        report_rejection(
                            _blocking_diagnostic(
                                code="csv_fixed_schema_omits_observed_columns",
                                message=(
                                    f"Source schema is mode=fixed but {len(missing)} observed column(s) "
                                    f"are not declared in schema.fields. {effect} (Observed and missing column "
                                    "values are withheld: an observed-mode or headerless CSV can make a "
                                    "data row look like column headers.)"
                                ),
                                suggested_repair=(
                                    "patch_source_options with schema.mode='flexible' to accept extra "
                                    "columns, OR add the missing columns to schema.fields, OR set "
                                    "on_validation_failure to a configured output for inspection."
                                ),
                                evidence_locator={
                                    "source": "blob",
                                    "blob_id": str(blob_id),
                                    "missing_column_count": len(missing),
                                    "observed_column_count": len(facts.observed_headers or ()),
                                    "observed_columns_redacted": True,
                                },
                            )
                        )
                elif json_inspection is not None:
                    declared_names = {field.name for field in schema_config.fields or ()}
                    extra_rows = [fields for fields in json_inspection.row_fields if fields is not None and set(fields) - declared_names]
                    if extra_rows and source.on_validation_failure == "discard":
                        if json_inspection.all_rows_inspected and len(extra_rows) == len(json_inspection.row_fields):
                            report_rejection(
                                _blocking_diagnostic(
                                    code="csv_fixed_schema_omits_observed_columns",
                                    message=(
                                        "Every selected JSON record contains undeclared fields; mode=fixed with "
                                        "on_validation_failure='discard' will drop every row. All selected records were inspected."
                                    ),
                                    suggested_repair="Declare the carried JSON fields or use schema.mode='flexible', then preview again.",
                                    evidence_locator={
                                        "source": "blob",
                                        "blob_id": str(blob_id),
                                        "selected_record_count": len(extra_rows),
                                        "all_rows_inspected": True,
                                    },
                                )
                            )
                        else:
                            diagnostics.append(
                                {
                                    "code": "json_fixed_schema_sample_omits_fields",
                                    "severity": "warning",
                                    "message": "Some sampled JSON records contain undeclared fields and will be discarded; the sample does not prove every row will be lost.",
                                    "suggested_repair": "Inspect the configured record selection and declare its carried fields or use schema.mode='flexible'.",
                                    "evidence_locator": {
                                        "source": "blob",
                                        "blob_id": str(blob_id),
                                        "sample_extra_record_count": len(extra_rows),
                                        "all_rows_inspected": json_inspection.all_rows_inspected,
                                    },
                                }
                            )

    if source.plugin == "csv" and not declared_input_type_budget.exhausted and _source_schema_mode(source) == "observed":
        walks.budget = declared_input_type_budget
        sample_key = (*csv_key, source.on_validation_failure)
        if sample_key not in walks.samples:
            walks.samples[sample_key] = sample_csv_source(source, content=content, total_size_bytes=total_size_bytes)
        sample = walks.samples[sample_key]
        if rows := sample.rows:
            try:
                findings: list[ProofDiagnosticPayload] = []
                diagnostics.extend(
                    _gate_expression_type_diagnostics_for_observed_csv(
                        state, source_name, walks, blob_id=blob_id, rows=rows, route_findings=findings
                    )
                )
                findings.extend(
                    _numeric_aggregation_diagnostics_for_observed_csv(
                        state,
                        source_name,
                        walks,
                        blob_id=blob_id,
                        rows=rows,
                        inferred_types=facts.inferred_types,
                    )
                )
                findings.extend(
                    _declared_input_type_diagnostics_for_observed_csv(
                        state,
                        source_name,
                        walks,
                        blob_id=blob_id,
                        rows=rows,
                        inferred_types=facts.inferred_types,
                    )
                )
                diagnostics.extend(
                    _check_source_delivery(findings, walks=walks, source_name=source_name, sample=sample, position=len(diagnostics))
                )
            except _ProofLimit:
                # No verdict from a partial walk. Independent header findings still stand.
                declared_input_type_budget.exhausted = True

    # 3. Warn about links in text when no compatible HTTP fetcher is downstream.
    #    Each line is valid text. Only the request tells us whether to fetch the page.
    if facts.source_kind == "text" and facts.url_candidates:
        fetch_transform_names = http_fetch_transform_names()
        downstream_nodes = _runtime_nodes_downstream_of_connection(source.on_success, state.nodes)
        if not any(node.plugin in fetch_transform_names for node in downstream_nodes):
            url_candidate_count = len(facts.url_candidates)
            link_word = "link" if url_candidate_count == 1 else "links"
            diagnostics.append(
                {
                    "code": "text_source_url_without_web_scrape",
                    "severity": "warning",
                    "message": (
                        f"The text source contains {url_candidate_count} possible {link_word} and no compatible HTTP fetch transform. "
                        "If the request needs the page, add one; otherwise change nothing."
                    ),
                    "suggested_repair": (
                        "If the request needs the content of the page, discover an available compatible HTTP fetch transform, "
                        "wire its input to this source's on_success connection, configure its URL field, and route the source "
                        "through it. If the link is only part of the text, change nothing."
                    ),
                    "evidence_locator": {
                        "source": "blob",
                        "blob_id": str(blob_id),
                        "url_candidate_count": url_candidate_count,
                    },
                }
            )

    # 4. Surface inspection warnings as info-severity diagnostics so the model
    #    sees them in the same array as blocking issues. These are *advisory*
    #    only — the model can ignore them if the operator's intent justifies.
    #
    #    Definite normalization failures and ``csv_duplicate_headers`` are
    #    promoted to blocking. Duplicate
    #    headers cause silent column collapse in csv.DictReader (last-write-
    #    wins) and similar libraries, fabricating a single column from multiple
    #    source columns. That is a Tier-1 audit-integrity violation — the
    #    audit trail would silently contain data that "looks single-column"
    #    when the source had two — and must force the repair loop, not pass
    #    through as advisory. A genuine header row must be corrected and
    #    re-uploaded. Explicit unique ``columns`` are a valid alternative only
    #    when the repeated first row is data from a genuinely headerless file.
    for warning in facts.warnings:
        if source.plugin == "csv" and warning.startswith("csv_duplicate_headers:"):
            # Do not relay the warning verbatim. ``facts`` comes from bounded
            # source bytes, and a malformed/headerless CSV can make its first
            # data row look like headers. Recompute only structural facts at
            # this final model-visible boundary so even a future inspection-
            # warning regression cannot expose raw header/cell values here.
            observed_headers = facts.observed_headers or ()
            header_counts = Counter(observed_headers)
            duplicate_values = {name for name, count in header_counts.items() if count > 1}
            duplicate_positions = [index for index, name in enumerate(observed_headers, start=1) if name in duplicate_values]
            diagnostics.append(
                _blocking_diagnostic(
                    code="csv_duplicate_headers",
                    message=(
                        f"CSV source has {len(duplicate_values)} duplicate header value "
                        f"class(es) across {len(duplicate_positions)} duplicate column "
                        f"position(s) out of {len(observed_headers)} total columns. Header "
                        "values are redacted because malformed or headerless CSV input can "
                        "make row content look like headers. Downstream consumers may "
                        "silently collapse these columns."
                    ),
                    suggested_repair=(
                        "For a genuine header row, correct the source file so every "
                        "physical header is unique, then re-upload and re-bind the "
                        "replacement blob. If the file is genuinely headerless and "
                        "the repeated first row is data rather than headers, declare "
                        "explicit unique `columns` in the source options, then re-run "
                        "preview_pipeline."
                    ),
                    evidence_locator={
                        "source": "blob",
                        "blob_id": str(blob_id),
                        "observed_header_count": len(observed_headers),
                        "duplicate_header_class_count": len(duplicate_values),
                        "duplicate_header_column_count": len(duplicate_positions),
                        "duplicate_header_positions": duplicate_positions,
                        "header_values_redacted": True,
                    },
                )
            )
            continue
        if source.plugin == "csv" and warning.startswith("csv_field_normalization_failed:"):
            diagnostics.append(
                _blocking_diagnostic(
                    code="csv_source_field_resolution_error",
                    message=(
                        "CSV source headers cannot produce unique, nonempty runtime field names. "
                        "CSVSource would reject this header before processing data rows, so "
                        "preview_pipeline is blocking it for repair. Observed header values "
                        "and inspection warning details are withheld because malformed or "
                        "headerless CSV can make row content look like headers."
                    ),
                    suggested_repair=(
                        "Correct the source file so every physical header normalizes to a "
                        "unique, nonempty field name, then re-upload and re-bind the replacement "
                        "blob. For genuinely headerless input, declare explicit unique `columns`, "
                        "then re-run preview_pipeline."
                    ),
                    evidence_locator={
                        "source": "blob",
                        "blob_id": str(blob_id),
                        "observed_header_count": len(facts.observed_headers or ()),
                        "observed_headers_redacted": True,
                    },
                )
            )
            continue
        diagnostics.append(
            {
                "code": "source_inspection_warning",
                "severity": "info",
                "message": _without_row_text(warning),
                "suggested_repair": None,
                "evidence_locator": {"source": "blob", "blob_id": str(blob_id)},
            }
        )

    return diagnostics


def _without_row_text(warning: str) -> str:
    """The two warnings that name a JSON field, without the name: it comes from the rows. inspect_source shows it."""
    if warning.endswith(NESTED_FIELD_WARNING):
        return f"A source field {NESTED_FIELD_WARNING}"
    problem, duplicate, _key = warning.partition(DUPLICATE_JSON_KEY)
    return f"{problem}an object names the same key twice; inspect_source shows which" if duplicate else warning


def _with_listed_type_findings(diagnostics: list[ProofDiagnosticPayload]) -> list[ProofDiagnosticPayload]:
    """Shorten the list of type findings after the verdict, those that refuse the pipeline first, and say how many are left out."""
    found = [index for index, diagnostic in enumerate(diagnostics) if diagnostic["code"] in _TYPE_FINDING_CODES]
    if len(found) <= _MAX_LISTED_TYPE_FINDINGS:
        return diagnostics

    def priority(index: int) -> tuple[bool, str, str, str, str]:
        item = diagnostics[index]
        place = item["evidence_locator"]
        kind, name = ("node_id", place["node_id"]) if "node_id" in place else ("output_name", place["output_name"])
        field = place["field"]
        if field is None:
            raise FrameworkBugError("A type finding must identify the consumer field")
        return item["severity"] != "blocking", kind, name, field, place["source_name"]

    # Choose by identity, then report in the pipeline's order.
    found.sort(key=priority)
    first: dict[tuple[str, str], int] = {}
    for index in found:
        warning, kind, name, _, _ = priority(index)
        if warning:
            break
        first.setdefault((kind, name), index)
    keep = set(first.values())
    for index in found:
        if len(keep) >= _MAX_LISTED_TYPE_FINDINGS:
            break
        keep.add(index)
    left_out = set(found) - keep
    if not left_out:
        return diagnostics
    last = max(keep)
    note = f" Further findings of this kind, not listed: {len(left_out)}."
    return [
        {**diagnostic, "message": diagnostic["message"] + note} if index == last else diagnostic
        for index, diagnostic in enumerate(diagnostics)
        if index not in left_out
    ]


def _attribute_proof_diagnostic_to_source(
    diagnostic: ProofDiagnosticPayload,
    *,
    source_name: str,
) -> ProofDiagnosticPayload:
    """Attach the authored source identity to one detector-owned diagnostic."""
    return {
        **diagnostic,
        "evidence_locator": {**diagnostic["evidence_locator"], "source_name": source_name},
    }


def compute_proof_diagnostics(
    state: CompositionState,
    *,
    context: ComposerProofContext | _AuthoritativeProofContext | None,
) -> ProofNotApplicable | ProofEvaluated | ProofUnavailable:
    """Inspect every blob-backed source within the authored-source proof cap.

    Each source gets an independent custody resolution and bounded 8 KiB
    inspection. Pipelines above the explicit cap block deterministically rather
    than silently marking a partially inspected topology as proof-passed.
    Composer supplies its complete fenced reader context; execution supplies
    the nominal context captured by its authoritative BlobService factory.
    """
    if context is not None and type(context) not in (ComposerProofContext, _AuthoritativeProofContext):
        raise TypeError("Source proof requires an owned proof context or explicit absence")
    blob_sources = _admit_source_proof_claims(state)
    if not blob_sources:
        return ProofNotApplicable()

    if len(blob_sources) > _MAX_PROOF_BLOB_SOURCES:
        return ProofEvaluated(
            (
                _blocking_diagnostic(
                    code="source_inspection_failed",
                    message=(
                        f"Pipeline has {len(blob_sources)} blob-backed sources, exceeding the bounded proof "
                        f"limit of {_MAX_PROOF_BLOB_SOURCES}; no partial proof was admitted."
                    ),
                    suggested_repair=(
                        f"Reduce the pipeline to at most {_MAX_PROOF_BLOB_SOURCES} blob-backed sources or partition "
                        "it into separately validated pipelines, then re-run preview_pipeline."
                    ),
                    evidence_locator={
                        "source": "pipeline",
                        "blob_source_count": len(blob_sources),
                        "max_blob_sources": _MAX_PROOF_BLOB_SOURCES,
                    },
                ),
            )
        )
    if context is None:
        return ProofUnavailable(
            tuple(
                _attribute_proof_diagnostic_to_source(
                    _blocking_diagnostic(
                        code="source_blob_unavailable",
                        message="Authenticated source-proof context is unavailable for this request; source content was not verified.",
                        suggested_repair=(
                            "Restore the authenticated session and storage context before retrying. "
                            "Retain the intended source binding; do not rewrite the graph to supply missing infrastructure."
                        ),
                        evidence_locator={"source": "blob", "blob_id": blob_id},
                    ),
                    source_name=source_name,
                )
                for source_name, _source, blob_id in blob_sources
            )
        )
    effective_resolver: Callable[[str], ResolvedProofBlob | UnresolvedClaimedProofBlob | None]
    if type(context) is ComposerProofContext:

        def _resolve_from_composer_store(resolved_blob_id: str) -> ResolvedProofBlob | None:
            # Row + bytes observed as ONE version under the session custody
            # lock — an unlocked read racing update_blob's in-transaction
            # file swap would escalate a false BlobIntegrityError
            # (elspeth-3d1d1fcb6c).
            metadata, content = _locked_read_ready_blob(
                context.session_engine,
                context.session_id,
                resolved_blob_id,
                data_dir=context.data_dir,
                session_operation_context=context.operation,
                session_operation_authority=context.authority,
            )
            if metadata is None or content is None:
                return None
            stored_hash = metadata["content_hash"]
            if stored_hash is None:
                raise AuditIntegrityError("ready proof blob has null content_hash")
            return ResolvedProofBlob(
                metadata=metadata,
                verified_prefix=content[: 8 * 1024],
                verified_content_hash=stored_hash,
                total_size_bytes=len(content),
            )

        effective_resolver = _resolve_from_composer_store
    else:
        effective_resolver = context.resolve

    uncached_resolver = effective_resolver
    resolved_by_blob_id: dict[str, ResolvedProofBlob | UnresolvedClaimedProofBlob | None] = {}

    def _memoized_resolver(resolved_blob_id: str) -> ResolvedProofBlob | UnresolvedClaimedProofBlob | None:
        if resolved_blob_id not in resolved_by_blob_id:
            resolved_by_blob_id[resolved_blob_id] = uncached_resolver(resolved_blob_id)
        return resolved_by_blob_id[resolved_blob_id]

    diagnostics: list[ProofDiagnosticPayload] = []
    walks = _ProofWalks(state)
    declared_input_type_budget = walks.budget
    by_source: dict[str, list[ProofDiagnosticPayload]] = {}
    for source_name, source, blob_id in blob_sources:
        by_source[source_name] = _compute_proof_diagnostics_for_source(
            state,
            walks=walks,
            source_name=source_name,
            source=source,
            blob_id=blob_id,
            blob_resolver=_memoized_resolver,
            declared_input_type_budget=declared_input_type_budget,
        )
    all_stopped = walks.stopped_sources.keys() == state.sources.keys()
    # Restore each deferred group in place before attribution and the diagnostic display limit.
    for source_name, source_diagnostics in by_source.items():
        if source_name in walks.stopped_sources:
            position, findings = walks.stopped_sources[source_name]
            reason = None if all_stopped else "Another source may still deliver rows"
            if declared_input_type_budget.exhausted and _source_schema_mode(state.sources[source_name]) == "observed":
                reason = "The CSV check reached its work limit"
            source_diagnostics[position:position] = _with_run_verdict(findings, reason, scope="any source")
        diagnostics.extend(_attribute_proof_diagnostic_to_source(diagnostic, source_name=source_name) for diagnostic in source_diagnostics)
    diagnostics = _with_listed_type_findings(diagnostics)
    if declared_input_type_budget.exhausted:
        diagnostics.append(
            {
                "code": "source_inspection_warning",
                "severity": "info",
                "message": (
                    "The CSV check reached its work limit. Some gate conditions, paths and input types were not checked. "
                    "This does not stop the run."
                ),
                "suggested_repair": None,
                "evidence_locator": {"source": "pipeline", "max_declared_input_type_checks": _MAX_DECLARED_INPUT_TYPE_PROOF_CHECKS},
            }
        )
    if any(d["code"] == "source_blob_unavailable" and d["severity"] == "blocking" for d in diagnostics):
        return ProofUnavailable(tuple(diagnostics))
    return ProofEvaluated(tuple(diagnostics))


def _runtime_preflight_not_run_error() -> ValidationEntryDict:
    """Build the marker naming an un-run Stage 2 in a preview's error channel.

    A fresh dict per call: the entry is handed to the caller inside
    ``data["preview_errors"]``, so a shared module constant would let one
    consumer's mutation leak into every later preview.

    Deliberately NOT registered in ``_CLOSED_VALIDATION_ERROR_CODES`` — that
    tuple is a claim about the codes the planner's redacted repair feedback
    can carry, and this marker is not on that path. Its own message therefore
    has to carry the repair.
    """
    return ValidationEntryDict(
        component="pipeline",
        message=(
            "The runtime preflight stage did not run for this preview, so this pipeline has not been "
            "checked against the real engine at all (path allowlist, plugin instantiation, graph "
            "structure, schema compatibility, secret refs, policy gates). preview_is_valid is false because "
            "no verdict on those checks exists, not because one of them failed. This is a server wiring "
            "omission, not a defect in the pipeline: do not rewrite the pipeline to try to clear it — "
            "report that preview_pipeline returned runtime_preflight_not_run."
        ),
        severity="high",
        error_code="runtime_preflight_not_run",
    )


def _structural_preview_block(state: CompositionState, tolerant_result: ValidationResult) -> StructuralPreviewPayload:
    """Project the interpretation-tolerant preflight into an advisory block.

    While an interpretation review is pending, the strict Stage-2 ledger
    fails at ``review_interpretations`` and stamps every later stage —
    graph structure included — ``SKIPPED_AFTER_FAILURE``, so a mid-loop
    preview shows authoring-green plus a review-pending note while an
    edge-contract violation stays invisible until completion
    (elspeth-229e9e8195). This block surfaces the tolerant re-validation's
    findings during authoring, while the defect is still cheap to fix.

    A bounded PROJECTION, never a second full ``ValidationResult`` dump:
    the preview result rides the append-only planner conversation against
    the hard request-bytes cap, so only the failing checks and errors are
    carried. ``SKIPPED_AFTER_FAILURE`` stamps are derived noise (the stage
    that failed is already in the projection) and are dropped.

    ``masking_applied`` is the soundness discriminator: tolerant masking
    substitutes placeholder text for pending interpretation sites, which
    can produce findings in BOTH directions (a false red at plugin
    instantiation, a false green past it). ``materialize_state_for_authoring``
    returns the IDENTICAL state object when substitution was a no-op, and
    in that case the findings were computed against the exact authored
    bytes — as reliable as a strict run.
    """
    masking_applied = materialize_state_for_authoring(state) is not state
    failing_checks = [
        StructuralCheckPayload(
            name=check.name,
            detail=check.detail,
            outcome_code=check.outcome_code,
            affected_nodes=list(check.affected_nodes),
        )
        for check in tolerant_result.checks
        if not check.passed and check.outcome_code != CHECK_OUTCOME_SKIPPED_AFTER_FAILURE
    ]
    errors = [
        StructuralErrorPayload(
            component_id=error.component_id,
            component_type=error.component_type,
            message=error.message,
            suggestion=error.suggestion,
            error_code=error.error_code,
        )
        for error in tolerant_result.errors
    ]
    confidence: Literal["equivalent", "provisional"]
    if masking_applied:
        confidence = "provisional"
        note = (
            "These findings were computed with pending interpretation reviews masked by "
            "placeholder-substituted text, so a finding may be an artifact of the placeholder "
            "rather than of the authored pipeline. Report these findings instead of blindly "
            "repairing against them; re-check after the pending reviews resolve."
        )
    else:
        confidence = "equivalent"
        note = (
            "The pending interpretation review required no placeholder substitution, so these "
            "findings were computed against the exact authored pipeline and are as reliable as "
            "a strict preflight. Repair any finding below before completing."
        )
    return StructuralPreviewPayload(
        is_valid=tolerant_result.is_valid,
        confidence=confidence,
        masking_applied=masking_applied,
        failing_checks=failing_checks,
        errors=errors,
        note=note,
    )


def _execute_preview_pipeline(
    _validated: EmptyToolArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Preview pipeline configuration — dry-run validation with source summary.

    Three checks, each on its own surface: the authoring check rides on the
    envelope's own ``validation``; the runtime preflight (the caller-supplied
    callback) on the envelope's ``runtime_preflight``; the operator-input-aware
    proof against the observed source blob under ``data["proof_diagnostics"]``.
    ``data["preview_is_valid"]`` is their conjunct — any blocking
    ``proof_diagnostics`` entry makes it false even when authoring + runtime
    pass.

    ``data`` carries only what the preview stage itself produces: the
    conjunct, ``preview_errors`` (entries the preview stage mints — never a
    copy of the authoring errors, which the envelope already carries),
    ``edge_contracts`` (the one authoring fact the envelope does not carry),
    the proof diagnostics, and a read-only overview. Hoisting the authoring
    verdict here again put byte-twins of ``validation`` on the wire under a
    second name and made ``is_valid`` a homonym (elspeth-e405ad7cd2 R4).

    An un-run stage never rides the success side: with no runtime callback
    wired, ``preview_is_valid`` is false and ``preview_errors`` carries an
    explicit ``runtime_preflight_not_run`` entry naming the stage that did
    not run.
    """
    operation = context.session_operation_context
    if operation is not None:
        if type(operation) is not SessionOperationContext:
            raise AuditIntegrityError("Source proof requires the actual session operation context")
        if context.session_id is not None and operation.fence.session_id != context.session_id:
            raise AuditIntegrityError("Source proof context does not match the requested store")
    proof_context = (
        ComposerProofContext(
            context.session_engine,
            context.session_id,
            context.data_dir,
            operation,
            context.session_operation_authority,
        )
        if context.session_engine is not None
        and context.session_id is not None
        and context.data_dir is not None
        and operation is not None
        and context.session_operation_authority is not None
        else None
    )
    try:
        _admit_source_proof_claims(state)
    except MalformedSourceProofClaim as exc:
        return _saved_graph_rejection_result(
            state,
            exc.reason,
            error_code="source_blob_identity_invalid",
            rejected_component=source_producer_id(exc.source_name),
        )
    validation = context.catalog.validate_composition_state(state).validation
    _AUTHORING_VALIDATION_COUNTER.add(
        1,
        {"outcome": "valid" if validation.is_valid else "invalid"},
    )
    runtime_result = context.runtime_preflight(state) if context.runtime_preflight is not None else None
    # Wired only when the caller's strict Stage-2 verdict is handoff-shaped
    # (elspeth-229e9e8195). Additive advisory block: it never joins the
    # ``preview_is_valid`` conjunct below — folding tolerant findings into the
    # strict verdict would misreport a review-pending state as a validator
    # objection.
    structural_preview = (
        _structural_preview_block(state, context.structural_preflight(state)) if context.structural_preflight is not None else None
    )

    proof = compute_proof_diagnostics(state, context=proof_context)
    proof_diagnostics = () if type(proof) is ProofNotApplicable else proof.diagnostics
    has_blocking_proof = any(d["severity"] == "blocking" for d in proof_diagnostics)

    preview_is_valid = validation.is_valid
    preview_errors: list[ValidationEntryDict] = []
    if runtime_result is not None:
        preview_is_valid = preview_is_valid and runtime_result.is_valid
    else:
        # Three live callers wire Stage 2 for preview: the operator channel
        # precomputes it per call (tool_batch.py), the stdio MCP server wires
        # it at construction (d53fbee91), and the planner precomputes it per
        # request (service._planner_preview_preflight, elspeth-2ed41f0a4a).
        # The planner is the one caller that can legitimately leave it unwired
        # — it declines on a structurally empty pipeline (nothing to dry-run)
        # and on a preflight that itself failed (a planner request must not die
        # because Stage 2 broke) — so this branch is both that deliberate
        # decline and a wiring-omission tripwire for the other two. Either way
        # an un-run stage must not ride the success side of the conjunct: fail
        # closed and name the stage, because ``runtime_preflight: null`` alone
        # cannot tell a caller "not computed" apart from "nothing to report".
        preview_is_valid = False
        preview_errors.append(_runtime_preflight_not_run_error())
    if has_blocking_proof:
        preview_is_valid = False

    summary: dict[str, Any] = {
        "preview_is_valid": preview_is_valid,
        "preview_errors": preview_errors,
        "edge_contracts": [ec.to_dict() for ec in validation.edge_contracts],
        # No nested ``runtime_preflight`` copy: the same value rides on the
        # envelope's own ``runtime_preflight`` field (set below), and a
        # byte-identical twin under ``data`` was two keys the model had to be
        # taught were one (elspeth-e405ad7cd2, F9).
        "proof_diagnostics": proof_diagnostics,
        "sources": {
            name: {
                "plugin": source.plugin,
                "on_success": source.on_success,
                "has_schema_config": _source_options_have_schema(source.options),
            }
            for name, source in state.sources.items()
        },
        "node_count": len(state.nodes),
        "output_count": len(state.outputs),
        "nodes": [{"id": n.id, "node_type": n.node_type, "plugin": n.plugin} for n in state.nodes],
        "outputs": [{"name": o.name, "plugin": o.plugin} for o in state.outputs],
    }
    if structural_preview is not None:
        summary["structural_preview"] = structural_preview

    return ToolResult(
        success=True,
        updated_state=state,
        validation=validation,
        affected_nodes=(),
        data=summary,
        runtime_preflight=runtime_result,
    )


_PREVIEW_PIPELINE_DECLARATION = ToolDeclaration(
    name="preview_pipeline",
    response_contract=PREVIEW_PIPELINE_RESPONSE_CONTRACT,
    binding=bind_arguments(EmptyToolArgumentsModel, _execute_preview_pipeline, label="preview_pipeline arguments"),
    kind=ToolKind.DISCOVERY,
    description="Preview the current pipeline without executing it, checking observed CSV gates with schema or schema_config. The "
    "envelope's `validation` is the authoring check and `runtime_preflight` "
    "(top-level, when a runtime check ran) is the dry-run. `data` carries "
    "`preview_is_valid` (true only when the authoring check, the runtime "
    "check and the source proof all pass), `preview_errors` (entries only "
    "the preview stage produces, such as `runtime_preflight_not_run`), "
    "`edge_contracts` (one entry per producer->consumer pair that was "
    "checked, and a pair is checked only where the consumer REQUIRES "
    "fields — through `required_fields`, through a fixed/flexible schema's "
    "declared fields, or, "
    "for a sink, through an option naming the field it writes from — so an "
    "edge requiring none has no entry and an empty "
    "list is not proof of a satisfied contract: `from`, `to` which is "
    "`output:<name>` for a sink, the `producer_guarantees` and "
    "`consumer_requires` field names, the `missing_fields` between them, "
    "and `satisfied`), `proof_diagnostics` (never row data), "
    "`structural_preview` when present (an advisory re-check whose "
    "`is_valid` is not the verdict), and a read-only overview: `sources` "
    "(keyed by source name, each with `plugin`, `on_success` and "
    "`has_schema_config`), `nodes` (each with `id`, `node_type`, `plugin`), "
    "`outputs` (each with `name`, `plugin`), `node_count`, "
    "`output_count`.",
    json_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    cacheable=False,
)


def _execute_diff_pipeline(
    _validated: EmptyToolArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Compute a diff/change summary against a baseline state.

    The baseline is passed explicitly by the MCP server or web composer
    via ``context.baseline``. If no baseline is available, returns a
    validation refusal.

    Pre-computed current-state validation is threaded through
    ``context.current_validation`` so this handler avoids redundant
    recomputation when the caller already has the live ValidationSummary
    in hand.
    """
    baseline = context.baseline
    current_validation = context.current_validation
    if baseline is None:
        # A failure, not a success carrying an ``error`` key: ``error`` is a
        # failure-only key on every surface (elspeth-e405ad7cd2 D5). The
        # current version already rides the envelope's ``version``.
        rejection = _saved_graph_rejection_result(
            state,
            (
                "No baseline available. The comparison state was refused by the credential policy; saved revisions may still exist."
                if context.baseline_kind == "last_validated"
                else "No baseline available. This surface supplied no comparison state; saved revisions may still exist."
            ),
            error_code="diff_baseline_unavailable",
            rejected_component=None,
        )
        # This is a comparison failure, not a graph defect. Preserve the
        # catalog's standing verdict and findings, plus the refusal reason.
        # Stamp the snapshot we actually validated so dispatch retains it.
        validation = context.catalog.validate_composition_state(state).validation
        return replace(
            rejection,
            data={"error": "No comparison baseline is available.", "error_code": "diff_baseline_unavailable"},
            validation=replace(validation, errors=(rejection.validation.errors[0], *validation.errors)),
            _validation_snapshot_hash=context.plugin_snapshot.snapshot_hash,
        )

    baseline_validation = context.catalog.validate_composition_state(baseline).validation
    changes = diff_states(
        baseline,
        state,
        baseline_validation=baseline_validation,
        current_validation=current_validation,
        baseline_kind=context.baseline_kind,
    )
    return _discovery_result(state, changes)


_DIFF_PIPELINE_DECLARATION = ToolDeclaration(
    name="diff_pipeline",
    response_contract=DIFF_PIPELINE_RESPONSE_CONTRACT,
    binding=bind_arguments(EmptyToolArgumentsModel, _execute_diff_pipeline, label="diff_pipeline arguments"),
    kind=ToolKind.DISCOVERY,
    description="Compare by identity. Web uses the newest available validated baseline (`baseline_kind` "
    "`last_validated`), including a valid request start after edits, or falls back to `request_start`. "
    "Planner uses `request_start`. MCP compares from session creation or load without `baseline_kind`. "
    "With no edits yet this turn, `last_validated` compares with the validated version before the current one. "
    "With that history, a broken pipeline compares with its last validated version; a valid one with the previous validated version. "
    "Name `from_version` and envelope `version`: `version` is the working pipeline's number at this call. "
    "Give it as the compared version, not the user's final version. "
    "For `last_validated`, `from_version` is a validated milestone selectable in the version menu, which marks milestones; "
    "older history may be missing from the menu. "
    "If `total_changes` is 0, report no component or metadata differences from `from_version` "
    "(the validated baseline or request start as indicated). `order_changed` names reordered collections. "
    "Each counts toward `total_changes`. Reordering a merge's branches marks it `modified`. "
    "`data`: `from_version` (baseline), `sources_changed`, "
    "`metadata_changed`, `total_changes`, `warnings_introduced`, "
    "`warnings_resolved`, and per-collection `added` / `removed` / `modified` "
    "lists under `nodes`, `edges`, `outputs`, and — only when `sources_changed` — `sources`. "
    "Without a baseline, `validation.errors` starts with `diff_baseline_unavailable` and the failure gives `error` and `error_code` in `data`.",
    json_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    cacheable=False,
)


TOOLS_IN_MODULE: tuple[ToolDeclaration, ...] = (
    _GET_PLUGIN_SCHEMA_DECLARATION,
    _GET_EXPRESSION_GRAMMAR_DECLARATION,
    _EXPLAIN_VALIDATION_ERROR_DECLARATION,
    _GET_PLUGIN_ASSISTANCE_DECLARATION,
    _GET_AUDIT_INFO_DECLARATION,
    _LIST_MODELS_DECLARATION,
    _PREVIEW_PIPELINE_DECLARATION,
    _DIFF_PIPELINE_DECLARATION,
)
"""Every tool declared in this module, in stable order.

``_dispatch.py`` aggregates this tuple alongside every other plane's
TOOLS_IN_MODULE to build the registered-tool universe."""
