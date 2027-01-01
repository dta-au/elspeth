"""Composer transforms plane — node, edge, and metadata graph-mutation handlers."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from hashlib import sha256
from typing import Annotated, Any, Final, Literal, TypedDict, cast

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from elspeth.contracts.composer_audit import SchemaViolation, SchemaViolationCode
from elspeth.contracts.composer_state import EdgeType, NodeType
from elspeth.contracts.enums import OutputMode
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.literal_values import literal_values
from elspeth.contracts.plugin_assistance import ComposerHint
from elspeth.core.config import RuntimeNodeName
from elspeth.core.templates import MAX_JINJA_TEMPLATE_BYTES, template_size_refusal
from elspeth.web.composer._producer_resolver import source_producer_id
from elspeth.web.composer.error_codes import missing_plugin_error_code
from elspeth.web.composer.inventory_response_contracts import (
    PLUGIN_INDEX_DETAILS_TOOL,
    PLUGIN_INDEX_RESPONSE_CONTRACT,
    PLUGIN_INVENTORY_RESPONSE_CONTRACT,
)
from elspeth.web.composer.plugin_policy_disclosure import ProhibitedPluginDisclosure
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.redaction import (
    ChangeSubstringArgumentsModel,
    InspectPromptTargetsArgumentsModel,
    PatchNodeOptionsArgumentsModel,
    SpliceTransformArgumentsModel,
    SubstringEditModel,
    _JsonInteger,
    _NodeTriggerModel,
    _OmittableString,
    _PipelineName,
    _StrictTimeoutSeconds,
)
from elspeth.web.composer.source_demand import SOURCE_DEMAND_LIMIT_MESSAGE
from elspeth.web.composer.state import (
    CoalesceBranches,
    CompositionState,
    EdgeSpec,
    NodeSpec,
    PipelineMetadataPatch,
    SourceSpec,
    ValidationEntry,
    _batch_aware_placement_error,
    _batch_aware_required_input_fields_error,
    _validate_gate_expression,
    _validate_gate_route_parity,
    composer_component_kind,
    edge_lowering_error,
    on_error_guidance,
    queue_node_contract_error,
)
from elspeth.web.composer.state_comparison import same_value
from elspeth.web.composer.tools._common import (
    _LLM_OPTIONS_OWNERSHIP_SCHEMA_NOTE,
    _STEP_DESCRIPTION_DESCRIPTION,
    _TRIGGER_CONDITION_DESCRIPTION,
    EmptyToolArgumentsModel,
    ExplicitNullFailureRoute,
    FailureRouteChoiceError,
    FailureRouteIntent,
    OmittedFailureRoute,
    ToolContext,
    ToolResult,
    _apply_merge_patch,
    _attach_post_call_hints,
    _canonical_interpretation_requirement_error,
    _canonicalize_authored_interpretation_requirements,
    _composition_canonical_interpretation_requirement_error,
    _discovery_result,
    _echoed_metadata_note,
    _failure_result,
    _mutation_result,
    _normalize_echoed_interpretation_requirements,
    _options_with_default_llm_reviews,
    _path_policy_refusal_message,
    _plugin_selection_violation,
    _post_mutation_invariant_error,
    _prevalidate_transform_for_context,
    _prohibited_section,
    _reserved_connection_names,
    _row_union_node_contract_error,
    _runtime_owned_llm_option_error,
    _saved_graph_credential_wiring_contract_failure,
    _saved_graph_plugin_policy_failure,
    _saved_graph_rejection_result,
    _validate_aggregation_trigger,
    _validate_transform_provider_config_path,
    resolve_failure_route_choice,
    review_reconciliation_failure_message,
    scrape_header_refusal,
    supplied_failure_route,
)
from elspeth.web.composer.tools._naming_disclosure import _disclose_node_name_constraints
from elspeth.web.composer.tools.binding import bind_arguments
from elspeth.web.composer.tools.blobs import (
    _file_inject_node_option_error,
    _llm_authored_inline_prompt_surface_error,
    _prompt_and_reviews_unchanged,
    _PromptReplacement,
    _structured_prompt_template_refusal,
    _whole_prompt_text_replacement,
    _written_options_for_prompt_replacement,
    _written_options_keeping_an_unchanged_prompt,
)
from elspeth.web.composer.tools.declarations import (
    EffectDomain,
    ToolDeclaration,
    ToolEffects,
    ToolKind,
)
from elspeth.web.composer.tools.graph_mutation_responses import (
    CHANGE_SUBSTRING_RESPONSE,
    METADATA_UNCHANGED_MESSAGE,
    PATCH_NODE_OPTIONS_RESPONSE,
    REMOVE_EDGE_RESPONSE,
    REMOVE_NODE_RESPONSE,
    REOPENED_REVIEWS_LISTED_MAX,
    SET_METADATA_RESPONSE,
    SPLICE_TRANSFORM_RESPONSE,
    UPSERT_EDGE_RESPONSE,
    UPSERT_NODE_RESPONSE,
)
from elspeth.web.composer.tools.mutation_responses import PROMPT_UNCHANGED_NOTE
from elspeth.web.composer.tools.prompt_target_responses import (
    PROMPT_TARGETS_RESPONSE_CONTRACT,
    PromptTargetMetadata,
    PromptTargetsResponse,
)
from elspeth.web.credential_guard import CredentialMaterialRefused, require_no_credential_material_for_tool
from elspeth.web.interpretation_state import (
    AUTHORING_METADATA_OPTION_KEYS,
    INTERPRETATION_REQUIREMENTS_KEY,
    PROMPT_TEMPLATE_PARTS_KEY,
    InterpretationReviewCapacityError,
    InterpretationReviewSite,
    approved_prompt_artifact_hash_from_options,
    composition_review_contract_error,
    pending_execution_interpretation_sites,
    reconcile_authoritative_reviews,
    serialize_authoring_review_options,
)

_NODE_ROUTING_OPTION_PATCH_KEYS: Final[frozenset[str]] = frozenset({"input", "on_success", "on_error", "routes", "fork_to"})


class _UpsertNodeTriggerModel(_NodeTriggerModel):
    """Admit the positive trigger bounds disclosed by incremental authoring.

    Full-state admission retains its separate shape-only trigger contract;
    TriggerConfig applies these domain bounds during semantic validation.
    """

    count: _JsonInteger | None = Field(default=None, ge=1)
    timeout_seconds: StrictFloat | None = Field(default=None, gt=0)


class _UpsertNodeArgumentsModel(BaseModel):
    id: str
    node_type: NodeType
    input: str
    routing_only: StrictBool = False
    plugin: str | None = None
    on_success: str | None = None
    on_error: Annotated[str, Field(min_length=1)] | None = None
    options: dict[str, Any] = Field(default_factory=dict)
    condition: str | None = None
    routes: dict[str, str] | None = None
    fork_to: list[str] | None = None
    branches: list[str] | dict[str, str] | None = None
    policy: str | None = None
    merge: str | None = None
    trigger: _UpsertNodeTriggerModel | None = None
    output_mode: Literal["passthrough", "transform"] | None = None
    expected_output_count: _JsonInteger | None = None
    timeout_seconds: _StrictTimeoutSeconds | None = None
    description: str | None = None
    scope_name: str | None = None
    scope_opener: str | None = None
    scope_policy: Literal["require_all", "best_effort"] | None = None

    model_config = ConfigDict(extra="forbid")


class _UpsertEdgeArgumentsModel(BaseModel):
    id: str
    from_node: str
    to_node: str
    edge_type: EdgeType
    label: str | None = None

    model_config = ConfigDict(extra="forbid")


class _RemoveByIdArgumentsModel(BaseModel):
    id: str

    model_config = ConfigDict(extra="forbid")


class _SetMetadataPatchModel(BaseModel):
    # An omitted field is unchanged; read the supplied set with exclude_unset.
    # name refuses null and blank text: a set name is always a visible name.
    name: _PipelineName = None
    description: _OmittableString = None

    model_config = ConfigDict(extra="forbid")


class _SetMetadataArgumentsModel(BaseModel):
    patch: _SetMetadataPatchModel

    model_config = ConfigDict(extra="forbid")


class _NodeNotesPayload(TypedDict, total=False):
    server_owned_metadata_note: str
    superseded_review_ids: list[str]
    prompt_unchanged_node_ids: list[str]
    prompt_unchanged_note: str


class _TransformPolicyCapabilityPayload(TypedDict):
    capability: str
    control_role: str | None
    blocks_positive_detection: bool


class _TransformIndexEntryPayload(TypedDict):
    name: str
    description: str
    capability_tags: list[str]
    web_config_authority: str
    policy_capabilities: list[_TransformPolicyCapabilityPayload]


class _TransformIndexPayload(TypedDict):
    available: list[_TransformIndexEntryPayload]
    prohibited: tuple[ProhibitedPluginDisclosure, ...]
    details_tool: Literal["get_plugin_schema"]


def _transform_index_payload(context: ToolContext) -> _TransformIndexPayload:
    """Project the policy-visible transforms to selection facts; configuration stays with get_plugin_schema."""
    return {
        "available": [
            {
                "name": item.name,
                "description": item.description,
                "capability_tags": list(item.capability_tags),
                "web_config_authority": item.web_config_authority.value,
                "policy_capabilities": [
                    {
                        "capability": declaration.capability.value,
                        "control_role": declaration.control_role.value if declaration.control_role is not None else None,
                        "blocks_positive_detection": declaration.blocks_positive_detection,
                    }
                    for declaration in item.policy_capabilities
                ],
            }
            for item in context.catalog.list_transforms()
        ],
        "prohibited": _prohibited_section(context.catalog.list_prohibited_transforms()),
        "details_tool": PLUGIN_INDEX_DETAILS_TOOL,
    }


def _handle_list_transforms(
    _validated: EmptyToolArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    return _discovery_result(state, _transform_index_payload(context))


_LIST_TRANSFORMS_DECLARATION = ToolDeclaration(
    name="list_transforms",
    response_contract=PLUGIN_INDEX_RESPONSE_CONTRACT,
    binding=bind_arguments(EmptyToolArgumentsModel, _handle_list_transforms, label="list_transforms arguments"),
    kind=ToolKind.DISCOVERY,
    description=(
        "List available transform plugins as a selection index: each entry carries only `name`, "
        "`description`, `capability_tags`, `web_config_authority` and `policy_capabilities` "
        "(`capability`, `control_role`, `blocks_positive_detection`), with no configuration. "
        "Use `details_tool` (get_plugin_schema) for one plugin's configuration and "
        "get_plugin_assistance for its guidance. "
        "The result's `prohibited` array names any transform categorically banned from "
        "the web authoring surface by security policy, with its closed `reason` and "
        "`explanation` — cite it when a user asks why a specific plugin is unavailable. "
        "If the request carries `authoring_aids.discovery_digest`, that is the plugin index: call this listing "
        "only for a fact it lacks."
    ),
    json_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    cacheable=True,
)


def _handle_list_sinks(
    _validated: EmptyToolArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    return _discovery_result(
        state,
        {
            "available": context.catalog.list_sinks(),
            "prohibited": _prohibited_section(context.catalog.list_prohibited_sinks()),
        },
    )


_LIST_SINKS_DECLARATION = ToolDeclaration(
    name="list_sinks",
    response_contract=PLUGIN_INVENTORY_RESPONSE_CONTRACT,
    binding=bind_arguments(EmptyToolArgumentsModel, _handle_list_sinks, label="list_sinks arguments"),
    kind=ToolKind.DISCOVERY,
    description=(
        "List available sink plugins. Each entry summarizes its options in `config_fields` "
        "(name, type, required, description, default per option), usage guidance, "
        "and `secret_requirements`. "
        "The result's `prohibited` array names any sink categorically banned from "
        "the web authoring surface by security policy, with its closed reason and "
        "explanation — cite it when a user asks why a specific plugin is unavailable. "
        "If the request carries `authoring_aids.discovery_digest`, that is the plugin index: call this listing "
        "only for a fact it lacks. Call get_plugin_schema for a chosen plugin's option contract and hints."
    ),
    json_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    cacheable=True,
)


_UPSERT_NODE_DECLARATION_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "description": "Unique node identifier."},
        "node_type": {
            "type": "string",
            "enum": list(literal_values(NodeType)),
            "description": (
                "Node kind. Choose transform for a per-row plugin, aggregation for a batch-aware plugin with optional triggers, "
                "collector for a batch-aware plugin closing a declared EXPAND scope, gate for conditional routing or fan-out, "
                "queue for explicit fan-in, coalesce to merge branch fields, or row_union to release original branch rows "
                "without merging. Supply only fields supported by the chosen kind."
            ),
        },
        "plugin": {
            "type": ["string", "null"],
            "description": (
                "Plugin name. Required for transform/aggregation/collector. Explicitly supply it when replacing an existing "
                "configured plugin node; leave it out with routing_only=true. Null for gate/coalesce/row_union/queue."
            ),
        },
        "input": {
            "type": "string",
            "description": (
                "Match the upstream connection by name (on_success, routes or fork_to), regardless of graph topology. "
                "An aggregation, queue or coalesce can publish under its own id. "
                "For queue use its shared connection name; for coalesce "
                "and row_union use the first branch connection as the required placeholder, while branches "
                "provide the actual consuming bindings."
            ),
        },
        "routing_only": {
            "type": "boolean",
            "description": (
                "Set true to change only input, on_success and on_error of an existing transform; its plugin, "
                "options (file-held prompts included) and description stay as stored. Send id, node_type 'transform', "
                "input (the current one when it does not change) and only the routes that change. A null route is "
                "refused. Default false."
            ),
        },
        "on_success": {
            "type": ["string", "null"],
            "description": (
                "Match a downstream input, branches value or sink_name by connection name. "
                "Required for transform/collector/row_union. Aggregation may omit it to publish under its own node id. "
                "Gates use routes and, for forks, fork_to; queues omit it. A row_union MUST publish to a processing connection, never "
                "directly to a sink. A coalesce normally publishes under its own node id; its "
                "optional on_success may name only a sink."
            ),
        },
        "on_error": {
            "type": ["string", "null"],
            "minLength": 1,
            "description": (
                "Transforms, aggregations and gates require an explicit choice. Omit only to keep a same-kind choice. "
                "Use 'discard' or an eligible sink. A transform or gate in a group can name the step that closes it to count the row as lost. "
                "Gate on_error is node-level, never an edge. It covers evaluation errors, unknown routes and non-boolean, non-text results. "
                "A failed batch applies it to every row. Discard records gate failures and quarantines transform or aggregation errors."
            ),
        },
        "options": {
            "type": "object",
            "description": (
                "Complete author-owned plugin config for transform, aggregation, and collector nodes. Explicitly supply it "
                "when replacing an existing configured plugin node; omitted options are not merged. With routing_only=true "
                "leave options out; the stored options are kept. "
                "A queue permits only its optional "
                "description. Other structural kinds do not take plugin configuration. The schema: block declares what "
                "ARRIVES for consumed fields and the OUTPUT type for fields the node creates. "
                "Convert arriving values at the source or with an upstream type_coerce; an output declaration checks values but does not convert them. "
                "An int satisfies float. Row-column options use the field name carried by upstream rows, normally a normalized header or source field_mapping target."
                + _LLM_OPTIONS_OWNERSHIP_SCHEMA_NOTE
            ),
        },
        "condition": {"type": ["string", "null"], "description": "Gate expression per row. Return a boolean or a text route label."},
        "routes": {
            "type": ["object", "null"],
            "additionalProperties": {"type": "string"},
            "description": (
                "Map both 'true' and 'false' for booleans, or the returned text labels, to a sink, a connection, "
                "'discard' for an audited gate_discarded drop, or 'fork' with fork_to."
            ),
        },
        "fork_to": {
            "type": ["array", "null"],
            "items": {"type": "string"},
            "description": "List branches exactly when a gate route targets 'fork'. That route copies the row to every branch.",
        },
        "branches": {
            "type": ["array", "object", "null"],
            "items": {"type": "string"},
            "additionalProperties": {"type": "string"},
            "description": (
                "Branch inputs for coalesce or row_union — list form, or {branch_name: input_connection} "
                "when a branch flows through transforms. A row_union consumes EVERY branches value as a "
                "real input and releases the original rows without merging fields."
            ),
        },
        "policy": {
            "type": ["string", "null"],
            "description": "Arrival policy (coalesce only). Omitting it means 'require_all', the runtime default — every branch must arrive.",
        },
        "merge": {
            "type": ["string", "null"],
            "description": "Field merge strategy (coalesce only). Omitting it means 'union', the runtime default. A shared union field needs one compatible actual type on every branch; any counts as a type.",
        },
        "trigger": {
            "type": ["object", "null"],
            "description": "Optional early batch trigger config (aggregation only). Omit, null, or {} for end-of-source-only aggregation.",
            "additionalProperties": False,
            "properties": {
                "count": {
                    "type": ["integer", "null"],
                    "minimum": 1,
                    "description": "Flush after this many accepted rows.",
                },
                "timeout_seconds": {
                    "type": ["number", "null"],
                    "exclusiveMinimum": 0,
                    "description": "Flush after this many seconds since the first accepted row.",
                },
                "condition": {
                    "type": ["string", "null"],
                    "description": _TRIGGER_CONDITION_DESCRIPTION,
                },
            },
        },
        "output_mode": {
            "type": ["string", "null"],
            "enum": ["passthrough", "transform", None],
            "description": "Aggregation output mode (aggregation only). Defaults to 'transform'. Passthrough keeps the same row tokens and admits only a batch plugin that flushes exactly one row per buffered row; check its catalogue aggregation_output_modes. Otherwise use transform.",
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
            "description": "A finite positive structural-barrier timeout in seconds (coalesce/row_union only).",
        },
        "description": {
            "type": ["string", "null"],
            "description": _STEP_DESCRIPTION_DESCRIPTION + " Leave it out with routing_only=true; the stored one is kept.",
        },
        "scope_name": {
            "type": ["string", "null"],
            "description": "Scope identifier for the EXPAND group this collector closes (collector only).",
        },
        "scope_opener": {
            "type": ["string", "null"],
            "description": "Node id of the multi-row transform that opens the collector's EXPAND group (collector only).",
        },
        "scope_policy": {
            "type": ["string", "null"],
            "enum": ["require_all", "best_effort", None],
            "description": (
                "Group arrival policy (collector only). REQUIRED for collectors — no default; the author "
                "decides whether a lost member fails the group."
            ),
        },
    },
    "required": ["id", "node_type", "input"],
    "additionalProperties": False,
}


def _handle_upsert_node(
    validated: _UpsertNodeArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    result = _execute_upsert_node(validated, state, context)
    if not result.success:
        return result
    if validated.routing_only:
        # No configuration changed, so no catalogue configuration hints.
        return result
    node_id = validated.id
    node = next((n for n in result.updated_state.nodes if n.id == node_id), None)
    # Offensive programming: _execute_upsert_node succeeded above, so the
    # node it just upserted MUST be on the post-mutation state. Absence
    # here would be a bug in state.with_node, not a runtime condition.
    if node is None:
        raise AssertionError(
            f"_execute_upsert_node succeeded for node '{node_id}' but the post-mutation state does not contain it — invariant violation."
        )
    return _attach_post_call_hints(
        result,
        context.catalog,
        plugin_type="transform",
        tool_name="upsert_node",
        plugin_name=node.plugin,
        config_snapshot=node.options,
    )


_UPSERT_NODE_DECLARATION = ToolDeclaration(
    name="upsert_node",
    response_contract=UPSERT_NODE_RESPONSE,
    binding=bind_arguments(_UpsertNodeArgumentsModel, _handle_upsert_node, label="upsert_node arguments"),
    kind=ToolKind.MUTATION,
    description=(
        "Add or update a pipeline node. Prompt templates must fit 65536 bytes and all prompt files must fit 262144 bytes each. Use explicit source schemas for wide field requirements. "
        "upsert_node replaces the node: when updating an existing configured transform/aggregation/collector, "
        "explicitly supply plugin and complete author-owned options. Try "
        "get_pipeline_state(component='set_pipeline_arguments'). If unavailable, read the node by id. "
        "To change only what an existing transform reads or where its rows go, send routing_only=true with id, "
        "node_type, input and only the routes that change: its plugin, options and description stay as stored, and "
        "the call does not re-check them. Applied edits return whole-graph `validation` and, instead of the echo, "
        "`routing_update` (`id`, `input`, `on_success`, `on_error`), `options_preserved` true, "
        "`reopened_reviews` (`component_id`, `kind`, `user_term`; at most 32) and `reopened_review_count` (all of "
        "them). A review of what feeds the step (prompt shield) "
        "re-opens when the rewire changes that fact; each one must be approved again before a run. "
        "Fields are node_type-dependent: "
        "transform/aggregation use plugin+options; "
        "gate requires condition, routes and node-level on_error. Pair a 'fork' destination with fork_to. "
        "coalesce uses branches+policy+merge; "
        "row_union is a plugin-free require_all N-to-N barrier: provide at least "
        "two ordered branches, set input to the first branch connection, set "
        "on_success to a processing connection (never a sink), omit policy/merge/"
        "options/routing fields, and optionally set a finite positive timeout_seconds; "
        "queue is a structural fan-in point — set id == input to the shared "
        "connection name, omit plugin and every routing field (on_success/"
        "on_error/routes/fork_to), and options accepts only an optional "
        "description. Multiple producers may publish that name precisely "
        "because the queue is declared. "
        "collector closes a declared EXPAND scope with a batch-aware plugin: "
        "set scope_name, scope_opener (the multi-row transform that opens the "
        "group), and scope_policy ('require_all' or 'best_effort', no default). "
        "Omit fields that don't apply to your node_type. "
        "On structured prompts, changed prompt_template with prompt_template_parts: null "
        "replaces the whole prompt. Identical rendered text keeps its parts. Applied results list removed vague-term reviews in `superseded_review_ids`. "
        "Resend unchanged nodes from get_pipeline_state(component='set_pipeline_arguments') "
        "if available. Keep each input's blob_id. Changed prompt_template needs prompt_template_parts (prompt_template_parts_required)."
    ),
    json_schema=_UPSERT_NODE_DECLARATION_JSON_SCHEMA,
    augments_on_failure=True,
)


def _handle_upsert_edge(
    validated: _UpsertEdgeArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    return _execute_upsert_edge(validated, state, context)


_UPSERT_EDGE_DECLARATION = ToolDeclaration(
    name="upsert_edge",
    response_contract=UPSERT_EDGE_RESPONSE,
    binding=bind_arguments(_UpsertEdgeArgumentsModel, _handle_upsert_edge, label="upsert_edge arguments"),
    kind=ToolKind.MUTATION,
    description=(
        "Add or update an edge. Create the producer first. Only sources and nodes produce rows. "
        "A declared sink target updates an existing producer's runtime route. "
        "Retargeting can clear the former sink route. "
        "edge_type='on_error' sink wiring is supported for transform/aggregation nodes only; "
        "a gate's expression-error policy is node-level and must be set with upsert_node.on_error. "
        "Use route_true or route_false for booleans, fork for fan-out. Set text routes on the gate."
    ),
    json_schema={
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "Unique edge identifier."},
            "from_node": {"type": "string", "description": "Producer node ID or source name (default 'source')."},
            "to_node": {"type": "string", "description": "Destination node ID or sink name."},
            "edge_type": {
                "type": "string",
                "enum": list(literal_values(EdgeType)),
                "description": (
                    "Connection kind. Use on_success for a direct success relationship; on_error only from a transform or "
                    "aggregation to a sink; route_true or route_false for boolean routes; fork for gate fan-out. "
                    "Set gate error policy on the node. Processing edges are for display. Set connection fields separately."
                ),
            },
            "label": {"type": ["string", "null"], "description": "Display label."},
        },
        "required": ["id", "from_node", "to_node", "edge_type"],
        "additionalProperties": False,
        "examples": [
            {
                "id": "e_judge_layers_error",
                "from_node": "judge_layers",
                "to_node": "llm_failures",
                "edge_type": "on_error",
                "label": "LLM failures",
            }
        ],
    },
)


def _handle_remove_node(
    validated: _RemoveByIdArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    return _execute_remove_node(validated, state, context)


_REMOVE_NODE_DECLARATION = ToolDeclaration(
    name="remove_node",
    response_contract=REMOVE_NODE_RESPONSE,
    binding=bind_arguments(_RemoveByIdArgumentsModel, _handle_remove_node, label="remove_node arguments"),
    kind=ToolKind.MUTATION,
    description="Remove a node and all its edges.",
    json_schema={
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "Node ID to remove."},
        },
        "required": ["id"],
        "additionalProperties": False,
    },
)


def _handle_remove_edge(
    validated: _RemoveByIdArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    return _execute_remove_edge(validated, state, context)


_REMOVE_EDGE_DECLARATION = ToolDeclaration(
    name="remove_edge",
    response_contract=REMOVE_EDGE_RESPONSE,
    binding=bind_arguments(_RemoveByIdArgumentsModel, _handle_remove_edge, label="remove_edge arguments"),
    kind=ToolKind.MUTATION,
    description="Remove an edge by ID. Removing a source edge leaves its required on_success route in place.",
    json_schema={
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "Edge ID to remove."},
        },
        "required": ["id"],
        "additionalProperties": False,
    },
)


def _translate_metadata_error(received: ReceivedToolArguments, exc: PydanticValidationError) -> ToolArgumentError:
    if any(error["loc"] == ("patch", "name") and error["type"] == "value_error" for error in exc.errors(include_input=False)):
        return ToolArgumentError(
            argument="set_metadata arguments",
            expected="an object with a nonblank patch.name",
            actual_type="invalid value",
            code="invalid_metadata_name",
            schema_violations=(SchemaViolation(loc=("patch", "name"), code=SchemaViolationCode.INVALID_VALUE),),
        )
    return ToolArgumentError(
        argument="set_metadata arguments",
        expected="object conforming to _SetMetadataArgumentsModel",
        actual_type=type(exc).__name__,
        code="model_validation",
    )


def _handle_set_metadata(
    validated: _SetMetadataArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    return _execute_set_metadata(validated, state, context)


_SET_METADATA_DECLARATION = ToolDeclaration(
    name="set_metadata",
    response_contract=SET_METADATA_RESPONSE,
    binding=bind_arguments(
        _SetMetadataArgumentsModel,
        _handle_set_metadata,
        label="set_metadata arguments",
        translate=_translate_metadata_error,
    ),
    kind=ToolKind.MUTATION,
    description=(
        "Update pipeline metadata (name and description only). Omit description to leave it unchanged. "
        "Pass an empty string to clear it. Name can only be replaced with a nonblank string. "
        "When the change is applied, `changed_fields` lists the fields whose values changed. When nothing changed it is empty, and `message` says so."
    ),
    json_schema={
        "type": "object",
        "properties": {
            "patch": {
                "type": "object",
                "description": "Partial metadata update. Only included fields are changed.",
                "additionalProperties": False,
                "properties": {
                    "name": {"type": "string", "description": "Pipeline name. Cannot be cleared; a pipeline always has a name."},
                    "description": {"type": "string"},
                },
            },
        },
        "required": ["patch"],
        "additionalProperties": False,
    },
)


def _execute_upsert_queue_node(
    validated: _UpsertNodeArgumentsModel,
    state: CompositionState,
    *,
    turn_start: CompositionState | None,
) -> ToolResult:
    """Insert/update a canonical structural queue node.

    Construct the NodeSpec from the validated arguments verbatim, run ONLY the
    intrinsic ``queue_node_contract_error`` guard, and mutate (``with_node``)
    only after that check passes. A malformed queue (id != input, any
    forbidden field, unknown/typed option) returns an ordinary
    saved-graph refusal and leaves the exact prior state/version unchanged —
    ``with_node`` is never reached, so the mutation is atomic. A canonical
    queue succeeds and persists even when the resulting pipeline is
    incomplete (missing producers/downstream); completeness is validation
    telemetry surfaced on the returned ``ToolResult.validation``, not a
    mutation rejection.
    """
    fork_to: tuple[str, ...] | None = tuple(validated.fork_to) if validated.fork_to is not None else None
    branches: CoalesceBranches | None = None
    if validated.branches is not None:
        # pydantic validated branches as exactly list[str] | dict[str, str]; dispatch on
        # the concrete constructed type rather than re-checking shape via an ABC.
        branches = dict(validated.branches) if type(validated.branches) is dict else tuple(validated.branches)
    node = NodeSpec(
        id=validated.id,
        node_type="queue",
        plugin=validated.plugin,
        input=validated.input,
        on_success=validated.on_success,
        on_error=validated.on_error,
        options=dict(validated.options),
        condition=validated.condition,
        routes=validated.routes,
        fork_to=fork_to,
        branches=branches,
        policy=validated.policy,
        merge=validated.merge,
        trigger=validated.trigger.authored_fields() if validated.trigger is not None else None,
        output_mode=validated.output_mode,
        expected_output_count=validated.expected_output_count,
        timeout_seconds=validated.timeout_seconds,
        description=validated.description,
        scope_name=validated.scope_name,
        scope_opener=validated.scope_opener,
        scope_policy=validated.scope_policy,
    )
    contract_error = queue_node_contract_error(node)
    if contract_error is not None:
        return _saved_graph_rejection_result(
            state, contract_error, error_code="queue_config_invalid", rejected_component=f"node:{validated.id}"
        )

    # A queue can stand where a step with a decision stood; the draft then notes that decision.
    new_state = _reconcile_graph_mutation_reviews(state, state.with_node(node), turn_start=turn_start)
    if isinstance(new_state, ToolResult):
        return new_state
    affected = {validated.id}
    for edge in new_state.edges:
        if edge.from_node == validated.id or edge.to_node == validated.id:
            affected.add(edge.from_node)
            affected.add(edge.to_node)
    return _mutation_result(new_state, tuple(sorted(affected)))


def _execute_upsert_node(
    validated: _UpsertNodeArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Add or update a pipeline node."""
    if validated.routing_only:
        return _execute_routing_only_upsert(validated, state, turn_start=context.turn_start_state)
    node_ref = f"node:{validated.id}"
    if validated.node_type == "aggregation" and (validated.output_mode is None or validated.output_mode in OutputMode):
        mode = OutputMode.TRANSFORM if validated.output_mode is None else OutputMode(validated.output_mode)
        count_error = mode.expected_output_count_error(validated.expected_output_count)
        if count_error is not None:
            return _saved_graph_rejection_result(
                state,
                count_error,
                error_code="aggregation_expected_output_count_mode_invalid",
                rejected_component=node_ref,
            )
    node_id = validated.id
    node_type = validated.node_type
    plugin = validated.plugin
    node_options: Mapping[str, Any] = validated.options
    existing_node = next((node for node in state.nodes if node.id == node_id), None)
    if (
        existing_node is not None
        and existing_node.plugin is not None
        and existing_node.node_type in ("transform", "aggregation", "collector")
        and node_type in ("transform", "aggregation", "collector")
        and not {"plugin", "options"} <= validated.model_fields_set
    ):
        return _saved_graph_rejection_result(
            state,
            "upsert_node replaces the node, including its plugin configuration. For an existing configured "
            "transform, aggregation, or collector, explicitly supply plugin and complete author-owned options "
            "(get_pipeline_state(component='set_pipeline_arguments') gives the authoring payload). To change only a "
            "transform's input, on_success or on_error, send routing_only=true with id, node_type, input and the "
            "routes that change; its options stay as stored.",
            error_code="argument_error",
            rejected_component=node_ref,
        )
    prior_node = existing_node if existing_node is not None and existing_node.node_type == node_type else None
    on_error = validated.on_error
    if node_type in ("transform", "aggregation", "gate"):
        try:
            on_error = resolve_failure_route_choice(
                supplied_failure_route(on_error)
                if "on_error" in validated.model_fields_set
                else OmittedFailureRoute(previous=prior_node.on_error if prior_node is not None else None),
                field="on_error",
            ).value
        except FailureRouteChoiceError as exc:
            return _saved_graph_rejection_result(
                state, f"Node '{validated.id}': {exc}", error_code="failure_route_required", rejected_component=node_ref
            )
    # Echo tolerance (elspeth-c67fbbbd83): requirement rows echoed verbatim
    # from the stored node reduce to author shells; the reconciliation pass
    # below restores the server rows. Non-matching values still reject.
    from elspeth.web.composer.tools._common import _server_staged_requirement_boundary

    node_options, review_refusal = _server_staged_requirement_boundary(
        node_options, stored_options=existing_node.options if existing_node is not None else None, node_id=node_id
    )
    if review_refusal is not None:
        return _saved_graph_rejection_result(state, review_refusal, error_code="server_owned_review_protected", rejected_component=node_ref)
    node_options, requirement_echo = _normalize_echoed_interpretation_requirements(
        node_options,
        stored_options=existing_node.options if existing_node is not None else None,
    )
    runtime_owned_error = _runtime_owned_llm_option_error(
        plugin,
        node_options,
        tool_name="upsert_node",
        component_id=node_id,
    )
    if runtime_owned_error is not None:
        error_code = "interpretation_requirements_invalid" if INTERPRETATION_REQUIREMENTS_KEY in node_options else "plugin_options_invalid"
        return _saved_graph_rejection_result(
            state, f"Node '{node_id}': {runtime_owned_error}", error_code=error_code, rejected_component=node_ref
        )
    node_options = _canonicalize_authored_interpretation_requirements(
        node_options,
        component_id=node_id,
        existing_options=existing_node.options if existing_node is not None else None,
    )
    # prompt_template as text with prompt_template_parts: null REPLACES the
    # stored prompt (see _whole_prompt_text_replacement). Every refusal below
    # still returns the untouched ``state``, and reviews reconcile against it.
    replacement: _PromptReplacement | None = None
    resent_prompt: NodeSpec | None = None
    if plugin == "llm" and existing_node is not None and existing_node.plugin == "llm":
        # The stored prompt's own text replaces nothing, whatever the parts key says.
        kept_options = _written_options_keeping_an_unchanged_prompt(existing_node.options, node_options, merge_patch=False)
        if kept_options is not None:
            node_options = kept_options
            resent_prompt = existing_node
        replacement = _whole_prompt_text_replacement(existing_node.options, node_options)
    if replacement is not None:
        # A stored row that is already non-canonical is refused first, so the
        # replacement can never launder a malformed row away.
        stored_error = _composition_canonical_interpretation_requirement_error(state, tool_name="upsert_node")
        if stored_error is not None:
            return _saved_graph_rejection_result(
                state, stored_error, error_code="interpretation_requirements_invalid", rejected_component=node_ref
            )
        assert existing_node is not None
        node_options, conflict = _written_options_for_prompt_replacement(node_options, existing_node.options)
        if conflict is not None:
            return _saved_graph_rejection_result(
                state, f"Node '{node_id}': {conflict}", error_code="vague_term_unwired", rejected_component=node_ref
            )
    header_error = scrape_header_refusal(node_id, plugin, node_options)
    if header_error is not None:
        return _saved_graph_rejection_result(state, header_error, error_code="plugin_options_invalid", rejected_component=node_ref)
    review_options = _options_with_default_llm_reviews(
        node_id=node_id,
        plugin=plugin,
        options=node_options,
        existing_options=existing_node.options if existing_node is not None else None,
    )
    if plugin == "llm":
        structured_error = _structured_prompt_template_refusal(
            node_id,
            replacement.base_options if replacement is not None else existing_node.options if existing_node is not None else {},
            review_options,
        )
        if structured_error is not None:
            return _saved_graph_rejection_result(
                state, structured_error, error_code="prompt_template_parts_required", rejected_component=node_ref
            )
    canonical_error = _canonical_interpretation_requirement_error(
        review_options,
        tool_name="upsert_node",
    )
    if canonical_error is not None:
        return _saved_graph_rejection_result(
            state,
            f"Node '{node_id}': {canonical_error}",
            error_code="interpretation_requirements_invalid",
            rejected_component=node_ref,
        )
    if node_type == "queue":
        # Canonical invariant B applies to structural queues too; the queue
        # contract then decides whether those canonical options are permitted.
        return _execute_upsert_queue_node(
            validated.model_copy(update={"options": dict(review_options)}),
            state,
            turn_start=context.turn_start_state,
        )
    credential_error = _saved_graph_credential_wiring_contract_failure(
        state,
        component_id=node_id,
        component_type="node",
        plugin_type="transform" if plugin is not None else None,
        plugin_name=plugin,
        options=review_options,
    )
    if credential_error is not None:
        return credential_error

    # Validate plugin for types that require one.
    # Gates and coalesces intentionally have plugin=None (they're expression-based or
    # structural, not plugin-driven), so the "and plugin is not None" guard covers them.
    # NodeSpec documents this: "plugin: Plugin name. None for gates and coalesces."
    # Collectors reuse the batch-transform plugin contract, so their plugin
    # runs the same policy/prevalidation gates (barrier-scopes spec §3).
    if node_type in ("transform", "aggregation", "collector") and plugin is not None:
        plugin_error = _plugin_selection_violation(context, "transform", plugin)
        if plugin_error is not None:
            return _saved_graph_plugin_policy_failure(state, plugin_error, component=None, rejected_component=node_ref)
        context.catalog.get_schema("transform", plugin)

        batch_placement_error = _batch_aware_placement_error(
            node_id,
            node_type,
            plugin,
            validated.output_mode,
            validated.trigger.authored_fields() if validated.trigger is not None else None,
        )
        if batch_placement_error is not None:
            return _saved_graph_rejection_result(
                state, batch_placement_error, error_code="batch_transform_misplaced", rejected_component=node_ref
            )

        batch_required_error = _batch_aware_required_input_fields_error(node_id, plugin, node_options)
        if batch_required_error is not None:
            return _saved_graph_rejection_result(
                state, batch_required_error, error_code="batch_required_fields_invalid", rejected_component=node_ref
            )

        # Before prevalidation, which withholds a top-level inline_content marker
        # as a deferred value: an LLM-authored blob in an llm prompt surface or
        # model refuses with the wire_blob_inline_ref text on every path.
        prompt_surface_error = _llm_authored_inline_prompt_surface_error(
            context,
            tool_name="upsert_node",
            node_id=node_id,
            plugin=plugin,
            options=review_options,
        )
        if prompt_surface_error is not None:
            return prompt_surface_error.on_saved_graph(state, node_ref)
        # file_inject content is a user-uploaded file on every authoring path.
        file_inject_error = _file_inject_node_option_error(
            context,
            tool_name="upsert_node",
            node_id=node_id,
            plugin=plugin,
            options=review_options,
        )
        if file_inject_error is not None:
            return _saved_graph_rejection_result(
                state, file_inject_error, error_code="file_inject_content_not_uploaded", rejected_component=node_ref
            )

        prevalidation_error = _prevalidate_transform_for_context(context, plugin, review_options)
        if prevalidation_error is not None:
            return _saved_graph_rejection_result(
                state,
                prevalidation_error[0],
                error_code=prevalidation_error[1],
                rejected_component=node_ref,
                plugin_identity=("transform", plugin),
            )

        provider_path_error = _validate_transform_provider_config_path(
            review_options,
            context.data_dir,
            session_id=context.session_id,
            require_data_dir=context.require_data_dir_for_paths,
            mcp_root_authority=context.mcp_root_authority,
        )
        if provider_path_error is not None:
            return _saved_graph_rejection_result(
                state,
                _path_policy_refusal_message(
                    context,
                    "Node options.provider_config.persist_directory is outside this session's permitted locations. Use an authorized session-local directory.",
                ),
                error_code="provider_config_path_policy_invalid",
                rejected_component=node_ref,
            )

    condition = validated.condition
    if node_type == "gate" and condition is not None:
        expr_error = _validate_gate_expression(condition)
        if expr_error is not None:
            return _saved_graph_rejection_result(
                state, f"Node '{node_id}': {expr_error}", error_code="gate_condition_invalid", rejected_component=node_ref
            )
        parity_error = _validate_gate_route_parity(condition, validated.routes)
        if parity_error is not None:
            return _saved_graph_rejection_result(
                state, f"Node '{node_id}': {parity_error}", error_code="gate_route_labels_mismatch", rejected_component=node_ref
            )
    if node_type == "aggregation":
        trigger_error = _validate_aggregation_trigger(validated.trigger.authored_fields() if validated.trigger is not None else None)
        if trigger_error is not None:
            return _saved_graph_rejection_result(
                state, f"Node '{node_id}': {trigger_error}", error_code="aggregation_trigger_invalid", rejected_component=node_ref
            )
    if node_type in ("transform", "aggregation", "collector") and plugin is None:
        return _saved_graph_rejection_result(
            state,
            f"Node '{node_id}': {node_type} plugin is required.",
            error_code=missing_plugin_error_code(node_type),
            rejected_component=node_ref,
        )

    fork_to: tuple[str, ...] | None = tuple(validated.fork_to) if validated.fork_to is not None else None

    branches: CoalesceBranches | None = None
    if validated.branches is not None:
        # pydantic validated branches as exactly list[str] | dict[str, str]; dispatch on
        # the concrete constructed type rather than re-checking shape via an ABC.
        branches = dict(validated.branches) if type(validated.branches) is dict else tuple(validated.branches)

    node = NodeSpec(
        id=node_id,
        node_type=node_type,
        plugin=plugin,
        input=validated.input,
        on_success=validated.on_success,
        on_error=on_error,
        options=review_options,
        condition=validated.condition,
        routes=validated.routes,
        fork_to=fork_to,
        branches=branches,
        policy=validated.policy,
        merge=validated.merge,
        trigger=validated.trigger.authored_fields() if validated.trigger is not None else None,
        output_mode=validated.output_mode,
        expected_output_count=validated.expected_output_count,
        timeout_seconds=validated.timeout_seconds,
        description=validated.description,
        scope_name=validated.scope_name,
        scope_opener=validated.scope_opener,
        scope_policy=validated.scope_policy,
    )

    row_union_contract_error = _row_union_node_contract_error(
        node,
        output_names=frozenset(output.name for output in state.outputs),
    )
    if row_union_contract_error is not None:
        message, error_code = row_union_contract_error
        return _saved_graph_rejection_result(state, message, error_code=error_code, rejected_component=node_ref)

    committed = _commit_node_candidate(state, node, turn_start=context.turn_start_state)
    if type(committed) is ToolResult:
        return committed
    new_state = cast(CompositionState, committed)
    affected = _node_affected_ids(new_state, node_id)

    echo_note = _echoed_metadata_note(requirement_echo=requirement_echo)
    data: _NodeNotesPayload = {}
    if echo_note is not None:
        data["server_owned_metadata_note"] = echo_note
    if replacement is not None and replacement.superseded_review_ids:
        # The replaced prompt's vague-term reviews, named so the model can tell
        # the user which definitions no longer apply.
        data["superseded_review_ids"] = list(replacement.superseded_review_ids)
    if resent_prompt is not None:
        reconciled_node = next(candidate for candidate in new_state.nodes if candidate.id == node_id)
        if _prompt_and_reviews_unchanged(resent_prompt, reconciled_node):
            data.update(_NodeNotesPayload(prompt_unchanged_node_ids=[node_id], prompt_unchanged_note=PROMPT_UNCHANGED_NOTE))
    return _mutation_result(new_state, affected, data=data or None)


