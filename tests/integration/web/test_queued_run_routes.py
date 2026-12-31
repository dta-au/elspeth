"""Run-list and status routes expose a queued run until its worker starts."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx import ReadError, Response

from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.coordination import repository
from elspeth.web.sessions.protocol import DAMAGED_SESSION_DETAIL, CompositionStateData
from tests.helpers.web_sources import upload_source
from tests.integration.web.conftest import _save_composition_state_with_compose_authority
from tests.integration.web.test_execute_terminal_write_held import TEST_CSV, _bounded, _run_with_a_held_write
from tests.unit.web.coordination.test_ended_run_leases import damage_the_record


async def _route_statuses(run: Any, session_id: str, run_id: str) -> tuple[str, str]:
    listed = await run.client.get(f"/api/sessions/{session_id}/runs", headers=run.headers)
    assert listed.status_code == 200, listed.text
    rows = [row for row in listed.json() if row["id"] == run_id]
    assert len(rows) == 1
    status = await run.client.get(f"/api/runs/{run_id}", headers=run.headers)
    assert status.status_code == 200, status.text
    return rows[0]["status"], status.json()["status"]


@pytest.mark.integration
@_bounded
async def test_queued_run_routes_advance_only_after_the_single_worker_starts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture_path = Path(__file__).resolve().parents[3] / "src/elspeth/web/frontend/src/test/fixtures/keyed-execution.json"
    keyed = json.loads(fixture_path.read_text())
    async with _run_with_a_held_write(tmp_path, monkeypatch) as first:
        with monkeypatch.context() as identifiers:
            identifiers.setattr(repository, "_new_session_id", lambda: UUID(keyed["session_id"]))
            created = await first.client.post("/api/sessions", headers=first.headers, json={"title": "next run"})
        assert created.status_code == 201, created.text
        session_id = created.json()["id"]
        source = await upload_source(first.app.state.session_engine, tmp_path, session_id, TEST_CSV.read_bytes())
        state = CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="primary",
                options={
                    "path": source.storage_path,
                    "blob_ref": str(source.id),
                    "schema": {"mode": "fixed", "fields": ["id: int", "name: str", "value: int"]},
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
                        "path": str(tmp_path / "outputs" / session_id / "result.csv"),
                        "schema": {"mode": "fixed", "fields": ["id: int", "name: str", "value: int"]},
                    },
                    on_write_failure="discard",
                ),
            ),
            metadata=PipelineMetadata(name="Next run", description="CSV passthrough"),
            version=1,
        ).to_dict()
        revision = await _save_composition_state_with_compose_authority(
            first.app.state.session_service,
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
        endpoint = f"/api/sessions/{session_id}/execute"
        body = {"execution_key": keyed["execution_key"]}
        unpinned = await first.client.post(endpoint, headers=first.headers, json=body)
        assert unpinned.status_code == 422
        assert unpinned.json()["detail"]["error_type"] == "execution_key_requires_state_id"

        async def submit(state_id: UUID = revision.id) -> Response:
            return await first.client.post(endpoint, params={"state_id": str(state_id)}, headers=first.headers, json=body)

        before_insert = asyncio.Event()
        continue_insert = asyncio.Event()
        session_service = first.app.state.session_service
        create_run = session_service.create_run

        async def pause_insert(**kwargs: Any):
            before_insert.set()
            await continue_insert.wait()
            return await create_run(**kwargs)

        async def lose_accepted_response(response: Response) -> None:
            if response.status_code == 202:
                raise ReadError("connection lost after admission", request=response.request)

        with monkeypatch.context() as pause:
            pause.setattr(session_service, "create_run", pause_insert)
            pause.setitem(first.client.event_hooks, "response", [*first.client.event_hooks["response"], lose_accepted_response])
            launch = asyncio.create_task(submit())
            try:
                await asyncio.wait_for(before_insert.wait(), 30)
                competing = await submit()
            finally:
                continue_insert.set()
                with pytest.raises(ReadError, match="connection lost after admission"):
                    await launch
        assert competing.status_code == 409, competing.text
        assert competing.json()["detail"]["error_type"] == "execution_admission_busy"
        # Neither retry knows the run ID. Both clients recover the same
        # admission while its physical worker still owns the session lease.
        recovered, replay = await asyncio.gather(submit(), submit())
        assert recovered.status_code == replay.status_code == 202
        run_id = recovered.json()["run_id"]
        assert run_id == keyed["run_id"]
        assert replay.json() == {"run_id": run_id}
        assert await _route_statuses(first, session_id, run_id) == ("pending", "pending")
        conflict = await submit(uuid4())
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["error_type"] == "execution_key_conflict"

        # The first worker is still held on its terminal write. Once released,
        # hold the second worker just after it writes running so both routes can
        # be observed before the short CSV pipeline completes.
        running_written = asyncio.Event()
        release_second = asyncio.Event()
        original_update = session_service.update_run_status

        async def observe_worker_start(updated_run_id: UUID, status: str, *args: Any, **kwargs: Any) -> None:
            await original_update(updated_run_id, status, *args, **kwargs)
            if str(updated_run_id) == run_id and status == "running":
                running_written.set()
                await release_second.wait()

        monkeypatch.setattr(session_service, "update_run_status", observe_worker_start)
        try:
            first.release.set()
            await asyncio.wait_for(running_written.wait(), 30)
            assert await _route_statuses(first, session_id, run_id) == ("running", "running")
        finally:
            release_second.set()
        async with asyncio.timeout(30):
            while (await _route_statuses(first, session_id, run_id))[0] != "completed":
                await asyncio.sleep(0.05)
        finished_replay = await submit()
        assert finished_replay.status_code == 202, finished_replay.text
        assert finished_replay.json() == {"run_id": run_id}
        attempts = await first.client.get(f"/api/sessions/{session_id}/runs", headers=first.headers)
        assert [row["id"] for row in attempts.json()] == [run_id]

        # The session's lease record cannot be read. Nobody holds the session, so a request with a new key
        # is told of the damage, and not to try again with its key.
        damage_the_record(first.app.state.session_engine, session_id)
        refused = await first.client.post(
            endpoint, params={"state_id": str(revision.id)}, headers=first.headers, json={"execution_key": str(uuid4())}
        )
        assert (refused.status_code, refused.json()) == (409, {"detail": DAMAGED_SESSION_DETAIL})
        # What the key already identifies is still answered: that needs no lease.
        assert (await submit()).json() == {"run_id": run_id}
