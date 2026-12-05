"""Output parity across plugin assistance dispatch, selected egress and cache."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from elspeth.composer_mcp.server import _dispatch_tool
from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.plugin_assistance import PluginAssistance, PluginAssistanceExample
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.catalog.protocol import CatalogService
from elspeth.web.composer.audit import begin_dispatch, finish_success
from elspeth.web.composer.discovery_cache import admitted_result_from_cached_discovery_payload, cached_discovery_payload
from elspeth.web.composer.discovery_response import admit_discovery_result, serialize_admitted_discovery_result
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools import ToolResult, execute_tool
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from tests.unit.web.composer.test_tools import _empty_state

_TOOL = "get_plugin_assistance"


def _web_dispatch(arguments: dict[str, str], state: CompositionState, catalog: CatalogService) -> ToolResult:
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    policy_catalog = PolicyCatalogView.for_trained_operator(catalog, snapshot)
    return execute_tool(_TOOL, arguments, state, policy_catalog, plugin_snapshot=snapshot)


@pytest.mark.parametrize("published", [True, False], ids=["projected-example", "absent"])
def test_assistance_producer_output_keeps_order_and_open_examples(tmp_path: Path, published: bool) -> None:
    catalog = create_catalog_service()
    state = _empty_state()
    arguments = {"plugin_type": "transform", "plugin_name": "passthrough", "issue_code": " request.issue "}
    plugin_class = get_shared_plugin_manager().get_transform_by_name("passthrough")
    original = PluginAssistance("plugin_owner", "plugin.issue", "Original advice.")
    projected = PluginAssistance(
        plugin_name="projected_owner",
        issue_code="projected.issue",
        summary="Projected advice.",
        suggested_fixes=("Change the configuration.",),
        examples=(
            PluginAssistanceExample("Example é", before={"open/key": (None, True, {"nested": 2.5}), "another-option": 7}),
            PluginAssistanceExample("Empty versus absent", after={}),
        ),
        composer_hints=("Consider the second example.",),
    )
    with (
        patch.object(plugin_class, "get_agent_assistance", autospec=True, return_value=original if published else None),
        patch.object(PolicyCatalogView, "project_agent_assistance", autospec=True, return_value=projected),
    ):
        web = _web_dispatch(arguments, state, catalog)
        mcp = _dispatch_tool(_TOOL, arguments, state, catalog, tmp_path)

    assert web.success and web.updated_state is state
    web_payload = web.to_dict()
    expected_data = {
        "plugin_type": "transform",
        "plugin_name": "projected_owner" if published else "passthrough",
        "issue_code": "projected.issue" if published else " request.issue ",
        "summary": "Projected advice." if published else None,
        "suggested_fixes": ["Change the configuration."] if published else [],
        "examples": [
            {"title": "Example é", "before": {"open/key": [None, True, {"nested": 2.5}], "another-option": 7}, "after": None},
            {"title": "Empty versus absent", "before": None, "after": {}},
        ]
        if published
        else [],
        "composer_hints": ["Consider the second example."] if published else [],
    }
    assert json.dumps(web_payload["data"]) == json.dumps(expected_data)
    assert json.dumps(mcp) == json.dumps({**web_payload, "state": state.to_dict()})

    admitted = admit_discovery_result(_TOOL, web)
    assert serialize_admitted_discovery_result(admitted) == json.dumps(web_payload)
    cached = cached_discovery_payload(admitted)
    assert cached.data is None and cached.admitted_response is not None
    next_state = replace(state, version=state.version + 1)
    hit = admitted_result_from_cached_discovery_payload(_TOOL, next_state, cached)
    assert hit.result.updated_state is next_state
    assert hit.response is not cached.admitted_response
    assert serialize_admitted_discovery_result(hit) == json.dumps({**web_payload, "version": next_state.version})

    for result, cache_hit in ((admitted, False), (hit, True)):
        version = result.result.updated_state.version
        invocation = finish_success(
            begin_dispatch("assistance", _TOOL, arguments, version_before=version, actor="composer"),
            result_payload=result.to_dict(),
            version_after=version,
            cache_hit=cache_hit,
        )
        expected_canonical = json.dumps(
            {**web_payload, "version": version, "data": expected_data}, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        assert invocation.result_canonical == expected_canonical
        assert invocation.result_hash == hashlib.sha256(expected_canonical.encode()).hexdigest()
        assert invocation.cache_hit is cache_hit


def test_assistance_selected_policy_refusal_has_no_cacheable_data(tmp_path: Path) -> None:
    catalog = create_catalog_service()
    state = _empty_state()
    arguments = {"plugin_type": "source", "plugin_name": "not_a_registered_plugin"}
    web = _web_dispatch(arguments, state, catalog)
    mcp = _dispatch_tool(_TOOL, arguments, state, catalog, tmp_path)

    assert not web.success and web.updated_state is state and web.data is None
    assert web.validation.errors[0].error_code == "plugin_not_installed"
    payload = web.to_dict()
    assert "data" not in payload
    assert json.dumps(mcp) == json.dumps({**payload, "state": state.to_dict()})
    admitted = admit_discovery_result(_TOOL, web)
    assert admitted.response is None
    assert serialize_admitted_discovery_result(admitted) == json.dumps(payload)
    with pytest.raises(FrameworkBugError, match="Only successful discovery data can be cached"):
        cached_discovery_payload(admitted)
