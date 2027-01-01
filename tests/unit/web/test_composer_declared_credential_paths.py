from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Literal
from unittest.mock import patch

import pytest

from elspeth.contracts.credential_material import CredentialTraversalPolicy, find_credential_material
from elspeth.contracts.hashing import canonical_json
from elspeth.web.composer.diagnostic_evidence import build_private_tool_evidence
from elspeth.web.composer.recorded_call import _plugin_schemas, recorded_call
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools import get_tool_definitions
from elspeth.web.credential_guard import (
    CredentialMaterialRefused,
    require_no_credential_material,
    require_no_credential_material_for_tool,
    require_no_credential_material_in_state,
    require_no_credential_material_in_tool_wire,
)
from elspeth.web.secrets.ref_policy import plugin_secret_config_paths
from tests.helpers.session_fences import fenced_operation_context
from tests.unit.web._sync_asgi_client import SyncASGITestClient as TestClient
from tests.unit.web.composer.test_tools import _empty_state, _mock_catalog, execute_tool
from tests.unit.web.sessions.test_import_source_binding_prompt_file import _Env
from tests.unit.web.sessions.test_routes import ValidationResult, _make_app


def _transform(plugin: str, options: dict[str, object]) -> dict[str, object]:
    return {
        "id": "n",
        "node_type": "transform",
        "plugin": plugin,
        "input": "rows",
        "on_success": "main",
        "on_error": "discard",
        "options": options,
    }


_EVERYDAY_NAMES = (
    "tender_key",
    "customer_key",
    "api_version",
    "secret_santa",
    "password_reset_count",
    "token_count",
    "customer_id",
    "monkey",
    "keyboard",
    "sort_key",
    "group_key",
    "join_key",
    "primary_key",
    "business_key",
    "monkey_key",
)
_KNOWN_FORMAT = "AKIA" + "ABCDEFGHIJKLMNOP"


@pytest.mark.parametrize("name", _EVERYDAY_NAMES)
def test_everyday_names_pass_as_mapping_keys_and_values(name: str) -> None:
    for plugin, options in (
        ("truncate", {"fields": {name: 40}, "schema": {"mode": "observed"}}),
        ("llm", {"queries": {"q": {"input_fields": {name: "orders"}, "template": "x"}}}),
        ("field_mapper", {"mapping": {name: "customer_id"}, "schema": {"mode": "observed"}}),
    ):
        require_no_credential_material_for_tool("upsert_node", _transform(plugin, options), surface="composer_tool_arguments")
    require_no_credential_material({name: name}, (), surface="web_message_ingress")


@pytest.mark.parametrize("name", _EVERYDAY_NAMES)
def test_composer_tool_writes_everyday_mapping_keys(name: str) -> None:
    result = execute_tool(
        "upsert_node",
        _transform("field_mapper", {"mapping": {name: "customer_id"}, "schema": {"mode": "observed"}}),
        _empty_state(),
        _mock_catalog(),
    )
    assert result.success
    assert result.updated_state.nodes[0].options["mapping"] == {name: "customer_id"}


def test_maker_marked_value_in_free_mapping_remains_refused() -> None:
    with pytest.raises(CredentialMaterialRefused):
        require_no_credential_material_for_tool(
            "upsert_node",
            _transform("truncate", {"fields": {"tender_key": _KNOWN_FORMAT}, "schema": {"mode": "observed"}}),
            surface="composer_tool_arguments",
        )


def test_declared_database_url_remains_refused() -> None:
    state = CompositionState.from_dict(
        {
            "sources": {},
            "nodes": [],
            "edges": [],
            "outputs": [
                {
                    "name": "main",
                    "plugin": "database",
                    "options": {"url": "low-entropy-connection-material"},
                    "on_write_failure": "discard",
                }
            ],
            "metadata": {"name": "", "description": ""},
            "version": 1,
        }
    )
    with pytest.raises(CredentialMaterialRefused):
        require_no_credential_material_in_state(state, surface="composer_state")


def test_declared_nested_path_inside_list_is_refused() -> None:
    policy = CredentialTraversalPolicy(declared_credential_paths=(("providers", "api_key"),))
    finding = find_credential_material({"providers": [{"api_key": "low-entropy"}]}, policy)
    assert finding is not None
    assert finding.field_name == "providers.api_key"


