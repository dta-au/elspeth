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
from elspeth.contracts.plugin_assistance import ComposerHint, PluginAssistance, PluginAssistanceExample
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.catalog.protocol import CatalogService
from elspeth.web.composer.audit import finish_success
from elspeth.web.composer.audit_storage import redacted_tool_invocation_content_and_envelope
from elspeth.web.composer.discovery_cache import admitted_result_from_cached_discovery_payload, cached_discovery_payload
from elspeth.web.composer.discovery_response import admit_discovery_result, serialize_admitted_discovery_result
from elspeth.web.composer.pipeline_planner import _ParsedToolCall, _serialize_provider_discovery_result
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools import ToolResult
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from tests.helpers.tool_calls import begin_dispatch, execute_tool
from tests.unit.web.composer.test_tools import _empty_state

_TOOL = "get_plugin_assistance"


def _web_dispatch(arguments: dict[str, str], state: CompositionState, catalog: CatalogService) -> ToolResult:
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    policy_catalog = PolicyCatalogView.for_trained_operator(catalog, snapshot)
    return execute_tool(_TOOL, arguments, state, policy_catalog, plugin_snapshot=snapshot)


def test_issue_specific_assistance_refuses_unknown_tool_requirements_before_dispatch_returns() -> None:
    catalog = create_catalog_service()
    arguments = {"plugin_type": "transform", "plugin_name": "passthrough", "issue_code": "columns"}
    plugin_class = get_shared_plugin_manager().get_transform_by_name("passthrough")
    advice = PluginAssistance(
        "passthrough",
        "columns",
        "Check the columns.",
        composer_hints=(ComposerHint("Check the fields.", frozenset({"unknown_tool"})),),
    )
    with (
        patch.object(plugin_class, "get_agent_assistance", autospec=True, return_value=advice),
        pytest.raises(ValueError, match="unknown composer tool"),
    ):
        _web_dispatch(arguments, _empty_state(), catalog)


@pytest.mark.parametrize("published", [True, False], ids=["projected-example", "absent"])
def test_assistance_producer_output_keeps_order_and_open_examples(tmp_path: Path, published: bool) -> None:
    from elspeth.contracts.composer_result_origin import ToolResultVariant
    from elspeth.web.composer.hint_projection import project_wire_result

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
        composer_hints=(ComposerHint("Consider the second example.", frozenset()),),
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
        "composer_hints": [{"text": "Consider the second example.", "requires_tools": []}] if published else [],
    }
    assert json.dumps(web_payload["data"]) == json.dumps(expected_data)
    assert json.dumps(mcp) == json.dumps({**web_payload, "state": state.to_dict()})
    returned = project_wire_result(mcp, frozenset(), _TOOL, ToolResultVariant.COMPLETED)
    assert returned["data"]["composer_hints"] == (["Consider the second example."] if published else [])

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


def test_assistance_keeps_current_restored_version_through_provider_cache_and_audit() -> None:
    catalog = create_catalog_service()
    restored = CompositionState.from_dict({**_empty_state().to_dict(), "version": 2})
    arguments = {"plugin_type": "transform", "plugin_name": "passthrough"}
    result = _web_dispatch(arguments, restored, catalog)

    assert result.success and result.updated_state is restored
    payload = result.to_dict()
    assert list(payload) == ["success", "validation", "affected_nodes", "version", "data"]
    assert type(payload["version"]) is int and payload["version"] == 2
    admitted = admit_discovery_result(_TOOL, result)
    assert admitted.response is not None and admitted.response.to_wire() == payload["data"]
    expected_wire = json.dumps(payload)
    assert serialize_admitted_discovery_result(admitted) == expected_wire
    call = _ParsedToolCall("assistance", _TOOL, json.dumps(arguments), ReceivedToolArguments(arguments))
    assert _serialize_provider_discovery_result(call=call, result=admitted) == expected_wire

    # The cache validates the selected data again, but rebuilds framing from
    # the current restored state, not the state that populated the entry.
    current = CompositionState.from_dict({**restored.to_dict(), "version": 7})
    hit = admitted_result_from_cached_discovery_payload(_TOOL, current, cached_discovery_payload(admitted))
    assert hit.result.updated_state is current and hit.response is not admitted.response
    assert _serialize_provider_discovery_result(call=call, result=hit) == json.dumps({**payload, "version": 7})

    invocation = finish_success(
        begin_dispatch("assistance", _TOOL, arguments, version_before=restored.version, actor="composer"),
        result_payload=admitted.to_dict(),
        version_after=restored.version,
    )
    expected_canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert invocation.result_canonical == expected_canonical
    assert invocation.result_hash == hashlib.sha256(expected_canonical.encode()).hexdigest()

    content, audit_envelope = redacted_tool_invocation_content_and_envelope(invocation)
    assert json.loads(content)["version"] == 2
    assert audit_envelope["invocation"]["result_canonical"] == content
    assert audit_envelope["invocation"]["result_hash"] == hashlib.sha256(content.encode()).hexdigest()


def test_noninteger_saved_version_refused_before_assistance() -> None:
    with pytest.raises(ValueError, match="version must be a positive exact integer"):
        CompositionState.from_dict({**_empty_state().to_dict(), "version": 1.5})
