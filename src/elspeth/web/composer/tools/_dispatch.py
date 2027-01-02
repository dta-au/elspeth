"""Composer dispatch — the tool execution surface.

Tool registration is aggregated in ``_registry.py`` (the single site that
imports every plane's ``TOOLS_IN_MODULE`` tuple and derives the per-kind
declaration maps and name sets). This module hosts the dispatcher
(``execute_tool``), the LLM-facing tool-definitions emitter
(``get_tool_definitions``), and the import-time invariants on async / sync
registry separation, trailing-tool cache pin, and MANIFEST<->registry
set-equality.

Imports from ``_registry`` and ``discovery`` are for internal use inside
this module. Consumers needing the per-kind declaration maps or name sets
should reach for ``_registry`` directly — ``_dispatch.__all__`` lists
only what this module defines (``execute_tool``, ``get_tool_definitions``,
``_inject_prior_validation``).
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Final, Literal, cast

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import Engine

from elspeth.contracts.composer_audit import SCHEMA_VIOLATION_MAX_LOC_DEPTH, SchemaViolation, SchemaViolationCode, ToolArgumentErrorCategory
from elspeth.contracts.composer_effect_receipts import ComposerToolCall, ProposalAcceptance
from elspeth.contracts.composer_paths import McpConfiguredRootAuthority
from elspeth.contracts.composer_provider_request import FrozenToolDefinition, ToolDefinition
from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.freeze import deep_freeze, deep_thaw
from elspeth.contracts.secrets import WebSecretResolver
from elspeth.contracts.session_operation import SessionOperationContext
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.graph_recovery import component_name_clashes
from elspeth.web.composer.inline_prompt_limit import inline_prompt_refusal_message, new_long_inline_prompt
from elspeth.web.composer.protocol import REQUEST_INTERPRETATION_REVIEW_KIND_VALUES, ToolArgumentError
from elspeth.web.composer.received_arguments import DispatchableArguments, ReceivedToolArguments, ReviewedPipelineArguments
from elspeth.web.composer.state import (
    _DISCARD_ROUTE_TARGET,
    CompositionState,
    ValidationSummary,
)
from elspeth.web.composer.tool_admission import AdmissionCapture
from elspeth.web.composer.tool_argument_schemas import tool_argument_schemas_with
from elspeth.web.composer.tools._common import (
    _ECHO_OMITTED_HINT,
    ECHO_OMITTED,
    ReviewedSourceAuthority,
    RuntimePreflight,
    ToolContext,
    ToolResult,
    _applied_component_echo,
    _composition_canonical_interpretation_requirement_error,
    _failure_result,
    _saved_graph_rejection_result,
    build_plugin_schemas_for_failure,
    normalize_tool_result_validation,
)
from elspeth.web.composer.tools._registry import (
    _BLOB_DISCOVERY_TOOLS,
    _BLOB_MUTATION_TOOL_NAMES,
    _BLOB_MUTATION_TOOLS,
    _DECLARATIONS_BY_NAME,
    _DISCOVERY_TOOLS,
    _MUTATION_TOOL_NAMES,
    _MUTATION_TOOLS,
    _REGISTERED_TOOLS,
    _SECRET_DISCOVERY_TOOLS,
    _SECRET_MUTATION_TOOL_NAMES,
    _SECRET_MUTATION_TOOLS,
    _TOOL_DEFS_BY_NAME,
    ASYNC_TOOL_EFFECTS,
    should_augment_with_plugin_schemas,
)
from elspeth.web.composer.tools.binding import BoundToolCall
from elspeth.web.composer.tools.declarations import EffectDomain, ToolDeclaration, ToolEffects
from elspeth.web.composer.tools.discovery import _SESSION_AWARE_TOOL_NAMES
from elspeth.web.composer.tools.generation import build_validation_guidance
from elspeth.web.composer.tools.mutation_responses import MutationResponseContract
from elspeth.web.composer.tools.sessions import (
    _SESSION_AWARE_TOOL_HANDLERS,
    ADVISOR_TRIGGER_VALUES,
)
from elspeth.web.credential_guard import require_no_credential_material_for_tool
from elspeth.web.interpretation_state import server_staged_review_preservation_error, source_demand_refusal, with_prompt_shield_reviews
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.plugin_policy.protection_routes import (
    added_content_protection_shared_outputs,
    authored_protection_route_message,
)
from elspeth.web.schema_patterns import SchemaValidator
from elspeth.web.secrets.wiring_policy import SecretWiringPolicy
from elspeth.web.sessions.protocol import SessionOperationAuthority

__all__ = [
    "_inject_prior_validation",
    "execute_discovery_tool_with_context",
    "execute_tool",
    "get_tool_definitions",
]


# ---------------------------------------------------------------------------
# LLM-facing tool catalogue
#
# The bulk of the catalogue is derived from ``_TOOL_DEFS_BY_NAME``. Two tools
# are dispatched *outside* ``execute_tool`` and therefore do not carry a
# ``ToolDeclaration``:
#
# - ``request_advisor_hint`` — intercepted in ``service.py`` before dispatch.
# - ``request_interpretation_review`` — session-aware async handler in
#   ``sessions._SESSION_AWARE_TOOL_HANDLERS``.
#
# These two definitions are emitted inline below.  ``wire_secret_ref`` is
# placed last so the Anthropic prompt-cache marker (pinned by
# ``test_trailing_tool_name_is_locked``) stays attached to it across deploys.
# ---------------------------------------------------------------------------


def _validate_and_freeze_tool_definition(defn: ToolDefinition) -> FrozenToolDefinition:
    """Meta-validate ``defn["parameters"]`` against JSON Schema Draft 2020-12, then deep-freeze.

    Declared tools meta-validate their ``json_schema`` inside
    ``ToolDeclaration.__post_init__``. The two inline definitions below
    (``request_advisor_hint`` and ``request_interpretation_review``) do
    NOT flow through ``ToolDeclaration`` because their handlers are
    async / coroutine-shaped — but they ARE emitted on every
    ``get_tool_definitions`` call alongside the declared tools, so they
    must meet the same schema-validity contract. Without this check a
    typo in either inline schema would escape to the LLM API edge and
    fail at compose time with an opaque upstream 400. Systems-thinker
    recommendation #3 (2026-05-23).

    Validation runs BEFORE ``deep_freeze`` because
    ``Draft202012Validator.check_schema`` uses ``isinstance(x, dict)`` in
    its type checker and rejects ``MappingProxyType`` / tuple-coerced
    arrays the deep-freeze produces.
    """
    Draft202012Validator.check_schema(defn["parameters"])
    return FrozenToolDefinition(**defn)


_REQUEST_ADVISOR_HINT_DEFINITION: Final = _validate_and_freeze_tool_definition(
    {
        "name": "request_advisor_hint",
        "description": (
            "ESCAPE HATCH — use cannot_complete as soon as missing or contradictory information, "
            "an unavailable capability, or an unreasonable requirement prevents a faithful result. "
            "Give your specific reason, evidence and attempted actions. Call it ALONE in its batch. "
            "The advisor gets the request, graph and available evidence. On CONTINUE or CONTINUE_WITH_LIMITATION, "
            "take the supported next action. "
            "Retain each scoped limitation for final review. STOP_CONFIRMED applies only when no remaining "
            "authorized useful action can proceed: explain the limit or ask the precise missing question without claiming completion. "
            "Unread available information is a discovery action, not evidence of impossibility. "
            "Proactive security/safety and red-listed-plugin triggers remain advice before set_pipeline. "
            "Security covers moderation, injection defence, secrets, PII/regulatory sinks and fetched content sent to LLMs. "
            "Apply advice through verified mutations. Check status. Time or budget limits can prevent a decision, "
            "and errors do not confirm a stop. "
            "Read validator output and do not repeat unsupported attempts. Independent END publication review still applies."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "trigger": {
                    "type": "string",
                    "enum": list(ADVISOR_TRIGGER_VALUES),
                    "description": (
                        "Why this advisor call is allowed. Use cannot_complete for an early-return review "
                        "of a specific suspected blocker, without requiring a formal impossibility proof. Use "
                        "proactive_security_safety before "
                        "set_pipeline for security/safety-sensitive flows. Use "
                        "proactive_red_listed_plugin before set_pipeline when the plan "
                        "uses a red-listed plugin such as llm, database, dataverse, "
                        "Azure safety transforms, or Azure AI Search retrieval."
                    ),
                },
                "problem_summary": {
                    "type": "string",
                    "maxLength": 2000,
                    "description": (
                        "Your own statement of what you are trying to do and "
                        "why you are stuck, with secrets and PII removed. One or two sentences. Be specific: "
                        "'I cannot get llm transform options to validate against "
                        "the Azure provider schema' is useful; 'help' is not."
                    ),
                },
                "recent_errors": {
                    "type": "array",
                    "maxItems": 5,
                    "items": {"type": "string", "maxLength": 2000},
                    "description": (
                        "Redacted summaries of the last validator errors, most recent first. Include up to 5; remove secrets and PII."
                    ),
                },
                "attempted_actions": {
                    "type": "array",
                    "maxItems": 8,
                    "items": {"type": "string", "maxLength": 2000},
                    "description": (
                        "What you have already tried, one item per attempt. "
                        "Include the tool name and a one-line summary of the "
                        "argument shape. The advisor uses this to avoid "
                        "suggesting things you have already ruled out."
                    ),
                },
                "schema_excerpt": {
                    "type": "string",
                    "maxLength": 8000,
                    "description": (
                        "Optional — the relevant, redacted plugin schema snippet you are "
                        "working against, as returned by `get_plugin_schema`. "
                        "Including this lets the advisor give field-level "
                        "guidance grounded in the exact contract."
                    ),
                },
            },
            "required": ["trigger", "problem_summary", "recent_errors", "attempted_actions"],
            "additionalProperties": False,
        },
    }
)


# The description below is normative documentation for the LLM (mirrored
# in the composer skill markdown) and is reviewed by the audit panel as
# part of the request_interpretation_review event row's provenance.
_REQUEST_INTERPRETATION_REVIEW_DEFINITION: Final = _validate_and_freeze_tool_definition(
    {
        "name": "request_interpretation_review",
        "description": (
            "Request review of ONE LLM-authored assumption per call before it becomes final. "
            "Prompt-template reviews are surfaced automatically by the backend; never request one through this tool. "
            "For invented_source and source_data_contract set affected_node_id='source' for the default source "
            "or 'source:<name>' for a named source. "
            "Use the LLM node id for vague_term and llm_model_choice and the implementing node id for pipeline_decision. "
            "The user will see your draft and resolve it in the review surface. Do not ask the user in assistant prose. "
            "Without a composition state, stage the source or node and wait for its result first. "
            "Finish the requested topology and all independent authorized edits. Resolve non-review errors first. "
            "Use this only when review is the remaining blocker. A terminal pending review hands the turn to the user "
            "and removes ordinary authoring tools. "
            "Skip user-defined terms and concrete operators alone (e.g., 'rate 1-10'). "
            "Request separate review for any scale semantics, rubric, thresholds, category meaning or subjective "
            "criteria you defined, even with automatic prompt-template review. "
            "Check _kind before telling the user a card is waiting. "
            "`interpretation_review_pending` means the card is staged — wait "
            "for the user, also in a session that opted out: there the web "
            "request identity and a missing prompt shield still wait; `interpretation_review_suppressed_by_opt_out` means "
            "no card will appear because this session opted out "
            "(`interpretation_review_disabled` is true and "
            "`interpretation_source` names the automatic interpretation that "
            "stood in) — proceed without waiting; "
            "`interpretation_review_pending_idempotent` means an identical "
            "request was already staged — treat it as pending. `event_id` identifies the recorded review: "
            "an idempotent pending result reuses its existing id; an opt-out result identifies the automatic "
            "interpretation record, not a card awaiting approval. `message` "
            "restates the outcome in prose."
        ),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["affected_node_id", "kind", "user_term"],
            "properties": {
                "affected_node_id": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 256,
                    "description": (
                        "Component id. Use 'source' or 'source:<name>' for invented source data and source data contracts; "
                        "use the LLM node id for vague terms and model choices."
                    ),
                },
                "kind": {
                    "type": "string",
                    "enum": list(REQUEST_INTERPRETATION_REVIEW_KIND_VALUES),
                    "description": (
                        "Assumption type. For source_data_contract, request acknowledgement of required fields "
                        "on an uploaded or path-bound source. Target 'source' or 'source:<name>', set user_term='source_data_contract', "
                        "and OMIT llm_draft — the server computes the demanded field set from the graph."
                    ),
                },
                "user_term": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 8192,
                    "description": (
                        "Stable user-facing label for the assumption being reviewed; for kind='pipeline_decision', "
                        "copy exactly one of drop_raw_html_fields, gate_condition_authored, "
                        "prompt_injection_shield_recommendation, or web_scrape_http_identity and never mint a "
                        "decision term."
                    ),
                },
                "llm_draft": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 8192,
                    "description": (
                        "OMIT this when the review site already carries a staged "
                        "interpretation_requirements draft (the normal case): the server resolves "
                        "the staged draft verbatim, which is more reliable than re-transmitting "
                        "multi-line text. Provide it only for a site with no staged draft, or to "
                        "assert an exact match; if provided it must byte-match the staged draft."
                    ),
                },
            },
        },
    }
)


def get_tool_definitions() -> list[ToolDefinition]:
    """Return JSON Schema tool definitions for the LLM.

    ``request_advisor_hint`` is always part of the LLM-visible list —
    advisor is mandatory — see ``service.composer_loop_tool_definitions``.

    The tool catalogue is derived from ``_TOOL_DEFS_BY_NAME`` (every
    declared tool) plus two inline definitions for the dispatch-outside-
    execute_tool carve-outs (``request_advisor_hint`` and
    ``request_interpretation_review``). The trailing entry is pinned to
    ``wire_secret_ref`` by ``test_trailing_tool_name_is_locked`` —
    Anthropic prompt-cache markers attach to the last tool, and reordering
    invalidates the cache for every follow-up turn.

    The skill at ``src/elspeth/web/composer/skills/pipeline_composer.md``
    enumerates the same tool set under "## Tool Inventory", in an autogen
    block maintained by ``scripts/cicd/generate_skill_inventory.py``.
    Skill ↔ runtime drift is caught by running that script with
    ``--check``, which regenerates the block from the same declaration
    registry (plus the two inline carve-outs) and fails on any difference.
    """
    # Every entry on every call is freshly thawed from the deeply
    # immutable module-level registry. This guarantees mutually-isolated
    # mutable copies — a caller modifying ``result[0]["parameters"]["required"]``
    # cannot taint the registry's source-of-truth, nor a subsequent call's
    # output (Python-engineer H1 review finding, 2026-05-23). The cost is
    # one deep-walk per emission; ``get_tool_definitions`` is called once per
    # compose turn, so the cost is negligible against correctness.
    declared = [defn.thawed() for name, defn in _TOOL_DEFS_BY_NAME.items() if name != "wire_secret_ref"]
    return [
        *declared,
        _REQUEST_ADVISOR_HINT_DEFINITION.thawed(),
        _REQUEST_INTERPRETATION_REVIEW_DEFINITION.thawed(),
        _TOOL_DEFS_BY_NAME["wire_secret_ref"].thawed(),
    ]


# Import-time trailing-pin invariant. ``test_trailing_tool_name_is_locked``
# also tests this, but a test only fires at CI time; this check fires at
# module import, including at every web-service boot. An accidental
# reordering of ``get_tool_definitions()`` (e.g., moving ``wire_secret_ref``
# out of the trailing slot) would otherwise silently invalidate Anthropic's
# prompt-cache marker for every follow-up turn until the new trailing-tool
# prefix warmed up — visible only as a deploy-time cost spike and a
# latency regression, never as a crash. LLM-safety review finding #1 +
# solution-architect L1 + adapted from the test docstring (2026-05-23).
_TRAILING_TOOL_NAME: Final[str] = "wire_secret_ref"
_trailing_seen = get_tool_definitions()[-1]["name"]
if _trailing_seen != _TRAILING_TOOL_NAME:
    raise RuntimeError(
        f"Trailing tool in get_tool_definitions() is {_trailing_seen!r}, expected {_TRAILING_TOOL_NAME!r}. "
        "Anthropic cache_control markers attach to the last tool; reordering invalidates the "
        "prompt cache for every follow-up turn. If intentional, update _TRAILING_TOOL_NAME here "
        "and test_trailing_tool_name_is_locked, and consider the cache-miss cost on next deploy."
    )
del _trailing_seen


def _inject_prior_validation(
    result: ToolResult,
    prior: ValidationSummary,
) -> ToolResult:
    """Attach prior validation to a successful mutation result for delta computation.

    Returns the result unchanged if the mutation failed or already carries
    prior_validation (set explicitly by the handler).
    """
    if result.success and result.prior_validation is None:
        return replace(result, prior_validation=prior)
    return result


# Tools that must scope their context with the live ValidationSummary so
# they can produce a delta against the caller's pre-mutation state. Every
# tool in the union of the three mutation registries; aliased here for the
# ``_inject_prior_validation`` wrap step in ``execute_tool``.
_ALL_MUTATION_TOOL_NAMES: Final[frozenset[str]] = _MUTATION_TOOL_NAMES | _BLOB_MUTATION_TOOL_NAMES | _SECRET_MUTATION_TOOL_NAMES


# The single schema lookup over every tool ``get_tool_definitions()``
# advertises: the declared registry plus the two dispatch-outside-execute_tool
# carve-outs (``request_advisor_hint``, ``request_interpretation_review``).
# ``_closed_root_schema`` reads it, so every advertised tool can be held to its
# closed-root flat schema S, including the two carve-outs. Built once, at
# import, after the trailing-tool invariant above has run.
_OWNED_TOOL_ARGUMENT_SCHEMAS = tool_argument_schemas_with((_REQUEST_ADVISOR_HINT_DEFINITION, _REQUEST_INTERPRETATION_REVIEW_DEFINITION))
_TOOL_SCHEMA_BY_NAME: Final[Mapping[str, Mapping[str, Any]]] = deep_freeze(
    {definition["name"]: _OWNED_TOOL_ARGUMENT_SCHEMAS[definition["name"]] for definition in get_tool_definitions()}
)

# JSON Schema keywords a strict provider grammar can express (plan §3.3 rule
# 4). An S failure on one of these is ``schema_shape``: a grammar should have
# prevented it. A failure on any other keyword (``minLength``, ``maxLength``,
# ``not``, ``oneOf``, ``uniqueItems``, ...) is ``schema_bound``: a constraint no
# grammar enforces. S1's wire projection imports this same constant.
WIRE_KEYWORD_ALLOWLIST: Final[frozenset[str]] = frozenset(
    {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "enum",
        "const",
        "anyOf",
        "description",
        "pattern",
        "format",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minItems",
        "maxItems",
    }
)


def _closed_root_schema(tool_name: str) -> dict[str, Any]:
    """Return the tool's argument schema with a fail-closed root object."""
    schema = cast(dict[str, Any], deep_thaw(_TOOL_SCHEMA_BY_NAME[tool_name]))
    if schema["type"] == "object" and "additionalProperties" not in schema:
        schema = {**schema, "additionalProperties": False}
    return schema


