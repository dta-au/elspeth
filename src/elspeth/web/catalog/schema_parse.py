"""Typed views over the JSON-Schema documents ``model_json_schema()`` emits.

The *values* in these documents are first-party (our own plugin config models
produced them — system code), but the *presence* of individual keys is
governed by the JSON Schema specification, which we do not author:
``required`` is omitted when no field is mandatory, ``default`` is omitted
when a field has none, top-level ``type`` is absent for ``anyOf`` properties,
``$ref`` is absent for inline ``oneOf`` entries. Parsing each fragment into
one of these permissive models makes the spec-optional keys explicit typed
fields with honest defaults (absent ``required`` -> empty list, absent
``default`` -> ``None``) so traversals access typed attributes directly
instead of guessing with ``.get(key, default)``. A ``ValidationError`` here
means our own schema generation produced a structurally impossible document —
a first-party bug — so it is intentionally left to propagate (crash), never
swallowed.

Shared by the catalog service and the operator profiles of the plugin policy.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

# JSON-Schema $ref prefix for local $defs used by Pydantic discriminated unions.
DEFS_REF_PREFIX = "#/$defs/"


class SchemaProperty(BaseModel):
    """One entry under a JSON-Schema ``properties`` map."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    type: str | None = None
    description: str | None = None
    default: Any = None
    any_of: list[SchemaProperty] = Field(default_factory=list, alias="anyOf")


class SchemaObject(BaseModel):
    """A JSON-Schema object document (top-level model or ``$defs`` variant)."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    properties: dict[str, SchemaProperty] = Field(default_factory=dict)
    required: list[str] = Field(default_factory=list)


class OneOfEntry(BaseModel):
    """One entry of a discriminated-union ``oneOf`` list.

    JSON Schema permits each entry to be either a ``$ref`` into ``$defs`` or
    an inline object schema; an inline entry simply omits ``$ref``, so the
    field defaults to the empty string and the caller skips it.
    """

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    ref: str = Field(default="", alias="$ref")
