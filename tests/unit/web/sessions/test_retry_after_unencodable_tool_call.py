"""A model's tool call with half a surrogate pair is refused, asked again, and costs the user nothing more.

The refused call stays in the turn's visible transcript, so the advisor's end
check reads it, and so does every later Retry of the same turn.
"""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID, uuid4

import litellm
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, MockTransport, Request, Response
from openai import APIConnectionError

from elspeth.web.composer.prompt_guard import PromptGuardMount
from elspeth.web.composer.prompt_guard_clients import AzurePromptGuardClient
from elspeth.web.composer.service import ComposerAvailability, ComposerServiceImpl
from elspeth.web.prompt_guard_config import PromptGuardSettings
from tests.helpers.composer_operations import message_body, recompose_body, submit_and_settle
from tests.unit.web.sessions.test_routes import _make_app
from tests.unit.web.sessions.test_run_composer_turn import _seed_output_only_draft

_REPLY = "Hello. I can explain pipelines."
_ADVISOR_HOST = "advisor-shield.example.test"


class _ScriptedTurns:
    """The outbound edge of the real Composer: scripted model replies and what each reader was given."""

    def __init__(self, app: FastAPI) -> None:
        self.app = app
        self.script: list[str | dict[str, str] | tuple[str, dict[str, object]] | Exception] = []
        self.requests: list[str] = []
        self.advisor_requests: list[str] = []
        self.advisor_documents: list[str] = []

    def shield(self, request: Request) -> Response:
        documents = json.loads(request.content)["documents"]
        if request.url.host == _ADVISOR_HOST:
            self.advisor_documents.extend(documents)
        return Response(
            200,
            json={
                "userPromptAnalysis": {"attackDetected": False},
                "documentsAnalysis": [{"attackDetected": False} for _document in documents],
            },
        )

    def mount(self, settings: PromptGuardSettings) -> PromptGuardMount:
        return PromptGuardMount(AzurePromptGuardClient(settings, http_transport=MockTransport(self.shield)))

    async def completion(self, **kwargs: object) -> litellm.ModelResponse:
        content: str | None
        tool_calls = None
        if kwargs["model"] == self.app.state.settings.composer_model:
            self.requests.append(json.dumps(kwargs["messages"]))
            step = self.script.pop(0)
            if isinstance(step, Exception):
                raise step
            content = step if isinstance(step, str) else None
            if isinstance(step, tuple):
                name, args = step
                function = {"name": name, "arguments": json.dumps(args)}
                tool_calls = [{"id": f"call-{name}", "type": "function", "function": function}]
            elif isinstance(step, dict):
                function = {"name": "get_plugin_schema", "arguments": json.dumps(step)}
                tool_calls = [{"id": "call-refused", "type": "function", "function": function}]
        else:
            self.advisor_requests.append(json.dumps(kwargs["messages"], ensure_ascii=False))
            content = json.dumps(
                {"verdict": "CLEAN", "category": "other", "steps": [], "findings": "CLEAN", "note": None, "publication_verdict": "ADMIT"}
            )
        return litellm.ModelResponse(
            id=f"local-{uuid4().hex}",
            model=kwargs["model"],
            choices=[
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content, "tool_calls": tool_calls},
                    "finish_reason": "tool_calls" if tool_calls else "stop",
                }
            ],
            usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        )


def _calls_shown(request: str) -> dict[str, str]:
    """The exact argument text of every tool call in the transcript of one advisor request, by call id."""
    contents = [message["content"] for message in json.loads(request)]
    text = "\n".join(part if isinstance(part, str) else "".join(block["text"] for block in part) for part in contents)
    transcript, _end = json.JSONDecoder().raw_decode(text, text.index('{"events": '))
    return {
        call["tool_call_id"]: call["effective_arguments"] if call["received_arguments"] is None else call["received_arguments"]
        for event in transcript["events"]
        for call in event.get("tool_calls", [])
    }


