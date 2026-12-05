"""Converters between session-layer records and composer-layer domain objects.

This module bridges the gap between CompositionStateRecord (the database
representation with raw dict fields) and CompositionState (the typed domain
object with SourceSpec, NodeSpec, etc.).

Both sessions/routes.py and execution/service.py need this conversion.
It lives here (not in routes.py) to avoid forcing execution/ to import
from a route module.

"""

from __future__ import annotations

from pydantic import JsonValue

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer._state_json import thaw_composition_column
from elspeth.web.composer.state import CompositionRestoreError, CompositionState
from elspeth.web.composer.yaml_generator import LoweredPipelineDocument, generate_pipeline_dict
from elspeth.web.sessions.protocol import CompositionStateRecord


def _thaw_column(value: object, field: str) -> JsonValue:
    """Thaw one stored column, refusing a non-JSON value as an unreadable composition."""
    try:
        return thaw_composition_column(value, field)
    except ValueError as exc:
        raise CompositionRestoreError(str(exc)) from exc


def _state_collection(value: object, field_name: str) -> list[JsonValue]:
    """Translate a null SQL collection without coercing other containers."""
    if value is None:
        return []
    collection = _thaw_column(value, f"composition.{field_name}")
    if type(collection) is not list:
        raise CompositionRestoreError(f"Composition state {field_name} must be a list")
    return collection


def state_from_record(record: CompositionStateRecord) -> CompositionState:
    """Reconstruct a CompositionState from a CompositionStateRecord.

    Thaws frozen container fields (MappingProxyType, tuple) back to plain
    dicts/lists so CompositionState.from_dict() can re-freeze them.

    Every refusal is a ``CompositionRestoreError``: this is the restore
    boundary for stored rows, and callers classify an unreadable row by that
    one type. Tier 1: metadata_ must always be populated; a None here is
    database corruption or a migration gap.

    """
    if record.metadata_ is None:
        msg = f"CompositionStateRecord {record.id} has None metadata_ — database corruption or migration gap"
        raise CompositionRestoreError(msg)

    # SQL NULL means no sources have been authored. CompositionState's wire
    # shape represents the same draft as an explicit empty mapping.
    sources = _thaw_column(record.sources, "composition.sources") if record.sources is not None else {}
    if type(sources) is not dict:
        raise CompositionRestoreError("Composition state sources must be a mapping")

    state_dict = {
        "version": record.version,
        "sources": sources,
        "nodes": _state_collection(record.nodes, "nodes"),
        "edges": _state_collection(record.edges, "edges"),
        "outputs": _state_collection(record.outputs, "outputs"),
        "metadata": _thaw_column(record.metadata_, "composition.metadata"),
    }
    return CompositionState.from_dict(state_dict)


def state_from_committed_record(record: CompositionStateRecord) -> CompositionState:
    """Restore an owned checkpoint; an unreadable one is an integrity failure.

    This is the one mapping from a restore refusal to ``AuditIntegrityError``
    for saved rows the caller already owns.
    """
    try:
        return state_from_record(record)
    except CompositionRestoreError as exc:
        raise AuditIntegrityError("Saved composition state cannot be restored") from exc


def require_copyable_state(record: CompositionStateRecord) -> None:
    """Check saved graph structure before copying its raw fields to a new row.

    Retain the original column contents, including null collections. This is
    a representation check, not plugin validation or execution approval.
    """
    try:
        state_from_record(record)
    except CompositionRestoreError as exc:
        raise AuditIntegrityError("Saved composition state cannot be copied") from exc


def pipeline_dict_from_record(record: CompositionStateRecord) -> LoweredPipelineDocument:
    """Return the canonical runtime/YAML-shape dict for a DB composition row.

    ``CompositionStateRecord`` is raw session storage shape: flat ``nodes`` and
    ``outputs`` collections. Walkers and analyzers should use this adapter
    instead of hand-partitioning those collections or round-tripping through
    YAML text.
    """
    return generate_pipeline_dict(state_from_record(record))
