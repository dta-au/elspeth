"""A user promises a column on the approval card; a row without it is rejected, and the run goes on.

Real app, routes and run: the upload, the accepted card, the execute route,
and the two answers from which the run page takes the count and the reason of
the discarded rows.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.web.app import create_app
from elspeth.web.composer.source_demand import SOURCE_DATA_CONTRACT_USER_TERM, build_source_data_contract_draft
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.coordination.contracts import SessionOperationKind
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.sessions.models import blobs_table
from elspeth.web.sessions.protocol import CompositionStateData
from tests.fixtures.identities import wire_test_pipeline_user_authority
from tests.integration.web.conftest import _save_composition_state_with_compose_authority
from tests.integration.web.test_execute_refuses_file_reference_paths import _settings

_ROWS = [{"id": 1, "colour": "red"}, {"id": 2}, {"id": 3, "colour": "blue"}]


class _Session:
    """One signed-in user with one session."""

    def __init__(self, app: Any, client: AsyncClient, headers: dict[str, str], session_id: str) -> None:
        self.app, self.client, self.headers, self.session_id = app, client, headers, session_id

    async def request(self, method: str, path: str, **arguments: Any) -> tuple[int, Any]:
        response = await self.client.request(method, path, headers=self.headers, **arguments)
        return response.status_code, response.json()

    async def upload(self, name: str, content: bytes, media_type: str) -> str:
        status, blob = await self.request("POST", f"/api/sessions/{self.session_id}/blobs", files={"file": (name, content, media_type)})
        assert status == 201, blob
        with self.app.state.session_engine.connect() as connection:
            return str(connection.execute(select(blobs_table.c.storage_path).where(blobs_table.c.id == blob["id"])).scalar_one())

    async def accept_the_card(self, plugin: str, options: dict[str, Any]) -> None:
        """Save a graph whose step needs ``colour``, show the card for it, and accept it as the user does."""
        service, session_id = self.app.state.session_service, UUID(self.session_id)
        observed = {"mode": "observed"}
        state = CompositionState(
            source=SourceSpec(plugin=plugin, on_success="rows", options=options | {"schema": observed}, on_validation_failure="discard"),
            nodes=(
                NodeSpec(
                    id="step",
                    node_type="transform",
                    plugin="passthrough",
                    input="rows",
                    on_success="primary",
                    on_error="discard",
                    options={"schema": observed | {"required_fields": ["colour"]}},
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
                    name="primary",
                    plugin="json",
                    options={"path": f"outputs/{self.session_id}/out.jsonl", "format": "jsonl", "schema": observed},
                    on_write_failure="discard",
                ),
            ),
            metadata=PipelineMetadata(name="Colours", description="One source, one step, one output."),
            version=1,
        ).to_dict()
        record = await _save_composition_state_with_compose_authority(
            service,
            session_id,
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
        lease = await SessionOperationLease.acquire(
            service.session_operation_authority,
            session_id=session_id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
        async with lease:
            card = (
                await service.create_pending_interpretation_event(
                    session_id=session_id,
                    composition_state_id=record.id,
                    affected_node_id="source",
                    tool_call_id="call_data_contract",
                    user_term=SOURCE_DATA_CONTRACT_USER_TERM,
                    kind=InterpretationKind.SOURCE_DATA_CONTRACT,
                    llm_draft=build_source_data_contract_draft(["colour"], None),
                    model_identifier="test-model",
                    model_version="1",
                    provider="anthropic",
                    composer_skill_hash="0" * 64,
                    session_operation_context=lease.context,
                )
            ).event
        status, accepted = await self.request(
            "POST", f"/api/sessions/{self.session_id}/interpretations/{card.id}/resolve", json={"choice": "accepted_as_drafted"}
        )
        assert status == 200, accepted

    async def finished_run(self, **approvals: str) -> dict[str, Any]:
        status, started = await self.request("POST", f"/api/sessions/{self.session_id}/execute", json=approvals or None)
        assert status == 202, started
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            status, run = await self.request("GET", f"/api/runs/{started['run_id']}")
            assert status == 200, run
            if run["status"] not in ("pending", "running"):
                return dict(run)
            await asyncio.sleep(0.2)
        raise AssertionError(f"the run did not end: {run}")


@asynccontextmanager
async def _session(work_dir: Path, **settings: Any) -> AsyncIterator[_Session]:
    app = create_app(settings=_settings(work_dir).model_copy(update={"plugin_allowlist": ("transform:passthrough",)} | settings))
    app.state.auth_provider.create_user("alice", "alicepass123", display_name="Alice")
    wire_test_pipeline_user_authority(app, identity_id="alice", engine=app.state.session_engine)
    async with (
        LifespanManager(app, startup_timeout=60, shutdown_timeout=60),
        AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as client,
    ):
        login = await client.post("/api/auth/login", json={"username": "alice", "password": "alicepass123"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        created = await client.post("/api/sessions", headers=headers, json={"title": "colours"})
        yield _Session(app, client, headers, created.json()["id"])


@pytest.mark.asyncio
async def test_a_row_without_the_promised_column_is_discarded_and_named(tmp_path: Path) -> None:
    async with _session(tmp_path) as session:
        content = "".join(json.dumps(row) + "\n" for row in _ROWS).encode()
        path = await session.upload("rows.jsonl", content, "application/x-ndjson")
        await session.accept_the_card("json", {"path": path, "format": "jsonl"})

        run = await session.finished_run()

        assert run["status"] == "completed", run
        [output] = (tmp_path / "outputs").rglob("out*.jsonl")
        assert [json.loads(line) for line in output.read_text().splitlines()] == [_ROWS[0], _ROWS[2]]
        # What the run page shows: how many rows were discarded, where, and why.
        summary = run["discard_summary"]
        assert (summary["total"], summary["validation_errors"]) == (1, 1)
        assert [(stage["stage"], stage["count"]) for stage in summary["stages"]] == [("source_validation", 1)]
        status, diagnostics = await session.request("GET", f"/api/runs/{run['run_id']}/diagnostics")
        assert status == 200, diagnostics
        assert [entry["error"] for entry in diagnostics["discards"]] == ["Required field 'colour' (colour) is missing"]


@pytest.mark.asyncio
async def test_a_promise_that_the_source_can_never_keep_is_refused_before_a_run(tmp_path: Path) -> None:
    """Every row of a text source has one field, so no user can promise another one."""
    async with _session(tmp_path) as session:
        path = await session.upload("lines.txt", b"one\ntwo\n", "text/plain")
        await session.accept_the_card("text", {"path": path, "column": "line"})

        status, validation = await session.request("POST", f"/api/sessions/{session.session_id}/validate")
        assert status == 200, validation
        started, refusal = await session.request("POST", f"/api/sessions/{session.session_id}/execute")

        assert started == 422, refusal
        for answer in (validation["errors"], refusal["detail"]["errors"]):
            [error] = answer
            assert "text source can never provide the guaranteed field(s) 'colour'; every row has only 'line'" in error["message"]
