"""Web and MCP parity at the plugin assistance argument boundary."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from elspeth.composer_mcp.server import _dispatch_tool
from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.plugin_assistance import PluginAssistance
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools import execute_tool
from elspeth.web.composer.tools._common import ToolContext
from elspeth.web.composer.tools.wire_projection import decode_wire_arguments
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from tests.helpers.composer_tool_calls import call_declared_tool
from tests.unit.web.composer.test_tools import _empty_state

_TOOL = "get_plugin_assistance"


@pytest.fixture
def state() -> CompositionState:
    return _empty_state()


@pytest.fixture
def context() -> ToolContext:
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    return ToolContext(catalog=PolicyCatalogView.for_trained_operator(catalog, snapshot), plugin_snapshot=snapshot)


@pytest.mark.parametrize("dialect", list(ToolContractDialect))
@pytest.mark.parametrize(
    ("kind", "name", "issue_code", "available"),
    [
        ("source", "csv", None, True),
        ("transform", "web_scrape", "web_scrape.content.compact_text", True),
        ("sink", "json", None, True),
        ("transform", "not_a_registered_plugin", None, False),
    ],
)
def test_plugin_assistance_web_and_mcp_match(
    tmp_path: Path,
    state: CompositionState,
    context: ToolContext,
    dialect: ToolContractDialect,
    kind: str,
    name: str,
    issue_code: str | None,
    available: bool,
) -> None:
    arguments = {"plugin_type": kind, "plugin_name": name, "issue_code": issue_code}
    decoded = decode_wire_arguments(_TOOL, dialect, arguments)
    assert decoded.wire_conformant
    web = execute_tool(
        _TOOL,
        deep_thaw(decoded.semantic),
        state,
        context.catalog,
        plugin_snapshot=context.plugin_snapshot,
        validate_arguments=True,
        raise_schema_argument_errors=True,
    )
    mcp = _dispatch_tool(_TOOL, arguments, state, create_catalog_service(), tmp_path)

    assert web.updated_state is state and web.success is available
    public = web.to_dict()
    assert json.dumps(mcp) == json.dumps({**public, "state": state.to_dict()})
    if available:
        data = public["data"]
        assert (data["plugin_type"], data["plugin_name"], data["issue_code"]) == (kind, name, issue_code)
        assert data["summary"]
        if issue_code is not None:
            assert data["suggested_fixes"] and data["examples"]
    else:
        assert "data" not in public
        assert web.validation.errors[0].error_code == "plugin_not_installed"
        assert name not in web.validation.errors[0].message


@pytest.mark.parametrize(
    ("bad", "cause_loc", "cause_type"),
    [
        ({"plugin_type": "transformer"}, ("plugin_type",), "literal_error"),
        ({"issue_code": 17}, ("issue_code",), "string_type"),
        ({"unexpected": True}, ("unexpected",), "extra_forbidden"),
    ],
)
def test_plugin_assistance_preserves_schema_and_model_refusals(
    tmp_path: Path,
    state: CompositionState,
    context: ToolContext,
    bad: dict[str, object],
    cause_loc: tuple[str, ...],
    cause_type: str,
) -> None:
    arguments = {"plugin_type": "source", "plugin_name": "csv", **bad}
    with pytest.raises(ToolArgumentError) as web:
        execute_tool(
            _TOOL,
            arguments,
            state,
            context.catalog,
            plugin_snapshot=context.plugin_snapshot,
            validate_arguments=True,
            raise_schema_argument_errors=True,
        )
    with pytest.raises(ToolArgumentError) as mcp:
        _dispatch_tool(_TOOL, arguments, state, create_catalog_service(), tmp_path)
    assert web.value.code == mcp.value.code == "SCHEMA_VALIDATION"
    assert web.value.category is mcp.value.category is ToolArgumentErrorCategory.SCHEMA_SHAPE
    assert web.value.safe_message == mcp.value.safe_message
    assert web.value.schema_violations == mcp.value.schema_violations

    with pytest.raises(ToolArgumentError) as handler:
        call_declared_tool("get_plugin_assistance", arguments, state, context)
    assert handler.value.category is ToolArgumentErrorCategory.MODEL_VALIDATION
    assert handler.value.schema_violations == ()
    cause = handler.value.__cause__
    assert isinstance(cause, ValidationError)
    assert [(error["loc"], error["type"]) for error in cause.errors()] == [(cause_loc, cause_type)]


@pytest.mark.parametrize("published", [True, False], ids=["projected", "absent"])
def test_plugin_assistance_uses_projected_identity_only_when_published(
    context: ToolContext, state: CompositionState, published: bool
) -> None:
    kind, name, issue = "transform", "passthrough", " arbitrary.plugin.issue "
    record = PluginAssistance(plugin_name="plugin_owner", issue_code="plugin.issue", summary="Plugin summary.")
    projected = PluginAssistance(plugin_name="profile_owner", issue_code="profile.issue", summary="Projected summary.")
    plugin_class = get_shared_plugin_manager().get_transform_by_name(name)

    with (
        patch.object(plugin_class, "get_agent_assistance", autospec=True, return_value=record if published else None) as assistance,
        patch.object(PolicyCatalogView, "project_agent_assistance", autospec=True, return_value=projected) as projection,
    ):
        result = call_declared_tool(
            "get_plugin_assistance", {"plugin_type": kind, "plugin_name": name, "issue_code": issue}, state, context
        )

    assert result.success and result.updated_state is state
    assistance.assert_called_once_with(issue_code=issue)
    data = result.to_dict()["data"]
    if published:
        projection.assert_called_once_with(context.catalog, kind, name, record)
        assert (data["plugin_name"], data["issue_code"], data["summary"]) == (
            projected.plugin_name,
            projected.issue_code,
            projected.summary,
        )
    else:
        projection.assert_not_called()
        assert (data["plugin_name"], data["issue_code"], data["summary"]) == (name, issue, None)
