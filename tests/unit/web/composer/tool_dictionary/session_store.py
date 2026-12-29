"""Everything that a session keeps in its store, before and after a call.

The tables come from the live schema, so that a new one is watched from its first day. A run that is said to leave
something alone starts with a row of it, and compares what the row contains. A count alone would miss a proposal that was
decided, a file that was overwritten or a review that was answered.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import Connection, Engine, insert, select

from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer.state import CompositionState
from elspeth.web.coordination.approval_authority import ApprovalSupersession
from elspeth.web.coordination.repository import _SessionOperationAuthorityRepository
from elspeth.web.sessions import service
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.graph_recovery import checkpoint_data
from elspeth.web.sessions.models import (
    approvals_table,
    blobs_table,
    composition_proposals_table,
    interpretation_events_table,
    metadata,
    sessions_table,
)
from elspeth.web.sessions.service import SessionServiceImpl
from tests.fixtures.identities import ensure_test_identity
from tests.unit.web.composer.tool_dictionary.drafts import REVIEWED_TERM, STEP
from tests.unit.web.composer.tool_dictionary.observations import Missing, ResourceObservation

# The files of a session lie beside its tables. They are compared like one more table.
STORED_FILES = "stored_files"
TABLES = (*sorted(metadata.tables), STORED_FILES)
_MADE = datetime(2026, 1, 1, tzinfo=UTC)
SAVED_DRAFT = UUID(int=10, version=4)
_FILE = b"order,total\n1,9.50\n"
_APPROVER = "test-approver"


def call_writes(resources: ResourceObservation, *, staged: bool = False) -> dict[str, int]:
    """Keep changes of row content even when the number of rows stays the same."""
    assert not isinstance(resources.held, Missing)
    assert not isinstance(resources.changed, Missing)
    populated = {"composition_states", "approvals", "sessions", "blobs", "interpretation_events", STORED_FILES}
    if not staged:
        populated.add("composition_proposals")
    assert populated <= set(resources.held)
    routine = {"chat_messages.added", "sessions.updated_at", "token_usage_ledger.added", "quota_provider_attempts.reserved_or_settled"}
    return {name: after - before for name, before, after in resources.changed if name not in routine}


@dataclass(frozen=True, slots=True)
class Holdings:
    """How many rows each table of the whole store has, and what they contain."""

    rows: Mapping[str, int]
    contents: Mapping[str, Counter[str]]
    sessions: Mapping[str, Mapping[str, Any]]
    attempts: Mapping[str, Mapping[str, Any]]


def _files(folder: Path) -> list[str]:
    return sorted(
        repr((str(path.relative_to(folder)), sha256(path.read_bytes()).hexdigest())) for path in folder.rglob("*") if path.is_file()
    )


def held(connection: Connection, data_dir: Path) -> Holdings:
    found: dict[str, list[str]] = {}
    sessions: dict[str, Mapping[str, Any]] = {}
    attempts: dict[str, Mapping[str, Any]] = {}
    for name, table in metadata.tables.items():
        rows = connection.execute(select(table)).all()
        found[name] = [repr(tuple(row)) for row in rows]
        if name == "sessions":
            sessions = {row.id: row._asdict() for row in rows}
        if name == "quota_provider_attempts":
            attempts = {row.attempt_id: row._asdict() for row in rows}
    found[STORED_FILES] = _files(data_dir / "blobs")
    return Holdings(
        {name: len(items) for name, items in found.items()},
        {name: Counter(items) for name, items in found.items()},
        sessions,
        attempts,
    )


def _only_settled(before: Holdings, after: Holdings) -> bool:
    """The pending request may acquire its settlement time and ledger link together. Settled rows stay intact."""
    for key, old in before.attempts.items():
        if key not in after.attempts:
            return False
        current = after.attempts[key]
        if old == current:
            continue
        if old["settled_at"] is not None or current["settled_at"] is None or current["ledger_entry_id"] is None:
            return False
        if {**current, "settled_at": None, "ledger_entry_id": None} != old:
            return False
    return True


def _changes(name: str, before: Holdings, after: Holdings) -> tuple[str, ...]:
    """Name a routine write only when it accounts for the entire difference, including every earlier row."""
    if name == "sessions" and before.sessions.keys() == after.sessions.keys():
        # Match by primary key. Adding, replacing or removing a row remains a table change.
        columns = {
            column
            for sid, row in before.sessions.items()
            for column, value in row.items()
            if repr(value) != repr(after.sessions[sid][column])
        }
        return tuple(f"sessions.{column}" for column in sorted(columns))
    if name in ("chat_messages", "token_usage_ledger") and before.contents[name] < after.contents[name]:
        return (f"{name}.added",)
    if name == "quota_provider_attempts" and _only_settled(before, after):
        return ("quota_provider_attempts.reserved_or_settled",)
    return (name,)


def counted(before: Holdings, after: Holdings, **attempt: Any) -> ResourceObservation:
    """What the call could have changed, and what it changed. A table without a row before the call shows nothing."""
    return ResourceObservation(
        held=tuple(name for name in TABLES if before.rows[name]),
        changed=tuple(
            (change, before.rows[name], after.rows[name])
            for name in TABLES
            if before.contents[name] != after.contents[name]
            for change in _changes(name, before, after)
        ),
        **attempt,
    )


async def assert_published(sessions: SessionServiceImpl, session_id: UUID, expected_id: str | None) -> None:
    """The session row and the page's graph reader must identify the intended version."""
    with sessions._engine.connect() as connection:
        published = connection.execute(select(sessions_table.c.current_state_id).where(sessions_table.c.id == str(session_id))).scalar_one()
    assert published == expected_id
    page = await sessions.read_current_composition_graph(session_id)
    assert page.hydration_error is None
    assert page.head.state_id == (UUID(expected_id) if expected_id is not None else None)
    assert (str(page.record.id) if page.record is not None else None) == expected_id