def test_llm_provider_union_keeps_its_own_declared_key() -> None:
    paths = plugin_secret_config_paths("transform", "llm")
    assert ("api_key",) in paths
    policy = CredentialTraversalPolicy(declared_credential_paths=paths)
    finding = find_credential_material({"provider": "openrouter", "api_key": "low-entropy"}, policy)
    assert finding is not None
    assert finding.field_name == "api_key"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "mime_type", "label", "expected_success"),
    [
        ("object.json", "application/json", "tender_key", True),
        ("rows.csv", "text/csv", "tender_key", True),
        *(("rows.csv", "text/csv", name, True) for name in _EVERYDAY_NAMES if name != "tender_key"),
        ("object.json", "application/json", _KNOWN_FORMAT, False),
        ("rows.csv", "text/csv", _KNOWN_FORMAT, False),
    ],
)
async def test_inspect_source_uses_value_formats_for_file_labels(
    tmp_path: Path,
    filename: str,
    mime_type: str,
    label: str,
    expected_success: bool,
) -> None:
    env = _Env(tmp_path)
    session_id = await env.session()
    content = json.dumps({label: 1}).encode() if filename.endswith(".json") else f"{label}\n1\n".encode()
    blob = await env.upload(session_id, filename, content, mime_type)
    with fenced_operation_context(env.service._engine, str(session_id)) as context:
        result = execute_tool(
            "inspect_source",
            {"blob_id": str(blob.id)},
            _empty_state(),
            _mock_catalog(),
            data_dir=str(env.data_dir),
            session_engine=env.service._engine,
            session_id=str(session_id),
            session_operation_context=context,
            session_operation_authority=env.service.session_operation_authority,
        )
    assert result.success is expected_success, result.validation.errors
    if expected_success:
        assert result.data is not None
        assert result.data["observed_headers"] == (label,)
    else:
        assert any("secret key" in error.message for error in result.validation.errors)


_IMPORT_YAML = """
sources:
  source:
    plugin: csv
    on_success: rows
    options:
      on_validation_failure: discard
      schema: {mode: observed}
transforms:
- name: trim
  plugin: truncate
  input: rows
  on_success: main
  on_error: discard
  options:
    fields: {%s: 40}
    schema: {mode: observed}
sinks:
  main:
    plugin: csv
    options: {path: outputs/out.csv, schema: {mode: observed}}
    on_write_failure: discard
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("column", ("notes", *_EVERYDAY_NAMES))
async def test_yaml_import_accepts_ordinary_column_labels(tmp_path: Path, column: str) -> None:
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "ordinary labels", "local")

    async def pass_preflight(state, **_kwargs):
        return ValidationResult(is_valid=True, checks=[], errors=[])

    with patch("elspeth.web.sessions.routes.composer.state._runtime_preflight_for_state", side_effect=pass_preflight):
        response = TestClient(app).post(f"/api/sessions/{session.id}/state/yaml", json={"yaml": _IMPORT_YAML % column})
    assert response.status_code == 200, response.text
    current = await service.get_current_state(session.id)
    assert current is not None
    assert current.nodes[0]["options"]["fields"] == {column: 40}


@pytest.mark.asyncio
async def test_yaml_import_refuses_unknown_plugin_before_storage(tmp_path: Path) -> None:
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "unknown plugin", "local")
    yaml = (
        (_IMPORT_YAML % "notes")
        .replace("plugin: truncate", "plugin: missing_plugin")
        .replace("fields: {notes: 40}", "api_key: typed-secret")
    )
    response = TestClient(app).post(f"/api/sessions/{session.id}/state/yaml", json={"yaml": yaml})
    assert response.status_code == 422
    assert await service.get_current_state(session.id) is None


def test_tool_call_refuses_literal_options_for_unknown_plugin() -> None:
    user_field = "customer_note"
    result = execute_tool(
        "upsert_node",
        _transform("missing_plugin", {user_field: "typed-secret"}),
        _empty_state(),
        _mock_catalog(),
    )
    assert not result.success
    assert result.updated_state == _empty_state()
    assert user_field not in repr(result)


def _option_places(schema: object, path: tuple[str, ...] = ()) -> Iterator[tuple[str, ...]]:
    """Every place in a tool's own parameter schema that takes the settings of a plugin."""
    if not isinstance(schema, Mapping):
        return
    for name, child in schema.get("properties", {}).items():
        if name in ("options", "patch"):
            yield (*path, name)
        else:
            yield from _option_places(child, (*path, name))
    if "items" in schema:
        yield from _option_places(schema["items"], (*path, "[]"))
    if isinstance(schema.get("additionalProperties"), Mapping):
        yield from _option_places(schema["additionalProperties"], (*path, "{}"))
    for variant in (*schema.get("anyOf", ()), *schema.get("oneOf", ())):
        yield from _option_places(variant, path)


# set_metadata patches the name and the description of the pipeline; no plugin reads it.
_TOOL_OPTION_PLACES = sorted(
    {
        (tool["name"], place)
        for tool in get_tool_definitions()
        if tool["name"] != "set_metadata"
        for place in _option_places(tool["parameters"])
    }
)
type _Component = Literal["source", "transform", "sink"]
_COMPONENTS: tuple[_Component, ...] = ("source", "transform", "sink")
_REGISTRY_SECRET_PATHS = sorted(
    (component_type, plugin, path)
    for component_type in _COMPONENTS
    for plugin in _plugin_schemas(component_type)
    for path in plugin_secret_config_paths(component_type, plugin)
)


