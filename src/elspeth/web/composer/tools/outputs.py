"""Composer outputs plane — output (sink-instance) mutation handlers."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from pydantic import BaseModel, ConfigDict
from pydantic import ValidationError as PydanticValidationError

from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.contracts.sink import FILE_SINK_PLUGIN_SLASH_TEXT
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.redaction import (
    PatchOutputOptionsArgumentsModel,
)
from elspeth.web.composer.state import (
    CompositionState,
    OutputSpec,
)
from elspeth.web.composer.tools._common import (
    _OUTPUT_OPTIONS_OWNERSHIP_SCHEMA_NOTE,
    _STEP_DESCRIPTION_DESCRIPTION,
    FailureRouteChoiceError,
    OmittedFailureRoute,
    ToolContext,
    ToolResult,
    _apply_merge_patch,
    _attach_post_call_hints,
    _mutation_result,
    _path_policy_refusal_message,
    _plugin_selection_violation,
    _post_mutation_invariant_error,
    _prevalidate_sink,
    _saved_graph_credential_wiring_contract_failure,
    _saved_graph_plugin_policy_failure,
    _saved_graph_rejection_result,
    _validate_mutation_arguments,
    _validate_sink_path,
    resolve_failure_route_choice,
    supplied_failure_route,
    validate_composer_file_sink_collision_policy,
)
from elspeth.web.composer.tools.declarations import (
    ToolDeclaration,
    ToolKind,
)
from elspeth.web.provider_config_policy import web_aws_s3_endpoint_url_policy_error


class _SetOutputArgumentsModel(BaseModel):
    sink_name: str
    plugin: str
    options: dict[str, Any]
    on_write_failure: str | None = None
    description: str | None = None

    model_config = ConfigDict(extra="forbid")


class _RemoveOutputArgumentsModel(BaseModel):
    sink_name: str

    model_config = ConfigDict(extra="forbid")


def _handle_set_output(
    arguments: dict[str, Any],
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    validated = _validate_mutation_arguments(_SetOutputArgumentsModel, arguments, "set_output arguments")
    return _execute_set_output(validated, state, context)


_SET_OUTPUT_DECLARATION = ToolDeclaration(
    name="set_output",
    handler=_handle_set_output,
    kind=ToolKind.MUTATION,
    description="Add or replace a pipeline output (sink).",
    json_schema={
        "type": "object",
        "properties": {
            "sink_name": {
                "type": "string",
                "description": (
                    "Sink name: BOTH the sink's identifier (used by patch_output_options/"
                    "remove_output) AND the connection-name the sink consumes. Something upstream must send rows "
                    "to it: a source's `on_success` or `on_validation_failure`, a step's `on_success`, `on_error`, "
                    "`routes` or `fork_to`, or another output's `on_write_failure`. It need not match any node id."
                ),
            },
            "plugin": {"type": "string", "description": "Sink plugin name (e.g. 'csv', 'json')."},
            "options": {
                "type": "object",
                "description": (
                    f"Plugin-specific config. For {FILE_SINK_PLUGIN_SLASH_TEXT} file sinks in runnable web pipelines, "
                    "include path, schema, and explicit collision_policy. Sink schema.fields and custom header keys use the carried row names, normally normalized source headers or mapping targets."
                    + _OUTPUT_OPTIONS_OWNERSHIP_SCHEMA_NOTE
                ),
            },
            "on_write_failure": {
                "type": ["string", "null"],
                "description": "Explicit non-empty write-failure choice required for new sinks: 'discard' records the drop; an eligible sink name diverts failed rows. Omit only to preserve this existing sink's choice. Null/empty is invalid.",
            },
            "description": {
                "type": ["string", "null"],
                "description": _STEP_DESCRIPTION_DESCRIPTION,
            },
        },
        "required": ["sink_name", "plugin", "options"],
        "additionalProperties": False,
    },
    augments_on_failure=True,
)


def _handle_remove_output(
    arguments: dict[str, Any],
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    return _execute_remove_output(arguments, state, context)


_REMOVE_OUTPUT_DECLARATION = ToolDeclaration(
    name="remove_output",
    handler=_handle_remove_output,
    kind=ToolKind.MUTATION,
    description="Remove a pipeline output (sink) by name.",
    json_schema={
        "type": "object",
        "properties": {
            "sink_name": {"type": "string", "description": "Sink name to remove."},
        },
        "required": ["sink_name"],
        "additionalProperties": False,
    },
)


def _execute_set_output(
    validated: _SetOutputArgumentsModel,
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Add or replace a pipeline output (sink)."""
    existing = next((output for output in state.outputs if output.name == validated.sink_name), None)
    try:
        on_write_failure = resolve_failure_route_choice(
            supplied_failure_route(validated.on_write_failure)
            if "on_write_failure" in validated.model_fields_set
            else OmittedFailureRoute(previous=existing.on_write_failure if existing is not None else None),
            field="on_write_failure",
        ).value
    except FailureRouteChoiceError as exc:
        return _saved_graph_rejection_result(
            state, str(exc), error_code="failure_route_required", rejected_component=f"output:{validated.sink_name}"
        )
    plugin = validated.plugin
    sink_options = validated.options
    endpoint_policy_error = web_aws_s3_endpoint_url_policy_error(plugin, sink_options)
    if endpoint_policy_error is not None:
        return _saved_graph_rejection_result(
            state, endpoint_policy_error, error_code="aws_s3_endpoint_url_not_allowed", rejected_component=f"output:{validated.sink_name}"
        )
    plugin_error = _plugin_selection_violation(context, "sink", plugin)
    if plugin_error is not None:
        return _saved_graph_plugin_policy_failure(
            state, plugin_error, component=f"output:{validated.sink_name}", rejected_component=f"output:{validated.sink_name}"
        )
    context.catalog.get_schema("sink", plugin)

    # S2: Validate sink path allowlist (mirrors source path check)
    credential_error = _saved_graph_credential_wiring_contract_failure(
        state,
        component_id=validated.sink_name,
        component_type="output",
        plugin_type="sink",
        plugin_name=plugin,
        options=sink_options,
    )
    if credential_error is not None:
        return credential_error
    path_error = _validate_sink_path(
        sink_options,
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
                "Output path options (path, file or persist_directory) must use this session's permitted destinations. "
                "Use an authorized session-local output path.",
            ),
            error_code="sink_path_policy_invalid",
            rejected_component=f"output:{validated.sink_name}",
        )

    prevalidation_error = _prevalidate_sink(plugin, sink_options)
    if prevalidation_error is not None:
        return _saved_graph_rejection_result(
            state,
            prevalidation_error,
            error_code="plugin_options_invalid",
            plugin_identity=("sink", plugin),
            rejected_component=f"output:{validated.sink_name}",
        )
    collision_error = validate_composer_file_sink_collision_policy(
        plugin,
        sink_options,
        require_explicit=context.data_dir is not None,
    )
    if collision_error is not None:
        return _saved_graph_rejection_result(
            state, collision_error, error_code="file_sink_write_policy_invalid", rejected_component=f"output:{validated.sink_name}"
        )

    output = OutputSpec(
        name=validated.sink_name,
        plugin=plugin,
        options=sink_options,
        on_write_failure=on_write_failure,
        description=validated.description,
    )
    new_state = state.with_output(output)
    invariant_error = _post_mutation_invariant_error(new_state)
    if invariant_error is not None:
        message, error_code = invariant_error
        return _saved_graph_rejection_result(state, message, error_code=error_code, rejected_component=None)
    return _mutation_result(new_state, (validated.sink_name,))


