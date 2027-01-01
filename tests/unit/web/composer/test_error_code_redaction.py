"""Registered ``error_code`` values survive redaction; nothing else does.

A plugin-option rejection is a SUCCESS dispatch whose ``validation.errors[]``
entry carries a closed, server-authored ``error_code``. Before S0 the redactor
summarized that code to ``<redacted-response-text>``, so a persisted rejection
recorded *that* it was refused but not *why* (plan §2.3). The closed registry
``composer/error_codes.py`` is the allowlist; this file pins its membership
against every producer and against the guidance catalogue.
"""

from __future__ import annotations

import textwrap
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cache
from operator import getitem
from pathlib import Path
from typing import Literal, get_args

import pytest

from elspeth.contracts import blobs_inline
from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.core.dag.models import GraphErrorCode
from elspeth.web.blobs.prompt_text_routes import PROMPT_SAVE_REFUSAL_CODES
from elspeth.web.composer import error_codes
from elspeth.web.composer.error_codes import REGISTERED_ERROR_CODES
from elspeth.web.composer.redaction import redact_arg_error_response, redact_tool_call_response
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.state import CompositionState, PipelineMetadata, SourceSpec
from elspeth.web.composer.tools import _common, generation, sessions
from elspeth.web.composer.tools._common import _failure_result
from elspeth.web.execution import _validation_diagnostics
from elspeth.web.execution.schemas import ADVISOR_SIGNOFF_BLOCKED_CODE
from elspeth.web.plugin_policy.models import PluginUnavailableReason
from elspeth.web.sessions import protocol as session_protocol
from elspeth.web.sessions.prompt_file_review import PROMPT_FILE_REVIEW_HTTP_CODES
from tests.helpers.error_code_census import CodeCensus, CodeSite, CodeSlot, ReturnCode, SiteKey
from tests.helpers.tree_gate import iter_gate_files
from tests.unit.web.composer.test_tools import _mock_catalog, execute_tool

_SRC = Path(__file__).resolve().parents[4] / "src" / "elspeth"
_WEB = _SRC / "web"
# The census covers every web module whose ``error_code`` can reach a composer
# tool response: the composer itself, and the plugin-policy findings and
# execution validation it embeds (``validate_composition_state`` ->
# ``validate_authored_composition_state`` and ``ToolResult.runtime_preflight``).
# It walks all of ``web/`` and excludes only what cannot, each with its reason.
_CENSUS_EXCLUDED: dict[tuple[str, ...], str] = {
    ("_acceptance_common",): "deployment acceptance HTTP client; its codes are probe results, never a tool response",
    ("_aws_ecs_acceptance",): "deployment acceptance client (AWS ECS)",
    ("_azure_container_apps_acceptance",): "deployment acceptance client (Azure Container Apps)",
    ("aws_ecs_acceptance.py",): "deployment acceptance entry point (AWS ECS)",
    ("azure_container_apps_acceptance.py",): "deployment acceptance entry point (Azure Container Apps)",
}
_REDACTED_TEXT = "<redacted-response-text>"

# ---------------------------------------------------------------------------
# Producer census
# ---------------------------------------------------------------------------

_ROUTE_MODULE = "blobs/prompt_text_routes.py"
_SAVE_REFUSAL = CodeSlot(_ROUTE_MODULE, "_prompt_save_refusal", "code")
# The import path independently emits this one save refusal.
_SHARED_SAVE_CODES = frozenset({"prompt_file_too_large"})
_REDACTION_VOCABULARY_SITE = ("composer/redaction.py", "<module>", "REGISTERED_ERROR_CODES")
_PROMPT_REVIEW_HTTP_SITES = frozenset(
    {
        ("execution/service.py", "file_refusals", "exc.error_code"),
        ("execution/routes.py", "execute_pipeline", "exc.error_code"),
        ("sessions/routes/interpretation.py", "resolve_interpretation", "PromptFileReviewStale.error_code"),
        ("sessions/routes/workflow/approvals.py", "request_approval", "exc.error_code"),
    }
)
_VALIDATION_ERROR = CodeSlot("execution/schemas.py", "ValidationError")
_ENTRY = CodeSlot("composer/state.py", "ValidationEntry")
_POLICY_FINDING = CodeSlot("plugin_policy/validation.py", "PluginPolicyFinding")
_STORED_VALIDATION = CodeSlot("sessions/protocol.py", "CompositionValidationError")
_REVIEW_CONTRACT_ERROR = CodeSlot("interpretation_state.py", "ReviewContractError")
_CANDIDATE_FINDING = CodeSlot("composer/pipeline_planner.py", "_CandidateFeedbackFinding")

_EXACT_SUBSTRING_RETURN = ReturnCode(
    "composer/tools/transforms.py", "_apply_exact_substring_edits", (1, 0), success_return="(current, total_replacements)"
)
_SOURCE_PREVALIDATION_RETURN = ReturnCode("composer/tools/_common.py", "_prevalidate_source_for_context", (1,))
_TRANSFORM_PREVALIDATION_RETURN = ReturnCode("composer/tools/_common.py", "_prevalidate_transform_for_context", (1,))
_MUTATION_INVARIANT_RETURN = ReturnCode("composer/tools/_common.py", "_post_mutation_invariant_error", (1,))
_ROW_UNION_RETURN = ReturnCode("composer/tools/_common.py", "_row_union_node_contract_error", (1,))


@dataclass(frozen=True)
class Vocabulary:
    owner: str
    codes: Callable[[], Iterable[str]]


@dataclass(frozen=True)
class ProducerSlot:
    slot: CodeSlot
    path_prefixes: tuple[str, ...]


Upstream = CodeSlot | ReturnCode | Vocabulary | ProducerSlot

# Composer preview and persisted authoring validation call validate_pipeline
# directly. ExecutionServiceImpl adds the HTTP-only approval check afterwards.
_PIPELINE_VALIDATION_ERRORS = ProducerSlot(_VALIDATION_ERROR, ("execution/validation.py", "execution/_validation_"))

_PROOF_CODES = Vocabulary("generation._BLOCKING_DIAGNOSTIC_CODES", lambda: generation._BLOCKING_DIAGNOSTIC_CODES)
_ARGUMENT_CODES = Vocabulary("error_codes.TOOL_ARGUMENT_ERROR_CODES", lambda: error_codes.TOOL_ARGUMENT_ERROR_CODES)
_MISSING_PLUGIN_CODES = Vocabulary(
    "error_codes.missing_plugin_error_code",
    lambda: (error_codes.missing_plugin_error_code(kind) for kind in ("transform", "aggregation", "collector")),
)
_GUIDANCE_CODES = Vocabulary("generation._VALIDATION_GUIDANCE_BY_CODE", lambda: generation._VALIDATION_GUIDANCE_BY_CODE)
_EXACT_GUIDANCE_CODES = Vocabulary("generation.EXACT_VALIDATION_EXPLANATION_FACTS", lambda: generation.EXACT_VALIDATION_EXPLANATION_FACTS)
_FUZZY_GUIDANCE_CODES = Vocabulary("generation._CLOSED_VALIDATION_ERROR_CODES", lambda: generation._CLOSED_VALIDATION_ERROR_CODES)
_REFRAME_CODES = Vocabulary(
    "_validation_diagnostics._SETTINGS_MISSING_PART_REFRAMES",
    lambda: (row[0] for row in _validation_diagnostics._SETTINGS_MISSING_PART_REFRAMES.values()),
)
_FILE_TOO_LARGE_CODE = Vocabulary("PromptFileTooLargeError.error_code", lambda: (session_protocol.PromptFileTooLargeError.error_code,))
_MUTATION_CODES = Vocabulary("_common._MUTATION_BLOCKING_INVARIANT_CODES", lambda: _common._MUTATION_BLOCKING_INVARIANT_CODES)
_CHECKPOINT_SITE = (
    "composer/tools/sessions.py",
    "_build_set_pipeline_candidate",
    "reason",
)
_ROW_UNION_CODES = Vocabulary("_common._ROW_UNION_INTRINSIC_ERROR_CODES", lambda: _common._ROW_UNION_INTRINSIC_ERROR_CODES)
_BLOB_INLINE_CODES = Vocabulary(
    "blobs_inline.BlobInlineValidationCategory",
    lambda: (
        blobs_inline.INLINE_BLOB_NOT_TEXT_CODE if category == "not_text" else f"{category}_inline_blob_content"
        for category in get_args(blobs_inline.BlobInlineValidationCategory)
    ),
)
_BLOB_INLINE_SITE = (
    "execution/_validation_materialization.py",
    "_blob_inline_validation_error",
    "INLINE_BLOB_NOT_TEXT_CODE if not_text else f'{violation.category}_inline_blob_content'",
)

# Each key is (file under web, enclosing function, expression). The argument
# exception admits only the closed code vocabulary, including schema_validation
# whose two possible audit categories are private.
_ARGUMENT_FORWARDERS: tuple[SiteKey, ...] = (
    ("composer/advisor_checkpoint.py", "_validate_advisor_arguments", "budget_rejection.code"),
    ("composer/advisor_checkpoint.py", "_validate_advisor_arguments", "exc.code"),
    ("composer/tool_batch.py", "run_tool_batch", "not_object.code"),
    ("composer/tool_batch.py", "run_tool_batch", "rejection.code"),
    ("composer/tool_batch.py", "run_tool_batch", "wire_category.value"),
    ("composer/tool_error_payloads.py", "arg_error_payload", "code"),
    ("composer/tools/_dispatch.py", "_validate_tool_arguments", "exc.code"),
)
_PASS_THROUGH_SOURCES: dict[SiteKey, tuple[Upstream, ...]] = {
    **dict.fromkeys(_ARGUMENT_FORWARDERS, (_ARGUMENT_CODES,)),
    _CHECKPOINT_SITE: (
        Vocabulary("sessions._CHECKPOINT_VALIDATION_CODES", lambda: sessions._CHECKPOINT_VALIDATION_CODES | {"checkpoint_ineligible"}),
    ),
    ("composer/composition_completion.py", "_source_proof_unavailable_validation", "diagnostic['code']"): (_PROOF_CODES,),
    ("composer/composition_completion.py", "_source_proof_unavailable_validation", "error.error_code"): (_ENTRY,),
    ("composer/pipeline_planner.py", "_candidate_feedback_finding", "entry.error_code"): (_ENTRY,),
    ("composer/pipeline_planner.py", "_candidate_feedback_finding", "entry.error_code or 'validation_error'"): (_ENTRY,),
    ("composer/pipeline_planner.py", "_plan_pipeline_inner", "entry.error_code or 'validation_error'"): (_ENTRY,),
    ("composer/tools/_common.py", "_post_mutation_invariant_error", "entry.error_code"): (_MUTATION_CODES,),
    ("composer/tools/_common.py", "_prevalidate_source_for_context", "finding.error_code"): (_POLICY_FINDING,),
    ("composer/tools/_common.py", "_prevalidate_transform_for_context", "finding.error_code"): (_POLICY_FINDING,),
    ("composer/tools/_common.py", "_row_union_node_contract_error", "entry.error_code"): (_ROW_UNION_CODES,),
    ("composer/tools/_dispatch.py", "_enforce_composition_interpretation_gate", "cast(str, problem.error_code)"): (_ENTRY,),
    ("composer/tools/generation.py", "_execute_explain_validation_error", "code"): (_GUIDANCE_CODES, _FUZZY_GUIDANCE_CODES),
    ("composer/tools/generation.py", "_execute_explain_validation_error", "named_code"): (_GUIDANCE_CODES, _EXACT_GUIDANCE_CODES),
    ("composer/tools/generation.py", "_execute_explain_validation_error", "matched_code"): (_GUIDANCE_CODES,),
    ("composer/tools/generation.py", "_structural_preview_block", "error.error_code"): (_PIPELINE_VALIDATION_ERRORS,),
    ("composer/tools/sessions.py", "_legacy_source_rejection", "header_conflict.error_code"): (
        CodeSlot("composer/tools/sources.py", "_InlineCsvSourceRefusal"),
    ),
    ("composer/tools/sessions.py", "_build_set_pipeline_candidate", "review_contract_error.error_code"): (_REVIEW_CONTRACT_ERROR,),
    ("composer/tools/sessions.py", "_build_set_pipeline_candidate", "missing_plugin_error_code(node_type)"): (_MISSING_PLUGIN_CODES,),
    ("composer/tools/state_inspection.py", "_summarized_validation", "entry.error_code"): (_ENTRY,),
    ("composer/tools/state_inspection.py", "enforce_state_inspection_limit", "primary.error_code"): (_ENTRY,),
    ("composer/tools/transforms.py", "_apply_guarded_node_option_patch", "review_contract_error.error_code"): (_REVIEW_CONTRACT_ERROR,),
    ("composer/tools/transforms.py", "_commit_node_candidate", "review_contract_error.error_code"): (_REVIEW_CONTRACT_ERROR,),
    ("composer/tools/transforms.py", "_execute_upsert_node", "missing_plugin_error_code(node_type)"): (_MISSING_PLUGIN_CODES,),
    ("composer/tools/transforms.py", "_splice_refusal", "review_contract_error.error_code"): (_REVIEW_CONTRACT_ERROR,),
    ("composer/turn_audit.py", "_state_payload_for_compose_turn", "error.error_code"): (_ENTRY,),
    ("execution/_validation_authoring.py", "lower_plugin_policy", "item.error_code"): (_POLICY_FINDING,),
    ("execution/_validation_diagnostics.py", "_reframe_settings_missing_parts", "_SETTINGS_MISSING_PART_REFRAMES[part][0]"): (
        _REFRAME_CODES,
    ),
    ("execution/http_errors.py", "pipeline_validation_http_exception", "err.error_code"): (_VALIDATION_ERROR,),
    ("execution/service.py", "_merge_authoritative_proof_diagnostics", "code"): (_PROOF_CODES,),
    ("plugin_policy/validation.py", "_validation_entry", "finding.error_code"): (_POLICY_FINDING,),
    ("sessions/composer_operation_errors.py", "project_composer_operation_error", "leaf.error_code"): (_FILE_TOO_LARGE_CODE,),
    ("sessions/protocol.py", "serialize_composition_validation_error", "value.error_code"): (_STORED_VALIDATION,),
    ("sessions/routes/_helpers.py", "_composer_persisted_validation", "error.error_code"): (_ENTRY, _PIPELINE_VALIDATION_ERRORS),
    ("sessions/routes/_helpers.py", "_validation_entry_responses", "e.error_code"): (_ENTRY,),
    ("sessions/routes/composer/proposals.py", "accept_composition_proposal", "entry.error_code"): (_ENTRY,),
    ("sessions/routes/composer/state.py", "_runtime_yaml_import_error", "exc.error_code"): (
        CodeSlot("composer/yaml_importer.py", "RuntimeYamlImportError"),
    ),
    ("sessions/service.py", "_sync", "error.error_code"): (_ENTRY,),
    ("sessions/service.py", "_validate_patched_composition_state", "error.error_code"): (_PIPELINE_VALIDATION_ERRORS,),
}