def _commit_node_candidate(
    state: CompositionState,
    node: NodeSpec,
    *,
    turn_start: CompositionState | None,
) -> CompositionState | ToolResult:
    """Commit one built node: the graph-mutation tail every node write shares.

    ``upsert_node`` and its ``routing_only`` form both end here, so the two
    cannot drift: sink-mirror edges follow the scalar routes, the intrinsic
    invariants run, reviews reconcile against ``state``, and the review
    contract is checked. A refusal is returned as a ``ToolResult`` over the
    untouched ``state``.
    """
    proposed_state = state.with_node(node)
    # Scalar routes committed here are the runtime authority; any visual edge
    # that mirrored the node's previous sink routes must follow in the same
    # commit or the graph keeps drawing the old route (elspeth-372e18e365).
    proposed_state = _reconcile_node_sink_mirror_edges(proposed_state, node)
    invariant_error = _post_mutation_invariant_error(proposed_state)
    if invariant_error is not None:
        message, error_code = invariant_error
        return _saved_graph_rejection_result(state, message, error_code=error_code, rejected_component=None)
    try:
        new_state = reconcile_authoritative_reviews(state, proposed_state, turn_start=turn_start)
    except (KeyError, TypeError, ValueError) as exc:
        return _saved_graph_rejection_result(
            state,
            review_reconciliation_failure_message(exc, retry_hint="Re-inspect the pipeline and retry."),
            error_code="review_reconciliation_failed",
            rejected_component=None,
        )
    review_contract_error = composition_review_contract_error(new_state)
    if review_contract_error is not None:
        return _saved_graph_rejection_result(
            state,
            review_contract_error.message,
            error_code=review_contract_error.error_code,
            rejected_component=None,
        )
    return new_state


