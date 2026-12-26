"""Tests for composer MCP server — tool registration and dispatch."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml

from elspeth.composer_mcp.server import _build_stdio_server, _build_tool_defs, _dispatch_tool, create_server
from elspeth.composer_mcp.session import SessionCheckout, SessionManager
from elspeth.contracts.composer_audit import ComposerToolRecorder
from elspeth.contracts.composer_paths import McpConfiguredRootAuthority
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.catalog.protocol import CatalogService
from elspeth.web.catalog.schemas import PluginSummary
from elspeth.web.composer.state import (
    CompositionState,
    NodeSpec,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
)
from elspeth.web.credential_guard import CREDENTIAL_REFUSAL_DETAIL, CredentialMaterialRefused
from elspeth.web.interpretation_state import SOURCE_AUTHORING_KEY
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot


def test_field_mapper_patch_uses_owned_identity_through_real_mcp_dispatch(tmp_path: Path) -> None:
    from elspeth.web.dependencies import create_catalog_service

    state = CompositionState.from_dict(
        {
            "sources": {},
            "nodes": [
                {
                    "id": "rename_customer",
                    "node_type": "transform",
                    "plugin": "field_mapper",
                    "input": "rows",
                    "on_success": "output",
                    "on_error": "discard",
                    "options": {"mapping": {"customer_code": "customer_id"}, "schema": {"mode": "observed"}},
                }
            ],
            "edges": [],
            "outputs": [],
            "metadata": {"name": "synthetic", "description": ""},
            "version": 1,
        }
    )
    result = _dispatch_tool(
        "patch_node_options",
        {"node_id": "rename_customer", "patch": {"mapping": {"customer_key": "customer_id"}}},
        state,
        create_catalog_service(),
        tmp_path,
    )
    assert result["success"] is True
    assert result["state"]["nodes"][0]["options"]["mapping"] == {"customer_key": "customer_id"}
    assert state.nodes[0].options["mapping"] == {"customer_code": "customer_id"}


def _empty_state() -> CompositionState:
    return CompositionState(
        source=None,
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def test_stdio_registered_tools_do_not_expose_run_or_execute() -> None:
    names = {tool["name"] for tool in _build_tool_defs()}
    assert "preview_pipeline" in names
    assert "generate_yaml" in names
    assert not {"run", "execute", "run_pipeline", "execute_pipeline"} & names


def _invalid_contract_state() -> CompositionState:
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="t1",
            options={"path": "/data/blobs/input.csv", "schema": {"mode": "observed"}},
            on_validation_failure="discard",
        ),
        nodes=(
            NodeSpec(
                id="t1",
                node_type="transform",
                plugin="value_transform",
                input="t1",
                on_success="main",
                on_error="discard",
                options={
                    "required_input_fields": ["text"],
                    "operations": [{"target": "out", "expression": "row['text']"}],
                    "schema": {"mode": "observed"},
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
                name="main",
                plugin="csv",
                options={"path": "outputs/out.csv", "schema": {"mode": "observed"}, "mode": "write", "collision_policy": "auto_increment"},
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(),
        version=1,
    )


def _valid_state_with_no_edge_contracts() -> CompositionState:
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="main",
            options={"path": "/data/in.csv", "schema": {"mode": "observed"}},
            on_validation_failure="discard",
        ),
        nodes=(),
        edges=(),
        outputs=(
            OutputSpec(
                name="main",
                plugin="csv",
                options={"path": "outputs/out.csv", "schema": {"mode": "observed"}, "mode": "write", "collision_policy": "auto_increment"},
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(),
        version=1,
    )


def _connection_valid_field_mapper_state_without_edges() -> CompositionState:
    return CompositionState(
        source=SourceSpec(
            plugin="text",
            on_success="mapper_in",
            options={"path": "/data/in.txt", "column": "text", "schema": {"mode": "observed"}},
            on_validation_failure="discard",
        ),
        nodes=(
            NodeSpec(
                id="map_body",
                node_type="transform",
                plugin="field_mapper",
                input="mapper_in",
                on_success="main",
                on_error="discard",
                options={
                    "schema": {"mode": "observed", "guaranteed_fields": ["text"], "required_fields": ["text"]},
                    "mapping": {"text": "body"},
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
                name="main",
                plugin="csv",
                options={
                    "path": "outputs/out.csv",
                    "schema": {"mode": "observed", "required_fields": ["body"]},
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(),
        version=1,
    )


def _mock_catalog() -> CatalogService:
    catalog = MagicMock(spec=CatalogService)
    catalog.list_sources.return_value = [
        PluginSummary(name="csv", description="CSV source", plugin_type="source", config_fields=[]),
    ]
    catalog.list_transforms.return_value = [
        PluginSummary(name="value_transform", description="Value transform", plugin_type="transform", config_fields=[]),
    ]
    catalog.list_sinks.return_value = [
        PluginSummary(name="csv", description="CSV sink", plugin_type="sink", config_fields=[]),
        PluginSummary(name="json", description="JSON sink", plugin_type="sink", config_fields=[]),
    ]
    return catalog


def _call_handler(handlers: dict[object, object], name: str, arguments: dict[str, object]) -> object:
    from mcp.types import CallToolRequest, CallToolRequestParams

    request = CallToolRequest(
        method="tools/call",
        params=CallToolRequestParams(name=name, arguments=arguments),
    )
    return handlers[CallToolRequest](request)  # type: ignore[index,operator]


def _session_authority(scratch_dir: Path) -> tuple[SessionManager, list[SessionCheckout | None]]:
    return SessionManager(scratch_dir), [None]


def _dispatch_session_once(
    tool_name: str,
    arguments: dict[str, Any],
    state: CompositionState,
    scratch_dir: Path,
) -> dict[str, Any]:
    session_manager, session_checkout_ref = _session_authority(scratch_dir)
    return _dispatch_tool(
        tool_name,
        arguments,
        state,
        _mock_catalog(),
        scratch_dir,
        session_manager=session_manager,
        session_checkout_ref=session_checkout_ref,
    )


class TestBuildToolDefs:
    """Tests for _build_tool_defs() tool registration."""

    def test_returns_more_than_20_tools(self) -> None:
        tools = _build_tool_defs()
        assert len(tools) > 20

    def test_tool_count_matches_registry(self) -> None:
        """Tool count must equal composer subset + session tools."""
        from elspeth.composer_mcp.server import _COMPOSER_TOOL_NAMES, _SESSION_TOOL_DEFS

        tools = _build_tool_defs()
        expected = len(_COMPOSER_TOOL_NAMES) + len(_SESSION_TOOL_DEFS)
        assert len(tools) == expected, f"Expected {expected}, got {len(tools)}"

    def test_all_tools_have_name_and_description(self) -> None:
        for tool in _build_tool_defs():
            assert "name" in tool, f"Tool missing 'name': {tool}"
            assert "description" in tool, f"Tool {tool['name']} missing 'description'"
            assert tool["name"], "Tool name must be non-empty"
            assert tool["description"], f"Tool {tool['name']} has empty description"

    def test_discovery_tools_present(self) -> None:
        names = {t["name"] for t in _build_tool_defs()}
        for expected in ("list_sources", "list_transforms", "list_sinks", "get_plugin_schema", "get_expression_grammar"):
            assert expected in names, f"Discovery tool '{expected}' missing"

    def test_mutation_tools_present(self) -> None:
        names = {t["name"] for t in _build_tool_defs()}
        for expected in ("set_source", "upsert_node", "upsert_edge", "set_output", "set_pipeline"):
            assert expected in names, f"Mutation tool '{expected}' missing"

    def test_session_tools_present(self) -> None:
        names = {t["name"] for t in _build_tool_defs()}
        for expected in ("new_session", "save_session", "load_session", "list_sessions", "generate_yaml", "delete_session"):
            assert expected in names, f"Session tool '{expected}' missing"

    def test_get_plugin_assistance_tool_registered(self) -> None:
        names = {t["name"] for t in _build_tool_defs()}
        assert "get_plugin_assistance" in names

    def test_blob_and_secret_tools_excluded(self) -> None:
        names = {t["name"] for t in _build_tool_defs()}
        for excluded in (
            "list_blobs",
            "set_source_from_blob",
            "get_blob_metadata",
            "list_secret_refs",
            "validate_secret_ref",
            "wire_secret_ref",
        ):
            assert excluded not in names, f"Blob/secret tool '{excluded}' should be excluded"

    def test_session_tool_definitions_have_closed_roots(self) -> None:
        """The hand-written MCP session tools advertise a closed root object."""
        from elspeth.composer_mcp.server import _SESSION_TOOL_DEFS

        assert len(_SESSION_TOOL_DEFS) == 6
        for definition in _SESSION_TOOL_DEFS:
            parameters = definition["parameters"]
            assert parameters["type"] == "object", definition["name"]
            assert "additionalProperties" in parameters, definition["name"]
            assert parameters["additionalProperties"] is False, definition["name"]


@pytest.mark.asyncio
@pytest.mark.parametrize("credential_shaped", [False, True])
async def test_mcp_refuses_blob_substring_target_at_schema_admission(tmp_path: Path, credential_shaped: bool) -> None:
    from mcp.types import CallToolRequest, CallToolRequestParams, CallToolResult, TextContent

    server = create_server(_mock_catalog(), tmp_path, runtime_preflight=None, runtime_preflight_settings_hash=None)

    async def call(name: str, arguments: dict[str, Any]) -> CallToolResult:
        request = CallToolRequest(method="tools/call", params=CallToolRequestParams(name=name, arguments=arguments))
        result = (await server.request_handlers[CallToolRequest](request)).root
        assert isinstance(result, CallToolResult)
        return result

    before = await call("get_pipeline_state", {})
    assert not before.isError
    candidate = "sk-" + "a" * 24 if credential_shaped else "original"
    denied = await call(
        "change_substring",
        {
            "target": {"kind": "blob", "blob_id": "old-file"},
            "expected_sha256": "a" * 64,
            "expected_state_id": "state",
            "edits": [{"old": candidate, "replacement": "replacement", "replace_all": False}],
        },
    )

    assert denied.isError
    assert len(denied.content) == 1
    content = denied.content[0]
    assert isinstance(content, TextContent)
    if credential_shaped:
        assert content.text == CREDENTIAL_REFUSAL_DETAIL
    else:
        body = json.loads(content.text)
        assert body["success"] is False and body["error_code"] == "schema_validation"
        assert body["error"] == "Tool 'change_substring' arguments do not match the declared schema."
    assert candidate not in content.text
    assert await call("get_pipeline_state", {}) == before


class TestDispatchTool:
    @pytest.mark.asyncio
    async def test_list_sessions_preserves_mcp_envelope_bytes(self, scratch_dir: Path) -> None:
        from mcp.types import CallToolRequest, CallToolRequestParams, CallToolResult, TextContent

        manager = SessionManager(scratch_dir)
        _, later = manager.new_session(name="Second")
        _, earlier = manager.new_session(name="First")
        manager.save("bbbbbbbbbbbb", later.with_metadata({"description": "Version two"}))
        path = manager.save("aaaaaaaaaaaa", earlier)
        (scratch_dir / "not-a-session.json").write_bytes(path.read_bytes())
        (scratch_dir / "000000000000.json").mkdir()  # A matching path that cannot be read as a file.
        server = create_server(_mock_catalog(), scratch_dir, runtime_preflight=None, runtime_preflight_settings_hash=None)
        request = CallToolRequest(method="tools/call", params=CallToolRequestParams(name="list_sessions", arguments={}))

        result = (await server.request_handlers[CallToolRequest](request)).root

        assert isinstance(result, CallToolResult)
        assert not result.isError
        assert len(result.content) == 1
        content = result.content[0]
        assert isinstance(content, TextContent)
        assert (
            content.text.encode("utf-8")
            == b"""{
  "success": true,
  "data": {
    "sessions": [
      {
        "session_id": "aaaaaaaaaaaa",
        "name": "First",
        "version": 1
      },
      {
        "session_id": "bbbbbbbbbbbb",
        "name": "Second",
        "version": 2
      }
    ]
  },
  "state": {
    "version": 1,
    "metadata": {
      "name": "Untitled Pipeline",
      "description": ""
    },
    "sources": {},
    "nodes": [],
    "edges": [],
    "outputs": []
  }
}"""
        )

    @pytest.mark.asyncio
    async def test_live_session_manager_token_authorizes_save_after_mutation(self, scratch_dir: Path) -> None:
        recorder = MagicMock(spec_set=ComposerToolRecorder)
        server = create_server(
            _mock_catalog(), scratch_dir, recorder=recorder, runtime_preflight=None, runtime_preflight_settings_hash=None
        )
        created = await _call_handler(server.request_handlers, "new_session", {"name": "CAS"})  # type: ignore[misc]
        created_payload = json.loads(created.root.content[0].text)
        session_id = created_payload["data"]["session_id"]
        assert "token" not in created_payload["data"]

        mutated = await _call_handler(  # type: ignore[misc]
            server.request_handlers,
            "set_metadata",
            {
                "patch": {"name": "CAS updated"},
            },
        )
        assert json.loads(mutated.root.content[0].text)["success"] is True

        saved = await _call_handler(server.request_handlers, "save_session", {"session_id": session_id})  # type: ignore[misc]
        saved_payload = json.loads(saved.root.content[0].text)
        assert saved_payload["success"] is True
        assert "token" not in saved_payload["data"]

        mutated_again = await _call_handler(  # type: ignore[misc]
            server.request_handlers,
            "set_metadata",
            {
                "patch": {"description": "second mutation"},
            },
        )
        assert json.loads(mutated_again.root.content[0].text)["success"] is True

        saved_again = await _call_handler(server.request_handlers, "save_session", {"session_id": session_id})  # type: ignore[misc]
        saved_again_payload = json.loads(saved_again.root.content[0].text)
        assert saved_again_payload["success"] is True
        assert "token" not in saved_again_payload["data"]

        for call in recorder.record.call_args_list:
            invocation = call.args[0]
            if invocation.result_canonical is not None:
                assert "token" not in json.loads(invocation.result_canonical).get("data", {})

        durable = SessionManager(scratch_dir).load(session_id)
        assert durable.metadata.name == "CAS updated"
        assert durable.metadata.description == "second mutation"
        assert durable.version == 3

    @pytest.mark.asyncio
    async def test_live_save_to_non_active_session_conflicts_and_preserves_sessions(self, scratch_dir: Path) -> None:
        server = create_server(_mock_catalog(), scratch_dir, runtime_preflight=None, runtime_preflight_settings_hash=None)
        created_a = await _call_handler(server.request_handlers, "new_session", {"name": "A"})  # type: ignore[misc]
        session_a = json.loads(created_a.root.content[0].text)["data"]["session_id"]
        created_b = await _call_handler(server.request_handlers, "new_session", {"name": "B"})  # type: ignore[misc]
        session_b = json.loads(created_b.root.content[0].text)["data"]["session_id"]
        path_a = scratch_dir / f"{session_a}.json"
        path_b = scratch_dir / f"{session_b}.json"
        original_a = path_a.read_bytes()
        original_b = path_b.read_bytes()

        await _call_handler(  # type: ignore[misc]
            server.request_handlers,
            "set_source",
            {
                "plugin": "csv",
                "on_success": "source_out",
                "options": {"path": "/data/blobs/input.csv", "schema": {"mode": "observed"}},
                "on_validation_failure": "discard",
            },
        )

        rejected = await _call_handler(server.request_handlers, "save_session", {"session_id": session_a})  # type: ignore[misc]

        assert rejected.root.isError is True
        assert path_a.read_bytes() == original_a
        assert path_b.read_bytes() == original_b

    @pytest.mark.asyncio
    async def test_delete_clears_active_checkout_authority(self, scratch_dir: Path) -> None:
        server = create_server(_mock_catalog(), scratch_dir, runtime_preflight=None, runtime_preflight_settings_hash=None)
        created = await _call_handler(server.request_handlers, "new_session", {"name": "deleted"})  # type: ignore[misc]
        created_payload = json.loads(created.root.content[0].text)
        session_id = created_payload["data"]["session_id"]
        original = CompositionState.from_dict(created_payload["state"])

        deleted = await _call_handler(server.request_handlers, "delete_session", {"session_id": session_id})  # type: ignore[misc]
        assert json.loads(deleted.root.content[0].text)["success"] is True

        # Recreate the same durable bytes externally. A retained pre-delete
        # checkout token would now compare equal and incorrectly regain write
        # authority; the live server must have cleared it after the tombstone.
        path = SessionManager(scratch_dir).save(session_id, original)
        recreated = path.read_bytes()

        await _call_handler(  # type: ignore[misc]
            server.request_handlers,
            "set_source",
            {
                "plugin": "csv",
                "on_success": "source_out",
                "options": {"path": "/data/blobs/input.csv", "schema": {"mode": "observed"}},
                "on_validation_failure": "discard",
            },
        )
        rejected = await _call_handler(server.request_handlers, "save_session", {"session_id": session_id})  # type: ignore[misc]

        assert rejected.root.isError is True
        assert path.read_bytes() == recreated

    @pytest.mark.asyncio
    async def test_delete_clears_active_authority_when_tombstone_recording_raises(
        self,
        scratch_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from elspeth.composer_mcp.audit import JsonlEventRecorder, events_sidecar_path
        from elspeth.contracts.composer_audit import ComposerToolInvocation

        original_record = JsonlEventRecorder.record
        delete_attempts = 0

        def record_then_fail_delete(
            recorder: JsonlEventRecorder,
            invocation: ComposerToolInvocation,
        ) -> None:
            nonlocal delete_attempts
            original_record(recorder, invocation)
            if invocation.tool_name == "delete_session":
                delete_attempts += 1
                raise RuntimeError("delete tombstone recorder failure")

        monkeypatch.setattr(JsonlEventRecorder, "record", record_then_fail_delete)
        server = create_server(_mock_catalog(), scratch_dir, runtime_preflight=None, runtime_preflight_settings_hash=None)
        created = await _call_handler(server.request_handlers, "new_session", {"name": "deleted"})  # type: ignore[misc]
        created_payload = json.loads(created.root.content[0].text)
        session_id = created_payload["data"]["session_id"]
        path = scratch_dir / f"{session_id}.json"
        original_bytes = path.read_bytes()
        sidecar = events_sidecar_path(scratch_dir, session_id)

        delete_error = await _call_handler(server.request_handlers, "delete_session", {"session_id": session_id})  # type: ignore[misc]

        assert delete_error.root.isError is True
        assert delete_attempts == 1
        assert not path.exists()
        tombstone_audit = sidecar.read_bytes()

        # Recreate the deleted session with byte-identical durable state. The
        # failed audit must not retain either its scope or its old CAS evidence.
        path.write_bytes(original_bytes)
        await _call_handler(  # type: ignore[misc]
            server.request_handlers,
            "set_source",
            {
                "plugin": "csv",
                "on_success": "source_out",
                "options": {"path": "/data/blobs/input.csv", "schema": {"mode": "observed"}},
                "on_validation_failure": "discard",
            },
        )
        save_error = await _call_handler(server.request_handlers, "save_session", {"session_id": session_id})  # type: ignore[misc]

        assert save_error.root.isError is True
        assert path.read_bytes() == original_bytes
        assert sidecar.read_bytes() == tombstone_audit

    def test_dispatch_constructs_explicit_trained_operator_policy(self, scratch_dir: Path) -> None:
        from elspeth.web.catalog.policy_view import PolicyCatalogView
        from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot

        catalog = _mock_catalog()
        real_snapshot_builder = PluginAvailabilitySnapshot.for_trained_operator
        real_view_builder = PolicyCatalogView.for_trained_operator
        with (
            patch.object(
                PluginAvailabilitySnapshot,
                "for_trained_operator",
                side_effect=real_snapshot_builder,
            ) as snapshot_builder,
            patch.object(PolicyCatalogView, "for_trained_operator", side_effect=real_view_builder) as view_builder,
        ):
            result = _dispatch_tool("list_sources", {}, _empty_state(), catalog, scratch_dir)

        assert result["success"] is True
        snapshot_builder.assert_called_once_with(catalog)
        view_builder.assert_called_once()

    """Tests for _dispatch_tool() dispatch logic."""

    @pytest.fixture()
    def scratch_dir(self, tmp_path: Path) -> Path:
        d = tmp_path / "scratch"
        d.mkdir()
        return d

    def test_list_sources_returns_success(self, scratch_dir: Path) -> None:
        result = _dispatch_tool(
            "list_sources",
            {},
            _empty_state(),
            _mock_catalog(),
            scratch_dir,
        )
        assert result["success"] is True

    def test_session_tool_arguments_use_the_shared_credential_guard(self, scratch_dir: Path) -> None:
        candidate = "sk-" + "a" * 24
        session_manager, session_checkout_ref = _session_authority(scratch_dir)

        with pytest.raises(CredentialMaterialRefused) as caught:
            _dispatch_tool(
                "new_session",
                {"name": candidate},
                _empty_state(),
                _mock_catalog(),
                scratch_dir,
                session_manager=session_manager,
                session_checkout_ref=session_checkout_ref,
            )

        assert caught.value.surface == "composer_mcp_tool_arguments"
        assert candidate not in repr(caught.value.to_payload())

    def test_the_held_state_is_not_rescanned_before_mcp_dispatch(self, scratch_dir: Path) -> None:
        # The graph is the session's own data: credential admission runs where text arrives
        # (the tool arguments), not again on the held state at every dispatch.
        held = CompositionState(
            source=None,
            nodes=(),
            edges=(),
            outputs=(),
            metadata=PipelineMetadata(name="sk-" + "b" * 24),
            version=1,
        )

        result = _dispatch_tool("list_sources", {}, held, _mock_catalog(), scratch_dir)

        assert result["success"] is True

    def test_set_source_path_without_configured_authority_fails_closed(self, scratch_dir: Path) -> None:
        # set_source is promoted to a type-driven manifest entry
        # (SetSourceArgumentsModel) with extra="forbid" — the LLM-supplied
        # argument set MUST include all four required fields.  Prior to
        # promotion this test omitted on_validation_failure and relied on
        # the handler defaulting it via .get(); that path is gone.
        state, catalog = _empty_state(), _mock_catalog()
        before = state.to_dict()
        snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
        standing = PolicyCatalogView.for_trained_operator(catalog, snapshot).validate_composition_state(state).validation
        assert standing.errors
        result = _dispatch_tool(
            "set_source",
            {
                "plugin": "csv",
                "on_success": "node_1",
                "options": {"path": "/data/blobs/input.csv", "schema": {"mode": "observed"}},
                "on_validation_failure": "discard",
            },
            state,
            catalog,
            scratch_dir,
        )
        assert result["success"] is False
        assert result["state"] == before and result["version"] == state.version
        assert state.to_dict() == before
        entry = result["validation"]["errors"][0]
        assert (entry["component"], entry["error_code"], entry["rejected_component"]) == (
            "rejected_mutation",
            "source_path_policy_invalid",
            "source",
        )
        assert "configured data root" in entry["message"]
        assert "blob" not in entry["message"]
        assert result["validation"]["errors"][1:] == [item.to_dict() for item in standing.errors]
        assert result["validation"]["warnings"] == [item.to_dict() for item in standing.warnings]
        assert result["validation"]["suggestions"] == [item.to_dict() for item in standing.suggestions]
        assert "/data/blobs/input.csv" not in entry["message"]
        assert "data" not in result

    def test_set_output_requires_explicit_collision_policy(self, scratch_dir: Path) -> None:
        result = _dispatch_tool(
            "set_output",
            {
                "sink_name": "main",
                "plugin": "csv",
                "options": {"path": "outputs/out.csv", "schema": {"mode": "observed"}, "mode": "write"},
                "on_write_failure": "discard",
            },
            _empty_state(),
            _mock_catalog(),
            scratch_dir,
            mcp_root_authority=McpConfiguredRootAuthority(scratch_dir / "data"),
        )

        assert result["success"] is False
        lead = result["validation"]["errors"][0]
        assert lead["error_code"] == "file_sink_write_policy_invalid" and "collision_policy" in lead["message"]
        assert result["state"] == _empty_state().to_dict()

    def test_set_output_accepts_explicit_collision_policy(self, scratch_dir: Path) -> None:
        result = _dispatch_tool(
            "set_output",
            {
                "sink_name": "main",
                "plugin": "csv",
                "options": {
                    "path": "outputs/out.csv",
                    "schema": {"mode": "observed"},
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
                "on_write_failure": "discard",
            },
            _empty_state(),
            _mock_catalog(),
            scratch_dir,
            mcp_root_authority=McpConfiguredRootAuthority(scratch_dir / "data"),
        )

        assert result["success"] is True
        assert result["state"]["outputs"][0]["options"]["collision_policy"] == "auto_increment"

    def test_patch_output_options_cannot_remove_collision_policy(self, scratch_dir: Path) -> None:
        state = CompositionState(
            source=None,
            nodes=(),
            edges=(),
            outputs=(
                OutputSpec(
                    name="main",
                    plugin="csv",
                    options={
                        "path": "outputs/out.csv",
                        "schema": {"mode": "observed"},
                        "mode": "write",
                        "collision_policy": "auto_increment",
                    },
                    on_write_failure="discard",
                ),
            ),
            metadata=PipelineMetadata(),
            version=1,
        )

        result = _dispatch_tool(
            "patch_output_options",
            {"sink_name": "main", "patch": {"collision_policy": None}},
            state,
            _mock_catalog(),
            scratch_dir,
            mcp_root_authority=McpConfiguredRootAuthority(scratch_dir / "data"),
        )

        assert result["success"] is False
        lead = result["validation"]["errors"][0]
        assert lead["error_code"] == "file_sink_write_policy_invalid" and "collision_policy" in lead["message"]
        assert result["state"] == state.to_dict()

    def test_set_pipeline_requires_explicit_output_collision_policy(self, scratch_dir: Path) -> None:
        result = _dispatch_tool(
            "set_pipeline",
            {
                "source": {
                    "plugin": "csv",
                    "on_success": "main",
                    "options": {"path": "input.csv", "schema": {"mode": "observed"}},
                    "on_validation_failure": "discard",
                },
                "nodes": [],
                "edges": [],
                "outputs": [
                    {
                        "sink_name": "main",
                        "plugin": "json",
                        "options": {"path": "outputs/out.json", "schema": {"mode": "observed"}, "mode": "write"},
                        "on_write_failure": "discard",
                    }
                ],
            },
            _empty_state(),
            _mock_catalog(),
            scratch_dir,
            mcp_root_authority=McpConfiguredRootAuthority(scratch_dir / "data"),
        )

        assert result["success"] is False
        lead = result["validation"]["errors"][0]
        assert (lead["error_code"], lead["rejected_component"]) == ("file_sink_write_policy_invalid", "output:main")
        assert "Output 'main'" in lead["message"] and "collision_policy" in lead["message"]

    def test_new_session_returns_session_id(self, scratch_dir: Path) -> None:
        session_manager, session_checkout_ref = _session_authority(scratch_dir)
        result = _dispatch_tool(
            "new_session",
            {},
            _empty_state(),
            _mock_catalog(),
            scratch_dir,
            session_manager=session_manager,
            session_checkout_ref=session_checkout_ref,
        )
        assert result["success"] is True
        assert "session_id" in result["data"]

    def test_save_and_load_round_trip(self, scratch_dir: Path) -> None:
        session_manager, session_checkout_ref = _session_authority(scratch_dir)
        # Create a session first
        new_result = _dispatch_tool(
            "new_session",
            {},
            _empty_state(),
            _mock_catalog(),
            scratch_dir,
            session_manager=session_manager,
            session_checkout_ref=session_checkout_ref,
        )
        session_id = new_result["data"]["session_id"]

        # Modify state with a path-free composer tool. Raw local source paths
        # are intentionally unavailable to this unscoped direct dispatcher.
        modified = _dispatch_tool(
            "set_metadata",
            {"patch": {"name": "Round Trip"}},
            _empty_state(),
            _mock_catalog(),
            scratch_dir,
        )
        modified_state = CompositionState.from_dict(modified["state"])

        # Save the modified state
        save_result = _dispatch_tool(
            "save_session",
            {"session_id": session_id},
            modified_state,
            _mock_catalog(),
            scratch_dir,
            session_manager=session_manager,
            session_checkout_ref=session_checkout_ref,
        )
        assert save_result["success"] is True

        # Load it back
        load_result = _dispatch_tool(
            "load_session",
            {"session_id": session_id},
            _empty_state(),
            _mock_catalog(),
            scratch_dir,
            session_manager=session_manager,
            session_checkout_ref=session_checkout_ref,
        )
        assert load_result["success"] is True
        assert load_result["state"]["metadata"]["name"] == "Round Trip"

    def test_delete_missing_session_before_scratch_exists_returns_not_found(self, tmp_path: Path) -> None:
        scratch_dir = tmp_path / "scratch"
        session_id = "0" * 12
        session_manager, session_checkout_ref = _session_authority(scratch_dir)

        result = _dispatch_tool(
            "delete_session",
            {"session_id": session_id},
            _empty_state(),
            _mock_catalog(),
            scratch_dir,
            session_manager=session_manager,
            session_checkout_ref=session_checkout_ref,
        )

        assert result["success"] is False
        assert result["error"] == f"Session not found: {session_id}"
        assert result["state"] == _empty_state().to_dict()

    def test_generate_yaml_returns_string_for_valid_state(self, scratch_dir: Path) -> None:
        result = _dispatch_session_once(
            "generate_yaml",
            {},
            _valid_state_with_no_edge_contracts(),
            scratch_dir,
        )
        assert result["success"] is True
        assert isinstance(result["data"], str)

    def test_local_trained_operator_generate_yaml_keeps_raw_profile_behavior_without_registry(
        self,
        scratch_dir: Path,
    ) -> None:
        state = CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="llm_in",
                options={"path": "/data/in.csv", "schema": {"mode": "observed"}},
                on_validation_failure="discard",
            ),
            nodes=(
                NodeSpec(
                    id="summarize",
                    node_type="transform",
                    plugin="llm",
                    input="llm_in",
                    on_success="main",
                    on_error="discard",
                    options={
                        "profile": "operator-owned-alias",
                        "system_prompt": "You summarise records in one sentence.",
                        "prompt_template": "Summarise {{ row }}",
                        "schema": {"mode": "observed"},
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
                    name="main",
                    plugin="json",
                    options={
                        "path": "outputs/out.jsonl",
                        "schema": {"mode": "observed"},
                        "mode": "write",
                        "collision_policy": "auto_increment",
                    },
                    on_write_failure="discard",
                ),
            ),
            metadata=PipelineMetadata(),
            version=1,
        )

        result = _dispatch_session_once("generate_yaml", {}, state, scratch_dir)

        assert result["success"] is True
        assert yaml.safe_load(result["data"])["transforms"][0]["options"]["profile"] == "operator-owned-alias"

    def test_generate_yaml_strips_blob_bound_source_storage_path(self, scratch_dir: Path) -> None:
        storage_path = "/data/blobs/session/98b1357d_input.csv"
        state = CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="main",
                options={
                    "path": storage_path,
                    "blob_ref": "98b1357d-5aab-4fb3-85b4-5ad643912e84",
                    "mode": "bind_source",
                    "schema": {"mode": "observed"},
                },
                on_validation_failure="discard",
            ),
            nodes=(),
            edges=(),
            outputs=(
                OutputSpec(
                    name="main",
                    plugin="csv",
                    options={
                        "path": "outputs/out.csv",
                        "schema": {"mode": "observed"},
                        "mode": "write",
                        "collision_policy": "auto_increment",
                    },
                    on_write_failure="discard",
                ),
            ),
            metadata=PipelineMetadata(),
            version=1,
        )

        result = _dispatch_session_once(
            "generate_yaml",
            {},
            state,
            scratch_dir,
        )

        assert result["success"] is True
        assert storage_path not in result["data"]
        options = yaml.safe_load(result["data"])["sources"]["source"]["options"]
        assert "path" not in options
        assert "blob_ref" not in options
        assert "mode" not in options
        assert options["schema"] == {"mode": "observed"}

    def test_generate_yaml_projects_adjacent_state_through_public_boundary(self, scratch_dir: Path) -> None:
        """The MCP result's adjacent state must be as public as its YAML data."""
        private_values = {
            "/private/blob-backed.csv",
            "/private/explicit-null.csv",
            "/private/path-only.csv",
            "/private/nested.csv",
            "/private/source-index",
            "/private/vector-index",
            "/private/node-input.csv",
            "/private/blob-output.csv",
            "/private/null-output.csv",
            "/private/output.csv",
            "98b1357d-5aab-4fb3-85b4-5ad643912e84",
            "20b944e3-fd46-434f-b9a2-4fb508db30f0",
            "30b944e3-fd46-434f-b9a2-4fb508db30f0",
        }
        state = CompositionState(
            sources={
                "blob_backed": SourceSpec(
                    plugin="csv",
                    on_success="blob_out",
                    options={
                        "path": "/private/blob-backed.csv",
                        "blob_ref": "98b1357d-5aab-4fb3-85b4-5ad643912e84",
                        "mode": "bind_source",
                        "schema": {"mode": "observed"},
                    },
                    on_validation_failure="discard",
                ),
                "explicit_null": SourceSpec(
                    plugin="csv",
                    on_success="null_out",
                    options={
                        "path": "/private/explicit-null.csv",
                        "blob_ref": None,
                        "schema": {"mode": "observed"},
                    },
                    on_validation_failure="discard",
                ),
                "path_only": SourceSpec(
                    plugin="csv",
                    on_success="pass_in",
                    options={
                        "file": "/private/path-only.csv",
                        SOURCE_AUTHORING_KEY: {
                            "path": "/private/nested.csv",
                            "blob_ref": "20b944e3-fd46-434f-b9a2-4fb508db30f0",
                        },
                        "custody": {
                            "persist_directory": "/private/source-index",
                            "blob_id": "30b944e3-fd46-434f-b9a2-4fb508db30f0",
                        },
                        "schema": {"mode": "observed"},
                    },
                    on_validation_failure="discard",
                ),
            },
            nodes=(
                NodeSpec(
                    id="pass",
                    node_type="transform",
                    plugin="llm",
                    input="pass_in",
                    on_success="main",
                    on_error="discard",
                    options={
                        "profile": "operator-owned-alias",
                        "system_prompt": "You describe the looked-up file reference in one sentence.",
                        "prompt_template": "{{ lookup.path }} {{ lookup.file }} {{ lookup.mode }}",
                        "lookup": {
                            "path": "north",
                            "file": "case.txt",
                            "mode": "bind_source",
                            "safe": "kept",
                        },
                        "provider_config": {
                            "persist_directory": "/private/vector-index",
                            "nested": {"path": "/private/node-input.csv"},
                        },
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
                    name="blob_out",
                    plugin="csv",
                    options={
                        "path": "/private/blob-output.csv",
                        "mode": "write",
                        "collision_policy": "auto_increment",
                    },
                    on_write_failure="discard",
                ),
                OutputSpec(
                    name="null_out",
                    plugin="csv",
                    options={
                        "path": "/private/null-output.csv",
                        "mode": "write",
                        "collision_policy": "auto_increment",
                    },
                    on_write_failure="discard",
                ),
                OutputSpec(
                    name="main",
                    plugin="csv",
                    options={
                        "path": "/private/output.csv",
                        "schema": {"mode": "observed"},
                        "mode": "write",
                        "collision_policy": "auto_increment",
                    },
                    on_write_failure="discard",
                ),
            ),
            metadata=PipelineMetadata(),
            version=1,
        )

        result = _dispatch_session_once("generate_yaml", {}, state, scratch_dir)
        serialized = yaml.safe_dump(result)

        assert result["success"] is True, result
        assert all(value not in serialized for value in private_values)
        assert "blob_ref" not in serialized
        assert "blob_id" not in serialized
        assert SOURCE_AUTHORING_KEY not in serialized
        assert set(result["state"]["sources"]) == {"blob_backed", "explicit_null", "path_only"}
        assert all(source["plugin"] == "csv" for source in result["state"]["sources"].values())
        expected_lookup = {
            "path": "north",
            "file": "case.txt",
            "mode": "bind_source",
            "safe": "kept",
        }
        assert result["state"]["nodes"][0]["options"]["lookup"] == expected_lookup
        assert yaml.safe_load(result["data"])["transforms"][0]["options"]["lookup"] == expected_lookup

    def test_generate_yaml_rejects_state_missing_file_sink_collision_policy(self, scratch_dir: Path) -> None:
        state = CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="main",
                options={"path": "/data/in.csv", "schema": {"mode": "observed"}},
                on_validation_failure="discard",
            ),
            nodes=(),
            edges=(),
            outputs=(
                OutputSpec(
                    name="main",
                    plugin="json",
                    options={"path": "outputs/out.json", "schema": {"mode": "observed"}},
                    on_write_failure="discard",
                ),
            ),
            metadata=PipelineMetadata(),
            version=1,
        )

        result = _dispatch_session_once(
            "generate_yaml",
            {},
            state,
            scratch_dir,
        )

        assert result["success"] is False
        assert "collision_policy" in result["error"]

    def test_generate_yaml_rejects_invalid_contract_state(self, scratch_dir: Path) -> None:
        result = _dispatch_session_once(
            "generate_yaml",
            {},
            _invalid_contract_state(),
            scratch_dir,
        )

        assert result["success"] is False
        assert "invalid" in result["error"].lower()
        assert result["validation"]["is_valid"] is False
        assert len(result["validation"]["errors"]) >= 1
        assert result["validation"]["edge_contracts"] == [
            {
                "from": "source",
                "to": "t1",
                "producer_guarantees": [],
                "consumer_requires": ["text"],
                "missing_fields": ["text"],
                "satisfied": False,
            }
        ]

    def test_generate_yaml_allows_valid_state_with_no_edge_contracts(self, scratch_dir: Path) -> None:
        result = _dispatch_session_once(
            "generate_yaml",
            {},
            _valid_state_with_no_edge_contracts(),
            scratch_dir,
        )

        assert result["success"] is True
        assert isinstance(result["data"], str)

    def test_generate_yaml_allows_connection_valid_state_without_ui_edges(self, scratch_dir: Path) -> None:
        result = _dispatch_session_once(
            "generate_yaml",
            {},
            _connection_valid_field_mapper_state_without_edges(),
            scratch_dir,
        )

        assert result["success"] is True
        assert "field_mapper" in result["data"]
        assert "body" in result["data"]

    def test_unknown_tool_returns_failure(self, scratch_dir: Path) -> None:
        result = _dispatch_tool(
            "nonexistent_tool",
            {},
            _empty_state(),
            _mock_catalog(),
            scratch_dir,
        )
        assert result["success"] is False