_RETURN_SOURCES: dict[SiteKey, tuple[Upstream, ...]] = {
    ("composer/pipeline_planner.py", "_compile_candidate_feedback", "code"): (_CANDIDATE_FINDING,),
    ("composer/tools/outputs.py", "_execute_set_output", "error_code"): (_MUTATION_INVARIANT_RETURN,),
    ("composer/tools/sessions.py", "_build_set_pipeline_candidate", "error_code"): (_MUTATION_INVARIANT_RETURN, _ROW_UNION_RETURN),
    ("composer/tools/sessions.py", "_build_set_pipeline_candidate", "node_prevalidation[1]"): (_TRANSFORM_PREVALIDATION_RETURN,),
    ("composer/tools/sessions.py", "_build_set_pipeline_candidate", "src_prevalidation[1]"): (_SOURCE_PREVALIDATION_RETURN,),
    ("composer/tools/sessions.py", "_legacy_source_rejection", "src_prevalidation[1]"): (_SOURCE_PREVALIDATION_RETURN,),
    ("composer/tools/sources.py", "_execute_patch_source_options", "prevalidation_error[1]"): (_SOURCE_PREVALIDATION_RETURN,),
    ("composer/tools/sources.py", "_execute_set_source", "prevalidation_error[1]"): (_SOURCE_PREVALIDATION_RETURN,),
    ("composer/tools/sources.py", "_resolve_source_blob", "prevalidation_error[1]"): (_SOURCE_PREVALIDATION_RETURN,),
    ("composer/tools/sources.py", "_resolve_source_blobs", "prevalidation_error[1]"): (_SOURCE_PREVALIDATION_RETURN,),
    ("composer/tools/transforms.py", "_apply_guarded_node_option_patch", "error_code"): (_MUTATION_INVARIANT_RETURN,),
    ("composer/tools/transforms.py", "_apply_guarded_node_option_patch", "prevalidation_error[1]"): (_TRANSFORM_PREVALIDATION_RETURN,),
    ("composer/tools/transforms.py", "_commit_node_candidate", "error_code"): (_MUTATION_INVARIANT_RETURN,),
    ("composer/tools/transforms.py", "_execute_change_substring", "code"): (_ENTRY,),
    ("composer/tools/transforms.py", "_execute_change_substring", "code or 'node_options_invalid'"): (_ENTRY,),
    ("composer/tools/transforms.py", "_execute_change_substring", "error[0]"): (_EXACT_SUBSTRING_RETURN,),
    ("composer/tools/transforms.py", "_execute_upsert_edge", "error_code"): (_MUTATION_INVARIANT_RETURN,),
    ("composer/tools/transforms.py", "_execute_upsert_node", "error_code"): (_ROW_UNION_RETURN,),
    ("composer/tools/transforms.py", "_execute_upsert_node", "prevalidation_error[1]"): (_TRANSFORM_PREVALIDATION_RETURN,),
    ("composer/tools/transforms.py", "_prepare_transform_candidate", "prevalidation_error[1]"): (_TRANSFORM_PREVALIDATION_RETURN,),
}

_ROW_DECODERS: dict[SiteKey, tuple[Upstream, ...]] = {
    ("sessions/protocol.py", "decode_stored_composition_validation_errors", "error_code"): (_STORED_VALIDATION,),
    ("sessions/routes/_helpers.py", "_message_response", "projected.rejection.error_code"): (
        CodeSlot("sessions/routes/_helpers.py", "_ToolCallRejection"),
    ),
    ("sessions/routes/_helpers.py", "_tool_call_rejection", "code"): (_ENTRY,),
}
_NON_EMITTERS = {
    _REDACTION_VOCABULARY_SITE,
    # composer/turn_audit.py:build_rejection_records writes private RejectionRecord
    # diagnostics. Persistence and these two session readbacks never author tool results.
    ("sessions/service.py", "persist_compose_turn", "record.error_code"),
    ("sessions/routes/_helpers.py", "_message_response", "rejection_record.error_code"),
    ("sessions/service.py", "list_composition_rejection_events", "row.error_code"),
}
_FORWARDER_SOURCES = {
    **_PASS_THROUGH_SOURCES,
    **_RETURN_SOURCES,
    **_ROW_DECODERS,
    _BLOB_INLINE_SITE: (_BLOB_INLINE_CODES,),
}
_REVIEWED_FORWARDERS = frozenset(_FORWARDER_SOURCES.keys() | _NON_EMITTERS)

# These typed owners are reached through return values or nested record fields.
# Their vocabularies come from the enum itself, including currently unused members.
_GRAPH_CODE = "exc.code.value if exc.code is not None else None"
_CLOSED_ENUM_SITES = {
    ("composer/tools/_common.py", "_plugin_policy_failure", "violation.error_code.value"): PluginUnavailableReason,
    ("composer/tools/_common.py", "_candidate_plugin_policy_failure", "violation.error_code.value"): PluginUnavailableReason,
    ("composer/tools/_common.py", "_saved_graph_plugin_policy_failure", "violation.error_code.value"): PluginUnavailableReason,
    ("composer/tools/_common.py", "_plugin_selection_violation", "reason"): PluginUnavailableReason,
    ("composer/tools/sources.py", "_resolve_source_blob", "plugin_error.error_code.value"): PluginUnavailableReason,
    **dict.fromkeys(
        (
            ("execution/_validation_runtime.py", "validate_graph_structure", _GRAPH_CODE),
            ("execution/_validation_runtime.py", "validate_schema_compatibility", _GRAPH_CODE),
        ),
        GraphErrorCode,
    ),
    ("plugin_policy/validation.py", "validate_plugin_policy", "reason.value"): PluginUnavailableReason,
    ("sessions/routes/composer/state.py", "_reject_imported_plugin_policy", "reason.value"): PluginUnavailableReason,
}


def _closed_enum_values(key: SiteKey) -> tuple[str, ...] | None:
    owner = _CLOSED_ENUM_SITES.get(key)
    return tuple(member.value for member in owner) if owner is not None else None


# Each review covers one token in its immediate parent, within one declaration.
_TOKEN_EXCLUSIONS: tuple[tuple[SiteKey, str], ...] = (
    (
        (
            "composer/pipeline_planner.py",
            "_tool_information_keys",
            "error_code = arguments['error_code'] if 'error_code' in arguments else None",
        ),
        "Lookup of the requested explanation for the planner information manifest",
    ),
    (
        ("composer/pipeline_planner.py", "_tool_information_keys", "'error_code' in arguments"),
        "Presence check for the requested explanation in the planner arguments",
    ),
    (
        ("composer/tools/_generation_responses.py", "_code_presence", "'error_code' in self.model_fields_set"),
        "Distinguishes an omitted explanation code from an explicit null",
    ),
    (
        ("composer/tools/generation.py", "_explanation_by_code", "'error_code' in entry"),
        "Checks a validation entry given as JSON for a code before looking up guidance",
    ),
    (
        ("sessions/models.py", "<module>", "Column('error_code', String, nullable=True)"),
        "Column name in the private rejection event table",
    ),
    (
        ("sessions/protocol.py", "decode_stored_composition_validation_errors", "{'message', 'error_code', 'component'}"),
        "Expected key set for validating a stored error record",
    ),
    (
        ("sessions/routes/_helpers.py", "_tool_call_rejection", "'error_code' in leading"),
        "Checks the leading validation error for a code before looking up guidance",
    ),
)


def _census(sources: Mapping[str, str], *, dependencies: Mapping[str, str] | None = None) -> CodeCensus:
    return CodeCensus(
        sources,
        dependencies=dependencies,
        closed_site=_closed_enum_values,
        non_emitters=frozenset({CodeSlot("sessions/_persist_payload.py", "RejectionRecord")}),
        keyword_slots=(_VALIDATION_ERROR,),
        http_only_codes=PROMPT_FILE_REVIEW_HTTP_CODES,
        return_sources={
            key: tuple(source for source in sources_for_key if isinstance(source, ReturnCode))
            for key, sources_for_key in _RETURN_SOURCES.items()
        },
        isolated_module=_ROUTE_MODULE,
        token_exclusions=_TOKEN_EXCLUSIONS,
    )


def _census_sites(sources: Mapping[str, str]) -> list[CodeSite]:
    return _census(sources).sites()


def _code_sites(relative_path: str, source: str) -> list[CodeSite]:
    return _census_sites({relative_path: source})


def _is_excluded(relative: Path) -> bool:
    return any(relative.parts[: len(prefix)] == prefix for prefix in _CENSUS_EXCLUDED)


def _live_census(*, overrides: Mapping[str, str] | None = None) -> CodeCensus:
    sources: dict[str, str] = {}
    dependencies: dict[str, str] = {}
    # Index the rest of the package for inheritance and imports only. Even
    # excluded web clients can introduce a subclass of a forwarded exception.
    for path in iter_gate_files(_SRC):
        if path.is_relative_to(_WEB) and not _is_excluded(relative := path.relative_to(_WEB)):
            sources[relative.as_posix()] = path.read_text()
        else:
            dependencies[path.relative_to(_SRC.parent).as_posix()] = path.read_text()
    for name, source in (overrides or {}).items():
        if name.startswith("elspeth/"):
            dependencies[name] = source
        elif _is_excluded(Path(name)):
            dependencies[f"elspeth/web/{name}"] = source
        else:
            sources[name] = source
    return _census(sources, dependencies=dependencies)


@cache
def _live_snapshot() -> tuple[CodeCensus, tuple[CodeSite, ...]]:
    # sites() also populates the census indexes. Share both as read-only
    # inputs within a worker, keeping source overrides on the fresh path.
    census = _live_census()
    return census, tuple(census.sites())


def _live_code_sites() -> tuple[CodeSite, ...]:
    return _live_snapshot()[1]


def _unregistered_literals(sites: Sequence[CodeSite]) -> set[SiteKey]:
    findings: set[SiteKey] = set()
    closed_missing: dict[tuple[frozenset[str], frozenset[str]], frozenset[str]] = {}
    for site in sites:
        if site.key in _PROMPT_REVIEW_HTTP_SITES:
            registry = PROMPT_FILE_REVIEW_HTTP_CODES
        elif site.path == _ROUTE_MODULE:
            registry = PROMPT_SAVE_REFUSAL_CODES
        else:
            registry = REGISTERED_ERROR_CODES
        values = frozenset(site.literals)
        if site.closed:
            key = registry, values
            if key not in closed_missing:
                closed_missing[key] = values - registry
            missing = closed_missing[key]
        else:
            missing = values - registry
        findings.update((site.path, site.function, code) for code in missing)
    return findings


def _route_code_escapes(sites: Sequence[CodeSite]) -> set[SiteKey]:
    route_only = PROMPT_SAVE_REFUSAL_CODES - _SHARED_SAVE_CODES
    return {
        (site.path, site.function, code)
        for site in sites
        for code in site.literals
        if (code in route_only and site.path != _ROUTE_MODULE)
        or (code in PROMPT_FILE_REVIEW_HTTP_CODES and site.key not in _PROMPT_REVIEW_HTTP_SITES)
    }