def _node_affected_ids(state: CompositionState, node_id: str) -> tuple[str, ...]:
    """The node itself plus every node joined to it by a drawn edge, sorted."""
    affected = {node_id}
    for edge in state.edges:
        if edge.from_node == node_id or edge.to_node == node_id:
            affected.add(edge.from_node)
            affected.add(edge.to_node)
    return tuple(sorted(affected))


_ROUTING_ONLY_ARGUMENT_FIELDS: Final[frozenset[str]] = frozenset({"id", "node_type", "input", "on_success", "on_error", "routing_only"})
# Options keys the server owns on a node: review rows, prompt parts and source
# provenance (AUTHORING_METADATA_OPTION_KEYS), and the approval hash that every
# tool write re-derives (None beside a file-held prompt). Everything else in
# ``options`` was authored, and a routing-only write must leave it byte-identical.
_ROUTING_ONLY_SERVER_OWNED_OPTION_KEYS: Final[frozenset[str]] = AUTHORING_METADATA_OPTION_KEYS | {"approved_prompt_artifact_hash"}


class _RoutingUpdate(TypedDict):
    id: str
    input: str
    on_success: str | None
    on_error: str | None


class _ReopenedReview(TypedDict):
    component_id: str
    kind: str
    user_term: str


class _RoutingUpdatePayload(TypedDict):
    routing_update: _RoutingUpdate
    options_preserved: Literal[True]
    reopened_reviews: list[_ReopenedReview]
    reopened_review_count: int


def _routing_update_payload(node: NodeSpec, reopened: Sequence[InterpretationReviewSite]) -> _RoutingUpdatePayload:
    """The routing-only receipt: the node's routes after the call and every review it re-opened."""
    return {
        "routing_update": {"id": node.id, "input": node.input, "on_success": node.on_success, "on_error": node.on_error},
        "options_preserved": True,
        "reopened_reviews": [
            {"component_id": site.component_id, "kind": site.kind.value, "user_term": site.user_term}
            for site in reopened[:REOPENED_REVIEWS_LISTED_MAX]
        ],
        "reopened_review_count": len(reopened),
    }


def _authored_options_identical(before: NodeSpec, after: NodeSpec) -> bool:
    """Exact equality of the two nodes' authored options: same keys in the same order, same JSON bytes per value."""
    before_keys = [key for key in before.options if key not in _ROUTING_ONLY_SERVER_OWNED_OPTION_KEYS]
    after_keys = [key for key in after.options if key not in _ROUTING_ONLY_SERVER_OWNED_OPTION_KEYS]
    if before_keys != after_keys:
        return False
    return all(
        before.options[key] is after.options[key]
        or json.dumps(deep_thaw(before.options[key]), ensure_ascii=False) == json.dumps(deep_thaw(after.options[key]), ensure_ascii=False)
        for key in before_keys
    )


