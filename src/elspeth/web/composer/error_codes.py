"""Closed registry of every ``error_code`` the Web Composer emits.

A tool response's ``validation.errors[].error_code`` is a server-authored,
closed identifier, never model or operator text. Redaction lets the field
through only for codes registered here, so a persisted rejection keeps *why*
it was rejected while any unregistered value is still summarized away.

This is a leaf module: it imports only L0 contracts and the plugin-policy
enum, so the producers, ``tools/generation.py`` and ``redaction.py`` can all
import it without a load-order cycle (``generation`` imports ``redaction`` at
load time).

Membership is pinned by
``tests/unit/web/composer/test_error_code_redaction.py``: every code a
producer passes as ``error_code`` (keyword, ``ValidationEntry`` positional, or
``"error_code"`` dict key) anywhere under ``web/`` is registered, apart from
the census's named deployment-acceptance-client exclusions. That covers the producers outside ``web/composer`` whose codes reach
a tool response: plugin-policy findings (``validate_composition_state``) and
execution validation (``ToolResult.runtime_preflight``). The guidance
catalogue ``_VALIDATION_GUIDANCE_BY_CODE`` is a subset.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Final

from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.contracts.composer_planner_audit import ComposerPlannerCode
from elspeth.web.plugin_policy.models import PluginUnavailableReason

REQUIRED_CONTROL_COVERAGE_CODE: Final[str] = "required_control_coverage"
_MISSING_PLUGIN_CODES: Final = MappingProxyType(
    {
        "transform": "transform_missing_plugin",
        "aggregation": "aggregation_missing_plugin",
        "collector": "collector_missing_plugin",
    }
)


def missing_plugin_error_code(node_type: str) -> str:
    """Return the registered code for a plugin-driven node type."""
    return _MISSING_PLUGIN_CODES[node_type]


def required_control_repair(plugin: str | None = None) -> str:
    """The one repair sentence shared by the authoring aids and the explain fact."""
    name = repr(plugin) if plugin is not None else "<the selected control plugin>"
    return (
        "Add the control yourself, before or in the same edit as the LLM step it protects "
        "(one set_pipeline can carry both). "
        f"For its configuration and field scope, call get_plugin_schema(plugin_type='transform', name={name})."
    )


REQUIRED_CONTROL_REPAIR: Final[str] = required_control_repair()

# Every planner-facing text that mentions the control mode states this one
# fact and nothing more: the mode comes from operator configuration and no
# composer action can change it.
REQUIRED_CONTROL_MODE_FACT: Final[str] = "the control mode is an operator setting and the composer cannot change it."

_EMITTED_VALIDATION_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {
        "blob_quota_exceeded",
        ComposerPlannerCode.DISCOVERY_NO_GAIN.value,
        "terminal_call_not_alone",
        "advisor_signoff_blocked",
        "aggregation_expected_output_count_mode_invalid",
        "aggregation_missing_on_error",
        "aggregation_missing_plugin",
        "aggregation_on_error_unknown_sink",
        "aggregation_on_success_dangling",
        "aggregation_output_mode_invalid",
        "aggregation_trigger_invalid",
        "approval_batch_not_atomic",
        "approval_proposal_pending",
        "argument_error",
        "batch_required_fields_invalid",
        "batch_transform_misplaced",
        "batch_dependency_refused",
        "batch_value_field_not_numeric",
        "blob_content_size_limit",
        "bound_region_aggregation_invalid",
        "checkpoint_ineligible",
        "bound_region_sink_inside",
        "canonical_schema",
        "coalesce_best_effort_requires_timeout",
        "coalesce_branch_alias_unreachable",
        "coalesce_branch_unreachable",
        "coalesce_branches_invalid",
        "coalesce_config_invalid",
        "coalesce_merge_invalid",
        "coalesce_merge_select_unsupported",
        "coalesce_missing_branches",
        "coalesce_on_success_must_be_sink",
        "coalesce_on_success_unknown_sink",
        "coalesce_policy_invalid",
        "coalesce_policy_quorum_unsupported",
        "coalesce_schema_mode_mixed",
        "coalesce_timeout_invalid",
        "coalesce_union_type_incompatible",
        "collector_config_invalid",
        "collector_has_on_error_invalid",
        "collector_has_trigger_invalid",
        "collector_missing_plugin",
        "collector_missing_scope",
        "collector_nested_output_invalid",
        "collector_on_success_dangling",
        "collector_plugin_not_batch_aware",
        "collector_scope_policy_invalid",
        "connection_label_invalid",
        "connection_sink_name_overlap",
        "contract_config_invalid",
        "contract_probe_deferred",
        "contract_probe_failed",
        "credential_material_rejected",
        "credential_literal_forbidden",
        "deferred_intent_claim",
        "diff_baseline_unavailable",
        "duplicate_connection_consumer",
        "duplicate_connection_producer",
        "duplicate_component_identity",
        "duplicate_edge_id",
        "duplicate_node_id",
        "duplicate_output_name",
        "edge_field_type_incompatible",
        "edge_not_found",
        "edge_not_lowerable",
        "edge_route_conflict",
        "edge_route_mismatch",
        "edge_unknown_node",
        "failsink_chain",
        "failsink_ineligible_plugin",
        "failsink_self_reference",
        "failsink_unknown_output",
        "file_sink_write_policy_invalid",
        "fork_branch_declared_by_multiple_gates",
        "fork_branch_multiple_barriers",
        "fork_branch_no_destination",
        "fork_mixed_closure_invalid",
        "fork_multiple_closers_invalid",
        "fork_roster_mismatch",
        "gate_condition_ignores_stated_threshold",
        "gate_condition_invalid",
        "gate_config_invalid",
        "gate_duplicate_fork_branch",
        "gate_fork_route_without_fork_to",
        "gate_fork_to_empty",
        "gate_fork_to_without_fork_route",
        "gate_missing_condition",
        "gate_missing_on_error",
        "gate_missing_routes",
        "gate_on_error_unknown_sink",
        "gate_route_labels_mismatch",
        "gate_route_target_unknown",
        "gate_routes_empty",
        "interpretation_requirements_invalid",
        "interpretation_slot",
        "interpretation_review_blocked",
        "interpretation_review_contract_unsatisfied",
        "interpretation_review_draft_malformed",
        "interpretation_review_orphaned",
        "interpretation_review_pending",
        "inline_source_content_conflict",
        "inline_source_csv_inspection_failed",
        "inline_source_comparison_incomplete",
        "inspection_response_too_large",
        "invalid_arguments",
        "invalid_target_text",
        "invalid_utf8",
        "edit_too_large",
        "edited_text_too_large",
        "empty_old",
        "llm_system_prompt_missing",
        "llm_user_prompt_missing",
        "locked_input_extras",
        "no_sinks_configured",
        "no_source_configured",
        "input_copy_requires_one_source",
        "node_id_collides_with_source_or_sink",
        "node_not_found",
        "node_options_invalid",
        "node_routing_patch_invalid",
        "node_id_invalid",
        "node_input_not_reachable",
        "node_scope_fields_unsupported",
        "node_timeout_unsupported",
        "on_error_closer_out_of_region",
        "output_name_invalid",
        "output_not_found",
        "pipeline_collection_cap_exceeded",
        "pipeline_cycle",
        "pipeline_decision_unregistered",
        "plugin_options_invalid",
        "part_invalid",
        "part_not_found",
        "power_automate_origin_not_allowed",
        "prompt_template_parts_required",
        "inline_prompt_too_long",
        "inline_blob_not_text",
        "inline_blob_missing",
        "inline_blob_not_ready",
        "inline_blob_field_path_invalid",
        "inline_blob_session_required",
        "inline_blob_id_invalid",
        "blob_bound_update",
        "blob_bound_delete",
        "prompt_template_unbound_variables",
        "field_name_header_spelling",
        "field_name_lookup_unreachable",
        "prompt_template_undeclared_row_fields",
        "proof_repair_exhausted",
        "provider_config_path_policy_invalid",
        "quarantine_unknown_output",
        "queries_patch_omits_existing",
        "query_input_columns_undeclared",
        "query_generated_fields_required",
        "query_template_unbound_row_fields",
        "queue_config_invalid",
        "queue_name_collision",
        "queue_no_consumer",
        "reserved_node_id",
        "review_reconciliation_failed",
        "round_trip_unavailable",
        "row_union_branch_aggregation_invalid",
        "row_union_branch_alias_unreachable",
        "row_union_branch_invalid",
        "row_union_branch_not_downstream",
        "row_union_branch_unreachable",
        "row_union_branches_invalid",
        "row_union_config_invalid",
        "row_union_downstream_group_invalid",
        "row_union_input_mismatch",
        "row_union_name_invalid",
        "row_union_nested_fork_invalid",
        "row_union_on_success_dangling",
        "row_union_on_success_invalid",
        "row_union_on_success_must_be_connection",
        "row_union_schema_incompatible",
        "row_union_timeout_invalid",
        "routing_only_edit_invalid",
        "runtime_preflight_not_run",
        "schema_contract_violation",
        "server_owned_review_protected",
        "secret_context_unavailable",
        "secret_target_required",
        "secret_target_unsupported",
        "scope_name_duplicate",
        "scope_name_invalid",
        "scope_opener_duplicate",
        "scope_opener_not_multi_row",
        "scope_opener_unknown",
        "semantic_contract_violation",
        "sink_contract_violation",
        "sink_locked_extras",
        "sink_path_policy_invalid",
        "source_binding_ambiguous",
        "substring_not_found",
        "inspect_after_uncheckpointed_mutation",
        "substring_not_unique",
        "target_changed",
        "unsupported_target",
        "source_binding_context_unavailable",
        "source_binding_locked",
        "source_blob_changed",
        "source_blob_duplicate",
        "source_blob_encoding_invalid",
        "source_blob_identity_invalid",
        "source_blob_plugin_required",
        "source_blob_review_required",
        "source_blob_unavailable",
        "source_file_review_required",
        "source_file_review_stale",
        "proposal_resource_unavailable",
        "proposal_tool_not_eligible",
        "proposal_blob_reference_malformed",
        "source_name_invalid",
        "source_not_found",
        "source_still_referenced",
        "source_data_contract_required",
        "source_on_success_dangling",
        "source_options_file_mismatch",
        "source_path_policy_invalid",
        "splice_validation_failed",
        "splice_derivation_conflict",
        "splice_ids_not_distinct",
        "splice_replay_conflict",
        "splice_topology_unsupported",
        "structural_node_plugin_forbidden",
        "surface_projection_unavailable",
        "transform_contract_violation",
        "transform_declared_output_not_guaranteed",
        "failure_route_required",
        "transform_missing_on_error",
        "transform_missing_on_success",
        "transform_missing_plugin",
        "transform_on_error_unknown_sink",
        "transform_on_success_dangling",
        "transform_string_input_field_type_incompatible",
        "transform_unexpected_condition",
        "transform_unexpected_routes",
        "unknown_node_type",
        "value_transform_result_type_incompatible",
        "vague_term_unwired",
        "vague_term_query_override",
        "validation_error",
        "web_scrape_auth_unavailable",
        "web_scrape_http_identity_invalid",
    }
)

# Codes produced outside ``web/composer`` that reach a composer tool response.
_EMITTED_POLICY_AND_EXECUTION_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {
        # web/plugin_policy/validation.py findings, embedded as ValidationEntry
        # by validate_authored_composition_state.
        "aws_s3_endpoint_url_not_allowed",
        "profile_alias_used_as_bucket",
        "required_control_coverage",
        "required_control_unavailable",
        # web/execution validation, carried by ToolResult.runtime_preflight.
        "aws_s3_source_profile_required",
        "disallowed_secret_ref",
        "empty_pipeline",
        "fabricated_secret",
        "file_inject_content_not_uploaded",
        "interpretation_review_drift",
        "llm_authored_inline_blob_content",
        "llm_base_url_not_allowed",
        "llm_tracing_not_allowed",
        "missing_secret_ref",
        "missing_sink",
        "missing_source",
        # Materialization's bound on the resolved configuration's text
        # (web/execution/_rendered_pipeline_yaml.py).
        "resolved_pipeline_config_oversized",
        # Graph build refusals (core/dag/models.py GraphErrorCode).
        "content_protection_error_route_shares_output",
        "outputs_share_write_target",
        # Plugin construction refusals (web/execution/_validation_runtime.py).
        "runtime_plugin_instantiation_failed",
        "runtime_plugin_placement_invalid",
        # Secret-site admission refusals (web/execution/_validation_authoring.py);
        # secret_ref_unaddressable also from wire_secret_ref (web/composer/tools/secrets.py).
        "secret_ref_outside_credential_option",
        "secret_ref_unaccounted",
        "secret_ref_unaddressable",
        "source_data_contract_analysis_limit_exceeded",
        "state_shape_materialization",
        "unauthorized_secret_ref",
        "web_fetch_private_network_not_allowed",
        "web_fetch_resource_config_invalid",
        "web_fetch_resource_limit_exceeded",
        "web_scrape_private_network_not_allowed",
        # Bounded source-proof blockers (tools/generation.py
        # _BLOCKING_DIAGNOSTIC_CODES), merged into the authoritative preflight
        # as ValidationError codes by web/execution/service.py.
        "aggregation_numeric_value_field_type_mismatch_against_source_schema",
        "csv_duplicate_headers",
        "csv_fixed_schema_omits_observed_columns",
        "csv_source_blob_header_mismatch",
        "csv_source_field_resolution_error",
        "declared_input_type_mismatch_against_source_schema",
        "gate_expression_preview_memory_exhaustion",
        "gate_expression_type_mismatch_against_source_schema",
        "gate_expression_unbounded_string_amplification",
        "source_inspection_failed",
        # Session-route validation (persisted runtime-preflight failure, and
        # the YAML import's refusal of a prompt file it cannot verify, that an
        # export left out, or that is over an inline size cap; the last is PromptFileTooLargeError's
        # code, shared with prompt-file saves and Composer binding tools).
        "runtime_preflight_failed",
        "import_prompt_file_unverified",
        "import_prompt_files_missing",
        "prompt_file_too_large",
    }
)

# Argument codes describe an actionable refusal. The audit category records
# the stage that refused it. Only the schema gate splits a code by keyword.
ARGUMENT_CATEGORY_BY_CODE: Final = MappingProxyType(
    {
        "invalid_metadata_name": ToolArgumentErrorCategory.MODEL_VALIDATION,
        "invalid_wire_envelope": ToolArgumentErrorCategory.WIRE_ENVELOPE,
        "wire_json_bounds": ToolArgumentErrorCategory.WIRE_JSON_BOUNDS,
        "wire_json_invalid": ToolArgumentErrorCategory.WIRE_JSON_INVALID,
        "wire_not_object": ToolArgumentErrorCategory.WIRE_NOT_OBJECT,
        "argument_canonicalization_failed": ToolArgumentErrorCategory.CANONICALIZATION,
        "model_validation": ToolArgumentErrorCategory.MODEL_VALIDATION,
        "prompt_budget": ToolArgumentErrorCategory.PROMPT_BUDGET,
        "semantic_rule": ToolArgumentErrorCategory.SEMANTIC_RULE,
        "discovery_only": ToolArgumentErrorCategory.DISCOVERY_ONLY,
        "duplicate_resolved_interpretation": ToolArgumentErrorCategory.DUPLICATE_RESOLVED_INTERPRETATION,
        "rate_cap_per_session_day": ToolArgumentErrorCategory.RATE_CAP_PER_SESSION_DAY,
        "rate_cap_per_term": ToolArgumentErrorCategory.RATE_CAP_PER_TERM,
        "tool_not_offered": ToolArgumentErrorCategory.TOOL_NOT_OFFERED,
    }
)
TOOL_ARGUMENT_ERROR_CODES: Final = frozenset({"schema_validation", *ARGUMENT_CATEGORY_BY_CODE})

REGISTERED_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {
        *_EMITTED_VALIDATION_ERROR_CODES,
        *_EMITTED_POLICY_AND_EXECUTION_ERROR_CODES,
        # Explicit admission for the codes derived by inline-blob validation.
        "missing_inline_blob_content",
        "oversized_inline_blob_content",
        "not_ready_inline_blob_content",
        "hash_mismatch_inline_blob_content",
        "malformed_inline_blob_content",
        *TOOL_ARGUMENT_ERROR_CODES,
        "unfilled_placeholder_option",
        # Plugin-policy rejections carry the unavailability reason as their code.
        *(reason.value for reason in PluginUnavailableReason),
        # The planner and audit readers also recognize the category vocabulary.
        *(category.value for category in ToolArgumentErrorCategory),
    }
)

# Retained names without a live emitting arm. Keep them registered for audit
# readers without promising a current diagnosis for them.
NON_EMITTING_REGISTERED_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {
        ComposerPlannerCode.DISCOVERY_NO_GAIN.value,  # Planner enum and reader only.
        "deferred_intent_claim",  # Planner information classifier only.
        "node_options_invalid",  # Exact-edit fallback cannot win over the patch handler's coded refusals.
        "surface_projection_unavailable",  # Registry only.
        "unfilled_placeholder_option",  # Plugin config validation reports this typed reason.
    }
)

# Opt-in factual diagnoses for exact requests. The response already has its
# own instance-specific detail and these diagnoses supply no inline recipe.
EXACT_VALIDATION_EXPLANATION_FACTS: Final = MappingProxyType(
    {
        # Planner, tool batch and advisor feedback.
        "terminal_call_not_alone": "A terminal pipeline proposal was batched with other tool calls. No call in that turn ran.",
        "advisor_signoff_blocked": "Required advisor sign-off has not been established for this pipeline.",
        "approval_batch_not_atomic": "An explicit-approval batch contains multiple calls for staging composition proposals.",
        "approval_proposal_pending": "A composition proposal is already awaiting explicit approval.",
        "argument_error": "The tool call's arguments did not meet a requirement for the requested operation.",
        "canonical_schema": "The proposed pipeline did not match the canonical authoring schema.",
        "inspect_after_uncheckpointed_mutation": "Prompt target inspection was requested after a mutation in the same tool batch, before the next checkpoint.",
        "interpretation_review_blocked": "An interpretation review was requested while runtime preflight still had errors. No review card was created.",
        "interpretation_review_orphaned": "A pending interpretation site has no matching review event the user can resolve.",
        "interpretation_review_pending": "An interpretation review still needs a user decision before execution.",
        "proof_repair_exhausted": "Source or graph proof still had blocking findings when the proof-repair budget was exhausted.",
        "proposal_blob_reference_malformed": "The proposal contains a malformed blob reference.",
        "proposal_resource_unavailable": "A resource required by the proposal could not be admitted.",
        "proposal_tool_not_eligible": "The stored proposal's tool is never staged for approval, so accepting it was refused and the proposal was rejected. Nothing ran.",
        "validation_error": "Validation rejected the proposed configuration. This umbrella code does not identify the failed rule.",
        # CompositionState graph and plugin contract validation.
        "coalesce_timeout_invalid": "When set, a coalesce timeout must be a finite positive number.",
        "contract_probe_deferred": "Checking this field contract requires file content. The check is deferred to runtime preflight.",
        "edge_route_mismatch": "The explicit sink edge disagrees with the runtime route declared by its source or node.",
        "failsink_chain": "An output named as a write-failure destination must itself use discard for write failures.",
        "failsink_ineligible_plugin": "The output named as a write-failure destination does not use an eligible failsink plugin.",
        "failsink_self_reference": "An output names itself as its write-failure destination.",
        "failsink_unknown_output": "The write-failure destination is not a configured output.",
        "fork_branch_declared_by_multiple_gates": "More than one gate declares the same fork branch name. The names must be globally unique.",
        "gate_fork_route_without_fork_to": "A gate route targets fork but the gate has no declared fork branches.",
        "gate_fork_to_empty": "The gate explicitly declares an empty fork_to list, which is not a valid fork declaration.",
        "gate_fork_to_without_fork_route": "A gate declares fork branches but none of its routes targets fork.",
        "gate_route_target_unknown": "A gate route points to neither a configured sink nor a known connection.",
        "gate_routes_empty": "The gate's routes mapping has no entries.",
        "source_still_referenced": "Repoint or remove every edge from the named source before clearing it.",
        "node_timeout_unsupported": "This node type does not accept timeout_seconds.",
        "pipeline_collection_cap_exceeded": "A pipeline collection or a gate route or branch list exceeds its runtime size limit.",
        "transform_missing_plugin": "The transform does not name a plugin. A transform requires its intended plugin in the plugin field.",
        "transform_string_input_field_type_incompatible": "A transform needs a string input field, but the upstream contract declares it as neither str nor any.",
        "transform_unexpected_condition": "A transform declares condition, which is not a transform field.",
        "transform_unexpected_routes": "A transform declares routes, which is not a transform field.",
        "value_transform_result_type_incompatible": "The value_transform expression result type conflicts with the declared type of its output field.",
        "web_scrape_auth_unavailable": "The node configures authenticated web_scrape, which is unavailable.",
        # Mutation, inspection, editing and blob tools.
        "blob_bound_delete": "The blob cannot be deleted because the current composition references it.",
        "blob_bound_update": "The blob cannot be updated in place because the current composition references it.",
        "blob_content_size_limit": "The requested blob content exceeds the read size limit.",
        "credential_material_rejected": "The operation refused content identified as disallowed credential material.",
        "duplicate_component_identity": "Changes-only inspection requires unique component identities, but the compared composition states do not meet that requirement.",
        "edit_too_large": "The combined old and replacement fragments exceed the exact-edit byte limit.",
        "edited_text_too_large": "Applying the exact edits would exceed the result text byte limit.",
        "empty_old": "An old substring in the exact-edit request is empty.",
        "inline_blob_field_path_invalid": "The inline blob binding did not meet the requirements for the selected option path or prompt field.",
        "inline_blob_id_invalid": "The inline blob selector did not meet the UUID format requirement.",
        "inline_blob_missing": "The inline blob was not found in the current session.",
        "inline_blob_not_ready": "The inline blob is not ready to bind.",
        "inline_blob_not_text": "The inline content binding requires a supported text file or text MIME type.",
        "inline_blob_session_required": "The inline blob operation requires session context.",
        "inspection_response_too_large": "The inspection response, including diagnostics, cannot fit within the response byte budget.",
        "interpretation_slot": "The selected prompt part is an interpretation slot, not editable prompt text.",
        "invalid_arguments": "The arguments were rejected by the exact-edit or prompt-target inspection contract.",
        "invalid_target_text": "The selected prompt text cannot be encoded as UTF-8 or exceeds the exact-edit target text byte limit.",
        "invalid_utf8": "An edit fragment cannot be represented as valid UTF-8.",
        "part_invalid": "The selected prompt part is not a valid prompt-part object.",
        "part_not_found": "The prompt has no structured parts or none at the selected index.",
        "prompt_template_parts_required": "The operation did not meet the structured-part requirements of the affected prompt.",
        "round_trip_unavailable": "The composition cannot be represented losslessly as set_pipeline arguments.",
        "substring_not_found": "An old substring matched no text at its edit step.",
        "substring_not_unique": "A single replacement matched the old substring at more than one location.",
        "target_changed": "The current composition revision is unavailable or does not match the submitted revision, or the target text hash does not match.",
        "unsupported_target": "The selected target is not an editable text field of an LLM prompt.",
        # Runtime preflight, session validation and deployment plugin policy.
        "aws_s3_source_profile_required": "This surface requires an operator-configured S3 source profile for the requested source.",
        "empty_pipeline": "Runtime validation received an empty pipeline.",
        "fabricated_secret": "A credential-bearing option contains text that was refused as a literal credential.",
        "hash_mismatch_inline_blob_content": "The inline blob content does not match the pinned hash.",
        "import_prompt_file_unverified": "The import could not verify a file-backed prompt binding.",
        "import_prompt_files_missing": "The export left out prompt files, and the import does not say what replaces them.",
        "interpretation_review_drift": "Interpretation review integrity could not be established. A reviewed value or its evidence is missing, invalid, or inconsistent.",
        "llm_base_url_not_allowed": "An explicit LLM base_url is not permitted for this pipeline under the provider endpoint policy.",
        "llm_tracing_not_allowed": "The author-supplied LLM tracing configuration is not permitted. Tracing is operator-controlled.",
        "malformed_inline_blob_content": "The inline content reference is malformed, or its file content cannot be decoded with the binding's encoding.",
        "missing_inline_blob_content": "The inline blob or its stored content was not found.",
        "missing_sink": "Runtime settings require a sink and none is configured.",
        "missing_source": "Runtime settings require a source and none is configured.",
        "not_ready_inline_blob_content": "The inline blob content was not ready or could not be read and verified for validation.",
        "oversized_inline_blob_content": "Inline blob content exceeds a per-binding or aggregate size limit.",
        "power_automate_origin_not_allowed": "Power Automate has no authorized destination origin configured.",
        "profile_alias_used_as_bucket": "A Textract document location uses an operator profile alias as its bucket name or bucket field.",
        "prompt_file_too_large": "The prompt file or requested save exceeds an applicable template, file or session storage limit.",
        "required_control_coverage": (
            "Validation could not establish that a required control covers the necessary paths and fields. " + REQUIRED_CONTROL_REPAIR
        ),
        "required_control_unavailable": "The deployment has no available implementation for a required control.",
        "resolved_pipeline_config_oversized": "The resolved pipeline configuration exceeds the rendered text size limit.",
        "runtime_preflight_failed": "Runtime preflight failed to complete and returned no validation result.",
        "runtime_plugin_instantiation_failed": "A configured step could not be constructed during runtime validation. The run is blocked until that step's configuration, a stored secret value it uses, or a deployment setting is corrected.",
        "runtime_plugin_placement_invalid": "A step's plugin cannot run in that step's node kind, or with its trigger or output mode. The message names the step and the plugin and states what the placement requires.",
        "runtime_preflight_not_run": "Runtime-equivalent preflight did not run, so this result does not establish execution readiness.",
        "secret_ref_outside_credential_option": "A secret reference sits outside every plugin's options, for example in a condition, a route, an edge or pipeline metadata, where it is never resolved.",
        "secret_ref_unaccounted": "A secret reference sits at an option position that neither the pipeline's author wrote nor the selected operator profile binds.",
        "secret_ref_unaddressable": "A secret reference is placed, or asked to be wired, where no wiring rule can name it: the whole options value, or under a key that is not text, contains a dot, or is spelled like a list position.",
        "source_data_contract_analysis_limit_exceeded": "Source data contract analysis exceeded its bounded proof budget.",
        "state_shape_materialization": "The composition could not be lowered to runtime YAML because of a missing or invalid node setting or an unknown node type.",
        "web_fetch_private_network_not_allowed": "An HTTP-fetch transform requests private-network access that web execution does not permit.",
        "web_fetch_resource_config_invalid": "An HTTP-fetch transform's resource options have an invalid shape or value type.",
        "web_fetch_resource_limit_exceeded": "An HTTP-fetch transform sets a resource limit above the fixed web-execution maximum.",
        "web_scrape_private_network_not_allowed": "The deployment does not allow authoring private-network access for web_scrape.",
        # Preview's bounded source proof.
        "aggregation_numeric_value_field_type_mismatch_against_source_schema": (
            "An observed-mode CSV source delivers text for the numeric value_field of a plugin, and a row that arrives with text fails there. "
            "Blocking means no row gets through. A warning allows the run but does not promise delivery."
        ),
        "csv_duplicate_headers": "The CSV header row or declared columns repeat an identical value before normalization.",
        "csv_fixed_schema_omits_observed_columns": "A fixed source schema omits observed fields and the configured validation failure route discards those rows.",
        "csv_source_blob_header_mismatch": "The bound CSV header has no matching column for a required field, and the source discards rows that fail validation.",
        "csv_source_field_resolution_error": (
            "The CSV source cannot read the configured header, mapping or schema. "
            "If the sample is too short to decode the header, preview reports the skipped check as information."
        ),
        "declared_input_type_mismatch_against_source_schema": (
            "A transform or output declares a concrete non-string type for a field that an observed-mode CSV source delivers as text, "
            "and a row that arrives with text fails there. "
            "Blocking means no row gets through. A warning allows the run but does not promise delivery."
        ),
        "gate_expression_preview_memory_exhaustion": "Evaluating the gate expression during source preview exhausted its memory budget.",
        "gate_expression_type_mismatch_against_source_schema": (
            "The gate condition can fail for observed CSV rows. Blocking means no row can get through the gate. "
            "Check the field name, type and route labels. A warning does not stop the run. Rows that fail at the gate leave through on_error."
        ),
        "gate_expression_unbounded_string_amplification": "The gate expression can amplify a source string without a provable bound.",
        "source_inspection_failed": "Preview could not complete a required source check. A limit on CSV type checks only gives an information message.",
        # Closed argument codes and their distinct audit category values.
        "schema_validation": "The tool arguments did not pass the tool's declared schema.",
        "invalid_metadata_name": "The metadata patch must supply a nonblank name when the name is present.",
        "invalid_wire_envelope": "The tool arguments do not use the required wrapper or empty-argument marker.",
        "argument_canonicalization_failed": "The supplied arguments could not be represented as canonical JSON.",
        ToolArgumentErrorCategory.CANONICALIZATION.value: "The tool arguments could not be represented as canonical JSON.",
        ToolArgumentErrorCategory.CREDENTIAL_MATERIAL.value: "The credential material check refused the tool arguments before the handler ran.",
        ToolArgumentErrorCategory.DISCOVERY_ONLY.value: "A discovery-only path was asked to run a tool it does not declare as read-only discovery.",
        ToolArgumentErrorCategory.DUPLICATE_RESOLVED_INTERPRETATION.value: "The requested interpretation already has a resolved review.",
        ToolArgumentErrorCategory.MISSING_REQUIRED_PATH.value: "The tool arguments omit a field or nested path required by the schema.",
        ToolArgumentErrorCategory.MODEL_VALIDATION.value: "The tool's typed argument model rejected the arguments, or cannot_complete was batched with other calls.",
        ToolArgumentErrorCategory.PROMPT_BUDGET.value: "The advisor request exceeded its prompt size budget.",
        ToolArgumentErrorCategory.RATE_CAP_PER_SESSION_DAY.value: "The session reached its daily interpretation request limit.",
        ToolArgumentErrorCategory.RATE_CAP_PER_TERM.value: "The term reached its interpretation request limit.",
        ToolArgumentErrorCategory.SCHEMA_BOUND.value: "The tool arguments failed a schema constraint outside the wire schema's supported keyword set.",
        ToolArgumentErrorCategory.SCHEMA_SHAPE.value: "The tool arguments failed a schema constraint that the wire schema can express.",
        ToolArgumentErrorCategory.SEMANTIC_RULE.value: "The tool arguments were not acceptable under a semantic rule for this operation.",
        ToolArgumentErrorCategory.TOOL_NOT_OFFERED.value: "The call names a tool that was not in the list sent with its request.",
        ToolArgumentErrorCategory.WIRE_ENVELOPE.value: "The tool-call argument envelope is malformed.",
        ToolArgumentErrorCategory.WIRE_JSON_BOUNDS.value: "The tool-call JSON exceeds a bounded decoder limit.",
        ToolArgumentErrorCategory.WIRE_JSON_INVALID.value: "The supplied tool-call argument text is not valid JSON.",
        ToolArgumentErrorCategory.WIRE_NOT_OBJECT.value: "The arguments decoded as JSON but not as an object.",
    }
)
