"""What a session keeps beside its draft: proposals, files and reviews.

A run that is said to change none of it starts with one of each, and compares what they contain. A count alone would miss
a proposal that was decided, a file that was overwritten or a review that was answered.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import Connection, Engine, Table, func, insert, select

from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer.state import CompositionState
from elspeth.web.sessions import service
from elspeth.web.sessions.graph_recovery import checkpoint_data
from elspeth.web.sessions.models import blobs_table, composition_proposals_table, interpretation_events_table
from elspeth.web.sessions.service import SessionServiceImpl
from tests.unit.web.composer.tool_dictionary.observations import ResourceObservation

_TABLES = (composition_proposals_table, blobs_table, interpretation_events_table)
_MADE = datetime(2026, 1, 1, tzinfo=UTC)
SAVED_DRAFT = UUID(int=10, version=4)
_FILE = b"order,total\n1,9.50\n"


@dataclass(frozen=True, slots=True)
class Holdings:
    """How many proposals, files and reviews a session has, and everything that the whole store has of each."""

    counts: tuple[int, int, int]
    contents: tuple[str, str, str]


def _files(folder: Path) -> list[tuple[str, str]]:
    return sorted((str(path.relative_to(folder)), sha256(path.read_bytes()).hexdigest()) for path in folder.rglob("*") if path.is_file())


def held(connection: Connection, session_id: str, data_dir: Path) -> Holdings:
    def count(table: Table) -> int:
        return int(connection.execute(select(func.count()).select_from(table).where(table.c.session_id == session_id)).scalar_one())

    def content(table: Table) -> str:
        return repr([tuple(row) for row in connection.execute(select(table).order_by(table.c.id))])

    proposals, blobs, reviews = _TABLES
    stored = content(blobs) + repr(_files(data_dir / "blobs"))
    return Holdings((count(proposals), count(blobs), count(reviews)), (content(proposals), stored, content(reviews)))


def counted(before: Holdings, after: Holdings, **attempt: Any) -> ResourceObservation:
    proposals, files, reviews = zip(before.counts, after.counts, strict=True)
    names = ("pending_proposals", "blob_writes", "review_writes")
    changed = tuple(name for name, one, other in zip(names, before.contents, after.contents, strict=True) if one != other)
    return ResourceObservation(proposals, files, reviews, changed=changed, **attempt)


async def fill(
    sessions: SessionServiceImpl, engine: Engine, session_id: UUID, data_dir: Path, context: Any, draft: CompositionState
) -> str:
    """Give the session its draft, one waiting proposal, one file and one open review. Returns the name of the saved draft."""
    sid = str(session_id)
    with pytest.MonkeyPatch.context() as patch:
        # A read may name the saved draft in its answer, so that each run has to save it under the same name.
        patch.setattr(service, "uuid", SimpleNamespace(uuid4=lambda: SAVED_DRAFT, UUID=UUID))
        state = await sessions.save_composition_state(
            session_id, checkpoint_data(draft), provenance="session_seed", session_operation_context=context
        )
    assert state.id == SAVED_DRAFT
    name = "orders.csv"
    blob_id = str(UUID(int=11, version=4))
    path = BlobServiceImpl(engine, data_dir)._storage_path(sid, blob_id, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_FILE)
    with engine.begin() as connection:
        connection.execute(
            insert(blobs_table).values(
                id=blob_id,
                session_id=sid,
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
            insert(composition_proposals_table).values(
                id=str(UUID(int=12, version=4)),
                session_id=sid,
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
        connection.execute(
            insert(interpretation_events_table).values(
                id=str(UUID(int=13, version=4)),
                session_id=sid,
                composition_state_id=str(state.id),
                affected_node_id="rate",
                tool_call_id="call_earlier_review",
                user_term="good",
                kind="vague_term",
                llm_draft="A score above 0.8.",
                accepted_value=None,
                choice="pending",
                created_at=_MADE,
                resolved_at=None,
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
    return str(state.id)
