"""Freeform proposals and lazy composition persist through ordinary session APIs."""

import asyncio
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from elspeth.web.composer.protocol import ComposerResult, ComposerService
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from tests.fixtures.composer_fakes import StaticPluginSnapshotFactory
from tests.helpers.composer_operations import settle_sync
from tests.helpers.proposal_admission import staged_display
from tests.helpers.web_sources import csv_source, graph_source, upload_source
from tests.unit.web._sync_asgi_client import SyncASGITestClient as TestClient
from tests.unit.web.composer.test_tools import _VALID_AWS_S3_PROFILE_OPTIONS, _profiled_s3_policy_pair
from tests.unit.web.sessions.test_routes import (
    ValidationResult,
    _async_return,
    _create_test_composition_proposal,
    _make_app,
)


@pytest.mark.parametrize("tool_name", ["set_source", "set_source_from_blob", "set_pipeline"])
def test_rootless_freeform_proposal_survives_reload(tmp_path, monkeypatch, tool_name) -> None:
    app, service = _make_app(tmp_path)
    app.state.session_engine = service._engine
    view, snapshot = _profiled_s3_policy_pair()
    app.state.catalog_service = view._full
    app.state.operator_profile_registry = view._profiles
    app.state.plugin_snapshot_factory = StaticPluginSnapshotFactory(snapshot)
    monkeypatch.setattr(
        "elspeth.web.sessions.routes._helpers._runtime_preflight_for_state",
        _async_return(ValidationResult(is_valid=True, checks=[], errors=[])),
    )
    client = TestClient(app)
    session = client.post("/api/sessions", json={"title": "Accept"}).json()
    session_id = uuid.UUID(session["id"])
    assert asyncio.run(service.get_current_state(session_id)) is None
    source = {**graph_source("source_out"), "options": dict(_VALID_AWS_S3_PROFILE_OPTIONS), "on_validation_failure": "quarantine"}
    if tool_name == "set_source_from_blob":
        upload = asyncio.run(upload_source(service._engine, tmp_path, session_id))
        arguments = {**csv_source(upload.id, "source_out"), "source_name": "primary", "on_validation_failure": "quarantine"}
    elif tool_name == "set_source":
        arguments = {"source_name": "primary", **source}
    else:
        arguments = {
            "sources": {"primary": source},
            "nodes": [
                {
                    "id": "t1",
                    "node_type": "transform",
                    "plugin": "passthrough",
                    "input": "source_out",
                    "on_success": "main",
                    "on_error": "discard",
                    "options": {"schema": {"mode": "observed"}},
                }
            ],
            "edges": [
                {
                    "id": "e1",
                    "from_node": "primary",
                    "to_node": "t1",
                    "edge_type": "on_success",
                    "label": None,
                }
            ],
            "outputs": [
                {
                    "sink_name": "main",
                    "plugin": "csv",
                    "options": {
                        "path": "outputs/output.csv",
                        "schema": {"mode": "observed"},
                        "mode": "write",
                        "collision_policy": "auto_increment",
                    },
                    "on_write_failure": "discard",
                }
            ],
            "metadata": {"name": "accepted-proposal"},
        }
    proposal = asyncio.run(
        _create_test_composition_proposal(
            service,
            session_id=session_id,
            tool_call_id="call_set_pipeline",
            tool_name=tool_name,
            summary="Replace the pipeline.",
            rationale="Requested by the current composer turn.",
            affects=("graph", "validation", "yaml"),
            arguments_json=arguments,
            arguments_redacted_json=staged_display(tool_name, arguments),
            base_state_id=None,
            actor="composer-web:user:alice",
        )
    )

    response = client.post(f"/api/sessions/{session['id']}/proposals/{proposal.id}/accept")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "committed"
    assert body["committed_state_id"] is not None
    persisted = asyncio.run(service.get_current_state(session_id))
    assert persisted is not None
    if tool_name == "set_source_from_blob":
        assert persisted.sources["primary"]["plugin"] == "csv"
        assert persisted.sources["primary"]["options"]["path"] == upload.storage_path
        assert persisted.sources["primary"]["options"]["blob_ref"] == str(upload.id)
    else:
        assert persisted.sources["primary"]["plugin"] == source["plugin"]
        assert persisted.sources["primary"]["options"]["key"] == source["options"]["key"]
    assert persisted.sources["primary"]["options"]["schema"]["mode"] == "observed"
    if tool_name == "set_pipeline":
        assert [(edge["from_node"], edge["to_node"]) for edge in persisted.edges] == [("primary", "t1")]
    reloaded = client.get(f"/api/sessions/{session_id}/state")
    assert reloaded.status_code == 200, reloaded.json()
    assert reloaded.json()["id"] == str(persisted.id)
    assert asyncio.run(service.get_state(persisted.id)) == persisted


@pytest.mark.parametrize("endpoint", ["messages", "recompose"])
def test_lazy_freeform_composition_passes_empty_state(tmp_path, endpoint) -> None:
    app, service = _make_app(tmp_path)
    client = TestClient(app)
    session = client.post("/api/sessions", json={"title": "Freeform request"}).json()
    session_id = uuid.UUID(session["id"])
    composer = MagicMock(spec=ComposerService)
    composer.compose = AsyncMock(
        spec=ComposerService.compose,
        return_value=ComposerResult(
            message="Please choose your input.",
            state=CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1),
        ),
    )
    app.state.composer_service = composer
    if endpoint == "recompose":
        user_message = asyncio.run(service.add_message(session_id, "user", "Summarize my CSV", writer_principal="route_user_message"))
        settled = settle_sync(
            client,
            app,
            path=f"/api/sessions/{session_id}/recompose",
            body={"expected_user_message_id": str(user_message.id), "operation_id": str(uuid.uuid4()), "state_id": None},
        )
    else:
        settled = settle_sync(
            client,
            app,
            path=f"/api/sessions/{session_id}/messages",
            body={"content": "Summarize my CSV", "operation_id": str(uuid.uuid4()), "state_id": None},
        )
    assert settled.final.status_code == 200, settled.final.text
    settled.result()
    composer.compose.assert_awaited_once()
    supplied_state = composer.compose.call_args.args[2]
    assert isinstance(supplied_state, CompositionState)
    assert supplied_state.sources == {}
    assert supplied_state.nodes == ()
