"""Validate a pipeline over an uploaded file, execute it, and follow its run to the end.

Through the real routes, blob store, authoritative preflight, engine and
sources, so that a test can compare what a check of the source says with what
the run then does.
"""

from __future__ import annotations

import asyncio
import csv
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from elspeth.contracts.blobs import BlobRecord
from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.app import create_app
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.config import WebSettings
from elspeth.web.sessions.protocol import CompositionStateData
from tests.fixtures.identities import wire_test_pipeline_user_authority
from tests.helpers.session_fences import acquire_compose_context, acquire_operation_context

_RUN_ENDED = ("completed", "completed_with_failures", "failed", "cancelled", "empty")
_RUN_BOUND_SECONDS = 60.0


@dataclass
class SourceRunOutcome:
    validation: dict[str, Any]
    execute_status: int
    run: dict[str, Any] | None = None
    #: Rows of each output file, by output name; an output that was never written is absent.
    outputs: dict[str, list[dict[str, str]]] = field(default_factory=dict)

    @property
    def blocking_codes(self) -> list[str]:
        return [error["error_code"] for error in self.validation["errors"]]

    def values(self, output: str, column: str) -> list[str]:
        """One column of an output, in file order; empty for an output that was never written."""
        return [row[column] for row in self.outputs.get(output, [])]


def _settings(tmp_path: Path) -> WebSettings:
    (tmp_path / "runs").mkdir()
    (tmp_path / "payloads").mkdir(mode=0o700)
    return WebSettings(
        data_dir=tmp_path,
        landscape_url=f"sqlite:///{tmp_path}/runs/audit.db",
        payload_store_path=tmp_path / "payloads",
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_boot_probe_enabled=False,
        composer_rate_limit_per_minute=10,
        secret_key="x" * 32,
        shareable_link_signing_key=b"\x00" * 32,
        plugin_allowlist=(
            "transform:batch_stats",
            "transform:passthrough",
            "transform:truncate",
            "transform:type_coerce",
            "transform:value_transform",
        ),
    )


def _output(name: str, path: Path, schema: Mapping[str, Any]) -> OutputSpec:
    return OutputSpec(
        name=name,
        plugin="csv",
        options={"path": str(path), "schema": dict(schema)},
        on_write_failure="discard",
    )


async def validate_and_run(
    tmp_path: Path,
    content: bytes,
    *,
    plugin: str = "csv",
    filename: str = "orders.csv",
    mime_type: str = "text/csv",
    options: dict[str, Any] | None = None,
    second_csv: tuple[bytes, dict[str, Any]] | None = None,
    second_on_success: str = "rows",
    nodes: tuple[NodeSpec, ...] = (),
    output_names: tuple[str, ...] = ("rows",),
    output_schema: Mapping[str, Any] | None = None,
    output_schemas: Mapping[str, Mapping[str, Any]] | None = None,
    on_validation_failure: str = "discard",
    upload: bool = False,
) -> SourceRunOutcome:
    """Bind ``content`` to a source that feeds the connection ``rows``, and follow the pipeline to the end of its run.

    ``output_schemas`` names the outputs whose schema differs from ``output_schema``.
    With ``upload`` the file goes through the upload route, which must store it as ``mime_type``.
    """
    app = create_app(settings=_settings(tmp_path))
    app.state.auth_provider.create_user("check-user", "check-pass-123", display_name="Check User")
    wire_test_pipeline_user_authority(app, identity_id="check-user", engine=app.state.session_engine)
    async with (
        LifespanManager(app, startup_timeout=60, shutdown_timeout=60),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        login = await client.post("/api/auth/login", json={"username": "check-user", "password": "check-pass-123"})
        assert login.status_code == 200, login.text
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        created = await client.post("/api/sessions", headers=headers, json={"title": "Source check against its run"})
        assert created.status_code == 201, created.text
        session_id = UUID(created.json()["id"])
        blob_service = app.state.blob_service

        async def store(name: str, data: bytes, media_type: str) -> BlobRecord:
            async with acquire_operation_context(app.state.session_service, session_id, SessionOperationKind.CREATE) as create_context:
                stored: BlobRecord = await blob_service.create_blob(
                    session_id,
                    name,
                    data,
                    media_type,
                    created_by="user",
                    session_operation_context=create_context,
                    origin=UserRequest(),
                )
            return stored

        def bound(blob: BlobRecord, config: dict[str, Any], on_success: str = "rows") -> SourceSpec:
            return SourceSpec(
                plugin=plugin,
                on_success=on_success,
                options={"path": blob.storage_path, "blob_ref": str(blob.id), "schema": {"mode": "observed"}, **config},
                on_validation_failure=on_validation_failure,
            )

        if upload:
            uploaded = await client.post(
                f"/api/sessions/{session_id}/blobs", headers=headers, files={"file": (filename, content, "application/json")}
            )
            assert uploaded.status_code == 201, uploaded.text
            async with acquire_operation_context(app.state.session_service, session_id, SessionOperationKind.BLOB_READ) as read_context:
                blob = await blob_service.get_blob(UUID(uploaded.json()["id"]), session_operation_context=read_context)
            assert blob.mime_type == mime_type
        else:
            blob = await store(filename, content, mime_type)
        sources = {"source": bound(blob, options or {})}
        if second_csv is not None:
            sources["second"] = bound(await store("second.csv", second_csv[0], "text/csv"), second_csv[1], second_on_success)
        output_dir = tmp_path / "outputs" / str(session_id)
        state = CompositionState(
            sources=sources,
            nodes=nodes,
            edges=(),
            outputs=tuple(
                _output(name, output_dir / f"{name}.csv", (output_schemas or {}).get(name, output_schema or {"mode": "observed"}))
                for name in output_names
            ),
            metadata=PipelineMetadata(name="Source check against its run"),
            version=1,
        )
        saved = state.to_dict()
        async with acquire_compose_context(app.state.session_service, session_id) as compose_context:
            await app.state.session_service.save_composition_state(
                session_id,
                CompositionStateData(
                    sources=saved["sources"],
                    nodes=saved["nodes"],
                    edges=saved["edges"],
                    outputs=saved["outputs"],
                    metadata_=saved["metadata"],
                    is_valid=True,
                    validation_errors=None,
                ),
                provenance="session_seed",
                session_operation_context=compose_context,
            )
        validation = await client.post(f"/api/sessions/{session_id}/validate", headers=headers)
        assert validation.status_code == 200, validation.text
        execution = await client.post(f"/api/sessions/{session_id}/execute", headers=headers)
        outcome = SourceRunOutcome(validation=validation.json(), execute_status=execution.status_code)
        if execution.status_code != 202:
            assert await app.state.session_service.list_runs_for_session(session_id) == []
            return outcome
        run_id = execution.json()["run_id"]
        deadline = time.monotonic() + _RUN_BOUND_SECONDS
        while time.monotonic() < deadline:
            polled = await client.get(f"/api/runs/{run_id}", headers=headers)
            assert polled.status_code == 200, polled.text
            outcome.run = polled.json()
            if outcome.run["status"] in _RUN_ENDED:
                break
            await asyncio.sleep(0.1)
        else:
            pytest.fail(f"the run did not end within {_RUN_BOUND_SECONDS:.0f} s: {outcome.run}")
        for name in output_names:
            written = output_dir / f"{name}.csv"
            if written.exists():
                with written.open(newline="", encoding="utf-8") as handle:
                    outcome.outputs[name] = list(csv.DictReader(handle))
        return outcome
