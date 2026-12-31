"""The model can inspect a file that the user uploaded.

The upload and the message arrive over HTTP and the durable Composer job runs
the turn. Only the provider's replies are scripted.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import UUID

import litellm
import pytest
from httpx import ASGITransport, AsyncClient

from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.blobs.routes import create_blobs_router
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer.service import ComposerAvailability, ComposerServiceImpl
from elspeth.web.composer.tools.wire_projection import encode_semantic_arguments
from tests.helpers.composer_operations import message_body, recompose_body, submit_and_settle
from tests.unit.web.sessions.test_routes import _make_app
from tests.unit.web.sessions.test_run_composer_turn import _seed_output_only_draft

_CSV = b"city,population\nHobart,197451\n"
_JSON = json.dumps([{"city": "Hobart", "population": 197451}, {"later": "x" * 9000}]).encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["messages", "recompose"])
@pytest.mark.parametrize("seeded", [False, True], ids=["planner", "loop"])
@pytest.mark.parametrize(
    "upload",
    [pytest.param(("cities.csv", _CSV, "text/csv"), id="csv"), pytest.param(("cities.json", _JSON, "application/json"), id="long-json")],
)
async def test_model_inspects_an_uploaded_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seeded: bool, route: str, upload: tuple[str, bytes, str]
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
    app.state.composer_service = ComposerServiceImpl.for_trained_operator(
        app.state.catalog_service, app.state.settings, sessions_service=sessions, session_engine=engine
    )
    blob_id = ""
    observations: list[dict[str, Any]] = []

    async def provider(**kwargs: Any) -> litellm.ModelResponse:
        message: dict[str, Any] = {"role": "assistant", "content": "The file has two columns."}
        if kwargs["model"] == app.state.settings.composer_advisor_model:
            verdict = {"verdict": "CLEAN", "category": "other", "steps": [], "findings": "CLEAN", "note": None}
            if kwargs["response_format"]["json_schema"]["name"] == "advisor_end_response":
                verdict["publication_verdict"] = "ADMIT"
            message["content"] = json.dumps(verdict)
        else:
            answered = [entry for entry in kwargs["messages"] if entry["role"] == "tool"]
            if answered:
                observations.append(json.loads(answered[0]["content"]))
            else:
                tools = {tool["function"]["name"]: tool["function"] for tool in kwargs["tools"]}
                dialect = ToolContractDialect.OPENAI_STRICT if "strict" in tools["inspect_source"] else ToolContractDialect.NONE
                wire = encode_semantic_arguments("inspect_source", dialect, {"blob_id": blob_id})
                call = {"name": "inspect_source", "arguments": json.dumps(wire)}
                message = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{"id": "call_inspect", "type": "function", "function": call}],
                }
        return litellm.ModelResponse(
            model=kwargs["model"],
            choices=[{"index": 0, "message": message, "finish_reason": "tool_calls" if "tool_calls" in message else "stop"}],
            usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        )

    monkeypatch.setattr(litellm, "acompletion", provider)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            session_id = (await client.post("/api/sessions", json={"title": "Uploaded rows"})).json()["id"]
            url = f"/api/sessions/{session_id}"
            uploaded = await client.post(f"{url}/blobs", files={"file": upload})
            assert uploaded.status_code == 201, uploaded.text
            blob_id = uploaded.json()["id"]
            # A draft with only an output sends the request to the compose loop, not the planner.
            state_id = (await _seed_output_only_draft(app, sessions, UUID(session_id))).id if seeded else None

            question = "What is in my file?"
            if route == "messages":
                body = message_body(question, state_id=state_id)
            else:
                # A retry answers a stored message that has no reply yet.
                stored = await sessions.add_message(UUID(session_id), "user", question, writer_principal="route_user_message")
                body = recompose_body(stored.id, state_id=state_id)
            settled = await submit_and_settle(client, app, path=f"{url}/{route}", body=body)
            assert settled.final.json()["status"] == "completed", settled.final.text
    finally:
        await app.state.composer_async_worker.stop()
        engine.dispose()

    (observation,) = observations
    assert observation["success"] is True
    assert "population" in json.dumps(observation["data"])
    assert "Hobart" not in json.dumps(observation)
    if upload[2] == "application/json":
        facts = observation["data"]
        assert facts["sample_row_count"] == 1
        assert facts["inferred_types"] == {"city": "str", "population": "int"}
        assert facts["warnings"] == ["Only the beginning of the file was inspected."]
