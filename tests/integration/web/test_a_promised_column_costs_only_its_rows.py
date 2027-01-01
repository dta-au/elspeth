"""A user promises a column on the approval card; a row without it is rejected, and the run goes on.

Real app, routes and run: the upload, the accepted card, the execute route,
and the two answers from which the run page takes the count and the reason of
the discarded rows.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event
from types import MappingProxyType
from typing import Any
from uuid import UUID

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from pydantic import Field
from sqlalchemy import MetaData, String, select

from elspeth.contracts import Determinism
from elspeth.contracts.audit_evidence import AuditEvidenceBase
from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.core.landscape import LandscapeDB
from elspeth.plugins.infrastructure.discovery import create_dynamic_hookimpl
from elspeth.plugins.infrastructure.manager import PluginManager
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.infrastructure.secret_declarations import SECRET_CONFIG_FIELD_MARKER, declared_plugin_secret_config_paths
from elspeth.plugins.transforms.passthrough import PassThrough, PassThroughConfig
from elspeth.telemetry import TelemetryManager
from elspeth.web.app import create_app
from elspeth.web.composer.source_demand import SOURCE_DATA_CONTRACT_USER_TERM, build_source_data_contract_draft
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.coordination.contracts import SessionOperationKind
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.secrets.wiring_policy import SecretWiringRuleSettings
from elspeth.web.sessions.models import blobs_table, runs_table
from elspeth.web.sessions.protocol import CompositionStateData
from tests.fixtures.identities import wire_test_pipeline_user_authority
from tests.fixtures.telemetry import MockTelemetryConfig, TelemetryTestExporter
from tests.integration.pipeline.test_csv_error_reason_redaction import _stored_texts
from tests.integration.web.conftest import _save_composition_state_with_compose_authority
from tests.integration.web.test_execute_refuses_file_reference_paths import _settings

_ROWS = [{"id": 1, "colour": "red"}, {"id": 2}, {"id": 3, "colour": "blue"}]
_API_KEY_REF = "DECLARED_API_KEY"
_RESOLVED_API_KEY = "invented web-resolved option material"
_ORDINARY_COVERAGE_VALUE = "textCharacters"
_ORDINARY_ERROR_TOKEN = "ordinary-transform-token"
_ORDINARY_ROW_TOKEN = "ordinary-row-token"


class _SecretMarkedCrashConfig(PassThroughConfig):
    api_key: str = Field(repr=False, json_schema_extra={SECRET_CONFIG_FIELD_MARKER: True})


class _SecretMarkedCrashError(AuditEvidenceBase, RuntimeError):
    def __init__(self) -> None:
        super().__init__(
            f"{_SecretMarkedCrash.name} stopped with coverage_key={_ORDINARY_COVERAGE_VALUE!r} and token={_ORDINARY_ERROR_TOKEN!r}"
        )

    def to_audit_dict(self) -> dict[str, str]:
        return {
            "coverage_key": _ORDINARY_COVERAGE_VALUE,
            "token": _ORDINARY_ERROR_TOKEN,
        }


class _SecretMarkedCrash(PassThrough):
    name = "secret_marked_crash"
    determinism = Determinism.DETERMINISTIC
    config_model = _SecretMarkedCrashConfig
    discovery_secret_requirements = MappingProxyType({"api_key": (_API_KEY_REF,)})
    entered = Event()
    release = Event()

    def __init__(self, config: dict[str, Any]) -> None:
        parsed = _SecretMarkedCrashConfig.from_dict(config, plugin_name=self.name)
        declared = declared_plugin_secret_config_paths(type(self))
        assert declared == frozenset({("api_key",)})
        super().__init__({key: value for key, value in config.items() if (key,) not in declared})
        self._api_key = parsed.api_key

    def process(self, row: PipelineRow, ctx: TransformContext) -> TransformResult:
        del row, ctx
        assert hmac.compare_digest(self._api_key, _RESOLVED_API_KEY)
        type(self).entered.set()
        assert type(self).release.wait(60)
        raise _SecretMarkedCrashError


def _session_texts(engine: Any) -> list[str]:
    metadata = MetaData()
    metadata.reflect(bind=engine)
    with engine.connect() as connection:
        return [
            str(value)
            for table in metadata.tables.values()
            for row in connection.execute(select(table))
            for column, value in zip(table.columns, row, strict=True)
            if isinstance(column.type, String) and value is not None
        ]


class _Session:
    """One signed-in user with one session."""

    def __init__(self, app: Any, client: AsyncClient, headers: dict[str, str], session_id: str) -> None:
        self.app, self.client, self.headers, self.session_id = app, client, headers, session_id

    async def request(self, method: str, path: str, **arguments: Any) -> tuple[int, Any]:
        response = await self.client.request(method, path, headers=self.headers, **arguments)
        return response.status_code, response.json()

    async def upload(self, name: str, content: bytes, media_type: str) -> dict[str, str]:
        status, blob = await self.request("POST", f"/api/sessions/{self.session_id}/blobs", files={"file": (name, content, media_type)})
        assert status == 201, blob
        with self.app.state.session_engine.connect() as connection:
            path = connection.execute(select(blobs_table.c.storage_path).where(blobs_table.c.id == blob["id"])).scalar_one()
        return {"path": str(path), "blob_ref": blob["id"]}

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
        source = await session.upload("rows.jsonl", content, "application/x-ndjson")
        await session.accept_the_card("json", {**source, "format": "jsonl"})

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
        source = await session.upload("lines.txt", b"one\ntwo\n", "text/plain")
        await session.accept_the_card("text", {**source, "column": "line"})

        status, validation = await session.request("POST", f"/api/sessions/{session.session_id}/validate")
        assert status == 200, validation
        started, refusal = await session.request("POST", f"/api/sessions/{session.session_id}/execute")

        assert started == 422, refusal
        for answer in (validation["errors"], refusal["detail"]["errors"]):
            [error] = answer
            assert "text source can never provide the guaranteed field(s) 'colour'; every row has only 'line'" in error["message"]


@pytest.mark.asyncio
async def test_a_failed_web_run_keeps_a_declared_option_value_out_of_every_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = PluginManager()
    manager.register_builtin_plugins()
    manager.register(create_dynamic_hookimpl([_SecretMarkedCrash], "elspeth_get_transforms"))
    monkeypatch.setattr("elspeth.plugins.infrastructure.manager._shared_instance", manager)
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "invented web fingerprint key")
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    # DECLARED_API_KEY in the process environment is the named source excluded from the stored-record and file scans below.
    monkeypatch.setenv(_API_KEY_REF, _RESOLVED_API_KEY)

    telemetry = TelemetryTestExporter()

    def telemetry_manager(*_args: Any, **_kwargs: Any) -> TelemetryManager:
        return TelemetryManager(MockTelemetryConfig(), exporters=[telemetry])

    monkeypatch.setattr("elspeth.telemetry.create_telemetry_manager", telemetry_manager)
    rule = SecretWiringRuleSettings(
        secret=_API_KEY_REF,
        component_type="transform",
        plugin=_SecretMarkedCrash.name,
        option_key="api_key",
    )
    _SecretMarkedCrash.entered.clear()
    _SecretMarkedCrash.release.clear()
    async with _session(
        tmp_path,
        plugin_allowlist=(f"transform:{_SecretMarkedCrash.name}",),
        server_secret_allowlist=(_API_KEY_REF,),
        secret_wiring_allowlist=(rule,),
    ) as session:
        row = json.dumps({"id": "whole-run", "token": _ORDINARY_ROW_TOKEN}).encode() + b"\n"
        source = await session.upload("row.jsonl", row, "application/x-ndjson")
        observed = {"mode": "observed"}
        state = CompositionState(
            source=SourceSpec(
                plugin="json",
                on_success="rows",
                options={**source, "format": "jsonl", "schema": observed},
                on_validation_failure="discard",
            ),
            nodes=(
                NodeSpec(
                    id="declared_option_step",
                    node_type="transform",
                    plugin=_SecretMarkedCrash.name,
                    input="rows",
                    on_success="primary",
                    on_error="discard",
                    options={
                        "schema": observed,
                        "api_key": {"secret_ref": _API_KEY_REF},
                    },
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
                    options={"path": f"outputs/{session.session_id}/out.jsonl", "format": "jsonl", "schema": observed},
                    on_write_failure="discard",
                ),
            ),
            metadata=PipelineMetadata(name="Declared option failure", description="One source, one step, one output."),
            version=1,
        ).to_dict()
        await _save_composition_state_with_compose_authority(
            session.app.state.session_service,
            UUID(session.session_id),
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

        status, approval = await session.request("POST", f"/api/sessions/{session.session_id}/execute")
        assert status == 428, approval
        status, started = await session.request(
            "POST",
            f"/api/sessions/{session.session_id}/execute",
            json={"secret_ack_token": approval["detail"]["secret_guard"]["ack_token"]},
        )
        assert status == 202, started
        run_id = started["run_id"]
        assert await asyncio.to_thread(_SecretMarkedCrash.entered.wait, 60)
        page = session.app.state.broadcaster.subscribe(run_id)
        _SecretMarkedCrash.release.set()
        try:
            async with asyncio.timeout(60):
                while (page_event := await page.get()).event_type != "failed":
                    pass
        finally:
            session.app.state.broadcaster.unsubscribe(run_id, page)
            _SecretMarkedCrash.release.set()

        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            status, shown = await session.request("GET", f"/api/runs/{run_id}")
            assert status == 200, shown
            if shown["status"] not in ("pending", "running"):
                break
            await asyncio.sleep(0.2)
        else:
            raise AssertionError(f"the run did not end: {shown}")

        assert shown["status"] == "failed", shown
        with session.app.state.session_engine.connect() as connection:
            runs_error = connection.execute(select(runs_table.c.error).where(runs_table.c.id == run_id)).scalar_one()
        assert runs_error is not None
        for ordinary_value in (_SecretMarkedCrash.name, _ORDINARY_COVERAGE_VALUE, _ORDINARY_ERROR_TOKEN):
            assert ordinary_value in runs_error
        assert shown["error"] == runs_error
        page_text = json.dumps(page_event.model_dump(mode="json"), sort_keys=True)

        assert shown["landscape_run_id"] is not None
        with LandscapeDB.from_url(session.app.state.settings.get_landscape_url(), create_tables=False) as db:
            audit_text = "\n".join(_stored_texts(db))
        telemetry_text = json.dumps([event.to_dict() for event in telemetry.events], sort_keys=True, default=str)
        sessions_text = "\n".join(_session_texts(session.app.state.session_engine))
        files = [candidate for candidate in tmp_path.rglob("*") if candidate.is_file()]
        file_contents = [candidate.read_bytes() for candidate in files]

        for ordinary_value in (_ORDINARY_COVERAGE_VALUE, _ORDINARY_ERROR_TOKEN):
            assert ordinary_value in audit_text
        assert telemetry.events
        assert _SecretMarkedCrash.name in sessions_text
        assert any(_ORDINARY_ROW_TOKEN.encode() in content for content in file_contents)
        assert _RESOLVED_API_KEY not in runs_error
        assert _RESOLVED_API_KEY not in json.dumps(shown, sort_keys=True)
        assert _RESOLVED_API_KEY not in page_text
        assert _RESOLVED_API_KEY not in audit_text
        assert _RESOLVED_API_KEY not in telemetry_text
        assert _RESOLVED_API_KEY not in sessions_text
        assert not [candidate for candidate, content in zip(files, file_contents, strict=True) if _RESOLVED_API_KEY.encode() in content]
