"""Whole chat turns for a refused model answer and its one bounded re-request."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import litellm
import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import MetaData, func, select
from structlog.testing import capture_logs

from elspeth.web.app import create_app
from elspeth.web.composer.service import ComposerAvailability
from elspeth.web.config import WebSettings
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.models import quota_provider_attempts_table, token_usage_ledger_table
from tests.fixtures.identities import wire_test_pipeline_user_authority
from tests.helpers.composer_operations import (
    SettledComposerOperation,
    current_head_state_id,
    message_body,
    settle_composer_operation,
)

pytestmark = pytest.mark.asyncio

_FILES = {"orders": b"item,item2\n" + b"x" * 60 + b"," + b"y" * 60 + b"\n"}
_FIXTURE = Path(__file__).resolve().parents[4] / "evals/composer-parity/fixtures/multi_source_queue.json"
_EMIT = "emit_pipeline_proposal"
_LIST = ("list_blobs", {})
_CREDENTIAL = "AKIA" + "ABCDEFGHIJKLMNOP"
_OTHER = "REFUSED_RESPONSE_ONLY_MARKER"
_NOTICE = (
    "The previous model answer was refused because it contained something that looks like a credential. "
    "The answer was discarded. Send the complete answer again without repeating or referring to any part of the refused answer."
)
_FINAL_DETAIL = (
    "The model's answer held something that looks like a secret key, so it was blocked. "
    "ELSPETH discarded that answer. Please try the request again; if this keeps happening, contact your administrator."
)


class _Script:
    def __init__(self) -> None:
        self.actions: list[Any] = []
        self.answers: dict[str, str] = {}
        self.sent: list[tuple[str, str, bool]] = []
        self.requests: list[dict[str, Any]] = []
        self.call_ids: list[str] = []
        self.refuse_next_advisor = False

    async def respond(self, **kwargs: Any) -> litellm.ModelResponse:
        self.requests.append(deepcopy(kwargs))
        tools = {tool["function"]["name"] for tool in kwargs.get("tools") or ()}
        message: dict[str, Any] = {"role": "assistant", "content": "Done."}
        response_format = kwargs.get("response_format") or {}
        schema = response_format.get("json_schema", {}).get("name", "")
        if schema.startswith("advisor_") or (not tools and kwargs["model"] == "anthropic/claude-sonnet-4-6"):
            verdict: dict[str, Any] = {
                "verdict": "CLEAN",
                "category": "other",
                "steps": [],
                "findings": "CLEAN",
                "note": None,
            }
            if schema == "advisor_end_response":
                verdict["publication_verdict"] = "ADMIT"
            message["content"] = json.dumps(verdict)
            if self.refuse_next_advisor:
                self.refuse_next_advisor = False
                message["content"] = _CREDENTIAL + " " + _OTHER
        else:
            for prior in kwargs["messages"]:
                if (
                    prior["role"] == "tool"
                    and prior["tool_call_id"] in {call_id for call_id, _, _ in self.sent}
                    and prior["tool_call_id"] not in self.answers
                ):
                    self.answers[prior["tool_call_id"]] = prior["content"]
            if tools and self.actions:
                action = self.actions.pop(0)
                if action is not None:
                    name, arguments = action
                    call_id = self.call_ids.pop(0) if self.call_ids else "case_" + uuid4().hex
                    self.sent.append((call_id, name, name in tools))
                    wire = {"pipeline": arguments} if name in (_EMIT, "set_pipeline") else arguments
                    message = {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "type": "function",
                                "id": call_id,
                                "function": {"name": name, "arguments": json.dumps(wire)},
                            }
                        ],
                    }
        return litellm.ModelResponse(
            model=kwargs["model"],
            choices=[
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls" if "tool_calls" in message else "stop",
                }
            ],
            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        )


@pytest_asyncio.fixture
async def credential_chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Chat:
    for name in ("blobs", "outputs", "runs", "payloads"):
        (tmp_path / name).mkdir(mode=0o700)
    settings = WebSettings(
        data_dir=tmp_path,
        landscape_url=f"sqlite:///{tmp_path}/runs/audit.db",
        payload_store_path=tmp_path / "payloads",
        composer_boot_probe_enabled=False,
        composer_strict_tools="off",
        composer_prompt_guard_mode="debug-when-unconfigured",
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_rate_limit_per_minute=100,
        shareable_link_signing_key=bytes(32),
        plugin_allowlist=("transform:passthrough", "transform:truncate"),
    )
    script = _Script()
    monkeypatch.setattr(litellm, "acompletion", script.respond)
    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **kwargs: ComposerAvailability(available=True, model=kwargs["model"], provider="test"),
    )
    app = create_app(settings=settings)
    app.state.auth_provider.create_user("testuser", "testpass123", display_name="Test User")
    wire_test_pipeline_user_authority(app, identity_id="testuser", engine=app.state.session_engine)
    async with (
        LifespanManager(app, startup_timeout=60, shutdown_timeout=60),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        login = await client.post("/api/auth/login", json={"username": "testuser", "password": "testpass123"})
        login.raise_for_status()
        client.headers["Authorization"] = "Bearer " + login.json()["access_token"]
        response = await client.post("/api/sessions", json={"title": "Credential re-request"})
        response.raise_for_status()
        yield _Chat(app, client, response.json()["id"], tmp_path, script)


class _Chat:
    def __init__(self, app: Any, client: AsyncClient, session_id: str, folder: Path, script: _Script) -> None:
        self.app = app
        self.client = client
        self.sessions = app.state.session_service
        self.sid = session_id
        self.url = "/api/sessions/" + session_id
        self.output = folder / "outputs" / session_id / "processed.jsonl"
        self.output.parent.mkdir(exist_ok=True, parents=True)
        self.script = script
        self.ids: dict[str, str] = {}

    async def upload(self, name: str) -> None:
        response = await self.client.post(
            self.url + "/blobs",
            files={"file": (name + ".csv", _FILES[name], "text/csv")},
        )
        assert response.status_code == 201, response.text
        blob = response.json()
        assert blob["status"] == "ready"
        assert blob["content_hash"] == sha256(_FILES[name]).hexdigest()
        self.ids[name] = blob["id"]

    def graph(self, *field_names: str) -> dict[str, Any]:
        document = json.loads(_FIXTURE.read_text())["canonical_arguments"]
        document["outputs"][0]["options"].update(
            path=str(self.output),
            format="jsonl",
            collision_policy="fail_if_exists",
        )
        document["source"] = document.pop("sources")["orders"]
        document["source"]["plugin"] = "csv"
        document["source"]["blob_id"] = self.ids["orders"]
        document["source"]["options"] = {"schema": {"mode": "observed"}}
        document["metadata"] = {"name": "Orders", "description": "Orders only."}
        step = next(node for node in document["nodes"] if node["id"] == "normalize")
        step["plugin"] = "truncate"
        step["options"] = {"schema": {"mode": "observed"}, "fields": dict.fromkeys(field_names, 40)}
        return document

    async def answer(self, text: str, *actions: Any) -> tuple[bool, Any]:
        self.script.actions = list(actions)
        self.script.sent.clear()
        self.script.answers.clear()
        body = message_body(text, state_id=await current_head_state_id(self.client, self.sid))
        submitted = await self.client.post(self.url + "/messages", json=body)
        assert submitted.status_code == 202, submitted.text
        final = await settle_composer_operation(
            self.client,
            session_id=self.sid,
            operation_id=body["operation_id"],
            timeout_seconds=110,
        )
        operation = SettledComposerOperation(submitted, final)
        done = final.json()["status"] == "completed"
        return done, operation.result()["message"]["content"] if done else operation.error()

    async def wait_for_release(self) -> None:
        holder = self.sessions.session_operation_authority.unreleased_holder
        async with asyncio.timeout(60):
            while await asyncio.to_thread(holder, UUID(self.sid)) is not None:
                await asyncio.sleep(0.01)

    async def head_fields(self) -> list[dict[str, int]] | None:
        await self.wait_for_release()
        record = await self.sessions.get_current_state(UUID(self.sid))
        state = state_from_record(record) if record is not None else None
        return None if state is None else [dict(node.options["fields"]) for node in state.nodes if node.id == "normalize"]


def _database_text(engine: Any) -> str:
    metadata = MetaData()
    metadata.reflect(bind=engine)
    rows: list[dict[str, Any]] = []
    with engine.connect() as connection:
        for table in metadata.tables.values():
            rows.extend(dict(row) for row in connection.execute(select(table)).mappings())
    return json.dumps(rows, default=str, sort_keys=True)


def _provider_attempt_ids(engine: Any, session_id: str) -> set[Any]:
    with engine.connect() as connection:
        return set(
            connection.execute(
                select(quota_provider_attempts_table.c.attempt_id).where(quota_provider_attempts_table.c.session_id == session_id)
            ).scalars()
        )


@dataclass(slots=True)
class _Evidence:
    done: bool
    answer: Any
    requests: list[dict[str, Any]]
    raw_responses: list[dict[str, Any]]
    logs: list[dict[str, Any]]
    progress: dict[str, Any]
    stored: str
    new_attempts: list[Any]

    def assert_refused_text_is_private(self) -> None:
        control = json.dumps(self.raw_responses, default=str)
        assert _CREDENTIAL in control and _OTHER in control
        exposed = json.dumps(
            {
                "answer": self.answer,
                "requests": self.requests,
                "logs": self.logs,
                "progress": self.progress,
                "stored": self.stored,
            },
            default=str,
        )
        # Counted, because pytest would compare the whole text of several million characters.
        assert exposed.count(_CREDENTIAL) == 0
        assert exposed.count(_OTHER) == 0

    def assert_every_call_counted(self) -> None:
        assert len(self.new_attempts) == len(self.raw_responses)
        assert all(row.settled_at is not None and row.ledger_entry_id is not None for row in self.new_attempts)


async def _capture_turn(
    chat: _Chat,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    *actions: Any,
    after_response: Callable[[dict[str, Any]], None] | None = None,
) -> _Evidence:
    engine = chat.app.state.session_engine
    before = _provider_attempt_ids(engine, chat.sid)
    requests: list[dict[str, Any]] = []
    responses: list[dict[str, Any]] = []
    original = chat.script.respond

    async def recording_provider(**kwargs: Any) -> litellm.ModelResponse:
        requests.append(deepcopy(kwargs))
        response = await original(**kwargs)
        raw = response.model_dump(mode="json")
        responses.append(raw)
        if after_response is not None:
            after_response(raw)
        return response

    monkeypatch.setattr(litellm, "acompletion", recording_provider)
    with capture_logs() as logs:
        done, answer = await chat.answer(text, *actions)
    await chat.wait_for_release()
    progress = await chat.app.state.composer_progress_registry.get_latest(chat.sid, "testuser")
    assert progress is not None
    with engine.connect() as connection:
        attempts = list(
            connection.execute(
                select(quota_provider_attempts_table).where(
                    quota_provider_attempts_table.c.session_id == chat.sid,
                    quota_provider_attempts_table.c.attempt_id.not_in(before),
                )
            )
        )
        ledger_count = connection.scalar(
            select(func.count()).select_from(token_usage_ledger_table).where(token_usage_ledger_table.c.session_id == chat.sid)
        )
    assert ledger_count is not None and ledger_count >= len(attempts)
    return _Evidence(
        done,
        answer,
        requests,
        responses,
        list(logs),
        progress.model_dump(mode="json"),
        _database_text(engine),
        attempts,
    )


async def _prepare_existing(chat: _Chat) -> None:
    await chat.upload("orders")
    done, answer = await chat.answer(
        "Read orders.csv and cut item.",
        _LIST,
        (_EMIT, chat.graph("item")),
    )
    assert done, answer
    await chat.wait_for_release()


@pytest.mark.parametrize("surface", ["planner", "compose_loop"])
async def test_one_refusal_gets_one_value_free_request_and_the_turn_completes(
    credential_chat: _Chat,
    monkeypatch: pytest.MonkeyPatch,
    surface: str,
) -> None:
    if surface == "planner":
        await credential_chat.upload("orders")
        credential_chat.script.call_ids = ["list_call", "reused_call", "reused_call"]
        actions = (
            _LIST,
            (_EMIT, credential_chat.graph(_CREDENTIAL, _OTHER)),
            (_EMIT, credential_chat.graph("item")),
        )
        text = "Cut item to 40 characters."
    else:
        await _prepare_existing(credential_chat)
        credential_chat.script.call_ids = ["reused_call", "reused_call"]
        actions = (
            ("patch_node_options", {"node_id": "normalize", "patch": {"fields": {_CREDENTIAL: 40, _OTHER: 40}}}),
            ("patch_node_options", {"node_id": "normalize", "patch": {"fields": {"item2": 40}}}),
        )
        text = "Cut item2 too."

    evidence = await _capture_turn(credential_chat, monkeypatch, text, *actions)
    evidence.assert_refused_text_is_private()
    evidence.assert_every_call_counted()
    assert evidence.done, evidence.answer
    assert _NOTICE in json.dumps(evidence.requests, default=str)
    assert credential_chat.script.actions == []
    fields = await credential_chat.head_fields()
    assert fields is not None and any("item" in item or "item2" in item for item in fields)
    assert "credential_material_rejected" in evidence.stored


async def test_compose_loop_allows_only_one_re_request_across_model_rounds(
    credential_chat: _Chat,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _prepare_existing(credential_chat)
    refused = (
        "patch_node_options",
        {"node_id": "normalize", "patch": {"fields": {_CREDENTIAL: 40, _OTHER: 40}}},
    )
    evidence = await _capture_turn(
        credential_chat,
        monkeypatch,
        "Cut item2 too.",
        refused,
        ("patch_node_options", {"node_id": "normalize", "patch": {"fields": {"item2": 40}}}),
        refused,
        ("patch_node_options", {"node_id": "normalize", "patch": {"fields": {"must_not_run": 40}}}),
    )

    evidence.assert_refused_text_is_private()
    evidence.assert_every_call_counted()
    assert not evidence.done
    status, body = evidence.answer
    assert status == 422
    assert body["detail"]["failure_code"] == "credential_material_rejected"
    assert len(credential_chat.script.actions) == 1


async def test_a_refused_closing_answer_is_asked_for_once_more_and_the_edit_stays(
    credential_chat: _Chat,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _prepare_existing(credential_chat)
    monkeypatch.setattr(credential_chat.app.state.composer_service, "_max_composition_turns", 1)
    evidence = await _capture_turn(
        credential_chat,
        monkeypatch,
        "Cut item2 too.",
        ("patch_node_options", {"node_id": "normalize", "patch": {"fields": {"item2": 40}}}),
        ("handoff_to_user", {"action": "park", "message": _CREDENTIAL + " " + _OTHER}),
    )

    closing = [
        request
        for request in evidence.requests
        if {tool["function"]["name"] for tool in request.get("tools") or ()} == {"handoff_to_user", "restore_parked_graph"}
    ]
    assert len(closing) == 2
    assert _NOTICE not in json.dumps(closing[0], default=str)
    assert _NOTICE in json.dumps(closing[1], default=str)
    evidence.assert_refused_text_is_private()
    evidence.assert_every_call_counted()
    assert evidence.done, evidence.answer
    assert credential_chat.script.actions == []
    fields = await credential_chat.head_fields()
    assert fields is not None and any("item2" in item for item in fields)


async def test_a_refused_advisor_answer_does_not_use_the_main_models_repeat(
    credential_chat: _Chat,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _prepare_existing(credential_chat)
    credential_chat.script.refuse_next_advisor = True
    evidence = await _capture_turn(
        credential_chat,
        monkeypatch,
        "Cut item2 too.",
        (
            "request_advisor_hint",
            {
                "trigger": "proactive_security_safety",
                "problem_summary": "Check the planned edit.",
                "recent_errors": [],
                "attempted_actions": [],
            },
        ),
        ("patch_node_options", {"node_id": "normalize", "patch": {"fields": {_CREDENTIAL: 40, _OTHER: 40}}}),
        ("patch_node_options", {"node_id": "normalize", "patch": {"fields": {"item2": 40}}}),
    )

    evidence.assert_refused_text_is_private()
    evidence.assert_every_call_counted()
    assert evidence.done, evidence.answer
    assert _NOTICE in json.dumps(evidence.requests, default=str)
    assert credential_chat.script.actions == []


@pytest.mark.parametrize("surface", ["planner", "compose_loop"])
async def test_second_refusal_is_a_value_free_422_that_names_the_model(
    credential_chat: _Chat,
    monkeypatch: pytest.MonkeyPatch,
    surface: str,
) -> None:
    if surface == "planner":
        await credential_chat.upload("orders")
        refused = (_EMIT, credential_chat.graph(_CREDENTIAL, _OTHER))
        actions = (_LIST, refused, refused)
        text = "Cut item to 40 characters."
    else:
        await _prepare_existing(credential_chat)
        refused = (
            "patch_node_options",
            {"node_id": "normalize", "patch": {"fields": {_CREDENTIAL: 40, _OTHER: 40}}},
        )
        actions = (refused, refused)
        text = "Cut item2 too."

    evidence = await _capture_turn(credential_chat, monkeypatch, text, *actions)
    evidence.assert_refused_text_is_private()
    evidence.assert_every_call_counted()
    assert not evidence.done
    status, body = evidence.answer
    assert status == 422
    assert body["detail"]["failure_code"] == "credential_material_rejected"
    assert body["detail"]["detail"] == _FINAL_DETAIL
    assert _NOTICE in json.dumps(evidence.requests, default=str)


async def test_refused_model_answer_never_enters_telemetry_events_or_attributes(
    credential_chat: _Chat,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from elspeth.web.composer import provider_telemetry

    await _prepare_existing(credential_chat)
    telemetry: list[tuple[object, dict[str, str]]] = []

    def capture(value: object, attributes: dict[str, str]) -> None:
        telemetry.append((value, attributes))

    monkeypatch.setattr(provider_telemetry._PROVIDER_CALL_COUNTER, "add", capture)
    monkeypatch.setattr(provider_telemetry._PROVIDER_CALL_DURATION, "record", capture)
    monkeypatch.setattr(provider_telemetry._REQUEST_DURATION, "record", capture)
    monkeypatch.setattr(provider_telemetry._REQUEST_PROVIDER_CALLS, "record", capture)
    evidence = await _capture_turn(
        credential_chat,
        monkeypatch,
        "Cut item2 too.",
        ("patch_node_options", {"node_id": "normalize", "patch": {"fields": {_CREDENTIAL: 40, _OTHER: 40}}}),
        ("patch_node_options", {"node_id": "normalize", "patch": {"fields": {"item2": 40}}}),
    )

    evidence.assert_refused_text_is_private()
    assert evidence.done, evidence.answer
    assert telemetry
    assert json.dumps(telemetry).count(_CREDENTIAL) == 0
    assert json.dumps(telemetry).count(_OTHER) == 0


async def test_persons_own_credential_is_refused_before_any_model_call(credential_chat: _Chat) -> None:
    body = message_body(
        f"Please use {_CREDENTIAL} in this pipeline.",
        state_id=await current_head_state_id(credential_chat.client, credential_chat.sid),
    )
    response = await credential_chat.client.post(credential_chat.url + "/messages", json=body)
    assert response.status_code == 422
    assert response.json()["detail"]["failure_code"] == "credential_material_rejected"
    assert credential_chat.script.requests == []


async def test_retry_does_not_exceed_the_planner_call_budget(
    credential_chat: _Chat,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await credential_chat.upload("orders")
    planning = credential_chat.app.state.composer_service._planning_application
    planning._settings = planning._settings.model_copy(update={"composer_planner_max_provider_calls": 2})
    evidence = await _capture_turn(
        credential_chat,
        monkeypatch,
        "Cut item to 40 characters.",
        _LIST,
        (_EMIT, credential_chat.graph(_CREDENTIAL, _OTHER)),
        (_EMIT, credential_chat.graph("item")),
    )
    evidence.assert_refused_text_is_private()
    assert not evidence.done
    assert "provider_calls_exhausted" in json.dumps(evidence.answer)
    assert len(credential_chat.script.actions) == 1


async def test_retry_does_not_exceed_the_turn_deadline(
    credential_chat: _Chat,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from elspeth.web.composer import pipeline_planner

    await credential_chat.upload("orders")
    expired = False
    real_clock = pipeline_planner._planner_deadline_time

    def clock() -> float:
        return real_clock() + 1_000_000 if expired else real_clock()

    def expire_after_refusal(raw: dict[str, Any]) -> None:
        nonlocal expired
        if _CREDENTIAL in json.dumps(raw):
            expired = True

    monkeypatch.setattr(pipeline_planner, "_planner_deadline_time", clock)
    evidence = await _capture_turn(
        credential_chat,
        monkeypatch,
        "Cut item to 40 characters.",
        _LIST,
        (_EMIT, credential_chat.graph(_CREDENTIAL, _OTHER)),
        (_EMIT, credential_chat.graph("item")),
        after_response=expire_after_refusal,
    )
    evidence.assert_refused_text_is_private()
    assert not evidence.done
    assert "timeout" in json.dumps(evidence.answer).lower()
    assert len(credential_chat.script.actions) == 1
