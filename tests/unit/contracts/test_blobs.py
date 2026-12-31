"""Pin blob storage contracts that must live at L0."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import get_args
from uuid import uuid4

import pytest

from elspeth.contracts.blobs import (
    ALLOWED_MIME_TYPES,
    AllowedMimeType,
    BlobActiveRunError,
    BlobContentMissingError,
    BlobDeletionPlan,
    BlobError,
    BlobIntegrityError,
    BlobNotFoundError,
    BlobQuotaExceededError,
    BlobRecord,
    BlobReplacementPlan,
    BlobServiceProtocol,
    BlobStateError,
    blob_record_snapshot_hash,
)
from elspeth.contracts.enums import CreationModality
from elspeth.contracts.session_operation import SessionOperationKind


def test_allowed_mime_types_at_l0() -> None:
    """The MIME contract is importable without touching the web layer."""
    assert "text/csv" in ALLOWED_MIME_TYPES
    assert "application/json" in ALLOWED_MIME_TYPES
    assert "text/plain" in ALLOWED_MIME_TYPES
    assert isinstance(ALLOWED_MIME_TYPES, frozenset)


def test_allowed_mime_type_literal_get_args_consistency() -> None:
    """Anti-drift: the Literal alias and frozenset are co-derived."""
    assert frozenset(get_args(AllowedMimeType)) == ALLOWED_MIME_TYPES


def test_blob_exception_family_lives_at_l0() -> None:
    """Core inline blob resolution catches these without importing L3 web code."""
    for cls in (
        BlobNotFoundError,
        BlobActiveRunError,
        BlobQuotaExceededError,
        BlobStateError,
        BlobIntegrityError,
        BlobContentMissingError,
    ):
        assert issubclass(cls, BlobError)
        assert cls.__module__ == "elspeth.contracts.blobs"


def test_blob_service_protocol_lives_at_l0() -> None:
    """The L1 inline resolver can type against blob service without an upward import."""
    assert BlobServiceProtocol.__module__ == "elspeth.contracts.blobs"


def _deletion_plan() -> BlobDeletionPlan:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    return BlobDeletionPlan(
        blob_id=uuid4(),
        session_id=uuid4(),
        storage_path="data.csv",
        tombstone_path="tombstone.csv",
        operation_id="operation",
        operation_epoch=1,
        operation_kind=SessionOperationKind.COMPOSE,
        phase="intent",
        blob_snapshot_hash="a" * 64,
        expected_file_present=False,
        expected_file_size=None,
        expected_file_hash=None,
        created_at=now,
        updated_at=now,
        blob=None,
    )


def _replacement_plan() -> BlobReplacementPlan:
    deletion = _deletion_plan()
    old = BlobRecord(
        id=deletion.blob_id,
        session_id=deletion.session_id,
        filename="data.csv",
        mime_type="text/csv",
        size_bytes=10,
        content_hash="a" * 64,
        storage_path=deletion.storage_path,
        created_at=deletion.created_at,
        created_by="user",
        source_description=None,
        status="ready",
        creation_modality=CreationModality.VERBATIM,
        created_from_message_id=None,
        creating_model_identifier=None,
        creating_model_version=None,
        creating_provider=None,
        creating_composer_skill_hash=None,
        creating_arguments_hash=None,
    )
    replacement = replace(old, size_bytes=11, content_hash="b" * 64)
    return BlobReplacementPlan(
        replacement_id=uuid4(),
        blob_id=deletion.blob_id,
        session_id=deletion.session_id,
        storage_path=deletion.storage_path,
        staging_path="staging.csv",
        backup_path="backup.csv",
        operation_id=deletion.operation_id,
        operation_epoch=deletion.operation_epoch,
        operation_kind=deletion.operation_kind,
        lease_token="lease",
        owner_instance_id="worker",
        phase="intent",
        old_blob_snapshot_hash=blob_record_snapshot_hash(old),
        replacement_blob_snapshot_hash=blob_record_snapshot_hash(replacement),
        created_at=deletion.created_at,
        updated_at=deletion.updated_at,
        old_blob=old,
        replacement_blob=replacement,
    )


def test_deletion_and_replacement_keep_distinct_phases() -> None:
    deletion = _deletion_plan()
    for phase in ("intent", "staged", "purge_pending"):
        assert replace(deletion, phase=phase).phase == phase
    for phase in ("swap_pending", "unlisted"):
        with pytest.raises(ValueError, match=r"BlobDeletionPlan\.phase is invalid"):
            replace(deletion, phase=phase)

    replacement = _replacement_plan()
    for phase in ("intent", "swap_pending", "purge_pending"):
        current = replace(replacement, phase=phase)
        assert current.phase == phase
        current.require_current_metadata(current.replacement_blob if phase == "purge_pending" else current.old_blob)
    for phase in ("staged", "unlisted"):
        with pytest.raises(ValueError, match=r"BlobReplacementPlan\.phase is invalid"):
            replace(replacement, phase=phase)
