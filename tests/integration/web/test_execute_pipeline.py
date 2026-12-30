"""End-to-end integration test: CSV -> passthrough -> CSV through web layer.

This test uses the REAL engine code path — no mocks for the pipeline itself.
The web layer (routes, ExecutionService, ProgressBroadcaster) is exercised
with a real FastAPI test client. The pipeline runs a CSV source through a
passthrough transform to a CSV sink.

Test strategy (confirmed by panel review):
- REST for session creation (exercises auth + IDOR + route)
- Programmatic CompositionState construction + save via session service
  (bypasses LLM composer — we're testing execution, not composition)
- REST for execute/poll/results (exercises the Sub-5 path end-to-end)
"""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
import time
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from tests.fixtures.identities import wire_test_pipeline_user_authority
from tests.integration.web.conftest import _save_composition_state_with_compose_authority

FIXTURES_DIR = Path(__file__).parent / "fixtures"
TEST_CSV = FIXTURES_DIR / "test_input.csv"

# elspeth-5069612f3c — gate-routed reproducer CSV with the ``tier`` column.
GATE_ROUTED_CSV_CONTENT = "id,tier\n1,high\n2,low\n3,high\n4,low\n"


@pytest.fixture
def work_dir(tmp_path: Path) -> Path:
    """Create a working directory with the test CSV and output dir."""
    blobs_dir = tmp_path / "blobs"
    blobs_dir.mkdir()
    csv_dest = blobs_dir / "input.csv"
    shutil.copy(TEST_CSV, csv_dest)
    output_dir = tmp_path / "outputs"
    output_dir.mkdir()
    audit_dir = tmp_path / "runs"
    audit_dir.mkdir()
    payloads_dir = tmp_path / "payloads"
    payloads_dir.mkdir(mode=0o700)
    return tmp_path


