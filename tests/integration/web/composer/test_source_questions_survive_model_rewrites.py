"""A source question stays open when the model rewrites the same input binding.

Every rewrite under test is written through ``POST /messages`` by a scripted
provider tool call. The source question is staged through the real session
service under a real compose lease because the proposal gate correctly refuses
an observed source whose downstream field demand has not yet been reviewed.
"""

from __future__ import annotations

import asyncio
import csv
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import litellm
import pytest
from httpx import ASGITransport, AsyncClient

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.auth.middleware import get_current_user
from elspeth.web.auth.models import UserIdentity
from elspeth.web.blobs.routes import create_blobs_router
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer.service import ComposerAvailability, ComposerServiceImpl
from elspeth.web.composer.source_demand import build_source_data_contract_draft, sample_header_for_source
from elspeth.web.coordination.contracts import SessionOperationKind
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution.routes import create_execution_router
from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY, current_source_data_contract_demand
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.protocol import CompositionStateData
from tests.fixtures.composer_fakes import StaticPluginSnapshotFactory
from tests.helpers import execution_custody
from tests.helpers.composer_operations import message_body, submit_and_settle
from tests.helpers.web_sources import csv_source, graph_source
from tests.integration.web.composer.test_interpretation_run_backstop import _build_execution_service
from tests.unit.web.composer.test_tools import _VALID_AWS_S3_PROFILE_OPTIONS, _profiled_s3_policy_pair
from tests.unit.web.sessions.test_routes import _make_app

execution_fixture = execution_custody.execution_fixture
_RUN_HINT = "Resolve the pending interpretation review before running. If no review card is shown, send a composer message so the pending reviews are surfaced."
_SITE = {
    "component_id": "source",
    "component_type": "source",
    "kind": InterpretationKind.SOURCE_DATA_CONTRACT.value,
    "user_term": "source_data_contract",
}
_ROWS = b"colour,size\nred,large\nblue,small\n"