def _unreviewed_forwarders(sites: Sequence[CodeSite]) -> set[SiteKey]:
    return {
        (site.path, site.function, f"{site.issue}: {site.expression} (line {site.line})") if site.issue == "ambiguous callee" else site.key
        for site in sites
        if (site.issue and site.key != _REDACTION_VOCABULARY_SITE) or (not site.is_literal and site.key not in _REVIEWED_FORWARDERS)
    }


@dataclass
class _SourceCheck:
    problems: set[str] = field(default_factory=set)
    forwarded_from: set[SiteKey] = field(default_factory=set)
    has_checked_input: bool = False


def _check_upstream(
    census: CodeCensus, sources: tuple[Upstream, ...], live: set[SiteKey], forbidden_http: frozenset[SiteKey]
) -> _SourceCheck:
    check = _SourceCheck()
    for source in sources:
        if isinstance(source, Vocabulary):
            codes = frozenset(source.codes())
            if not codes:
                check.problems.add(f"empty vocabulary {source.owner}")
            check.problems.update(f"{source.owner}: {code}" for code in codes - REGISTERED_ERROR_CODES)
            check.has_checked_input |= bool(codes)
            continue
        if isinstance(source, ProducerSlot):
            inputs = [site for site in census.source_sites.get(source.slot, ()) if site.path.startswith(source.path_prefixes)]
        else:
            inputs = census.source_sites.get(source, [])
        if not inputs:
            check.problems.add(f"missing producer {source}")
        check.problems.update(f"{path}:{function}: {code}" for path, function, code in _unregistered_literals(inputs))
        for site in inputs:
            if site.key in forbidden_http:
                check.problems.add(f"HTTP-only source {site.key}")
            if site.is_literal:
                check.has_checked_input = True
            elif site.key in live and _FORWARDER_SOURCES.get(site.key):
                check.forwarded_from.add(site.key)
            else:
                check.problems.add(f"unresolved upstream {site.key}")
    return check


def _upstream_failures(census: CodeCensus, sites: Sequence[CodeSite]) -> dict[SiteKey, set[str]]:
    live = {site.key for site in sites if not site.is_literal}
    http_projection = ("execution/http_errors.py", "pipeline_validation_http_exception", "err.error_code")
    checks = {
        key: _check_upstream(census, sources, live, frozenset() if key == http_projection else _PROMPT_REVIEW_HTTP_SITES)
        for key, sources in _FORWARDER_SOURCES.items()
        if key in live
    }
    for key, sources in _FORWARDER_SOURCES.items():
        if not sources:
            checks.setdefault(key, _SourceCheck()).problems.add("empty source tuple")
        expected = {source for source in sources if isinstance(source, ReturnCode)}
        if expected and key in live:
            consumers = [site for site in sites if site.key == key]
            if {origin for site in consumers for origin in site.origins} != expected or any(site.issue for site in consumers):
                checks[key].problems.add("tuple consumer does not match producer")
    grounded = {key for key, check in checks.items() if check.has_checked_input}
    while new := {key for key, check in checks.items() if check.forwarded_from & grounded} - grounded:
        grounded.update(new)
    for key, check in checks.items():
        if key not in grounded:
            check.problems.add("no checked input in upstream chain")
    failures = {key: check.problems for key, check in checks.items() if check.problems}
    while new := {key for key, check in checks.items() if check.forwarded_from & failures.keys()} - failures.keys():
        failures.update((key, {f"failed upstream {source}" for source in checks[key].forwarded_from & failures.keys()}) for key in new)
    return failures


def _kind_counts(sites: Sequence[CodeSite]) -> Counter[int | str]:
    kinds = {
        **dict.fromkeys(_RETURN_SOURCES, 3),
        **dict.fromkeys(_ROW_DECODERS, 4),
        **dict.fromkeys(_NON_EMITTERS, 5),
        **dict.fromkeys(_PASS_THROUGH_SOURCES, 6),
        _BLOB_INLINE_SITE: 2,
    }
    return Counter(kinds.get(key, "unresolved") for key in {site.key for site in sites if not site.is_literal})


@pytest.mark.parametrize(
    ("path", "original", "consumers"),
    [
        pytest.param(
            "composer/state.py",
            '"contract_probe_failed"',
            (
                ("composer/pipeline_planner.py", "_candidate_feedback_finding", "entry.error_code"),
                ("sessions/routes/_helpers.py", "_tool_call_rejection", "code"),
            ),
            id="positional-constructor",
        ),
        pytest.param(
            "execution/_validation_materialization.py",
            'error_code="oversized_inline_blob_content"',
            (("sessions/service.py", "_validate_patched_composition_state", "error.error_code"),),
            id="keyword-constructor",
        ),
        pytest.param(
            "composer/tools/transforms.py",
            'return None, ("empty_old",',
            (("composer/tools/transforms.py", "_execute_change_substring", "error[0]"),),
            id="tuple-return",
        ),
    ],
)
@pytest.mark.parametrize("code", ["plugin_options_invalid", "zz_upstream_only"], ids=["registered", "unregistered"])
def test_forwarders_check_planted_producer_codes(path: str, original: str, consumers: tuple[SiteKey, ...], code: str) -> None:
    current = (_WEB / path).read_text()
    assert current.count(original) == 1
    start, _, rest = original.partition('"')
    _, _, end = rest.partition('"')
    census = _live_census(overrides={path: current.replace(original, f'{start}"{code}"{end}', 1)})
    sites = census.sites()
    assert any(site.path == path and code in site.literals for site in sites)
    failures = _upstream_failures(census, sites)
    if code in REGISTERED_ERROR_CODES:
        assert failures == {}
    else:
        for key in consumers:
            assert any(problem.endswith(f": {code}") for problem in failures[key]), failures[key]


@pytest.mark.parametrize(
    "plant",
    [
        pytest.param("argument-set", id="closed-set"),
        pytest.param("checkpoint-set", id="checkpoint-codes"),
        pytest.param("guidance-index", id="catalogue-keys"),
        pytest.param("exact-guidance", id="exact-explanation-keys"),
        pytest.param("settings-table", id="table-values"),
        pytest.param("file-size-class", id="class-constant"),
        pytest.param("blob-category", id="formatted-category"),
    ],
)
@pytest.mark.parametrize("registered", [True, False], ids=["registered", "unregistered"])
def test_forwarders_check_planted_vocabularies(monkeypatch: pytest.MonkeyPatch, plant: str, registered: bool) -> None:
    code = "plugin_options_invalid" if registered else "zz_upstream_only"
    if plant == "argument-set":
        key = ("composer/tool_error_payloads.py", "arg_error_payload", "code")
        monkeypatch.setattr(error_codes, "TOOL_ARGUMENT_ERROR_CODES", error_codes.TOOL_ARGUMENT_ERROR_CODES | {code})
    elif plant == "checkpoint-set":
        key = _CHECKPOINT_SITE
        monkeypatch.setattr(sessions, "_CHECKPOINT_VALIDATION_CODES", sessions._CHECKPOINT_VALIDATION_CODES | {code})
    elif plant == "guidance-index":
        key = ("composer/tools/generation.py", "_execute_explain_validation_error", "matched_code")
        records = (generation.DirectValidationGuidance(code, "Fixture finding", "Inspect the fixture"),)
        monkeypatch.setattr(generation, "_VALIDATION_GUIDANCE_BY_CODE", generation._build_validation_guidance_index((), (), records))
    elif plant == "exact-guidance":
        key = ("composer/tools/generation.py", "_execute_explain_validation_error", "named_code")
        # Use a registered code without inline guidance, which takes precedence over facts.
        code = "argument_error" if registered else code
        assert generation.EXACT_VALIDATION_EXPLANATION_FACTS is error_codes.EXACT_VALIDATION_EXPLANATION_FACTS
        monkeypatch.setattr(
            generation, "EXACT_VALIDATION_EXPLANATION_FACTS", {**generation.EXACT_VALIDATION_EXPLANATION_FACTS, code: "Fixture"}
        )
        explanation = generation._exact_validation_explanation(code)
        assert explanation is not None and explanation[0] == "Fixture"
    elif plant == "settings-table":
        key = ("execution/_validation_diagnostics.py", "_reframe_settings_missing_parts", "_SETTINGS_MISSING_PART_REFRAMES[part][0]")
        table = {**_validation_diagnostics._SETTINGS_MISSING_PART_REFRAMES, "fixture": (code, "Fixture finding", "Inspect the fixture")}
        monkeypatch.setattr(_validation_diagnostics, "_SETTINGS_MISSING_PART_REFRAMES", table)
    elif plant == "file-size-class":
        key = ("sessions/composer_operation_errors.py", "project_composer_operation_error", "leaf.error_code")
        monkeypatch.setattr(session_protocol.PromptFileTooLargeError, "error_code", code)
    else:
        assert plant == "blob-category"
        key = _BLOB_INLINE_SITE
        member = "missing" if registered else "zz_upstream_only"
        category = getitem(Literal, (*get_args(blobs_inline.BlobInlineValidationCategory), member))
        monkeypatch.setattr(blobs_inline, "BlobInlineValidationCategory", category)
        code = "missing_inline_blob_content" if registered else "zz_upstream_only_inline_blob_content"

    path, function, expression = key
    census = _census({path: f"def {function}():\n    return {{'error_code': {expression}}}\n"})
    failures = _upstream_failures(census, census.sites())
    if registered:
        assert failures == {}
    else:
        assert set(failures) == {key}
        assert any(problem.endswith(f": {code}") for problem in failures[key]), failures[key]


@pytest.mark.parametrize(("path", "function", "expression"), _ARGUMENT_FORWARDERS)
def test_argument_forwarder_checks_the_exact_site_and_closed_codes(
    monkeypatch: pytest.MonkeyPatch, path: str, function: str, expression: str
) -> None:
    key = (path, function, expression)
    source = f"def {function}():\n    return {{'error_code': {expression}}}\n"
    census = _census({path: source})
    sites = census.sites()
    assert {site.key for site in sites if not site.is_literal} == {key}
    assert not _unreviewed_forwarders(sites)
    assert _upstream_failures(census, sites) == {}
    monkeypatch.setattr(error_codes, "TOOL_ARGUMENT_ERROR_CODES", error_codes.TOOL_ARGUMENT_ERROR_CODES | {"zz_unregistered_argument"})
    assert _upstream_failures(census, sites) == {key: {"error_codes.TOOL_ARGUMENT_ERROR_CODES: zz_unregistered_argument"}}
    changed = f"def {function}():\n    return {{'error_code': unreviewed.code}}\n"
    assert _unreviewed_forwarders(_code_sites(path, changed)) == {(path, function, "unreviewed.code")}


@pytest.mark.parametrize(
    ("path", "function", "expression"),
    [
        ("composer/pipeline_planner.py", "execute_one_discovery", "exc.category.value"),
        ("composer/pipeline_commit.py", "prepare_pipeline_proposal_commit", "exc.category.value"),
        ("composer/pipeline_planner.py", "_allowlisted_argument_error_entry", "error.code or 'argument_error'"),
        ("composer/provider_discovery_response.py", "argument_error_response", "error.code or 'argument_error'"),
    ],
)
def test_retired_argument_projections_are_unreviewed(path: str, function: str, expression: str) -> None:
    source = f"def {function}():\n    return {{'error_code': {expression}}}\n"
    assert _unreviewed_forwarders(_code_sites(path, source)) == {(path, function, expression)}


def test_forwarder_cannot_be_reviewed_with_a_missing_producer() -> None:
    key = ("composer/pipeline_planner.py", "_candidate_feedback_finding", "entry.error_code")
    path, function, expression = key
    census = _census({path: f"def {function}(entry):\n    return {{'error_code': {expression}}}\n"})
    assert any(problem.startswith("missing producer") for problem in _upstream_failures(census, census.sites())[key])


def test_forwarder_cannot_be_reviewed_with_empty_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    key = ("sessions/routes/_helpers.py", "_message_response", "projected.rejection.error_code")
    census = _census({key[0]: f"def {key[1]}(projected): return {{'error_code': {key[2]}}}"})
    monkeypatch.setitem(_FORWARDER_SOURCES, key, ())
    assert key in _upstream_failures(census, census.sites())


def test_projected_rejection_checks_the_tool_call_rejection_constructor() -> None:
    path = "sessions/routes/_helpers.py"
    current = (_WEB / path).read_text()
    original = "_ToolCallRejection(code, guidance)"
    assert current.count(original) == 1
    census = _census({path: current.replace(original, '_ToolCallRejection("zz_projection", guidance)')})
    failures = _upstream_failures(census, census.sites())
    assert f"{path}:_tool_call_rejection: zz_projection" in failures[(path, "_message_response", "projected.rejection.error_code")]


