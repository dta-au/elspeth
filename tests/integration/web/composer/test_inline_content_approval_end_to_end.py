"""Inline source content becomes a stored file that the user can check and accept.

The message arrives over HTTP and the durable Composer job runs the turn. Only
the provider's replies are scripted.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import UUID

import litellm
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from elspeth.contracts.composer_effect_receipts import EffectKind
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.blobs.routes import create_blobs_router
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer.service import ComposerAvailability, ComposerServiceImpl
from elspeth.web.composer.tools.wire_projection import encode_semantic_arguments
from elspeth.web.sessions.models import blobs_table, composer_async_operations_table
from tests.helpers.composer_operations import message_body, submit_and_settle
from tests.unit.web.sessions.test_routes import _make_app
from tests.unit.web.sessions.test_run_composer_turn import _seed_output_only_draft

_CONTENT = "value\n42\n"


def _pipeline(tmp_path: Path, session_id: str) -> dict[str, Any]:
    return {
        "source": {
            "plugin": "csv",
            "on_success": "main",
            "options": {"schema": {"mode": "observed"}},
            "on_validation_failure": "discard",
            "inline_blob": {"filename": "input.csv", "mime_type": "text/csv", "content": _CONTENT},
        },
        "nodes": [],
        "edges": [],
        "outputs": [
            {
                "sink_name": "main",
                "plugin": "json",
                "options": {
                    "path": str(tmp_path / "outputs" / session_id / "out.jsonl"),
                    "format": "jsonl",
                    "schema": {"mode": "observed"},
                    "mode": "write",
                    "collision_policy": "fail_if_exists",
                },
                "on_write_failure": "discard",
            }
        ],
        "metadata": {"name": "Inline rows"},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool_name", "seeded"), [("emit_pipeline_proposal", False), ("set_pipeline", True)], ids=["planner", "loop"])
async def test_inline_content_is_stored_previewed_and_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_name: str, seeded: bool
) -> None:
    app, sessions = _make_app(tmp_path)
    engine = app.state.session_engine
    app.state.settings = app.state.settings.model_copy(update={"composer_prompt_guard_mode": "debug-when-unconfigured"})
    app.state.blob_service = BlobServiceImpl(engine, tmp_path)
    app.include_router(create_blobs_router())
    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **kwargs: ComposerAvailability(available=True, model=kwargs["model"], provider="test"),
    )
    composer = ComposerServiceImpl.for_trained_operator(
        app.state.catalog_service, app.state.settings, sessions_service=sessions, session_engine=engine
    )
    app.state.composer_service = composer
    app.state.interpretation_surfacing = composer._interpretation_surfacing
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            session_id = (await client.post("/api/sessions", json={"title": "Inline rows"})).json()["id"]
            url = f"/api/sessions/{session_id}"
            preferences = {"trust_mode": "explicit_approve", "density_default": "high"}
            assert (await client.patch(f"{url}/composer/preferences", json=preferences)).status_code == 200
            pipeline = _pipeline(tmp_path, session_id)
            state_id = None
            if seeded:
                # A draft with only an output sends the request to the compose loop, not the planner.
                state_id = (await _seed_output_only_draft(app, sessions, UUID(session_id))).id
            offered: list[set[str]] = []

            async def provider(**kwargs: Any) -> litellm.ModelResponse:
                message: dict[str, Any] = {"role": "assistant", "content": "Please check the proposal."}
                if kwargs["model"] == app.state.settings.composer_advisor_model:
                    verdict = {"verdict": "CLEAN", "category": "other", "steps": [], "findings": "CLEAN", "note": None}
                    if kwargs["response_format"]["json_schema"]["name"] == "advisor_end_response":
                        verdict["publication_verdict"] = "ADMIT"
                    message["content"] = json.dumps(verdict)
                else:
                    tools = {tool["function"]["name"]: tool["function"] for tool in kwargs["tools"]}
                    offered.append(set(tools))
                    if len(offered) == 1:
                        wire = {"pipeline": pipeline}
                        if seeded:
                            dialect = ToolContractDialect.OPENAI_STRICT if "strict" in tools[tool_name] else ToolContractDialect.NONE
                            wire = encode_semantic_arguments(tool_name, dialect, pipeline)
                        call = {"name": tool_name, "arguments": json.dumps(wire)}
                        message = {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [{"id": "call_inline", "type": "function", "function": call}],
                        }
                return litellm.ModelResponse(
                    model=kwargs["model"],
                    choices=[{"index": 0, "message": message, "finish_reason": "tool_calls" if "tool_calls" in message else "stop"}],
                    usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                )

            monkeypatch.setattr(litellm, "acompletion", provider)

            settled = await submit_and_settle(
                client, app, path=f"{url}/messages", body=message_body("Build a pipeline from these rows.", state_id=state_id)
            )
            assert settled.final.json()["status"] == "completed", settled.final.text
            assert tool_name in offered[0]

            # The proposal waits, names the stored file and shows none of its content.
            (proposal,) = (await client.get(f"{url}/proposals")).json()
            assert (proposal["tool_name"], proposal["status"]) == ("set_pipeline", "pending")
            assert _CONTENT not in json.dumps(proposal, ensure_ascii=False).replace("\\n", "\n")
            with engine.connect() as conn:
                blob_id = conn.execute(select(blobs_table.c.id).where(blobs_table.c.session_id == session_id)).scalar_one()
                job = conn.execute(select(composer_async_operations_table)).mappings().one()
            assert blob_id in json.dumps(proposal["arguments_redacted_json"])
            (finding,) = await sessions.read_composer_effect_receipts(UUID(session_id))
            # The loop reserves the proposal before it stores the file, so its receipt names that proposal.
            expected = (EffectKind.APPROVAL_CUSTODY, UUID(proposal["id"])) if seeded else (EffectKind.CUSTODY, None)
            assert (finding.receipt.effect_kind, finding.receipt.proposal_locator) == expected
            assert finding.receipt.blob_id == blob_id
            assert finding.receipt.operation_id == job["session_operation_id"]
            preview = await client.get(f"{url}/blobs/{blob_id}/preview")
            assert (preview.status_code, preview.text) == (200, _CONTENT)

            accepted = await client.post(
                f"{url}/proposals/{proposal['id']}/accept", json={"draft_hash": proposal["pipeline_metadata"]["draft_hash"]}
            )
            assert accepted.status_code == 200, accepted.text
            assert accepted.json()["status"] == "committed"
            state = await sessions.get_current_state(UUID(session_id))
            assert state is not None and state.sources is not None
            assert str(state.id) == accepted.json()["committed_state_id"]
            assert state.sources["source"]["options"]["blob_ref"] == blob_id
            with engine.connect() as conn:
                assert conn.execute(select(blobs_table.c.id)).scalars().all() == [blob_id]
    finally:
        await app.state.composer_async_worker.stop()
        engine.dispose()
