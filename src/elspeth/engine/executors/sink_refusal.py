"""Value-free evidence for rows an output refused."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal, NotRequired, TypedDict, get_args

from pydantic import JsonValue, ValidationError
from pydantic_core.core_schema import ErrorType

from elspeth.contracts import PluginSchema, TokenInfo
from elspeth.contracts.diversion import OutputRefusalKind
from elspeth.contracts.errors import AuditIntegrityError

_TYPE_ERRORS = frozenset(code for code in get_args(ErrorType) if code.endswith("_type"))


def schema_refusal(exc: ValidationError, schema: type[PluginSchema]) -> tuple[OutputRefusalKind, tuple[str, ...]]:
    """Wrong types take precedence over missing fields, then other schema errors."""
    errors = exc.errors(include_input=False, include_url=False, include_context=False)
    locations = [error["loc"] for error in errors if error["type"] in _TYPE_ERRORS]
    if locations:
        # Only top-level schema names are safe. Nested locations can contain row keys.
        fields = {loc[0] for loc in locations if loc and isinstance(loc[0], str) and loc[0] in schema.model_fields}
        return OutputRefusalKind.WRONG_TYPE, tuple(sorted(fields))
    if any(error["type"] == "missing" for error in errors):
        return OutputRefusalKind.MISSING_FIELD, ()
    return OutputRefusalKind.SCHEMA, ()


class _TypeErrorField(TypedDict):
    field: str
    declared_by: Literal["upstream"] | None


class _RefusalContext(TypedDict):
    diversion_reason_hash: str
    diversion_kind: str
    type_errors: NotRequired[list[_TypeErrorField]]


def refusal_context(token: TokenInfo, reason_hash: str, kind: OutputRefusalKind, fields: tuple[str, ...]) -> _RefusalContext:
    """Only mistyped fields on a refused row need a contract lookup."""
    context: _RefusalContext = {"diversion_reason_hash": reason_hash, "diversion_kind": kind.value}
    if kind is OutputRefusalKind.WRONG_TYPE:
        evidence: list[_TypeErrorField] = []
        for name in fields:
            field = token.row_data.contract.find_field(name)
            # ADR-050 keeps the operator/plugin distinction at the declaring transform.
            declared = field is not None and field.source == "declared" and field.python_type is not object
            evidence.append({"field": name, "declared_by": "upstream" if declared else None})
        context["type_errors"] = evidence
    return context


def verify_recorded_refusal(recorded: Mapping[str, JsonValue], reason_hash: str, kind: OutputRefusalKind) -> None:
    """A cut can lose the live kind. The durable reason hash must always agree."""
    context = recorded["context"] if "context" in recorded else None
    if (
        not isinstance(context, dict)
        or "diversion_reason_hash" not in context
        or context["diversion_reason_hash"] != reason_hash
        or "diversion_kind" not in context
        or context["diversion_kind"] not in tuple(OutputRefusalKind)
        or (kind is not OutputRefusalKind.REJECTED and context["diversion_kind"] not in (kind, OutputRefusalKind.REJECTED))
    ):
        raise AuditIntegrityError("a refused row's recorded reason disagrees with the output's write result")
