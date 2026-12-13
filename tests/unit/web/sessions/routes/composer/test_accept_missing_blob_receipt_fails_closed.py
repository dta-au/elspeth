"""Accepting a blob-only proposal whose applied-effect receipt is missing fails closed.

A ``delete_blob`` proposal is accepted by replaying the tool, which deletes
the blob and, in the same metadata transaction, writes the durable receipt
that binds the deletion to this proposal. The session service then refuses
to accept a blob-only proposal without that receipt.

The test injects the one condition that reaches that refusal: the deletion
completes and reports success, but no receipt for this proposal is written.
It is an injected producer fault, not a reproduced production sequence. The
fault sits at the repository's receipt writer; the service's own check is
left as it is.

The answer is a deliberate 500, not a 409. A 409 tells the client the state
moved and a retry may succeed; here the blob is already gone with no record
tying its deletion to the proposal, so the server must not present it as an
ordinary conflict.

This file imports only names that exist before the change it covers, so it
can be run against the code without that change.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import pytest
from fastapi import FastAPI
from sqlalchemy import func, select
from tests.fixtures.audit_hashing import fake_sha256
from tests.unit.web._sync_asgi_client import SyncASGITestClient
from tests.unit.web.sessions.test_blob_proposal_accept import (
    _admit_test_blob_effect,
    _create_test_blob,
    _create_test_proposal,
    _make_app,
    _save_composition_state,
)

from elspeth.contracts.blobs import BlobRecord
from elspeth.contracts.hashing import stable_hash
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.coordination.repository import _RepositoryBlobMutations
from elspeth.web.sessions.models import (
    composition_states_table,
    proposal_blob_effect_receipts_table,
    proposal_events_table,
)
from elspeth.web.sessions.protocol import CompositionStateData
from elspeth.web.sessions.service import SessionServiceImpl


@dataclass(frozen=True, slots=True)
class _StagedDeletion:
    """A blob deletion proposal staged on the current head, with its receipt writer disabled."""

    app: FastAPI
    service: SessionServiceImpl
    session_id: UUID
    state_id: UUID
    proposal_id: UUID
    blob_id: UUID
    blob_path: Path
    receipt_writes: list[tuple[UUID | None, str, UUID]]


def _stage_deletion_without_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _StagedDeletion:
    app, service = _make_app(tmp_path)
    blob_service = BlobServiceImpl(service._engine, tmp_path)
    session = asyncio.run(service.create_session("alice", "Blob deletion without receipt", "local"))
    session_id = session.id
    state_record = asyncio.run(
        _save_composition_state(
            service,
            session_id,
            CompositionStateData(metadata_={"name": "Blob deletion without receipt", "description": ""}, is_valid=True),
            provenance="session_seed",
        )
    )
    blob = asyncio.run(_create_test_blob(service, blob_service, session_id, filename="obsolete.txt", content=b"obsolete content"))
    arguments = {"blob_id": str(blob.id)}
    _admit_test_blob_effect(service, blob_service, session_id, tmp_path, "delete_blob", arguments)
    # Staged on the current head, so the base check passes and the only thing
    # the accept can refuse is the missing receipt.
    proposal = asyncio.run(
        _create_test_proposal(
            service,
            session_id=session_id,
            tool_call_id="call_delete_blob",
            tool_name="delete_blob",
            summary="Delete the obsolete blob.",
            rationale="Requested by the current composer turn.",
            affects=("blob",),
            arguments_json=arguments,
            arguments_redacted_json=arguments,
            base_state_id=state_record.id,
            actor="composer-web:user:alice",
            tool_arguments_hash=stable_hash(arguments),
            user_message_id=None,
            composer_model_identifier="openai/gpt-5-mini",
            composer_model_version="gpt-5-mini-2026-05-01",
            composer_provider="openai",
            composer_skill_hash=fake_sha256("composer-skill"),
        )
    )

    receipt_writes: list[tuple[UUID | None, str, UUID]] = []

    def deletion_without_receipt(
        _mutations: _RepositoryBlobMutations,
        *,
        accepting_proposal_id: UUID | None,
        tool_name: str,
        blob_id: UUID,
        result_blob: BlobRecord,
    ) -> None:
        # The deletion commit reaches its receipt write, and no receipt is written.
        receipt_writes.append((accepting_proposal_id, tool_name, blob_id))

    monkeypatch.setattr(_RepositoryBlobMutations, "_record_applied_blob_proposal_effect", deletion_without_receipt)
    return _StagedDeletion(
        app=app,
        service=service,
        session_id=session_id,
        state_id=state_record.id,
        proposal_id=proposal.id,
        blob_id=blob.id,
        blob_path=Path(blob.storage_path),
        receipt_writes=receipt_writes,
    )


def _assert_deleted_and_nothing_accepted(staged: _StagedDeletion) -> None:
    service = staged.service
    # The replayed deletion ran to its commit for this proposal, and the blob is gone.
    assert staged.receipt_writes == [(staged.proposal_id, "delete_blob", staged.blob_id)]
    assert not staged.blob_path.exists()
    # Nothing was accepted: no receipt, no accepted event, the proposal is still
    # pending, and the head is the state it was staged on.
    stored = asyncio.run(service.list_composition_proposals(staged.session_id))
    assert [(item.id, item.status) for item in stored] == [(staged.proposal_id, "pending")]
    with service._engine.connect() as connection:
        assert connection.execute(select(func.count()).select_from(proposal_blob_effect_receipts_table)).scalar_one() == 0
        accepted_events = connection.execute(
            select(func.count())
            .select_from(proposal_events_table)
            .where(proposal_events_table.c.proposal_id == str(staged.proposal_id))
            .where(proposal_events_table.c.event_type == "proposal.accepted")
        ).scalar_one()
        assert accepted_events == 0
        assert (
            connection.execute(
                select(func.count())
                .select_from(composition_states_table)
                .where(composition_states_table.c.session_id == str(staged.session_id))
            ).scalar_one()
            == 1
        )
    head = asyncio.run(service.get_current_state(staged.session_id))
    assert head is not None
    assert head.id == staged.state_id


def test_accepted_blob_deletion_without_its_receipt_is_a_server_fault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Injected missing receipt after deletion is an integrity fault; fails closed.

    The accept answers 500 and commits nothing: the proposal stays pending
    with no accepted event, no receipt exists, and the head is the state the
    proposal was staged on. The blob deletion itself did run, which is why a
    conflict answer would mislead.
    """
    staged = _stage_deletion_without_receipt(tmp_path, monkeypatch)

    client = SyncASGITestClient(staged.app, raise_server_exceptions=False)
    response = client.post(f"/api/sessions/{staged.session_id}/proposals/{staged.proposal_id}/accept")

    assert response.status_code == 500, response.text
    _assert_deleted_and_nothing_accepted(staged)


def test_the_server_fault_is_the_session_services_receipt_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The 500 above comes from the service's own receipt refusal, not from another fault.

    The same request with server exceptions raised surfaces the exception the
    route lets through. The service refuses a blob-only acceptance without its
    receipt with a plain ``ValueError`` (a broken invariant, not an owned
    refusal type). In this setup the base matches the head and a head exists,
    so that refusal is the only plain ``ValueError`` the acceptance can raise.
    The type is checked exactly; no message text is matched.
    """
    staged = _stage_deletion_without_receipt(tmp_path, monkeypatch)

    client = SyncASGITestClient(staged.app, raise_server_exceptions=True)
    with pytest.raises(ValueError) as caught:
        client.post(f"/api/sessions/{staged.session_id}/proposals/{staged.proposal_id}/accept")

    assert caught.type is ValueError
    _assert_deleted_and_nothing_accepted(staged)