def declared_argument_names(tool_name: str) -> tuple[str, ...]:
    """Return server-declared root property names for compose repair guidance."""
    return tuple(sorted(_TOOL_SCHEMA_BY_NAME[tool_name]["properties"]))


def declared_argument_length_bounds(tool_name: str, argument: str) -> tuple[int, int]:
    """Read an owned bounded-string schema for value-free repair guidance."""
    field = _TOOL_SCHEMA_BY_NAME[tool_name]["properties"][argument]
    minimum, maximum = field["minLength"], field["maxLength"]
    assert type(minimum) is int and type(maximum) is int
    return minimum, maximum


def _schema_error_path(error: ValidationError) -> str:
    parts = ["arguments"]
    for segment in error.absolute_path:
        if isinstance(segment, int):
            parts[-1] = f"{parts[-1]}[]"
        elif isinstance(segment, str) and segment.isidentifier():
            parts.append(segment)
        else:
            parts.append("<item>")
    return ".".join(parts)


def _json_type_label(value: str | list[str]) -> str:
    """Render the declared schema's type union without coercing its members."""
    if isinstance(value, str):
        return value
    return " or ".join(value)


def _schema_error_summary(error: ValidationError) -> str:
    path = _schema_error_path(error)
    # jsonschema emits a required failure only for an object instance. The
    # required names come from our meta-validated tool declaration schema.
    if error.validator == "required":
        required = tuple(cast(list[str], error.validator_value))
        instance = cast(Mapping[str, Any], error.instance)
        missing = tuple(item for item in required if item not in instance)
        if missing:
            missing_paths = tuple(f"{path}.{item}" for item in missing)
            plural = "properties" if len(missing) != 1 else "property"
            return f"{', '.join(missing_paths)} is missing required {plural}"
    if error.validator == "additionalProperties":
        return f"{path} contains unsupported properties"
    if error.validator == "type":
        return f"{path} must be of type {_json_type_label(cast(str | list[str], error.validator_value))}"
    if error.validator == "enum":
        return f"{path} must be one of the declared values"
    if error.validator == "not":
        return f"{path} must not be one of the reserved values"
    return f"{path} violates schema rule '{error.validator}'"


