from __future__ import annotations

from dataclasses import replace
from typing import Literal

import pytest
from tests.helpers.tool_calls import execute_tool

from elspeth.contracts.plugin_capabilities import ControlMode, PluginCapability
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot

_CODE = "content_protection_error_route_shares_output"


def _node(
    node_id: str,
    *,
    plugin: str | None,
    input_name: str,
    on_success: str | None,
    on_error: str | None = None,
    node_type: Literal["transform", "gate"] = "transform",
    routes: dict[str, str] | None = None,
    fork_to: tuple[str, ...] | None = None,
) -> NodeSpec:
    return NodeSpec(
        id=node_id,
        node_type=node_type,
        plugin=plugin,
        input=input_name,
        on_success=on_success,
        on_error=on_error,
        options={"schema": {"mode": "observed"}} if plugin is not None else {},
        condition="True" if node_type == "gate" else None,
        routes=routes,
        fork_to=fork_to,
        branches=None,
        policy=None,
        merge=None,
    )


def _state(*nodes: NodeSpec, include_main: bool = True) -> CompositionState:
    outputs = (
        (
            OutputSpec(
                name="main",
                plugin="csv",
                options={"path": "main.csv", "schema": {"mode": "observed"}},
                on_write_failure="discard",
            ),
        )
        if include_main
        else ()
    )
    return CompositionState(
        sources={
            "source": SourceSpec(
                plugin="csv",
                on_success="rows",
                options={"path": "input.csv", "schema": {"mode": "observed"}},
                on_validation_failure="discard",
            )
        },
        nodes=nodes,
        edges=(),
        outputs=outputs,
        metadata=PipelineMetadata(),
        version=1,
    )


def _view(*, required: bool = False) -> tuple[PluginAvailabilitySnapshot, PolicyCatalogView]:
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    if required:
        snapshot = replace(
            snapshot,
            control_modes=((PluginCapability.CONTENT_SAFETY, ControlMode.REQUIRED),),
        )
    return snapshot, PolicyCatalogView.for_trained_operator(catalog, snapshot)


def _protection_error(state: CompositionState, *, required: bool = False) -> tuple[str, str] | None:
    _snapshot, view = _view(required=required)
    matches = [entry for entry in view.validate_composition_state(state).validation.errors if entry.error_code == _CODE]
    if not matches:
        return None
    assert len(matches) == 1
    return matches[0].component, matches[0].message


def test_web_validation_uses_the_default_approved_sentence() -> None:
    state = _state(
        _node(
            "protect",
            plugin="azure_content_safety",
            input_name="rows",
            on_success="main",
            on_error="main",
        )
    )

    assert _protection_error(state) == (
        "node:protect",
        'The step "protect" checks content, but the rows it rejects go to the same output as the rows that pass '
        '("main"), so it protects nothing. Remove the step if you don\'t need it, or send rejected rows to a separate '
        "output or discard them.",
    )


def test_web_validation_omits_removal_when_the_control_is_required() -> None:
    state = _state(
        _node(
            "protect",
            plugin="azure_content_safety",
            input_name="rows",
            on_success="main",
            on_error="main",
        )
    )

    assert _protection_error(state, required=True) == (
        "node:protect",
        'The step "protect" checks content, but the rows it rejects go to the same output as the rows that pass '
        '("main"), so it protects nothing. Send rejected rows to a separate output or discard them.',
    )


def test_every_registered_blocking_control_uses_the_rule() -> None:
    catalog = create_catalog_service()
    blocking_plugins = [
        summary.name
        for summary in catalog.list_transforms()
        if any(declaration.blocks_positive_detection for declaration in summary.policy_capabilities)
    ]

    assert len(blocking_plugins) == 4
    for plugin_name in blocking_plugins:
        state = _state(
            _node(
                "protect",
                plugin=plugin_name,
                input_name="rows",
                on_success="main",
                on_error="main",
            )
        )
        assert _protection_error(state) is not None


