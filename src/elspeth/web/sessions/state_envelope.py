"""The one on-disk envelope rule for ``composition_states`` JSON columns.

The payload columns of ``composition_states`` (``sources``, ``nodes``,
``edges``, ``outputs``, ``metadata_``, ``composer_meta``) are stored
as ``{"_version": 1, "data": <raw>}``; the ``_version`` field is reserved for
schema evolution. Writers wrap through :func:`envelope_state_column` and every
reader unwraps through :func:`unwrap_state_column`. The reserved singular
``source`` column must decode to NULL without unwrapping.
"""

from __future__ import annotations

from typing import Any, TypedDict

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw

STATE_COLUMN_ENVELOPE_VERSION = 1


class StateColumnEnvelope(TypedDict):
    """The stored shape of one composition_states JSON column."""

    _version: int
    data: Any


def require_empty_source_column(value: object) -> None:
    """Refuse any payload where current writers put the singular column's null."""
    if value is not None:
        raise AuditIntegrityError("Saved composition state has a populated singular source column")


def envelope_state_column(value: Any) -> StateColumnEnvelope | None:
    """Wrap one raw column value in the versioned envelope (``None`` stays ``None``).

    ``deep_thaw()`` handles ``MappingProxyType``/``frozenset``/tuple unwrap from
    ``freeze_fields()`` so the stored JSON is plain containers.
    """
    raw = deep_thaw(value)
    if raw is None:
        return None
    return {"_version": STATE_COLUMN_ENVELOPE_VERSION, "data": raw}


def unwrap_state_column(value: object) -> Any:
    """Read only the current envelope or a bare null from the SQL driver."""
    if value is None:
        return None
    if type(value) is not dict or set(value) != {"_version", "data"}:
        raise AuditIntegrityError("Saved composition state column has invalid envelope fields")
    version: object = value["_version"]
    if type(version) is not int or version != STATE_COLUMN_ENVELOPE_VERSION:
        raise AuditIntegrityError("Saved composition state column has an unsupported envelope version")
    data = value["data"]
    if data is None:
        raise AuditIntegrityError("Saved composition state column has a null envelope payload")
    return data