def _schema_argument_model_name(tool_name: str) -> str:
    return "".join(part.capitalize() for part in tool_name.split("_")) + "ArgumentsModel"


def _schema_error_category(error: ValidationError) -> ToolArgumentErrorCategory:
    """Split an S failure mechanically by its failing keyword."""
    if error.validator in WIRE_KEYWORD_ALLOWLIST:
        return ToolArgumentErrorCategory.SCHEMA_SHAPE
    return ToolArgumentErrorCategory.SCHEMA_BOUND


_OUT_OF_BOUNDS_KEYWORDS: Final[frozenset[str]] = frozenset(
    {
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
    }
)


def _schema_violation_code(error: ValidationError) -> SchemaViolationCode:
    """Map the failing keyword to its closed repair code (S1 T9)."""
    if error.validator in ("enum", "const"):
        return SchemaViolationCode.INVALID_CHOICE
    if error.validator == "type":
        return SchemaViolationCode.INVALID_TYPE
    if error.validator in _OUT_OF_BOUNDS_KEYWORDS:
        return SchemaViolationCode.OUT_OF_BOUNDS
    if error.validator == "additionalProperties":
        return SchemaViolationCode.UNEXPECTED
    return SchemaViolationCode.INVALID


def _schema_node_branches(node: object) -> tuple[Mapping[str, Any], ...]:
    """The schema node plus its ``anyOf``/``oneOf``/``allOf`` branches, recursively.

    Tool schemas are our own JSON dicts (thawed, or the MCP session
    declarations); a boolean subschema (``items: true``) declares no names.
    """
    if type(node) is not dict:
        return ()
    branches: list[Mapping[str, Any]] = [node]
    for combinator in ("anyOf", "oneOf", "allOf"):
        if combinator in node:
            for branch in cast(list[object], node[combinator]):
                branches.extend(_schema_node_branches(branch))
    return tuple(branches)