def _execute_routing_only_upsert(
    validated: _UpsertNodeArgumentsModel,
    state: CompositionState,
    *,
    turn_start: CompositionState | None,
) -> ToolResult:
    """Change only ``input`` / ``on_success`` / ``on_error`` of an existing transform.

    The stored node is the base: ``replace`` changes the three routing fields
    and every other field, the options above all, is the stored object. The
    server supplies no route; each one after the call is the model's value or
    the stored one. The graph tail is the one ``upsert_node`` runs
    (:func:`_commit_node_candidate`), so review reconciliation re-opens a review
    whose fact the rewire changed. The receipt counts all reviews newly
    blocking the run and lists up to 32. Plugin admission is not
    re-run: it is a function of the plugin, options, node type, output mode and
    trigger, none of which this call can change; the whole-graph validation in
    the result still reports a rewire the step cannot accept.
    """
    node_id = validated.id
    node_ref = f"node:{node_id}"
    existing = next((node for node in state.nodes if node.id == node_id), None)
    if existing is None:
        return _saved_graph_rejection_result(
            state,
            f"Node '{node_id}' not found. routing_only=true edits an existing transform; "
            "to add a step, call upsert_node without routing_only.",
            error_code="node_not_found",
            rejected_component=node_ref,
        )
    supplied = validated.model_fields_set
    extra = sorted(supplied - _ROUTING_ONLY_ARGUMENT_FIELDS)
    if extra:
        return _saved_graph_rejection_result(
            state,
            f"routing_only=true changes only input, on_success and on_error. Remove {', '.join(extra)} from this call. "
            "To change options use patch_node_options; to replace the whole step, call upsert_node without routing_only.",
            error_code="routing_only_edit_invalid",
            rejected_component=node_ref,
        )
    if validated.node_type != "transform" or existing.node_type != "transform":
        return _saved_graph_rejection_result(
            state,
            f"routing_only=true edits a transform; node '{node_id}' is a {existing.node_type} "
            f"(this call says {validated.node_type}). Rewire it with upsert_node, sending the whole step.",
            error_code="routing_only_edit_invalid",
            rejected_component=node_ref,
        )
    if "on_success" in supplied and validated.on_success is None:
        return _saved_graph_rejection_result(
            state,
            f"on_success: null is not a route. Give a connection or sink name, or leave on_success out to keep '{existing.on_success}'.",
            error_code="routing_only_edit_invalid",
            rejected_component=node_ref,
        )
    failure_route = (
        supplied_failure_route(validated.on_error) if "on_error" in supplied else OmittedFailureRoute(previous=existing.on_error)
    )
    if type(failure_route) is ExplicitNullFailureRoute:
        return _saved_graph_rejection_result(
            state,
            f"on_error: null is not a route. Omit it to keep '{existing.on_error}'. "
            + on_error_guidance(validated.input, state.sources, state.nodes, brief=True),
            error_code="routing_only_edit_invalid",
            rejected_component=node_ref,
        )
    on_success = validated.on_success if "on_success" in supplied else existing.on_success
    try:
        on_error = resolve_failure_route_choice(failure_route, field="on_error").value
    except FailureRouteChoiceError as exc:
        return _saved_graph_rejection_result(state, str(exc), error_code="failure_route_required", rejected_component=node_ref)
    candidate = replace(existing, input=validated.input, on_success=on_success, on_error=on_error)
    if candidate == existing:
        # A repeat of the stored routes changes nothing: the same state object,
        # so the batch records no change and no proposal.
        return _mutation_result(state, _node_affected_ids(state, node_id), data=_routing_update_payload(existing, ()), component_echo=False)
    committed = _commit_node_candidate(state, candidate, turn_start=turn_start)
    if type(committed) is ToolResult:
        return committed
    new_state = cast(CompositionState, committed)
    committed_node = next(node for node in new_state.nodes if node.id == node_id)
    if (
        committed_node.plugin != existing.plugin
        or committed_node.description != existing.description
        or not _authored_options_identical(existing, committed_node)
    ):
        raise AssertionError(
            f"routing_only write on node '{node_id}' changed an authored setting — the commit tail must only reconcile server-owned keys."
        )
    # The routing echo needs the review sites before the dispatcher's graph check.
    try:
        previously_pending = frozenset(pending_execution_interpretation_sites(state))
        reopened = tuple(site for site in pending_execution_interpretation_sites(new_state) if site not in previously_pending)
    except InterpretationReviewCapacityError:
        return _saved_graph_rejection_result(
            state, SOURCE_DEMAND_LIMIT_MESSAGE, error_code="source_data_contract_analysis_limit_exceeded", rejected_component=node_ref
        )
    return _mutation_result(
        new_state,
        _node_affected_ids(new_state, node_id),
        data=_routing_update_payload(committed_node, reopened),
        component_echo=False,
    )


def _splice_connection_name(node_id: str, state: CompositionState) -> str | None:
    reserved = (
        _reserved_connection_names(state)
        | set(state.sources)
        | {node.id for node in state.nodes}
        | {output.name for output in state.outputs}
    )
    for attempt in range(1, _SPLICE_CONNECTION_ATTEMPTS + 1):
        suffix = "" if attempt == 1 else f"_{attempt}"
        stem_length = _SPLICE_CONNECTION_MAX_LENGTH - len("_out") - len(suffix)
        candidate = f"{node_id[:stem_length]}_out{suffix}"
        if candidate not in reserved:
            return candidate
    return None


def _splice_edge_id(direct_edge_id: str, node_id: str) -> str:
    marker = "__splice__"
    node_fragment_length = max(1, _SPLICE_EDGE_ID_MAX_LENGTH - len(marker) - 1)
    suffix = f"{marker}{node_id[:node_fragment_length]}"
    stem_length = max(1, _SPLICE_EDGE_ID_MAX_LENGTH - len(suffix))
    return f"{direct_edge_id[:stem_length]}{suffix}"


def _normalized_splice_node_projection(node: NodeSpec) -> dict[str, Any]:
    return {
        "id": node.id,
        "plugin": node.plugin,
        "on_error": node.on_error,
        "options": deep_thaw(serialize_authoring_review_options(node.options)),
    }


def _sink_route_still_expressed(state: CompositionState, edge: EdgeSpec) -> bool:
    """Return whether another edge in ``state`` expresses the same sink route.

    Edges drawn before their output exists can share a slot once it is added.
    """
    return any(
        candidate.id != edge.id
        and candidate.from_node == edge.from_node
        and candidate.edge_type == edge.edge_type
        and candidate.to_node == edge.to_node
        for candidate in state.edges
    )


def _apply_sink_edge_route(state: CompositionState, edge: EdgeSpec) -> CompositionState:
    """Write the scalar route a sink-targeting edge expresses.

    Callers must have admitted the edge through :func:`edge_lowering_error`
    first. This maps a legal edge onto its scalar slot. Edges whose
    target is not a declared output are advisory and left unmirrored.
    """
    output_names = {output.name for output in state.outputs}
    if edge.to_node not in output_names:
        return state

    if edge.from_node in state.sources:
        source = state.sources[edge.from_node]
        if source.on_success != edge.to_node:
            return state.with_named_source(edge.from_node, replace(source, on_success=edge.to_node))
        return state

    node = next((candidate for candidate in state.nodes if candidate.id == edge.from_node), None)
    if node is None:
        return state
    if edge.edge_type == "on_success":
        if node.on_success != edge.to_node:
            return state.with_node(replace(node, on_success=edge.to_node))
        return state
    if edge.edge_type == "on_error":
        if node.on_error != edge.to_node:
            return state.with_node(replace(node, on_error=edge.to_node))
        return state
    if edge.edge_type in ("route_true", "route_false"):
        route_key = "true" if edge.edge_type == "route_true" else "false"
        routes = dict(node.routes or {})
        if route_key not in routes or routes[route_key] != edge.to_node:
            routes[route_key] = edge.to_node
            return state.with_node(replace(node, routes=routes))
        return state
    # fork
    fork_targets = tuple(dict.fromkeys((*(node.fork_to or ()), edge.to_node)))
    if node.fork_to != fork_targets:
        return state.with_node(replace(node, fork_to=fork_targets))
    return state


def _reconcile_node_sink_mirror_edges(state: CompositionState, node: NodeSpec) -> CompositionState:
    """Converge this node's sink-mirror edges onto its scalar routes.

    upsert_node commits scalar routing directly; any visual edge that mirrored
    the previous scalars would otherwise keep drawing the old route. Each
    sink-targeting edge from the node is retargeted to the scalar's current
    sink or removed when the slot no longer routes to a sink. Missing edges
    are never invented — the graph view infers undrawn routes from the
    scalars, so absence cannot lie the way a stale edge does.
    """
    output_names = {output.name for output in state.outputs}
    routes = node.routes or {}

    def _slot_sink(value: str | None) -> str | None:
        return value if value is not None and value in output_names else None

    slot_sinks: dict[str, str | None] = {
        "on_success": _slot_sink(node.on_success),
        "on_error": _slot_sink(node.on_error),
        "route_true": _slot_sink(routes["true"] if "true" in routes else None),
        "route_false": _slot_sink(routes["false"] if "false" in routes else None),
    }
    fork_sinks = {target for target in (node.fork_to or ()) if target in output_names}

    claimed_slots: set[str] = set()
    new_state = state
    for edge in state.edges:
        if edge.from_node != node.id or edge.to_node not in output_names:
            continue
        if edge.edge_type == "fork":
            if edge.to_node not in fork_sinks:
                without = new_state.without_edge(edge.id)
                if without is not None:
                    new_state = without
            continue
        desired = slot_sinks[edge.edge_type]
        if desired is None or edge.edge_type in claimed_slots:
            without = new_state.without_edge(edge.id)
            if without is not None:
                new_state = without
            continue
        claimed_slots.add(edge.edge_type)
        if edge.to_node != desired:
            new_state = new_state.with_edge(replace(edge, to_node=desired))
    return new_state


def _clear_removed_sink_edge_route(state: CompositionState, edge: EdgeSpec) -> CompositionState:
    """Clear runtime routing that was written for a removed sink edge."""
    output_names = {output.name for output in state.outputs}
    if edge.to_node not in output_names:
        return state

    if edge.from_node in state.sources:
        # A source must publish somewhere. Removing a drawing supplies no replacement route.
        return state

    node = next((candidate for candidate in state.nodes if candidate.id == edge.from_node), None)
    if node is None:
        return state
    if edge.edge_type == "on_success":
        if node.on_success == edge.to_node:
            return state.with_node(replace(node, on_success=None))
        return state
    if edge.edge_type == "on_error":
        if node.node_type != "gate" and node.on_error == edge.to_node:
            return state.with_node(replace(node, on_error=None))
        return state
    if edge.edge_type in ("route_true", "route_false"):
        route_key = "true" if edge.edge_type == "route_true" else "false"
        routes = dict(node.routes or {})
        if routes.get(route_key) != edge.to_node:
            return state
        del routes[route_key]
        return state.with_node(replace(node, routes=routes or None))
    if edge.edge_type == "fork":
        fork_to = tuple(target for target in (node.fork_to or ()) if target != edge.to_node)
        if fork_to == (node.fork_to or ()):
            return state
        return state.with_node(replace(node, fork_to=fork_to or None))
    return state


def _splice_predecessor(
    state: CompositionState,
    predecessor_id: str,
) -> SourceSpec | NodeSpec | None:
    if predecessor_id in state.sources:
        return state.sources[predecessor_id]
    return next((node for node in state.nodes if node.id == predecessor_id), None)


def _splice_topology_error(
    state: CompositionState,
    *,
    predecessor_id: str,
    successor: NodeSpec,
    inserted: NodeSpec | None = None,
) -> str | None:
    predecessor = _splice_predecessor(state, predecessor_id)
    if predecessor is None:
        return f"Splice predecessor '{predecessor_id}' not found."
    if type(predecessor) is NodeSpec and predecessor.node_type != "transform":
        return "splice_transform supports only source or transform predecessors on a direct linear path."
    if successor.node_type != "transform":
        return "splice_transform requires a transform successor on a direct linear path."
    for node in (predecessor, successor):
        if type(node) is NodeSpec and (
            node.condition is not None
            or node.routes is not None
            or node.fork_to is not None
            or node.branches is not None
            or node.node_type in {"gate", "coalesce", "queue"}
        ):
            return "splice_transform does not support gates, forks, queues, coalesces, or branched paths."
        if type(node) is NodeSpec and node.on_error not in (None, "discard"):
            return (
                "With routed error branches, add the new step with upsert_node. "
                "Rewire the next input via upsert_node with routing_only=true. "
                "Split any drawn edge with two upsert_edge calls, reusing its ID."
            )

    if inserted is None:
        predecessor_output = predecessor.on_success
        if type(predecessor_output) is not str or not predecessor_output or predecessor_output == "discard":
            return "Splice predecessor has no direct on_success connection."
        if predecessor_output != successor.input:
            return "Splice predecessor and successor do not share one direct on_success connection."
        if state.edges:
            matching = [
                edge
                for edge in state.edges
                if edge.from_node == predecessor_id and edge.to_node == successor.id and edge.edge_type == "on_success"
            ]
            if len(matching) != 1:
                return "Splice path must have exactly one direct visual on_success edge."
            if any(edge.from_node == predecessor_id and edge is not matching[0] for edge in state.edges):
                return "Splice predecessor has an ambiguous or branched visual path."
            if any(edge.to_node == successor.id and edge is not matching[0] for edge in state.edges):
                return "Splice successor has an ambiguous or branched visual path."
        other_consumers = [node.id for node in state.nodes if node.id != successor.id and node.input == predecessor_output]
        if other_consumers or predecessor_output in {output.name for output in state.outputs}:
            return "Splice connection has multiple consumers or terminates at a sink."
        return None

    if (
        inserted.node_type != "transform"
        or inserted.condition is not None
        or inserted.routes is not None
        or inserted.fork_to is not None
        or inserted.branches is not None
        or inserted.policy is not None
        or inserted.merge is not None
        or inserted.trigger is not None
        or inserted.output_mode is not None
        or inserted.expected_output_count is not None
    ):
        return "Existing splice node is not a canonical transform."
    if predecessor.on_success != inserted.input or inserted.on_success != successor.input:
        return "Existing splice topology does not match the server-derived direct path."
    predecessor_consumers = [node.id for node in state.nodes if node.id != inserted.id and node.input == predecessor.on_success]
    inserted_consumers = [node.id for node in state.nodes if node.id != successor.id and node.input == inserted.on_success]
    output_names = {output.name for output in state.outputs}
    if predecessor_consumers or inserted_consumers or predecessor.on_success in output_names or inserted.on_success in output_names:
        return "Existing splice topology contains multiple consumers or terminates at a sink."
    try:
        inserted_index = next(index for index, node in enumerate(state.nodes) if node is inserted)
        successor_index = next(index for index, node in enumerate(state.nodes) if node is successor)
    except StopIteration:
        return "Existing splice topology is incomplete."
    if inserted_index + 1 != successor_index:
        return "Existing splice node is not immediately before its successor."
    if not state.edges:
        return None
    predecessor_edges = [
        (index, edge)
        for index, edge in enumerate(state.edges)
        if edge.from_node == predecessor_id and edge.to_node == inserted.id and edge.edge_type == "on_success"
    ]
    successor_edges = [
        (index, edge)
        for index, edge in enumerate(state.edges)
        if edge.from_node == inserted.id and edge.to_node == successor.id and edge.edge_type == "on_success"
    ]
    if len(predecessor_edges) != 1 or len(successor_edges) != 1:
        return "Existing splice topology does not have exactly two direct visual edges."
    predecessor_edge_index, predecessor_edge = predecessor_edges[0]
    successor_edge_index, successor_edge = successor_edges[0]
    if successor_edge_index != predecessor_edge_index + 1:
        return "Existing splice edges are not in canonical adjacent order."
    if successor_edge.id != _splice_edge_id(predecessor_edge.id, inserted.id):
        return "Existing splice edge identity differs from the server-derived identity."
    allowed_edge_ids = {predecessor_edge.id, successor_edge.id}
    if any(
        edge.id not in allowed_edge_ids and (edge.from_node in {predecessor_id, inserted.id} or edge.to_node in {inserted.id, successor.id})
        for edge in state.edges
    ):
        return "Existing splice topology contains a conflicting visual path."
    return None


