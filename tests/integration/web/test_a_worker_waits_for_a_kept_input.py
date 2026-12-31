"""The store of the kept inputs leaves between recovery's hand-over and the worker's own read of a ``blob_rows`` file."""

from __future__ import annotations

import asyncio
import errno
import os
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fastapi import FastAPI
from structlog.testing import capture_logs

from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.coordination.contracts import SessionOperationKind
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution.recovery import HANDOVERS_AT_ONE_EPOCH_LIMIT
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.sessions.protocol import CompositionStateData, RunRecord
from tests.fixtures.identities import grant_test_pipeline_user
from tests.helpers import recovered_run_app
from tests.helpers.recovered_run_app import ended, lose_workers, pass_often, recovery_app

_ALLOWED = {"plugin_allowlist": ("source:blob_rows", "transform:truncate")}


async def _admit_a_blob_rows_run(app: FastAPI, data_dir: Path, *, option_from_a_file: bool) -> RunRecord:
    """Admit one run over the execute route whose only source is an uploaded file; a node's option may come from it as well."""
    provider = app.state.auth_provider
    provider.create_user(recovered_run_app._USER, recovered_run_app._PASSWORD, "Recovery User")
    token = await recovered_run_app._token(app)
    principal = await provider.authenticate(token)
    with app.state.session_engine.begin() as conn:
        grant_test_pipeline_user(conn, identity_id=principal.user_id)
    sessions = app.state.session_service
    session = await sessions.create_session(principal.user_id, "blob run", "local")
    output = data_dir / "outputs" / str(session.id) / "output.csv"
    output.parent.mkdir(parents=True)
    async with recovered_run_app._client(app, token) as client:
        uploaded = await client.post(f"/api/sessions/{session.id}/blobs", files={"file": ("a.txt", b"kept bytes", "text/plain")})
        assert uploaded.status_code == 201, uploaded.text
        blob, schema = uploaded.json(), {"mode": "observed"}
        blobs = [
            {
                "blob_id": blob["id"],
                "payload_ref": blob["content_hash"],
                "size_bytes": blob["size_bytes"],
                "filename": blob["filename"],
                "mime_type": blob["mime_type"],
            }
        ]
        node = NodeSpec(
            id="shorten",
            node_type="transform",
            plugin="truncate",
            input="rows",
            on_success="primary",
            on_error="discard",
            options={"schema": schema, "suffix": {"blob_ref": blob["id"], "mode": "inline_content", "sha256": blob["content_hash"]}},
            condition=None,
            routes=None,
            fork_to=None,
            branches=None,
            policy=None,
            merge=None,
        )
        state = CompositionState(
            source=SourceSpec(
                plugin="blob_rows",
                on_success="rows" if option_from_a_file else "primary",
                on_validation_failure="discard",
                options={"schema": schema, "blobs": blobs},
            ),
            nodes=(node,) if option_from_a_file else (),
            edges=(),
            outputs=(
                OutputSpec(name="primary", plugin="csv", options={"path": str(output), "schema": schema}, on_write_failure="discard"),
            ),
            metadata=PipelineMetadata(name="blob rows", description="one uploaded file"),
            version=1,
        ).to_dict()
        lease = await SessionOperationLease.acquire(
            sessions.session_operation_authority,
            session_id=session.id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=sessions.session_operation_owner_instance_id,
            lease_seconds=sessions.session_operation_lease_seconds,
        )
        try:
            await sessions.save_composition_state(
                session.id,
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
                session_operation_context=lease.context,
            )
        finally:
            await lease.close()
        admitted = await client.post(f"/api/sessions/{session.id}/execute")
        assert admitted.status_code == 202, admitted.text
        run: RunRecord = await sessions.get_run(UUID(admitted.json()["run_id"]))
        return run


@pytest.mark.asyncio
@pytest.mark.parametrize("option_from_a_file", [False, True], ids=["read as a source", "read for an option"])
@pytest.mark.parametrize("away_is", ["no answer", "its folder absent"])
async def test_a_run_whose_worker_cannot_read_the_kept_input_waits_for_the_store_and_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, away_is: str, option_from_a_file: bool
) -> None:
    """The store is there for the pass, which hands the run over, and away for the worker: more often than a failure may repeat."""
    workers_are_back = lose_workers(monkeypatch)
    first = recovery_app(tmp_path, **_ALLOWED)
    async with first.router.lifespan_context(first):
        run = await _admit_a_blob_rows_run(first, tmp_path, option_from_a_file=option_from_a_file)
    kept, elsewhere = tmp_path / "retained-run-inputs", tmp_path / "elsewhere"
    store_is_back = asyncio.Event()
    in_the_worker, attempts = False, 0
    real_read, real_worker = Path.read_bytes, ExecutionServiceImpl._run_pipeline

    def read_bytes(path: Path) -> bytes:
        if in_the_worker and path.parent == kept and away_is == "no answer":
            raise OSError(errno.ESTALE, os.strerror(errno.ESTALE), str(path))
        return real_read(path)

    def worker(self: ExecutionServiceImpl, *args: Any, **kwargs: Any) -> Any:
        nonlocal in_the_worker, attempts
        if store_is_back.is_set():
            return real_worker(self, *args, **kwargs)
        in_the_worker = True
        if away_is == "its folder absent":
            kept.rename(elsewhere)
        try:
            return real_worker(self, *args, **kwargs)
        finally:
            in_the_worker, attempts = False, attempts + 1
            if away_is == "its folder absent":
                elsewhere.rename(kept)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    monkeypatch.setattr(ExecutionServiceImpl, "_run_pipeline", worker)
    workers_are_back()
    pass_often(monkeypatch)
    second = recovery_app(tmp_path, **_ALLOWED)
    with capture_logs() as logs:
        async with second.router.lifespan_context(second):
            async with asyncio.timeout(120):
                while attempts <= HANDOVERS_AT_ONE_EPOCH_LIMIT + 1:
                    waiting = await second.state.session_service.get_run(run.id)
                    assert waiting.status in {"pending", "running"}, (waiting.status, waiting.error)
                    await asyncio.sleep(0.02)
            assert waiting.error is None
            store_is_back.set()
            final = await ended(second, run)
    assert (final.status, final.error) == ("completed", None)
    told = [entry["event"] for entry in logs if entry["event"] in {"run_worker_ended_early", "run_pipeline_failed"}]
    assert told == ["run_worker_ended_early"]  # Once, however often the store was away, and never as the run's failure.
