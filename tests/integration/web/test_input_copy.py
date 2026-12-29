"""One input-copy rule across editing, import, validation and execution."""

import json
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from elspeth.config_loading import load_settings_from_config_dict
from elspeth.web.composer.yaml_importer import composition_state_from_runtime_yaml
from tests.unit.web.composer.test_tools import _mock_catalog, execute_tool

MESSAGE = "Keep a copy of the input works with one input only. Take the switch off, or use one input."


def _pipeline() -> dict[str, Any]:
    schema = {"mode": "observed"}
    inputs = {
        name: {
            "plugin": "csv",
            "on_success": "out",
            "options": {"schema": schema, "snapshot_for_resume": name == "second", "on_validation_failure": "discard"},
        }
        for name in ("first", "second")
    }
    sink = {
        "plugin": "csv",
        "options": {"schema": schema, "path": "outputs/out.csv", "mode": "write", "collision_policy": "fail_if_exists"},
        "on_write_failure": "discard",
    }
    return {"sources": inputs, "sinks": {"out": sink}}


def test_input_copy_edit_and_repairs() -> None:
    pipeline = _pipeline()
    for name, source in pipeline["sources"].items():
        source["options"]["path"] = f"{name}.csv"
    state = composition_state_from_runtime_yaml(json.dumps(pipeline))
    for enabled in (False, True):
        result = execute_tool(
            "patch_source_options", {"source_name": "second", "patch": {"snapshot_for_resume": enabled}}, state, _mock_catalog()
        )
        assert result.success, result.validation.errors
        assert (MESSAGE in [entry.message for entry in result.validation.errors]) is enabled
        state = result.updated_state
    with pytest.raises(ValueError, match="Keep a copy"):
        load_settings_from_config_dict(pipeline)
    first = pipeline["sources"].pop("first")
    load_settings_from_config_dict(pipeline)
    pipeline["sources"]["first"] = first
    del pipeline["sources"]["second"]["options"]["snapshot_for_resume"]
    load_settings_from_config_dict(pipeline)


@pytest.mark.parametrize("action", ["state/yaml", "validate", "execute"])
def test_input_copy_page(audit_readiness_client_without_state: tuple[TestClient, UUID], action: str) -> None:
    client, session_id = audit_readiness_client_without_state
    url = f"/api/sessions/{session_id}"
    files = {}
    for name in ("first", "second"):
        upload = client.post(f"{url}/blobs", files={"file": (f"{name}.csv", f"value\n{name}\n".encode(), "text/csv")})
        assert upload.status_code == 201, upload.text
        files[name] = upload.json()["id"]
    imported = client.post(f"{url}/state/yaml", json={"yaml": json.dumps(_pipeline()), "source_blob_ids": files})
    assert imported.status_code == 200, imported.text
    if action == "state/yaml":
        assert MESSAGE in imported.text
        return
    result = client.post(f"{url}/{action}", params={"state_id": imported.json()["id"]})
    assert result.status_code == (422 if action == "execute" else 200), result.text
    assert MESSAGE in result.text
    if action == "validate":
        assert result.json()["is_valid"] is False