@pytest.mark.parametrize("alias", [False, True])
def test_local_refusals_before_tuple_unpacking_check_both_branches(alias: bool) -> None:
    transforms = "composer/tools/transforms.py"
    sessions = "composer/tools/sessions.py"
    sources = {path: (_WEB / path).read_text() for path in (transforms, sessions)}
    for path, option, indent in (
        (transforms, "node_options", "        "),
        (transforms, "patch", "        "),
        (sessions, "node_options", "            "),
    ):
        condition = f"if INTERPRETATION_REQUIREMENTS_KEY in {option} else"
        original = f'"interpretation_requirements_invalid" {condition} "plugin_options_invalid"'
        replacement = f'"zz_local_direct" {condition} "zz_other_branch"'
        if alias:
            start = "error_code = " if path == transforms else "error_code = (\n                "
            original = start + original
            replacement = f'fallback = "zz_local_alias"\n{indent}{start}fallback {condition} "zz_other_branch"'
        assert sources[path].count(original) == 1
        sources[path] = sources[path].replace(original, replacement, 1)
    sites = _census_sites(sources)
    for path, function in (
        (transforms, "_execute_upsert_node"),
        (transforms, "_apply_guarded_node_option_patch"),
        (sessions, "_build_set_pipeline_candidate"),
    ):
        local, *unpacked = [site for site in sites if site.key == (path, function, "error_code")]
        expected = {"zz_local_alias" if alias else "zz_local_direct", "zz_other_branch"}
        assert local.is_literal and set(local.literals) == expected
        assert _unregistered_literals([local]) == {(path, function, code) for code in expected}
        assert unpacked and all(not site.literals for site in unpacked)


@pytest.mark.parametrize(
    "branch",
    [
        *(
            f"error_code = 'zz_default'\n{header}: error_code = 'plugin_options_invalid'"
            for header in (
                "if kinds",
                "for kind in kinds",
                "async for kind in kinds",
                "while retries > 0",
                "with context()",
                "async with context()",
            )
        ),
        *(
            f"error_code = 'zz_default'\ntry:\n    state.validate()\n    error_code = 'plugin_options_invalid'\n{handler} ValueError: pass"
            for handler in ("except", "except*")
        ),
        "match kind:\n    case 'source': error_code = 'zz_default'\n    case _: error_code = 'plugin_options_invalid'",
    ],
    ids=["if", "for", "async-for", "while", "with", "async-with", "try", "try-star", "match"],
)
def test_control_flow_preserves_alternative_codes(branch: str) -> None:
    source = (
        f"async def f(state, kinds, retries, kind):\n{textwrap.indent(branch, '    ')}\n"
        "    return _failure_result(state, 'm', error_code=error_code)\n"
    )
    sites = _code_sites("planted.py", source)
    assert _unregistered_literals(sites) == {("planted.py", "f", "zz_default")}
    assert set(sites[0].literals) == {"zz_default", "plugin_options_invalid"}


def test_try_paths_reach_finally_and_final_store_reaches_consumer() -> None:
    source = (
        "def f():\n"
        "    code = 'before'\n"
        "    try:\n"
        "        code = 'intermediate'\n"
        "        run()\n"
        "        code = 'success'\n"
        "    except ValueError: code = 'first'\n"
        "    except TypeError: code = 'second'\n"
        "    else:\n"
        "        emit(error_code=code)\n"
        "        code = 'else'\n"
        "    finally:\n"
        "        emit(error_code=code)\n"
        "        code = 'final'\n"
        "    emit(error_code=code)\n"
    )
    normal, cleanup, after = _code_sites("planted.py", source)
    assert normal.literals == ("success",)
    assert set(cleanup.literals) == {"before", "intermediate", "success", "first", "second", "else"}
    assert after.literals == ("final",)


@pytest.mark.parametrize("exit_statement", ["return", "raise ValueError", "break", "continue"])
def test_match_omits_terminated_cases(exit_statement: str) -> None:
    source = (
        "def f(items):\n"
        "    for item in items:\n"
        "        code = 'initial'\n"
        "        match item:\n"
        f"            case 1: code = 'terminated'; {exit_statement}\n"
        "            case 2: code = 'second'\n"
        "        emit(error_code=code)\n"
    )
    assert set(_code_sites("planted.py", source)[0].literals) == {"initial", "second"}


@pytest.mark.parametrize(
    "write",
    [
        "payload['error_code'] = code",
        "payload.error_code = code",
        "payload.error_code: str = code",
        "setattr(payload, 'error_code', code)",
        "object.__setattr__(payload, 'error_code', code)",
        "payload.setdefault('error_code', code)",
        "payload.update(error_code=code)",
        "dict(error_code=code)",
    ],
)
@pytest.mark.parametrize("code", ["pipeline_cycle", "zz_setdefault"])
def test_code_writes_resolve_the_assigned_value(write: str, code: str) -> None:
    sites = _code_sites("planted.py", f"def f(payload):\n    code = {code!r}\n    {write}\n")
    assert [(site.literals, site.is_literal) for site in sites] == [((code,), True)]
    assert _unregistered_literals(sites) == ({("planted.py", "f", code)} if code == "zz_setdefault" else set())


@pytest.mark.parametrize(
    ("path", "code"),
    [("composer/yaml_importer.py", "zz_yaml_default"), ("interpretation_state.py", "zz_interp_default")],
)
@pytest.mark.parametrize("instance", [True, False])
def test_constructor_and_instance_defaults_are_censused(path: str, code: str, instance: bool) -> None:
    original = "self.error_code = error_code" if instance else "error_code: str | None = None"
    changed = f"{original} or {code!r}" if instance else f"error_code: str | None = {code!r}"
    current = (_WEB / path).read_text()
    assert current.count(original) == 1
    assert (path, "__init__", code) in _unregistered_literals(_code_sites(path, current.replace(original, changed)))


@pytest.mark.parametrize("instance", [True, False])
def test_frozen_entry_and_exception_instance_codes_are_censused(instance: bool) -> None:
    entry = "composer/state.py"
    protocol = "sessions/protocol.py"
    field = "    error_code: str | None = None"
    aggregate = "        self.aggregate = aggregate"
    post_init = (
        "\n    def __post_init__(self):\n"
        "        if self.error_code is None and self.severity == 'high':\n"
        "            object.__setattr__(self, 'error_code', 'zz_post_init_default')\n"
    )
    state = (_WEB / entry).read_text()
    errors = (_WEB / protocol).read_text()
    if instance:
        state = state.replace(field, field + post_init)
        errors = errors.replace(aggregate, aggregate + "\n        if aggregate: self.error_code = 'zz_instance_override'")
    else:
        state = state.replace(field, "    error_code: str | None = 'zz_post_init_default'")
        errors = errors.replace('error_code = "prompt_file_too_large"', "error_code = 'zz_instance_override'")
    errors += "\ndef project(exc: PromptFileTooLargeError): return {'error_code': exc.error_code}\n"
    missing = _unregistered_literals(_census_sites({entry: state, protocol: errors}))
    assert (entry, "__post_init__" if instance else "ValidationEntry", "zz_post_init_default") in missing
    assert (protocol, "__init__" if instance else "project", "zz_instance_override") in missing


def test_inherited_error_constructor_tracks_calls_but_the_base_is_not_a_call() -> None:
    source = """
class ImportFailure(ValueError):
    def __init__(self, message, error_code=None):
        self.error_code = error_code
class FieldFailure(ImportFailure): pass
class HeaderFailure(ImportFailure): pass
def load(exc):
    assert isinstance(exc, FieldFailure | HeaderFailure)
    FieldFailure('field')
    HeaderFailure('header', error_code='plugin_options_invalid')
    FieldFailure('field', 'zz_inherited')
"""
    census = _census({"planted.py": source})
    sites = census.sites()
    assert not _unreviewed_forwarders(sites)
    assert _unregistered_literals(sites) == {("planted.py", "load", "zz_inherited")}
    inputs = census.source_sites[CodeSlot("planted.py", "ImportFailure")]
    assert {code for site in inputs for code in site.literals} == {"plugin_options_invalid", "zz_inherited"}
    shadowed = source.replace("load(exc)", "load(exc, isinstance)")
    assert {site.expression for site in _code_sites("planted.py", shadowed) if site.issue == "ambiguous callee"} == {
        "FieldFailure",
        "HeaderFailure",
    }


@pytest.mark.parametrize(
    ("header", "constructor"),
    [
        ("@classmethod\ndef high(cls, component):", "cls"),
        ("def high(self, component):", "type(self)"),
        ("def high(self, component):", "self.__class__"),
        ("@classmethod\ndef high(klass, /, component):", "klass"),
        ("@builtins.classmethod\ndef high(cls, component):", "cls"),
        ("@factory\ndef high(owner, component):", "owner"),
        ("def __class_getitem__(cls, component):", "cls"),
        ("def __init_subclass__(owner, component):", "owner"),
        ("def __new__(owner, component):", "owner"),
    ],
)
@pytest.mark.parametrize("nested", [False, True], ids=["direct", "closure"])
@pytest.mark.parametrize("code", ["zz_cls_call", "plugin_options_invalid"])
def test_alternate_entry_constructors_resolve_positional_codes(header: str, constructor: str, nested: bool, code: str) -> None:
    path = "composer/state.py"
    current = (_WEB / path).read_text()
    field = "    error_code: str | None = None"
    assert current.count(field) == 1
    imports = "    import builtins\n    from builtins import classmethod as factory\n"
    call = f"{constructor}(component, 'm', 'high', {code!r})"
    body = f"def build(): return {call}\n    return build()" if nested else f"return {call}"
    method = imports + textwrap.indent(f"{header}\n    {body}\n", "    ")
    function = "build" if nested else header.split("def ")[1].split("(")[0]
    changed = current.replace(field, f"{field}\n{method}")
    sites = [site for site in _code_sites(path, changed) if site.function == function]
    assert [(site.literals, site.is_literal) for site in sites] == [((code,), True)]
    assert _unregistered_literals(sites) == ({(path, function, code)} if code == "zz_cls_call" else set())


@pytest.mark.parametrize(
    ("method", "expected"),
    [
        ("@classmethod\ndef make(owner): return lambda: owner('zz_code')", True),
        ("def make(this): return lambda: type(this)('zz_code')", True),
        ("def make(this): return lambda: this.__class__('zz_code')", True),
        ("def make(self):\n    def build(k): return k('zz_code')\n    return build(type(self))", "type(self)"),
        ("def make(self): return functools.partial(type(self))('zz_code')", "type(self)"),
        ("def make(self): return [type(self)][0]('zz_code')", "type(self)"),
        ("def make(self): return type(self)", "type(self)"),
        ("def make(cls): return type(cls)", "type(cls)"),
        ("def make(self, other): return type(other)", False),
        ("def make(self): return type(self).__call__('zz_code')", "type(self)"),
        ("def make(self): return builtins.type(self)('zz_code')", True),
        ("def make(self): return type((me := self))('zz_code')", True),
        ("def make(self):\n    def build(self=functools.partial(type(self))): return self('zz_code')\n    return build()", "type(self)"),
        ("def make(self):\n    from builtins import type as kind\n    return kind(self)('zz_code')", True),
        ("def make(self):\n    kind = type\n    return kind(self)('zz_code')", True),
        ("def make(self, other): return type(self or other)('zz_code')", "type(self or other)"),
        ("def make(self): return type((self,)[0])('zz_code')", True),
        ("def make(self): return __class__('zz_code')", True),
        ("@classmethod\ndef make(cls):\n    class Holder:\n        make = cls\n    return Holder.make('zz_code')", "cls"),
        ("@classmethod\ndef make(cls):\n    class Holder:\n        make = cls\n    return (lambda: Holder.make('zz_code'))()", "cls"),
        ("@classmethod\ndef make(cls):\n    class Holder:\n        make = cls\n    cls = Other\n    return Holder.make('zz_code')", "cls"),
        (
            "@classmethod\ndef make(cls):\n    for i in range(2):\n        if i: entry = make('zz_code')\n        make = cls\n    return entry",
            "cls",
        ),
        ("@classmethod\ndef make(cls): return lambda cls: cls('zz_code')", False),
        ("@classmethod\ndef make(cls):\n    def build(cls): return cls('zz_code')\n    return build", False),
        ("@classmethod\ndef make(cls):\n    cls = Other\n    return cls('zz_code')", False),
        ("@classmethod\ndef make(cls):\n    cls = Other\n    return lambda: cls('zz_code')", "cls"),
        ("@classmethod\ndef make(cls):\n    cls = Other\n    def build(): return cls('zz_code')\n    return build()", "cls"),
        (
            "@classmethod\ndef make(cls):\n    def build(): return cls('zz_code')\n    entry = build()\n    cls = Other\n    return entry",
            "cls",
        ),
        ("@classmethod\ndef make(cls):\n    build = lambda: cls('zz_code')\n    entry = build()\n    cls = None\n    return entry", "cls"),
        ("def make(self):\n    def build(): return type(self)('zz_code')\n    entry = build()\n    self = None\n    return entry", True),
        ("@classmethod\ndef make(cls):\n    cls = Other\n    def build(): return lambda: cls('zz_code')\n    return build()()", "cls"),
        ("@classmethod\ndef make(cls):\n    cls('zz_code')\n    cls = Other\n    return cls('other')", True),
        ("def make(self):\n    def build():\n        self = Other()\n        return type(self)('zz_code')\n    return build()", False),
        ("def make(self, other):\n    self = other\n    return type(self)('zz_code')", False),
        ("def make(self, other):\n    self = other\n    return self.__class__('zz_code')", False),
        ("def make(other, self): return type(self)('zz_code')", False),
        ("@classmethod\ndef make(owner, cls): return cls('zz_code')", False),
        ("@staticmethod\ndef make(self): return type(self)('zz_code')", False),
        ("@builtins.staticmethod\ndef make(self): return self.__class__('zz_code')", False),
        ("@static\ndef make(self): return type(self)('zz_code')", False),
    ],
)
def test_only_the_lexical_receiver_constructs_the_entry(method: str, expected: bool | str) -> None:
    source = (
        "import builtins\nimport functools\nfrom builtins import staticmethod as static\n"
        "class Other: pass\n"
        "class Entry:\n    def __init__(self, error_code): pass\n"
    )
    sites = _code_sites("planted.py", source + textwrap.indent(method, "    "))
    if isinstance(expected, str):
        assert [(site.expression, site.issue) for site in sites] == [(expected, "ambiguous callee")]
    else:
        assert [site.literals for site in sites] == ([("zz_code",)] if expected else [])


