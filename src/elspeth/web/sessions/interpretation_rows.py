"""Decode stored interpretation rows shared by review and retirement operations."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from elspeth.contracts.composer_interpretation import (
    InterpretationChoice,
    InterpretationEventRecord,
    InterpretationKind,
    InterpretationSource,
    InterpretationSurfaceOrigin,
)
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.sessions.time_normalization import restore_utc

if TYPE_CHECKING:
    from sqlalchemy import Row


class PublishedInterpretations(list[InterpretationEventRecord]):
    """Display only. Identify omissions so a refresh can retire a previously displayed value."""

    def __init__(self) -> None:
        super().__init__()
        self.omitted_ids: list[str] = []


def interpretation_event_record_from_row(row: Row[Any], *, sqlite_text: bool = False) -> InterpretationEventRecord:
    """Decode the same evidence before presenting or retiring a pending review."""

    def read_time(value: str | datetime) -> datetime:
        if isinstance(value, datetime):
            return restore_utc(value)
        if not sqlite_text or not isinstance(value, str):
            raise ValueError("Expected a stored timestamp")
        return restore_utc(datetime.fromisoformat(value))

    try:
        return InterpretationEventRecord(
            id=UUID(row.id),
            session_id=UUID(row.session_id),
            composition_state_id=UUID(row.composition_state_id) if row.composition_state_id is not None else None,
            affected_node_id=row.affected_node_id,
            tool_call_id=row.tool_call_id,
            user_term=row.user_term,
            kind=InterpretationKind(row.kind) if row.kind is not None else None,
            llm_draft=row.llm_draft,
            accepted_value=row.accepted_value,
            choice=InterpretationChoice(row.choice),
            created_at=read_time(row.created_at),
            resolved_at=read_time(row.resolved_at) if row.resolved_at is not None else None,
            actor=row.actor,
            model_identifier=row.model_identifier,
            model_version=row.model_version,
            provider=row.provider,
            composer_skill_hash=row.composer_skill_hash,
            arguments_hash=row.arguments_hash,
            hash_domain_version=row.hash_domain_version,
            interpretation_source=InterpretationSource(row.interpretation_source),
            surface_origin=InterpretationSurfaceOrigin(row.surface_origin) if row.surface_origin is not None else None,
            runtime_model_identifier_at_resolve=row.runtime_model_identifier_at_resolve,
            runtime_model_version_at_resolve=row.runtime_model_version_at_resolve,
            approved_prompt_artifact_hash=row.approved_prompt_artifact_hash,
        )
    except ValueError as exc:
        if row.choice == InterpretationChoice.PENDING.value:
            raise AuditIntegrityError(f"Invalid pending interpretation evidence for event {row.id!r}") from exc
        raise
