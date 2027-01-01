"""Provider-authored terminal recovery controls, separate from graph mutation dispatch."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Literal

from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_provider_request import FunctionTool, SentToolFunction
from elspeth.web.composer._compose_loop_carriers import UnusableModelResponse
from elspeth.web.composer.bounded_json import JsonBoundaryError, bounded_tool_arguments
from elspeth.web.composer.graph_recovery import GraphRecoveryContext, GraphRecoveryIntent
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.tool_error_payloads import arg_error_payload
from elspeth.web.composer.tools._common import _validate_mutation_arguments
from elspeth.web.composer.tools._dispatch import require_arguments_conform_to_schema
from elspeth.web.credential_guard import require_no_credential_material

if TYPE_CHECKING:
    from elspeth.web.composer._compose_loop_carriers import _AdmittedToolBatch

RECOVERY_TOOL_NAMES = frozenset({"handoff_to_user", "restore_parked_graph"})


class HandoffArguments(BaseModel):
    """A terminal request, never an assertion that recovery already succeeded."""

    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["park", "reset_to_turn_start", "reset_to_safe_checkpoint"]
    message: str = Field(min_length=1, max_length=16000)


class RestoreArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    park_id: str = Field(min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=16000)


def recovery_tool_definitions(dialect: ToolContractDialect) -> list[FunctionTool]:
    """Fresh function schemas; every property is required for strict transports."""
    result: list[FunctionTool] = []
    for name, model, description in (
        (
            "handoff_to_user",
            HandoffArguments,
            "Use alone to end this turn and talk to the user. Park keeps the visible draft. "
            "reset_to_turn_start restores the starting graph or an empty draft if none was saved. reset_to_safe_checkpoint opens an editable checkpoint "
            "or an empty draft if none exists. Resets keep decisions owed and need not save the broken draft. "
            "Saving a new draft version closes a pending pipeline proposal without approval. "
            "Wait for the server receipt before claiming success.",
        ),
        (
            "restore_parked_graph",
            RestoreArguments,
            "Use alone to restore the advertised draft and end this turn with your message. "
            "Restoring a draft closes a pending pipeline proposal without approval. "
            "Match decisions owed, pending review sites, source contract demands and ordered sources and nodes except their descriptions. This neither approves a run nor undoes external effects.",
        ),
    ):
        schema = model.model_json_schema()
        # Length limits are enforced at admission. The strict grammar subset
        # does not consistently support these keywords across transports.
        for property_schema in schema["properties"].values():
            if "minLength" in property_schema:
                del property_schema["minLength"]
            if "maxLength" in property_schema:
                del property_schema["maxLength"]
        function: SentToolFunction = {"name": name, "description": description, "parameters": schema}
        if dialect is ToolContractDialect.OPENAI_STRICT:
            function["strict"] = True
        result.append({"type": "function", "function": function})
    return result


_VALIDATORS = {
    "handoff_to_user": Draft202012Validator(HandoffArguments.model_json_schema()),
    "restore_parked_graph": Draft202012Validator(RestoreArguments.model_json_schema()),
}


def _admit[M: BaseModel](name: str, model: type[M], arguments: JsonValue) -> M:
    try:
        require_arguments_conform_to_schema(name, _VALIDATORS[name], arguments)
        return _validate_mutation_arguments(model, arguments, f"{name} arguments")
    except ToolArgumentError as exc:
        raise UnusableModelResponse(json.dumps(arg_error_payload(exc, name))) from exc


def parse_recovery_tool_call(name: str, arguments: JsonValue, tool_call_id: str) -> GraphRecoveryIntent | None:
    """Validate external arguments before constructing the owned request."""
    if name == "handoff_to_user":
        handoff = _admit(name, HandoffArguments, arguments)
        if not handoff.message.strip():
            raise UnusableModelResponse(f"{name} needs a message that is not blank")
        require_no_credential_material(handoff.message, (), surface="composer_recovery_reply")
        return GraphRecoveryIntent(handoff.action, handoff.message, None, tool_call_id)
    if name == "restore_parked_graph":
        restore = _admit(name, RestoreArguments, arguments)
        if not restore.message.strip() or not restore.park_id.strip():
            raise UnusableModelResponse(f"{name} needs a message and a park_id that are not blank")
        require_no_credential_material(restore.message, (), surface="composer_recovery_reply")
        return GraphRecoveryIntent("restore_parked_graph", restore.message, restore.park_id, tool_call_id)
    return None


def parse_recovery_tool_batch(batch: _AdmittedToolBatch) -> GraphRecoveryIntent | None:
    """Reject mixed control batches before any mutation or discovery effect."""
    call = next((call for call in batch.calls if call.function.name in RECOVERY_TOOL_NAMES), None)
    if call is None:
        return None
    name = call.function.name
    if len(batch.calls) != 1:
        raise UnusableModelResponse(f"{name} must be the only tool call in its response")
    try:
        arguments = bounded_tool_arguments(call.function.arguments, label=f"{name} arguments")
    except (ValueError, JsonBoundaryError) as exc:
        raise UnusableModelResponse(f"{name} arguments are not valid JSON within the size and nesting limits") from exc
    return parse_recovery_tool_call(name, arguments, call.id)


def recovery_context_message(context: GraphRecoveryContext) -> str:
    """Only scalar, server-owned identities enter the provider recovery context."""
    return json.dumps(
        {
            "turn_start_state_id": context.turn_start_state_id,
            "turn_start_version": context.turn_start_version,
            "current_state_id": context.current_state_id,
            "current_version": context.current_version,
            "malformed_head": False,
            "parked_graphs": [
                {"park_id": park.park_id, "state_id": park.state_id, "version": park.version} for park in context.parked_graphs
            ],
        },
        sort_keys=True,
    )