class TestValidationToDictSemanticContracts:
    """Validation payload must surface semantic_contracts for MCP clients.

    Without this, only the legacy edge_contracts field reaches MCP and
    the new plugin-declared semantic layer is invisible to agent
    consumers — which makes the /validate response asymmetric across
    HTTP and MCP surfaces.
    """

    def test_semantic_contracts_in_payload(self) -> None:
        from elspeth.composer_mcp.server import _validation_to_dict
        from tests.unit.web.composer.test_semantic_validator import _wardline_state

        state = _wardline_state(text_separator=" ")
        validation = state.validate()
        payload = _validation_to_dict(validation)

        assert "semantic_contracts" in payload
        assert isinstance(payload["semantic_contracts"], list)
        assert len(payload["semantic_contracts"]) == 1
        contract = payload["semantic_contracts"][0]
        assert contract["from_id"] == "scrape"
        assert contract["to_id"] == "explode"
        assert contract["producer_field"] == "content"
        assert contract["consumer_field"] == "content"
        assert contract["outcome"] == "conflict"
        assert contract["consumer_plugin"] == "line_explode"
        assert contract["producer_plugin"] == "web_scrape"
        assert contract["requirement_code"] == "line_explode.source_field.line_framed_text"
        assert payload == {
            "is_valid": False,
            "errors": [
                {
                    "component": "node:scrape",
                    "message": (
                        "web_scrape.http.abuse_contact has domain 'example.com' — RFC 2606/6761 reserves 'example.com' for "
                        "documentation/test use, so the value is not deliverable to anyone and would ship as a fabricated identity "
                        "in the HTTP header to the scraped host. Set abuse_contact to an operator-supplied or deployment-identity-sourced "
                        "email (see the web_scrape.http rule in pipeline_composer.md)."
                    ),
                    "severity": "high",
                    "error_code": "web_scrape_http_identity_invalid",
                },
                {
                    "component": "node:explode",
                    "message": (
                        "Semantic contract violation: 'scrape' -> 'explode'. Consumer (line_explode) requires field 'content' "
                        "to satisfy line_explode.source_field.line_framed_text, but producer (web_scrape) declares "
                        "content_kind=plain_text, text_framing=compact, value_type=str."
                    ),
                    "severity": "high",
                    "error_code": "semantic_contract_violation",
                    "contract": {"producer": "scrape", "consumer": "explode"},
                },
                {
                    "component": "source",
                    "message": (
                        "Source on_validation_failure references 'quarantine' which is not a configured output — "
                        "validation failures will cause a pipeline build error."
                    ),
                    "severity": "high",
                    "error_code": "quarantine_unknown_output",
                },
            ],
            "warnings": [],
            "suggestions": [],
            "edge_contracts": [
                {
                    "from": "source",
                    "to": "scrape",
                    "producer_guarantees": ["url"],
                    "consumer_requires": ["url"],
                    "missing_fields": [],
                    "satisfied": True,
                }
            ],
            "semantic_contracts": [
                {
                    "from_id": "scrape",
                    "to_id": "explode",
                    "consumer_plugin": "line_explode",
                    "producer_plugin": "web_scrape",
                    "producer_field": "content",
                    "consumer_field": "content",
                    "outcome": "conflict",
                    "requirement_code": "line_explode.source_field.line_framed_text",
                }
            ],
        }

    def test_empty_semantic_contracts_emits_empty_list_not_absent(self) -> None:
        """Surface parity: pre-semantic short-circuits emit [], not absent.

        /validate's pre-semantic short-circuit returns serialize the
        Pydantic default of [] rather than omitting the field; MCP must
        match that surface so clients can treat 'absent' as a clear
        signal of an older server version, not as 'maybe satisfied'.
        """
        from elspeth.composer_mcp.server import _validation_to_dict

        state = _empty_state()
        validation = state.validate()
        payload = _validation_to_dict(validation)

        assert "semantic_contracts" in payload
        assert payload["semantic_contracts"] == []


