"""Converters between session-layer records and composer-layer domain objects.

This module bridges the gap between CompositionStateRecord (the database
representation with raw dict fields) and CompositionState (the typed domain
object with SourceSpec, NodeSpec, etc.).

Both sessions/routes.py and execution/service.py need this conversion.
It lives here (not in routes.py) to avoid forcing execution/ to import
from a route module.

"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, TypedDict
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import Dialect, Row

from elspeth.contracts.composer_state import (
    CompositionEdgePayload,
    CompositionJsonObject,
    CompositionNodePayload,
    CompositionOutputPayload,
    CompositionSourcePayload,
    StoredCompositionMetadataPayload,
)
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer._state_json import thaw_composition_column
from elspeth.web.composer.state import CompositionRestoreError, CompositionState, PipelineMetadata, serialize_stored_metadata
from elspeth.web.composer.yaml_generator import LoweredPipelineDocument, generate_pipeline_dict
from elspeth.web.composer_metadata import read_composer_metadata
from elspeth.web.interpretation_state import (
    StoredDecisionReviewRef,
    metadata_after_decision,
    owed_decisions_after_choice,
    refuse_unregistered_stored_decision_review_refs,
    source_component_id,
    stored_decision_review_refs,
)
from elspeth.web.sessions.models import composition_states_table
from elspeth.web.sessions.protocol import CompositionStateData, CompositionStateRecord, decode_stored_composition_validation_errors
from elspeth.web.sessions.state_envelope import envelope_state_column, unwrap_state_column
from elspeth.web.sessions.time_normalization import restore_utc


def composition_record_from_row(row: Row[Any], *, is_unfinished: bool = False) -> CompositionStateRecord:
    """Admit a whole composition row before a transaction reads any of its components."""
    return CompositionStateRecord(
        id=UUID(row.id),
        session_id=UUID(row.session_id),
        version=row.version,
        source=row.source,
        sources=unwrap_state_column(row.sources),
        nodes=unwrap_state_column(row.nodes),
        edges=unwrap_state_column(row.edges),
        outputs=unwrap_state_column(row.outputs),
        metadata_=unwrap_state_column(row.metadata_),
        is_valid=row.is_valid,
        validation_errors=decode_stored_composition_validation_errors(row.validation_errors),
        created_at=restore_utc(row.created_at),
        derived_from_state_id=UUID(row.derived_from_state_id) if row.derived_from_state_id is not None else None,
        composer_meta=read_composer_metadata(row.composer_meta),
        is_unfinished=is_unfinished,
    ).admitted()


class CompositionSaveColumns(TypedDict):
    """Graph fields of CompositionStateData. The store allocates the version."""

    sources: dict[str, CompositionSourcePayload]
    nodes: list[CompositionNodePayload]
    edges: list[CompositionEdgePayload]
    outputs: list[CompositionOutputPayload]
    metadata_: StoredCompositionMetadataPayload


def composition_save_columns(state: CompositionState) -> CompositionSaveColumns:
    """Select the same graph columns for the save and its in-memory preview."""
    payload = state.to_dict()
    return CompositionSaveColumns(
        sources=payload["sources"],
        nodes=payload["nodes"],
        edges=payload["edges"],
        outputs=payload["outputs"],
        metadata_=payload["metadata"],
    )


def preview_stored_graph(state: CompositionState, dialect: Dialect) -> CompositionState:
    """Restore the candidate through the session JSON codec without allocating a row."""
    data = CompositionStateData(**composition_save_columns(state))

    def round_trip(name: str, value: object) -> object:
        # Use the declared JSON processors. PostgreSQL delegates one or both
        # to the driver, so its driver-specific result processor can be absent.
        column_type = composition_states_table.c[name].type
        encode = column_type.bind_processor(dialect)
        decode = column_type.result_processor(dialect, None)
        if encode is None or decode is None:
            raise TypeError(f"Expected a JSON codec for composition_states.{name}")
        encoded = encode(envelope_state_column(value))
        restored = decode(encoded)
        # A surrogate pair and its scalar have the same JSON spelling. If
        # both were keys, decoding collapsed them and cannot reproduce it.
        if encode(restored) != encoded:
            raise CompositionRestoreError("The session codec cannot preserve the draft's keys.")
        return restored

    # The reader freezes the same columns as a real row. Row identity, time
    # and validation results have no part in graph restoration.
    record = CompositionStateRecord(
        id=UUID(int=0),
        session_id=UUID(int=0),
        version=state.version,
        sources=unwrap_state_column(round_trip("sources", data.sources)),
        nodes=unwrap_state_column(round_trip("nodes", data.nodes)),
        edges=unwrap_state_column(round_trip("edges", data.edges)),
        outputs=unwrap_state_column(round_trip("outputs", data.outputs)),
        metadata_=unwrap_state_column(round_trip("metadata_", data.metadata_)),
        is_valid=False,
        validation_errors=None,
        created_at=datetime.min.replace(tzinfo=UTC),
        derived_from_state_id=None,
    )
    return state_from_record(record)


class CompositionColumnPayload(TypedDict):
    """The complete, pre-admission JSON projection of a session graph."""

    version: int
    sources: CompositionJsonObject
    nodes: list[JsonValue]
    edges: list[JsonValue]
    outputs: list[JsonValue]
    metadata: JsonValue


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


def composition_payload_from_columns(
    *,
    version: int,
    sources: object,
    nodes: object,
    edges: object,
    outputs: object,
    metadata: object,
) -> CompositionColumnPayload:
    """Project stored columns to fresh JSON for admission, not persistence."""
    # SQL NULL means no sources have been authored. CompositionState's wire
    # shape represents the same draft as an explicit empty mapping.
    raw_sources = _thaw_column(sources, "composition.sources") if sources is not None else {}
    if type(raw_sources) is not dict:
        raise CompositionRestoreError("Composition state sources must be a mapping")

    return {
        "version": version,
        "sources": raw_sources,
        "nodes": _state_collection(nodes, "nodes"),
        "edges": _state_collection(edges, "edges"),
        "outputs": _state_collection(outputs, "outputs"),
        "metadata": _thaw_column(metadata, "composition.metadata"),
    }


def composition_payload_from_record(record: CompositionStateRecord) -> CompositionColumnPayload:
    """Project an owned row and keep its required metadata check at this boundary."""
    if record.metadata_ is None:
        msg = f"CompositionStateRecord {record.id} has None metadata_"
        raise CompositionRestoreError(msg)
    return composition_payload_from_columns(
        version=record.version,
        sources=record.sources,
        nodes=record.nodes,
        edges=record.edges,
        outputs=record.outputs,
        metadata=record.metadata_,
    )


def state_from_record(record: CompositionStateRecord) -> CompositionState:
    """Restore a stored row, reporting an unreadable composition as ``CompositionRestoreError``."""
    if record._restored is not None:
        return record._restored
    return CompositionState.from_dict(composition_payload_from_record(record))


def state_from_committed_record(record: CompositionStateRecord) -> CompositionState:
    """Restore an owned checkpoint; an unreadable one is an integrity failure.

    This is the one mapping from a restore refusal to ``AuditIntegrityError``
    for saved rows the caller already owns.
    """
    return _admit_stored_composition(record, "Saved composition state cannot be restored")


def _admit_stored_composition(record: CompositionStateRecord, failure: str) -> CompositionState:
    if record._restored is not None:
        return record._restored
    try:
        state = state_from_record(record)
    except CompositionRestoreError as exc:
        raise AuditIntegrityError(failure) from exc
    object.__setattr__(record, "_decision_refs", _read_decision_refs(state))
    object.__setattr__(record, "_restored", state)
    return state


def require_copyable_state(record: CompositionStateRecord) -> None:
    """Check saved graph structure before copying its raw fields to a new row.

    Retain the original column contents, including null collections. This is
    a representation check, not plugin validation or execution approval.

    A copy would carry every stored review row forward unchanged, so a
    checkpoint holding a decision review this release does not register is
    refused here with :class:`UnregisteredStoredDecisionReviewError` before
    any row is written.
    """
    _admit_stored_composition(record, "Saved composition state cannot be copied")
    require_readable_reviews(record)


def _read_decision_refs(state: CompositionState) -> tuple[StoredDecisionReviewRef, ...]:
    """Parse all review shapes before any decision about registered terms."""
    refs: list[StoredDecisionReviewRef] = []
    try:
        for name, source in state.sources.items():
            refs.extend(stored_decision_review_refs(source, component_id=source_component_id(name)))
        for node in state.nodes:
            refs.extend(stored_decision_review_refs(node, component_id=node.id))
    except (KeyError, TypeError, ValueError) as exc:
        raise AuditIntegrityError("Saved composition state has an unreadable review row") from exc
    return tuple(refs)


def require_readable_reviews(record: CompositionStateRecord) -> None:
    """Check registration at the checkpoint guard, using the admitted terms."""
    refuse_unregistered_stored_decision_review_refs(record.admitted()._decision_refs)


def require_readable_stored_state(record: CompositionStateRecord) -> CompositionState:
    """Admit an owned checkpoint before a durable operation uses it."""
    state = state_from_committed_record(record)
    require_readable_reviews(record)
    return state


def pipeline_dict_from_record(record: CompositionStateRecord) -> LoweredPipelineDocument:
    """Return the canonical runtime/YAML-shape dict for a DB composition row.

    ``CompositionStateRecord`` is raw session storage shape: flat ``nodes`` and
    ``outputs`` collections. Walkers and analyzers should use this adapter
    instead of hand-partitioning those collections or round-tripping through
    YAML text.
    """
    return generate_pipeline_dict(state_from_committed_record(record))


def stored_metadata_after_decision(record: CompositionStateRecord, *, node_id: str, user_term: str) -> StoredCompositionMetadataPayload:
    """The metadata of the draft an accepted decision writes (see ``metadata_after_decision``)."""
    return serialize_stored_metadata(metadata_after_decision(state_from_committed_record(record), node_id=node_id, user_term=user_term))


def with_owed_decisions_of(left: PipelineMetadata, chosen: CompositionStateData) -> CompositionStateData:
    """The draft the user picks, with the note of the draft it replaces (see ``owed_decisions_after_choice``)."""
    if not left.owed_decisions:
        return chosen
    state = CompositionState.from_dict(
        composition_payload_from_columns(
            version=1,
            sources=chosen.sources,
            nodes=chosen.nodes,
            edges=chosen.edges,
            outputs=chosen.outputs,
            metadata=chosen.metadata_,
        )
    )
    return replace(chosen, metadata_=serialize_stored_metadata(owed_decisions_after_choice(left, state).metadata))
