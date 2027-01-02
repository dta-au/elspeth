"""Factory for creating Pydantic schemas from configuration.

This module creates runtime Pydantic models based on SchemaConfig,
enabling config-driven schema validation for plugins.

CRITICAL: The `allow_coercion` parameter enforces the three-tier trust model:
- Sources (allow_coercion=True): May coerce "42" -> 42
- Transforms/Sinks (allow_coercion=False): Reject wrong types
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

import numpy as np
from pydantic import ConfigDict, create_model, model_validator
from pydantic_core import PydanticCustomError

from elspeth.contracts import PluginSchema
from elspeth.contracts.data import RowField, create_row_model
from elspeth.contracts.safe_validation_errors import NESTING_TOO_DEEP_ERROR_TYPE, NON_CANONICAL_NUMBER_ERROR_TYPE
from elspeth.contracts.schema import FIELD_TYPE_MAP as TYPE_MAP
from elspeth.contracts.schema import FieldDefinition, SchemaConfig
from elspeth.contracts.source_read_verification import MAX_JSON_DEPTH
from elspeth.core.canonical import is_non_canonical_number

# Type alias for extra field handling modes
ExtraMode = Literal["allow", "forbid"]


def _reject_too_deep(path: str) -> PydanticCustomError:
    """Build the closed nesting-bound error; the path goes in as context, never into the template."""
    return PydanticCustomError(
        NESTING_TOO_DEEP_ERROR_TYPE,
        "Nesting deeper than {max_depth} levels at {path}: the row cannot be walked or hashed into the audit trail.",
        {"max_depth": MAX_JSON_DEPTH, "path": path},
    )


def _require_utf8(text: str, path: str) -> None:
    try:
        str.encode(text, "utf-8")
    except UnicodeEncodeError:
        raise PydanticCustomError(
            "string_unicode",
            "Text at {path} cannot be encoded as UTF-8.",
            {"path": path.encode("utf-8", "backslashreplace").decode("utf-8")},
        ) from None


def _find_non_canonical_number_path(
    value: Any, path: str = "$", depth: int = 0, *, check_text: bool = False, check_numbers: bool = True
) -> str | None:
    """Find a refused number, raising a path-only error for invalid source text.

    ``is_non_canonical_number`` decides (NaN/Infinity, an integer outside the
    JSON safe range ±(2**53-1), a NumPy value beyond the double range); this
    walker only finds where it is. Such a value cannot be hashed into the audit
    trail, so a source must quarantine the row that carries it.

    The walk recurses once per container level, so it refuses a value nested
    more than ``MAX_JSON_DEPTH`` containers deep (``depth`` counts the
    containers above ``value``) with a ``nesting_too_deep`` validation error.
    Without the bound a deeply nested Tier-3 row raised ``RecursionError``
    out of ``model_validate`` and crashed the run instead of being quarantined.
    """
    # isinstance (not exact-type) so container/scalar subclasses cannot fail open:
    # a value nested in an OrderedDict/Mapping subclass or a namedtuple (tuple
    # subclass) must still be caught at the source boundary. str/bytes are
    # excluded from the Sequence arm.
    if isinstance(value, str):
        if check_text and not str.isascii(value):
            _require_utf8(value, path)
        return None
    if check_numbers and is_non_canonical_number(value):
        return path

    if isinstance(value, (Mapping, list, tuple)) and depth >= MAX_JSON_DEPTH:
        raise _reject_too_deep(path)

    if isinstance(value, Mapping):
        for key, nested in value.items():
            child_path = f"{path}.{key!s}"
            if check_text and depth and isinstance(key, str) and not str.isascii(key):
                _require_utf8(key, child_path)
            nested_path = _find_non_canonical_number_path(nested, child_path, depth + 1, check_text=check_text, check_numbers=check_numbers)
            if nested_path is not None:
                return nested_path
        return None

    if isinstance(value, (list, tuple)):
        for idx, nested in enumerate(value):
            nested_path = _find_non_canonical_number_path(
                nested, f"{path}[{idx}]", depth + 1, check_text=check_text, check_numbers=check_numbers
            )
            if nested_path is not None:
                return nested_path
        return None

    # Object arrays can contain nested text. Keep their existing number policy.
    if check_text and isinstance(value, np.ndarray) and value.dtype.kind in ("U", "O"):
        if depth >= MAX_JSON_DEPTH:
            raise _reject_too_deep(path)
        for indices, element in np.ndenumerate(value):
            suffix = "".join(f"[{index}]" for index in indices)
            _find_non_canonical_number_path(element, path + suffix, depth + 1, check_text=True, check_numbers=False)
    if (
        check_numbers
        and isinstance(value, np.ndarray)
        and value.size > 0
        and (np.issubdtype(value.dtype, np.floating) or np.issubdtype(value.dtype, np.integer))
    ):
        for idx, elem in enumerate(value.flat):
            if is_non_canonical_number(elem):
                indices = np.unravel_index(idx, value.shape)
                index_str = "][".join(str(i) for i in indices)
                return f"{path}[{index_str}]"

    return None


def _reject_non_canonical_values(data: Any, *, check_text: bool) -> None:
    """Apply numeric and source-text admission to the validated row."""
    offending_path = _find_non_canonical_number_path(data, check_text=check_text)
    if offending_path is not None:
        # A fixed ELSPETH error type, so the value-free rendered reason names
        # the rule (``<root>: [non_canonical_number]``) rather than a generic
        # ``value_error``. The path goes in through the template context, never
        # into the template itself (a key may contain braces).
        raise PydanticCustomError(
            NON_CANONICAL_NUMBER_ERROR_TYPE,
            "Non-finite or out-of-range number at {path}: canonical JSON admits finite numbers and integers "
            "within ±(2**53-1). Use null/None for missing values, not NaN/Infinity.",
            {"path": offending_path},
        )


class _ObservedPluginSchema(PluginSchema):
    """Numeric admission shared by observed schemas and explicit source schemas.

    Runs AFTER field validation, so it judges the values the row will carry —
    including a typed ``int`` field coerced from text (a CSV cell), which a
    before-validator would only see as a string.
    """

    @model_validator(mode="after")
    def _validate_canonical_values(self) -> _ObservedPluginSchema:
        # Take the pairs directly so dict never treats a column named keys as a mapping method.
        _reject_non_canonical_values(dict(iter(self)), check_text=isinstance(self, _SourcePluginSchema))
        return self


class _SourcePluginSchema(_ObservedPluginSchema):
    """Check incoming keys before Pydantic can discard their location."""

    @model_validator(mode="before")
    @classmethod
    def _check_input_keys(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            for key in data:
                if isinstance(key, str) and not str.isascii(key):
                    _require_utf8(key, f"$.{key}")
        return data


def create_schema_from_config(
    config: SchemaConfig,
    name: str,
    allow_coercion: bool = True,
) -> type[PluginSchema]:
    """Create a Pydantic schema class from configuration.

    Args:
        config: Schema configuration specifying fields and mode
        name: Name for the generated schema class
        allow_coercion: If True, coerce types (e.g., "42" -> 42). Default True.
            - Sources should use True (normalize external data)
            - Transforms/Sinks should use False (a row of the wrong type is refused, not converted)

    Returns:
        A PluginSchema subclass with the specified fields and validation

    The generated schema:
    - Observed mode: extra="allow", accepts any fields (no type checking)
    - Fixed mode: extra="forbid", rejects unknown fields
    - Flexible mode: extra="allow", requires specified fields, allows extras

    Examples:
        # Source - coerces external data
        source_schema = create_schema_from_config(config, "CSVRow", allow_coercion=True)

        # Transform - expects clean data from upstream
        transform_schema = create_schema_from_config(config, "Input", allow_coercion=False)
    """
    if config.is_observed:
        # Observed schema - accept anything (no type validation either way)
        return _create_dynamic_schema(name, allow_coercion=allow_coercion)

    # Explicit schema - fixed or flexible mode
    return _create_explicit_schema(config, name, allow_coercion)


def _create_dynamic_schema(name: str, *, allow_coercion: bool = True) -> type[PluginSchema]:
    """Create a schema that accepts any fields.

    Note: Dynamic schemas don't do type checking, so coercion is irrelevant.
    """
    return create_model(
        name,
        __base__=_SourcePluginSchema if allow_coercion else _ObservedPluginSchema,
        __module__=__name__,
        __config__=ConfigDict(
            extra="allow",
            # No strict setting needed - no fields to validate types against
        ),
    )


def _create_explicit_schema(
    config: SchemaConfig,
    name: str,
    allow_coercion: bool,
) -> type[PluginSchema]:
    """Create a schema with explicit field definitions."""
    if config.fields is None or config.mode == "observed":
        raise ValueError("_create_explicit_schema requires fields and non-observed mode")

    # Build field definitions for create_model
    # Format: field_name=(type, default) or field_name=(type, ...)
    field_definitions: dict[str, RowField] = {}

    for field_def in config.fields:
        python_type = _get_python_type(field_def)

        if field_def.required:
            # Required field - use ... (Ellipsis) as default
            field_definitions[field_def.name] = RowField(python_type, ...)
        else:
            # Optional field - default to None
            field_definitions[field_def.name] = RowField(python_type, None)

    # Determine extra field handling
    extra_mode: ExtraMode = "allow" if config.mode == "flexible" else "forbid"

    # Coercion control: strict=True means NO coercion (Pydantic's semantics)
    # allow_coercion=True  -> strict=False (coerce)
    # allow_coercion=False -> strict=True  (reject wrong types)
    use_strict = not allow_coercion

    # At source boundary (allow_coercion=True), use the source validator
    # to reject numbers canonical JSON refuses (NaN/Infinity, an integer outside
    # ±(2**53-1)) in every field: typed (after coercion), 'any', and
    # flexible-mode extras. FiniteFloat still rejects a non-finite typed float
    # first, with its own field-level error.
    base_class = _SourcePluginSchema if allow_coercion else PluginSchema

    return create_row_model(
        name,
        base=base_class,
        module=__name__,
        config=ConfigDict(extra=extra_mode, strict=use_strict),
        fields=field_definitions,
    )


def _get_python_type(field_def: FieldDefinition) -> Any:
    """Convert field definition to Python type annotation.

    Nullable or optional fields return a Union type (base_type | None).
    Required non-nullable fields return the base type directly.

    Returns Any to satisfy mypy - the actual return is a type or UnionType.
    """
    base_type = TYPE_MAP[field_def.field_type]

    if field_def.nullable or not field_def.required:
        return base_type | None
    return base_type
