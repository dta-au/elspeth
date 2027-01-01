"""``POST /state/yaml`` reads and scans its pipeline on a worker thread, so other requests are answered meanwhile."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from tests.helpers.worker_probe import WorkerProbe, answer_during_probe
from tests.unit.web.sessions.routes.composer.test_state_import_lease_release import _IMPORT_YAML, _pass_preflight
from tests.unit.web.sessions.test_routes import _make_app

from elspeth.web.composer.yaml_importer import composition_state_from_runtime_yaml
from elspeth.web.credential_guard import require_no_credential_material_in_state

_ROUTES = "elspeth.web.sessions.routes.composer.state"


@pytest.mark.asyncio
@pytest.mark.parametrize("step", [composition_state_from_runtime_yaml, require_no_credential_material_in_state])
async def test_a_request_is_answered_during_a_long_step_of_an_import(tmp_path: Path, step: Callable[..., Any]) -> None:
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Import", "local")
    probe = WorkerProbe()

    with (
        patch(f"{_ROUTES}.{step.__name__}", probe.wrap(step)),
        patch(f"{_ROUTES}._runtime_preflight_for_state", side_effect=_pass_preflight),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            imported, listed = await answer_during_probe(
                probe,
                client.post(f"/api/sessions/{session.id}/state/yaml", json={"yaml": _IMPORT_YAML}),
                lambda: client.get("/api/sessions"),
            )

    # The list was answered before the import went on; the scan runs a second time, on the state to be stored.
    assert probe.outcomes == [True] * (2 if step is require_no_credential_material_in_state else 1)
    assert threading.get_ident() not in probe.threads
    assert listed.status_code == 200, listed.text
    assert imported.status_code == 200, imported.text
    assert await service.get_current_state(session.id) is not None


@pytest.mark.asyncio
async def test_an_import_with_a_credential_in_an_option_is_refused_and_stores_nothing(tmp_path: Path) -> None:
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Import", "local")
    credential = "sk-" + "a" * 20 + "T3Bl" + "bkFJ" + "A" * 20
    document = _IMPORT_YAML.replace("path: outputs/out.csv", f"path: outputs/{credential}.csv")
    assert credential in document

    with patch(f"{_ROUTES}._runtime_preflight_for_state", side_effect=_pass_preflight):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/sessions/{session.id}/state/yaml", json={"yaml": document})

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error_type"] == "credential_material_rejected"
    assert credential not in response.text
    assert await service.get_current_state(session.id) is None


@pytest.mark.asyncio
async def test_an_import_cancelled_while_it_reads_its_yaml_stores_nothing_and_frees_the_session(tmp_path: Path) -> None:
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Import", "local")
    probe = WorkerProbe()
    url = f"/api/sessions/{session.id}/state/yaml"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with patch(f"{_ROUTES}.composition_state_from_runtime_yaml", probe.wrap(composition_state_from_runtime_yaml)):
            request = asyncio.ensure_future(client.post(url, json={"yaml": _IMPORT_YAML}))
            try:
                await probe.wait_entered()
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
                assert await service.get_current_state(session.id) is None
                # The session takes the next import although the first text is still being read.
                with (
                    patch(f"{_ROUTES}._runtime_preflight_for_state", side_effect=_pass_preflight),
                    patch(f"{_ROUTES}.composition_state_from_runtime_yaml", composition_state_from_runtime_yaml),
                ):
                    retried = await client.post(url, json={"yaml": _IMPORT_YAML})
            finally:
                probe.released.set()
            await probe.wait_finished()

    assert retried.status_code == 200, retried.text
    stored = await service.get_current_state(session.id)
    assert stored is not None and stored.version == 1