def _schema_violation_loc(schema: Mapping[str, Any], path: tuple[str | int, ...]) -> tuple[str, ...]:
    """Walk an instance path through the tool's own schema into a closed loc.

    A string segment survives only when it is a property name declared at
    that schema node; an array index becomes ``index``; anything else (a
    model-named key, never echoed, plan C10) becomes ``field`` at position 0
    and ``item`` after. Capped at four segments.
    """
    loc: list[str] = []
    nodes = _schema_node_branches(schema)
    for position, segment in enumerate(path[:SCHEMA_VIOLATION_MAX_LOC_DEPTH]):
        if type(segment) is int:
            loc.append("index")
            nodes = tuple(branch for node in nodes if "items" in node for branch in _schema_node_branches(node["items"]))
            continue
        name = cast(str, segment)
        declared = tuple(
            cast(Mapping[str, object], node["properties"])[name]
            for node in nodes
            if "properties" in node and name in cast(Mapping[str, object], node["properties"])
        )
        if declared:
            loc.append(name)
            nodes = tuple(branch for child in declared for branch in _schema_node_branches(child))
            continue
        loc.append("field" if position == 0 else "item")
        nodes = tuple(
            branch for node in nodes if "additionalProperties" in node for branch in _schema_node_branches(node["additionalProperties"])
        )
    return tuple(loc)


def _schema_violations(schema: Mapping[str, Any], errors: list[ValidationError]) -> tuple[SchemaViolation, ...]:
    """One closed violation per jsonschema error, in the gate's sorted order.

    jsonschema raises one ``required`` error per missing name, each carrying
    the whole ``required`` list, so the names are read once per required
    keyword location: a missing name is schema-owned, never model-authored.
    """
    violations: list[SchemaViolation] = []
    required_locations: set[tuple[tuple[str | int, ...], tuple[str | int, ...]]] = set()
    for error in errors:
        path = tuple(error.absolute_path)
        if error.validator == "required":
            location = (path, tuple(error.absolute_schema_path))
            if location in required_locations:
                continue
            required_locations.add(location)
            parent = _schema_violation_loc(schema, path)
            instance = cast(Mapping[str, Any], error.instance)
            for name in cast(list[str], error.validator_value):
                if name not in instance:
                    violations.append(
                        SchemaViolation(loc=(*parent, name)[:SCHEMA_VIOLATION_MAX_LOC_DEPTH], code=SchemaViolationCode.MISSING)
                    )
            continue
        violations.append(SchemaViolation(loc=_schema_violation_loc(schema, path), code=_schema_violation_code(error)))
    return tuple(violations)


def _can_remove_root_extras(tool_name: str, errors: list[ValidationError]) -> bool:
    """Offer only a repair the receiving tool can apply to this argument shape."""
    if tool_name not in _TOOL_SCHEMA_BY_NAME:
        return False
    if len(errors) != 1 or errors[0].validator != "additionalProperties" or errors[0].absolute_path:
        return False
    names = declared_argument_names(tool_name)
    if not names:
        return True
    # Most operations also depend on graph targets, policy or other context
    # that schema admission cannot check. Only promise a parameterized retry
    # when the remaining arguments suffice, including the nonblank name rule.
    if tool_name not in {"set_metadata", "list_models"}:
        return False
    proposed = cast(Mapping[str, Any], errors[0].instance)
    remaining = {name: proposed[name] for name in names if name in proposed}
    try:
        _DECLARATIONS_BY_NAME[tool_name].binding.model.model_validate(remaining)
    except PydanticValidationError:
        return False
    return True


def _schema_tool_argument_error(tool_name: str, errors: list[ValidationError], schema: Mapping[str, Any]) -> ToolArgumentError:
    # The reported error sets the text and the shape/bound category; the
    # violations (the compose loop's repair signal) come from every error.
    error = _reported_schema_error(errors)
    violations = _schema_violations(schema, errors)
    if _can_remove_root_extras(tool_name, errors):
        violations = (replace(violations[0], remove_root_extras=True),)
    return ToolArgumentError(
        argument=f"{tool_name} arguments",
        expected=f"object conforming to {_schema_argument_model_name(tool_name)} ({_schema_error_summary(error)})",
        actual_type="invalid_schema",
        code="schema_validation",
        category=_schema_error_category(error),
        schema_violations=violations,
    )


def _schema_errors(tool_name: str, arguments: object) -> list[ValidationError]:
    return _errors_against(SchemaValidator(_closed_root_schema(tool_name)), arguments)


def _errors_against(validator: Draft202012Validator, arguments: object) -> list[ValidationError]:
    return sorted(validator.iter_errors(arguments), key=lambda error: tuple(error.absolute_path))


def _reported_schema_error(errors: list[ValidationError]) -> ValidationError:
    # The JSON-type guidance and the shape/bound category are decided on the
    # reported error, so report a type fault whenever one exists, not
    # whichever error sorts first.
    return next((error for error in errors if error.validator == "type"), errors[0])


def require_schema_valid_arguments(tool_name: str, arguments: object) -> None:
    """Hold arguments to the tool's closed-root flat schema S, or raise.

    The dispatch-outside-``execute_tool`` carve-outs call this before their
    pydantic models, so every advertised tool is admitted by the same S gate.
    """
    errors = _schema_errors(tool_name, arguments)
    if errors:
        raise _schema_tool_argument_error(tool_name, errors, _closed_root_schema(tool_name))


def require_arguments_conform_to_schema(tool_name: str, validator: Draft202012Validator, arguments: object) -> None:
    """Hold arguments to a caller-owned closed-root schema, or raise.

    For tools declared outside the web registry (the composer MCP session
    tools), so they are admitted by the schema they advertise with the same
    Draft 2020-12 gate, rejection and shape/bound category as the registry
    tools.
    """
    errors = _errors_against(validator, arguments)
    if errors:
        raise _schema_tool_argument_error(tool_name, errors, cast(Mapping[str, Any], validator.schema))