@pytest.mark.asyncio
async def test_mcp_preview_runtime_preflight_joins_shared_session_inflight() -> None:
    from elspeth.composer_mcp.server import _mcp_preview_runtime_preflight
    from elspeth.web.execution.runtime_preflight import RuntimePreflightCoordinator
    from elspeth.web.execution.schemas import ValidationReadiness, ValidationResult

    coordinator = RuntimePreflightCoordinator()
    state = _valid_state_with_no_edge_contracts()
    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()
    expected = ValidationResult(
        is_valid=True,
        checks=[],
        errors=[],
        readiness=ValidationReadiness(authoring_valid=True, execution_ready=True, completion_ready=True, blockers=[]),
    )

    async def run_preflight(candidate: CompositionState) -> ValidationResult:
        nonlocal calls
        assert candidate is state
        calls += 1
        started.set()
        await release.wait()
        return expected

    first_task = asyncio.create_task(
        _mcp_preview_runtime_preflight(
            state,
            coordinator=coordinator,
            session_scope="session:shared-web-session",
            settings_hash="settings-hash",
            timeout_seconds=1.0,
            run_preflight=run_preflight,
        )
    )
    await started.wait()
    second_task = asyncio.create_task(
        _mcp_preview_runtime_preflight(
            state,
            coordinator=coordinator,
            session_scope="session:shared-web-session",
            settings_hash="settings-hash",
            timeout_seconds=1.0,
            run_preflight=run_preflight,
        )
    )

    await asyncio.sleep(0)
    release.set()
    first, second = await asyncio.gather(first_task, second_task)

    assert first is expected
    assert second is expected
    assert calls == 1