async def stored_draft(sessions: SessionServiceImpl, session_id: UUID) -> CompositionState:
    """The draft as the store has it now."""
    record = await sessions.get_current_state(session_id)
    assert record is not None
    return state_from_record(record)


async def fill(
    sessions: SessionServiceImpl, engine: Engine, session_id: UUID, data_dir: Path, context: Any, draft: CompositionState
) -> CompositionState:
    """Give the session its draft, and a row of each thing that a call might change beside it. Returns the saved draft."""
    with pytest.MonkeyPatch.context() as patch:
        # A read may name the saved draft in its answer, so that each run has to save it under the same name.
        patch.setattr(service, "uuid", SimpleNamespace(uuid4=lambda: SAVED_DRAFT, UUID=UUID))
        state = await sessions.save_composition_state(
            session_id, checkpoint_data(draft), provenance="session_seed", session_operation_context=context
        )
    assert state.id == SAVED_DRAFT
    with engine.begin() as connection:
        add_waiting_proposal(connection, str(session_id))
        add_rows(connection, engine, str(session_id), str(state.id), data_dir, finished=bool(draft.outputs))
    return state_from_record(state)


def record_retired_approvals(sessions: SessionServiceImpl) -> list[ApprovalSupersession]:
    """A new version of the draft retires an open request for approval. The product refuses that if nobody records it."""
    retired: list[ApprovalSupersession] = []
    authority = sessions.session_operation_authority
    assert isinstance(authority, _SessionOperationAuthorityRepository)
    sessions._approval_supersession_recorder = authority._approval_supersession_recorder = retired.append
    return retired


def add_waiting_proposal(connection: Connection, session_id: str) -> None:
    connection.execute(
        insert(composition_proposals_table).values(
            id=str(UUID(int=12, version=4)),
            session_id=session_id,
            tool_call_id="call_earlier_edit",
            tool_name="set_metadata",
            status="pending",
            summary="Name the pipeline",
            rationale="Requested earlier",
            affects=["metadata"],
            arguments_json={"patch": {"name": "Earlier"}},
            arguments_redacted_json={"patch": {"name": "Earlier"}},
            created_at=_MADE,
            updated_at=_MADE,
        )
    )


def add_rows(connection: Connection, engine: Engine, session_id: str, state_id: str, data_dir: Path, *, finished: bool) -> None:
    """One file, one review of the draft's step and one request to approve a run.

    Only a finished draft can wait for the approval of a run, and only an unfinished one has an open review.
    """
    name = "orders.csv"
    blob_id = str(UUID(int=11, version=4))
    path = BlobServiceImpl(engine, data_dir)._storage_path(session_id, blob_id, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_FILE)
    connection.execute(
        insert(blobs_table).values(
            id=blob_id,
            session_id=session_id,
            filename=name,
            mime_type="text/csv",
            size_bytes=len(_FILE),
            content_hash=sha256(_FILE).hexdigest(),
            storage_path=str(path),
            created_at=_MADE,
            created_by="user",
            status="ready",
        )
    )
    connection.execute(
        insert(interpretation_events_table).values(
            id=str(UUID(int=13, version=4)),
            session_id=session_id,
            composition_state_id=state_id,
            affected_node_id=STEP,
            tool_call_id="call_earlier_review",
            user_term=REVIEWED_TERM,
            kind="vague_term",
            llm_draft="everyone",
            accepted_value="new users" if finished else None,
            choice="amended" if finished else "pending",
            created_at=_MADE,
            resolved_at=_MADE if finished else None,
            actor="composer-llm",
            model_identifier="test/model",
            model_version="1",
            provider="test",
            composer_skill_hash="a" * 64,
            arguments_hash=None,
            hash_domain_version=None,
            interpretation_source="user_approved",
            surface_origin="composer_llm",
        )
    )
    author = connection.execute(
        select(metadata.tables["sessions"].c.user_id).where(metadata.tables["sessions"].c.id == session_id)
    ).scalar_one()
    ensure_test_identity(connection, identity_id=_APPROVER)
    connection.execute(
        insert(approvals_table).values(
            approval_id=str(UUID(int=14, version=4)),
            session_id=session_id,
            state_id=state_id,
            binding_json={
                "config_hash": "a" * 64,
                "canonical_version": "1",
                "runtime_val_manifest_sha256": "a" * 64,
                "openrouter_catalog_sha256": "a" * 64,
                "binding_generation_fingerprint": "a" * 64,
                "policy_hash": "a" * 64,
            },
            requested_by_identity_id=author,
            approver_identity_id=_APPROVER,
            requested_at=_MADE,
            decided_at=None if finished else _MADE,
            decision=None if finished else "superseded",
        )
    )
