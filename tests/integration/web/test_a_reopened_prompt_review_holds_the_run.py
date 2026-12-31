"""A prompt whose approval no longer fits holds run, export and sharing like a prompt nobody approved.

Real app over HTTP. The user approves the prompt, then the term in it. The accepted text changes the
prompt, so its card comes up again. While that card is open nothing leaves the session; once it is
answered the run starts and no further card comes up. Only the engine's own work on the run is left out.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

import elspeth.web.app as web_app
from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.web.auth.models import UserIdentity
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.config import WebSettings
from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY, PROMPT_SHIELD_USER_TERM, prompt_review_draft_from_options
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.protocol import CompositionStateData
from tests.fixtures.identities import wire_test_pipeline_user_authority
from tests.helpers.session_fences import acquire_compose_context
from tests.helpers.web_sources import upload_source
from tests.integration.web.conftest import _save_composition_state_with_compose_authority
from tests.integration.web.test_secret_reference_scope_routes import _PROFILE_SECRET, _SECRET, _settings, _skip_catalog_prime
from tests.unit.web.composer.test_tools import execute_tool

NODE = "classify"
OWN_MODEL = "openai/gpt-4o"
TERM = "calm"
TERM_TEXT = "quiet and plain"
OPEN_TERM = f"Rate {{{{ row.text }}}} in a {{{{ interpretation: {TERM} }}}} tone."
PLAIN = "Rate {{ row.text }} in a quiet and plain tone."


class _Session:
    def __init__(self, app: Any, client: AsyncClient, headers: dict[str, str], session_id: str) -> None:
        self.app = app
        self.client = client
        self.headers = headers
        self.session_id = session_id

    async def request(self, method: str, path: str, **kwargs: Any) -> tuple[int, Any]:
        response = await self.client.request(method, f"/api/sessions/{self.session_id}{path}", headers=self.headers, **kwargs)
        return response.status_code, response.json()

    async def store(self, work_dir: Path, prompt: str, *, own_model: bool = False) -> UUID:
        rows = await upload_source(self.app.state.session_engine, work_dir, self.session_id, b"text\nalpha\n")
        options: dict[str, Any] = {
            "profile": "text-model",
            "system_prompt": "You rate short texts.",
            "prompt_template": prompt,
            "required_input_fields": ["text"],
            "schema": {"mode": "observed"},
        }
        if own_model:
            del options["profile"]
            options |= {"provider": "openrouter", "model": OWN_MODEL, "api_key": {"secret_ref": _SECRET}}
        options[INTERPRETATION_REQUIREMENTS_KEY] = [
            {
                "id": f"prompt_template_review:{NODE}",
                "kind": InterpretationKind.LLM_PROMPT_TEMPLATE.value,
                "user_term": f"llm_prompt_template:{NODE}",
                "status": "pending",
                "draft": prompt_review_draft_from_options(options),
                "event_id": None,
                "accepted_value": None,
                "accepted_artifact_hash": None,
                "resolved_prompt_template_hash": None,
            }
        ]
        if own_model:
            shell = options[INTERPRETATION_REQUIREMENTS_KEY][0]
            options[INTERPRETATION_REQUIREMENTS_KEY].append(
                {
                    **shell,
                    "id": f"model_choice_review:{NODE}",
                    "kind": InterpretationKind.LLM_MODEL_CHOICE.value,
                    "user_term": f"llm_model_choice:{NODE}",
                    "draft": OWN_MODEL,
                }
            )
        state = CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="rows",
                options={"path": rows.storage_path, "blob_ref": str(rows.id), "schema": {"mode": "flexible", "fields": ["text: str"]}},
                on_validation_failure="discard",
            ),
            nodes=(
                NodeSpec(
                    id=NODE,
                    node_type="transform",
                    plugin="llm",
                    input="rows",
                    on_success="rated",
                    on_error="discard",
                    options=options,
                    condition=None,
                    routes=None,
                    fork_to=None,
                    branches=None,
                    policy=None,
                    merge=None,
                ),
            ),
            edges=(),
            outputs=(
                OutputSpec(
                    name="rated",
                    plugin="json",
                    options={"path": f"outputs/{self.session_id}/rated.jsonl", "format": "jsonl", "schema": {"mode": "observed"}},
                    on_write_failure="discard",
                ),
            ),
            metadata=PipelineMetadata(name="Tones", description="One question for each text."),
            version=1,
        )
        return await self.save(state)

    async def save(self, draft: CompositionState) -> UUID:
        state = draft.to_dict()
        record = await _save_composition_state_with_compose_authority(
            self.app.state.session_service,
            UUID(self.session_id),
            CompositionStateData(
                sources=state["sources"],
                nodes=state["nodes"],
                edges=state["edges"],
                outputs=state["outputs"],
                metadata_=state["metadata"],
                is_valid=False,
            ),
            provenance="session_seed",
        )
        return record.id

    async def edit(self, work_dir: Path, tool: str, arguments: dict[str, Any]) -> CompositionState:
        """One write of the composer against the stored draft, with the profiles of this server."""
        app = self.app.state
        snapshot = app.plugin_snapshot_factory(UserIdentity(user_id="alice", username="alice"))
        policy = PolicyCatalogView(app.catalog_service, snapshot, app.operator_profile_registry)
        head = state_from_record(await app.session_service.get_current_state(UUID(self.session_id)))
        result = execute_tool(
            tool, arguments, head, policy, plugin_snapshot=snapshot, data_dir=str(work_dir), session_id=self.session_id, user_id="alice"
        )
        assert result.success, result.to_dict()
        await self.save(result.updated_state)
        return result.updated_state

    async def ask_for_the_term(self, state_id: UUID) -> None:
        service = self.app.state.session_service
        async with acquire_compose_context(service, UUID(self.session_id)) as context:
            await service.create_pending_interpretation_event(
                session_id=UUID(self.session_id),
                composition_state_id=state_id,
                affected_node_id=NODE,
                tool_call_id="ask-1",
                user_term=TERM,
                kind=InterpretationKind.VAGUE_TERM,
                llm_draft=TERM_TEXT,
                model_identifier="test-model",
                model_version="1",
                provider="test-provider",
                composer_skill_hash="a" * 64,
                session_operation_context=context,
            )

    async def load_page(self) -> tuple[Any, list[dict[str, Any]]]:
        """What the page does when it opens a pipeline: validate it, then list the open cards."""
        status, validation = await self.request("POST", "/validate")
        assert status == 200, validation
        return validation, await self.open_cards()

    async def open_cards(self) -> list[dict[str, Any]]:
        status, listed = await self.request("GET", "/interpretations", params={"status": "pending"})
        assert status == 200, listed
        return list(listed["events"])

    async def approve(self, card: dict[str, Any]) -> None:
        body = {"choice": "accepted_as_drafted"}
        if card["kind"] == InterpretationKind.LLM_PROMPT_TEMPLATE.value:
            status, shown = await self.request("GET", f"/interpretations/{card['id']}/prompt")
            assert status == 200, shown
            body["reviewed_anchor"] = shown["anchor"]
        status, answer = await self.request("POST", f"/interpretations/{card['id']}/resolve", json=body)
        assert status == 200, answer

    async def refusals(self) -> dict[str, tuple[int, Any]]:
        """The answers to run, export and sharing."""
        answers = {
            "run": await self.request("POST", "/execute"),
            "export": await self.request("GET", "/state/yaml"),
            "share": await self.request("POST", "/mark-ready-for-review"),
        }
        assert {name: status for name, (status, _body) in answers.items()} == {"run": 422, "export": 409, "share": 409}, answers
        for _status, body in answers.values():
            if isinstance(body["detail"], dict):
                body["detail"].pop("request_id", None)
        return answers


@asynccontextmanager
async def _app(
    work_dir: Path, monkeypatch: pytest.MonkeyPatch, *, settings: WebSettings | None = None
) -> AsyncIterator[tuple[Any, AsyncClient, dict[str, str]]]:
    monkeypatch.setattr(web_app, "_boot_prime_openrouter_catalog", _skip_catalog_prime)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "reopened-review-fingerprint")
    monkeypatch.setenv(_PROFILE_SECRET, "fixture-provider-material")
    app = web_app.create_app(settings=_settings(work_dir) if settings is None else settings)
    app.state.auth_provider.create_user("alice", "alicepass123", display_name="Alice")
    wire_test_pipeline_user_authority(app, identity_id="alice", engine=app.state.session_engine)
    async with (
        LifespanManager(app, startup_timeout=60, shutdown_timeout=60),
        AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as client,
    ):
        # The start of a run is under test, not its rows: no provider is called.
        monkeypatch.setattr(app.state.execution_service, "_run_pipeline", lambda *_args, **_kwargs: None)
        login = await client.post("/api/auth/login", json={"username": "alice", "password": "alicepass123"})
        assert login.status_code == 200, login.text
        yield app, client, {"Authorization": f"Bearer {login.json()['access_token']}"}


async def _session(app: Any, client: AsyncClient, headers: dict[str, str]) -> _Session:
    created = await client.post("/api/sessions", headers=headers, json={"title": "tones"})
    assert created.status_code == 201, created.text
    return _Session(app, client, headers, created.json()["id"])


@pytest.mark.asyncio
async def test_prompt_then_term_then_prompt_again_leads_to_a_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work_dir = tmp_path / "work"
    async with _app(work_dir, monkeypatch) as (app, client, headers):
        never_approved = await _session(app, client, headers)
        await never_approved.store(work_dir, PLAIN)
        assert [card["kind"] for card in (await never_approved.load_page())[1]] == ["llm_prompt_template"]
        ordinary = await never_approved.refusals()

        session = await _session(app, client, headers)
        await session.ask_for_the_term(await session.store(work_dir, OPEN_TERM))
        cards = {card["kind"]: card for card in (await session.load_page())[1]}
        assert set(cards) == {"vague_term", "llm_prompt_template"}
        await session.edit(work_dir, "set_metadata", {"patch": {"name": "Review tones"}})
        cards = {card["kind"]: card for card in (await session.load_page())[1]}
        assert set(cards) == {"vague_term", "llm_prompt_template", "pipeline_decision"}
        assert cards["pipeline_decision"]["user_term"] == PROMPT_SHIELD_USER_TERM
        await session.approve(cards["pipeline_decision"])
        await session.approve(cards["llm_prompt_template"])
        [term] = await session.open_cards()
        await session.approve(term)

        validation, [again] = await session.load_page()
        assert again["kind"] == "llm_prompt_template"
        assert TERM_TEXT in again["llm_draft"]
        assert [error["error_code"] for error in validation["errors"]] == ["interpretation_review_pending"]
        assert await session.refusals() == ordinary
        assert [card["id"] for card in await session.open_cards()] == [again["id"]], "a refusal answers no card"

        await session.approve(again)

        validation, cards_left = await session.load_page()
        assert validation["is_valid"] is True, validation
        assert cards_left == []
        status, started = await session.request("POST", "/execute")
        assert status == 202, started
        assert (await session.load_page())[1] == []


@pytest.mark.asyncio
async def test_a_profile_chosen_after_an_accepted_model_leads_to_a_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work_dir = tmp_path / "work"
    monkeypatch.setenv(_SECRET, "fixture-own-material")
    async with _app(work_dir, monkeypatch) as (app, client, headers):
        session = await _session(app, client, headers)
        await session.store(work_dir, PLAIN, own_model=True)
        cards = (await session.load_page())[1]
        assert {card["kind"] for card in cards} == {"llm_prompt_template", "llm_model_choice"}
        for card in cards:
            await session.approve(card)

        patch = {"profile": "text-model", "provider": None, "model": None, "api_key": None}
        edited = await session.edit(work_dir, "patch_node_options", {"node_id": NODE, "patch": patch})

        rows = edited.nodes[0].options[INTERPRETATION_REQUIREMENTS_KEY]
        assert [(row["kind"], row["status"]) for row in rows] == [("llm_prompt_template", "resolved"), ("pipeline_decision", "pending")]
        _, [shield] = await session.load_page()
        assert shield["user_term"] == PROMPT_SHIELD_USER_TERM
        await session.approve(shield)
        validation, cards_left = await session.load_page()
        assert validation["is_valid"] is True, validation
        assert cards_left == []
        status, started = await session.request("POST", "/execute")
        assert status == 202, started