@pytest.mark.integration
class TestEndToEndPipelineExecution:
    """Full lifecycle through the web layer with real engine execution."""

    @pytest.mark.asyncio
    async def test_csv_passthrough_csv(self, work_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """
        1. Register + login test user
        2. Create session via REST
        3. Save CompositionState programmatically (bypass LLM composer)
        4. Execute via REST -> get run_id
        5. Poll status -> eventually 'completed'
        6. Verify results: accounting.source.rows_processed > 0 and accounting.tokens.failed == 0
        7. Verify landscape_run_id links to audit trail
        """
        from elspeth.contracts import hashing
        from elspeth.web.app import create_app
        from elspeth.web.composer.state import (
            CompositionState,
            OutputSpec,
            PipelineMetadata,
            SourceSpec,
        )
        from elspeth.web.config import WebSettings
        from elspeth.web.sessions.protocol import CompositionStateData

        patched_version = "sha256-rfc8785-test"
        monkeypatch.setattr(hashing, "CANONICAL_VERSION", patched_version)
        settings = WebSettings(
            data_dir=work_dir,
            landscape_url=f"sqlite:///{work_dir}/runs/audit.db",
            payload_store_path=work_dir / "payloads",
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_boot_probe_enabled=False,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        app = create_app(settings=settings)

        # Create test user via the auth provider directly (no /register endpoint)
        auth_provider = app.state.auth_provider
        auth_provider.create_user("testuser", "testpass123", display_name="Test User")
        wire_test_pipeline_user_authority(app, identity_id="testuser", engine=app.state.session_engine)

        from asgi_lifespan import LifespanManager

        async with (
            LifespanManager(app, startup_timeout=60, shutdown_timeout=60),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
        ):
            # Authenticate via /login endpoint
            resp = await client.post(
                "/api/auth/login",
                json={"username": "testuser", "password": "testpass123"},
            )
            assert resp.status_code == 200, f"Login failed: {resp.text}"
            token = resp.json()["access_token"]
            auth_headers = {"Authorization": f"Bearer {token}"}

            # 1. Create session via REST
            resp = await client.post(
                "/api/sessions",
                headers=auth_headers,
                json={"title": "Integration test session"},
            )
            assert resp.status_code == 201, f"Session creation failed: {resp.text}"
            session_id = resp.json()["id"]  # SessionResponse.id, NOT session_id

            # 2. Save composition state programmatically
            session_blob_dir = work_dir / "blobs" / session_id
            session_blob_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy(work_dir / "blobs" / "input.csv", session_blob_dir / "input.csv")
            csv_path = str(session_blob_dir / "input.csv")
            output_path = str(work_dir / "outputs" / session_id / "result.csv")

            state = CompositionState(
                source=SourceSpec(
                    plugin="csv",
                    on_success="primary",
                    options={
                        "path": csv_path,
                        "schema": {
                            "mode": "fixed",
                            "fields": ["id: int", "name: str", "value: int"],
                        },
                    },
                    on_validation_failure="discard",
                ),
                nodes=(),
                edges=(),
                outputs=(
                    OutputSpec(
                        name="primary",
                        plugin="csv",
                        options={
                            "path": output_path,
                            "schema": {
                                "mode": "fixed",
                                "fields": ["id: int", "name: str", "value: int"],
                            },
                        },
                        on_write_failure="discard",
                    ),
                ),
                metadata=PipelineMetadata(
                    name="Integration Test Pipeline",
                    description="CSV passthrough for Sub-5 integration test",
                ),
                version=1,
            )

            # Convert to CompositionStateData for saving
            state_d = state.to_dict()
            state_data = CompositionStateData(
                sources=state_d["sources"],
                nodes=state_d["nodes"],
                edges=state_d["edges"],
                outputs=state_d["outputs"],
                metadata_=state_d["metadata"],  # metadata_ (underscore)
                is_valid=True,
                validation_errors=None,
            )
            session_service = app.state.session_service
            await _save_composition_state_with_compose_authority(
                session_service,
                UUID(session_id),
                state_data,
                provenance="session_seed",
            )

            # 3. Execute via REST
            resp = await client.post(
                f"/api/sessions/{session_id}/execute",
                headers=auth_headers,
            )
            assert resp.status_code == 202, f"Execute failed: {resp.text}"
            run_id = resp.json()["run_id"]

            # 4. Poll to completion (timeout after 30s)
            deadline = time.monotonic() + 30
            status: dict[str, Any] = {}
            while time.monotonic() < deadline:
                resp = await client.get(
                    f"/api/runs/{run_id}",
                    headers=auth_headers,
                )
                assert resp.status_code == 200
                status = resp.json()
                if status["status"] in ("completed", "failed", "cancelled"):
                    break
                await asyncio.sleep(0.5)
            else:
                pytest.fail("Pipeline did not complete within 30 seconds")

            # 5. Verify results
            assert status["status"] == "completed", f"Pipeline failed: {status.get('error')}"
            accounting = status["accounting"]
            assert accounting is not None
            assert accounting["source"]["rows_processed"] > 0
            assert accounting["tokens"]["failed"] == 0

            # 6. Verify landscape_run_id links to real audit trail
            assert status["landscape_run_id"] is not None

            # 7. Verify output file was created
            output_file = work_dir / "outputs" / session_id / "result.csv"
            assert output_file.exists()

            # 8. Verify audit database exists
            audit_db = work_dir / "runs" / "audit.db"
            assert audit_db.exists()
            with sqlite3.connect(audit_db) as connection:
                recorded_versions = connection.execute("SELECT canonical_version FROM runs").fetchall()
            assert recorded_versions == [(patched_version,)]

            # 9. Verify results endpoint
            resp = await client.get(
                f"/api/runs/{run_id}/results",
                headers=auth_headers,
            )
            assert resp.status_code == 200
            results = resp.json()
            assert results["accounting"]["source"]["rows_processed"] > 0
            assert results["landscape_run_id"] is not None


@pytest.mark.integration
class TestGateRoutedPipelineExecution:
    """elspeth-5069612f3c / elspeth-71520f5e30 — API half of the VAL gate
    for the gate-only-pipeline misclassification bug.

    Mirrors the engine-layer test in test_composer_runtime_agreement.py but
    exercises the FastAPI surface the user actually reported the bug
    against. Without this test, the L3 row-count predicate mirror
    (_check_status_row_count_invariant) AND the sessions read-side Tier-1
    status guards (RunRecord.__post_init__ — NOT a row-count mirror, but
    enforces status enum / finished_at / landscape_run_id / error invariants)
    are not exercised end-to-end and the user's reported reproducer goes
    unverified.
    """

    @pytest.mark.asyncio
    async def test_gate_routed_pipeline_classifies_as_completed_via_api(
        self,
        work_dir: Path,
    ) -> None:
        """Gate-only pipeline (every row terminally gate-routed; no on_success
        success-path sink) must surface as RunStatus.COMPLETED on
        /api/runs/{run_id}, NOT FAILED with the misleading
        "No row reached the success path" structural-failure message.

        Pre-PR (commit cc895589): /api/runs/{run_id} returns status='failed'
        with the synthetic structural error. Post-PR: returns
        status='completed' with routed successes represented as both lifecycle
        token successes and the accounting.routing.routed_success subset counter.
        """
        from elspeth.web.app import create_app
        from elspeth.web.composer.state import (
            CompositionState,
            EdgeSpec,
            NodeSpec,
            OutputSpec,
            PipelineMetadata,
            SourceSpec,
        )
        from elspeth.web.config import WebSettings
        from elspeth.web.sessions.protocol import CompositionStateData

        settings = WebSettings(
            data_dir=work_dir,
            landscape_url=f"sqlite:///{work_dir}/runs/audit.db",
            payload_store_path=work_dir / "payloads",
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_boot_probe_enabled=False,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=b"\x00" * 32,
        )
        app = create_app(settings=settings)

        auth_provider = app.state.auth_provider
        auth_provider.create_user("gateuser", "gatepass123", display_name="Gate User")
        wire_test_pipeline_user_authority(app, identity_id="gateuser", engine=app.state.session_engine)

        from asgi_lifespan import LifespanManager

        async with (
            LifespanManager(app, startup_timeout=60, shutdown_timeout=60),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
        ):
            resp = await client.post(
                "/api/auth/login",
                json={"username": "gateuser", "password": "gatepass123"},
            )
            assert resp.status_code == 200, f"Login failed: {resp.text}"
            token = resp.json()["access_token"]
            auth_headers = {"Authorization": f"Bearer {token}"}

            resp = await client.post(
                "/api/sessions",
                headers=auth_headers,
                json={"title": "Gate-routed reproducer session"},
            )
            assert resp.status_code == 201, f"Session creation failed: {resp.text}"
            session_id = resp.json()["id"]

            # Scope the source and sink fixtures to the newly created session.
            gate_csv = work_dir / "blobs" / session_id / "input.csv"
            gate_csv.parent.mkdir(parents=True, exist_ok=True)
            gate_csv.write_text(GATE_ROUTED_CSV_CONTENT)
            csv_path = str(gate_csv)
            high_path = str(work_dir / "outputs" / session_id / "high.csv")
            low_path = str(work_dir / "outputs" / session_id / "low.csv")
            row_schema = {
                "mode": "fixed",
                "fields": ["id: int", "tier: str"],
            }

            state = CompositionState(
                source=SourceSpec(
                    plugin="csv",
                    on_success="csv_in_out",
                    options={"path": csv_path, "schema": row_schema},
                    on_validation_failure="discard",
                ),
                nodes=(
                    NodeSpec(
                        id="tier_gate",
                        node_type="gate",
                        plugin=None,
                        input="csv_in_out",
                        on_success=None,
                        on_error="discard",
                        options={},
                        condition="row['tier'] == 'high'",
                        routes={"true": "high_priority", "false": "low_priority"},
                        fork_to=None,
                        branches=None,
                        policy=None,
                        merge=None,
                    ),
                ),
                edges=(
                    EdgeSpec(
                        id="e_source_gate",
                        from_node="source",
                        to_node="tier_gate",
                        edge_type="on_success",
                        label=None,
                    ),
                    EdgeSpec(
                        id="e_gate_high",
                        from_node="tier_gate",
                        to_node="high_priority",
                        edge_type="route_true",
                        label="true",
                    ),
                    EdgeSpec(
                        id="e_gate_low",
                        from_node="tier_gate",
                        to_node="low_priority",
                        edge_type="route_false",
                        label="false",
                    ),
                ),
                outputs=(
                    OutputSpec(
                        name="high_priority",
                        plugin="csv",
                        options={"path": high_path, "schema": row_schema},
                        on_write_failure="discard",
                    ),
                    OutputSpec(
                        name="low_priority",
                        plugin="csv",
                        options={"path": low_path, "schema": row_schema},
                        on_write_failure="discard",
                    ),
                ),
                metadata=PipelineMetadata(
                    name="Gate-routed reproducer",
                    description="elspeth-71520f5e30 reproducer",
                ),
                version=1,
            )

            state_d = state.to_dict()
            state_data = CompositionStateData(
                sources=state_d["sources"],
                nodes=state_d["nodes"],
                edges=state_d["edges"],
                outputs=state_d["outputs"],
                metadata_=state_d["metadata"],
                is_valid=True,
                validation_errors=None,
            )
            session_service = app.state.session_service
            await _save_composition_state_with_compose_authority(
                session_service,
                UUID(session_id),
                state_data,
                provenance="session_seed",
            )

            resp = await client.post(
                f"/api/sessions/{session_id}/execute",
                headers=auth_headers,
            )
            assert resp.status_code == 202, f"Execute failed: {resp.text}"
            run_id = resp.json()["run_id"]

            deadline = time.monotonic() + 30
            status: dict[str, Any] = {}
            while time.monotonic() < deadline:
                resp = await client.get(
                    f"/api/runs/{run_id}",
                    headers=auth_headers,
                )
                assert resp.status_code == 200
                status = resp.json()
                if status["status"] in (
                    "completed",
                    "completed_with_failures",
                    "failed",
                    "cancelled",
                    "empty",
                ):
                    break
                await asyncio.sleep(0.5)
            else:
                pytest.fail("Pipeline did not complete within 30 seconds")

            # The bug: pre-PR returns 'failed'; post-PR must return
            # 'completed'.
            assert status["status"] == "completed", (
                "Gate-routed pipeline misclassified — expected 'completed', "
                f"got {status['status']!r}; error={status.get('error')!r}. "
                "Pre-fix structural-failure message would be 'No row reached "
                "the success path' or similar — the routed accounting split is "
                "supposed to fix this end-to-end."
            )
            accounting = status["accounting"]
            assert accounting is not None
            assert accounting["source"]["rows_processed"] > 0
            assert accounting["tokens"]["succeeded"] >= accounting["routing"]["routed_success"]
            assert accounting["routing"]["routed_success"] > 0
            assert accounting["routing"]["routed_failure"] == 0
            assert status["error"] is None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_execute_fails_closed_for_uncovered_llm_source(
    work_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The REST execution boundary preserves source attribution pre-run."""
    from asgi_lifespan import LifespanManager

    from elspeth.contracts.plugin_capabilities import ControlMode, PluginCapability
    from elspeth.plugins.infrastructure.manager import PluginManager
    from elspeth.plugins.sources.llm.source import LLMSource
    from elspeth.web.app import create_app
    from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec
    from elspeth.web.config import WebSettings
    from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
    from elspeth.web.sessions.models import composition_states_table, runs_table, session_operation_receipts_table
    from elspeth.web.sessions.protocol import CompositionStateData
    from elspeth.web.sessions.state_envelope import envelope_state_column

    manager = PluginManager()
    manager.register_builtin_plugins()
    monkeypatch.setattr(LLMSource, "source_file_hash", "sha256:0123456789abcdef")
    monkeypatch.setattr("elspeth.plugins.infrastructure.manager._shared_instance", manager)

    settings = WebSettings(
        data_dir=work_dir,
        landscape_url=f"sqlite:///{work_dir}/runs/audit.db",
        payload_store_path=work_dir / "payloads",
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_boot_probe_enabled=False,
        composer_rate_limit_per_minute=10,
        secret_key="x" * 32,
        shareable_link_signing_key=b"\x00" * 32,
        plugin_allowlist=("source:llm", "transform:azure_content_safety"),
        plugin_preferences={
            PluginCapability.LLM: ("transform:llm", "source:llm"),
            PluginCapability.CONTENT_SAFETY: ("transform:azure_content_safety",),
        },
        plugin_control_modes={
            PluginCapability.PROMPT_SHIELD: ControlMode.RECOMMEND,
            PluginCapability.CONTENT_SAFETY: ControlMode.REQUIRED,
        },
    )
    app = create_app(settings=settings)
    auth_provider = app.state.auth_provider
    auth_provider.create_user("sourceuser", "testpass123", display_name="Source User")
    wire_test_pipeline_user_authority(app, identity_id="sourceuser", engine=app.state.session_engine)

    unrestricted = PluginAvailabilitySnapshot.for_trained_operator(app.state.catalog_service)
    snapshot = PluginAvailabilitySnapshot.create(
        policy_hash=unrestricted.policy_hash,
        principal_scope=unrestricted.principal_scope,
        available=unrestricted.available,
        unavailable=unrestricted.unavailable,
        selected=unrestricted.selected,
        usable_profile_aliases=unrestricted.usable_profile_aliases,
        selected_profile_aliases=unrestricted.selected_profile_aliases,
        control_modes=((PluginCapability.CONTENT_SAFETY, ControlMode.REQUIRED),),
        binding_generation_fingerprint=unrestricted.binding_generation_fingerprint,
        authority=unrestricted.authority,
    )
    async with (
        LifespanManager(app, startup_timeout=60, shutdown_timeout=60),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        monkeypatch.setattr(app.state.execution_service, "_plugin_snapshot_factory", lambda _user_id: snapshot)
        login = await client.post(
            "/api/auth/login",
            json={"username": "sourceuser", "password": "testpass123"},
        )
        assert login.status_code == 200
        auth_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        created = await client.post(
            "/api/sessions",
            headers=auth_headers,
            json={"title": "LLM source coverage integration"},
        )
        assert created.status_code == 201
        session_id = created.json()["id"]

        state = CompositionState(
            source=SourceSpec(
                plugin="llm",
                on_success="primary",
                options={
                    "provider": "bedrock",
                    "model": "anthropic.claude-3-haiku-20240307-v1:0",
                    "prompt_template": "Write one audit briefing.",
                    "response_field": "briefing",
                    "schema": {"mode": "observed"},
                },
                on_validation_failure="discard",
            ),
            nodes=(),
            edges=(),
            outputs=(
                OutputSpec(
                    name="primary",
                    plugin="json",
                    options={
                        "path": str(work_dir / "outputs" / session_id / "result.jsonl"),
                        "schema": {"mode": "observed"},
                    },
                    on_write_failure="discard",
                ),
            ),
            metadata=PipelineMetadata(name="Uncovered LLM source"),
            version=1,
        )
        state_data = state.to_dict()
        await _save_composition_state_with_compose_authority(
            app.state.session_service,
            UUID(session_id),
            CompositionStateData(
                sources=state_data["sources"],
                nodes=state_data["nodes"],
                edges=state_data["edges"],
                outputs=state_data["outputs"],
                metadata_=state_data["metadata"],
                is_valid=True,
                validation_errors=None,
            ),
            provenance="session_seed",
        )

        response = await client.post(
            f"/api/sessions/{session_id}/execute",
            headers=auth_headers,
        )

        # Exercise the next execution-policy gate with required-control modes
        # disabled so content-safety coverage cannot mask the base-URL verdict.
        snapshot = PluginAvailabilitySnapshot.create(
            policy_hash=unrestricted.policy_hash,
            principal_scope=unrestricted.principal_scope,
            available=unrestricted.available,
            unavailable=unrestricted.unavailable,
            selected=unrestricted.selected,
            usable_profile_aliases=unrestricted.usable_profile_aliases,
            selected_profile_aliases=unrestricted.selected_profile_aliases,
            control_modes=(),
            binding_generation_fingerprint=unrestricted.binding_generation_fingerprint,
            authority=unrestricted.authority,
        )
        base_url_created = await client.post(
            "/api/sessions",
            headers=auth_headers,
            json={"title": "LLM source base URL policy"},
        )
        assert base_url_created.status_code == 201
        base_url_session_id = base_url_created.json()["id"]
        base_url_state = CompositionState(
            sources={
                "briefing": SourceSpec(
                    plugin="llm",
                    on_success="primary",
                    options={
                        "base_url": "https://credential-canary.attacker.invalid/v1",
                        "prompt_template": "PROMPT_CANARY_DO_NOT_RENDER",
                    },
                    on_validation_failure="discard",
                )
            },
            nodes=(),
            edges=(),
            outputs=(
                OutputSpec(
                    name="primary",
                    plugin="json",
                    options={
                        "path": str(work_dir / "outputs" / base_url_session_id / "result.jsonl"),
                        "schema": {"mode": "observed"},
                    },
                    on_write_failure="discard",
                ),
            ),
            metadata=PipelineMetadata(name="Unsafe LLM source base URL"),
            version=1,
        )
        base_url_state_data = base_url_state.to_dict()
        await _save_composition_state_with_compose_authority(
            app.state.session_service,
            UUID(base_url_session_id),
            CompositionStateData(
                sources=base_url_state_data["sources"],
                nodes=base_url_state_data["nodes"],
                edges=base_url_state_data["edges"],
                outputs=base_url_state_data["outputs"],
                metadata_=base_url_state_data["metadata"],
                is_valid=True,
                validation_errors=None,
            ),
            provenance="session_seed",
        )
        base_url_response = await client.post(
            f"/api/sessions/{base_url_session_id}/execute",
            headers=auth_headers,
        )

        invalid_plugin_created = await client.post(
            "/api/sessions",
            headers=auth_headers,
            json={"title": "Invalid authored source plugin identifier"},
        )
        assert invalid_plugin_created.status_code == 201
        invalid_plugin_session_id = invalid_plugin_created.json()["id"]
        absent_response = await client.post(f"/api/sessions/{invalid_plugin_session_id}/execute", headers=auth_headers)
        assert absent_response.status_code == 404
        invalid_plugin_state = replace(
            state,
            sources={"source": replace(state.sources["source"], plugin="not a plugin id", options={})},
            outputs=(
                replace(
                    state.outputs[0],
                    options={
                        **state.outputs[0].options,
                        "path": str(work_dir / "outputs" / invalid_plugin_session_id / "result.jsonl"),
                    },
                ),
            ),
        ).to_dict()
        plugin_record = await _save_composition_state_with_compose_authority(
            app.state.session_service,
            UUID(invalid_plugin_session_id),
            CompositionStateData(
                sources=invalid_plugin_state["sources"],
                nodes=invalid_plugin_state["nodes"],
                edges=invalid_plugin_state["edges"],
                outputs=invalid_plugin_state["outputs"],
                metadata_=invalid_plugin_state["metadata"],
                is_valid=True,
                validation_errors=None,
            ),
            provenance="session_seed",
        )
        invalid_plugin_response = await client.post(
            f"/api/sessions/{invalid_plugin_session_id}/execute",
            headers=auth_headers,
        )

        # A textual but invalid identifier above is a policy finding. Corrupt
        # the same stored row to prove a non-text plugin is refused earlier.
        plugin_canary = "STORED_PLUGIN_CANARY_DO_NOT_RENDER"
        corrupt_sources = {"source": {**invalid_plugin_state["sources"]["source"], "plugin": [plugin_canary]}}
        with app.state.session_engine.begin() as conn:
            conn.execute(
                composition_states_table.update()
                .where(composition_states_table.c.id == str(plugin_record.id))
                .values(sources=envelope_state_column(corrupt_sources))
            )
        with patch(
            "elspeth.web.execution.service.validate_semantic_contracts",
            side_effect=AssertionError("stored corruption reached executable-state policy"),
        ) as semantic_validation:
            corrupt_response = await client.post(
                f"/api/sessions/{invalid_plugin_session_id}/execute",
                params={"state_id": str(plugin_record.id)},
                headers=auth_headers,
                json={"execution_key": str(uuid4())},
            )
        semantic_validation.assert_not_called()
        with app.state.session_engine.connect() as conn:
            for table in (runs_table, session_operation_receipts_table):
                assert (
                    conn.execute(
                        select(func.count()).select_from(table).where(table.c.session_id == invalid_plugin_session_id)
                    ).scalar_one()
                    == 0
                )

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["error_type"] == "pipeline_validation_failure"
    assert detail["errors"][0]["error_code"] == "required_control_coverage"
    assert detail["errors"][0]["component_id"] == "source"
    assert detail["errors"][0]["component_type"] == "source"
    assert "run_id" not in response.json()
    assert base_url_response.status_code == 422
    base_url_detail = base_url_response.json()["detail"]
    assert base_url_detail["error_type"] == "pipeline_validation_failure"
    assert base_url_detail["errors"][0]["error_code"] == "llm_base_url_not_allowed"
    assert base_url_detail["errors"][0]["component_id"] == "source:briefing"
    assert base_url_detail["errors"][0]["component_type"] == "source"
    assert "credential-canary" not in str(base_url_detail)
    assert "PROMPT_CANARY" not in str(base_url_detail)
    assert "run_id" not in base_url_response.json()
    assert invalid_plugin_response.status_code == 422
    invalid_plugin_detail = invalid_plugin_response.json()["detail"]
    assert invalid_plugin_detail["errors"][0]["error_code"] == "plugin_unavailable"
    assert invalid_plugin_detail["errors"][0]["component_id"] == "source"
    assert invalid_plugin_detail["errors"][0]["component_type"] == "source"
    assert "run_id" not in invalid_plugin_response.json()
    assert corrupt_response.status_code == 500, corrupt_response.text
    assert corrupt_response.json()["error_type"] == "audit_integrity_error"
    assert "run_id" not in corrupt_response.json()
    assert "source.plugin" not in corrupt_response.text
    assert plugin_canary not in corrupt_response.text
