from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import ClassVar

import pytest

from elspeth.contracts.field_spelling import NO_SOURCE_RENAMES, SourceFieldRenames
from elspeth.contracts.plugin_capabilities import CapabilityDeclaration, ControlRole, PluginCapability
from elspeth.contracts.protection_routes import BlockingControlRoute
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import OutputFieldDeclaration
from elspeth.core.config import SourceSettings, TransformSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.core.dag.models import GraphErrorCode, GraphValidationError
from elspeth.core.dag.protection_routes import find_blocking_control_shared_outputs
from elspeth.core.dag.wiring import WiredTransform

_BLOCKING_CONTENT_SAFETY = frozenset(
    {
        CapabilityDeclaration(
            PluginCapability.CONTENT_SAFETY,
            ControlRole.OUTPUT,
            blocks_positive_detection=True,
        )
    }
)


@pytest.mark.parametrize(
    ("route_name", "success_edges"),
    [
        ("direct", {"control": ("sink:main",)}),
        ("gate", {"control": ("gate",), "gate": ("sink:main",)}),
        ("fork", {"control": ("gate",), "gate": ("left", "right"), "right": ("sink:main",)}),
        ("queue", {"control": ("queue",), "queue": ("sink:main",)}),
        ("coalesce", {"control": ("left",), "left": ("coalesce",), "coalesce": ("sink:main",)}),
        ("row_union", {"control": ("left",), "left": ("row_union",), "row_union": ("sink:main",)}),
        ("collector", {"control": ("expanded",), "expanded": ("collector",), "collector": ("sink:main",)}),
        ("aggregation", {"control": ("aggregation",), "aggregation": ("sink:main",)}),
        ("loop", {"control": ("a",), "a": ("b",), "b": ("a", "sink:main")}),
    ],
)
def test_shared_output_is_found_through_every_success_route_shape(
    route_name: str,
    success_edges: Mapping[str, tuple[str, ...]],
) -> None:
    control = BlockingControlRoute(
        node_id="control",
        node_name="protect",
        capabilities=frozenset({PluginCapability.CONTENT_SAFETY}),
        error_sink_id="sink:main",
    )

    findings = find_blocking_control_shared_outputs(
        (control,),
        success_targets=lambda node_id: success_edges.get(node_id, ()),
        sink_names={"sink:main": "main"},
    )

    assert [(finding.node_name, finding.output_name) for finding in findings] == [("protect", "main")], route_name

    for advised_error_sink in (None, "sink:errors"):
        advised = BlockingControlRoute(
            node_id="control",
            node_name="protect",
            capabilities=frozenset({PluginCapability.CONTENT_SAFETY}),
            error_sink_id=advised_error_sink,
        )
        assert (
            find_blocking_control_shared_outputs(
                (advised,),
                success_targets=lambda node_id: success_edges.get(node_id, ()),
                sink_names={"sink:main": "main", "sink:errors": "errors"},
            )
            == ()
        ), route_name


def test_success_walk_ends_on_a_loop_without_the_error_sink() -> None:
    control = BlockingControlRoute(
        node_id="control",
        node_name="protect",
        capabilities=frozenset({PluginCapability.CONTENT_SAFETY}),
        error_sink_id="sink:errors",
    )
    edges = {"control": ("a",), "a": ("b",), "b": ("a", "sink:main")}
    visits: list[str] = []

    findings = find_blocking_control_shared_outputs(
        (control,),
        success_targets=lambda node_id: visits.append(node_id) or edges.get(node_id, ()),
        sink_names={"sink:main": "main", "sink:errors": "errors"},
    )

    assert findings == ()
    assert visits == ["control", "a", "b"]


class _Source:
    name = "source"
    output_schema = None
    config: ClassVar[dict[str, object]] = {"schema": {"mode": "observed"}}
    _on_validation_failure = "discard"
    _output_schema_config = SchemaConfig(mode="observed", fields=None)
    observed_value_type: str | None = None
    field_renames: SourceFieldRenames = NO_SOURCE_RENAMES


class _Sink:
    name = "sink"
    input_schema = None
    config: ClassVar[dict[str, object]] = {}
    _on_write_failure = "discard"
    declared_required_fields: ClassVar[frozenset[str]] = frozenset()
    declared_read_fields: ClassVar[frozenset[str]] = frozenset()

    def write_target(self) -> None:
        return None

    def _reset_diversion_log(self) -> None:
        return None


