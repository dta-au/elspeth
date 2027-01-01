"""A tool call whose arguments are not well formed, end to end: real composer, route, settlement and session store."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID

import litellm
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, MockTransport, Request, Response
from sqlalchemy import MetaData, select

from elspeth.web.composer.prompt_guard import PromptGuardMount
from elspeth.web.composer.prompt_guard_clients import AzurePromptGuardClient
from elspeth.web.composer.service import ComposerAvailability, ComposerServiceImpl
from elspeth.web.prompt_guard_config import PromptGuardSettings
from tests.helpers.composer_operations import SettledComposerOperation, message_body, recompose_body, submit_and_settle
from tests.unit.web.sessions.test_routes import _make_app
from tests.unit.web.sessions.test_run_composer_turn import _seed_output_only_draft

_VALUE = "plain-words-of-one-call"
_SHORT_TAIL = "r" * 24


def _allow_every_text(request: Request) -> Response:
    documents = [{"attackDetected": False} for _document in json.loads(request.content)["documents"]]
    return Response(200, json={"userPromptAnalysis": {"attackDetected": False}, "documentsAnalysis": documents})


def _app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: str,
    refused_calls: int,
    *,
    tool: str = "set_metadata",
    shield: Callable[[Request], Response] = _allow_every_text,
) -> tuple[FastAPI, list[str]]:
    """An app whose model sends ``arguments`` for its first calls and then replies."""
    app, service = _make_app(tmp_path)
    requests: list[str] = []

    def available(**kwargs: Any) -> ComposerAvailability:
        return ComposerAvailability(available=True, model=kwargs["model"], provider="test")

    async def completion(**kwargs: Any) -> litellm.ModelResponse:
        content: str | None = json.dumps(
            {"verdict": "CLEAN", "category": "other", "steps": [], "findings": "CLEAN", "note": None, "publication_verdict": "ADMIT"}
        )
        tool_calls = None
        if kwargs["model"] == app.state.settings.composer_model:
            requests.append(json.dumps(kwargs["messages"], ensure_ascii=False))
            content = "I can explain pipelines."
            if len(requests) <= refused_calls:
                content = None
                function = {"name": tool, "arguments": arguments}
                tool_calls = [{"id": f"call-{len(requests)}", "type": "function", "function": function}]
        message = {"role": "assistant", "content": content, "tool_calls": tool_calls}
        return litellm.ModelResponse(
            id="local",
            model=kwargs["model"],
            choices=[{"index": 0, "message": message, "finish_reason": "tool_calls" if tool_calls else "stop"}],
            usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        )

    def mount(settings: PromptGuardSettings) -> PromptGuardMount:
        return PromptGuardMount(AzurePromptGuardClient(settings, http_transport=MockTransport(shield)))

    guard = PromptGuardSettings(endpoint="https://shield.example.test", subscription_key="offline")
    app.state.settings = app.state.settings.model_copy(
        update={"composer_prompt_guard_mode": "required", "composer_prompt_guard": guard, "composer_advisor_prompt_guard": guard}
    )
    monkeypatch.setattr("elspeth.web.composer.provider_gateway.build_prompt_guard_mount", mount)
    monkeypatch.setattr("elspeth.web.composer.service.build_prompt_guard_mount", mount)
    monkeypatch.setattr("elspeth.web.composer.service.compute_availability", available)
    app.state.composer_service = ComposerServiceImpl(
        catalog=app.state.catalog_service,
        settings=app.state.settings,
        sessions_service=service,
        session_engine=app.state.session_engine,
        plugin_snapshot_factory=app.state.plugin_snapshot_factory.for_user_id,
        operator_profile_registry=app.state.operator_profile_registry,
    )
    app.state.interpretation_surfacing = app.state.composer_service._interpretation_surfacing
    monkeypatch.setattr(litellm, "acompletion", completion)
    return app, requests


async def _open(app: FastAPI) -> UUID:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post("/api/sessions", json={"title": "Arguments"})
    assert created.status_code == 201, created.text
    session_id = UUID(created.json()["id"])
    await _seed_output_only_draft(app, app.state.session_service, session_id)
    return session_id


async def _send(app: FastAPI, session_id: UUID, *, retry: bool = False) -> tuple[SettledComposerOperation, str, str]:
    """Return the operation, ordinary message history and history with tool rows."""
    service = app.state.session_service
    head = await service.get_current_state(session_id)
    assert head is not None
    path, body = f"/api/sessions/{session_id}/messages", message_body("What can you do?", state_id=head.id)
    sent_to = path
    if retry:
        (request,) = [row for row in await service.get_messages(session_id, limit=None) if row.role == "user"]
        sent_to, body = f"/api/sessions/{session_id}/recompose", recompose_body(request.id, state_id=head.id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        settled = await submit_and_settle(client, app, path=sent_to, body=body)
        shown = [await client.get(path), await client.get(path, params={"include_tool_rows": "true"})]
    assert [reply.status_code for reply in shown] == [200, 200]
    return settled, shown[0].text, shown[1].text


def _stored(app: FastAPI) -> str:
    metadata = MetaData()
    metadata.reflect(bind=app.state.session_engine)
    with app.state.session_engine.connect() as conn:
        return "".join(str(tuple(row)) for table in metadata.tables.values() for row in conn.execute(select(table)))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "text"),
    [
        (f'{{"patch": {{"name": "{_VALUE}", "name": "b"}}}}', _VALUE),
        (f'{{"patch": {{"name": "a", "name": "b"}}, "note": "s\\u006b-{_SHORT_TAIL}"}}', _SHORT_TAIL),
    ],
    ids=["ordinary", "short-marker"],
)
async def test_the_model_is_told_the_rule_and_can_repair_the_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: str, text: str
) -> None:
    app, requests = _app(tmp_path, monkeypatch, arguments, 1)
    session_id = await _open(app)
    before = await app.state.session_service.get_current_state(session_id)
    settled, shown, with_tools = await _send(app, session_id)
    after = await app.state.session_service.get_current_state(session_id)
    assert before is not None and after is not None
    assert (after.id, after.version, after.metadata_) == (before.id, before.version, before.metadata_)
    assert settled.result()["message"]["content"].startswith("I can explain pipelines.")
    assert len(requests) == 2
    call, answer = json.loads(requests[1])[-2:]
    assert json.loads(call["tool_calls"][0]["function"]["arguments"]) == {
        "_redaction_status": "invalid_tool_arguments",
        "error_class": "ValueError",
    }
    assert json.loads(answer["content"]) == {
        "success": False,
        "error_code": "wire_json_invalid",
        "error": "Invalid JSON in arguments: set_metadata arguments repeat a member name in one object",
    }
    assert text not in "".join(requests) and text not in settled.final.text and text not in shown
    # Ordinary malformed input remains available as tool evidence.
    assert text in _stored(app) and text in with_tools


def _refused_forms() -> list[tuple[str, str, str]]:
    """A tool, its arguments, and the text to look for afterwards."""
    twice = '"patch": {"name": "a", "name": "b"}'
    tail = "r" * 48
    return [
        ("set_metadata", f'{{{twice}, "api_key": "{_VALUE}"}}', _VALUE),
        ("set_metadata", f'{{{twice}, "api\\u005fkey": "{_VALUE}"}}', _VALUE),
        ("set_metadata", f'{{{twice}, "token": "{_VALUE}"}}', _VALUE),
        ("set_metadata", f'{{{twice}, "db_password": "{_VALUE}"}}', _VALUE),
        ("set_metadata", f'{{{twice}, "api_key": ["{_VALUE}"]}}', _VALUE),
        ("set_metadata", f'{{{twice}, "note": "s\\u006b-{tail}"}}', tail),
        ("set_metadata", f'{{"patch": {{"name": "a"}}, "api_key": "{_VALUE}", "api_key": null}}', _VALUE),
        ("set_metadata", f'{{"patch": {{"token": "{_VALUE}"}}, "patch": {{"name": "a"}}}}', _VALUE),
        ("set_pipeline", f'{{"source": {{"plugin": "csv", "options": {{"token": "{_VALUE}"}}}}, "nodes": [], "nodes": []}}', _VALUE),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "arguments", "text"), _refused_forms(), ids=[f"form-{number}" for number in range(1, 10)])
async def test_a_refused_reply_is_kept_nowhere_and_a_retry_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], tool: str, arguments: str, text: str
) -> None:
    app, requests = _app(tmp_path, monkeypatch, arguments, 1, tool=tool)
    session_id = await _open(app)
    before = await app.state.session_service.get_current_state(session_id)
    settled, shown, with_tools = await _send(app, session_id)
    status, body = settled.error()
    assert (status, body["detail"]["error_type"]) == (422, "credential_material_rejected")
    assert len(requests) == 1
    after = await app.state.session_service.get_current_state(session_id)
    assert before is not None and after is not None
    assert (after.id, after.version, after.metadata_) == (before.id, before.version, before.metadata_)
    retried, shown_after, with_tools_after = await _send(app, session_id, retry=True)
    assert retried.result()["message"]["content"].startswith("I can explain pipelines.")
    assert len(requests) == 2
    logged = "".join(capfd.readouterr())
    replies = (settled.final.text, shown, with_tools, retried.final.text, shown_after, with_tools_after)
    for place in ("".join(requests), *replies, _stored(app), logged):
        assert text not in place


@pytest.mark.asyncio
async def test_a_call_repeated_without_repair_ends_the_turn_at_its_ordinary_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, requests = _app(tmp_path, monkeypatch, '{"patch": {"name": "a", "name": "b"}}', 100)
    settled, _, _ = await _send(app, await _open(app))
    limit = app.state.settings.composer_max_composition_turns
    status, body = settled.error()
    assert (status, body["detail"]["error_type"], body["detail"]["reason"]) == (422, "convergence", "convergence_composition_budget")
    assert body["detail"]["detail"].startswith(f"Composer did not converge within {limit} turns")
    assert body["detail"]["recovery_text"]
    # The last request offers the model no further call; its reply ends the turn.
    assert len(requests) == limit + 1
