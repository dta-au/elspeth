"""A stored draft whose two sources a run would read as one does not start; with two names every row arrives."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, select

from elspeth.web.app import create_app
from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.config import WebSettings
from elspeth.web.sessions.models import runs_table
from elspeth.web.sessions.protocol import CompositionStateData
from tests.fixtures.identities import wire_test_pipeline_user_authority
from tests.helpers.web_sources import upload_source
from tests.integration.web.conftest import _save_composition_state_with_compose_authority

SCHEMA = {"mode": "observed"}


def _settings(folder: Path) -> WebSettings:
    for name in ("runs", "outputs", "blobs"):
        (folder / name).mkdir()
    (folder / "payloads").mkdir(mode=0o700)
    return WebSettings(
        data_dir=folder,
        landscape_url=f"sqlite:///{folder}/runs/audit.db",
        payload_store_path=folder / "payloads",
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_boot_probe_enabled=False,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
    )


ROWS = {"Orders": "text\na\nb\n", "orders": "text\nc\n"}


@asynccontextmanager
async def signed_in(folder: Path) -> AsyncIterator[tuple[FastAPI, AsyncClient, dict[str, str], str]]:
    """The app, a client, the headers of its user and the id of an empty session."""
    from asgi_lifespan import LifespanManager

    app = create_app(settings=_settings(folder))
    app.state.auth_provider.create_user("alice", "alicepass123", display_name="Alice")
    wire_test_pipeline_user_authority(app, identity_id="alice", engine=app.state.session_engine)
    async with (
        LifespanManager(app, startup_timeout=60, shutdown_timeout=60),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        login = await client.post("/api/auth/login", json={"username": "alice", "password": "alicepass123"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        created = await client.post("/api/sessions", headers=headers, json={"title": "Two sources"})
        yield app, client, headers, created.json()["id"]


async def start_and_wait(client: AsyncClient, headers: dict[str, str], session: str) -> tuple[Response, dict[str, Any]]:
    """Start the pipeline and, if a run began, wait for its end."""
    started = await client.post(f"{session}/execute", headers=headers)
    run: dict[str, Any] = {}
    # Bounds a hang only.
    for _ in range(600 if started.status_code == 202 else 0):
        run = (await client.get(f"/api/runs/{started.json()['run_id']}", headers=headers)).json()
        if run["status"] in ("completed", "failed", "cancelled"):
            break
        await asyncio.sleep(0.1)
    return started, run


async def _draft(app: FastAPI, session_id: str, names: tuple[str, str]) -> CompositionStateData:
    """Two sources, each with its own file, that send to one output."""
    folder = app.state.settings.data_dir
    sources = {}
    for name, rows in zip(names, ROWS.values(), strict=True):
        blob = await upload_source(app.state.session_engine, folder, session_id, rows.encode(), filename=f"{len(sources)}.csv")
        sources[name] = SourceSpec(
            plugin="csv",
            on_success="main",
            options={"path": blob.storage_path, "blob_ref": str(blob.id), "schema": SCHEMA},
            on_validation_failure="discard",
        )
    output = {"path": str(folder / "outputs" / session_id / "main.jsonl"), "schema": SCHEMA, "collision_policy": "auto_increment"}
    state = CompositionState(
        sources=sources,
        nodes=(),
        edges=(),
        outputs=(OutputSpec(name="main", plugin="json", options=output, on_write_failure="discard"),),
        metadata=PipelineMetadata(name="Two sources"),
        version=1,
    ).to_dict()
    return CompositionStateData(
        sources=state["sources"],
        nodes=state["nodes"],
        edges=state["edges"],
        outputs=state["outputs"],
        metadata_=state["metadata"],
        is_valid=True,
        validation_errors=None,
    )


def rows_written(folder: Path, session_id: str) -> list[str]:
    files = (folder / "outputs" / session_id).glob("*.jsonl")
    return sorted(json.loads(line)["text"] for file in files for line in file.read_text().splitlines())


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("names", "status", "rows"),
    [
        pytest.param(("Orders", "orders"), 422, [], id="one name in two spellings"),
        pytest.param(("first_orders", "orders"), 202, ["a", "b", "c"], id="two names"),
    ],
)
async def test_a_stored_draft_runs_with_every_source_or_not_at_all(
    names: tuple[str, str], status: int, rows: list[str], tmp_path: Path
) -> None:
    async with signed_in(tmp_path) as (app, client, headers, session_id):
        await _save_composition_state_with_compose_authority(
            app.state.session_service, UUID(session_id), await _draft(app, session_id, names), provenance="session_seed"
        )
        started, run = await start_and_wait(client, headers, f"/api/sessions/{session_id}")
        with app.state.session_engine.connect() as connection:
            runs = connection.execute(select(func.count()).select_from(runs_table)).scalar_one()

    assert (started.status_code, rows_written(tmp_path, session_id)) == (status, rows), started.text
    if status == 422:
        assert "sources: 'Orders' and 'orders' differ only in capitals; rename or remove one of them" in started.text
        assert runs == 0
    else:
        assert run["status"] == "completed", run
