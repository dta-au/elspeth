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
from itertools import chain
from typing import TypedDict

from pydantic import JsonValue

from elspeth.contracts.composer_state import CompositionJsonObject, StoredCompositionMetadataPayload
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer._state_json import thaw_composition_column
from elspeth.web.composer.state import CompositionRestoreError, CompositionState, PipelineMetadata, serialize_stored_metadata
from elspeth.web.composer.yaml_generator import LoweredPipelineDocument, generate_pipeline_dict
from elspeth.web.interpretation_state import (
    metadata_after_decision,
    owed_decisions_after_choice,
    parse_interpretation_requirements,
    refuse_unregistered_stored_decision_pipeline,
    refuse_unregistered_stored_decision_reviews,
)
from elspeth.web.sessions.protocol import CompositionStateData, CompositionStateRecord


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
        msg = f"CompositionStateRecord {record.id} has None metadata_ — database corruption or migration gap"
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
    return CompositionState.from_dict(composition_payload_from_record(record))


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

    A copy would carry every stored review row forward unchanged, so a
    checkpoint holding a decision review this release does not register is
    refused here with :class:`UnregisteredStoredDecisionReviewError` before
    any row is written.
    """
    try:
        state = state_from_record(record)
    except CompositionRestoreError as exc:
        raise AuditIntegrityError("Saved composition state cannot be copied") from exc
    require_readable_reviews(state)


def refuse_unregistered_stored_decision_record(record: CompositionStateRecord) -> None:
    """Refuse a stored composition state record whose raw nodes or sources hold an unregistered decision review.

    Reads the record's stored component JSON without restoring the whole
    state, so a reader that does not otherwise hydrate the record (a fork
    point, a revert target, an attested checkpoint) observes the review.
    """
    refuse_unregistered_stored_decision_pipeline({"nodes": record.nodes, "sources": record.sources})


def require_readable_reviews(state: CompositionState) -> None:
    """Validate every stored row before classifying an earlier-release term."""
    for options in chain((source.options for source in state.sources.values()), (node.options for node in state.nodes)):
        try:
            parse_interpretation_requirements(options)
        except (KeyError, TypeError, ValueError) as exc:
            raise AuditIntegrityError("Saved composition state has an unreadable review row") from exc
    refuse_unregistered_stored_decision_reviews(state)


def require_readable_stored_state(record: CompositionStateRecord) -> CompositionState:
    """Admit an owned checkpoint before a durable operation uses it."""
    state = state_from_committed_record(record)
    require_readable_reviews(state)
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