def _scripted_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[FastAPI, _ScriptedTurns]:
    app, service = _make_app(tmp_path)
    turns = _ScriptedTurns(app)
    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **kwargs: ComposerAvailability(available=True, model=kwargs["model"], provider="test"),
    )
    app.state.settings = app.state.settings.model_copy(
        update={
            "composer_prompt_guard_mode": "required",
            "composer_prompt_guard": PromptGuardSettings(
                endpoint="https://primary-shield.example.test", subscription_key="offline-primary-shield"
            ),
            "composer_advisor_prompt_guard": PromptGuardSettings(
                endpoint=f"https://{_ADVISOR_HOST}", subscription_key="offline-advisor-shield"
            ),
        }
    )
    monkeypatch.setattr("elspeth.web.composer.provider_gateway.build_prompt_guard_mount", turns.mount)
    monkeypatch.setattr("elspeth.web.composer.service.build_prompt_guard_mount", turns.mount)
    app.state.composer_service = ComposerServiceImpl(
        catalog=app.state.catalog_service,
        settings=app.state.settings,
        sessions_service=service,
        session_engine=app.state.session_engine,
        plugin_snapshot_factory=app.state.plugin_snapshot_factory.for_user_id,
        operator_profile_registry=app.state.operator_profile_registry,
    )
    app.state.interpretation_surfacing = app.state.composer_service._interpretation_surfacing
    monkeypatch.setattr(litellm, "acompletion", turns.completion)
    return app, turns


@pytest.mark.asyncio
@pytest.mark.parametrize("lost_first", (False, True), ids=("same-turn", "retry-of-the-lost-turn"))
@pytest.mark.parametrize(
    ("name", "shown"),
    (("BEFORE-e-AFTER", "BEFORE-e-AFTER"), ("BEFORE-\ud800-AFTER", "BEFORE-\\ud800-AFTER")),
    ids=("sound-character", "half-a-surrogate-pair"),
)
async def test_a_refused_tool_call_does_not_cost_the_turn_or_its_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, shown: str, lost_first: bool
) -> None:
    app, turns = _scripted_app(tmp_path, monkeypatch)
    service = app.state.session_service
    refused_call = {"plugin_type": "source", "name": name}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post("/api/sessions", json={"title": "Refused call"})
        assert created.status_code == 201, created.text
        session_id = created.json()["id"]
        head = await _seed_output_only_draft(app, service, UUID(session_id))

        lost = APIConnectionError(request=Request("POST", "https://provider.example.test"))
        turns.script = [refused_call, lost if lost_first else _REPLY]
        settled = await submit_and_settle(
            client, app, path=f"/api/sessions/{session_id}/messages", body=message_body("What can you do?", state_id=head.id)
        )
        if lost_first:
            final = settled.final.json()
            assert final["status"] == "failed", settled.final.text
            assert final["error"]["body"]["detail"]["error_type"] == "llm_unavailable", settled.final.text
            assert turns.advisor_requests == []
            (request,) = [row for row in await service.get_messages(UUID(session_id), limit=None) if row.role == "user"]
            turns.script = [_REPLY]
            settled = await submit_and_settle(
                client, app, path=f"/api/sessions/{session_id}/recompose", body=recompose_body(request.id, state_id=head.id)
            )

        assert settled.final.json()["status"] == "completed", settled.final.text
        assert turns.script == []
        # The advisor and its guard were both shown the whole refused call.
        assert len(turns.advisor_requests) == 1
        assert _calls_shown(turns.advisor_requests[0]) == {"call-refused": json.dumps(refused_call)}
        assert any(shown in document for document in turns.advisor_documents)
        replies = [row.content for row in await service.get_messages(UUID(session_id), limit=None) if row.role == "assistant"]
        assert replies[-1].startswith(_REPLY)


@pytest.mark.asyncio
async def test_unencodable_answer_is_retried_before_saving(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, turns = _scripted_app(tmp_path, monkeypatch)
    service = app.state.session_service
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post("/api/sessions", json={"title": "Answer"})
        session_id = UUID(created.json()["id"])
        head = await _seed_output_only_draft(app, service, session_id)
        turns.script = ["An incomplete character \ud800", _REPLY]
        settled = await submit_and_settle(
            client, app, path=f"/api/sessions/{session_id}/messages", body=message_body("What can you do?", state_id=head.id)
        )
        assert settled.final.json()["status"] == "completed", settled.final.text
        replies = [row.content for row in await service.get_messages(session_id, limit=None) if row.role == "assistant"]
        assert replies[-1].startswith(_REPLY) and not turns.script
        assert all("incomplete character" not in reply for reply in replies)