@pytest.mark.parametrize(
    "body",
    [
        "make = cls\nreturn (lambda: make('zz_code'))()",
        "a = b = cls\nreturn (lambda: b('zz_code'))()",
        "pair = (Other, (cls, Other))\n_, (make, _) = pair\nreturn (lambda: make('zz_code'))()",
        "if (make := cls): return (lambda: make('zz_code'))()",
        "return (lambda make=cls: make('zz_code'))()",
        "def build(*, make=cls): return make('zz_code')\nreturn build()",
        "make = cls\ncls = Other\nreturn (lambda: make('zz_code'))()",
        "a = cls\ndef outer():\n    b = a\n    return lambda: b('zz_code')\nreturn outer()()",
        "def build(): return make('zz_code')\nmake = cls\nreturn build()",
    ],
)
def test_closure_follows_receiver_aliases_to_the_positional_code(body: str) -> None:
    source = (
        "class Other: pass\nclass Entry:\n    def __init__(self, error_code): pass\n"
        "    @classmethod\n    def high(cls):\n" + textwrap.indent(body, "        ")
    )
    sites = _code_sites("planted.py", source)
    assert [(site.literals, site.issue) for site in sites] == [(("zz_code",), None)]


@pytest.mark.parametrize(
    ("header", "body", "callee"),
    [
        ("@classmethod\ndef high(cls):", "original = cls\ncls = Other\nbuild = lambda: cls('zz_code')\ncls = original", "cls"),
        ("@classmethod\ndef high(cls):", "original = cls\ncls = Other\ndef build(): return cls('zz_code')\ncls = original", "cls"),
        ("def copy(self):", "original = self\nself = Other()\ndef build(): return type(self)('zz_code')\nself = original", "type(self)"),
        ("@classmethod\ndef high(cls):", "make = cls\nmake = Other\nbuild = lambda: make('zz_code')", "make"),
        ("@classmethod\ndef high(cls):", "make = cls\nmake = unknown()\nbuild = lambda: make('pipeline_cycle')", "make"),
        (
            "@classmethod\ndef high(cls):",
            "def build():\n    nonlocal cls\n    entry = cls('zz_code')\n    cls = Other\n    return entry",
            "cls",
        ),
        (
            "@classmethod\ndef high(cls):",
            "make = cls\ndef build():\n    nonlocal make\n    make = make\n    return make('zz_code')",
            "make",
        ),
        ("@classmethod\ndef high(cls):", "def make(error_code): pass\ndef build(): return make('zz_code')\nmake = Other", "make"),
    ],
)
def test_closure_with_multiple_receiver_values_requires_review(header: str, body: str, callee: str) -> None:
    source = "class Other: pass\nclass Entry:\n    def __init__(self, error_code): pass\n"
    source += textwrap.indent(header, "    ") + "\n" + textwrap.indent(body + "\nreturn build()", "        ")
    sites = _code_sites("planted.py", source)
    assert [(site.expression, site.issue) for site in sites] == [(callee, "ambiguous callee")]


def test_closure_over_plain_local_is_not_an_entry_constructor() -> None:
    source = (
        "class Other: pass\nclass Entry:\n    def __init__(self, error_code): pass\n"
        "    @classmethod\n    def high(cls):\n        make = Other\n        return (lambda: make('zz_code'))()"
    )
    assert not _code_sites("planted.py", source)


@pytest.mark.parametrize(
    ("method", "body"),
    [
        ("def __new__(owner, component, error_code=None): ...", "return Entry.__new__(Entry, 'plugin_options_invalid', 'zz_new_code')"),
        (
            "@classmethod\ndef high(owner, component, error_code=None): ...",
            "make = Entry.high\nreturn make('plugin_options_invalid', 'zz_new_code')",
        ),
        ("@staticmethod\ndef high(component, error_code=None): ...", "return entry.high('plugin_options_invalid', 'zz_new_code')"),
    ],
)
def test_method_calls_select_the_positional_code(method: str, body: str) -> None:
    source = f"class Entry:\n{textwrap.indent(method, '    ')}\ndef f(entry: Entry):\n{textwrap.indent(body, '    ')}"
    sites = _code_sites("planted.py", source)
    assert _unregistered_literals(sites) == {("planted.py", "f", "zz_new_code")}
    assert not _unreviewed_forwarders(sites)


@pytest.mark.parametrize(
    ("header", "constructor"),
    [("@classmethod\ndef make(cls):", "cls"), ("def make(self):", "type(self)"), ("def make(self):", "self.__class__")],
)
@pytest.mark.parametrize("base", ["Mixin", "Intermediate"])
@pytest.mark.parametrize("code", ["zz_mixin", "plugin_options_invalid"])
def test_mixin_constructor_requires_review_for_possible_entry_subclasses(header: str, constructor: str, base: str, code: str) -> None:
    method = textwrap.indent(f"{header} return {constructor}({code!r})", "    ")
    source = f"class Mixin:\n{method}\nclass Intermediate(Mixin): pass\n"
    assert not _code_sites("planted.py", source)
    sites = _code_sites("planted.py", source + f"class Entry({base}):\n    def __init__(self, error_code): pass")
    assert [(site.function, site.expression, site.issue) for site in sites] == [("make", constructor, "ambiguous callee")]


def test_lambda_token_review_uses_enclosing_declaration_and_local_bindings() -> None:
    source = "def emit(error_code): ...\ndef f(): return lambda emit: 'error_code' in keys(emit)"
    review = (("planted.py", "f", "'error_code' in keys(emit)"), "Presence check")
    census = CodeCensus({"planted.py": source}, token_exclusions=(review,))
    assert census.sites() == []
    assert not census.stale_exclusions
    captured = CodeCensus({"planted.py": source.replace("lambda emit:", "lambda:")}, token_exclusions=(review,))
    assert [(site.function, site.expression, site.issue) for site in captured.sites()] == [("f", "emit", "ambiguous callee")]


def test_conditional_receiver_rebinding_keeps_the_original_alternative() -> None:
    source = (
        "class Other: pass\n"
        "class Entry:\n"
        "    def __init__(self, error_code): pass\n"
        "    @classmethod\n"
        "    def make(owner, flag):\n"
        "        if flag: owner = Other\n"
        "        return owner('zz_code')\n"
    )
    assert _unreviewed_forwarders(_code_sites("planted.py", source)) == {("planted.py", "make", "ambiguous callee: owner (line 7)")}


@pytest.mark.parametrize(
    "body",
    [
        "make = functools.partial(ValidationEntry, component, 'm', 'high')\n    return make('zz_partial')",
        "table = {'high': ValidationEntry}\n    return table['high'](component, 'm', 'high', 'zz_table')",
        "return wrapper(ValidationEntry)",
        "factory.make = ValidationEntry",
    ],
)
def test_emitter_as_value_requires_review(body: str) -> None:
    signature = "def ValidationEntry(component, message, severity, error_code=None): ...\n"
    source = signature + f"def f(component):\n    {body}\n"
    assert ("planted.py", "f", "ambiguous callee: ValidationEntry (line 3)") in _unreviewed_forwarders(_code_sites("planted.py", source))
    direct = signature + "def f(component): return ValidationEntry(component, 'm', 'high', 'zz_direct')"
    assert _unregistered_literals(_code_sites("planted.py", direct)) == {("planted.py", "f", "zz_direct")}


@pytest.mark.parametrize(
    "write",
    [
        "payload.error_code += suffix",
        "payload['error_code'] += suffix",
        "error_code = 'zz_unused'",
        "error_code = payload.error_code = 'pipeline_cycle'",
        "payload.get('error_code', fallback)",
        "payload.get('error_code', default=unknown())",
        "payload.get('error_code', default=None, extra=True)",
        "payload.get('error_code', None, default=None)",
        "payload.pop('error_code', False)",
        "return {key: ('zz_cmp_key' if key == 'error_code' else value) for key, value in payload.items()}",
        "for key in payload:\n        if key == 'error_code': out[key] = 'zz_cmp_loop'",
        "if (found := next((k for k in payload if k == 'error_code'), None)) is not None: out[found] = 'zz_walrus'",
        "return {key: value for key, value in (('component', x), ('error_code', 'zz_dictcomp'))}",
        "return dict([('error_code', 'zz_pairs')])",
        'return ("error" "_code", "zz")',
        "return ['error_code', 'zz']",
        "return build('error_code', 'zz')",
        "return {'error_code': value for value in values}",
        "return ['error_code' for value in values]",
        "return payload.get('other', 'error_code')",
        "return 'error_code'[0]",
        "return build('error_code') == payload",
        "return {'other': 'error_code'}",
        "return payload.setdefault('other', 'error_code')",
    ],
)
def test_tripwire_reports_unmapped_write_at_its_own_location(write: str) -> None:
    source = f"def f(payload):\n    payload['error_code'] = 'pipeline_cycle'\n    {write}\n"
    sites = _code_sites("planted.py", source)
    assert [site.issue for site in sites if site.issue] == ["unmapped write"]
    line = 3 + write.count("\n")
    assert any(f"planted.py:{line}:" in detail for _, _, detail in _unreviewed_forwarders(sites))
    assert not _unreviewed_forwarders(_code_sites("planted.py", source.replace(write, "return {'error_code': 'pipeline_cycle'}")))


@pytest.mark.parametrize(
    "expression",
    ["dict(source)", "dict(pairs)", "{**source}", "{k: v for k, v in source.items()}", "source.copy()", "copy(source)"],
)
def test_tripwire_ignores_copies_without_code_tokens(expression: str) -> None:
    census = _census({"composer/example.py": f"def f(source, pairs): return {expression}"})
    assert census.sites() == []
    assert not census.writes


@pytest.mark.parametrize("expression", ['{**entry, "error_code": "zz"}', 'payload.update({"error_code": "zz"})'])
def test_tripwire_checks_explicit_codes_in_mapping_updates(expression: str) -> None:
    path = "composer/example.py"
    for code in ("pipeline_cycle", "zz"):
        census = _census({path: f"def f(entry, payload): return {expression.replace('zz', code)}"})
        sites = census.sites()
        assert [write.site for write in census.writes] == sites
        assert not _unreviewed_forwarders(sites)
        assert _unregistered_literals(sites) == ({(path, "f", code)} if code == "zz" else set())


@pytest.mark.parametrize(
    "read",
    [
        "x['error_code']",
        "x.get('error_code')",
        "x.get('error_code', None)",
        "x.get('error_code', default=None)",
        "x.pop('error_code')",
        "x.pop('error_code', None)",
        "x.error_code",
        "error_code",
    ],
)
def test_tripwire_exempts_only_the_read_position(read: str) -> None:
    census = _census({"planted.py": f"def f(x, error_code): return {read}, ('error_code', 'zz')"})
    sites = census.sites()
    assert [site.issue for site in sites] == ["unmapped write"]
    assert len(census.writes) == 1
    assert census.exempt_reads == 1


@pytest.mark.parametrize("comparison", ["'error_code' in x", "'error_code' not in x", "x == 'error_code'", "'error_code' != x"])
def test_tripwire_requires_review_of_comparisons(comparison: str) -> None:
    sources = {"planted.py": f"def f(x): return {comparison}"}
    assert [site.issue for site in _census_sites(sources)] == ["unmapped write"]
    review = (("planted.py", "f", comparison), "Presence or equality check only")
    census = CodeCensus(sources, token_exclusions=(review,))
    assert census.sites() == []
    assert not census.stale_exclusions and not census.exempt_reads


