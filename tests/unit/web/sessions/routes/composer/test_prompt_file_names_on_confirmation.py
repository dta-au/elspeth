"""Prompt-file confirmation surfaces carry the reviewed file name, not its text."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update
from tests.helpers.session_fences import acquire_compose_context
from tests.unit.web.sessions.routes.composer import test_explicit_approve_accept_review_cards as H

from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.web.sessions.models import prompt_review_snapshots_table

PROMPT_TEXT = "Harmless prompt file text."


async def _upload(harness: H._Harness, filename: str, text: str) -> UUID:
    async with acquire_compose_context(harness.service, harness.session_id) as upload_context:
        record = await harness.blob_service.create_blob(
            session_id=harness.session_id,
            filename=filename,
            content=text.encode(),
            mime_type="text/plain",
            created_by="user",
            session_operation_context=upload_context,
            origin=UserRequest(),
        )
    return record.id


async def _wire(
    harness: H._Harness,
    blob_id: UUID,
    call_id: str,
    *,
    retain_payload: dict[str, Any] | None = None,
) -> None:
    def script(_state: Any, _state_id: Any) -> tuple[Any, ...]:
        responses: list[Any] = [
            H._call(
                "wire_blob_inline_ref",
                {"field_path": f"node:{H.NODE}.options.prompt_template", "blob_id": str(blob_id)},
                call_id,
            )
        ]
        if retain_payload is not None:

            def retain(messages: list[dict[str, Any]]) -> Any:
                retain_payload.update(H._last_tool_payload(messages))
                return H._make_llm_response(content="Bound.")

            responses.append(retain)
        else:
            responses.append(H._make_llm_response(content="Bound."))
        return tuple(responses)

    await H._compose_turn(harness, script, "Use the uploaded prompt file")


@pytest.mark.asyncio
async def test_wire_blob_answer_names_the_file_without_its_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await H._harness(tmp_path, monkeypatch, "auto_commit")
    blob_id = await _upload(harness, "prompt.txt", PROMPT_TEXT)
    payload: dict[str, Any] = {}

    await _wire(harness, blob_id, "wire-file", retain_payload=payload)

    assert payload["success"] is True
    assert payload["data"]["filename"] == "prompt.txt"
    assert PROMPT_TEXT not in repr(payload)


@pytest.mark.asyncio
async def test_closed_prompt_card_keeps_the_reviewed_file_name_after_rebinding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = await H._harness(tmp_path, monkeypatch, "auto_commit")
    blob_id = await _upload(harness, "prompt.txt", PROMPT_TEXT)
    await _wire(harness, blob_id, "wire-first")
    [card] = [item for item in await H._pending_cards(harness) if item.kind.value == "llm_prompt_template"]
    assert "prompt.txt" not in card.llm_draft

    transport = ASGITransport(app=harness.app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        pending = await client.get(f"/api/sessions/{harness.session_id}/interpretations?status=pending")
        pending_card = next(item for item in pending.json()["events"] if item["id"] == str(card.id))
        assert "prompt_file_names" not in pending_card
        opened = await client.get(f"/api/sessions/{harness.session_id}/interpretations/{card.id}/prompt")
        assert opened.status_code == 200, opened.text
        assert opened.json()["bindings"][0]["filename"] == "prompt.txt"
        assert opened.json()["bindings"][0]["text"] == PROMPT_TEXT
        resolved = await client.post(
            f"/api/sessions/{harness.session_id}/interpretations/{card.id}/resolve",
            json={"choice": "accepted_as_drafted", "reviewed_anchor": opened.json()["anchor"]},
        )
        assert resolved.status_code == 200, resolved.text
        assert resolved.json()["event"]["prompt_file_names"] == ["prompt.txt"]
        assert PROMPT_TEXT not in repr(resolved.json()["event"])

        replacement = await _upload(harness, "replacement.txt", "Replacement prompt text.")
        await _wire(harness, replacement, "wire-replacement")
        listed = await client.get(f"/api/sessions/{harness.session_id}/interpretations?status=all")

    assert listed.status_code == 200, listed.text
    closed = next(item for item in listed.json()["events"] if item["id"] == str(card.id))
    assert closed["prompt_file_names"] == ["prompt.txt"]
    assert "replacement.txt" not in repr(closed)
    assert PROMPT_TEXT not in repr(closed)

    with harness.service._engine.begin() as conn:
        conn.exec_driver_sql("DROP TRIGGER IF EXISTS trg_prompt_review_snapshots_no_update")
        conn.execute(
            update(prompt_review_snapshots_table)
            .where(prompt_review_snapshots_table.c.event_id == str(card.id))
            .values(snapshot_json={"version": 1})
        )
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        damaged = await client.get(f"/api/sessions/{harness.session_id}/interpretations?status=all")
    assert damaged.status_code == 200, damaged.text
    assert damaged.json()["omitted_ids"] == [str(card.id)]
    assert len(damaged.json()["events"]) == len(listed.json()["events"]) - 1