def _execute_splice_transform(
    validated: SpliceTransformArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Atomically insert one transform on an existing direct linear path."""
    predecessor_id = validated.predecessor_id
    successor_id = validated.successor_id
    node_args = validated.node
    node_ref = f"node:{node_args.id}"
    if predecessor_id == successor_id or node_args.id in {predecessor_id, successor_id}:
        return _saved_graph_rejection_result(
            state,
            "Splice predecessor, successor, and inserted node IDs must be distinct.",
            error_code="splice_ids_not_distinct",
            rejected_component=None,
        )
    if len({node.id for node in state.nodes}) != len(state.nodes):
        return _saved_graph_rejection_result(
            state, "splice_transform refuses a state with duplicate node IDs.", error_code="duplicate_node_id", rejected_component=None
        )
    if len({edge.id for edge in state.edges}) != len(state.edges):
        return _saved_graph_rejection_result(
            state, "splice_transform refuses a state with duplicate edge IDs.", error_code="duplicate_edge_id", rejected_component=None
        )
    successor = next((node for node in state.nodes if node.id == successor_id), None)
    if successor is None:
        return _saved_graph_rejection_result(
            state,
            f"Splice successor '{successor_id}' not found or is not a transform.",
            error_code="node_not_found",
            rejected_component=f"node:{successor_id}",
        )

    existing = next((node for node in state.nodes if node.id == node_args.id), None)
    if existing is not None:
        topology_error = _splice_topology_error(
            state,
            predecessor_id=predecessor_id,
            successor=successor,
            inserted=existing,
        )
        if topology_error is not None:
            return _saved_graph_rejection_result(state, topology_error, error_code="splice_topology_unsupported", rejected_component=None)
        prepared_replay = _prepare_transform_candidate(
            state=state,
            context=context,
            tool_name="splice_transform",
            node_id=node_args.id,
            node_type="transform",
            plugin=node_args.plugin,
            input_name=existing.input,
            on_success=existing.on_success,
            failure_route=(
                supplied_failure_route(node_args.on_error)
                if "on_error" in node_args.model_fields_set
                else OmittedFailureRoute(previous=existing.on_error)
            ),
            options=node_args.options,
            existing_options=existing.options,
            description=node_args.description,
        )
        if type(prepared_replay) is ToolResult:
            return prepared_replay
        replay_node = cast(NodeSpec, prepared_replay)
        try:
            identical = same_value(_normalized_splice_node_projection(replay_node), _normalized_splice_node_projection(existing))
        except (KeyError, TypeError, ValueError):
            return _saved_graph_rejection_result(
                state,
                f"Node '{node_args.id}' already exists with a divergent splice definition.",
                error_code="splice_replay_conflict",
                rejected_component=node_ref,
            )
        if not identical:
            return _saved_graph_rejection_result(
                state,
                f"Node '{node_args.id}' already exists with a divergent splice definition.",
                error_code="splice_replay_conflict",
                rejected_component=node_ref,
            )
        canonical_error = _composition_canonical_interpretation_requirement_error(
            state,
            tool_name="splice_transform",
        )
        if canonical_error is not None:
            return _saved_graph_rejection_result(
                state,
                canonical_error,
                error_code="interpretation_requirements_invalid",
                rejected_component=None,
            )
        # The same insertion may carry an edit to the Spec text alone.
        updated = state
        if "description" in node_args.model_fields_set and replay_node.description != existing.description:
            if "on_error" not in node_args.model_fields_set:
                message = f"To change the description, repeat the splice with on_error set to {json.dumps(existing.on_error)}."
                return _saved_graph_rejection_result(state, message, error_code="splice_replay_conflict", rejected_component=node_ref)
            updated = state.with_node(replace(existing, description=replay_node.description))
        if refusal := _splice_refusal(state, updated, context, validated):
            return refusal
        already_applied = updated is state
        return _mutation_result(
            updated,
            (predecessor_id, node_args.id, successor_id),
            data={
                "already_applied": already_applied,
                "predecessor_id": predecessor_id,
                "successor_id": successor_id,
                "inserted_node_id": node_args.id,
                "derived_connection": existing.on_success,
            },
        )

    if node_args.id in state.sources or node_args.id in {output.name for output in state.outputs}:
        return _saved_graph_rejection_result(
            state,
            f"Inserted node ID '{node_args.id}' collides with an existing source or sink.",
            error_code="node_id_collides_with_source_or_sink",
            rejected_component=node_ref,
        )
    topology_error = _splice_topology_error(state, predecessor_id=predecessor_id, successor=successor)
    if topology_error is not None:
        return _saved_graph_rejection_result(state, topology_error, error_code="splice_topology_unsupported", rejected_component=None)
    predecessor = _splice_predecessor(state, predecessor_id)
    assert predecessor is not None
    predecessor_output = predecessor.on_success
    assert type(predecessor_output) is str
    connection_name = _splice_connection_name(node_args.id, state)
    if connection_name is None:
        return _saved_graph_rejection_result(
            state,
            "No bounded collision-free splice connection name is available.",
            error_code="splice_derivation_conflict",
            rejected_component=node_ref,
        )
    edges = state.edges
    edge_data: dict[str, str] = {}
    if state.edges:
        direct_edge_index, direct_edge = next(
            (index, edge)
            for index, edge in enumerate(state.edges)
            if edge.from_node == predecessor_id and edge.to_node == successor_id and edge.edge_type == "on_success"
        )
        new_edge_id = _splice_edge_id(direct_edge.id, node_args.id)
        if new_edge_id in {edge.id for edge in state.edges}:
            return _saved_graph_rejection_result(
                state,
                f"Derived splice edge ID '{new_edge_id}' collides with an existing edge.",
                error_code="splice_derivation_conflict",
                rejected_component=node_ref,
            )
        predecessor_edge = replace(direct_edge, to_node=node_args.id)
        successor_edge = EdgeSpec(
            id=new_edge_id,
            from_node=node_args.id,
            to_node=successor.id,
            edge_type="on_success",
            label=None,
        )
        edges = (*state.edges[:direct_edge_index], predecessor_edge, successor_edge, *state.edges[direct_edge_index + 1 :])
        edge_data = {"replaced_edge_id": direct_edge.id, "new_edge_id": new_edge_id}
    prepared = _prepare_transform_candidate(
        state=state,
        context=context,
        tool_name="splice_transform",
        node_id=node_args.id,
        node_type="transform",
        plugin=node_args.plugin,
        input_name=predecessor_output,
        on_success=connection_name,
        failure_route=supplied_failure_route(node_args.on_error) if "on_error" in node_args.model_fields_set else OmittedFailureRoute(),
        options=node_args.options,
        description=node_args.description,
    )
    if type(prepared) is ToolResult:
        return prepared
    prepared_node = cast(NodeSpec, prepared)

    successor_rewired = replace(successor, input=connection_name)
    successor_index = next(index for index, node in enumerate(state.nodes) if node is successor)
    nodes = (*state.nodes[:successor_index], prepared_node, successor_rewired, *state.nodes[successor_index + 1 :])
    proposed = CompositionState(
        sources=state.sources,
        nodes=nodes,
        edges=edges,
        outputs=state.outputs,
        metadata=state.metadata,
        version=state.version,
    )
    canonical_error = _composition_canonical_interpretation_requirement_error(
        proposed,
        tool_name="splice_transform",
    )
    if canonical_error is not None:
        return _saved_graph_rejection_result(
            state,
            canonical_error,
            error_code="interpretation_requirements_invalid",
            rejected_component=None,
        )
    try:
        reconciled = reconcile_authoritative_reviews(state, proposed, turn_start=context.turn_start_state)
    except (KeyError, TypeError, ValueError) as exc:
        return _saved_graph_rejection_result(
            state,
            review_reconciliation_failure_message(exc, retry_hint="Re-inspect the pipeline and retry."),
            error_code="review_reconciliation_failed",
            rejected_component=None,
        )
    canonical_error = _composition_canonical_interpretation_requirement_error(
        reconciled,
        tool_name="splice_transform",
    )
    if canonical_error is not None:
        return _saved_graph_rejection_result(
            state,
            canonical_error,
            error_code="interpretation_requirements_invalid",
            rejected_component=None,
        )
    if refusal := _splice_refusal(state, reconciled, context, validated):
        return refusal
    new_state = replace(reconciled, version=state.version + 1)
    return _mutation_result(
        new_state,
        (predecessor_id, prepared_node.id, successor.id),
        data={
            "already_applied": False,
            "predecessor_id": predecessor_id,
            "successor_id": successor.id,
            "inserted_node_id": prepared_node.id,
            "derived_connection": connection_name,
            **edge_data,
        },
    )


def _splice_refusal(
    state: CompositionState, reconciled: CompositionState, context: ToolContext, validated: SpliceTransformArgumentsModel
) -> ToolResult | None:
    review_contract_error = composition_review_contract_error(reconciled)
    if review_contract_error is not None:
        return _saved_graph_rejection_result(
            state,
            review_contract_error.message,
            error_code=review_contract_error.error_code,
            rejected_component=None,
        )
    profile_validation = context.catalog.validate_composition_state(reconciled)
    if not profile_validation.validation.is_valid:
        return _splice_validation_rejection(
            state,
            candidate_errors=profile_validation.validation.errors,
            prior_errors=context.catalog.validate_composition_state(state).validation.errors,
            predecessor_id=validated.predecessor_id,
            inserted_node_id=validated.node.id,
        )
    return None


_SPLICE_VALIDATION_FAILED_MESSAGE: Final[str] = "Spliced pipeline failed context-aware validation."

# Codes whose typed contract detail (producer, consumer, missing and extra
# fields) identifies the defect completely, so a splice may compare them
# without their message. A code outside this set, including one added later,
# is compared by its message: a miss then reports a standing error as added,
# never hides an added one. field_name_header_spelling stays out: its detail
# carries only the authored spellings, not the arriving field the repair names.
_SPLICE_COMPLETE_CONTRACT_DETAIL_CODES: Final[frozenset[str]] = frozenset(
    {
        "schema_contract_violation",
        "sink_contract_violation",
        "locked_input_extras",
        "sink_locked_extras",
        "transform_contract_violation",
        "transform_declared_output_not_guaranteed",
    }
)


def _rejection_subject_ref(component: str) -> str | None:
    """The ``rejected_component`` ref for a validation component, when it has one.

    The ref grammar covers only ``source`` / ``source:<name>`` /
    ``node:<id>`` / ``output:<name>``. A pipeline-wide entry has no single
    subject and stays unattributed.
    """
    if component == "source" or component.startswith(("source:", "node:", "output:")):
        return component
    return None


type _SpliceErrorIdentity = (
    tuple[Literal["contract"], str, str, str, tuple[str, ...], tuple[str, ...]] | tuple[Literal["entry"], str, str | None, str]
)


def _splice_error_identity(
    entry: ValidationEntry,
    *,
    predecessor_producer_id: str,
    inserted_node_id: str | None,
) -> _SpliceErrorIdentity:
    """The identity a splice compares an error by, before and after the insertion.

    A splice turns the edge ``predecessor -> successor`` into
    ``predecessor -> inserted -> successor``. An error the successor already
    had against the predecessor comes back naming the inserted node as its
    producer, with a reworded message and possibly another component. An
    entry whose code is in ``_SPLICE_COMPLETE_CONTRACT_DETAIL_CODES`` and whose
    typed contract detail names fields is therefore identified by its code, its
    producer (the inserted node counted as the predecessor it stands in for,
    in the producer id space), its consumer and those fields; component and
    message are ignored. Errors from any other producer stay distinct, so an
    error the insertion causes on another edge into the same consumer is
    still new.

    Every other entry, including a contract detail that names no fields or
    whose code is outside that set, is identified by its component, code and
    message.

    ``inserted_node_id`` is ``None`` before the insertion: the pre-splice
    state has no inserted node to map.
    """
    contract = entry.contract
    if (
        contract is not None
        and entry.error_code is not None
        and entry.error_code in _SPLICE_COMPLETE_CONTRACT_DETAIL_CODES
        and (contract.missing_fields or contract.extra_fields)
    ):
        producer = predecessor_producer_id if contract.producer == inserted_node_id else contract.producer
        return (
            "contract",
            entry.error_code,
            producer,
            contract.consumer,
            contract.missing_fields,
            contract.extra_fields,
        )
    return ("entry", entry.component, entry.error_code, entry.message)


def _splice_validation_rejection(
    state: CompositionState,
    *,
    candidate_errors: Sequence[ValidationEntry],
    prior_errors: Sequence[ValidationEntry],
    predecessor_id: str,
    inserted_node_id: str,
) -> ToolResult:
    """Reject a splice whose candidate fails context-aware validation, naming why.

    The leading ``splice_validation_failed`` entry is unchanged. After it come
    the candidate's errors that the pre-splice state did not already have,
    each re-filed as a ``rejected_mutation`` entry with its subject in
    ``rejected_component``. Two consumers keep only ``rejected_mutation``
    entries from a rejection: the dispatch-time
    ``normalize_tool_result_validation``, which rebuilds every other entry
    from the unchanged ``updated_state``, and the planner's
    ``_rejection_entries``. An ordinary candidate entry would reach neither
    surface. Before this, only the generic sentence survived, so no surface
    could see what the splice broke.

    ``plugin_identity`` is cleared: the entry was not produced from a name
    this handler resolved through the policy view, and absence is the safe
    value.

    Whether an error was already there is decided by :func:`_splice_error_identity`.
    """
    # Contract details name a source by its producer id (``source:<name>``),
    # while a splice names it by its key in ``state.sources``.
    predecessor_producer_id = source_producer_id(predecessor_id) if predecessor_id in state.sources else predecessor_id
    prior_keys = {
        _splice_error_identity(entry, predecessor_producer_id=predecessor_producer_id, inserted_node_id=None) for entry in prior_errors
    }
    forwarded = tuple(
        replace(
            entry,
            component="rejected_mutation",
            plugin_identity=None,
            rejected_component=_rejection_subject_ref(entry.component),
        )
        for entry in candidate_errors
        if _splice_error_identity(entry, predecessor_producer_id=predecessor_producer_id, inserted_node_id=inserted_node_id)
        not in prior_keys
    )
    rejection = _saved_graph_rejection_result(
        state, _SPLICE_VALIDATION_FAILED_MESSAGE, error_code="splice_validation_failed", rejected_component=None
    )
    leading, *standing = rejection.validation.errors
    return replace(
        rejection,
        validation=replace(rejection.validation, errors=(leading, *forwarded, *standing)),
    )


def _source_route_hint(source_name: str, output_name: str) -> ComposerHint:
    return ComposerHint(f"Source {source_name!r} still sends rows to {output_name!r}. Only its on_success setting changes that.")


def _execute_upsert_edge(
    validated: _UpsertEdgeArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Add or update an edge.

    When the edge targets an output (sink), synchronises the source
    node's connection field so that generate_yaml() produces a
    working pipeline.  Edges to non-output nodes are visual only.
    """
    from_node = validated.from_node
    to_node = validated.to_node
    edge_type = validated.edge_type

    edge = EdgeSpec(
        id=validated.id,
        from_node=from_node,
        to_node=to_node,
        edge_type=edge_type,
        label=validated.label,
    )

    # Admission: the shared lowering matrix decides whether this
    # (component kind, edge type, target kind) combination has any runtime
    # meaning — the same predicate Stage 1 applies to bulk entry paths.
    from_kind = composer_component_kind(from_node, state.sources, state.nodes, state.outputs)
    if from_kind in (None, "output") or (from_kind == "source" and from_node not in state.sources):
        producers = sorted([*state.sources, *(node.id for node in state.nodes)])
        message = (
            f"{from_node!r} is an output and cannot produce rows. Choose a source or node from these producers: {producers!r}."
            if from_kind == "output"
            else f"Unknown producer {from_node!r}. Existing producers: {producers!r}. Create the source or node before adding this edge."
        )
        return _saved_graph_rejection_result(
            state,
            message,
            error_code="edge_unknown_node",
            rejected_component=None,
        )
    to_kind = composer_component_kind(to_node, state.sources, state.nodes, state.outputs)
    lowering_error = edge_lowering_error(edge, from_kind=from_kind, to_kind=to_kind)
    if lowering_error is not None:
        return _saved_graph_rejection_result(state, lowering_error, error_code="edge_not_lowerable", rejected_component=None)

    # Slot uniqueness: one sink-routing slot, one edge. A second edge id
    # claiming the same slot would make removal ambiguous and let the graph
    # draw a route the scalar cannot carry.
    if to_kind == "output":
        output_names = {output.name for output in state.outputs}
        for existing in state.edges:
            if existing.id == edge.id or existing.from_node != from_node or existing.to_node not in output_names:
                continue
            if edge_type == "fork":
                conflict = existing.edge_type == "fork" and existing.to_node == to_node
            else:
                conflict = existing.edge_type == edge_type
            if conflict:
                return _saved_graph_rejection_result(
                    state,
                    f"Edge '{existing.id}' already expresses the '{edge_type}' sink route of '{from_node}'. "
                    f"Update or remove edge '{existing.id}' instead of adding '{edge.id}'.",
                    error_code="edge_route_conflict",
                    rejected_component=None,
                )

    # Atomic commit: the visual edge and its scalar mirror derive from one
    # model. Replacing an edge id first releases the route the old edge
    # expressed (unless another edge still draws it), then writes the
    # route the new edge expresses. A source retains its required route until explicitly redirected.
    old_edge = next((candidate for candidate in state.edges if candidate.id == edge.id), None)
    new_state = state.with_edge(edge)
    if (
        old_edge is not None
        and (old_edge.from_node, old_edge.edge_type, old_edge.to_node)
        != (
            edge.from_node,
            edge.edge_type,
            edge.to_node,
        )
        and not _sink_route_still_expressed(new_state, old_edge)
    ):
        new_state = _clear_removed_sink_edge_route(new_state, old_edge)
    new_state = _apply_sink_edge_route(new_state, edge)

    invariant_error = _post_mutation_invariant_error(new_state)
    if invariant_error is not None:
        message, error_code = invariant_error
        return _saved_graph_rejection_result(state, message, error_code=error_code, rejected_component=None)
    reconciled = _reconcile_graph_mutation_reviews(state, new_state, turn_start=context.turn_start_state)
    if type(reconciled) is ToolResult:
        return reconciled
    result = _mutation_result(cast(CompositionState, reconciled), (from_node, to_node), edge_origins=(from_node,))
    if old_edge and from_node == old_edge.from_node and from_node in state.sources and to_kind not in (None, "output"):
        route = new_state.sources[from_node].on_success
        if old_edge.to_node == route and any(output.name == route for output in state.outputs):
            hint = _source_route_hint(from_node, route)
            return replace(result, post_call_hints=(*result.post_call_hints, hint), approval_notes=(hint.text,))
    return result


def _reconcile_graph_mutation_reviews(
    state: CompositionState,
    proposed: CompositionState,
    *,
    turn_start: CompositionState | None,
) -> CompositionState | ToolResult:
    """Reconcile resolved reviews after a graph-only mutation.

    ``upsert_edge``, ``remove_node`` and ``remove_edge`` change graph facts
    that resolved review hashes bind: a gate's routes, and every predecessor
    on an LLM's upstream path. Skipping reconciliation left such a review
    ``resolved`` against a drifted anchor. No pending site was enumerated,
    and Execute raised a bare drift ``ValueError`` instead of reopening the
    review. The failure mapping is the one ``splice_transform`` and
    ``upsert_node`` use.
    """
    try:
        return reconcile_authoritative_reviews(state, proposed, turn_start=turn_start)
    except (KeyError, TypeError, ValueError) as exc:
        return _saved_graph_rejection_result(
            state,
            review_reconciliation_failure_message(exc, retry_hint="Re-inspect the pipeline and retry."),
            error_code="review_reconciliation_failed",
            rejected_component=None,
        )


def _execute_remove_node(
    validated: _RemoveByIdArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Remove a node and its edges."""
    node_id = validated.id

    # Collect affected nodes before removal (edges that reference this node)
    affected = {node_id}
    for edge in state.edges:
        if edge.from_node == node_id or edge.to_node == node_id:
            affected.add(edge.from_node)
            affected.add(edge.to_node)

    new_state = state.without_node(node_id)
    if new_state is None:
        return _saved_graph_rejection_result(
            state, f"Node '{node_id}' not found.", error_code="node_not_found", rejected_component=f"node:{node_id}"
        )

    reconciled = _reconcile_graph_mutation_reviews(state, new_state, turn_start=context.turn_start_state)
    if type(reconciled) is ToolResult:
        return reconciled
    return _mutation_result(cast(CompositionState, reconciled), tuple(sorted(affected)))


def _execute_remove_edge(
    validated: _RemoveByIdArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Remove an edge."""
    edge_id = validated.id

    # Find the edge to get affected nodes
    edge = next((e for e in state.edges if e.id == edge_id), None)
    if edge is None:
        return _saved_graph_rejection_result(state, f"Edge '{edge_id}' not found.", error_code="edge_not_found", rejected_component=None)

    affected = (edge.from_node, edge.to_node)
    new_state = state.without_edge(edge_id)
    if new_state is None:
        return _saved_graph_rejection_result(state, f"Edge '{edge_id}' not found.", error_code="edge_not_found", rejected_component=None)
    if not _sink_route_still_expressed(new_state, edge):
        new_state = _clear_removed_sink_edge_route(new_state, edge)

    reconciled = _reconcile_graph_mutation_reviews(state, new_state, turn_start=context.turn_start_state)
    if type(reconciled) is ToolResult:
        return reconciled
    return _mutation_result(cast(CompositionState, reconciled), affected, edge_origins=(edge.from_node,))


def _execute_set_metadata(
    validated: _SetMetadataArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Update pipeline metadata; the receipt names the fields whose value changed.

    An omitted field is unchanged and an empty string clears the description.
    Every admitted call writes a version, as before: an edit that
    changes nothing is still an edit, and the turn's required-control staging
    depends on it. A patch that changes nothing says so in the receipt
    instead of reading as a fresh change.
    """
    del context  # unused; signature uniformity with the other handlers.
    # The model refuses a supplied null, so None means that the field was omitted.
    patch: PipelineMetadataPatch = {}
    changed_fields: list[str] = []
    if validated.patch.name is not None:
        patch["name"] = validated.patch.name
        if validated.patch.name != state.metadata.name:
            changed_fields.append("name")
    if validated.patch.description is not None:
        patch["description"] = validated.patch.description
        if validated.patch.description != state.metadata.description:
            changed_fields.append("description")
    new_state = state.with_metadata(patch)
    if not changed_fields:
        return _mutation_result(new_state, (), data={"changed_fields": [], "message": METADATA_UNCHANGED_MESSAGE})
    return _mutation_result(new_state, (), data={"changed_fields": changed_fields})


def _node_routing_option_patch_error(patch: Mapping[str, Any], *, node: NodeSpec, state: CompositionState) -> str | None:
    """Return guidance when plugin-option patches contain node routing fields."""
    if not (_NODE_ROUTING_OPTION_PATCH_KEYS & patch.keys()):
        return None
    for key in ("on_error", "on_success", "input", "routes", "fork_to"):
        if key not in patch:
            continue
        # A transform's three routing fields have a routing-only form that
        # keeps its options; every other kind re-sends the whole node.
        node_route = (
            "upsert_node with routing_only=true (the transform's options stay as stored)"
            if node.node_type == "transform"
            else f"upsert_node with {key} as a sibling of options"
        )
        if key == "on_error":
            if node.node_type == "gate":
                return "In upsert_node, set the gate's on_error beside options. " + on_error_guidance(
                    node.input, state.sources, state.nodes
                )
            return (
                "on_error is a node-level routing field, not a plugin option. "
                "Use upsert_edge with edge_type='on_error' when routing failures to an existing sink, "
                f"or use {node_route} for other routing edits."
            )
        if key == "on_success":
            return (
                "on_success is a node-level routing field, not a plugin option. "
                "Use upsert_edge with edge_type='on_success' when routing success rows to an existing sink, "
                f"or use {node_route} for other routing edits."
            )
        if key == "input":
            return f"input is a node-level connection field, not a plugin option. Use {node_route} to change the connection this node consumes."
        if key in {"routes", "fork_to"}:
            return (
                f"{key} is a gate-level routing field, not a plugin option. "
                "Use upsert_edge with edge_type='route_true', edge_type='route_false', or edge_type='fork' "
                f"for boolean or fork sink edges. Set {key} on the gate with upsert_node. Pair a 'fork' destination with fork_to."
            )
    return None


def _query_names(queries: object) -> tuple[str, ...] | None:
    """The query names a ``queries`` option carries, in either authoring form.

    A mapping is keyed by query name; a list holds entries with a ``name``. A
    list entry without a string ``name`` names no query. ``None`` when the
    value is neither form: its shape is the plugin schema's to refuse.
    """
    if isinstance(queries, Mapping):
        return tuple(name for name in queries if isinstance(name, str))
    if isinstance(queries, (list, tuple)):
        return tuple(
            entry["name"] for entry in queries if isinstance(entry, Mapping) and "name" in entry and isinstance(entry["name"], str)
        )
    return None


def _queries_omitted_by_patch(stored_queries: object, patched_queries: object) -> tuple[str, ...]:
    """Stored query names that a patch's ``queries`` value would remove without naming.

    The merge is shallow: a ``queries`` value in the patch replaces the stored
    one whole, so a patch naming one query silently dropped the rest. The caller
    passes the two ``queries`` values only when both the patch and the node have
    the key. ``queries: null`` is not this case: it deletes the option by name,
    and ``None`` is neither authoring form.
    """
    stored = _query_names(stored_queries)
    patched = _query_names(patched_queries)
    if stored is None or patched is None:
        return ()
    return tuple(name for name in stored if name not in patched)


def _queries_patch_omission_refusal(node_id: str, omitted: tuple[str, ...]) -> str:
    """The repairable refusal for a ``queries`` patch that leaves stored queries out. Names are written whole."""
    names = ", ".join(repr(name) for name in omitted)
    which = "that query" if len(omitted) == 1 else "those queries"
    return (
        f"Not applied: this patch's queries value leaves out {names}, which node {node_id!r} has, and a patch replaces "
        f"queries whole, so {which} would have been removed (queries_patch_omits_existing). Nothing was changed. "
        "To change one query, send queries with EVERY query the node has, each complete, changing only the one you mean. "
        "To remove a query, send the whole node with upsert_node."
    )


def _execute_patch_node_options(
    validated: PatchNodeOptionsArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Apply a merge-patch to a node's plugin options.

    Routing-key guard: :func:`_node_routing_option_patch_error` rejects
    routing-field keys in ``patch`` (on_error, on_success, input, routes,
    fork_to). This value-domain check runs after argument admission.
    """
    node_id = validated.node_id
    return _apply_guarded_node_option_patch(node_id, validated.patch, state, context)


def _apply_guarded_node_option_patch(
    node_id: str,
    option_patch: Mapping[str, Any],
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """One guarded candidate builder for whole-option and exact-text edits."""
    node_ref = f"node:{node_id}"
    patch = option_patch
    current = next((n for n in state.nodes if n.id == node_id), None)
    if current is None:
        return _saved_graph_rejection_result(
            state, f"Node '{node_id}' not found.", error_code="node_not_found", rejected_component=node_ref
        )
    routing_patch_error = _node_routing_option_patch_error(patch, node=current, state=state)
    if routing_patch_error is not None:
        return _saved_graph_rejection_result(
            state, routing_patch_error, error_code="node_routing_patch_invalid", rejected_component=node_ref
        )
    # Echo tolerance (elspeth-c67fbbbd83): requirement rows echoed verbatim
    # from the stored node reduce to author shells; the reconciliation pass
    # below restores the server rows. Non-matching values still reject.
    from elspeth.web.composer.tools._common import _server_staged_requirement_boundary

    patch, review_refusal = _server_staged_requirement_boundary(patch, stored_options=current.options, node_id=node_id)
    if review_refusal is not None:
        return _saved_graph_rejection_result(state, review_refusal, error_code="server_owned_review_protected", rejected_component=node_ref)
    patch, requirement_echo = _normalize_echoed_interpretation_requirements(
        patch,
        stored_options=current.options,
    )
    runtime_owned_error = _runtime_owned_llm_option_error(
        current.plugin,
        patch,
        tool_name="patch_node_options",
        component_id=node_id,
    )
    if runtime_owned_error is not None:
        error_code = "interpretation_requirements_invalid" if INTERPRETATION_REQUIREMENTS_KEY in patch else "plugin_options_invalid"
        return _saved_graph_rejection_result(
            state, f"Node '{node_id}': {runtime_owned_error}", error_code=error_code, rejected_component=node_ref
        )
    # prompt_template as text with prompt_template_parts: null REPLACES the
    # stored prompt (see _whole_prompt_text_replacement): the patch then merges
    # into the stored options without the old prompt's parts and term reviews.
    # Every refusal below still returns the untouched ``state``, and reviews
    # reconcile against it.
    # The stored prompt's own text replaces nothing, whatever the parts key says.
    kept_patch = _written_options_keeping_an_unchanged_prompt(current.options, patch, merge_patch=True) if current.plugin == "llm" else None
    if kept_patch is not None:
        patch = kept_patch
    replacement = _whole_prompt_text_replacement(current.options, patch) if current.plugin == "llm" else None
    if replacement is not None:
        # A stored row that is already non-canonical is refused first, so the
        # replacement can never launder a malformed row away.
        stored_error = _composition_canonical_interpretation_requirement_error(state, tool_name="patch_node_options")
        if stored_error is not None:
            return _saved_graph_rejection_result(
                state, stored_error, error_code="interpretation_requirements_invalid", rejected_component=node_ref
            )
    patch = _canonicalize_authored_interpretation_requirements(
        patch,
        component_id=node_id,
        existing_options=current.options,
    )
    base_options = replacement.base_options if replacement is not None else current.options
    structured_error = _structured_prompt_template_refusal(node_id, base_options, patch) if current.plugin == "llm" else None
    if structured_error is not None:
        return _saved_graph_rejection_result(
            state,
            structured_error,
            error_code="prompt_template_parts_required",
            rejected_component=node_ref,
        )
    omitted_queries = (
        _queries_omitted_by_patch(current.options["queries"], patch["queries"])
        if "queries" in patch and "queries" in current.options
        else ()
    )
    if omitted_queries:
        return _saved_graph_rejection_result(
            state,
            _queries_patch_omission_refusal(node_id, omitted_queries),
            error_code="queries_patch_omits_existing",
            rejected_component=node_ref,
        )
    if replacement is not None:
        patch, conflict = _written_options_for_prompt_replacement(patch, current.options)
        if conflict is not None:
            return _saved_graph_rejection_result(
                state, f"Node '{node_id}': {conflict}", error_code="vague_term_unwired", rejected_component=node_ref
            )
    new_options: Mapping[str, Any] = _apply_merge_patch(base_options, dict(patch))
    header_error = scrape_header_refusal(node_id, current.plugin, new_options)
    if header_error is not None:
        return _saved_graph_rejection_result(state, header_error, error_code="plugin_options_invalid", rejected_component=node_ref)
    new_options = _options_with_default_llm_reviews(
        node_id=node_id,
        plugin=current.plugin,
        options=new_options,
        existing_options=current.options,
    )
    canonical_error = _canonical_interpretation_requirement_error(
        new_options,
        tool_name="patch_node_options",
    )
    if canonical_error is not None:
        return _saved_graph_rejection_result(
            state,
            f"Node '{node_id}': {canonical_error}",
            error_code="interpretation_requirements_invalid",
            rejected_component=node_ref,
        )
    credential_error = _saved_graph_credential_wiring_contract_failure(
        state,
        component_id=node_id,
        component_type="node",
        plugin_type="transform" if current.plugin is not None else None,
        plugin_name=current.plugin,
        options=new_options,
    )
    if credential_error is not None:
        return credential_error

    if current.node_type in ("transform", "aggregation", "collector") and current.plugin is not None:
        # State-held plugin: resolve it through the request's policy view
        # before prevalidation stamps it (see _execute_patch_source_options).
        plugin_error = _plugin_selection_violation(context, "transform", current.plugin)
        if plugin_error is not None:
            return _saved_graph_plugin_policy_failure(state, plugin_error, component=None, rejected_component=node_ref)
        context.catalog.get_schema("transform", current.plugin)
        # The batch-aware guards upsert_node, splice_transform and set_pipeline
        # run, in the same order. Without them a required_input_fields patch
        # on a batch-aware node reached plugin construction, whose fail-closed
        # FrameworkBugError escaped the tool and ended the turn as a 500.
        batch_placement_error = _batch_aware_placement_error(
            node_id, current.node_type, current.plugin, current.output_mode, current.trigger
        )
        if batch_placement_error is not None:
            return _saved_graph_rejection_result(
                state, batch_placement_error, error_code="batch_transform_misplaced", rejected_component=node_ref
            )
        batch_required_error = _batch_aware_required_input_fields_error(node_id, current.plugin, new_options)
        if batch_required_error is not None:
            return _saved_graph_rejection_result(
                state, batch_required_error, error_code="batch_required_fields_invalid", rejected_component=node_ref
            )

        # Same refusal upsert_node and splice_transform apply, on the merged options.
        prompt_surface_error = _llm_authored_inline_prompt_surface_error(
            context,
            tool_name="patch_node_options",
            node_id=node_id,
            plugin=current.plugin,
            options=new_options,
        )
        if prompt_surface_error is not None:
            return prompt_surface_error.on_saved_graph(state, node_ref)
        # file_inject content is a user-uploaded file on every authoring path.
        file_inject_error = _file_inject_node_option_error(
            context,
            tool_name="patch_node_options",
            node_id=node_id,
            plugin=current.plugin,
            options=new_options,
        )
        if file_inject_error is not None:
            return _saved_graph_rejection_result(
                state, file_inject_error, error_code="file_inject_content_not_uploaded", rejected_component=node_ref
            )

    new_node = replace(current, options=new_options)
    # Third canonical mutation boundary: a patch that would break a queue's
    # intrinsic contract is rejected before creating the candidate state.
    queue_contract_error = queue_node_contract_error(new_node)
    if queue_contract_error is not None:
        return _saved_graph_rejection_result(state, queue_contract_error, error_code="queue_config_invalid", rejected_component=node_ref)
    proposed_state = state.with_node(new_node)
    invariant_error = _post_mutation_invariant_error(proposed_state)
    if invariant_error is not None:
        message, error_code = invariant_error
        return _saved_graph_rejection_result(state, message, error_code=error_code, rejected_component=None)
    try:
        # Reconciliation invalidates inherited approval and renders structured
        # prompts. Verify the stored evidence first so an unrelated patch cannot
        # heal a corrupt digest, then validate the exact reconciled candidate.
        # A file-backed prompt has no options-derivable digest (None): its
        # stored hash is the reviewed file's effective artifact, which run
        # admission re-derives from the file bytes and the approval row, and
        # which execution materialization never trusts from options.
        if current.plugin == "llm" and "approved_prompt_artifact_hash" in current.options:
            recomputed_artifact_hash = approved_prompt_artifact_hash_from_options(current.options)
            if recomputed_artifact_hash is not None and current.options["approved_prompt_artifact_hash"] != recomputed_artifact_hash:
                raise ValueError("Stored approved_prompt_artifact_hash does not match the current prompt artifact")
        new_state = reconcile_authoritative_reviews(state, proposed_state, turn_start=context.turn_start_state)
    except (KeyError, TypeError, ValueError) as exc:
        return _saved_graph_rejection_result(
            state,
            review_reconciliation_failure_message(exc, retry_hint="Re-inspect the pipeline and retry."),
            error_code="review_reconciliation_failed",
            rejected_component=None,
        )
    reconciled_node = next(node for node in new_state.nodes if node.id == node_id)
    reconciled_options = reconciled_node.options
    if current.node_type in ("transform", "aggregation", "collector") and current.plugin is not None:
        prevalidation_error = _prevalidate_transform_for_context(context, current.plugin, reconciled_options)
        if prevalidation_error is not None:
            return _saved_graph_rejection_result(
                state,
                prevalidation_error[0],
                error_code=prevalidation_error[1],
                rejected_component=node_ref,
                plugin_identity=("transform", current.plugin),
            )

        # S2: confine nested provider_config persist_directory (RAG retrieval).
        # A merge-patch can introduce an escaping path just as upsert_node can.
        provider_path_error = _validate_transform_provider_config_path(
            reconciled_options,
            context.data_dir,
            session_id=context.session_id,
            require_data_dir=context.require_data_dir_for_paths,
            mcp_root_authority=context.mcp_root_authority,
        )
        if provider_path_error is not None:
            return _saved_graph_rejection_result(
                state,
                _path_policy_refusal_message(
                    context,
                    "Node options.provider_config.persist_directory is outside this session's permitted locations. Use an authorized session-local directory.",
                ),
                error_code="provider_config_path_policy_invalid",
                rejected_component=node_ref,
            )

    review_contract_error = composition_review_contract_error(new_state)
    if review_contract_error is not None:
        return _saved_graph_rejection_result(
            state,
            review_contract_error.message,
            error_code=review_contract_error.error_code,
            rejected_component=None,
        )
    echo_note = _echoed_metadata_note(requirement_echo=requirement_echo)
    data: _NodeNotesPayload = {}
    if echo_note is not None:
        data["server_owned_metadata_note"] = echo_note
    if replacement is not None and replacement.superseded_review_ids:
        # The replaced prompt's vague-term reviews, named so the model can tell
        # the user which definitions no longer apply.
        data["superseded_review_ids"] = list(replacement.superseded_review_ids)
    if kept_patch is not None and _prompt_and_reviews_unchanged(current, reconciled_node):
        data.update(_NodeNotesPayload(prompt_unchanged_node_ids=[node_id], prompt_unchanged_note=PROMPT_UNCHANGED_NOTE))
    return _mutation_result(new_state, (node_id,), data=data or None)


def _substring_refusal(state: CompositionState, message: str, code: str) -> ToolResult:
    return _failure_result(state, message, error_code=code)


def _utf8_bytes(value: str) -> bytes | None:
    try:
        return value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return None


def _apply_exact_substring_edits(text: str, edits: Sequence[SubstringEditModel]) -> tuple[str, int] | tuple[None, tuple[str, str]]:
    """Build the complete result in memory; overlapping starts count for uniqueness."""
    fragments = 0
    total_replacements = 0
    current = text
    for index, edit in enumerate(edits, start=1):
        old_bytes = _utf8_bytes(edit.old)
        new_bytes = _utf8_bytes(edit.replacement)
        if old_bytes is None or new_bytes is None:
            return None, ("invalid_utf8", "Edit text must be valid UTF-8.")
        fragments += len(old_bytes) + len(new_bytes)
        if fragments > 65536:
            return None, ("edit_too_large", "Edit fragments exceed the allowed byte limit.")
        if not edit.old:
            return None, ("empty_old", f"Edit {index} needs a non-empty old substring.")
        if edit.replace_all:
            count = current.count(edit.old)
        else:
            first = current.find(edit.old)
            if first < 0:
                count = 0
            elif current.find(edit.old, first + 1) >= 0:
                return None, (
                    "substring_not_unique",
                    f"Edit {index} matched more than one location; provide a longer exact substring or explicitly set replace_all.",
                )
            else:
                count = 1
        if count == 0:
            return None, ("substring_not_found", f"Edit {index} matched no text.")
        current_bytes = _utf8_bytes(current)
        assert current_bytes is not None
        if len(current_bytes) + count * (len(new_bytes) - len(old_bytes)) > 262144:
            return None, ("edited_text_too_large", "Edited text exceeds the allowed byte limit.")
        current = current.replace(edit.old, edit.replacement, count)
        current_bytes = _utf8_bytes(current)
        if current_bytes is None or len(current_bytes) > 262144:
            return None, ("edited_text_too_large", "Edited text exceeds the allowed byte limit.")
        total_replacements += count
    return current, total_replacements


def _execute_change_substring(validated: ChangeSubstringArgumentsModel, state: CompositionState, context: ToolContext) -> ToolResult:
    target = validated.target
    # Proposal acceptance already compares its captured base state ID with the
    # current DB record under the COMPOSE lease. Recheck the selected text hash
    # below as well; direct and preview calls receive the live state ID here.
    if context.executing_proposal_id is None and (
        context.current_state_id is None or validated.expected_state_id != context.current_state_id
    ):
        return _substring_refusal(state, "Text changed since inspection; inspect it and retry.", "target_changed")
    node = next((item for item in state.nodes if item.id == target.node_id), None)
    if node is None:
        return _substring_refusal(state, "Node not found; inspect the pipeline and retry.", "node_not_found")
    if node.plugin != "llm":
        return _substring_refusal(state, "Select an LLM prompt text target.", "unsupported_target")
    if target.kind == "node_option":
        if target.option == "prompt_template" and node.options.get(PROMPT_TEMPLATE_PARTS_KEY) is not None:
            return _substring_refusal(state, "This prompt has parts; select a text part.", "prompt_template_parts_required")
        selected = node.options.get(target.option)
    else:
        parts = node.options.get(PROMPT_TEMPLATE_PARTS_KEY)
        if not isinstance(parts, tuple | list) or target.part_index >= len(parts):
            return _substring_refusal(state, "Prompt part not found; inspect the node and retry.", "part_not_found")
        part = parts[target.part_index]
        if not isinstance(part, Mapping):
            return _substring_refusal(state, "Prompt part is invalid; inspect the node and retry.", "part_invalid")
        if part.get("kind") != "text":
            return _substring_refusal(state, "This target is an interpretation slot; select a text part.", "interpretation_slot")
        selected = part.get("text")
    if not isinstance(selected, str):
        return _substring_refusal(state, "Select a text prompt target.", "unsupported_target")
    selected_bytes = _utf8_bytes(selected)
    if selected_bytes is None or len(selected_bytes) > 262144:
        return _substring_refusal(state, "Target text is not valid UTF-8 within the allowed byte limit.", "invalid_target_text")
    if sha256(selected_bytes).hexdigest() != validated.expected_sha256:
        return _substring_refusal(state, "Text changed since inspection; inspect it and retry.", "target_changed")
    edited = _apply_exact_substring_edits(selected, validated.edits)
    if edited[0] is None:
        error = edited[1]
        return _substring_refusal(state, error[1], error[0])
    new_text, replacement_count = edited
    if target.kind == "node_option":
        patch: dict[str, str] = {target.option: new_text}
    else:
        from elspeth.contracts.freeze import deep_thaw

        updated_parts = deep_thaw(parts)
        updated_parts[target.part_index]["text"] = new_text
        patch = {PROMPT_TEMPLATE_PARTS_KEY: updated_parts}
    try:
        require_no_credential_material_for_tool(
            "patch_node_options",
            {"node_id": target.node_id, "patch": dict(patch)},
            surface="composer_tool_arguments",
        )
    except CredentialMaterialRefused as exc:
        return _substring_refusal(state, exc.detail, "credential_material_rejected")
    result = _apply_guarded_node_option_patch(target.node_id, patch, state, context)
    if not result.success:
        code = result.validation.errors[0].error_code if result.validation.errors else "node_options_invalid"
        edited_bytes = _utf8_bytes(new_text)
        edited_size = -1 if edited_bytes is None else len(edited_bytes)
        if (
            code == "plugin_options_invalid"
            and target.kind == "node_option"
            and target.option == "prompt_template"
            and edited_size > MAX_JINJA_TEMPLATE_BYTES
        ):
            # The plugin checks a prompt template's size before anything else, so an
            # edited prompt over the bound was refused for its size: say so, as the
            # plugin did. Every other cause keeps the generic sentence.
            return _substring_refusal(state, template_size_refusal("prompt_template", edited_size, MAX_JINJA_TEMPLATE_BYTES), code)
        return _substring_refusal(
            state, "Edited prompt did not pass node validation; inspect the node and retry.", code or "node_options_invalid"
        )
    raw = _utf8_bytes(new_text)
    assert raw is not None
    changed = new_text != selected
    metadata = {
        "target": target.model_dump(),
        "changed": changed,
        "replacement_count": replacement_count,
        "length_chars": len(new_text),
        "size_bytes": len(raw),
        "sha256": sha256(raw).hexdigest(),
    }
    if not changed:
        result = replace(result, updated_state=state, affected_nodes=())
    return replace(result, data=metadata, applied_component=None)


def _substring_target_effects(_validated: ChangeSubstringArgumentsModel) -> ToolEffects:
    return ToolEffects((EffectDomain.GRAPH, EffectDomain.VALIDATION, EffectDomain.YAML, EffectDomain.INTERPRETATION))


def _inspect_prompt_targets(validated: InspectPromptTargetsArgumentsModel, state: CompositionState, context: ToolContext) -> ToolResult:
    node_id = validated.node_id
    node = next((item for item in state.nodes if item.id == node_id), None)
    if node is None:
        return _substring_refusal(state, "Node not found; inspect the pipeline and retry.", "node_not_found")
    if node.plugin != "llm":
        return _substring_refusal(state, "Select an LLM prompt text target.", "unsupported_target")
    targets: list[PromptTargetMetadata] = []
    for option in ("prompt_template", "system_prompt"):
        if option == "prompt_template" and node.options.get(PROMPT_TEMPLATE_PARTS_KEY) is not None:
            continue
        value = node.options.get(option)
        if isinstance(value, str):
            raw = _utf8_bytes(value)
            if raw is not None:
                targets.append(
                    PromptTargetMetadata.model_validate(
                        {
                            "target": {"kind": "node_option", "node_id": node_id, "option": option},
                            "length_chars": len(value),
                            "size_bytes": len(raw),
                            "sha256": sha256(raw).hexdigest(),
                        }
                    )
                )
    parts = node.options.get(PROMPT_TEMPLATE_PARTS_KEY)
    if isinstance(parts, tuple | list):
        for index, part in enumerate(parts):
            if isinstance(part, Mapping) and part.get("kind") == "text" and isinstance(part.get("text"), str):
                value = part["text"]
                raw = _utf8_bytes(value)
                if raw is not None:
                    targets.append(
                        PromptTargetMetadata.model_validate(
                            {
                                "target": {"kind": "prompt_part", "node_id": node_id, "part_index": index},
                                "length_chars": len(value),
                                "size_bytes": len(raw),
                                "sha256": sha256(raw).hexdigest(),
                            }
                        )
                    )
    response = PromptTargetsResponse(state_id=context.current_state_id, targets=tuple(targets))
    return _discovery_result(
        state,
        {"state_id": response.state_id, "targets": [target.model_dump(mode="json") for target in response.targets]},
    )


_INSPECT_PROMPT_TARGETS_DECLARATION = ToolDeclaration(
    name="inspect_prompt_targets",
    binding=bind_arguments(
        InspectPromptTargetsArgumentsModel,
        _inspect_prompt_targets,
        label="inspect_prompt_targets arguments",
    ),
    kind=ToolKind.DISCOVERY,
    response_contract=PROMPT_TARGETS_RESPONSE_CONTRACT,
    description="Inspect an LLM node's inline prompt text targets. Result `state_id` is the inspected composition revision; `targets` lists text targets. In each entry, `target` identifies the prompt option or text part, `length_chars` counts characters, `size_bytes` counts UTF-8 bytes, and `sha256` hashes those bytes. Target entries contain no prompt text or interpretation slot values.",
    json_schema={
        "type": "object",
        "properties": {"node_id": {"type": "string", "description": "ID of the LLM node whose prompt text targets should be inspected."}},
        "required": ["node_id"],
        "additionalProperties": False,
    },
)


_CHANGE_SUBSTRING_DECLARATION = ToolDeclaration(
    name="change_substring",
    response_contract=CHANGE_SUBSTRING_RESPONSE,
    binding=bind_arguments(
        ChangeSubstringArgumentsModel,
        _execute_change_substring,
        label="change_substring arguments",
        effects=_substring_target_effects,
    ),
    kind=ToolKind.MUTATION,
    description="Edit one LLM prompt. Inspect its hash and state ID first. Match old once (count overlapping starts) or use replace_all for one or more non-overlapping matches, left to right without rematching inserted text. Edits reopen prompt review on a fresh card. Resolved terms keep their definitions. Applied `target` names the text, `changed` reports whether it differs, `replacement_count` counts replacements, `length_chars` and `size_bytes` measure the result, and `sha256` hashes it. Once applied, inspect in a later batch for the revision ID.",
    json_schema={
        "type": "object",
        "properties": {
            "target": {
                "type": "object",
                "description": "One inline prompt text target.",
                "anyOf": [
                    {
                        "type": "object",
                        "properties": {
                            "kind": {"const": "node_option"},
                            "node_id": {"type": "string"},
                            "option": {"enum": ["prompt_template", "system_prompt"]},
                        },
                        "required": ["kind", "node_id", "option"],
                        "additionalProperties": False,
                    },
                    {
                        "type": "object",
                        "properties": {
                            "kind": {"const": "prompt_part"},
                            "node_id": {"type": "string"},
                            "part_index": {"type": "integer", "minimum": 0},
                        },
                        "required": ["kind", "node_id", "part_index"],
                        "additionalProperties": False,
                    },
                ],
            },
            "expected_sha256": {
                "type": "string",
                "pattern": "^[0-9a-f]{64}$",
                "description": "SHA-256 of the selected text's UTF-8 bytes from inspection.",
            },
            "expected_state_id": {
                "type": ["string", "null"],
                "description": "Current composition state ID from inspection; required for inline targets.",
            },
            "edits": {
                "type": "array",
                "description": "One to 32 exact substring replacements, applied in order to this one target.",
                "minItems": 1,
                "maxItems": 32,
                "items": {
                    "type": "object",
                    "properties": {
                        "old": {"type": "string", "minLength": 1, "description": "Non-empty exact old substring."},
                        "replacement": {"type": "string"},
                        "replace_all": {"type": "boolean"},
                    },
                    "required": ["old", "replacement", "replace_all"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["target", "expected_sha256", "expected_state_id", "edits"],
        "additionalProperties": False,
    },
    augments_on_failure=True,
)


def _handle_patch_node_options(
    validated: PatchNodeOptionsArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    result = _execute_patch_node_options(validated, state, context)
    if not result.success:
        return result
    node_id = validated.node_id
    node = next((n for n in result.updated_state.nodes if n.id == node_id), None)
    # Offensive programming: _execute_patch_node_options succeeded above, so
    # the node it just upserted MUST be on the post-mutation state. Absence
    # here would be a bug in state.with_node, not a runtime condition.
    if node is None:
        raise AssertionError(
            f"_execute_patch_node_options succeeded for node '{node_id}' but the post-mutation state does not contain it — invariant violation."
        )
    return _attach_post_call_hints(
        result,
        context.catalog,
        plugin_type="transform",
        tool_name="patch_node_options",
        plugin_name=node.plugin,
        config_snapshot=node.options,
    )


_PATCH_NODE_OPTIONS_DECLARATION = ToolDeclaration(
    name="patch_node_options",
    response_contract=PATCH_NODE_OPTIONS_RESPONSE,
    binding=bind_arguments(PatchNodeOptionsArgumentsModel, _handle_patch_node_options, label="patch_node_options arguments"),
    kind=ToolKind.MUTATION,
    description="Apply a shallow merge-patch to a node's options. Use this for option-only edits. "
    "Prompt templates must fit 65536 bytes and all prompt files must fit 262144 bytes each. For wide field requirements, declare explicit source schemas. "
    "Overwrite named keys. Null normally deletes a key, but resending unchanged prompt text keeps its parts. "
    "Omitted options normally stay. Prompt edits can reset reviews. A nested value like queries "
    "is replaced whole, so send every query (a queries value that omits an existing query is refused; queries: null removes every query). "
    "To change the wording of an existing structured LLM prompt, edit prompt_template_parts and preserve "
    "interpretation_ref entries; prompt_template is compiled from those parts. "
    "To REPLACE the whole prompt, send new prompt_template text with prompt_template_parts: null "
    "and no interpretation_requirements key. Identical text keeps its parts. Changed text removes parts and all old vague-term reviews. "
    "After application, `superseded_review_ids` lists removed reviews. "
    "Changed prompt context reopens prompt review on a fresh card. "
    "Do not use this for node routing fields such as on_success/on_error/input/routes; "
    "use upsert_edge or upsert_node (routing_only=true for a transform) for routing edits. "
    "Gate on_error is node-level and must use upsert_node.",
    json_schema={
        "type": "object",
        "properties": {
            "node_id": {
                "type": "string",
                "description": "ID of the node to patch.",
            },
            "patch": {
                "type": "object",
                "description": (
                    "Merge-patch to apply to plugin options only. "
                    "Node-level routing fields such as on_success, on_error, input, routes, "
                    "and fork_to are siblings of options; edit them with upsert_edge or upsert_node "
                    "(routing_only=true for a transform). "
                    "For a gate, edit on_error only with upsert_node. "
                    "If prompt_template_parts exists, edit that structure, preserving interpretation_ref entries, to change the prompt's wording; "
                    "a changed prompt_template sent without prompt_template_parts is refused. "
                    "To REPLACE the whole prompt with new text, send prompt_template with prompt_template_parts: null; "
                    "only changed text removes term reviews. "
                    "A patched schema declares arriving types for consumed fields and output types for created fields. "
                    "To convert an arriving value, change the source contract (patch_source_options) or insert a type_coerce upstream; a declaration does not convert."
                    + _LLM_OPTIONS_OWNERSHIP_SCHEMA_NOTE
                ),
            },
        },
        "required": ["node_id", "patch"],
        "additionalProperties": False,
    },
    augments_on_failure=True,
)


_SPLICE_CONNECTION_ATTEMPTS: Final[int] = 32
_SPLICE_CONNECTION_MAX_LENGTH: Final[int] = 64
_SPLICE_EDGE_ID_MAX_LENGTH: Final[int] = 160


def _prepare_transform_candidate(
    *,
    state: CompositionState,
    context: ToolContext,
    tool_name: str,
    node_id: str,
    node_type: NodeType,
    plugin: str | None,
    input_name: str,
    on_success: str | None,
    failure_route: FailureRouteIntent,
    options: Mapping[str, Any],
    existing_options: Mapping[str, Any] | None = None,
    trigger: Mapping[str, Any] | None = None,
    output_mode: str | None = None,
    expected_output_count: int | None = None,
    description: str | None = None,
) -> NodeSpec | ToolResult:
    """Validate and prepare one transform candidate without mutating state."""
    node_ref = f"node:{node_id}"
    try:
        on_error = resolve_failure_route_choice(failure_route, field="on_error").value
    except FailureRouteChoiceError as exc:
        return _saved_graph_rejection_result(state, str(exc), error_code="failure_route_required", rejected_component=node_ref)
    if plugin is None:
        return _saved_graph_rejection_result(
            state, f"Node '{node_id}': transform plugin is required.", error_code="transform_missing_plugin", rejected_component=node_ref
        )
    runtime_owned_error = _runtime_owned_llm_option_error(
        plugin,
        options,
        tool_name=tool_name,
        component_id=node_id,
    )
    if runtime_owned_error is not None:
        error_code = "interpretation_requirements_invalid" if INTERPRETATION_REQUIREMENTS_KEY in options else "plugin_options_invalid"
        return _saved_graph_rejection_result(
            state, f"Node '{node_id}': {runtime_owned_error}", error_code=error_code, rejected_component=node_ref
        )
    options = _canonicalize_authored_interpretation_requirements(
        options,
        component_id=node_id,
        existing_options=existing_options,
    )
    header_error = scrape_header_refusal(node_id, plugin, options)
    if header_error is not None:
        return _saved_graph_rejection_result(state, header_error, error_code="plugin_options_invalid", rejected_component=node_ref)
    review_options = _options_with_default_llm_reviews(
        node_id=node_id,
        plugin=plugin,
        options=options,
        existing_options=existing_options,
    )
    if plugin == "llm":
        structured_error = _structured_prompt_template_refusal(node_id, existing_options or {}, review_options)
        if structured_error is not None:
            return _saved_graph_rejection_result(
                state, structured_error, error_code="prompt_template_parts_required", rejected_component=node_ref
            )
    canonical_error = _canonical_interpretation_requirement_error(
        review_options,
        tool_name=tool_name,
    )
    if canonical_error is not None:
        return _saved_graph_rejection_result(
            state,
            f"Node '{node_id}': {canonical_error}",
            error_code="interpretation_requirements_invalid",
            rejected_component=node_ref,
        )
    credential_error = _saved_graph_credential_wiring_contract_failure(
        state,
        component_id=node_id,
        component_type="node",
        plugin_type="transform",
        plugin_name=plugin,
        options=review_options,
    )
    if credential_error is not None:
        return credential_error
    plugin_error = _plugin_selection_violation(context, "transform", plugin)
    if plugin_error is not None:
        return _saved_graph_plugin_policy_failure(state, plugin_error, component=None, rejected_component=node_ref)
    context.catalog.get_schema("transform", plugin)
    batch_placement_error = _batch_aware_placement_error(node_id, node_type, plugin, output_mode, trigger)
    if batch_placement_error is not None:
        return _saved_graph_rejection_result(
            state, batch_placement_error, error_code="batch_transform_misplaced", rejected_component=node_ref
        )
    batch_required_error = _batch_aware_required_input_fields_error(node_id, plugin, review_options)
    if batch_required_error is not None:
        return _saved_graph_rejection_result(
            state, batch_required_error, error_code="batch_required_fields_invalid", rejected_component=node_ref
        )

    # Same refusal upsert_node and patch_node_options apply (both splice arms).
    prompt_surface_error = _llm_authored_inline_prompt_surface_error(
        context,
        tool_name=tool_name,
        node_id=node_id,
        plugin=plugin,
        options=review_options,
    )
    if prompt_surface_error is not None:
        return prompt_surface_error.on_saved_graph(state, node_ref)
    # file_inject content is a user-uploaded file on every authoring path.
    file_inject_error = _file_inject_node_option_error(
        context,
        tool_name=tool_name,
        node_id=node_id,
        plugin=plugin,
        options=review_options,
    )
    if file_inject_error is not None:
        return _saved_graph_rejection_result(
            state, file_inject_error, error_code="file_inject_content_not_uploaded", rejected_component=node_ref
        )

    prevalidation_error = _prevalidate_transform_for_context(context, plugin, review_options)
    if prevalidation_error is not None:
        return _saved_graph_rejection_result(
            state,
            prevalidation_error[0],
            error_code=prevalidation_error[1],
            rejected_component=node_ref,
            plugin_identity=("transform", plugin),
        )
    provider_path_error = _validate_transform_provider_config_path(
        review_options,
        context.data_dir,
        session_id=context.session_id,
        require_data_dir=context.require_data_dir_for_paths,
        mcp_root_authority=context.mcp_root_authority,
    )
    if provider_path_error is not None:
        return _saved_graph_rejection_result(
            state,
            _path_policy_refusal_message(
                context,
                "Node options.provider_config.persist_directory is outside this session's permitted locations. Use an authorized session-local directory.",
            ),
            error_code="provider_config_path_policy_invalid",
            rejected_component=node_ref,
        )
    if node_type == "aggregation":
        trigger_error = _validate_aggregation_trigger(dict(trigger) if trigger is not None else None)
        if trigger_error is not None:
            return _saved_graph_rejection_result(
                state, f"Node '{node_id}': {trigger_error}", error_code="aggregation_trigger_invalid", rejected_component=node_ref
            )

    return NodeSpec(
        id=node_id,
        node_type=node_type,
        plugin=plugin,
        input=input_name,
        on_success=on_success,
        on_error=on_error,
        options=review_options,
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
        trigger=trigger,
        output_mode=output_mode,
        expected_output_count=expected_output_count,
        description=description,
    )


def _handle_splice_transform(
    validated: SpliceTransformArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    result = _execute_splice_transform(validated, state, context)
    if not result.success:
        return result
    return _attach_post_call_hints(
        result,
        context.catalog,
        plugin_type="transform",
        tool_name="splice_transform",
        plugin_name=validated.node.plugin,
        config_snapshot=validated.node.options,
    )


def _splice_inserted_node_id_schema() -> dict[str, object]:
    """The inserted transform's id: RuntimeNodeName's schema plus the reserved labels it refuses.

    The same disclosure the canonical set_pipeline ``nodes[].id`` carries.
    """
    schema: dict[str, object] = dict(TypeAdapter(RuntimeNodeName).json_schema())
    _disclose_node_name_constraints(schema)
    schema["description"] = "Unique ID for the inserted transform."
    return schema


_SPLICE_TRANSFORM_DECLARATION = ToolDeclaration(
    name="splice_transform",
    response_contract=SPLICE_TRANSFORM_RESPONSE,
    binding=bind_arguments(SpliceTransformArgumentsModel, _handle_splice_transform, label="splice_transform arguments"),
    kind=ToolKind.MUTATION,
    description=(
        "Insert one transform between a predecessor and successor on an existing direct linear on_success path. "
        "Prompt templates must fit 65536 bytes and all prompt files must fit 262144 bytes each. Use explicit source schemas for wide field requirements. "
        "Requires one direct logical on_success connection, no routed error branches on either endpoint, "
        "and no other consumers or visual branches on that path. When visual edges exist, exactly one must "
        "directly connect the endpoints; an entirely edge-free graph stays edge-free. "
        "A new insertion must fix any earlier errors and leave the whole pipeline valid, or nothing changes. "
        "A repeat must also leave the whole pipeline valid. A changed description updates only that text. "
        "Use this for insert/between/before/after edits; the server derives input, on_success, connection, and edge IDs. "
        "Returns `inserted_node_id`, `predecessor_id`, `successor_id`, `derived_connection` (the inserted node's on_success), plus `replaced_edge_id` and `new_edge_id` only when visual edges were split; "
        "repeating an identical splice returns `already_applied`: true with the node ids but no edge ids, instead of failing."
    ),
    json_schema={
        "type": "object",
        "properties": {
            "predecessor_id": {
                "type": "string",
                "description": "Existing source or transform immediately before the insertion point.",
            },
            "successor_id": {
                "type": "string",
                "description": "Existing transform immediately after the insertion point.",
            },
            "node": {
                "type": "object",
                "description": (
                    "The single transform to insert: provide id, plugin, options, and an explicit non-empty on_error choice for a NEW insertion. "
                    "Only an identical repeat may omit on_error. Description is optional. "
                    "Do not supply node_type, input, or on_success: the tool authors the transform kind and derives routing "
                    "from the insertion point."
                ),
                "properties": {
                    "id": _splice_inserted_node_id_schema(),
                    "plugin": {"type": "string", "description": "Transform plugin name."},
                    "options": {
                        "type": "object",
                        "description": "Plugin-specific authored options." + _LLM_OPTIONS_OWNERSHIP_SCHEMA_NOTE,
                    },
                    "on_error": {
                        "type": ["string", "null"],
                        "description": "Explicit non-empty failure choice required for a NEW insertion. To change the description, repeat the splice with the existing on_error value. Null/empty is invalid; no default.",
                    },
                    "description": {
                        "type": ["string", "null"],
                        "description": _STEP_DESCRIPTION_DESCRIPTION,
                    },
                },
                "required": ["id", "plugin", "options"],
                "additionalProperties": False,
            },
        },
        "required": ["predecessor_id", "successor_id", "node"],
        "additionalProperties": False,
    },
    augments_on_failure=True,
)


TOOLS_IN_MODULE: tuple[ToolDeclaration, ...] = (
    _LIST_TRANSFORMS_DECLARATION,
    _LIST_SINKS_DECLARATION,
    _UPSERT_NODE_DECLARATION,
    _SPLICE_TRANSFORM_DECLARATION,
    _UPSERT_EDGE_DECLARATION,
    _REMOVE_NODE_DECLARATION,
    _REMOVE_EDGE_DECLARATION,
    _SET_METADATA_DECLARATION,
    _PATCH_NODE_OPTIONS_DECLARATION,
    _INSPECT_PROMPT_TARGETS_DECLARATION,
    _CHANGE_SUBSTRING_DECLARATION,
)
"""Every tool declared in this module, in stable order.

``_dispatch.py`` aggregates this tuple alongside every other plane's
TOOLS_IN_MODULE to build the registered-tool universe."""