class _Provider:
    """Script only provider replies; the compose loop and routes remain real."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.responses: list[dict[str, Any]] = []

    def proposal(self, pipeline: dict[str, Any]) -> None:
        self.responses = [self._tool_message("emit_pipeline_proposal", {"pipeline": pipeline})]

    def mutation(self, name: str, arguments: dict[str, Any]) -> None:
        self.responses = [
            self._tool_message(name, arguments),
            *({"role": "assistant", "content": "The source still needs your answer."} for _attempt in range(3)),
        ]

    @staticmethod
    def _tool_message(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": f"call-{uuid4()}", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}],
        }

    async def __call__(self, **kwargs: Any) -> litellm.ModelResponse:
        if kwargs["model"] == self.app.state.settings.composer_advisor_model:
            verdict: dict[str, Any] = {"verdict": "CLEAN", "category": "other", "steps": [], "findings": "CLEAN", "note": None}
            response_format = kwargs["response_format"] if "response_format" in kwargs else None
            if response_format is not None and response_format["json_schema"]["name"] == "advisor_end_response":
                verdict["publication_verdict"] = "ADMIT"
            message = {"role": "assistant", "content": json.dumps(verdict)}
        else:
            assert self.responses, "scripted provider exhausted"
            message = self.responses.pop(0)
        return litellm.ModelResponse(
            model=kwargs["model"],
            choices=[{"index": 0, "message": message, "finish_reason": "tool_calls" if "tool_calls" in message else "stop"}],
            usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        )


class _Session:
    def __init__(self, app: Any, client: AsyncClient, session_id: UUID, provider: _Provider) -> None:
        self.app = app
        self.client = client
        self.session_id = session_id
        self.provider = provider

    @property
    def url(self) -> str:
        return f"/api/sessions/{self.session_id}"

    def act_as(self, user_id: str) -> None:
        identity = UserIdentity(user_id=user_id, username=user_id)

        async def current_user() -> UserIdentity:
            return identity

        self.app.dependency_overrides[get_current_user] = current_user

    async def turn(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.provider.mutation(name, arguments)
        head = await self.app.state.session_service.get_current_state(self.session_id)
        assert head is not None
        settled = await submit_and_settle(
            self.client, self.app, path=f"{self.url}/messages", body=message_body("Keep building this pipeline.", state_id=head.id)
        )
        assert settled.final.json()["status"] == "completed", settled.final.text
        return settled.result()

    async def cards(self) -> list[dict[str, Any]]:
        response = await self.client.get(f"{self.url}/interpretations", params={"status": "pending"})
        assert response.status_code == 200, response.text
        return list(response.json()["events"])

    async def stage_source_question(self, required_fields: list[str] | None = None) -> None:
        """Stage a source-contract question on a persisted graph with real custody."""
        service = self.app.state.session_service
        current_record = await service.get_current_state(self.session_id)
        assert current_record is not None
        lease = await SessionOperationLease.acquire(
            service.session_operation_authority,
            session_id=self.session_id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
        async with lease:
            record = current_record
            if required_fields is not None:
                document = state_from_record(current_record).to_dict()
                [node] = document["nodes"]
                assert node["id"] == "needs_fields"
                node["options"] = {"schema": {"mode": "observed", "required_fields": required_fields}}
                record = await service.save_composition_state(
                    self.session_id,
                    CompositionStateData(
                        sources=document["sources"],
                        nodes=document["nodes"],
                        edges=document["edges"],
                        outputs=document["outputs"],
                        metadata_=document["metadata"],
                        is_valid=False,
                    ),
                    provenance="tool_call",
                    session_operation_context=lease.context,
                )
            staged = state_from_record(record)
            demanded_fields = current_source_data_contract_demand(staged, "source")
            assert demanded_fields
            await service.create_pending_interpretation_event(
                session_id=self.session_id,
                composition_state_id=record.id,
                affected_node_id="source",
                tool_call_id=f"source-question-setup:{uuid4()}",
                user_term="source_data_contract",
                kind=InterpretationKind.SOURCE_DATA_CONTRACT,
                llm_draft=build_source_data_contract_draft(demanded_fields, sample_header_for_source(staged.sources["source"])),
                model_identifier="test-model",
                model_version="1",
                provider="test",
                composer_skill_hash="0" * 64,
                session_operation_context=lease.context,
            )

    async def answer_source_card(self) -> None:
        [card] = [card for card in await self.cards() if card["kind"] == InterpretationKind.SOURCE_DATA_CONTRACT.value]
        response = await self.client.post(f"{self.url}/interpretations/{card['id']}/resolve", json={"choice": "accepted_as_drafted"})
        assert response.status_code == 200, response.text

    async def assert_waits_at_run(self) -> None:
        cards = [card for card in await self.cards() if card["kind"] == InterpretationKind.SOURCE_DATA_CONTRACT.value]
        assert len(cards) == 1
        card = cards[0]
        assert card["affected_node_id"] == "source"
        assert card["user_term"] == "source_data_contract"
        assert json.loads(card["llm_draft"])["demanded_fields"]
        checked = await self.client.post(f"{self.url}/validate")
        assert checked.status_code == 200, checked.text
        [review_error] = [entry for entry in checked.json()["errors"] if entry["error_code"] == "interpretation_review_pending"]
        assert review_error["component_id"] == "source"
        assert review_error["suggestion"] == _RUN_HINT
        executed = await self.client.post(f"{self.url}/execute")
        assert executed.status_code == 422, executed.text
        assert executed.json()["detail"]["interpretation_sites"] == [_SITE]

    async def answer_and_run_csv(self) -> list[dict[str, str]]:
        await self.answer_source_card()
        executed = await self.client.post(f"{self.url}/execute")
        assert executed.status_code == 202, executed.text
        run_id = UUID(executed.json()["run_id"])
        status = ""
        for _attempt in range(300):
            run = await self.app.state.session_service.get_run(run_id)
            status = run.status
            if status in {"completed", "failed", "cancelled"}:
                break
            await asyncio.sleep(0.02)
        assert status == "completed", status
        output = Path(self.app.state.settings.data_dir) / "outputs" / str(self.session_id) / "result.csv"
        assert output.is_file()
        with output.open(newline="") as stream:
            return list(csv.DictReader(stream))


@asynccontextmanager
async def _session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture: execution_custody.ExecutionTestCustody, *, writer: str
) -> AsyncIterator[tuple[_Session, str | None]]:
    app, sessions = _make_app(tmp_path)
    engine = app.state.session_engine
    app.state.settings = app.state.settings.model_copy(
        update={"compartment_id": "test-compartment", "composer_prompt_guard_mode": "debug-when-unconfigured", "workflow_governance": "on"}
    )
    app.state.blob_service = BlobServiceImpl(engine, tmp_path)
    app.include_router(create_blobs_router())
    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **kwargs: ComposerAvailability(available=True, model=kwargs["model"], provider="test"),
    )
    view, snapshot = _profiled_s3_policy_pair()
    app.state.catalog_service = view._full
    app.state.operator_profile_registry = view._profiles
    app.state.plugin_snapshot_factory = StaticPluginSnapshotFactory(snapshot)
    composer = ComposerServiceImpl(
        app.state.catalog_service,
        app.state.settings,
        sessions_service=sessions,
        session_engine=engine,
        blob_service=app.state.blob_service,
        plugin_snapshot_factory=app.state.plugin_snapshot_factory.for_user_id,
        operator_profile_registry=app.state.operator_profile_registry,
    )
    app.state.composer_service = composer
    app.state.interpretation_surfacing = composer._interpretation_surfacing
    execution = _build_execution_service(tmp_path, sessions, app.state.scoped_secret_resolver, execution_fixture=execution_fixture)
    execution.set_openrouter_catalog_snapshot(sha256="b" * 64, source="bundled")
    app.state.execution_service = execution
    app.state.execution_lease_release_registry = execution.execution_lease_release_registry
    app.include_router(create_execution_router())
    provider = _Provider(app)
    monkeypatch.setattr(litellm, "acompletion", provider)
    try:
        async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as client:
            created = await client.post("/api/sessions", json={"title": "Source questions"})
            assert created.status_code == 201, created.text
            session_id = UUID(created.json()["id"])
            preferences = {"trust_mode": "auto_commit", "density_default": "high"}
            assert (await client.patch(f"/api/sessions/{session_id}/composer/preferences", json=preferences)).status_code == 200
            blob_id: str | None = None
            if writer in {"set_source_from_blob", "set_source_from_blobs", "set_pipeline"}:
                uploaded = await client.post(f"/api/sessions/{session_id}/blobs", files={"file": ("rows.csv", _ROWS, "text/csv")})
                assert uploaded.status_code == 201, uploaded.text
                blob_id = uploaded.json()["id"]
                source = csv_source(blob_id)
            else:
                source = graph_source()
                source["options"] = dict(_VALID_AWS_S3_PROFILE_OPTIONS)
            pipeline = _pipeline(session_id, source)
            provider.proposal(pipeline)
            settled = await submit_and_settle(
                client,
                app,
                path=f"/api/sessions/{session_id}/messages",
                body=message_body("Build a pipeline that needs colour.", state_id=None),
            )
            assert settled.final.json()["status"] == "completed", settled.final.text
            if await sessions.get_current_state(session_id) is None:
                proposals = await client.get(f"/api/sessions/{session_id}/proposals", params={"status": "pending"})
                assert proposals.status_code == 200, proposals.text
                [proposal] = proposals.json()
                accepted = await client.post(
                    f"/api/sessions/{session_id}/proposals/{proposal['id']}/accept",
                    json={"draft_hash": proposal["pipeline_metadata"]["draft_hash"]},
                )
                assert accepted.status_code == 200, accepted.text
            session = _Session(app, client, session_id, provider)
            await session.stage_source_question(["colour"])
            yield (session, blob_id)
    finally:
        await app.state.composer_async_worker.stop()
        engine.dispose()


def _pipeline(session_id: UUID, source: dict[str, Any]) -> dict[str, Any]:
    return {
        "source": source,
        "nodes": [
            {
                "id": "needs_fields",
                "node_type": "transform",
                "plugin": "passthrough",
                "input": "rows",
                "on_success": "main",
                "on_error": "discard",
                "options": {"schema": {"mode": "observed"}},
            }
        ],
        "edges": [],
        "outputs": [
            {
                "sink_name": "main",
                "plugin": "csv",
                "options": {
                    "path": f"outputs/{session_id}/result.csv",
                    "schema": {"mode": "observed"},
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
                "on_write_failure": "discard",
            }
        ],
        "metadata": {"name": "Source questions"},
    }


def _without_review_rows(options: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in options.items() if key != INTERPRETATION_REQUIREMENTS_KEY}


def _rewrite(writer: str, state: Any, blob_id: str | None) -> tuple[str, dict[str, Any]]:
    source = state.sources["source"]
    options = _without_review_rows(deep_thaw(source.options))
    if writer == "set_source":
        return (
            writer,
            {
                "plugin": source.plugin,
                "on_success": source.on_success,
                "on_validation_failure": source.on_validation_failure,
                "options": options,
            },
        )
    if writer in {"set_source_from_blob", "set_source_from_blobs"}:
        assert blob_id is not None
        public_options = {key: value for key, value in options.items() if key not in {"blob_ref", "blobs", "path", "file"}}
        arguments = {"on_success": source.on_success, "on_validation_failure": source.on_validation_failure, "options": public_options}
        if writer == "set_source_from_blob":
            arguments["blob_id"] = blob_id
        else:
            arguments["blob_ids"] = [blob_id]
        return (writer, arguments)
    document = state.to_dict()
    assert writer == "set_pipeline" and blob_id is not None
    assert options.pop("blob_ref") == blob_id
    del options["path"]
    document["sources"]["source"].update(options=options, blob_id=blob_id)
    outputs = []
    for stored in document["outputs"]:
        output = dict(stored)
        sink_name = output.pop("name")
        outputs.append({"sink_name": sink_name, **output})
    document["outputs"] = outputs
    return (
        writer,
        {
            "source": document["sources"]["source"],
            "nodes": document["nodes"],
            "edges": document["edges"],
            "outputs": document["outputs"],
            "metadata": document["metadata"],
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("history", ["open", "answered_then_demand_changed"])
@pytest.mark.parametrize("writer", ["set_source", "set_source_from_blob", "set_source_from_blobs", "set_pipeline"])
async def test_same_binding_rewrite_keeps_the_source_question_visible_and_blocks_execute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture: execution_custody.ExecutionTestCustody, writer: str, history: str
) -> None:
    async with _session(tmp_path, monkeypatch, execution_fixture, writer=writer) as (session, blob_id):
        await session.assert_waits_at_run()
        if history == "answered_then_demand_changed":
            await session.answer_source_card()
            changed = await session.turn(
                "patch_node_options",
                {"node_id": "needs_fields", "patch": {"schema": {"mode": "observed", "required_fields": ["colour", "size"]}}},
            )
            assert changed["state"] is not None
            await session.stage_source_question()
        head = state_from_record(await session.app.state.session_service.get_current_state(session.session_id))
        name, arguments = _rewrite(writer, head, blob_id)
        rewritten = await session.turn(name, arguments)
        assert rewritten["state"] is not None
        await session.assert_waits_at_run()
        if writer in {"set_pipeline", "set_source_from_blob"}:
            assert await session.answer_and_run_csv() == [{"colour": "red", "size": "large"}, {"colour": "blue", "size": "small"}]