@pytest.mark.parametrize(("method", "prefix"), [("get", ""), ("pop", ""), ("get", "default=")])
def test_decoder_lookup_defaults_are_incomplete_alternatives(method: str, prefix: str) -> None:
    path = "sessions/protocol.py"
    function = "decode_stored_composition_validation_errors"
    current = (_WEB / path).read_text()
    key = 'item["error_code"]'
    assert current.count(key) == 1
    for default, expected in (("None", ()), ("'zz_decoder_default'", ("zz_decoder_default",)), ("unknown()", ())):
        changed = current.replace(key, f"item.{method}('error_code', {prefix}{default})")
        sites = [site for site in _code_sites(path, changed) if site.function == function]
        assert [(site.literals, site.is_literal) for site in sites if site.expression == "error_code"] == [(expected, False)]
        assert _unregistered_literals(sites) == {(path, function, code) for code in expected}
        assert [site.issue for site in sites if site.issue] == ([] if default == "None" else ["unmapped write"])


def test_token_review_covers_one_occurrence_and_reports_stale_reviews() -> None:
    path = "sessions/models.py"
    column = "Column('error_code', String, nullable=True)"
    for source, line in ((column, None), (column.replace("True", "False"), 1), (f"{column}\n{column}", 2)):
        census = _census({path: source})
        assert [site.line for site in census.sites() if site.issue] == ([] if line is None else [line])
        assert any(key[0] == path for key in census.stale_exclusions) == (line == 1)


def test_unresolved_branch_cannot_borrow_a_reviewed_tuple_source() -> None:
    path = "composer/tools/transforms.py"
    source = (
        "def _execute_upsert_node(flag):\n"
        "    fallback = 'zz_local_alias'\n"
        "    alias = fallback\n"
        "    error_code = alias\n"
        "    if flag: message, error_code = unknown()\n"
        "    return {'error_code': error_code}\n"
    )
    sites = _code_sites(path, source)
    assert _unregistered_literals(sites) == {(path, "_execute_upsert_node", "zz_local_alias")}
    assert _unreviewed_forwarders(sites) == {(path, "_execute_upsert_node", "error_code")}


@pytest.mark.parametrize(
    "replacement",
    [
        '("blocked", "zz_prevalidation")',
        "other()",
        "original if flag else other()",
        'original if flag else ("blocked", "pipeline_cycle")',
        "_row_union_node_contract_error(node)",
        "(None, original[0])",
    ],
)
def test_indexed_consumer_requires_its_actual_producer(replacement: str) -> None:
    path = "composer/tools/transforms.py"
    common = "composer/tools/_common.py"
    original = "_prevalidate_transform_for_context(context, plugin, review_options)"
    assignment = f"prevalidation_error = {original}"
    current = (_WEB / path).read_text()
    assert assignment in current
    changed = current.replace(assignment, "prevalidation_error = " + replacement.replace("original", original), 1)
    assert current != changed
    key = (path, "_execute_upsert_node", "prevalidation_error[1]")
    for source in (current, changed):
        census = _census({path: source, common: (_WEB / common).read_text()})
        sites = census.sites()
        assert (key in _unreviewed_forwarders(sites)) == (source == changed)
        if source == changed:
            assert "tuple consumer does not match producer" in _upstream_failures(census, sites)[key]
        if source == changed and "zz_prevalidation" in replacement:
            assert _unregistered_literals([site for site in sites if site.key == key]) == {(path, key[1], "zz_prevalidation")}


@pytest.mark.parametrize("annotation", ["", ": str"])
def test_validation_entry_wire_store_is_censused(annotation: str) -> None:
    path = "composer/state.py"
    current = (_WEB / path).read_text()
    original = 'result["error_code"] = self.error_code'
    assert current.count(original) == 1
    changed = f'result["error_code"]{annotation} = self.error_code if self.component != "rejected_mutation" else "zz_wire_fallback"'
    wire = [site for site in _code_sites(path, current) if site.function == "to_dict"]
    assert [(site.expression, site.is_literal) for site in wire] == [("self.error_code", True)]
    assert (path, "to_dict", "zz_wire_fallback") in _unregistered_literals(_code_sites(path, current.replace(original, changed)))


@pytest.mark.parametrize("code", ["prompt_file_review_stale", "prompt_file_approval_stale"])
def test_prompt_file_review_http_code_escape_is_detected(code: str) -> None:
    planted = f"def tool():\n    return {{'error_code': {code!r}}}\n"
    assert _route_code_escapes(_code_sites("composer/planted.py", planted)) == {("composer/planted.py", "tool", code)}
    control = planted.replace(code, "plugin_options_invalid")
    assert _route_code_escapes(_code_sites("composer/planted.py", control)) == set()


_ERROR_FAMILY = {
    "errors.py": (
        "class Refusal(Exception):\n    error_code = 'plugin_options_invalid'\n"
        "class Specific(Refusal):\n    error_code = 'fabricated_secret'\n"
        "class Inherited(Specific): pass\n"
    ),
    "consumer.py": (
        "from .errors import Refusal, Inherited\n"
        "def caught():\n    try: run()\n    except Refusal as exc: return {'error_code': exc.error_code}\n"
        "def typed(exc: Refusal): return {'error_code': exc.error_code}\n"
        "def narrower(exc: Inherited): return {'error_code': exc.error_code}\n"
        "def fixed(): return {'error_code': Refusal.error_code}\n"
    ),
}


@pytest.mark.parametrize("code", ["pipeline_cycle", "zz_subclass_only"], ids=["registered", "unregistered"])
def test_class_constant_forwarders_include_indirect_overrides(code: str) -> None:
    plant = f"from .errors import Inherited as Parent\nclass Child(Parent):\n    error_code = {code!r}\n"
    sites = _census_sites({**_ERROR_FAMILY, "child.py": plant})
    assert {site.function: set(site.literals) for site in sites} == {
        "caught": {"plugin_options_invalid", "fabricated_secret", code},
        "typed": {"plugin_options_invalid", "fabricated_secret", code},
        "narrower": {"fabricated_secret", code},
        "fixed": {"plugin_options_invalid"},
    }
    assert _unreviewed_forwarders(sites) == set()
    expected = {("consumer.py", name, code) for name in ("caught", "typed", "narrower")} if code == "zz_subclass_only" else set()
    assert _unregistered_literals(sites) == expected


def test_external_subclass_leaves_class_constant_forwarders_unresolved() -> None:
    external = "from elspeth.web.errors import Inherited\nclass Outside(Inherited): pass\n"
    sites = _census(_ERROR_FAMILY, dependencies={"elspeth/other.py": external}).sites()
    assert _unreviewed_forwarders(sites) == {("consumer.py", name, "exc.error_code") for name in ("caught", "typed", "narrower")}
    assert all(site.issue and "elspeth/other.py" in site.issue for site in sites if site.function != "fixed")
    assert _unreviewed_forwarders(_census_sites({**_ERROR_FAMILY, "inside.py": external})) == set()


def test_dynamic_override_keeps_known_constants_but_requires_review() -> None:
    plant = "from .errors import Inherited\nclass Child(Inherited):\n    error_code = lookup()\n"
    sites = _census_sites({**_ERROR_FAMILY, "child.py": plant})
    assert _unreviewed_forwarders(sites) == {("consumer.py", name, "exc.error_code") for name in ("caught", "typed", "narrower")}
    assert all("fabricated_secret" in site.literals for site in sites if site.function != "fixed")


def test_known_class_does_not_mask_an_unknown_exception_in_a_tuple() -> None:
    source = (
        "from .errors import Refusal\nfrom elsewhere import Other\n"
        "def caught():\n    try: run()\n    except (Refusal, Other) as exc: return {'error_code': exc.error_code}\n"
    )
    sites = _census_sites({**_ERROR_FAMILY, "consumer.py": source})
    assert _unreviewed_forwarders(sites) == {("consumer.py", "caught", "exc.error_code")}
    assert set(sites[0].literals) == {"plugin_options_invalid", "fabricated_secret"}


@pytest.mark.parametrize(
    ("source", "function"),
    [
        pytest.param(
            "def f(flag):\n    code = CODE if flag else None\n    return {'error_code': code}\n",
            "f",
            id="local",
        ),
        pytest.param("def f(code=CODE):\n    return {'error_code': code}\n", "f", id="default"),
        pytest.param(
            "def emit(code):\n    return {'error_code': code}\ndef f():\n    return emit(CODE)\n",
            "f",
            id="positional-parameter",
        ),
        pytest.param(
            "from dataclasses import dataclass\n@dataclass\nclass Entry:\n    text: str\n    error_code: str\n"
            "    def wire(self):\n        return {'error_code': self.error_code}\n"
            "def f():\n    return Entry('message', CODE)\n",
            "f",
            id="positional-field",
        ),
        pytest.param(
            "import origins as o\nfrom origins import ALIAS as other\n"
            "def f(flag):\n    return {'error_code': o.ALIAS if flag else other}\n",
            "f",
            id="import-chain",
        ),
    ],
)
@pytest.mark.parametrize("code", ["zz_planted_unregistered", "plugin_options_invalid"])
def test_instrument_resolves_planted_sources(source: str, function: str, code: str) -> None:
    sources = {
        "planted.py": source.replace("CODE", repr(code)),
        "origins.py": f"VALUE = {code!r}\nALIAS = VALUE\n",
    }
    sites = _census_sites(sources)
    assert _unregistered_literals(sites) == ({("planted.py", function, code)} if code.startswith("zz_") else set())
    assert _unreviewed_forwarders(sites) == set()


def test_instrument_fails_closed_on_an_ambiguous_callee() -> None:
    caller = "def f():\n    return emit('plugin_options_invalid')\n"
    emitter = "def emit(code):\n    return {'error_code': code}\n"
    sources = {"planted.py": caller, "first.py": emitter, "second.py": emitter}
    # Give both definitions an input so the only finding is the ambiguous call.
    sources["first.py"] += caller
    sources["second.py"] += caller
    assert _unreviewed_forwarders(_census_sites(sources)) == {("planted.py", "f", "ambiguous callee: emit (line 2)")}
    del sources["second.py"]
    assert _unreviewed_forwarders(_census_sites(sources)) == set()


def test_conditional_callable_alias_with_valid_defaults_requires_review() -> None:
    source = (
        "def one(code='plugin_options_invalid'): return {'error_code': code}\n"
        "def two(code='pipeline_cycle'): return {'error_code': code}\n"
        "def f(flag):\n    alias = one if flag else two\n    return alias('zz_ambiguous')\n"
    )
    assert _unreviewed_forwarders(_code_sites("planted.py", source)) == {("planted.py", "f", "ambiguous callee: alias (line 5)")}
    direct = _code_sites("planted.py", source.replace("one if flag else two", "one"))
    assert not _unreviewed_forwarders(direct)
    assert _unregistered_literals(direct) == {("planted.py", "f", "zz_ambiguous")}


def test_bound_callable_alias_preserves_the_receiver_offset() -> None:
    source = (
        "class Builder:\n"
        "    def emit(self, code='pipeline_cycle'): return {'error_code': code}\n"
        "    def f(self):\n        write = self.emit\n        return write('zz_write')\n"
    )
    sites = _code_sites("planted.py", source)
    assert _unregistered_literals(sites) == {("planted.py", "f", "zz_write")}
    assert not _unreviewed_forwarders(sites)
    assert not _unregistered_literals(_code_sites("planted.py", source.replace("zz_write", "pipeline_cycle")))


def test_conditional_alias_checks_a_shared_keyword_only_code_for_both_targets() -> None:
    source = (
        "def one(*, error_code): return {'error_code': error_code}\n"
        "def two(*, error_code): return {'error_code': error_code}\n"
        "def f(flag):\n    alias = one if flag else two\n    return alias(error_code='zz_shared')\n"
    )
    census = _census({"planted.py": source})
    sites = census.sites()
    assert not _unreviewed_forwarders(sites)
    for target in ("one", "two"):
        assert _unregistered_literals(census.source_sites[CodeSlot("planted.py", target)]) == {("planted.py", "f", "zz_shared")}


def test_instrument_follows_nested_bound_method_and_keyword_calls() -> None:
    source = (
        "class Other:\n    def add(self, message): ...\n"
        "class Builder:\n"
        "    def run(self, other: Other):\n"
        "        def add(code):\n            return self.emit(code)\n"
        "        other.add('zz_not_a_code')\n"
        "        return add(code='zz_bound_code')\n"
        "    def emit(self, code, /):\n        return {'error_code': code}\n"
    )
    sites = _code_sites("planted.py", source)
    assert _unregistered_literals(sites) == {("planted.py", "run", "zz_bound_code")}
    assert _unreviewed_forwarders(sites) == set()