def _execute_remove_output(
    args: dict[str, Any],
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Remove a pipeline output (sink) by name."""
    del context  # unused; signature uniformity with the other handlers.
    validated = _validate_mutation_arguments(_RemoveOutputArgumentsModel, args, "remove_output arguments")
    sink_name = validated.sink_name
    new_state = state.without_output(sink_name)
    if new_state is None:
        return _saved_graph_rejection_result(
            state, f"Output '{sink_name}' not found.", error_code="output_not_found", rejected_component=f"output:{sink_name}"
        )
    return _mutation_result(new_state, (sink_name,))


def _execute_patch_output_options(
    args: dict[str, Any],
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    """Apply a merge-patch to an output's plugin options.

    Tier-3 boundary: ``args`` is an LLM-supplied dict.  Validated via the
    Pydantic redaction-bearing model :class:`PatchOutputOptionsArgumentsModel`
    (the single source of truth for the argument schema — supersedes the
    deleted ``_TOOL_REQUIRED_PATHS["patch_output_options"]`` entry in
    ``service.py``, rev-3 N7 / rev-4 M1).

    On :class:`pydantic.ValidationError` the handler re-raises as
    :class:`ToolArgumentError` so the compose loop's ARG_ERROR routing at
    ``service.py:2480`` receives the right exception class.
    """
    try:
        validated = PatchOutputOptionsArgumentsModel.model_validate(args)
    except PydanticValidationError as exc:
        raise ToolArgumentError(
            argument="patch_output_options arguments",
            expected="object conforming to PatchOutputOptionsArgumentsModel",
            actual_type=type(exc).__name__,
            category=ToolArgumentErrorCategory.MODEL_VALIDATION,
        ) from exc
    sink_name = validated.sink_name
    patch = validated.patch
    current = next((o for o in state.outputs if o.name == sink_name), None)
    if current is None:
        return _saved_graph_rejection_result(
            state, f"Output '{sink_name}' not found.", error_code="output_not_found", rejected_component=f"output:{sink_name}"
        )
    # State-held plugin: resolve it through the request's policy view before
    # prevalidation stamps it (see _execute_patch_source_options).
    plugin_error = _plugin_selection_violation(context, "sink", current.plugin)
    if plugin_error is not None:
        return _saved_graph_plugin_policy_failure(
            state, plugin_error, component=f"output:{sink_name}", rejected_component=f"output:{sink_name}"
        )
    context.catalog.get_schema("sink", current.plugin)
    new_options = _apply_merge_patch(current.options, patch)
    endpoint_policy_error = web_aws_s3_endpoint_url_policy_error(current.plugin, new_options)
    if endpoint_policy_error is not None:
        return _saved_graph_rejection_result(
            state, endpoint_policy_error, error_code="aws_s3_endpoint_url_not_allowed", rejected_component=f"output:{sink_name}"
        )
    credential_error = _saved_graph_credential_wiring_contract_failure(
        state,
        component_id=sink_name,
        component_type="output",
        plugin_type="sink",
        plugin_name=current.plugin,
        options=new_options,
    )
    if credential_error is not None:
        return credential_error

    # S2: Validate patched sink paths against allowlist
    path_error = _validate_sink_path(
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
                "Output path options (path, file or persist_directory) must use this session's permitted destinations. "
                "Use an authorized session-local output path.",
            ),
            error_code="sink_path_policy_invalid",
            rejected_component=f"output:{sink_name}",
        )

    prevalidation_error = _prevalidate_sink(current.plugin, new_options)
    if prevalidation_error is not None:
        return _saved_graph_rejection_result(
            state,
            prevalidation_error,
            error_code="plugin_options_invalid",
            plugin_identity=("sink", current.plugin),
            rejected_component=f"output:{sink_name}",
        )
    collision_error = validate_composer_file_sink_collision_policy(
        current.plugin,
        new_options,
        require_explicit=context.data_dir is not None,
    )
    if collision_error is not None:
        return _saved_graph_rejection_result(
            state, collision_error, error_code="file_sink_write_policy_invalid", rejected_component=f"output:{sink_name}"
        )

    new_output = replace(current, options=new_options)
    new_state = state.with_output(new_output)
    return _mutation_result(new_state, (sink_name,))


def _handle_patch_output_options(
    arguments: dict[str, Any],
    state: CompositionState,
    context: ToolContext,
) -> ToolResult:
    # _execute_patch_output_options validates arguments via the Pydantic model
    # and re-raises as ToolArgumentError; PydanticValidationError cannot
    # escape into this caller. Re-validation on the success branch is
    # deterministic by the same model.
    result = _execute_patch_output_options(arguments, state, context)
    if not result.success:
        return result
    validated = PatchOutputOptionsArgumentsModel.model_validate(arguments)
    sink_name = validated.sink_name
    output = next((o for o in result.updated_state.outputs if o.name == sink_name), None)
    # Offensive programming: _execute_patch_output_options succeeded above, so
    # the output it just upserted MUST be on the post-mutation state. Absence
    # here would be a bug in _execute_patch_output_options' state-update path
    # (or in CompositionState.with_output), not a recoverable runtime branch.
    if output is None:
        raise AssertionError(
            f"_execute_patch_output_options succeeded for output '{sink_name}' but "
            "the post-mutation state does not contain it — invariant violation."
        )
    # Hints speak only about the option keys this patch touched. The
    # write-failure choice is a field of the output beside ``options``, not an
    # option key; the plugin hint reads it from the snapshot.
    return _attach_post_call_hints(
        result,
        context.catalog,
        plugin_type="sink",
        tool_name="patch_output_options",
        plugin_name=output.plugin,
        config_snapshot={
            **{key: output.options[key] for key in validated.patch if key in output.options},
            "on_write_failure": output.on_write_failure,
        },
    )


_PATCH_OUTPUT_OPTIONS_DECLARATION = ToolDeclaration(
    name="patch_output_options",
    handler=_handle_patch_output_options,
    kind=ToolKind.MUTATION,
    description="Apply a shallow merge-patch to an output's options. "
    "Keys in the patch overwrite existing keys. "
    "Keys set to null are deleted. Missing keys are unchanged.",
    json_schema={
        "type": "object",
        "properties": {
            "sink_name": {
                "type": "string",
                "description": "Name of the output (sink) to patch.",
            },
            "patch": {
                "type": "object",
                "description": "Merge-patch to apply to output options." + _OUTPUT_OPTIONS_OWNERSHIP_SCHEMA_NOTE,
            },
        },
        "required": ["sink_name", "patch"],
        "additionalProperties": False,
    },
    augments_on_failure=True,
)


TOOLS_IN_MODULE: tuple[ToolDeclaration, ...] = (
    _SET_OUTPUT_DECLARATION,
    _REMOVE_OUTPUT_DECLARATION,
    _PATCH_OUTPUT_OPTIONS_DECLARATION,
)
"""Every tool declared in this module, in stable order.

``_dispatch.py`` aggregates this tuple alongside every other plane's
TOOLS_IN_MODULE to build the registered-tool universe."""