def _validate_tool_arguments(
    tool_name: str,
    arguments: Mapping[str, Any],
    state: CompositionState,
    *,
    raise_on_error: bool = False,
) -> ToolResult | None:
    try:
        require_schema_valid_arguments(tool_name, arguments)
    except ToolArgumentError as exc:
        if raise_on_error:
            raise
        # The renderer reads the declared names and bounds from this module.
        from elspeth.web.composer.tool_error_payloads import arg_error_payload

        payload = arg_error_payload(exc, tool_name)
        refusal = _failure_result(state, payload["error"], error_code=exc.code, with_state_validation=False)
        return replace(refusal, data=payload, argument_error_category=exc.category)
    return None


def _requires_secret_context(tool_name: str) -> bool:
    return tool_name in _SECRET_DISCOVERY_TOOLS or tool_name in _SECRET_MUTATION_TOOLS


def _augment_with_plugin_schemas(
    result: ToolResult,
    tool_name: str,
    catalog: PolicyCatalogView,
    context: ToolContext,
) -> ToolResult:
    """Attach inline ``plugin_schemas`` to a failed option-shape rejection.

    For the mutation tools whose declarations set
    ``augments_on_failure=True`` (derived into
    ``_registry._AUGMENTS_ON_FAILURE_TOOL_NAMES``), read the structural
    ``ValidationEntry.plugin_identity`` each producer stamped on its
    rejection and embed the full ``get_plugin_schema`` payload for every
    stamped plugin — never an identity parsed from the message
    (elspeth-f60d638661). Eliminates the second round-trip the LLM would
    otherwise burn calling ``get_plugin_schema`` after each rejection (see
    composer session 47cfbb5e on staging: 13 tool calls + 18 LLM rounds to
    converge a 4-plugin pipeline because the model never preloaded schemas).

    No-op when the mutation succeeded, when no error entry carries an
    identity, when the result already carries ``plugin_schemas`` (handler
    set it directly), or when ``tool_name`` is not one of the
    augmentation-eligible tools.
    """
    if not should_augment_with_plugin_schemas(tool_name):
        return result
    if result.success or result.plugin_schemas is not None:
        return result
    schemas = build_plugin_schemas_for_failure(
        result,
        catalog,
        schema_unavailable_message=lambda _schema: None,
    )
    if schemas is None:
        return result
    return replace(result, plugin_schemas=schemas)


def _augment_with_validation_guidance(result: ToolResult, tool_name: str) -> ToolResult:
    """Attach inline catalogue repair guidance to a failed mutation.

    The freeform twin of the planner surface's rejection enrichment
    (``pipeline_planner._allowlisted_candidate_feedback``, which resolves the
    same catalogue through ``explain_validation_code``). Without it the
    freeform tool loop shipped a bare closed code and the model had to spend
    a turn on ``explain_validation_error`` to learn the fix — the exact
    round-trip ``plugin_schemas`` already eliminates for option-shape
    failures (elspeth-5ff149dc4e; live session 891b7b1e burned a turn on
    ``no_source_configured`` this way).

    Scoped to mutation tools deliberately. Only ``_ToolResultResponseModel``
    and the ``_tool_result_response_keys`` declarative entries admit the key;
    a discovery tool such as ``get_blob_content`` answers to its own
    ``extra="forbid"`` response model, and an unscoped augmentation would
    fail its response path closed.

    No-op on success, when the handler already set the field, and whenever
    the envelope carries no error entries.
    """
    if tool_name not in _ALL_MUTATION_TOOL_NAMES:
        return result
    if result.success or result.validation_guidance is not None:
        return result
    guidance = build_validation_guidance(entry.error_code for entry in result.validation.errors)
    if guidance is None:
        return result
    return replace(result, validation_guidance=guidance)


def finalize_tool_result(
    result: ToolResult,
    *,
    prior_state: CompositionState,
    tool_name: str,
    catalog: PolicyCatalogView,
    context: ToolContext,
    prior_validation: ValidationSummary,
) -> ToolResult:
    """Apply canonical prior-validation, repair-schema, and profile enrichment."""
    if tool_name in _ALL_MUTATION_TOOL_NAMES:
        contract = _DECLARATIONS_BY_NAME[tool_name].response_contract
        if not isinstance(contract, MutationResponseContract):
            raise FrameworkBugError(f"Missing mutation response contract for {tool_name}")
        contract.admit(success=result.success, data=result.data)
        if result.success:
            from elspeth.web.composer.proposals import answer_changes

            result = replace(result, draft_changes=answer_changes(prior_state, result.updated_state))
        result = _inject_prior_validation(result, prior_validation)
    result = _augment_with_plugin_schemas(result, tool_name, catalog, context)
    result = normalize_tool_result_validation(result, catalog)
    # Strictly after normalization: it can CONCATENATE the revalidated state's
    # entries onto the rejections (_common.normalize_tool_result_validation),
    # and guidance derived from the pre-normalization set would silently omit
    # every code those entries introduce.
    return _augment_with_validation_guidance(result, tool_name)


def _enforce_composition_interpretation_gate(
    result: ToolResult,
    *,
    tool_name: str,
    effects: ToolEffects,
    prior_state: CompositionState,
    catalog: PolicyCatalogView,
) -> ToolResult:
    """Reject a successful public state mutation before its result is published."""
    if not result.success:
        return result
    if EffectDomain.GRAPH in effects.domains:
        for problem in result.validation.errors:
            if problem.rejected_name == _DISCARD_ROUTE_TARGET:
                return _saved_graph_rejection_result(
                    prior_state,
                    problem.message,
                    error_code=cast(str, problem.error_code),
                    rejected_component=problem.component,
                )
        # A repair may remove one of three owners and still leave two.
        for clash in component_name_clashes(result.updated_state):
            if clash.reason != "graph_namespace_collision":
                continue
            if (
                (clash.source and clash.name not in prior_state.sources)
                or (clash.node_type is not None and all(n.id != clash.name for n in prior_state.nodes))
                or (clash.output and all(o.name != clash.name for o in prior_state.outputs))
            ):
                return _saved_graph_rejection_result(
                    prior_state,
                    f"{clash.sentence()} Choose a different name for the new part and update its routes and edges.",
                    error_code="checkpoint_ineligible" if clash.node_type is None else "node_id_collides_with_source_or_sink",
                    rejected_component=None,
                )
        # An edit answers for the shared routes it adds. A draft that already
        # holds one stays editable step by step. Validation and run start
        # refuse every shared route.
        shared_routes = added_content_protection_shared_outputs(
            prior_state,
            result.updated_state,
            snapshot=catalog.snapshot,
            catalog=catalog,
        )
        if shared_routes:
            protection_finding = shared_routes[0]
            return _saved_graph_rejection_result(
                prior_state,
                authored_protection_route_message(protection_finding, catalog.snapshot),
                error_code="content_protection_error_route_shares_output",
                rejected_component=f"node:{protection_finding.node_name}",
            )
        if tool_name != "set_pipeline":
            refusal = source_demand_refusal(result.updated_state, result.validation)
            if refusal is not None:
                return _saved_graph_rejection_result(
                    prior_state, refusal, error_code="source_data_contract_analysis_limit_exceeded", rejected_component=None
                )
        canonical_error = _composition_canonical_interpretation_requirement_error(
            result.updated_state,
            tool_name=tool_name,
        )
        if canonical_error is not None:
            return _failure_result(
                prior_state,
                canonical_error,
                error_code="interpretation_requirements_invalid",
            )
    if result.updated_state is not prior_state:
        review_error = server_staged_review_preservation_error(prior_state, result.updated_state)
        if review_error is not None:
            return _failure_result(prior_state, review_error, error_code="server_owned_review_protected")
    return result