@pytest.mark.parametrize(
    "nodes",
    [
        (
            _node(
                "protect",
                plugin="azure_content_safety",
                input_name="rows",
                on_success="checked",
                on_error="main",
            ),
            _node("later", plugin="passthrough", input_name="checked", on_success="main"),
        ),
        (
            _node(
                "protect",
                plugin="azure_content_safety",
                input_name="rows",
                on_success="checked",
                on_error="main",
            ),
            _node(
                "route",
                plugin=None,
                input_name="checked",
                on_success=None,
                node_type="gate",
                routes={"yes": "main", "no": "discard"},
            ),
        ),
        (
            _node(
                "protect",
                plugin="azure_content_safety",
                input_name="rows",
                on_success="checked",
                on_error="main",
            ),
            _node(
                "fork",
                plugin=None,
                input_name="checked",
                on_success=None,
                node_type="gate",
                routes={"yes": "fork", "no": "discard"},
                fork_to=("left", "right"),
            ),
            _node("later", plugin="passthrough", input_name="right", on_success="main"),
        ),
    ],
)
def test_web_validation_follows_success_routes(nodes: tuple[NodeSpec, ...]) -> None:
    assert _protection_error(_state(*nodes)) is not None


@pytest.mark.parametrize(
    "state",
    [
        _state(
            _node(
                "protect",
                plugin="azure_content_safety",
                input_name="rows",
                on_success="main",
                on_error="discard",
            )
        ),
        _state(
            _node(
                "protect",
                plugin="azure_content_safety",
                input_name="rows",
                on_success="main",
                on_error="main",
            ),
            include_main=False,
        ),
        _state(
            _node(
                "ordinary",
                plugin="passthrough",
                input_name="rows",
                on_success="main",
                on_error="main",
            )
        ),
    ],
)
def test_web_validation_accepts_discard_incomplete_and_ordinary_neighbours(state: CompositionState) -> None:
    assert _protection_error(state) is None


def test_a_later_steps_error_route_does_not_count_as_the_controls_success_route() -> None:
    state = _state(
        _node(
            "protect",
            plugin="azure_content_safety",
            input_name="rows",
            on_success="checked",
            on_error="main",
        ),
        _node(
            "later",
            plugin="passthrough",
            input_name="checked",
            on_success="safe",
            on_error="main",
        ),
    )
    state = replace(
        state,
        outputs=(
            *state.outputs,
            OutputSpec(
                name="safe",
                plugin="csv",
                options={"path": "safe.csv", "schema": {"mode": "observed"}},
                on_write_failure="discard",
            ),
        ),
    )

    assert _protection_error(state) is None


def test_incremental_tool_refuses_the_route_and_preserves_the_pipeline() -> None:
    state = _state(
        _node(
            "protect",
            plugin="azure_content_safety",
            input_name="rows",
            on_success="main",
            on_error="discard",
        )
    )
    snapshot, view = _view()

    result = execute_tool(
        "upsert_node",
        {
            "id": "protect",
            "node_type": "transform",
            "input": "rows",
            "on_error": "main",
            "routing_only": True,
        },
        state,
        view,
        plugin_snapshot=snapshot,
    )

    assert not result.success
    assert result.updated_state is state
    assert result.validation.errors[0].error_code == _CODE
    assert 'The step "protect"' in result.validation.errors[0].message


@pytest.mark.parametrize(
    "on_error",
    ["discard", "errors"],
)
def test_advised_incremental_routes_are_accepted(on_error: str) -> None:
    other = "errors" if on_error == "discard" else "discard"
    base = _state(
        _node(
            "protect",
            plugin="azure_content_safety",
            input_name="rows",
            on_success="main",
            on_error=other,
        )
    )
    base = replace(
        base,
        outputs=(
            *base.outputs,
            OutputSpec(
                name="errors",
                plugin="csv",
                options={"path": "errors.csv", "schema": {"mode": "observed"}},
                on_write_failure="discard",
            ),
        ),
    )
    snapshot, view = _view()

    result = execute_tool(
        "upsert_node",
        {
            "id": "protect",
            "node_type": "transform",
            "input": "rows",
            "on_error": on_error,
            "routing_only": True,
        },
        base,
        view,
        plugin_snapshot=snapshot,
    )

    assert result.success
    assert result.updated_state.nodes[0].on_error == on_error


def test_advised_optional_control_removal_is_accepted() -> None:
    state = _state(
        _node(
            "protect",
            plugin="azure_content_safety",
            input_name="rows",
            on_success="main",
            on_error="main",
        )
    )
    snapshot, view = _view()

    result = execute_tool(
        "remove_node",
        {"id": "protect"},
        state,
        view,
        plugin_snapshot=snapshot,
    )

    assert result.success
    assert result.updated_state.nodes == ()
