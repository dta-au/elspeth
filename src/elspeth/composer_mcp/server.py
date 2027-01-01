"""MCP server for ELSPETH pipeline composition.

Exposes discovery and mutation tools from the web composer, plus
session management tools, over the MCP protocol. Blob and secret
tools are excluded (no session database or secret service in CLI mode).

Layer: L3 (application). Imports from L0 (contracts), L3 (web.composer,
web.catalog, composer_mcp.session).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal, NotRequired, TypedDict

from jsonschema import Draft202012Validator
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool
from pydantic import BaseModel, JsonValue

from elspeth.composer_mcp.audit import JsonlEventRecorder
from elspeth.composer_mcp.session import (
    DamagedSessionError,
    InvalidSessionIdError,
    SessionCheckout,
    SessionCheckoutMismatchError,
    SessionListingRow,
    SessionManager,
    SessionNotFoundError,
    _validate_session_id,
)
from elspeth.composer_mcp.session_tools import SESSION_TOOL_DEFS as _SESSION_TOOL_DEFS
from elspeth.composer_mcp.session_tools import SESSION_TOOL_MODELS, NewSessionArguments, SessionSelectorArguments
from elspeth.composer_mcp.session_tools import SESSION_TOOL_NAMES as _SESSION_TOOL_NAMES
from elspeth.contracts.composer_audit import (
    CanonicalArguments,
    ComposerArgErrorPayload,
    ComposerToolInvocation,
    ComposerToolRecorder,
    ComposerToolStatus,
    ToolArgumentErrorCategory,
)
from elspeth.contracts.composer_paths import McpConfiguredRootAuthority
from elspeth.contracts.composer_provider_request import ToolDefinition
from elspeth.contracts.composer_result_origin import ToolResultVariant
from elspeth.contracts.composer_state import CompositionStatePayload
from elspeth.contracts.errors import AuditIntegrityError, carries_audit_integrity_failure, is_confined_to_session_state
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.secrets import DeferredSecretValueValidation
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.web.async_workers import run_sync_in_worker
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.catalog.protocol import CatalogService
from elspeth.web.composer import yaml_generator
from elspeth.web.composer.audit import CREDENTIAL_REFUSAL_ERROR_MESSAGE, canonical_arguments
from elspeth.web.composer.bounded_json import JsonBoundaryError
from elspeth.web.composer.discovery_response import PLUGIN_DISCOVERY_RESPONSE_CONTRACTS, admit_discovery_result
from elspeth.web.composer.intercepted_tools import require_owned_tools
from elspeth.web.composer.pipeline_proposal import composition_content_hash
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.recorded_call import recorded_call
from elspeth.web.composer.redaction import redact_source_storage_path, safe_arg_error_class
from elspeth.web.composer.state import CompositionState, EdgeContractDict, PipelineMetadata, ValidationEntryDict
from elspeth.web.composer.tool_admission import AdmissionCapture
from elspeth.web.composer.tool_error_payloads import (
    arg_error_arguments,
    arg_error_payload,
    argument_refusal_body,
)
from elspeth.web.composer.tools import (
    _DISCOVERY_TOOLS,
    _MUTATION_TOOLS,
    RuntimePreflight,
    execute_tool,
    get_tool_definitions,
    validate_composer_file_sink_collision_policy,
)
from elspeth.web.composer.tools._common import _validate_mutation_arguments
from elspeth.web.composer.tools._dispatch import _validate_tool_arguments, require_arguments_conform_to_schema
from elspeth.web.composer.tools._registry import response_contract_for
from elspeth.web.composer.yaml_generator import (
    generate_public_composition_dict,
    generate_public_yaml,
)
from elspeth.web.credential_guard import CredentialMaterialRefused, require_no_credential_material_for_tool
from elspeth.web.execution.preflight import runtime_preflight_settings_hash
from elspeth.web.execution.runtime_preflight import (
    RuntimePreflightCoordinator,
    RuntimePreflightFailure,
    RuntimePreflightKey,
)
from elspeth.web.execution.schemas import ValidationResult
from elspeth.web.execution.validation import validate_pipeline
from elspeth.web.interpretation_state import open_decisions, with_card_advisories
from elspeth.web.paths import require_mcp_root_context
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot

if TYPE_CHECKING:
    from elspeth.contracts.plugin_semantics import SemanticEdgeContract
    from elspeth.web.composer.state import EdgeContract, ValidationSummary

__all__ = ["create_server", "main"]

logger = logging.getLogger(__name__)


def _recorded_mcp_arguments(name: str, arguments: dict[str, JsonValue]) -> CanonicalArguments:
    """Project one call before the local MCP record keeps it."""
    recordable, _reasons = recorded_call(name, arguments)
    if type(recordable) is not dict:
        raise AuditIntegrityError("MCP call record projection lost its argument object")
    return canonical_arguments(name, recordable)


class _SemanticEdgeContractPayload(TypedDict):
    from_id: str
    to_id: str
    consumer_plugin: str
    producer_plugin: str | None
    producer_field: str
    consumer_field: str
    outcome: str
    requirement_code: str


class _ValidationPayload(TypedDict):
    """The MCP session-tool error payload's validation block.

    Entries and edge contracts are the composer state module's own wire
    dicts (``ValidationEntry.to_dict()`` / ``EdgeContract.to_dict()``), not
    mirrors of them (elspeth-e405ad7cd2, systems ledger #41/#42). This block
    is deliberately NARROWER than ``ToolResult.to_dict()["validation"]``: it
    carries no ``graph_repair_suggestions``, which are computed from the
    envelope's own validation at serialization time (#43).
    """

    is_valid: bool
    errors: list[ValidationEntryDict]
    warnings: list[ValidationEntryDict]
    suggestions: list[ValidationEntryDict]
    edge_contracts: list[EdgeContractDict]
    semantic_contracts: list[_SemanticEdgeContractPayload]


class _SessionPayload(TypedDict):
    session_id: str


class _NewSessionPayload(TypedDict):
    session_id: str
    name: str


class _SessionListPayload(TypedDict):
    sessions: list[SessionListingRow]


class NewSessionResponse(TypedDict):
    success: bool
    data: _NewSessionPayload
    state: CompositionStatePayload


class SaveSessionResponse(TypedDict):
    success: bool
    data: _SessionPayload
    state: CompositionStatePayload


class SessionCheckoutMismatchResponse(TypedDict):
    """The refusal to save a session that is not the one in use. It carries no state."""

    success: bool
    error: str
    code: str
    requested_session_id: str
    active_session_id: str | None


class LoadSessionResponse(TypedDict):
    success: Literal[True]
    data: _SessionPayload
    state: CompositionStatePayload


class SessionNotFoundResponse(TypedDict):
    success: Literal[False]
    error: str


class DeleteSessionResponse(TypedDict):
    success: Literal[True]
    data: _SessionPayload


class ListSessionsResponse(TypedDict):
    success: bool
    data: _SessionListPayload


class GenerateYamlResponse(TypedDict):
    """The YAML text as ``data``, or ``error`` with the validation block when validation is the reason."""

    success: bool
    data: NotRequired[str]
    open_decisions: NotRequired[list[str]]
    error: NotRequired[str]
    validation: NotRequired[_ValidationPayload]
    state: CompositionStatePayload


type SessionToolResponse = (
    NewSessionResponse
    | SaveSessionResponse
    | LoadSessionResponse
    | SessionNotFoundResponse
    | DeleteSessionResponse
    | ListSessionsResponse
    | GenerateYamlResponse
)

# Every answer a session tool gives once its arguments are admitted.
SESSION_TOOL_RESPONSES: Final[Mapping[str, tuple[type, ...]]] = MappingProxyType(
    {
        "new_session": (NewSessionResponse,),
        "save_session": (SaveSessionResponse, SessionCheckoutMismatchResponse),
        "load_session": (LoadSessionResponse, SessionNotFoundResponse),
        "list_sessions": (ListSessionsResponse,),
        "delete_session": (DeleteSessionResponse, SessionNotFoundResponse),
        "generate_yaml": (GenerateYamlResponse,),
    }
)


# Composer tools exposed via MCP (excludes blob and secret tools).
_COMPOSER_TOOL_NAMES: frozenset[str] = frozenset(_DISCOVERY_TOOLS) | frozenset(_MUTATION_TOOLS)


# The closed-root schema each session tool advertises is also the one that
# admits its calls (``_dispatch_tool``), as the registry schema does for the
# composer tools. Checked against the metaschema once, at import.
def _session_tool_validators() -> dict[str, Draft202012Validator]:
    validators: dict[str, Draft202012Validator] = {}
    for definition in _SESSION_TOOL_DEFS:
        Draft202012Validator.check_schema(definition["parameters"])
        validators[definition["name"]] = Draft202012Validator(definition["parameters"])
    return validators


_SESSION_TOOL_VALIDATOR_BY_NAME: dict[str, Draft202012Validator] = _session_tool_validators()


def _build_tool_defs() -> list[ToolDefinition]:
    """Build the combined list of tool definitions for MCP registration.

    Filters the web composer tool definitions to only include discovery
    and mutation tools (excluding blob and secret tools), then appends
    the session management tools.

    Returns:
        The tool definitions in registration order.
    """
    composer_defs = [d for d in get_tool_definitions() if d["name"] in _COMPOSER_TOOL_NAMES]
    tool_defs = [*composer_defs, *(definition.copy() for definition in _SESSION_TOOL_DEFS)]
    require_owned_tools("mcp", (definition["name"] for definition in tool_defs))
    return tool_defs


def _ensure_serializable(obj: Any) -> Any:
    """Recursively convert Pydantic models and other non-serializable types to plain dicts/lists."""
    if isinstance(obj, BaseModel):
        return obj.model_dump()
    if isinstance(obj, dict):
        return {k: _ensure_serializable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_ensure_serializable(item) for item in obj]
    return obj


def _state_file_sink_collision_control_error(state: CompositionState) -> str | None:
    """Return an MCP control error for any file sink missing collision policy."""
    for output in state.outputs:
        error = validate_composer_file_sink_collision_policy(
            output.plugin,
            deep_thaw(output.options),
            require_explicit=True,
        )
        if error is not None:
            return f"Output '{output.name}': {error}"
    return None


McpRuntimePreflight = Callable[[CompositionState], Awaitable[ValidationResult]]
SessionScopeProvider = Callable[[], str]


class _McpClientSafeToolError(Exception):
    """Exception text intentionally safe for MCP transport error framing."""


class _DeletionAuditError(_McpClientSafeToolError):
    """The session is gone but its deletion record is unconfirmed."""


_INTEGRITY_STOP = "Audit integrity failure. Inspect the session and audit records before restarting the Composer server."


# These tools act on a session named by the call, or on none. They stay
# available while the working session is refused as damaged.
_TOOLS_WITHOUT_WORKING_SESSION: frozenset[str] = frozenset({"new_session", "load_session", "list_sessions", "delete_session"})


def _mcp_client_safe_tool_error(exc: Exception) -> _McpClientSafeToolError:
    return _McpClientSafeToolError(f"Tool error: {type(exc).__name__}")


async def _mcp_preview_runtime_preflight(
    state: CompositionState,
    *,
    coordinator: RuntimePreflightCoordinator,
    session_scope: str,
    settings_hash: str,
    timeout_seconds: float,
    run_preflight: McpRuntimePreflight,
) -> ValidationResult:
    key = RuntimePreflightKey(
        session_scope=session_scope,
        state_version=state.version,
        state_content_hash=composition_content_hash(state),
        settings_hash=settings_hash,
    )

    async def worker() -> ValidationResult:
        return await run_preflight(state)

    # The budget is per caller; the coordinator keeps the preflight admitted
    # until it actually finishes (elspeth-5269b43bca).
    entry = await coordinator.run(key, worker, timeout=timeout_seconds)
    if isinstance(entry, RuntimePreflightFailure):
        raise entry.original_exc
    return entry


def _dispatch_tool(
    tool_name: str,
    arguments: dict[str, Any],
    state: CompositionState,
    catalog: CatalogService,
    scratch_dir: Path,
    baseline: CompositionState | None = None,
    runtime_preflight: RuntimePreflight | None = None,
    session_manager: SessionManager | None = None,
    session_checkout_ref: list[SessionCheckout | None] | None = None,
    mcp_root_authority: McpConfiguredRootAuthority | None = None,
    *,
    arguments_admitted: bool = False,
    working_revision: str | None = None,
    result_sink: list[ToolResultVariant] | None = None,
) -> dict[str, Any]:
    """Dispatch a tool call and return a result dict.

    Session tools are handled locally. Composer tools delegate to
    ``execute_tool()``. Unknown tools return a failure dict.

    The result always has ``success``. Only calls about the working
    composition return its serialized ``state``.
    """
    if not arguments_admitted:
        require_no_credential_material_for_tool(tool_name, arguments, surface="composer_mcp_tool_arguments")
    if tool_name in _SESSION_TOOL_NAMES:
        require_arguments_conform_to_schema(tool_name, _SESSION_TOOL_VALIDATOR_BY_NAME[tool_name], arguments)
        if session_manager is None or session_checkout_ref is None:
            raise RuntimeError("session dispatch requires server-owned persistence authority")
        return dict(_dispatch_session_tool(tool_name, arguments, state, session_manager, session_checkout_ref))

    if tool_name in _COMPOSER_TOOL_NAMES:
        argument_error = _validate_tool_arguments(tool_name, arguments, state, raise_on_error=True)
        assert argument_error is None
        plugin_snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
        policy_catalog = PolicyCatalogView.for_trained_operator(catalog, plugin_snapshot)
        result = execute_tool(
            tool_name,
            ReceivedToolArguments(arguments),
            state,
            policy_catalog,
            plugin_snapshot=plugin_snapshot,
            data_dir=None,
            baseline=baseline,
            runtime_preflight=runtime_preflight,
            validate_arguments=True,
            require_data_dir_for_paths=True,
            require_explicit_file_sink_policy=True,
            mcp_root_authority=mcp_root_authority,
            current_state_id=working_revision if tool_name in ("inspect_prompt_targets", "change_substring") else None,
            raise_schema_argument_errors=True,
            # This transport has no approval step and its record keeps the received
            # arguments, so nothing compares or stores the admitted operation.
            admission=AdmissionCapture.for_call(
                tool_name, state, session_scope="composer-mcp", plugin_snapshot=plugin_snapshot, baseline=baseline
            ),
        )
        if tool_name == "preview_pipeline" and result.success:
            validation = with_card_advisories(state, result.validation)
            if validation is not result.validation:
                result = replace(result, validation=validation)
        if result_sink is not None:
            result_sink.append(ToolResultVariant.COMPLETED)
        # Inventory contracts omit catalog hints. Detail contracts retain
        # requirements until projection against MCP's advertised tools.
        if response_contract_for(tool_name) in PLUGIN_DISCOVERY_RESPONSE_CONTRACTS:
            response = dict(admit_discovery_result(tool_name, result).to_dict())
        else:
            response = dict(result.to_dict())
            if "data" in response:
                response["data"] = _ensure_serializable(response["data"])
        # MCP adds its own state field to the Composer envelope.
        response["state"] = result.updated_state.to_dict()
        return response

    return {
        "success": False,
        "error": f"Unknown tool: {tool_name}",
        "state": state.to_dict(),
    }


def _edge_contract_to_payload(contract: EdgeContract) -> EdgeContractDict:
    """Serialize an edge contract without leaking a dict[str, Any] return."""
    payload = contract.to_dict()
    return {
        "from": payload["from"],
        "to": payload["to"],
        "producer_guarantees": payload["producer_guarantees"],
        "consumer_requires": payload["consumer_requires"],
        "missing_fields": payload["missing_fields"],
        "satisfied": payload["satisfied"],
    }


def _semantic_edge_contract_to_payload(
    contract: SemanticEdgeContract,
) -> _SemanticEdgeContractPayload:
    """Serialize a SemanticEdgeContract for MCP. Field names + enum values only.

    SemanticEdgeContract intentionally has no .to_dict() method —
    serialization happens at consumption sites (HTTP, MCP, tools) so
    L0 stays free of JSON-encoding concerns. The keys here mirror
    the Pydantic SemanticEdgeContractResponse used by /validate.
    """
    return {
        "from_id": contract.from_id,
        "to_id": contract.to_id,
        "consumer_plugin": contract.consumer_plugin,
        "producer_plugin": contract.producer_plugin,
        "producer_field": contract.producer_field,
        "consumer_field": contract.consumer_field,
        "outcome": contract.outcome.value,
        "requirement_code": contract.requirement.requirement_code,
    }


def _validation_to_dict(validation: ValidationSummary) -> _ValidationPayload:
    """Serialize validation for MCP session-tool error payloads."""
    return {
        "is_valid": validation.is_valid,
        "errors": [entry.to_dict() for entry in validation.errors],
        "warnings": [entry.to_dict() for entry in validation.warnings],
        "suggestions": [entry.to_dict() for entry in validation.suggestions],
        "edge_contracts": [_edge_contract_to_payload(contract) for contract in validation.edge_contracts],
        "semantic_contracts": [_semantic_edge_contract_to_payload(contract) for contract in validation.semantic_contracts],
    }


def _checked_session_id(selector: SessionSelectorArguments) -> str:
    """Return the selected session, or refuse an ID this server never issues."""
    try:
        _validate_session_id(selector.session_id)
    except InvalidSessionIdError as exc:
        raise ToolArgumentError(
            argument="session_id",
            expected="a 12-character lowercase hex string",
            actual_type="invalid_session_id",
            code="semantic_rule",
        ) from exc
    return selector.session_id


def _dispatch_session_tool(
    tool_name: str,
    arguments: Mapping[str, JsonValue],
    state: CompositionState,
    manager: SessionManager,
    active_checkout_ref: list[SessionCheckout | None],
) -> SessionToolResponse:
    """Handle session management tools."""
    if tool_name == "new_session":
        name = _validate_mutation_arguments(NewSessionArguments, arguments, "new_session arguments").name
        session_id, new_state = manager.new_session(name=name)
        saved = manager.save_if_current(session_id, new_state, expected_token=None)
        active_checkout_ref[0] = SessionCheckout(
            session_id=session_id,
            state=new_state,
            token=saved.token,
        )
        created: NewSessionResponse = {
            "success": True,
            "data": {"session_id": session_id, "name": name},
            "state": new_state.to_dict(),
        }
        return created

    if tool_name == "save_session":
        session_id = _checked_session_id(_validate_mutation_arguments(SessionSelectorArguments, arguments, "save_session arguments"))
        active_checkout = active_checkout_ref[0]
        if active_checkout is None or active_checkout.session_id != session_id:
            raise SessionCheckoutMismatchError(
                requested_session_id=session_id,
                active_session_id=active_checkout.session_id if active_checkout is not None else None,
            )
        saved = manager.save_if_current(
            session_id,
            state,
            expected_token=active_checkout.token,
        )
        active_checkout_ref[0] = SessionCheckout(
            session_id=session_id,
            state=state,
            token=saved.token,
        )
        saved_response: SaveSessionResponse = {
            "success": True,
            "data": {"session_id": session_id},
            "state": state.to_dict(),
        }
        return saved_response

    if tool_name == "load_session":
        session_id = _checked_session_id(_validate_mutation_arguments(SessionSelectorArguments, arguments, "load_session arguments"))
        try:
            checkout = manager.checkout(session_id)
        except SessionNotFoundError:
            not_loaded: SessionNotFoundResponse = {
                "success": False,
                "error": f"Session not found: {session_id}",
            }
            return not_loaded
        active_checkout_ref[0] = checkout
        loaded: LoadSessionResponse = {
            "success": True,
            "data": {"session_id": session_id},
            "state": checkout.state.to_dict(),
        }
        return loaded

    if tool_name == "list_sessions":
        sessions = manager.list_sessions()
        listed: ListSessionsResponse = {
            "success": True,
            "data": {"sessions": sessions},
        }
        return listed

    if tool_name == "delete_session":
        session_id = _checked_session_id(_validate_mutation_arguments(SessionSelectorArguments, arguments, "delete_session arguments"))
        try:
            manager.delete(session_id)
        except SessionNotFoundError:
            not_deleted: SessionNotFoundResponse = {
                "success": False,
                "error": f"Session not found: {session_id}",
            }
            return not_deleted
        deleted: DeleteSessionResponse = {
            "success": True,
            "data": {"session_id": session_id},
        }
        return deleted

    if tool_name == "generate_yaml":
        control_error = _state_file_sink_collision_control_error(state)
        if control_error is not None:
            refused: GenerateYamlResponse = {
                "success": False,
                "error": control_error,
                "state": generate_public_composition_dict(state),
            }
            return refused
        validation = state.validate()
        if not validation.is_valid:
            invalid: GenerateYamlResponse = {
                "success": False,
                "error": "Current composition state is invalid. Fix validation errors before calling generate_yaml.",
                "validation": _validation_to_dict(validation),
                "state": generate_public_composition_dict(state),
            }
            return invalid
        yaml_str = generate_public_yaml(state)
        generated: GenerateYamlResponse = {
            "success": True,
            "data": yaml_str,
            "open_decisions": open_decisions(state),
            "state": generate_public_composition_dict(state),
        }
        return generated

    # Should not be reachable — _SESSION_TOOL_NAMES is derived from
    # _SESSION_TOOL_DEFS which is the only caller path.
    raise AssertionError(f"Unhandled session tool: {tool_name}")


@dataclass(frozen=True, slots=True)
class _WorkingSnapshot:
    """Live MCP composition and its nondurable working revision."""

    state: CompositionState
    revision: str


def _audit_target(name: str, arguments: Mapping[str, JsonValue], snapshot_session_id: str | None) -> str | None:
    """Bind the call independently of checkout changes, including refusals before dispatch."""
    if name in SESSION_TOOL_MODELS and SESSION_TOOL_MODELS[name] is SessionSelectorArguments:
        candidate = arguments.get("session_id")
        if type(candidate) is not str:
            return None
        try:
            _validate_session_id(candidate)
        except InvalidSessionIdError:
            return None
        return candidate
    return None if name in _TOOLS_WITHOUT_WORKING_SESSION else snapshot_session_id


def create_server(
    catalog: CatalogService,
    scratch_dir: Path,
    *,
    runtime_preflight: McpRuntimePreflight | None,
    runtime_preflight_settings_hash: str | None,
    mcp_root_authority: McpConfiguredRootAuthority | None = None,
    runtime_preflight_timeout_seconds: float = 5.0,
    runtime_preflight_coordinator: RuntimePreflightCoordinator | None = None,
    session_scope_provider: SessionScopeProvider | None = None,
    recorder: ComposerToolRecorder | None = None,
) -> Server:
    """Create an MCP server for pipeline composition.

    Args:
        catalog: Plugin catalog for discovery tools.
        scratch_dir: Directory for session persistence.
        runtime_preflight: Async callable for runtime-equivalent preflight, or
            an explicit None. Keyword-required and without a default: an
            omitted preflight makes every preview_pipeline call fail closed —
            ``data["preview_is_valid"]`` is false however the authoring check
            came out, and ``data["preview_errors"]`` carries a
            ``runtime_preflight_not_run`` entry naming the stage that did not
            run — so every caller must take a visible position rather than
            inherit one.

            Deliberately STRICT-ONLY (elspeth-229e9e8195): the MCP surface
            wires no interpretation-tolerant ``structural_preflight``, so
            preview_pipeline here never emits ``data["structural_preview"]``.
            ``McpRuntimePreflight`` carries no tolerance parameter by design —
            the MCP operator channel has no compose-loop repair budget for the
            block to steer, and a handoff-shaped verdict already names the
            pending review. Extending tolerance to MCP is a deliberate
            decision, not an omission to "fix" in passing.
        runtime_preflight_settings_hash: Hash of settings relevant to runtime
            validation. Required when runtime_preflight is configured.
        runtime_preflight_timeout_seconds: Per-call timeout for runtime preflight.
        runtime_preflight_coordinator: Shared coordinator for in-flight deduplication.
            When embedded in-process with the web server, pass the same coordinator
            used by ComposerServiceImpl so HTTP and MCP share a single-flight lock.
        mcp_root_authority: Operator-owned root for local file authoring and preview.
            Omitting it refuses local path writes while retaining non-file tools.
        session_scope_provider: Optional callable returning the current session scope
            string. When None, scope is derived from scratch_dir and session_id.

    Returns:
        Configured MCP Server ready for stdio transport.
    """
    require_mcp_root_context(mcp_root_authority, data_dir=None, session_id=None)
    path_policy_scope = (
        f"mcp-configured-root:{mcp_root_authority.root}" if mcp_root_authority is not None else "mcp-no-local-path-authority"
    )
    preflight_settings_hash = (
        f"{runtime_preflight_settings_hash}:{path_policy_scope}" if runtime_preflight_settings_hash is not None else None
    )
    server = Server("elspeth-composer")
    session_manager = SessionManager(scratch_dir)
    coordinator = runtime_preflight_coordinator or RuntimePreflightCoordinator()
    session_checkout_ref: list[SessionCheckout | None] = [None]

    def current_session_id() -> str | None:
        checkout = session_checkout_ref[0]
        return checkout.session_id if checkout is not None else None

    sidecar: JsonlEventRecorder | None = None
    audit_recorder: ComposerToolRecorder
    if recorder is None:
        sidecar = JsonlEventRecorder(scratch_dir, current_session_id)
        audit_recorder = sidecar
    else:
        audit_recorder = recorder

    def current_session_scope() -> str:
        if session_scope_provider is not None:
            return session_scope_provider()
        session_id = current_session_id() or "unsaved"
        return f"composer-mcp:{scratch_dir.resolve()}:{session_id}"

    initial_state = CompositionState(
        source=None,
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )
    revision_namespace = uuid.uuid4().hex
    revision_generation = count()

    def next_working_revision() -> str:
        return f"{revision_namespace}:{next(revision_generation)}"

    state_ref = _WorkingSnapshot(initial_state, next_working_revision())
    # B5: Baseline for diff_pipeline — captured at session create/load.
    baseline_ref: list[CompositionState] = [initial_state]

    tool_defs = _build_tool_defs()

    @server.list_tools()  # type: ignore[no-untyped-call,untyped-decorator]
    async def list_tools() -> list[Tool]:
        return [
            Tool(
                name=d["name"],
                description=d["description"],
                inputSchema=d["parameters"],
            )
            for d in tool_defs
        ]

    integrity_failed = False
    # Damage found in work that no session holds, by its working revision.
    # Leaving that work ends the refusal, because its revision never returns.
    damaged_unsaved_revision: str | None = None

    @server.call_tool(validate_input=False)  # type: ignore[untyped-decorator]
    async def call_tool(
        name: str,
        arguments: dict[str, Any],
    ) -> CallToolResult | list[TextContent]:
        nonlocal integrity_failed
        if integrity_failed:
            raise _McpClientSafeToolError(_INTEGRITY_STOP)
        try:
            return await audited_call(name, arguments)
        except _DeletionAuditError:
            raise
        except Exception as exc:
            # The SDK publishes str(exc) verbatim. Preserve the original as
            # the local cause and expose only the fixed refusal to the client.
            if integrity_failed or carries_audit_integrity_failure(exc):
                integrity_failed = True
                raise _McpClientSafeToolError(_INTEGRITY_STOP) from exc
            raise

    async def audited_call(name: str, arguments: dict[str, JsonValue]) -> CallToolResult | list[TextContent]:
        nonlocal state_ref, integrity_failed, damaged_unsaved_revision
        if sidecar is not None:
            sidecar.require_dispatch_ready()
        snapshot = state_ref
        # A preview may yield to another checkout before it records its result.
        snapshot_session_id = current_session_id()
        audit_target = _audit_target(name, arguments, snapshot_session_id)
        damage_found = False
        runtime_preflight_callback: RuntimePreflight | None = None
        # Audit envelope around the entire dispatch. The try/finally
        # makes "audit fires before return" structurally enforceable —
        # success path, ARG_ERROR path, and PLUGIN_CRASH path all flow
        # through the recorder before this coroutine exits. Mirrors
        # the AuditedLLMClient.chat_completion shape in
        # plugins/infrastructure/clients/llm.py.
        tool_call_id = uuid.uuid4().hex
        started_at = datetime.now(UTC)
        started_ns = time.monotonic_ns()
        version_before = snapshot.state.version
        unavailable = {"_arguments_unavailable": "evidence_not_completed"}
        recorded_arguments = CanonicalArguments(canonical_json(unavailable), stable_hash(unavailable))

        result_dict: dict[str, Any] | None = None
        status: ComposerToolStatus | None = None
        error_class: str | None = None
        error_category: ToolArgumentErrorCategory | None = None
        error_message: str | None = None
        # Keep the same body sent to the client. Protective refusals and
        # crashes have no retained response.
        error_payload_for_audit: ComposerArgErrorPayload | None = None
        clear_session_after_audit = False

        def _store_value_free_arguments(error_class: str) -> None:
            # Replaces the ordered form too: neither may keep a refused value.
            nonlocal recorded_arguments
            projection = arg_error_arguments(error_class=error_class, field_count=len(arguments)).to_wire()
            recorded_arguments = CanonicalArguments(canonical_json(projection), stable_hash(projection))

        def _argument_error_result(exc: ToolArgumentError | TypeError | ValueError) -> CallToolResult:
            nonlocal status, error_class, error_category, error_message, error_payload_for_audit
            # Bad LLM arguments only. ToolArgumentError messages are
            # safe by construction; the canonicalization pre-dispatch
            # path records the class canonical_json actually raised and
            # uses class-name only to avoid echoing raw argument values.
            error_class = type(exc).__name__
            _store_value_free_arguments(error_class)
            if isinstance(exc, ToolArgumentError):
                body = arg_error_payload(exc, name)
                category = exc.category
            else:
                label = name if name in _COMPOSER_TOOL_NAMES or name in _SESSION_TOOL_NAMES else "unknown"
                body = argument_refusal_body(
                    code="argument_canonicalization_failed",
                    error=f"Tool '{label}' arguments are not canonical JSON ({safe_arg_error_class(error_class)}).",
                )
                category = ToolArgumentErrorCategory.CANONICALIZATION
            status = ComposerToolStatus.ARG_ERROR
            error_category = category
            error_message = error_class
            error_payload_for_audit = body
            return CallToolResult(
                content=[TextContent(type="text", text=json.dumps(body))],
                isError=True,
            )

        def _working_session_refusal() -> DamagedSessionError | None:
            if snapshot_session_id is not None:
                return session_manager.refusal(snapshot_session_id)
            return DamagedSessionError.for_unsaved_work() if snapshot.revision == damaged_unsaved_revision else None

        def _require_undamaged_working_session() -> None:
            refusal = None if name in _TOOLS_WITHOUT_WORKING_SESSION else _working_session_refusal()
            if refusal is not None:
                raise refusal

        def _damaged_session_result(exc: DamagedSessionError) -> CallToolResult:
            # Nothing was changed. Record the same body the client receives,
            # as for a checkout mismatch.
            nonlocal status, result_dict
            result_dict = {
                "success": False,
                "error": str(exc),
                "code": "session_damaged",
                "session_id": exc.session_id,
            }
            status = ComposerToolStatus.FAILED
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(result_dict, indent=2))], isError=True)

        def _capture_plugin_crash(exc: BaseException) -> None:
            nonlocal status, error_class, error_message
            # PLUGIN_CRASH path. Per docs/guides/data-trust-and-error-handling.md
            # §Plugin Ownership: let the exception propagate. Record the crash
            # before re-raise so the audit trail captures the bug.
            status = ComposerToolStatus.PLUGIN_CRASH
            error_class = type(exc).__name__
            error_message = type(exc).__name__

        try:
            _require_undamaged_working_session()

            try:
                require_no_credential_material_for_tool(name, arguments, surface="composer_mcp_tool_arguments")
            except JsonBoundaryError:
                bounded = ToolArgumentError(
                    argument=f"{name} arguments",
                    expected="JSON within the size and nesting limits",
                    actual_type="JSON outside the nesting limit",
                    code="wire_json_bounds",
                )
                return _argument_error_result(bounded)
            # These paths can return feedback or start preflight before
            # _dispatch_tool applies its protective admission check.
            try:
                canonical_arguments(name, arguments)
            except (ValueError, TypeError) as exc:
                # Pre-dispatch ARG_ERROR: malformed LLM arguments.
                return _argument_error_result(exc)
            # A call over the limits of a record still runs; its record stays value-free.
            with suppress(JsonBoundaryError):
                recorded_arguments = _recorded_mcp_arguments(name, arguments)

            if name == "preview_pipeline" and runtime_preflight is not None:
                try:
                    argument_error = _validate_tool_arguments(name, arguments, snapshot.state, raise_on_error=True)
                    assert argument_error is None
                except ToolArgumentError as exc:
                    return _argument_error_result(exc)
                try:
                    if preflight_settings_hash is None:
                        raise ValueError("runtime_preflight_settings_hash is required when runtime_preflight is configured")
                    preview_preflight = await _mcp_preview_runtime_preflight(
                        snapshot.state,
                        coordinator=coordinator,
                        session_scope=current_session_scope(),
                        settings_hash=preflight_settings_hash,
                        timeout_seconds=runtime_preflight_timeout_seconds,
                        run_preflight=runtime_preflight,
                    )
                except Exception as exc:
                    _capture_plugin_crash(exc)
                    if carries_audit_integrity_failure(exc):
                        raise
                    raise _mcp_client_safe_tool_error(exc) from exc

                # Another call may have stopped this server during preflight.
                # Finish this admitted call's audit without invoking the tool.
                if integrity_failed:
                    raise AuditIntegrityError(_INTEGRITY_STOP)
                _require_undamaged_working_session()
                _captured = preview_preflight

                def _make_mcp_callback(
                    _result: ValidationResult = _captured,
                ) -> RuntimePreflight:
                    def _cb(_state: CompositionState) -> ValidationResult:
                        return _result

                    return _cb

                runtime_preflight_callback = _make_mcp_callback()

            try:
                completed_results: list[ToolResultVariant] = []
                result_dict = _dispatch_tool(
                    name,
                    arguments,
                    snapshot.state,
                    catalog,
                    scratch_dir,
                    baseline=baseline_ref[0],
                    runtime_preflight=runtime_preflight_callback,
                    session_manager=session_manager,
                    session_checkout_ref=session_checkout_ref,
                    mcp_root_authority=mcp_root_authority,
                    arguments_admitted=True,
                    working_revision=snapshot.revision,
                    result_sink=completed_results,
                )
            except ToolArgumentError as exc:
                return _argument_error_result(exc)
            except SessionCheckoutMismatchError as exc:
                # Expected refusal: dispatch completed without changing state.
                # Persist the same safe diagnostic the MCP client receives.
                mismatch: SessionCheckoutMismatchResponse = {
                    "success": False,
                    "error": str(exc),
                    "code": "session_checkout_mismatch",
                    "requested_session_id": exc.requested_session_id,
                    "active_session_id": exc.active_session_id,
                }
                result_dict = dict(mismatch)

            # Completed path: handle state update, redaction, and MCP-visible
            # response serialization. Wrap in its own try/except per
            # Solution-architect review H2: a Tier-1 invariant breach reading
            # back our own dispatch output (e.g. CompositionState.from_dict
            # KeyError on a malformed result) MUST be audited as PLUGIN_CRASH,
            # not laundered as SUCCESS. JSON serialization is included because
            # a response that cannot be sent to the client is not a successful
            # dispatch.
            try:
                success = result_dict["success"]
                if type(success) is not bool:
                    raise TypeError("MCP tool result must report a boolean operation outcome")
                if name == "delete_session" and success and snapshot_session_id == result_dict["data"]["session_id"]:
                    # Detach the working copy without returning it in the deletion receipt.
                    clear_session_after_audit = True
                    state_ref = _WorkingSnapshot(snapshot.state, next_working_revision())
                if "state" in result_dict:
                    new_state = CompositionState.from_dict(result_dict["state"])
                    if not success and new_state.version != version_before:
                        raise ValueError("Refused MCP tool operation changed the revision")
                    replace_checkout = success and name in ("new_session", "load_session")
                    if replace_checkout or (result_dict["success"] and name in _MUTATION_TOOLS):
                        # Dispatch and the working-state CAS run without yielding on
                        # the server loop. The awaitable preview path is read-only.
                        if state_ref is not snapshot:
                            raise ValueError("MCP working snapshot changed during dispatch")
                        changed = replace_checkout or composition_content_hash(new_state) != composition_content_hash(snapshot.state)
                        revision = next_working_revision() if changed else snapshot.revision
                        state_ref = _WorkingSnapshot(new_state, revision)
                    if success and name in ("new_session", "load_session"):
                        baseline_ref[0] = new_state
                        resolved_sid: str = result_dict["data"]["session_id"]
                        audit_target = resolved_sid
                        audit_recorder.resolve_session(resolved_sid)
                    # B4: Redact storage paths from the response sent to the agent.
                    if name == "generate_yaml":
                        result_dict["state"] = generate_public_composition_dict(snapshot.state)
                    else:
                        result_dict["state"] = redact_source_storage_path(result_dict["state"])
                    # A tool that left a damaged session in place must not
                    # present its composition as usable.
                    if state_ref is snapshot and _working_session_refusal() is not None:
                        del result_dict["state"]
                from elspeth.web.composer.hint_projection import project_wire_result

                offered = frozenset(definition["name"] for definition in _build_tool_defs())
                result_dict = project_wire_result(
                    json.loads(json.dumps(result_dict)),
                    offered,
                    name,
                    completed_results[0] if completed_results else ToolResultVariant.SUBSTITUTION,
                )
                response_text = json.dumps(result_dict, indent=2)
            except Exception as readback_exc:
                # Tier-1 read-back failure on our own dispatch output.
                # Reclassify as PLUGIN_CRASH and re-raise — the original
                # success the dispatcher claimed is no longer truthful.
                status = ComposerToolStatus.PLUGIN_CRASH
                error_class = type(readback_exc).__name__
                error_message = type(readback_exc).__name__
                result_dict = None
                raise

            status = ComposerToolStatus.SUCCESS if success else ComposerToolStatus.FAILED
            return CallToolResult(content=[TextContent(type="text", text=response_text)], isError=not success)
        except DamagedSessionError as exc:
            return _damaged_session_result(exc)
        except CredentialMaterialRefused as exc:
            if status is None:
                status = ComposerToolStatus.ARG_ERROR
                error_class = type(exc).__name__
                error_category = ToolArgumentErrorCategory.CREDENTIAL_MATERIAL
                error_message = CREDENTIAL_REFUSAL_ERROR_MESSAGE
                _store_value_free_arguments(error_class)
            raise
        except asyncio.CancelledError:
            status = ComposerToolStatus.CANCELLED
            error_class = "CancelledError"
            error_message = "cancelled"
            raise
        except BaseException as exc:
            if status not in (ComposerToolStatus.ARG_ERROR, ComposerToolStatus.PLUGIN_CRASH):
                _capture_plugin_crash(exc)
            # Refuse before recording. A recorder failure in finally can
            # supersede the original exception at the SDK boundary.
            if carries_audit_integrity_failure(exc):
                if isinstance(exc, Exception) and is_confined_to_session_state(exc) and name not in _TOOLS_WITHOUT_WORKING_SESSION:
                    damage_found = True
                    # error_class keeps the cause; the client gets the refusal
                    # that every later call gets.
                    if snapshot_session_id is not None:
                        session_manager.mark_damaged(snapshot_session_id)
                    else:
                        damaged_unsaved_revision = snapshot.revision
                    refusal = _working_session_refusal()
                    assert refusal is not None
                    return _damaged_session_result(refusal)
                # The damage is not known to belong to one session.
                integrity_failed = True
            raise
        finally:
            if status is None:
                raise RuntimeError("MCP tool dispatch finished without an audit disposition")
            finished_at = datetime.now(UTC)
            latency_ms = (time.monotonic_ns() - started_ns) // 1_000_000

            result_canonical: str | None
            result_hash: str | None
            version_after: int | None
            result_canonicalization_failure: BaseException | None = None

            if status in (ComposerToolStatus.SUCCESS, ComposerToolStatus.FAILED) and result_dict is not None:
                # Result canonicalization happens AFTER state-mutation +
                # redaction so the recorded result mirrors what was sent
                # back to the LLM. Crash-on-anomaly, no sentinel fallback
                # (see web.composer.audit.finish_dispatch): ``result_dict``
                # is our own handler's output, so an un-canonicalizable
                # value is a bug in our code — reclassify as PLUGIN_CRASH
                # and re-raise after the audit row lands, never substitute
                # synthesized evidence under a SUCCESS status. Argument
                # canonicalization failures use the value-free projection above.
                try:
                    result_canonical = canonical_json(result_dict)
                    result_hash = stable_hash(result_dict)
                    # A read-only preview may have yielded to a mutation or checkout.
                    if status is ComposerToolStatus.FAILED or name == "preview_pipeline":
                        version_after = version_before
                    else:
                        version_after = state_ref.state.version
                except (ValueError, TypeError) as canon_result_exc:
                    result_canonicalization_failure = canon_result_exc
                    status = ComposerToolStatus.PLUGIN_CRASH
                    error_class = type(canon_result_exc).__name__
                    error_message = type(canon_result_exc).__name__
                    result_canonical = None
                    result_hash = None
                    version_after = None
            elif status == ComposerToolStatus.ARG_ERROR and error_payload_for_audit is not None:
                # ARG_ERROR: record the error payload that was returned to
                # the LLM (Solution-architect H4 symmetry with web side).
                result_canonical = canonical_json(error_payload_for_audit)
                result_hash = stable_hash(error_payload_for_audit)
                version_after = None
            else:
                # A crash or cancellation did not return a completed result.
                result_canonical = None
                result_hash = None
                version_after = None

            invocation = ComposerToolInvocation(
                tool_call_id=tool_call_id,
                tool_name=name,
                **recorded_arguments._asdict(),
                result_canonical=result_canonical,
                result_hash=result_hash,
                status=status,
                error_class=error_class,
                error_message=error_message,
                version_before=version_before,
                version_after=version_after,
                started_at=started_at,
                finished_at=finished_at,
                latency_ms=latency_ms,
                actor="composer-mcp:cli",
                error_category=error_category,
            )
            try:
                # The provider reads the checkout synchronously on this loop.
                # Override it whenever the call belongs elsewhere.
                if sidecar is not None and audit_target != current_session_id():
                    sidecar.record_for_session(invocation, audit_target)
                else:
                    audit_recorder.record(invocation)
                if sidecar is not None and audit_target is not None and sidecar.events_unwritable(audit_target):
                    session_manager.mark_events_unwritable(audit_target)
            except Exception as exc:
                # The server's own recorder now refuses every call, and its
                # error names a local path. Damage without its record cannot
                # be left to one session either.
                if damage_found or sidecar is not None:
                    integrity_failed = True
                if name == "delete_session" and status is ComposerToolStatus.SUCCESS:
                    integrity_failed = True
                    raise _DeletionAuditError(f"Session deleted. Could not confirm the deletion record. {_INTEGRITY_STOP}") from exc
                raise
            finally:
                if clear_session_after_audit:
                    session_checkout_ref[0] = None
            if result_canonicalization_failure is not None:
                # The client must not receive an unaudited success; the
                # PLUGIN_CRASH row above is the durable record. Raising
                # from ``finally`` discards the pending success return.
                raise result_canonicalization_failure

    return server


@dataclass(frozen=True)
class _StdioValidationSettings:
    """The ValidationSettings surface a stdio process can honestly supply."""

    data_dir: Path


def _build_stdio_server(
    catalog: CatalogService,
    scratch_dir: Path,
    data_dir: Path,
    *,
    runtime_preflight_coordinator: RuntimePreflightCoordinator | None = None,
) -> Server:
    """Build the stdio server with a runtime-equivalent preflight wired in.

    Factored out of ``run_server`` so the construction the shipped transport
    uses is the construction under test.
    """
    authority = McpConfiguredRootAuthority(data_dir)
    settings = _StdioValidationSettings(data_dir=authority.root)
    plugin_snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    # Filesystem authority comes only from operator configuration, never
    # from the persistence session id or coordinator scope.

    async def stdio_runtime_preflight(state: CompositionState) -> ValidationResult:
        return await run_sync_in_worker(
            validate_pipeline,
            state,
            settings,
            yaml_generator,
            plugin_snapshot=plugin_snapshot,
            profile_registry=None,
            catalog=catalog,
            secret_service=None,
            deferred_secret_values=DeferredSecretValueValidation(),
            mcp_root_authority=authority,
        )

    return create_server(
        catalog,
        scratch_dir,
        runtime_preflight=stdio_runtime_preflight,
        runtime_preflight_coordinator=runtime_preflight_coordinator,
        mcp_root_authority=authority,
        # Both extras change the verdict for one data_dir, so both belong in
        # the key: a coordinator shared with an in-process web server would
        # otherwise serve its policy-filtered verdict for our snapshot.
        runtime_preflight_settings_hash=f"{runtime_preflight_settings_hash(settings)}:{plugin_snapshot.snapshot_hash}",
    )


async def run_server(
    catalog: CatalogService,
    scratch_dir: Path,
    data_dir: Path,
    *,
    runtime_preflight_coordinator: RuntimePreflightCoordinator | None = None,
) -> None:
    """Serve transport under the embedding host's executor lifecycle.

    Standalone callers enter through the authenticated private runner, which
    supplies and joins its coordinator. Embedded hosts retain their own owner.
    """
    server = _build_stdio_server(catalog, scratch_dir, data_dir, runtime_preflight_coordinator=runtime_preflight_coordinator)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main() -> None:
    """CLI entry point for elspeth-composer MCP server."""
    from elspeth.composer_mcp import main as launch

    launch()


def _parse_arguments() -> argparse.Namespace:
    """Parse the unchanged public arguments inside the authenticated runner."""
    parser = argparse.ArgumentParser(
        prog="elspeth-composer",
        description="ELSPETH Composer MCP Server",
    )
    parser.add_argument(
        "--scratch-dir",
        type=Path,
        default=Path(".composer-scratch"),
        help="Directory for session persistence (default: .composer-scratch)",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("data"),
        help=(
            "Configured root for local source, sink and provider authoring and preview checks (default: data). Paths escaping this directory are refused."
        ),
    )
    return parser.parse_args()