def _lookup_tool_declaration(tool_name: str, *, discovery_only: bool = False) -> ToolDeclaration | None:
    declarations = {**_DISCOVERY_TOOLS, **_BLOB_DISCOVERY_TOOLS, **_SECRET_DISCOVERY_TOOLS}
    if not discovery_only:
        declarations.update(_MUTATION_TOOLS)
        declarations.update(_BLOB_MUTATION_TOOLS)
        declarations.update(_SECRET_MUTATION_TOOLS)
    if tool_name not in declarations:
        return None
    return declarations[tool_name]


@dataclass(frozen=True, slots=True)
class PreparedDiscovery:
    """One catalogue lookup. A miss must execute the same model that selected the key."""

    bound: BoundToolCall = field(repr=False)
    received: ReceivedToolArguments = field(repr=False)
    state: CompositionState = field(repr=False)
    catalog: PolicyCatalogView = field(repr=False)
    admission: AdmissionCapture


def prepare_cacheable_discovery(
    tool_name: str, arguments: ReceivedToolArguments, state: CompositionState, catalog: PolicyCatalogView, admission: AdmissionCapture
) -> PreparedDiscovery:
    """Run the schema, credential and model checks even for a cache hit."""
    decl = _lookup_tool_declaration(tool_name, discovery_only=True)
    if decl is None or not decl.cacheable:
        raise FrameworkBugError("Only declared cacheable discovery can be prepared")
    plain = arguments.to_wire()
    require_no_credential_material_for_tool(tool_name, plain, surface="composer_tool_arguments")
    require_schema_valid_arguments(tool_name, plain)
    context = ToolContext(catalog=catalog, plugin_snapshot=catalog.snapshot)
    bound = decl.binding.admit(tool_name, arguments, state, context, default_effects=decl.default_effects())
    admission.record(bound, state, context.plugin_snapshot)
    return PreparedDiscovery(bound, arguments, state, catalog, admission)


