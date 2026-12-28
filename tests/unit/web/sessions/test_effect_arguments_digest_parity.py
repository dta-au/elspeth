"""Composer receipts bind the effective arguments of the committed operation."""

from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import select

from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.core.canonical import stable_hash
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer.authority_hashing import composer_authority_hash
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import composition_proposals_table
from tests.helpers.composer_effect_receipts import EFFECT_RECEIPTS
from tests.helpers.composer_lease import install_fenced_compose_adapter
from tests.helpers.session_fences import fenced_operation_context
from tests.integration.web.composer.test_freeform_proposal_prevalidation import (
    _approval_job,
    _compose_effect_receipt_case,
    _harness,
    _inline_pipeline_args,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "include_optional"),
    [
        pytest.param("create_blob", False, id="create-null-description"),
        pytest.param("create_blob", True, id="create-with-description"),
        pytest.param("report_composer_bug", False, id="report-null-defaults"),
        pytest.param("report_composer_bug", True, id="report-with-guidance-and-tool"),
        pytest.param("update_blob", False, id="update-canonical-id-and-content"),
        pytest.param("delete_blob", False, id="delete-canonical-id"),
    ],
)
async def test_flat_receipt_hash_covers_effective_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_name: str, include_optional: bool
) -> None:
    """Dropping a field, omitting a null default or hashing the wire UUID must fail."""
    install_fenced_compose_adapter(monkeypatch)
    harness = _harness(tmp_path, engine=create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}"))
    session_id = UUID(harness.session_id)
    expected: dict[str, str | None]
    try:
        if tool_name == "create_blob":
            args = {"filename": "notes.txt", "mime_type": "text/plain", "content": "Session notes.\n"}
            if include_optional:
                args["description"] = "Meeting notes"
            expected = {
                "filename": "notes.txt",
                "mime_type": "text/plain",
                "content": "Session notes.\n",
                "description": "Meeting notes" if include_optional else None,
            }
        elif tool_name == "report_composer_bug":
            args = {"summary": "Wrong label", "expected_behavior": "Show filename", "observed_behavior": "Shows description"}
            if include_optional:
                args.update(guidance_reference="File listing", related_tool="list_blobs")
            expected = {
                "summary": "Wrong label",
                "expected_behavior": "Show filename",
                "observed_behavior": "Shows description",
                "guidance_reference": "File listing" if include_optional else None,
                "related_tool": "list_blobs" if include_optional else None,
            }
        else:
            await harness.sessions.update_composer_preferences(
                session_id, trust_mode="auto_commit", density_default="high", actor="user:proposal-prevalidation-user"
            )
            with fenced_operation_context(harness.engine, harness.session_id, operation_kind=SessionOperationKind.CREATE) as seed:
                blob = await EFFECT_RECEIPTS.create_test_blob(BlobServiceImpl(harness.engine, tmp_path), seed, created_by="assistant")
            args = {"blob_id": blob.id.hex.upper()}
            expected = {"blob_id": str(blob.id)}
            if tool_name == "update_blob":
                args["content"] = "Replacement notes.\n"
                expected["content"] = "Replacement notes.\n"

        with fenced_operation_context(
            harness.engine, harness.session_id, owner_instance_id=harness.sessions.session_operation_owner_instance_id
        ) as context:
            await _compose_effect_receipt_case(
                harness,
                tmp_path,
                monkeypatch,
                context=context,
                call_id=f"call_{tool_name}",
                tool_name=tool_name,
                arguments=args,
                fail_audit=False,
            )
        (finding,) = await harness.sessions.read_composer_effect_receipts(session_id)
        assert finding.receipt.arguments_hash == stable_hash(expected)
    finally:
        harness.engine.dispose()


@pytest.mark.asyncio
async def test_approval_receipt_matches_rebound_proposal_with_ordered_branches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hashing before the inline rewrite or losing coalesce order must fail."""
    install_fenced_compose_adapter(monkeypatch)
    harness = _harness(tmp_path, engine=create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}"))
    args = _inline_pipeline_args(tmp_path)
    args["source"]["on_success"] = "rows"
    args["nodes"] = [
        {
            "id": "split",
            "node_type": "gate",
            "on_error": "discard",
            "input": "rows",
            "condition": "True",
            "routes": {"true": "fork", "false": "fork"},
            "fork_to": ["zeta", "alpha"],
        },
        {
            "id": "merge",
            "node_type": "coalesce",
            "input": "zeta",
            "on_success": "main",
            "branches": {"zeta": "zeta", "alpha": "alpha"},
        },
    ]
    raw_hash = composer_authority_hash(args)
    try:
        with _approval_job(harness) as context:
            attempt_id = await _compose_effect_receipt_case(
                harness,
                tmp_path,
                monkeypatch,
                context=context,
                call_id="ordered-approval",
                tool_name="set_pipeline",
                arguments=args,
                fail_audit=False,
            )
        (finding,) = await harness.sessions.read_composer_effect_receipts(UUID(harness.session_id))
        assert finding.outcome == "proposal_backed"
        receipt = finding.receipt
        assert receipt.provider_attempt_id == attempt_id
        with harness.engine.connect() as connection:
            proposal = connection.execute(select(composition_proposals_table)).one()
        assert str(receipt.proposal_locator) == proposal.id
        assert receipt.arguments_hash == proposal.tool_arguments_hash != raw_hash
        stored = proposal.arguments_json
        assert stored["source"]["blob_id"] == receipt.blob_id
        merge = next(node for node in stored["nodes"] if node["id"] == "merge")
        assert list(merge["branches"]) == ["zeta", "alpha"]
        assert composer_authority_hash(stored) == receipt.arguments_hash
        merge["branches"] = {"alpha": "alpha", "zeta": "zeta"}
        assert composer_authority_hash(stored) != receipt.arguments_hash
    finally:
        harness.engine.dispose()
