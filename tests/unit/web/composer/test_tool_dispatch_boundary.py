"""Dispatcher boundary regressions for LLM-supplied tool calls."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.catalog.protocol import CatalogService
from elspeth.web.catalog.schemas import PluginSchemaInfo, PluginSummary
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer.tools import _dispatch as dispatch_module
from elspeth.web.composer.tools._common import ToolContext, ToolResult
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from tests.helpers.composer_tool_calls import replace_raw_handler


def _empty_state() -> CompositionState:
    return CompositionState(
        source=None,
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def _catalog() -> MagicMock:
    catalog = MagicMock(spec=CatalogService)
    catalog.list_sources.return_value = [
        PluginSummary(name="csv", description="CSV file source", plugin_type="source", config_fields=[]),
    ]
    catalog.list_transforms.return_value = []
    catalog.list_sinks.return_value = []
    catalog.get_schema.return_value = PluginSchemaInfo(
        name="csv",
        plugin_type="source",
        description="CSV file source",
        json_schema={"title": "CsvSourceConfig", "properties": {"path": {"type": "string"}}},
        knob_schema={"fields": []},
    )
    return catalog


def execute_tool(
    tool_name: str,
    arguments: dict[str, Any],
    state: CompositionState,
    catalog: CatalogService,
    **kwargs: Any,
) -> ToolResult:
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    return dispatch_module.execute_tool(
        tool_name,
        arguments,
        state,
        PolicyCatalogView.for_trained_operator(catalog, snapshot),
        plugin_snapshot=snapshot,
        **kwargs,
    )


def test_execute_tool_rejects_extra_top_level_arguments_before_handler() -> None:
    result = execute_tool(
        "get_pipeline_state",
        {"component": "source", "leaked_value": "sk-test-secret"},
        _empty_state(),
        _catalog(),
        tool_arguments_hash="0" * 64,
        validate_arguments=True,
    )

    assert result.success is False
    assert "Invalid arguments for tool 'get_pipeline_state'" in result.validation.errors[0].message
    assert "unsupported" in result.validation.errors[0].message
    assert "sk-test-secret" not in result.validation.errors[0].message


def test_execute_tool_rejects_extra_arguments_without_audit_hash_before_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _explode(
        arguments: dict[str, Any],
        state: CompositionState,
        context: ToolContext,
    ) -> ToolResult:
        del arguments, state, context
        raise AssertionError("schema-invalid arguments reached the handler")

    declaration = replace_raw_handler(dispatch_module._DISCOVERY_TOOLS["get_pipeline_state"], _explode)
    monkeypatch.setattr(
        dispatch_module,
        "_DISCOVERY_TOOLS",
        {**dispatch_module._DISCOVERY_TOOLS, "get_pipeline_state": declaration},
    )

    result = execute_tool(
        "get_pipeline_state",
        {"component": "source", "leaked_value": "sk-test-secret"},
        _empty_state(),
        _catalog(),
        validate_arguments=True,
    )

    assert result.success is False
    assert "Invalid arguments for tool 'get_pipeline_state'" in result.validation.errors[0].message
    assert "sk-test-secret" not in result.validation.errors[0].message


@pytest.mark.parametrize(
    "source_selection",
    [
        pytest.param({}, id="missing-both"),
        pytest.param({"source": None}, id="source-null"),
        pytest.param({"sources": None}, id="sources-null"),
        pytest.param(
            {
                "source": {"plugin": "csv", "on_success": "rows"},
                "sources": {"orders": {"plugin": "csv", "on_success": "rows"}},
            },
            id="both-non-null",
        ),
        pytest.param(
            {
                "source": None,
                "sources": {"orders": {"plugin": "csv", "on_success": "rows"}},
            },
            id="source-null-with-named-sources",
        ),
        pytest.param(
            {
                "source": {"plugin": "csv", "on_success": "rows"},
                "sources": None,
            },
            id="sources-null-with-singular-source",
        ),
    ],
)
def test_execute_tool_rejects_invalid_set_pipeline_source_selection_before_handler(
    monkeypatch: pytest.MonkeyPatch,
    source_selection: dict[str, Any],
) -> None:
    def _explode(
        arguments: dict[str, Any],
        state: CompositionState,
        context: ToolContext,
    ) -> ToolResult:
        del arguments, state, context
        raise AssertionError("schema-invalid source selection reached set_pipeline handler")

    declaration = replace_raw_handler(dispatch_module._MUTATION_TOOLS["set_pipeline"], _explode)
    monkeypatch.setattr(
        dispatch_module,
        "_MUTATION_TOOLS",
        {**dispatch_module._MUTATION_TOOLS, "set_pipeline": declaration},
    )
    arguments = {
        **source_selection,
        "nodes": [],
        "edges": [],
        "outputs": [],
    }

    result = execute_tool(
        "set_pipeline",
        arguments,
        _empty_state(),
        _catalog(),
        validate_arguments=True,
    )

    assert result.success is False
    assert "Invalid arguments for tool 'set_pipeline'" in result.validation.errors[0].message


def test_execute_tool_rejects_wrong_argument_types_before_handler() -> None:
    result = execute_tool(
        "get_pipeline_state",
        {"component": {"unexpected": "distinct-schema-canary"}},
        _empty_state(),
        _catalog(),
        tool_arguments_hash="0" * 64,
        validate_arguments=True,
    )

    assert result.success is False
    assert "Invalid arguments for tool 'get_pipeline_state'" in result.validation.errors[0].message
    assert "type" in result.validation.errors[0].message
    assert "distinct-schema-canary" not in result.validation.errors[0].message


def test_source_path_arguments_require_data_dir_for_s2_confinement() -> None:
    state, catalog = _empty_state(), _catalog()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    standing = PolicyCatalogView.for_trained_operator(catalog, snapshot).validate_composition_state(state).validation
    assert standing.errors
    result = execute_tool(
        "set_source",
        {
            "plugin": "csv",
            "on_success": "rows",
            "options": {"path": "outside.csv", "schema": {"mode": "observed"}},
            "on_validation_failure": "error",
        },
        state,
        catalog,
        tool_arguments_hash="0" * 64,
        require_data_dir_for_paths=True,
    )

    assert result.success is False
    assert result.updated_state is state and result.updated_state.version == state.version
    assert result.data is None and result.affected_nodes == ()
    entry = result.validation.errors[0]
    assert (entry.component, entry.error_code, entry.rejected_component) == ("rejected_mutation", "source_path_policy_invalid", "source")
    assert entry.message == (
        "Local file paths require configured data root authority and must remain within the configured data root (--data-dir)."
    )
    assert result.validation.errors[1:] == standing.errors
    assert result.validation.warnings == standing.warnings and result.validation.suggestions == standing.suggestions
    assert (
        result.validation.edge_contracts == standing.edge_contracts and result.validation.semantic_contracts == standing.semantic_contracts
    )
    assert "outside.csv" not in entry.message


def test_source_path_arguments_require_data_dir_without_audit_hash() -> None:
    state, catalog = _empty_state(), _catalog()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    standing = PolicyCatalogView.for_trained_operator(catalog, snapshot).validate_composition_state(state).validation
    assert standing.errors
    result = execute_tool(
        "set_source",
        {
            "plugin": "csv",
            "on_success": "rows",
            "options": {"path": "outside.csv", "schema": {"mode": "observed"}},
            "on_validation_failure": "error",
        },
        state,
        catalog,
        require_data_dir_for_paths=True,
    )

    assert result.success is False
    assert result.updated_state is state and result.updated_state.version == state.version
    assert result.data is None and result.affected_nodes == ()
    entry = result.validation.errors[0]
    assert (entry.component, entry.error_code, entry.rejected_component) == ("rejected_mutation", "source_path_policy_invalid", "source")
    assert entry.message == (
        "Local file paths require configured data root authority and must remain within the configured data root (--data-dir)."
    )
    assert result.validation.errors[1:] == standing.errors
    assert result.validation.warnings == standing.warnings and result.validation.suggestions == standing.suggestions
    assert (
        result.validation.edge_contracts == standing.edge_contracts and result.validation.semantic_contracts == standing.semantic_contracts
    )
    assert "outside.csv" not in entry.message


def test_secret_tool_missing_context_fails_before_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    def _explode(
        arguments: dict[str, Any],
        state: CompositionState,
        context: ToolContext,
    ) -> ToolResult:
        del arguments, state, context
        raise AssertionError("secret handler should not run without secret context")

    declaration = replace_raw_handler(dispatch_module._SECRET_DISCOVERY_TOOLS["list_secret_refs"], _explode)
    monkeypatch.setattr(dispatch_module, "_SECRET_DISCOVERY_TOOLS", {"list_secret_refs": declaration})

    result = execute_tool("list_secret_refs", {}, _empty_state(), _catalog())

    assert result.success is False
    assert "Secret tools require secret service context" in result.validation.errors[0].message