def test_instrument_keeps_a_mixed_local_unresolved() -> None:
    source = "def f():\n    code = 'plugin_options_invalid'\n    code = external()\n    return {'error_code': code}\n"
    sites = _code_sites("planted.py", source)
    assert _unregistered_literals(sites) == set()
    assert _unreviewed_forwarders(sites) == {("planted.py", "f", "code")}


def test_instrument_keeps_a_cyclic_import_unresolved() -> None:
    sites = _census_sites(
        {
            "planted.py": "from origins import ALIAS\ndef f():\n    return {'error_code': ALIAS}\n",
            "origins.py": "from planted import ALIAS\n",
        }
    )
    assert _unregistered_literals(sites) == set()
    assert _unreviewed_forwarders(sites) == {("planted.py", "f", "ALIAS")}


@pytest.mark.parametrize("bad_member", ["", "    BAD = 'zz_enum_unregistered'\n"])
def test_instrument_checks_every_member_of_a_forwarded_enum(bad_member: str) -> None:
    source = (
        "from enum import StrEnum\n"
        "class Reason(StrEnum):\n    OK = 'plugin_options_invalid'\n"
        f"{bad_member}def f():\n    return {{'error_code': Reason.OK.value}}\n"
    )
    sites = _code_sites("planted.py", source)
    assert _unregistered_literals(sites) == ({("planted.py", "f", "zz_enum_unregistered")} if bad_member else set())
    assert _unreviewed_forwarders(sites) == set()


def test_instrument_checks_a_literal_parameter_vocabulary() -> None:
    source = (
        "from typing import Literal\n"
        "type Reason = Literal['plugin_options_invalid', 'zz_literal_unregistered']\n"
        "def f(reason: Reason):\n    return {'error_code': reason}\n"
    )
    sites = _code_sites("planted.py", source)
    assert _unregistered_literals(sites) == {("planted.py", "f", "zz_literal_unregistered")}
    assert _unreviewed_forwarders(sites) == set()


@pytest.mark.parametrize(
    ("path", "code", "unregistered", "escaped"),
    [
        (_ROUTE_MODULE, "zz_route_unregistered", True, False),
        (_ROUTE_MODULE, "prompt_file_stale", False, False),
        ("planted.py", "prompt_file_stale", True, True),
        ("planted.py", "prompt_file_too_large", False, False),
        (_ROUTE_MODULE, "plugin_options_invalid", True, False),
    ],
)
def test_instrument_enforces_the_route_boundary(path: str, code: str, unregistered: bool, escaped: bool) -> None:
    source = f"def refuse(status, code):\n    return {{'error_code': code}}\ndef f():\n    return refuse(409, {code!r})\n"
    sites = _code_sites(path, source)
    assert _unregistered_literals(sites) == ({(path, "f", code)} if unregistered else set())
    assert _route_code_escapes(sites) == ({(path, "f", code)} if escaped else set())
    assert _unreviewed_forwarders(sites) == set()


@pytest.mark.parametrize("code", ["prompt_file_stale", "prompt_file_too_large"])
def test_instrument_checks_the_route_boundary_through_a_parameter(code: str) -> None:
    sources = {
        _ROUTE_MODULE: f"from other import emit\ndef send():\n    return emit({code!r})\n",
        "other.py": "def emit(code):\n    return {'error_code': code}\n",
    }
    sites = _census_sites(sources)
    expected = {("other.py", "emit", code)} if code == "prompt_file_stale" else set()
    assert _unregistered_literals(sites) == expected
    assert _route_code_escapes(sites) == expected
    assert _unreviewed_forwarders(sites) == set()


_EXPLANATION_SIGNATURE = "def _explanation_with_code_payload(error_text, error_code, explanation, suggested_fix): ...\n"


def test_save_route_annotation_cannot_supply_a_missing_refusal() -> None:
    current = (_WEB / _ROUTE_MODULE).read_text()
    old, new = '"prompt_file_retained"', '"prompt_file_stale"'
    changed = current.replace(old, new).replace(new, old, 1)
    census = _census({_ROUTE_MODULE: changed})
    sites = census.sites()
    assert PROMPT_SAVE_REFUSAL_CODES - _save_refusal_codes(census) == {"prompt_file_retained"}
    assert PROMPT_SAVE_REFUSAL_CODES - {value for site in sites for value in site.literals} == {"prompt_file_retained"}


def test_accidental_registration_does_not_permit_route_code_escape(monkeypatch: pytest.MonkeyPatch) -> None:
    code = "prompt_file_retained"
    monkeypatch.setitem(globals(), "REGISTERED_ERROR_CODES", REGISTERED_ERROR_CODES | {code})
    sites = _code_sites("composer/example.py", "def foo():return {'error_code':'prompt_file_retained'}")
    assert _route_code_escapes(sites) == {("composer/example.py", "foo", code)}
    with pytest.raises(AssertionError):
        TestRegistryCensus().test_route_only_codes_stay_in_the_prompt_text_route()


def _save_refusal_codes(census: CodeCensus) -> set[str]:
    return {code for site in census.argument_sites[_SAVE_REFUSAL] if not site.closed for code in site.literals}


class TestRegistryCensus:
    def test_web_error_code_fields_have_no_indexed_non_web_bases(self) -> None:
        census, _ = _live_snapshot()
        assert not census.non_web_code_bases()

    def test_every_code_write_is_mapped_or_explained(self) -> None:
        census, sites = _live_snapshot()
        assert census.writes and census.exempt_reads
        assert not census.stale_exclusions
        assert not [site.expression for site in sites if site.issue == "unmapped write"]
        assert all((write.site is not None) != bool(write.exclusion) for write in census.writes)
        assert {write.site for write in census.writes if write.site is not None} <= set(sites)
        assert not _unreviewed_forwarders(sites)

    def test_instrument_sees_known_producers(self) -> None:
        sites = _live_code_sites()
        codes = {code for site in sites for code in site.literals}
        # Keyword producer, positional ``_err`` producer, and dict-key producer.
        assert "plugin_options_invalid" in codes
        assert "pipeline_cycle" in codes
        assert "schema_contract_violation" in codes
        # Producers outside ``web/composer`` whose codes reach tool responses.
        assert "profile_alias_used_as_bucket" in codes
        assert "fabricated_secret" in codes

    def test_exclusions_skip_only_what_they_name(self) -> None:
        paths = {site.path for site in _live_code_sites()}
        assert not any(path.startswith("_acceptance_common/") for path in paths)
        assert "plugin_policy/validation.py" in paths
        assert "execution/_validation_authoring.py" in paths
        assert not _is_excluded(Path("composer/ordinary.py"))

    def test_instrument_flags_a_planted_unregistered_code(self) -> None:
        planted = "def f(state):\n    return _failure_result(state, 'm', error_code='zz_planted_unregistered')\n"
        assert _unregistered_literals(_code_sites("planted.py", planted)) == {("planted.py", "f", "zz_planted_unregistered")}

    def test_instrument_flags_a_planted_positional_code(self) -> None:
        planted = (
            "from typing import NamedTuple\n"
            "class ValidationEntry(NamedTuple):\n    component: str\n    message: str\n    severity: str\n    error_code: str\n"
            "_err = ValidationEntry\ndef f():\n    return _err('c', 'm', 'high', 'zz_positional_unregistered')\n"
        )
        assert _unregistered_literals(_code_sites("planted.py", planted)) == {("planted.py", "f", "zz_positional_unregistered")}

    @pytest.mark.parametrize("code_argument", ["'zz_explanation_unregistered'", "error_code='zz_explanation_unregistered'"])
    def test_instrument_checks_only_the_code_argument_of_the_explanation_helper(self, code_argument: str) -> None:
        planted = (
            _EXPLANATION_SIGNATURE + "def f():\n    return _explanation_with_code_payload("
            f"'not_a_code_echo', {code_argument}, explanation='not_a_code_explanation', suggested_fix='not_a_code_fix')\n"
        )
        assert _unregistered_literals(_code_sites("planted.py", planted)) == {("planted.py", "f", "zz_explanation_unregistered")}

    @pytest.mark.parametrize("other_code", ["plugin_unavailable", "zz_branch_unregistered"])
    def test_instrument_ignores_condition_strings_but_checks_both_code_values(self, other_code: str) -> None:
        planted = (
            "def f(state, reason):\n"
            "    return _failure_result(state, 'm', error_code='plugin_options_invalid' "
            f"if reason == 'zz_condition_literal' else {other_code!r})\n"
        )
        sites = _code_sites("planted.py", planted)
        assert sites[0].literals == (other_code, "plugin_options_invalid")
        assert _unregistered_literals(sites) == (
            set() if other_code == "plugin_unavailable" else {("planted.py", "f", "zz_branch_unregistered")}
        )
        assert _unreviewed_forwarders(sites) == set()

    def test_instrument_flags_a_planted_code_emitted_through_a_module_constant(self) -> None:
        planted = "ZZ_CODE = 'zz_constant_unregistered'\ndef f():\n    return ValidationError(message='m', error_code=ZZ_CODE)\n"
        assert _unregistered_literals(_code_sites("planted.py", planted)) == {("planted.py", "f", "zz_constant_unregistered")}
        assert _unreviewed_forwarders(_code_sites("planted.py", planted)) == set()

    def test_instrument_accepts_a_registered_code_emitted_through_a_module_constant(self) -> None:
        planted = "ZZ_CODE = 'fabricated_secret'\ndef f():\n    return ValidationError(message='m', error_code=ZZ_CODE)\n"
        assert _unregistered_literals(_code_sites("planted.py", planted)) == set()
        assert _unreviewed_forwarders(_code_sites("planted.py", planted)) == set()

    @pytest.mark.parametrize(
        ("prelude", "expression"), [("from elsewhere import ZZ_CODE\n", "ZZ_CODE"), ("import codes\n", "codes.ZZ_CODE")]
    )
    def test_instrument_flags_a_code_constant_it_cannot_read_as_an_unreviewed_forwarder(self, prelude: str, expression: str) -> None:
        planted = f"{prelude}def f():\n    return ValidationError(message='m', error_code={expression})\n"
        assert _unregistered_literals(_code_sites("planted.py", planted)) == set()
        assert _unreviewed_forwarders(_code_sites("planted.py", planted)) == {("planted.py", "f", expression)}

    def test_instrument_flags_a_planted_unreviewed_forwarder(self) -> None:
        planted = "def f(state, code):\n    return _failure_result(state, 'm', error_code=code)\n"
        assert _unreviewed_forwarders(_code_sites("planted.py", planted)) == {("planted.py", "f", "code")}

    @pytest.mark.parametrize("expression", ["named_code", "matched_code", "code"])
    def test_diagnostic_code_forwarder_is_reviewed_at_its_exact_site(self, expression: str) -> None:
        source = f"def _execute_explain_validation_error():\n    return {{'error_code': {expression}}}\n"
        sites = _code_sites("composer/tools/generation.py", source)
        assert len(sites) == 1 and not sites[0].is_literal, "probe premise: one nonliteral forwarding site"
        assert _unreviewed_forwarders(sites) == set()

    def test_live_diagnostic_codes_are_censused_in_the_helper_and_all_callers(self) -> None:
        path = "composer/tools/generation.py"
        handler = "_execute_explain_validation_error"
        helper = "_explanation_with_code_payload"
        sites = [site for site in _code_sites(path, (_WEB / path).read_text()) if site.function in {handler, helper}]
        assert [(site.function, site.expression) for site in sites if not site.is_literal] == [
            (handler, "named_code"),
            (handler, "matched_code"),
            (handler, "code"),
        ]
        assert [(site.function, site.expression) for site in sites if site.is_literal] == [(helper, "error_code")]
        assert _unreviewed_forwarders(sites) == set()

    @pytest.mark.parametrize("expression", ["named_code", "matched_code", "code"])
    @pytest.mark.parametrize("changed", ["expression", "function", "path"])
    def test_diagnostic_code_forwarder_review_does_not_cover_a_changed_site(self, expression: str, changed: str) -> None:
        path = "composer/tools/generation.py"
        function = "_execute_explain_validation_error"
        if changed == "expression":
            expression = f"{expression}_unreviewed"
        elif changed == "function":
            function = "_execute_unreviewed_diagnostic"
        else:
            path = "composer/tools/unreviewed_generation.py"
        source = (
            _EXPLANATION_SIGNATURE
            + f"def {function}():\n    return _explanation_with_code_payload(error_text, {expression}, explanation, suggested_fix)\n"
        )
        assert _unreviewed_forwarders(_code_sites(path, source)) == {(path, function, expression)}

    def test_every_emitted_literal_code_is_registered(self) -> None:
        assert _unregistered_literals(_live_code_sites()) == set()

    def test_route_only_codes_stay_in_the_prompt_text_route(self) -> None:
        census, sites = _live_snapshot()
        assert PROMPT_SAVE_REFUSAL_CODES & REGISTERED_ERROR_CODES == _SHARED_SAVE_CODES
        assert _route_code_escapes(sites) == set()
        assert _save_refusal_codes(census) == PROMPT_SAVE_REFUSAL_CODES

    def test_every_non_literal_code_site_is_a_reviewed_forwarder(self) -> None:
        assert _unreviewed_forwarders(_live_code_sites()) == set()

    def test_reviewed_forwarders_have_registered_upstream_codes(self) -> None:
        census, sites = _live_snapshot()
        assert "unresolved" not in _kind_counts(sites)
        assert _upstream_failures(census, sites) == {}

    def test_reviewed_forwarders_all_still_exist(self) -> None:
        live = {(site.path, site.function, site.expression) for site in _live_code_sites() if not site.is_literal}
        assert _REVIEWED_FORWARDERS - live == set()

    def test_prompt_file_review_codes_stay_on_the_http_paths(self) -> None:
        sites = _live_code_sites()
        assert PROMPT_FILE_REVIEW_HTTP_CODES.isdisjoint(REGISTERED_ERROR_CODES)
        assert {site.key for site in sites if PROMPT_FILE_REVIEW_HTTP_CODES.intersection(site.literals)} == _PROMPT_REVIEW_HTTP_SITES
        for site in sites:
            if site.key in _PROMPT_REVIEW_HTTP_SITES and site.expression == "exc.error_code":
                assert set(site.literals) == PROMPT_FILE_REVIEW_HTTP_CODES
        assert _route_code_escapes(sites) == set()

    def test_imported_advisor_signoff_code_is_registered(self) -> None:
        assert ADVISOR_SIGNOFF_BLOCKED_CODE in REGISTERED_ERROR_CODES

    def test_imported_required_control_coverage_code_is_registered(self) -> None:
        from elspeth.web.composer.error_codes import REQUIRED_CONTROL_COVERAGE_CODE

        assert REQUIRED_CONTROL_COVERAGE_CODE in REGISTERED_ERROR_CODES

    def test_forwarded_execution_code_sources_are_registered(self) -> None:
        from elspeth.web.interpretation_state import (
            INTERPRETATION_REVIEW_DRIFT_CODE,
            INTERPRETATION_REVIEW_PENDING_CODE,
            SOURCE_DATA_CONTRACT_ANALYSIS_LIMIT_CODE,
        )

        assert {
            INTERPRETATION_REVIEW_PENDING_CODE,
            INTERPRETATION_REVIEW_DRIFT_CODE,
            SOURCE_DATA_CONTRACT_ANALYSIS_LIMIT_CODE,
        } <= REGISTERED_ERROR_CODES
        assert {"web_scrape_private_network_not_allowed", "web_fetch_private_network_not_allowed"} <= REGISTERED_ERROR_CODES

    def test_instrument_does_not_read_fstring_fragments_as_codes(self) -> None:
        planted = "def f(state, c):\n    return _failure_result(state, 'm', error_code=f'{c}_zz_suffix')\n"
        sites = _code_sites("planted.py", planted)
        assert _unregistered_literals(sites) == set()
        assert _unreviewed_forwarders(sites) == {("planted.py", "f", "f'{c}_zz_suffix'")}

    @pytest.mark.parametrize("expression", ["diagnostic['code']", "error.error_code"])
    def test_source_proof_reuses_reviewed_code_forwarders(self, expression: str) -> None:
        source = f"def _source_proof_unavailable_validation():\n    return ValidationError(error_code={expression})\n"
        sites = _code_sites("composer/composition_completion.py", source)
        assert _unregistered_literals(sites) == set()
        assert _unreviewed_forwarders(sites) == set()

    @pytest.mark.parametrize(
        "expression",
        ["'zz_unregistered_source_proof'", "diagnostic['other_code']", "other_error.error_code"],
    )
    def test_source_proof_census_still_refuses_new_code_values(self, expression: str) -> None:
        source = f"def _source_proof_unavailable_validation():\n    return ValidationError(error_code={expression})\n"
        sites = _code_sites("composer/composition_completion.py", source)
        assert _unregistered_literals(sites) or _unreviewed_forwarders(sites)

    def test_subscript_value_does_not_hide_unregistered_literal_codes(self) -> None:
        source = (
            "def _source_proof_unavailable_validation():\n"
            "    return ValidationError(error_code=['plugin_options_invalid', 'zz_unregistered_source_proof'][0])\n"
        )
        sites = _code_sites("composer/composition_completion.py", source)
        assert _unregistered_literals(sites) == {
            ("composer/composition_completion.py", "_source_proof_unavailable_validation", "zz_unregistered_source_proof")
        }

    def test_source_proof_diagnostic_producer_refuses_unregistered_forwarded_code(self) -> None:
        from elspeth.web.composer.tools.generation import _blocking_diagnostic

        with pytest.raises(AssertionError, match="not registered"):
            _blocking_diagnostic(
                code="zz_unregistered_source_proof",
                message="Synthetic diagnostic.",
                suggested_repair="Retry the synthetic check.",
                evidence_locator={"source": "blob", "source_name": "source"},
            )

    def test_source_proof_forwards_registered_owned_diagnostics(self) -> None:
        from elspeth.web.composer.composition_completion import _source_proof_unavailable_validation
        from elspeth.web.composer.tools.generation import ProofUnavailable, _blocking_diagnostic

        codes = ("source_blob_unavailable", "csv_duplicate_headers")
        proof = ProofUnavailable(
            tuple(
                _blocking_diagnostic(
                    code=code,
                    message="Synthetic source diagnostic.",
                    suggested_repair="Retry the synthetic source check.",
                    evidence_locator={"source": "blob", "source_name": "source"},
                )
                for code in codes
            )
        )

        result = _source_proof_unavailable_validation(_empty_state(), proof, None)

        assert [error.error_code for error in result.errors[:2]] == list(codes)
        assert {error.error_code for error in result.errors} <= REGISTERED_ERROR_CODES