def test_the_places_come_from_the_tools() -> None:
    assert ("set_pipeline", ("nodes", "[]", "options")) in _TOOL_OPTION_PLACES
    assert ("set_pipeline", ("sources", "{}", "options")) in _TOOL_OPTION_PLACES
    assert ("patch_output_options", ("patch",)) in _TOOL_OPTION_PLACES


@pytest.mark.parametrize(
    ("component_type", "plugin", "path"),
    _REGISTRY_SECRET_PATHS,
    ids=lambda value: value if isinstance(value, str) else ".".join(value),
)
def test_every_registry_declared_path_is_shared_by_admission_and_private_evidence(
    component_type: str,
    plugin: str,
    path: tuple[str, ...],
) -> None:
    options: object = "plain invented material"
    for name in reversed(path):
        options = {name: options}
    assert isinstance(options, dict)
    options["schema"] = {"mode": "observed"}
    component = {"plugin": plugin, "options": options}
    tool, arguments = {
        "source": ("set_source", {**component, "on_success": "rows", "on_validation_failure": "discard"}),
        "transform": ("upsert_node", _transform(plugin, options)),
        "sink": ("set_output", {**component, "sink_name": "main", "on_write_failure": "discard"}),
    }[component_type]

    with pytest.raises(CredentialMaterialRefused):
        require_no_credential_material_for_tool(tool, arguments, surface="composer_tool_arguments")
    evidence = build_private_tool_evidence(
        session_id="session-a",
        operation_id="operation-a",
        operation_epoch=1,
        tool_call_id="call-a",
        tool_name=tool,
        status="success",
        arguments_canonical=canonical_json(arguments),
        result_canonical=None,
    )

    assert evidence.arguments.disposition == "filtered"
    assert evidence.arguments.content is not None
    assert "plain invented material" not in evidence.arguments.content
    assert plugin in evidence.arguments.content
    assert "observed" in evidence.arguments.content


@pytest.mark.parametrize(
    ("tool", "place"),
    [(tool, place) for tool, place in _TOOL_OPTION_PLACES if tool.startswith("patch_")],
    ids=lambda value: value if isinstance(value, str) else ".".join(value),
)
def test_every_tool_that_takes_settings_refuses_a_plain_value_in_a_secret_option(tool: str, place: tuple[str, ...]) -> None:
    def call(option_names: tuple[str, ...]) -> dict[str, object]:
        value: object = dict.fromkeys(option_names, "plain invented material")
        for step in reversed(place):
            value = [value] if step == "[]" else {"main": value} if step == "{}" else {step: value}
        assert isinstance(value, dict)
        return value

    # A patch names no plugin, so every registered plugin of its component kind counts.
    secret, ordinary = call(("api_key", "url")), call(("column", "token"))
    for check, form in (
        (require_no_credential_material_for_tool, lambda item: item),
        (require_no_credential_material_in_tool_wire, json.dumps),
    ):
        check(tool, form(ordinary), surface="composer_tool_arguments")
        with pytest.raises(CredentialMaterialRefused) as caught:
            check(tool, form(secret), surface="composer_tool_arguments")
        assert caught.value.finding.category == "credential_field"
        assert "plain invented material" not in repr(caught.value.to_payload())


@pytest.mark.parametrize(
    ("tool", "place"),
    [(tool, place) for tool, place in _TOOL_OPTION_PLACES if tool.startswith("patch_")],
    ids=lambda value: value if isinstance(value, str) else ".".join(value),
)
def test_every_tool_that_takes_settings_filters_a_plain_value_from_private_evidence(tool: str, place: tuple[str, ...]) -> None:
    secret_name = "url" if "outputs" in place or tool in {"set_output", "patch_output_options"} else "api_key"
    value: object = {secret_name: "plain invented material", "column": "ordinary retained material"}
    for step in reversed(place):
        value = [value] if step == "[]" else {"main": value} if step == "{}" else {step: value}
    assert isinstance(value, dict)

    evidence = build_private_tool_evidence(
        session_id="session-a",
        operation_id="operation-a",
        operation_epoch=1,
        tool_call_id="call-a",
        tool_name=tool,
        status="success",
        arguments_canonical=canonical_json(value),
        result_canonical=None,
    )

    assert evidence.arguments.disposition == "filtered"
    assert evidence.arguments.reasons == (("credential_field",) if tool == "patch_source_options" else ("credential_field", "unsupported"))
    assert evidence.arguments.content is not None
    assert "plain invented material" not in evidence.arguments.content
    if tool == "patch_source_options":
        assert "ordinary retained material" in evidence.arguments.content
    assert json.loads(evidence.arguments.content) == recorded_call(tool, value)[0]