class _Transform:
    name = "test_transform"
    input_schema = None
    output_schema = None
    config: ClassVar[dict[str, object]] = {"schema": {"mode": "observed"}}
    _output_schema_config = SchemaConfig(mode="observed", fields=None)
    policy_capabilities: ClassVar[frozenset[CapabilityDeclaration]] = frozenset()
    creates_tokens = False
    declared_output_fields: ClassVar[frozenset[str]] = frozenset()
    declared_input_fields: ClassVar[frozenset[str]] = frozenset()
    declared_string_input_fields: ClassVar[frozenset[str]] = frozenset()
    declared_read_fields: ClassVar[frozenset[str]] = frozenset()
    declared_created_fields: ClassVar[frozenset[str]] = frozenset()
    passes_through_input = True
    preserves_input_values = True
    forwards_input_fields = True
    removed_input_fields: ClassVar[frozenset[str]] = frozenset()
    renamed_input_fields: Mapping[str, str] = MappingProxyType({})
    header_spelled_lookups: Mapping[str, str] = MappingProxyType({})

    def output_field_declarations(self) -> dict[str, OutputFieldDeclaration]:
        return {}

    def carried_output_sources(self) -> dict[str, str]:
        return {}


class _BlockingTransform(_Transform):
    name = "test_blocking_transform"
    policy_capabilities = _BLOCKING_CONTENT_SAFETY


def _build(*, transform: _Transform, on_success: str, on_error: str, include_error_sink: bool = False) -> ExecutionGraph:
    source = _Source()
    sinks = {"main": _Sink()}
    if include_error_sink:
        sinks["errors"] = _Sink()
    return ExecutionGraph.from_plugin_instances(
        sources={"source": source},
        source_settings_map={"source": SourceSettings(plugin=source.name, on_success="rows", options={})},
        transforms=(
            WiredTransform(
                plugin=transform,
                settings=TransformSettings(
                    name="protect",
                    plugin=transform.name,
                    input="rows",
                    on_success=on_success,
                    on_error=on_error,
                    options={},
                ),
            ),
        ),
        sinks=sinks,
    )


def test_builder_refuses_a_blocking_control_whose_routes_share_an_output() -> None:
    with pytest.raises(GraphValidationError) as caught:
        _build(transform=_BlockingTransform(), on_success="main", on_error="main")

    assert caught.value.code is GraphErrorCode.CONTENT_PROTECTION_ERROR_ROUTE_SHARES_OUTPUT
    assert str(caught.value) == (
        'The step "protect" checks content, but the rows it rejects go to the same output as the rows that pass '
        '("main"), so it protects nothing. Remove the step if you don\'t need it, or send rejected rows to a separate '
        "output or discard them."
    )


@pytest.mark.parametrize(
    ("transform", "on_success", "on_error", "include_error_sink"),
    [
        (_BlockingTransform(), "main", "discard", False),
        (_BlockingTransform(), "main", "errors", True),
        (_Transform(), "main", "main", False),
    ],
)
def test_builder_accepts_each_neighbouring_route(
    transform: _Transform,
    on_success: str,
    on_error: str,
    include_error_sink: bool,
) -> None:
    graph = _build(
        transform=transform,
        on_success=on_success,
        on_error=on_error,
        include_error_sink=include_error_sink,
    )

    assert graph.node_count >= 3


def test_builder_does_not_follow_a_later_steps_error_route() -> None:
    source = _Source()
    blocking = _BlockingTransform()
    later = _Transform()

    graph = ExecutionGraph.from_plugin_instances(
        sources={"source": source},
        source_settings_map={"source": SourceSettings(plugin=source.name, on_success="rows", options={})},
        transforms=(
            WiredTransform(
                plugin=blocking,
                settings=TransformSettings(
                    name="protect",
                    plugin=blocking.name,
                    input="rows",
                    on_success="checked",
                    on_error="main",
                    options={},
                ),
            ),
            WiredTransform(
                plugin=later,
                settings=TransformSettings(
                    name="later",
                    plugin=later.name,
                    input="checked",
                    on_success="safe",
                    on_error="main",
                    options={},
                ),
            ),
        ),
        sinks={"main": _Sink(), "safe": _Sink()},
    )

    assert graph.node_count >= 5


def test_registry_blocking_controls_are_found_from_their_capability_declarations() -> None:
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

    classes = get_shared_plugin_manager().get_transforms()
    blocking = [
        plugin_cls for plugin_cls in classes if any(declaration.blocks_positive_detection for declaration in plugin_cls.policy_capabilities)
    ]

    assert len(blocking) == 4
    assert all(
        declaration.control_role is not None
        for plugin_cls in blocking
        for declaration in plugin_cls.policy_capabilities
        if declaration.blocks_positive_detection
    )
