"""A malformed stored blob row cannot become a stale prompt review."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.sessions.prompt_file_approval import (
    PromptApprovalTrigger,
    PromptFileApprovalRequest,
    PromptFileApprovalStale,
    PromptFileUnreadable,
    _blob_record,
    _current_snapshot,
    assert_latest_prompt_file_approvals_attest_surface,
)
from elspeth.web.sessions.protocol import CompositionStateRecord
from tests.unit.web.composer import test_blob_inline_tools as blob_tools

blob_env = blob_tools.blob_env


def _blob(env: dict[str, Any], *, filename: str) -> tuple[UUID, dict[str, str]]:
    result = blob_tools._create_blob(env, filename=filename, content="Prompt content")
    assert result.success
    data = result.data
    assert isinstance(data, Mapping)
    raw_blob_id = data["blob_id"]
    content_hash = data["content_hash"]
    assert isinstance(raw_blob_id, str) and isinstance(content_hash, str)
    blob_id = UUID(raw_blob_id)
    marker = {"blob_ref": str(blob_id), "mode": "inline_content", "sha256": content_hash}
    return blob_id, marker


def _damage_blob(env: dict[str, Any], blob_id: UUID) -> None:
    with env["engine"].begin() as conn:
        conn.exec_driver_sql("PRAGMA ignore_check_constraints = ON")
        try:
            conn.exec_driver_sql("UPDATE blobs SET creation_modality = ? WHERE id = ?", ("invalid-modality", str(blob_id)))
        finally:
            conn.exec_driver_sql("PRAGMA ignore_check_constraints = OFF")


def _unavailable_blob(env: dict[str, Any], fault: str) -> tuple[UUID, dict[str, str]]:
    blob_id, marker = _blob(env, filename="prompt.txt")
    if fault == "missing-row":
        absent = uuid4()
        return absent, {**marker, "blob_ref": str(absent)}
    if fault == "missing-content":
        with env["engine"].begin() as conn:
            record = _blob_record(conn, UUID(env["session_id"]), blob_id)
        path = Path(record.storage_path)
        assert path.is_relative_to(Path(env["data_dir"]))
        path.unlink()
    else:
        assert fault == "corrupt-row"
        _damage_blob(env, blob_id)
    return blob_id, marker


@pytest.mark.parametrize("fault", ["corrupt-row", "missing-row", "missing-content"])
def test_approval_snapshot_distinguishes_corruption_from_stale_custody(blob_env: dict[str, Any], fault: str) -> None:
    blob_id, marker = _unavailable_blob(blob_env, fault)
    request = PromptFileApprovalRequest(
        session_id=UUID(blob_env["session_id"]),
        node_id="node",
        field_path="prompt_template",
        blob_id=blob_id,
        content_sha256=marker["sha256"],
        actor_user_id="test-user",
        trigger=PromptApprovalTrigger.CARD,
    )
    error = AuditIntegrityError if fault == "corrupt-row" else PromptFileApprovalStale
    with blob_env["engine"].begin() as conn, pytest.raises(error):
        _current_snapshot(conn, request, {"prompt_template": marker})


@pytest.mark.parametrize("fault", ["corrupt-row", "missing-row", "missing-content"])
def test_approval_attestation_distinguishes_corruption_from_unreadable_files(blob_env: dict[str, Any], fault: str) -> None:
    _blob_id, marker = _unavailable_blob(blob_env, fault)
    _other_blob_id, other_marker = _blob(blob_env, filename="system.txt")
    state = CompositionStateRecord(
        id=uuid4(),
        session_id=UUID(blob_env["session_id"]),
        version=1,
        nodes=({"id": "node", "options": {"prompt_template": marker, "system_prompt": other_marker}},),
        edges=(),
        outputs=(),
        metadata_={},
        is_valid=True,
        validation_errors=None,
        created_at=datetime.now(UTC),
        derived_from_state_id=None,
    )
    error = AuditIntegrityError if fault == "corrupt-row" else PromptFileUnreadable
    with blob_env["engine"].begin() as conn, pytest.raises(error):
        assert_latest_prompt_file_approvals_attest_surface(conn, state=state, node_id="node")