# ---------------------------------------------------------------------------
# Queue fan-in over the composer MCP surface (elspeth-a5b86149d4 /
# elspeth-6421ffa028). tools/list must advertise queue in the closed
# upsert_node node_type enum, and the generic call_tool dispatch must
# persist and retrieve a queue node with no storage migration.
# ---------------------------------------------------------------------------

_QUEUE_UPSERT_ARGS: dict[str, object] = {
    "id": "inbound",
    "node_type": "queue",
    "plugin": None,
    "input": "inbound",
    "on_success": None,
    "on_error": None,
    "options": {"description": "Orders and refunds interleave here"},
}


class TestQueueExposure:
    @pytest.fixture()
    def scratch_dir(self, tmp_path: Path) -> Path:
        d = tmp_path / "scratch"
        d.mkdir()
        return d

    def test_tools_list_advertises_queue_node_type(self) -> None:
        upsert = next(t for t in _build_tool_defs() if t["name"] == "upsert_node")
        enum = upsert["parameters"]["properties"]["node_type"]["enum"]
        assert "queue" in enum

    def test_call_tool_persists_and_retrieves_queue_node(self, scratch_dir: Path) -> None:
        result = _dispatch_tool(
            "upsert_node",
            dict(_QUEUE_UPSERT_ARGS),
            _empty_state(),
            _mock_catalog(),
            scratch_dir,
        )
        assert result["success"] is True, result.get("error")
        nodes = result["state"]["nodes"]
        queue = next(n for n in nodes if n["id"] == "inbound")
        assert queue["node_type"] == "queue"
        assert queue["input"] == "inbound"
        assert queue["plugin"] is None
        assert queue["options"] == {"description": "Orders and refunds interleave here"}

    def test_call_tool_rejects_malformed_queue_atomically(self, scratch_dir: Path) -> None:
        state = _empty_state()
        result = _dispatch_tool(
            "upsert_node",
            {**_QUEUE_UPSERT_ARGS, "input": "elsewhere"},
            state,
            _mock_catalog(),
            scratch_dir,
        )
        assert result["success"] is False
        assert result["state"] == state.to_dict()


