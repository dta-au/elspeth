"""The downloads a finished run offers when it wrote one file several times: one for each file, with all its rows."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from elspeth.web.app import create_app
from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.config import WebSettings
from elspeth.web.sessions.protocol import SESSION_TERMINAL_RUN_STATUS_VALUES, CompositionStateData
from tests.fixtures.identities import wire_test_pipeline_user_authority
from tests.helpers.web_sources import upload_source
from tests.integration.web.conftest import _save_composition_state_with_compose_authority

_ACCEPTED, _REJECTED = "alpha", "beta"


async def _listed_and_downloaded(
    tmp_path: Path, *, plugin: str, suffix: str, rejected_to: str
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run two rows, one of which the source rejects; the two kinds of row are written one after the other.

    Returns the outputs listed and, by file name, the bytes or the refusal of every download offered.
    """
    settings = WebSettings(
        data_dir=tmp_path,
        landscape_url=f"sqlite:///{tmp_path}/runs/audit.db",
        payload_store_path=tmp_path / "payloads",
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_boot_probe_enabled=False,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
    )
    for name in ("blobs", "outputs", "runs"):
        (tmp_path / name).mkdir()
    (tmp_path / "payloads").mkdir(mode=0o700)
    app = create_app(settings=settings)
    app.state.auth_provider.create_user("testuser", "testpass123", display_name="Test User")
    wire_test_pipeline_user_authority(app, identity_id="testuser", engine=app.state.session_engine)
    async with (
        LifespanManager(app, startup_timeout=60, shutdown_timeout=60),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        login = await client.post("/api/auth/login", json={"username": "testuser", "password": "testpass123"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        created = await client.post("/api/sessions", headers=headers, json={"title": "several writes"})
        session_id = created.json()["id"]
        source = await upload_source(
            app.state.session_engine, tmp_path, session_id, f"id,name\n1,{_ACCEPTED}\nnot-a-number,{_REJECTED}\n".encode()
        )
        state = CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="primary",
                options={
                    "path": source.storage_path,
                    "blob_ref": str(source.id),
                    "schema": {"mode": "fixed", "fields": ["id: int", "name: str"]},
                },
                on_validation_failure=rejected_to,
            ),
            nodes=(),
            edges=(),
            outputs=tuple(
                OutputSpec(
                    name=name,
                    plugin=plugin,
                    options={"path": str(tmp_path / "outputs" / session_id / f"{name}{suffix}"), "schema": {"mode": "observed"}},
                    on_write_failure="discard",
                )
                for name in dict.fromkeys(("primary", rejected_to))
            ),
            metadata=PipelineMetadata(name="Several writes", description="Accepted and rejected rows"),
            version=1,
        ).to_dict()
        await _save_composition_state_with_compose_authority(
            app.state.session_service,
            UUID(session_id),
            CompositionStateData(
                sources=state["sources"],
                nodes=state["nodes"],
                edges=state["edges"],
                outputs=state["outputs"],
                metadata_=state["metadata"],
                is_valid=True,
                validation_errors=None,
            ),
            provenance="session_seed",
        )
        started = await client.post(f"/api/sessions/{session_id}/execute", headers=headers)
        assert started.status_code == 202, started.text
        run_id = started.json()["run_id"]
        async with asyncio.timeout(60):
            while (body := (await client.get(f"/api/runs/{run_id}", headers=headers)).json())[
                "status"
            ] not in SESSION_TERMINAL_RUN_STATUS_VALUES:
                await asyncio.sleep(0.05)
        listed = (await client.get(f"/api/runs/{run_id}/outputs", headers=headers)).json()["artifacts"]
        assert listed, body
        offered: dict[str, Any] = {}
        for artifact in listed:
            if artifact["downloadable"]:
                name = Path(artifact["path_or_uri"]).name
                assert name not in offered, "one download for each file"
                answer = await client.get(f"/api/runs/{run_id}/outputs/{artifact['artifact_id']}/content", headers=headers)
                offered[name] = answer.text if answer.status_code == 200 else answer.status_code
        return listed, offered


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(("plugin", "suffix"), [("csv", ".csv"), ("json", ".json")], ids=["extended", "written anew"])
async def test_a_file_the_run_wrote_twice_is_offered_once_with_all_rows(tmp_path: Path, plugin: str, suffix: str) -> None:
    listed, offered = await _listed_and_downloaded(tmp_path, plugin=plugin, suffix=suffix, rejected_to="primary")
    assert len(listed) == 2, "both writes stay in the list"
    assert list(offered) == [f"primary{suffix}"]
    assert _ACCEPTED in str(offered[f"primary{suffix}"]) and _REJECTED in str(offered[f"primary{suffix}"])


@pytest.mark.integration
@pytest.mark.asyncio
async def test_two_files_are_both_offered(tmp_path: Path) -> None:
    _listed, offered = await _listed_and_downloaded(tmp_path, plugin="csv", suffix=".csv", rejected_to="rejected")
    assert sorted(offered) == ["primary.csv", "rejected.csv"]
    assert _ACCEPTED in str(offered["primary.csv"]) and _REJECTED in str(offered["rejected.csv"])
