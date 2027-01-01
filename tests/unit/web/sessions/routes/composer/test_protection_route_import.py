from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from fastapi import HTTPException
from tests.unit.web._sync_asgi_client import SyncASGITestClient
from tests.unit.web.sessions.test_routes import _make_app

from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.sessions.routes.composer.state import _reject_imported_protection_route


def _view() -> PolicyCatalogView:
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    return PolicyCatalogView.for_trained_operator(catalog, snapshot)


def _state(*, on_error: str) -> CompositionState:
    return CompositionState(
        sources={
            "source": SourceSpec(
                plugin="csv",
                on_success="rows",
                options={"schema": {"mode": "observed"}},
                on_validation_failure="discard",
            )
        },
        nodes=(
            NodeSpec.from_dict(
                {
                    "id": "protect",
                    "node_type": "transform",
                    "plugin": "azure_content_safety",
                    "input": "rows",
                    "on_success": "main",
                    "on_error": on_error,
                    "options": {
                        "fields": "all",
                        "thresholds": {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 2},
                    },
                }
            ),
        ),
        edges=(),
        outputs=(
            OutputSpec(
                name="main",
                plugin="json",
                options={"path": "outputs/main.jsonl", "schema": {"mode": "observed"}},
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(),
        version=1,
    )


def _runtime_yaml(*, on_error: str) -> str:
    return yaml.safe_dump(
        {
            "sources": {
                "source": {
                    "plugin": "csv",
                    "on_success": "rows",
                    "on_validation_failure": "discard",
                    "options": {"path": "input.csv", "schema": {"mode": "observed"}},
                }
            },
            "transforms": [
                {
                    "name": "protect",
                    "plugin": "azure_content_safety",
                    "input": "rows",
                    "on_success": "main",
                    "on_error": on_error,
                    "options": {
                        "endpoint": "https://job230.cognitiveservices.azure.com",
                        "api_key": {"secret_ref": "AZURE_CONTENT_SAFETY_KEY"},
                        "fields": "all",
                        "thresholds": {"hate": 2, "violence": 2, "sexual": 2, "self_harm": 2},
                        "schema": {"mode": "observed"},
                    },
                }
            ],
            "sinks": {
                "main": {
                    "plugin": "json",
                    "on_write_failure": "discard",
                    "options": {"path": "outputs/main.jsonl", "format": "jsonl", "schema": {"mode": "observed"}},
                }
            },
        }
    )


def test_import_refuses_the_shared_output_with_the_stable_code() -> None:
    with pytest.raises(HTTPException) as caught:
        _reject_imported_protection_route(_state(on_error="main"), _view())

    assert caught.value.status_code == 422
    assert caught.value.detail["error_code"] == "content_protection_error_route_shares_output"
    assert caught.value.detail["component_id"] == "node:protect"
    assert caught.value.detail["message"].startswith('The step "protect" checks content')


def test_import_accepts_the_advised_discard_route() -> None:
    _reject_imported_protection_route(_state(on_error="discard"), _view())


@pytest.mark.asyncio
async def test_yaml_import_route_refuses_before_storing_state(tmp_path: Path) -> None:
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Protected import", "local")
    client = SyncASGITestClient(app)

    response = client.post(
        f"/api/sessions/{session.id}/state/yaml",
        json={"yaml": _runtime_yaml(on_error="main")},
    )

    assert response.status_code == 422
    assert response.json()["detail"]["error_code"] == "content_protection_error_route_shares_output"
    assert await service.get_current_state(session.id) is None