def execute_tool(
    tool_name: str,
    arguments: DispatchableArguments,
    state: CompositionState,
    catalog: PolicyCatalogView,
    *,
    plugin_snapshot: PluginAvailabilitySnapshot,
    data_dir: str | None = None,
    session_engine: Engine | None = None,
    session_id: str | None = None,
    current_state_id: str | None = None,
    session_operation_context: SessionOperationContext | None = None,
    session_operation_authority: SessionOperationAuthority | None = None,
    secret_service: WebSecretResolver | None = None,
    secret_wiring_policy: SecretWiringPolicy | None = None,
    user_id: str | None = None,
    baseline: CompositionState | None = None,
    baseline_kind: Literal["request_start", "last_validated"] | None = None,
    prior_validation: ValidationSummary | None = None,
    runtime_preflight: RuntimePreflight | None = None,
    structural_preflight: RuntimePreflight | None = None,
    max_blob_storage_per_session_bytes: int | None = None,
    user_message_id: str | None = None,
    user_message_content: str | None = None,
    composer_model_identifier: str | None = None,
    composer_model_version: str | None = None,
    composer_provider: str | None = None,
    composer_skill_hash: str | None = None,
    tool_arguments_hash: str | None = None,
    reviewed_source_authority: ReviewedSourceAuthority | None = None,
    effect_origin: ProposalAcceptance | Callable[[], ComposerToolCall] | None = None,
    validate_arguments: bool = False,
    require_data_dir_for_paths: bool = False,
    require_explicit_file_sink_policy: bool = False,
    mcp_root_authority: McpConfiguredRootAuthority | None = None,
    raise_schema_argument_errors: bool = False,
    admission: AdmissionCapture,
    prepared_discovery: PreparedDiscovery | None = None,
) -> ToolResult:
    """Execute a composition tool by name.

    Dispatches via a single registry lookup against the union of all six
    sync registries (``_DISCOVERY_TOOLS``, ``_MUTATION_TOOLS``,
    ``_BLOB_DISCOVERY_TOOLS``, ``_BLOB_MUTATION_TOOLS``,
    ``_SECRET_DISCOVERY_TOOLS``, ``_SECRET_MUTATION_TOOLS``). Each binding
    admits the received arguments for its typed handler. The per-tool
    extended kwargs (``runtime_preflight`` for preview,
    ``baseline`` for diff, ``session_engine`` / ``user_message_id`` for
    blob tools, ``secret_service`` for secret tools) are threaded through
    the ``ToolContext`` constructed below from the caller's kwargs.

    Mutation tools are wrapped by ``_inject_prior_validation`` so the
    returned ToolResult carries the pre-mutation ValidationSummary on
    ``prior_validation`` (used by the compose loop to compute a delta
    against the post-mutation validation without re-running
    ``state.validate()``).

    Args:
        arguments: The arguments to admit. Their type decides how the review
            rows of a ``set_pipeline`` draft are read: as authored input, or
            as the server's own when they are ``ReviewedPipelineArguments``.
        data_dir: Base data directory for S2 path allowlist enforcement.
            When provided, source options containing ``path`` or ``file``
            keys are restricted to ``{data_dir}/blobs/``.
        session_engine: SQLAlchemy engine for the session database.
            Required for blob tools to perform synchronous blob lookups.
        session_id: Current session ID. Required for blob tools.
        secret_service: ``WebSecretResolver`` — auth-scoped secret-reference
            resolver. Required for secret tools. Production wiring passes a
            ``ScopedSecretResolver`` (``elspeth.web.secrets.service``).
        secret_wiring_policy: Server-authored secret→destination allowlist
            consulted by ``wire_secret_ref`` (elspeth-f3c1aafd25). ``None``
            denies every wiring — deny-by-default, never an allow.
        user_id: Current user ID. Required for secret tools.
        baseline: Baseline state for diff_pipeline comparisons.
        baseline_kind: Optional surface label for that comparison state.
        prior_validation: Pre-computed validation for the current state.
            When provided, mutation tools reuse this instead of calling
            state.validate() for the pre-mutation delta. Callers should
            thread the previous ToolResult.validation forward — the state
            is immutable, so validation is deterministic.
        runtime_preflight: Optional callback for runtime-equivalent preflight.
            Only applied to preview_pipeline. Pre-computed in the async
            compose loop and injected here as a cheap synchronous callback
            so execute_tool() stays synchronous.
        structural_preflight: Optional callback for the interpretation-
            tolerant preflight, applied only to preview_pipeline. Wired by
            callers whose strict Stage-2 result is handoff-shaped so the
            preview can additionally surface structural findings the strict
            ledger skipped behind the pending review (elspeth-229e9e8195).
        max_blob_storage_per_session_bytes: Configured per-session blob
            storage quota for assistant-created session artifacts. Defaults
            to ``None`` so the blob plane can fall back to its historical
            BlobServiceImpl-compatible value for direct tests and non-web
            callers.
        user_message_id: Provenance pointer for blob writes that record
            ``created_from_message_id``.
        user_message_content: Triggering user chat-message content used to
            classify inline blob content as verbatim vs composer-authored.
        composer_model_identifier: Requested composer model identifier for
            LLM-authored blob/source provenance.
        composer_model_version: Provider-returned model/version when
            available, otherwise the requested model identifier.
        composer_provider: Composer LLM provider.
        composer_skill_hash: Hash of the composer skill markdown used for
            the request.
        tool_arguments_hash: Canonical audited arguments hash for this tool
            call. This is optional audit evidence only; its presence never
            controls argument admission or path-policy enforcement.
        admission: The open attempt this call is recorded as. The dispatcher
            fills it between binding the arguments and running the handler.
        effect_origin: Exact proposal acceptance or a binding callback for
            an admitted Composer blob mutation.
        validate_arguments: Select the failed-result schema validation path
            for callers that handle a refusal as a result. Every path enforces
            the same closed schema before model admission.
        require_data_dir_for_paths: Fail closed when source-local paths are
            supplied without a dispatcher data directory. Public LLM/MCP
            entry points must enable this.
        require_explicit_file_sink_policy: Require explicit file write controls
            on runnable candidates independently of path authority.
        raise_schema_argument_errors: Raise a typed refusal even when
            validate_arguments is set. Direct calls raise by default.
    """
    is_reviewed = type(arguments) is ReviewedPipelineArguments
    if is_reviewed and tool_name != "set_pipeline":
        raise FrameworkBugError("Reviewed pipeline arguments can only be dispatched to set_pipeline")
    # The checks below read exact JSON containers, so they get one plain copy.
    plain = arguments.to_wire()
    require_no_credential_material_for_tool(tool_name, plain, surface="composer_tool_arguments")
    if catalog.snapshot is not plugin_snapshot:
        raise ValueError("plugin_snapshot_catalog_mismatch")

    try:
        decl = _lookup_tool_declaration(tool_name)
        if decl is None:
            admission.refuse()
            return normalize_tool_result_validation(_failure_result(state, f"Unknown tool: {tool_name}"), catalog)
        current_validation = prior_validation or catalog.validate_composition_state(state).validation

        argument_error = _validate_tool_arguments(
            tool_name,
            plain,
            state,
            raise_on_error=raise_schema_argument_errors or not validate_arguments,
        )
        if argument_error is not None:
            admission.refuse()
            return normalize_tool_result_validation(argument_error, catalog)

        if _requires_secret_context(tool_name) and (secret_service is None or user_id is None):
            admission.refuse()
            result = normalize_tool_result_validation(
                _saved_graph_rejection_result(
                    state,
                    "Secret tools require secret service context.",
                    error_code="secret_context_unavailable",
                    rejected_component=None,
                ),
                catalog,
            )
            return _augment_with_validation_guidance(result, tool_name)

        # ``current_validation`` carries the live state's ValidationSummary
        # into ``diff_pipeline`` so its delta against the baseline is computed
        # using the caller's pre-mutation validation rather than re-running
        # ``state.validate()`` inside the handler. For every other handler,
        # the field is unused.
        context = ToolContext(
            catalog=catalog,
            plugin_snapshot=plugin_snapshot,
            data_dir=data_dir,
            mcp_root_authority=mcp_root_authority,
            require_data_dir_for_paths=require_data_dir_for_paths,
            require_explicit_file_sink_policy=require_explicit_file_sink_policy,
            session_engine=session_engine,
            session_id=session_id,
            current_state_id=current_state_id,
            session_operation_context=session_operation_context,
            session_operation_authority=session_operation_authority,
            secret_service=secret_service,
            secret_wiring_policy=secret_wiring_policy,
            user_id=user_id,
            baseline=baseline,
            baseline_kind=baseline_kind,
            current_validation=current_validation,
            runtime_preflight=runtime_preflight,
            structural_preflight=structural_preflight,
            max_blob_storage_per_session_bytes=max_blob_storage_per_session_bytes,
            user_message_id=user_message_id,
            user_message_content=user_message_content,
            composer_model_identifier=composer_model_identifier,
            composer_model_version=composer_model_version,
            composer_provider=composer_provider,
            composer_skill_hash=composer_skill_hash,
            tool_arguments_hash=tool_arguments_hash,
            reviewed_source_authority=reviewed_source_authority,
            effect_origin=effect_origin if type(effect_origin) is ProposalAcceptance else None,
            _interpretation_requirements_are_internal=is_reviewed,
        )

        received = arguments if isinstance(arguments, ReceivedToolArguments) else ReceivedToolArguments(arguments.value)
        if prepared_discovery is None:
            bound = decl.binding.admit(tool_name, received, state, context, default_effects=decl.default_effects())
            admission.record(bound, state, context.plugin_snapshot, baseline=context.baseline, baseline_kind=context.baseline_kind)
        else:
            if (
                type(prepared_discovery) is not PreparedDiscovery
                or not decl.cacheable
                or prepared_discovery.bound.tool_name != tool_name
                or prepared_discovery.received != received
                or prepared_discovery.state is not state
                or prepared_discovery.catalog is not catalog
                or prepared_discovery.admission is not admission
            ):
                raise FrameworkBugError("Prepared discovery does not belong to this dispatch")
            bound = prepared_discovery.bound
        if EffectDomain.BLOB_STORE in bound.effects.domains and callable(effect_origin):
            context = replace(context, effect_origin=effect_origin())
        result = bound.run(state, context)
        if result.updated_state is not state and (not result.success or EffectDomain.GRAPH not in bound.effects.domains):
            raise FrameworkBugError(f"{tool_name} changed the graph against its declared effects")
        if (
            result.updated_state is not state
            and tool_name != "set_pipeline"
            and (session_id is not None or not context.plugin_snapshot.is_trained_operator)
        ):
            reviewed = with_prompt_shield_reviews(result.updated_state, context.plugin_snapshot)
            if reviewed is not result.updated_state:
                result = replace(result, updated_state=reviewed, _validation_snapshot_hash=None)
                if result.applied_component is not None:
                    origins = tuple(result.applied_component["sources"]) if "sources" in result.applied_component else ()
                    echo = _applied_component_echo(reviewed, result.affected_nodes, origins)
                    if echo is None or echo == ECHO_OMITTED:
                        result = replace(result, applied_component=None, post_call_hints=(*result.post_call_hints, _ECHO_OMITTED_HINT))
                    else:
                        result = replace(result, applied_component=echo)
        result = _enforce_composition_interpretation_gate(
            result,
            tool_name=tool_name,
            effects=bound.effects,
            prior_state=state,
            catalog=catalog,
        )

        if session_id is not None and context.executing_proposal_id is None and result.success:
            long_prompt = new_long_inline_prompt(state, result.updated_state)
            if long_prompt is not None:
                node_id, field, words, characters = long_prompt
                result = _saved_graph_rejection_result(
                    state,
                    inline_prompt_refusal_message(field, words, characters),
                    error_code="inline_prompt_too_long",
                    rejected_component=f"node:{node_id}",
                )

        return finalize_tool_result(
            result,
            prior_state=state,
            tool_name=tool_name,
            catalog=catalog,
            context=context,
            prior_validation=current_validation,
        )
    finally:
        # A mutation-kind call can change a secret or a blob that no state key
        # sees, so once it ends (applied, refused or raised) no verdict computed
        # before it is reused in this round: this is the one place the round's
        # mutation epoch moves.
        if tool_name in _ALL_MUTATION_TOOL_NAMES:
            catalog.record_mutation_tool_end()


