"""The shipped stdio preview keeps secret values deferred until run admission."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest
from mcp.types import CallToolRequest, CallToolRequestParams, CallToolResult, TextContent

from elspeth.composer_mcp.server import _build_stdio_server
from elspeth.composer_mcp.session import SessionManager
from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.dependencies import create_catalog_service

_SCHEMA = {"mode": "fixed", "fields": ["text: str"]}
_LEDGER = {"table": "_elspeth_effects", "schema_version": 1, "permissions": ["select", "insert"]}


async def _answer(server: Any, name: str, arguments: dict[str, Any], *, refused: bool = False) -> str:
    request = CallToolRequest(method="tools/call", params=CallToolRequestParams(name=name, arguments=arguments))
    result = (await server.request_handlers[CallToolRequest](request)).root
    assert isinstance(result, CallToolResult)
    assert result.isError is refused
    texts = [item.text for item in result.content if isinstance(item, TextContent)]
    assert len(texts) == 1
    return texts[0]


async def _call(server: Any, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(await _answer(server, name, arguments)))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options",
    [
        pytest.param({"use_managed_identity": True}, id="managed-identity"),
        pytest.param({"sas_token": "${BLOB_KEY}"}, id="sas-environment-text"),
        pytest.param({"sas_token": "${BLOB_KEY}", "container": "${CONTAINER}"}, id="environment-text-in-container"),
    ],
)
async def test_stdio_preview_keeps_command_line_blob_auth_behavior(tmp_path: Path, options: dict[str, object]) -> None:
    scratch, data_dir = tmp_path / "scratch", tmp_path / "data"
    scratch.mkdir()
    data_dir.mkdir()
    blob_options = {
        "account_url": "https://teamstore.blob.core.windows.net",
        "container": "data",
        "blob_path": "rows.csv",
        "format": "csv",
        "schema": {"mode": "observed"},
        **options,
    }
    state = CompositionState(
        source=SourceSpec(plugin="azure_blob", on_success="main", options=blob_options, on_validation_failure="discard"),
        nodes=(),
        edges=(),
        outputs=(
            OutputSpec(
                name="main",
                plugin="csv",
                options={"path": "out.csv", "schema": _SCHEMA, "mode": "write", "collision_policy": "auto_increment"},
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(),
        version=1,
    )
    manager = SessionManager(scratch)
    session_id, _ = manager.new_session(name="Blob command-line validation")
    manager.save_if_current(session_id, state, expected_token=None)
    server = _build_stdio_server(create_catalog_service(), scratch, data_dir)

    assert (await _call(server, "load_session", {"session_id": session_id}))["success"] is True
    preview = await _call(server, "preview_pipeline", {})

    assert preview["runtime_preflight"]["is_valid"] is True, preview["runtime_preflight"]
    assert preview["data"]["preview_is_valid"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("plugin", "options"),
    [
        (
            "database",
            {"url": {"secret_ref": "DB_URL"}, "table": "records", "schema": _SCHEMA, "effect_ledger": _LEDGER},
        ),
        (
            "power_automate",
            {
                "allowed_origin": "https://flow.example.invalid",
                "auth": {"method": "sas_url", "trigger_url_secret": {"secret_ref": "FLOW_URL"}},
                "fields": ["text"],
                "schema": _SCHEMA,
            },
        ),
    ],
)
async def test_nested_and_database_secret_refs_are_admitted_in_stdio_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugin: str, options: dict[str, Any]
) -> None:
    if plugin == "power_automate":
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "fake-test-fingerprint-key")
    scratch = tmp_path / "scratch"
    data_dir = tmp_path / "data"
    scratch.mkdir()
    data_dir.mkdir()
    server = _build_stdio_server(create_catalog_service(), scratch, data_dir)
    source = await _call(
        server,
        "set_source",
        {"plugin": "null", "on_success": "main", "options": {"schema": _SCHEMA}, "on_validation_failure": "discard"},
    )
    assert source["success"] is True
    output = await _call(
        server,
        "set_output",
        {"sink_name": "main", "plugin": plugin, "options": options, "on_write_failure": "discard"},
    )
    assert output["success"] is True
    preview = await _call(server, "preview_pipeline", {})
    assert preview["runtime_preflight"]["is_valid"] is True
    secret_check = next(check for check in preview["runtime_preflight"]["checks"] if check["name"] == "secret_refs")
    assert secret_check["outcome_code"] == "secret_refs.skipped_no_service"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("plugin", "options", "field"),
    [
        ("database", {"url": "${DB_URL}", "table": "records", "schema": _SCHEMA, "effect_ledger": _LEDGER}, "url"),
        (
            "power_automate",
            {
                "allowed_origin": "https://flow.example.invalid",
                "auth": {"method": "sas_url", "trigger_url_secret": "${FLOW_URL}"},
                "fields": ["text"],
                "schema": _SCHEMA,
            },
            "trigger_url_secret",
        ),
    ],
)
async def test_the_local_server_never_stores_a_secret_name_as_environment_text(
    tmp_path: Path, plugin: str, options: dict[str, Any], field: str
) -> None:
    """Its tools take ``{secret_ref: NAME}`` only, so its preview never meets ``${NAME}`` in a credential field."""
    scratch = tmp_path / "scratch"
    data_dir = tmp_path / "data"
    scratch.mkdir()
    data_dir.mkdir()
    server = _build_stdio_server(create_catalog_service(), scratch, data_dir)
    source = {"plugin": "null", "on_success": "main", "options": {"schema": _SCHEMA}, "on_validation_failure": "discard"}
    output = {"sink_name": "main", "plugin": plugin, "options": options, "on_write_failure": "discard"}
    marker = {"secret_ref": "ANY_NAME"}
    wired = {**options, "url": marker} if field == "url" else {**options, "auth": {"method": "sas_url", field: marker}}
    patch = {"url": options["url"]} if field == "url" else {"auth": options["auth"]}
    whole = {"source": source, "nodes": [], "edges": [], "outputs": [output]}

    answers = [await _answer(server, "set_pipeline", whole, refused=True), await _answer(server, "set_output", output, refused=True)]
    assert "${" not in json.dumps(await _call(server, "get_pipeline_state", {}))
    stored = await _call(server, "set_output", {**output, "options": wired})
    assert stored["success"] is True
    answers.append(await _answer(server, "patch_output_options", {"sink_name": "main", "patch": patch}, refused=True))

    for answer in answers:
        assert "${" not in answer
        if field == "trigger_url_secret":
            # The MCP error names the fixed suffix, without copying a caller-supplied field or value.
            assert 'secret value in a field ending in "_secret"' in answer
            assert "It was stopped. Please remove the key and try again." in answer
        else:
            refusal = json.loads(answer)
            assert refusal["success"] is False
            message = refusal["validation"]["errors"][0]["message"]
            assert "main:url" in message and "{secret_ref: NAME}" in message
    state = await _call(server, "get_pipeline_state", {})
    assert "${" not in json.dumps(state)
    assert "ANY_NAME" in json.dumps(state)


@pytest.mark.asyncio
async def test_nested_sas_marker_is_admitted_by_set_pipeline_and_patch_output_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "fake-test-fingerprint-key")
    scratch = tmp_path / "scratch"
    data_dir = tmp_path / "data"
    scratch.mkdir()
    data_dir.mkdir()
    server = _build_stdio_server(create_catalog_service(), scratch, data_dir)
    source = {"plugin": "null", "on_success": "main", "options": {"schema": _SCHEMA}, "on_validation_failure": "discard"}
    marker_options = {
        "allowed_origin": "https://flow.example.invalid",
        "auth": {"method": "sas_url", "trigger_url_secret": {"secret_ref": "FLOW_URL"}},
        "fields": ["text"],
        "schema": _SCHEMA,
    }
    output = {"sink_name": "main", "plugin": "power_automate", "options": marker_options, "on_write_failure": "discard"}
    set_pipeline = await _call(server, "set_pipeline", {"source": source, "nodes": [], "edges": [], "outputs": [output]})
    assert set_pipeline["success"] is True

    another_scratch = tmp_path / "scratch-patch"
    another_scratch.mkdir()
    server = _build_stdio_server(create_catalog_service(), another_scratch, data_dir)
    assert (await _call(server, "set_source", source))["success"] is True
    literal_options = {
        "allowed_origin": "https://flow.example.invalid",
        "trigger_url": "https://flow.example.invalid/workflows/abc/triggers/manual/paths/invoke?api-version=1",
        "auth": {"method": "managed_identity", "client_id": "00000000-0000-4000-8000-000000000001"},
        "fields": ["text"],
        "schema": _SCHEMA,
    }
    assert (await _call(server, "set_output", {**output, "options": literal_options}))["success"] is True
    patched = await _call(
        server,
        "patch_output_options",
        {
            "sink_name": "main",
            "patch": {
                "trigger_url": None,
                "auth": {"method": "sas_url", "trigger_url_secret": {"secret_ref": "FLOW_URL"}},
            },
        },
    )
    assert patched["success"] is True
    assert patched["state"]["outputs"][0]["options"]["auth"]["trigger_url_secret"] == {"secret_ref": "FLOW_URL"}