class TestRowUnionExposure:
    def test_tools_list_uses_generic_upsert_for_row_union(self) -> None:
        definitions = _build_tool_defs()
        assert all(tool["name"] != "upsert_row_union" for tool in definitions)
        upsert = next(tool for tool in definitions if tool["name"] == "upsert_node")
        assert "row_union" in upsert["parameters"]["properties"]["node_type"]["enum"]
        assert upsert["parameters"]["properties"]["timeout_seconds"]["exclusiveMinimum"] == 0


_STDIO_SOURCE_ARGS = {
    "plugin": "null",
    "on_success": "main",
    "options": {"schema": {"mode": "observed"}},
    "on_validation_failure": "discard",
}


def _stdio_output_args(path: str) -> dict[str, Any]:
    return {
        "sink_name": "main",
        "plugin": "csv",
        "options": {
            "path": path,
            "schema": {"mode": "observed"},
            "mode": "write",
            "collision_policy": "auto_increment",
        },
        "on_write_failure": "discard",
    }


class TestStdioServerConstruction:
    """The construction ``run_server`` actually uses must run stage 2.

    These drive ``_build_stdio_server`` rather than a parallel test-only
    wiring: if the runtime preflight is ever dropped from the stdio
    construction again, ``runtime_preflight`` comes back null here.
    """

    @pytest.fixture()
    def data_dir(self, tmp_path: Path) -> Path:
        d = tmp_path / "data"
        d.mkdir()
        return d

    async def _preview_with_sink_path(self, tmp_path: Path, data_dir: Path, label: str, path: str) -> dict[str, Any]:
        from elspeth.web.dependencies import create_catalog_service

        scratch = tmp_path / f"scratch-{label}"
        scratch.mkdir()
        server = _build_stdio_server(create_catalog_service(), scratch, data_dir)
        handlers = server.request_handlers
        for tool, arguments in (("set_source", _STDIO_SOURCE_ARGS), ("set_output", _stdio_output_args(path))):
            mutated = await _call_handler(handlers, tool, arguments)  # type: ignore[misc]
            assert json.loads(mutated.root.content[0].text)["success"] is True, f"{tool} failed"
        preview = await _call_handler(handlers, "preview_pipeline", {})  # type: ignore[misc]
        payload = json.loads(preview.root.content[0].text)
        assert payload["success"] is True
        # The whole envelope: ``runtime_preflight`` is an envelope field, not
        # a key under ``data`` (elspeth-e405ad7cd2, F9).
        assert "runtime_preflight" not in payload["data"]
        return payload

    @pytest.mark.asyncio
    async def test_stdio_construction_publishes_valid_pipeline_with_runtime_preflight(
        self,
        tmp_path: Path,
        data_dir: Path,
    ) -> None:
        """Green control: the stdio data_dir wiring must not reject legitimate pipelines."""
        envelope = await self._preview_with_sink_path(tmp_path, data_dir, "green", "outputs/out.csv")

        preflight = envelope.get("runtime_preflight")
        assert preflight is not None, "stage 2 never ran — the stdio construction dropped the preflight"
        assert preflight["is_valid"] is True
        assert envelope["data"]["preview_is_valid"] is True
        # The costly checks are asserted present-and-passed rather than
        # inferred from an absence of failures: a stub preflight returning an
        # empty check list would otherwise satisfy every assertion above.
        passed = {check["name"] for check in preflight["checks"] if check["passed"]}
        assert {"path_allowlist", "plugin_instantiation", "graph_structure", "schema_compatibility"} <= passed

    @pytest.mark.asyncio
    async def test_stdio_runtime_preflight_uses_bounded_worker_pool(
        self,
        tmp_path: Path,
        data_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Stdio preflight must not bypass the bounded sync-worker bridge."""
        from elspeth.composer_mcp import server as server_module

        calls: list[Any] = []

        async def recording_worker(func: Any, *args: object, **kwargs: object) -> Any:
            calls.append(func)
            return func(*args, **kwargs)

        async def reject_default_executor(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("stdio runtime preflight bypassed run_sync_in_worker")

        monkeypatch.setattr(server_module, "run_sync_in_worker", recording_worker)
        monkeypatch.setattr(asyncio, "to_thread", reject_default_executor)

        envelope = await self._preview_with_sink_path(tmp_path, data_dir, "bounded-worker", "outputs/out.csv")

        assert calls == [server_module.validate_pipeline]
        assert envelope["runtime_preflight"]["is_valid"] is True

    @pytest.mark.parametrize(
        ("label", "sink_path"),
        [("traversal", "outputs/../../evil.csv"), ("absolute", "/etc/elspeth-evil.csv")],
    )
    @pytest.mark.asyncio
    async def test_stdio_construction_refuses_escaping_output_at_admission(
        self,
        tmp_path: Path,
        data_dir: Path,
        label: str,
        sink_path: str,
    ) -> None:
        """The shipped construction must refuse escaped paths before mutation."""
        from elspeth.web.dependencies import create_catalog_service

        scratch = tmp_path / f"scratch-{label}"
        scratch.mkdir()
        server = _build_stdio_server(create_catalog_service(), scratch, data_dir)
        handlers = server.request_handlers
        source = await _call_handler(handlers, "set_source", _STDIO_SOURCE_ARGS)
        assert json.loads(source.root.content[0].text)["success"] is True
        before = await _call_handler(handlers, "get_pipeline_state", {})
        response = await _call_handler(handlers, "set_output", _stdio_output_args(sink_path))
        envelope = json.loads(response.root.content[0].text)
        assert envelope["success"] is False
        assert envelope["validation"]["errors"][0]["error_code"] == "sink_path_policy_invalid"
        assert envelope["affected_nodes"] == []
        after = await _call_handler(handlers, "get_pipeline_state", {})
        assert json.loads(after.root.content[0].text) == json.loads(before.root.content[0].text)

    def test_create_server_requires_an_explicit_runtime_preflight(self, tmp_path: Path) -> None:
        """Re-adding the silent default is itself the mutation being caught."""
        import elspeth.composer_mcp as composer_mcp_package

        with pytest.raises(TypeError):
            create_server(_mock_catalog(), tmp_path)  # type: ignore[call-arg]
        # The package re-export forwards *args/**kwargs; the guard must not be
        # laundered by the passthrough.
        with pytest.raises(TypeError):
            composer_mcp_package.create_server(_mock_catalog(), tmp_path)

    def _main_run_server_args(self, monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> list[tuple[Path, Path]]:
        from elspeth.composer_mcp import server as server_module

        received: list[tuple[Path, Path]] = []

        async def capture_run_server(catalog: CatalogService, scratch_dir: Path, data_dir: Path) -> None:
            received.append((scratch_dir, data_dir))

        monkeypatch.setattr(server_module, "run_server", capture_run_server)
        monkeypatch.setattr("elspeth.web.dependencies.create_catalog_service", _mock_catalog)
        monkeypatch.setattr("sys.argv", ["elspeth-composer", *argv])
        args = server_module._parse_arguments()
        import asyncio

        asyncio.run(server_module.run_server(_mock_catalog(), args.scratch_dir, args.data_dir))
        return received

    def test_main_threads_data_dir_into_run_server(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """--data-dir must reach the preflight, not merely be parsed."""
        received = self._main_run_server_args(monkeypatch, ["--scratch-dir", str(tmp_path / "s"), "--data-dir", str(tmp_path / "d")])

        assert received == [(tmp_path / "s", tmp_path / "d")]

    def test_main_defaults_data_dir_to_web_parity(self, monkeypatch: pytest.MonkeyPatch) -> None:
        received = self._main_run_server_args(monkeypatch, [])

        assert [data_dir for _scratch, data_dir in received] == [Path("data")]