def execute_discovery_tool_with_context(
    tool_name: str,
    arguments: ReceivedToolArguments,
    state: CompositionState,
    context: ToolContext,
    *,
    admission: AdmissionCapture,
) -> ToolResult:
    """Execute one declared read-only tool through a frozen request context.

    This is the narrow execution seam for planners that advertise core, blob,
    and secret discovery together.  Unlike :func:`execute_tool`, callers
    cannot accidentally reach a mutation registry and the request-scoped
    catalog/snapshot/context object is not reconstructed between calls.
    """
    if context.catalog.snapshot is not context.plugin_snapshot:
        raise ValueError("plugin_snapshot_catalog_mismatch")
    decl = _lookup_tool_declaration(tool_name, discovery_only=True)
    if decl is None:
        raise ToolArgumentError(
            argument="tool_name",
            expected="a declared read-only discovery tool",
            actual_type="mutation_or_unknown",
            code=ToolArgumentErrorCategory.DISCOVERY_ONLY.value,
        )
    argument_error = _validate_tool_arguments(tool_name, arguments.to_wire(), state, raise_on_error=True)
    assert argument_error is None
    if _requires_secret_context(tool_name) and (context.secret_service is None or context.user_id is None):
        admission.refuse()
        return normalize_tool_result_validation(
            _saved_graph_rejection_result(
                state,
                "Secret tools require secret service context.",
                error_code="secret_context_unavailable",
                rejected_component=None,
            ),
            context.catalog,
        )
    prior_validation = context.current_validation or context.catalog.validate_composition_state(state).validation
    bound = decl.binding.admit(tool_name, arguments, state, context, default_effects=decl.default_effects())
    admission.record(bound, state, context.plugin_snapshot, baseline=context.baseline, baseline_kind=context.baseline_kind)
    result = bound.run(state, context)
    return finalize_tool_result(
        result,
        prior_state=state,
        tool_name=tool_name,
        catalog=context.catalog,
        context=context,
        prior_validation=prior_validation,
    )


# ---------------------------------------------------------------------------
# Module-level invariants — F-18 dual-registry invariant enforcement.
#
# These execute at module import so a session-aware registry with a wrong
# callable or a name collision fails before any compose() call.
#
# The six sync per-kind registries are derived in ``_registry`` from
# ``_REGISTERED_TOOLS``; ``derive_handler_map_for`` partitions by kind so
# within-kind overlap is impossible by construction. The cross-kind overlap
# (a name appearing under two kinds) is prevented by ``assert_unique_names``
# in ``_registry``. ``_require_tool_parity`` below catches the
# remaining gap: a tool name shared between ``_SESSION_AWARE_TOOL_HANDLERS``
# (hand-maintained in ``sessions.py``) and any declared sync handler.
# ---------------------------------------------------------------------------

# Session-aware ↔ declared name parity. The hand-maintained
# ``_SESSION_AWARE_TOOL_HANDLERS`` dict in ``sessions.py`` is the source of
# truth for session-aware handlers; ``_SESSION_AWARE_TOOL_NAMES`` in
# ``discovery.py`` enumerates the same set. Drift would mean a tool is
# dispatched without a name-set membership (or vice versa).
if set(_SESSION_AWARE_TOOL_HANDLERS) != _SESSION_AWARE_TOOL_NAMES:
    raise RuntimeError(
        "_SESSION_AWARE_TOOL_HANDLERS keys diverge from _SESSION_AWARE_TOOL_NAMES: "
        f"+{set(_SESSION_AWARE_TOOL_HANDLERS) - _SESSION_AWARE_TOOL_NAMES} "
        f"-{_SESSION_AWARE_TOOL_NAMES - set(_SESSION_AWARE_TOOL_HANDLERS)}"
    )

# Every session-aware handler must be a coroutine function. A sync function
# accidentally registered here would silently return a non-Awaitable; the
# compose-loop ``await`` would crash with TypeError at the worst time.
for _name, _handler in _SESSION_AWARE_TOOL_HANDLERS.items():
    if not inspect.iscoroutinefunction(_handler):
        raise RuntimeError(
            f"_SESSION_AWARE_TOOL_HANDLERS[{_name!r}] is not async; sync handlers belong in _MUTATION_TOOLS / _DISCOVERY_TOOLS instead."
        )

del _name, _handler  # keep module namespace clean


# ---------------------------------------------------------------------------
# MANIFEST ↔ registry set-equality invariant.
#
# Closes LLM-safety review finding #2 (2026-05-23): a tool registered in the
# composer-tools surface but not present in ``redaction.MANIFEST`` is the
# asymmetric failure mode of the existing call-time guard. The dispatcher
# would route the call, the handler would run, and the response-redaction
# path at ``service.py`` would skip redaction silently because its lookup
# (``if tool_name in MANIFEST:``) gates on presence. Raw LLM-supplied
# arguments and raw handler responses would then land in ``chat_messages``
# without sanitisation — a Tier-1 audit-integrity breach.
#
# The reverse direction (MANIFEST entry without registered tool) was already
# caught at call time by ``redact_tool_call_response``'s ``not in MANIFEST``
# guard. This block closes the forward direction.
#
# Cycle note: ``redaction.py`` cannot perform this check itself — it is
# imported BY every plane module (which ``_registry.py`` aggregates). At
# the point ``_dispatch.py``'s module body executes, both ``redaction.MANIFEST``
# and the registry have fully loaded, so the import is safe here.
#
# ``request_advisor_hint`` lives in MANIFEST but not in a dispatch registry —
# it is intercepted in ``service.py`` before ``execute_tool``. Including
# it in the expected set keeps the equality precise.
# ---------------------------------------------------------------------------

from elspeth.web.composer.redaction import MANIFEST as _MANIFEST  # noqa: E402  (after-registry by design)


def _require_tool_parity(
    *,
    declared: Collection[str],
    session_aware: Collection[str],
    async_effects: Collection[str],
    manifest: Collection[str],
    defined: Collection[str],
) -> None:
    """Refuse a tool that one of the hand-maintained name sets does not know."""
    overlap = set(declared) & set(session_aware)
    if overlap:
        raise RuntimeError(f"Tool name appears in both _REGISTERED_TOOLS and _SESSION_AWARE_TOOL_HANDLERS: {overlap}")
    if set(async_effects) != {*session_aware, "request_advisor_hint"}:
        raise RuntimeError("Async tool effects diverge from async dispatch authority.")
    dispatchable = {*declared, *async_effects}
    if dispatchable != set(defined):
        raise RuntimeError("Tool effects diverge from shipped tool definitions.")
    if dispatchable != set(manifest):
        raise RuntimeError(
            "redaction.MANIFEST diverges from the composer tool registry — every "
            "dispatchable tool MUST have a MANIFEST entry or its response will be "
            "persisted without redaction. "
            f"+{dispatchable - set(manifest)} (registered but no MANIFEST entry) "
            f"-{set(manifest) - dispatchable} (MANIFEST entry without a registered tool)"
        )


_require_tool_parity(
    declared=[declaration.name for declaration in _REGISTERED_TOOLS],
    session_aware=_SESSION_AWARE_TOOL_HANDLERS,
    async_effects=ASYNC_TOOL_EFFECTS,
    manifest=_MANIFEST,
    defined=[definition["name"] for definition in get_tool_definitions()],
)
