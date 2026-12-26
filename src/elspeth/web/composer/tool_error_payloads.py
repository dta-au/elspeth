"""Tool-error payload contracts shared by composer dispatch paths."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING, Final, Literal, TypedDict

from elspeth.contracts.composer_audit import ComposerArgErrorPayload, SchemaViolationCode
from elspeth.web.composer.audit import canonicalize_pydantic_cause, canonicalize_schema_violations
from elspeth.web.composer.error_codes import TOOL_ARGUMENT_ERROR_CODES
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.redaction import safe_arg_error_class
from elspeth.web.composer.tools._dispatch import declared_argument_length_bounds, declared_argument_names
from elspeth.web.composer.tools.wire_projection import EmptyArgumentsMarker, EnvelopeUnwrap, WireTool

INVALID_TOOL_ARGUMENTS_REDACTION_STATUS: Final[str] = "invalid_tool_arguments"
UNKNOWN_TOOL_REDACTION_STATUS: Final[Literal["unknown_tool"]] = "unknown_tool"

if TYPE_CHECKING:
    from elspeth.web.composer.redaction_telemetry import RedactionTelemetry


class ArgErrorArgumentsProjection(TypedDict):
    """The value-free arguments stored for an ARG_ERROR tool invocation."""

    _redaction_status: str
    error_class: str | None
    field_count: int


class UnknownToolArgumentsProjection(TypedDict):
    """Value-free argument projection for an unknown tool."""

    _redaction_status: Literal["unknown_tool"]


class UnknownToolErrorData(TypedDict):
    error: Literal["Unknown tool"]


class UnknownToolResponseProjection(TypedDict):
    """Semantic failure projection for an unknown tool."""

    _redaction_status: Literal["unknown_tool"]
    success: Literal[False]
    data: UnknownToolErrorData


def arg_error_arguments_projection(*, error_class: str | None, field_count: int) -> ArgErrorArgumentsProjection:
    """Return the value-free argument projection for an ARG_ERROR invocation."""
    return {
        "_redaction_status": INVALID_TOOL_ARGUMENTS_REDACTION_STATUS,
        "error_class": safe_arg_error_class(error_class),
        "field_count": field_count,
    }


def unknown_tool_arguments_redaction(*, telemetry: RedactionTelemetry) -> UnknownToolArgumentsProjection:
    """Return the fixed value-free argument shape for an unknown tool."""
    telemetry.unknown_tool_redacted()
    return {"_redaction_status": UNKNOWN_TOOL_REDACTION_STATUS}


def unknown_tool_response_redaction() -> UnknownToolResponseProjection:
    """Preserve the semantic failure without retaining an unredactable payload."""
    return {
        "_redaction_status": UNKNOWN_TOOL_REDACTION_STATUS,
        "success": False,
        "data": {"error": "Unknown tool"},
    }


def wire_argument_repair_message(tool: WireTool) -> str:
    """Describe a rejected wire wrapper using only the owned decode plan."""
    for node in tool.decode_plan:
        if isinstance(node, EmptyArgumentsMarker):
            marker = json.dumps({node.key: True})
            return f"Tool '{tool.name}' takes no semantic arguments. Call it with {marker} exactly."
        if isinstance(node, EnvelopeUnwrap):
            return f"Tool '{tool.name}' arguments must contain exactly one '{node.key}' object field."
    raise AssertionError(f"Tool {tool.name!r} has no rejecting wire wrapper")


_CONTENT_HASH_FORM: Final[str] = (
    'expected_content_hash must be JSON null (not the string "null") or the blob\'s 64-character lowercase hex `content_hash`.'
)
# A malformed hash fails the field's pattern, whose only rendered message is "Validation failed".
_CONTENT_HASH_REPAIR: Final[Mapping[str, str]] = {
    "get_blob_content": _CONTENT_HASH_FORM
    + " At offset 0 you may send null; to continue a paged read, send the `content_hash` the previous page returned.",
    "read_attachment": _CONTENT_HASH_FORM,
}


def argument_refusal_body(*, code: str, error: str) -> ComposerArgErrorPayload:
    """Start the ordered provider body from a closed code and an owned message."""
    if type(code) is not str or code not in TOOL_ARGUMENT_ERROR_CODES:
        raise ValueError("Unrecognized argument refusal code")
    return {"success": False, "error_code": code, "error": error}


def arg_error_payload(exc: ToolArgumentError, tool_name: str, *, wire_tool: WireTool | None = None) -> ComposerArgErrorPayload:
    """Render the same refusal for provider feedback and persisted audit evidence."""
    code = exc.code
    if code == "invalid_wire_envelope":
        if wire_tool is None or wire_tool.name != tool_name:
            raise ValueError("Wire refusal requires the matching tool's decode plan")
        return argument_refusal_body(code=code, error=wire_argument_repair_message(wire_tool))
    if code == "schema_validation":
        message = f"Tool '{tool_name}' arguments do not match the declared schema."
    elif code == "invalid_metadata_name":
        message = "Tool 'set_metadata' requires a nonblank patch.name."
    else:
        message = f"Tool '{tool_name}' failed: {exc.safe_message}"
    payload = argument_refusal_body(code=code, error=message)
    validation_errors = canonicalize_schema_violations(exc.schema_violations)
    if validation_errors is None:
        validation_errors = canonicalize_pydantic_cause(exc.__cause__)
    if validation_errors is not None:
        payload["validation_errors"] = validation_errors
    if any(violation.remove_root_extras for violation in exc.schema_violations):
        # Only schema-owned names enter this guidance. jsonschema's message
        # contains the rejected model-authored keys and must never be echoed.
        names = declared_argument_names(tool_name)
        payload["repair_instruction"] = (
            f"Remove unsupported root properties. Allowed properties: {', '.join(names)}."
            if names
            else "This tool takes no arguments. Call it with {}."
        )
    elif tool_name == "request_interpretation_review" and any(
        violation.code is SchemaViolationCode.OUT_OF_BOUNDS and violation.loc == ("llm_draft",) for violation in exc.schema_violations
    ):
        minimum, maximum = declared_argument_length_bounds(tool_name, "llm_draft")
        payload["repair_instruction"] = (
            f"Inline llm_draft must contain {minimum} to {maximum} characters. "
            "Omit llm_draft to use the exact staged draft. If there is no staged draft, "
            "ask the user for a nonempty review draft within these bounds. Keep the existing document and pipeline content unchanged."
        )
    elif tool_name in _CONTENT_HASH_REPAIR and any(
        violation.code is SchemaViolationCode.INVALID and violation.loc == ("expected_content_hash",) for violation in exc.schema_violations
    ):
        payload["repair_instruction"] = _CONTENT_HASH_REPAIR[tool_name]
    elif tool_name == "set_pipeline" and any(
        violation.loc
        in {
            ("source", "on_validation_failure"),
            ("sources", "item", "on_validation_failure"),
            ("outputs", "index", "on_write_failure"),
        }
        and violation.code in (SchemaViolationCode.MISSING, SchemaViolationCode.INVALID_TYPE, SchemaViolationCode.OUT_OF_BOUNDS)
        for violation in exc.schema_violations
    ):
        payload["repair_instruction"] = (
            "Supply an explicit non-empty failure choice in the reported field. 'discard' sends failed rows to no output "
            "and records them in the audit; a named route must satisfy the existing routing and policy checks. "
            "Full replacement does not reuse prior choices. Null and empty values are not choices."
        )
    return payload
