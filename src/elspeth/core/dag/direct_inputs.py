"""Static checks shared by composition and graph validation for direct column reads."""

from collections.abc import Callable

from elspeth.contracts.data import CompatibilityResult
from elspeth.contracts.field_spelling import DeclaredName, FieldNameResolution
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import declared_type_name_admits
from elspeth.core.expression_parser import ExpressionParser, ExpressionSecurityError, ExpressionSyntaxError


def direct_input_conflict(
    schema: SchemaConfig | None,
    resolve_names: Callable[[], FieldNameResolution],
    *,
    condition: str | None,
    expressions: frozenset[str],
    strings: frozenset[str],
    numbers: frozenset[str],
    batch_required: frozenset[str],
) -> CompatibilityResult | None:
    """String readers require presence. Numeric readers declare presence separately at flush."""
    if schema is None:
        return None
    mismatches = tuple(
        (field.name, "int or float", field.field_type)
        for field in schema.fields or ()
        if field.name in numbers
        and field.required
        and not field.nullable
        and field.field_type != "any"
        and not declared_type_name_admits("float", field.field_type)
    )
    if mismatches:
        return CompatibilityResult(False, type_mismatches=mismatches)

    possible = schema.closed_field_names()
    if possible is None:
        return None
    if condition:
        try:
            expressions = ExpressionParser(condition).mandatory_row_fields()
        except (ExpressionSyntaxError, ExpressionSecurityError):
            return None
    missing = (strings | batch_required) - possible
    # Only a lookup outside the closed schema needs the upstream rename history.
    if unresolved := expressions - possible:
        resolution = resolve_names()
        for name in unresolved:
            if not any(alias in possible for alias, _ in resolution.resolve(DeclaredName.of(name))):
                missing |= {name}
    return CompatibilityResult(False, missing_fields=tuple(sorted(missing))) if missing else None