# ---------------------------------------------------------------------------
# Redaction behaviour
# ---------------------------------------------------------------------------


def _empty_state() -> CompositionState:
    return CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)


def _persisted_first_error(tool_name: str, error_code: str) -> dict[str, object]:
    result = _failure_result(_empty_state(), "Invalid option 'secretvalue'", error_code=error_code)
    redacted = redact_tool_call_response(tool_name, result.to_dict(), telemetry=NoopRedactionTelemetry())
    errors = redacted["validation"]["errors"]
    assert isinstance(errors, list)
    first = errors[0]
    assert isinstance(first, dict)
    return first


@pytest.mark.parametrize(
    ("tool_name", "error_code"),
    [
        ("set_source", "plugin_options_invalid"),
        ("upsert_node", "plugin_options_invalid"),
        ("set_output", "plugin_options_invalid"),
        ("set_pipeline", "plugin_options_invalid"),
        ("patch_source_options", "plugin_options_invalid"),
        ("set_source_from_blob", "plugin_options_invalid"),
        ("set_source_from_blobs", "plugin_options_invalid"),
        ("splice_transform", "plugin_options_invalid"),
        ("patch_output_options", "plugin_options_invalid"),
        ("patch_node_options", "plugin_options_invalid"),
        ("patch_node_options", "prompt_template_parts_required"),
        ("inspect_prompt_targets", "inspect_after_uncheckpointed_mutation"),
        ("wire_blob_inline_ref", "inline_blob_not_text"),
        ("wire_blob_inline_ref", "inline_blob_missing"),
        ("wire_blob_inline_ref", "inline_blob_not_ready"),
        ("wire_blob_inline_ref", "inline_blob_field_path_invalid"),
        ("wire_blob_inline_ref", "inline_blob_session_required"),
        ("wire_blob_inline_ref", "inline_blob_id_invalid"),
        ("update_blob", "blob_bound_update"),
        ("delete_blob", "blob_bound_delete"),
        # Plugin-policy and execution-validation codes (produced outside
        # web/composer) on option tools.
        ("upsert_node", "profile_alias_used_as_bucket"),
        ("upsert_node", "required_control_unavailable"),
        ("set_pipeline", "required_control_coverage"),
        ("set_pipeline", "source_data_contract_analysis_limit_exceeded"),
        ("patch_node_options", "llm_base_url_not_allowed"),
        ("set_source", "fabricated_secret"),
        ("set_source", "power_automate_origin_not_allowed"),
        ("set_output", "power_automate_origin_not_allowed"),
        ("set_pipeline", "source_path_policy_invalid"),
        ("set_pipeline", "sink_path_policy_invalid"),
        ("set_pipeline", "provider_config_path_policy_invalid"),
        ("set_pipeline", "source_binding_ambiguous"),
        ("set_pipeline", "source_binding_context_unavailable"),
        ("set_pipeline", "inline_source_content_conflict"),
        ("set_pipeline", "inline_source_csv_inspection_failed"),
        ("set_pipeline", "inline_source_comparison_incomplete"),
        ("set_pipeline", "credential_literal_forbidden"),
        ("set_pipeline", "source_blob_identity_invalid"),
        ("set_pipeline", "source_blob_unavailable"),
        ("set_pipeline", "source_blob_plugin_required"),
        ("set_pipeline", "source_blob_changed"),
        ("set_pipeline", "source_blob_encoding_invalid"),
        ("set_source_from_blob", "source_options_file_mismatch"),
        ("set_pipeline", "source_options_file_mismatch"),
        ("set_source_from_blobs", "source_blob_duplicate"),
        ("set_source_from_blobs", "source_blob_review_required"),
        ("patch_source_options", "source_binding_locked"),
        ("clear_source", "source_not_found"),
        ("get_blob_content", "blob_content_size_limit"),
    ],
)
def test_registered_code_survives_response_redaction(tool_name: str, error_code: str) -> None:
    entry = _persisted_first_error(tool_name, error_code)
    assert entry["error_code"] == error_code
    # The message stays redacted: only the closed code crosses.
    assert entry["message"] != "Invalid option 'secretvalue'"


# The 10 option-bearing tools (plan §1.2): R1 is decided on their rejection codes.
_OPTION_TOOLS = (
    "set_source",
    "patch_source_options",
    "set_source_from_blob",
    "set_source_from_blobs",
    "set_pipeline",
    "upsert_node",
    "splice_transform",
    "patch_node_options",
    "set_output",
    "patch_output_options",
)


@pytest.mark.parametrize("tool_name", _OPTION_TOOLS)
def test_unregistered_code_is_still_redacted(tool_name: str) -> None:
    entry = _persisted_first_error(tool_name, "zz_not_a_registered_code")
    assert entry["error_code"] == _REDACTED_TEXT


@pytest.mark.parametrize(
    "code",
    [
        "schema_validation",
        "discovery_only",
        "duplicate_resolved_interpretation",
        "rate_cap_per_session_day",
        "rate_cap_per_term",
        "blob_quota_exceeded",
        "discovery_no_gain",
        "terminal_call_not_alone",
    ],
)
def test_public_code_redaction_admits_only_the_current_spelling(code: str) -> None:
    assert _persisted_first_error("set_pipeline", code)["error_code"] == code
    assert _persisted_first_error("set_pipeline", code.upper())["error_code"] == _REDACTED_TEXT


@pytest.mark.parametrize("code", sorted(error_codes.TOOL_ARGUMENT_ERROR_CODES))
def test_argument_code_and_private_category_redact_in_their_own_fields(code: str) -> None:
    categories = (
        (ToolArgumentErrorCategory.SCHEMA_SHAPE, ToolArgumentErrorCategory.SCHEMA_BOUND)
        if code == "schema_validation"
        else (error_codes.ARGUMENT_CATEGORY_BY_CODE[code],)
    )
    assert _persisted_first_error("set_pipeline", code)["error_code"] == code
    assert _persisted_first_error("set_pipeline", code.upper())["error_code"] == _REDACTED_TEXT
    for category in categories:
        projection = redact_arg_error_response(
            error_class="ToolArgumentError",
            error_category=category,
            error_message="m",
            result={"success": False, "error_code": code, "error": "m"},
        )
        assert projection["error_category"] == category.value
        assert "error_code" not in projection
        visible = projection["result"]
        assert isinstance(visible, dict) and "error_code" not in visible


def test_invalid_connection_label_survives_mutation_audit_redaction() -> None:
    state = CompositionState(
        source=SourceSpec(plugin="csv", on_success="has space", options={}, on_validation_failure="discard"),
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )
    (label_error,) = (entry for entry in state.validate().errors if entry.error_code == "connection_label_invalid")
    result = execute_tool("set_metadata", {"patch": {"name": "Example"}}, state, _mock_catalog())
    assert result.success
    error_index = result.validation.errors.index(label_error)

    persisted = redact_tool_call_response("set_metadata", result.to_dict(), telemetry=NoopRedactionTelemetry())

    assert persisted["validation"]["errors"][error_index]["error_code"] == "connection_label_invalid"


def test_arg_error_projection_persists_the_category() -> None:
    projection = redact_arg_error_response(
        error_class="ToolArgumentError",
        error_category=ToolArgumentErrorCategory.SCHEMA_SHAPE,
        error_message="m",
    )
    assert projection["error_category"] == "schema_shape"
    assert projection["error_class"] == "ToolArgumentError"
