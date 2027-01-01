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
from elspeth.contracts.sink import SinkWriteTarget
from elspeth.contracts.tier_registry import FrameworkBugError
from elspeth.core.config import SourceSettings, TransformSettings
from elspeth.core.dag import ExecutionGraph
from elspeth.core.dag.builder import _blocking_capabilities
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
    declared_required_fields: ClassVar[frozenset[str]] = frozenset()
    declared_read_fields: ClassVar[frozenset[str]] = frozenset()

    def __init__(self, *, target: SinkWriteTarget | None = None, on_write_failure: str = "discard") -> None:
        self._target = target
        self._on_write_failure = on_write_failure

    def write_target(self) -> SinkWriteTarget | None:
        return self._target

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
    declared_numeric_input_fields: ClassVar[frozenset[str]] = frozenset()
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


def test_builder_refuses_distinct_outputs_that_append_to_one_physical_target() -> None:
    shared = SinkWriteTarget(
        location="file:/outputs/shared.jsonl",
        display="outputs/shared.jsonl",
        on_existing="append",
        file_format="jsonl",
    )
    source = _Source()

    with pytest.raises(GraphValidationError) as caught:
        ExecutionGraph.from_plugin_instances(
            sources={"source": source},
            source_settings_map={"source": SourceSettings(plugin=source.name, on_success="rows", options={})},
            transforms=(
                WiredTransform(
                    plugin=_BlockingTransform(),
                    settings=TransformSettings(
                        name="protect",
                        plugin=_BlockingTransform.name,
                        input="rows",
                        on_success="main",
                        on_error="errors",
                        options={},
                    ),
                ),
            ),
            sinks={"main": _Sink(target=shared), "errors": _Sink(target=shared)},
        )

    assert caught.value.code is GraphErrorCode.CONTENT_PROTECTION_ERROR_ROUTE_SHARES_OUTPUT
    assert str(caught.value) == (
        'The step "protect" sends rejected rows to "errors", but "errors" writes to the same place as "main", '
        "where the rows that pass go. Send them to a separate output or discard them."
    )


def test_builder_accepts_distinct_auto_increment_targets_with_one_requested_path() -> None:
    separate = SinkWriteTarget(
        location="file:/outputs/shared.jsonl",
        display="outputs/shared.jsonl",
        on_existing="separate",
        file_format="jsonl",
    )
    source = _Source()

    graph = ExecutionGraph.from_plugin_instances(
        sources={"source": source},
        source_settings_map={"source": SourceSettings(plugin=source.name, on_success="rows", options={})},
        transforms=(
            WiredTransform(
                plugin=_BlockingTransform(),
                settings=TransformSettings(
                    name="protect",
                    plugin=_BlockingTransform.name,
                    input="rows",
                    on_success="main",
                    on_error="errors",
                    options={},
                ),
            ),
        ),
        sinks={"main": _Sink(target=separate), "errors": _Sink(target=separate)},
    )

    assert graph.node_count >= 4


def test_builder_refuses_when_the_reject_output_fails_into_the_good_output() -> None:
    source = _Source()

    with pytest.raises(GraphValidationError) as caught:
        ExecutionGraph.from_plugin_instances(
            sources={"source": source},
            source_settings_map={"source": SourceSettings(plugin=source.name, on_success="rows", options={})},
            transforms=(
                WiredTransform(
                    plugin=_BlockingTransform(),
                    settings=TransformSettings(
                        name="protect",
                        plugin=_BlockingTransform.name,
                        input="rows",
                        on_success="main",
                        on_error="errors",
                        options={},
                    ),
                ),
            ),
            sinks={"main": _Sink(), "errors": _Sink(on_write_failure="main")},
        )

    assert caught.value.code is GraphErrorCode.CONTENT_PROTECTION_ERROR_ROUTE_SHARES_OUTPUT
    assert str(caught.value) == (
        'The step "protect" sends rejected rows to "errors", but "errors" passes rows it cannot write on to "main", '
        "where the rows that pass go. Send them to a separate output or discard them."
    )


def test_builder_follows_every_reject_output_failure_route() -> None:
    source = _Source()

    with pytest.raises(GraphValidationError) as caught:
        ExecutionGraph.from_plugin_instances(
            sources={"source": source},
            source_settings_map={"source": SourceSettings(plugin=source.name, on_success="rows", options={})},
            transforms=(
                WiredTransform(
                    plugin=_BlockingTransform(),
                    settings=TransformSettings(
                        name="protect",
                        plugin=_BlockingTransform.name,
                        input="rows",
                        on_success="main",
                        on_error="errors",
                        options={},
                    ),
                ),
            ),
            sinks={
                "main": _Sink(),
                "errors": _Sink(on_write_failure="retry"),
                "retry": _Sink(on_write_failure="main"),
            },
        )

    assert caught.value.code is GraphErrorCode.CONTENT_PROTECTION_ERROR_ROUTE_SHARES_OUTPUT
    assert str(caught.value) == (
        'The step "protect" sends rejected rows through "errors" then "retry" then "main", where the rows that pass go. '
        "Send them to a separate output or discard them."
    )


def test_builder_ends_a_reject_output_failure_cycle() -> None:
    control = BlockingControlRoute(
        node_id="control",
        node_name="protect",
        capabilities=frozenset({PluginCapability.CONTENT_SAFETY}),
        error_sink_id="sink:errors",
    )
    failures = {"sink:errors": ("sink:retry",), "sink:retry": ("sink:errors",)}
    visits: list[str] = []

    findings = find_blocking_control_shared_outputs(
        (control,),
        success_targets=lambda node_id: ("sink:main",) if node_id == "control" else (),
        failure_targets=lambda sink_id: visits.append(sink_id) or failures.get(sink_id, ()),
        sink_names={"sink:main": "main", "sink:errors": "errors", "sink:retry": "retry"},
    )

    assert findings == ()
    assert visits == ["sink:errors", "sink:retry"]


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


def test_blocking_capability_reader_uses_inherited_declarations_and_refuses_malformed_ones() -> None:
    class DerivedBlockingTransform(_BlockingTransform):
        name = "derived_blocking_transform"

    class Malformed:
        name = "malformed"
        policy_capabilities: ClassVar[list[CapabilityDeclaration]] = []

    assert _blocking_capabilities(DerivedBlockingTransform()) == frozenset({PluginCapability.CONTENT_SAFETY})
    with pytest.raises(FrameworkBugError, match="invalid policy_capabilities declaration"):
        _blocking_capabilities(Malformed())


def test_registry_blocking_controls_are_found_from_their_capability_declarations() -> None:
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

    classes = get_shared_plugin_manager().get_transforms()
    blocking = [
        plugin_cls for plugin_cls in classes if any(declaration.blocks_positive_detection for declaration in plugin_cls.policy_capabilities)
    ]

    assert len(blocking) == 4
    assert all(not plugin_cls.is_batch_aware for plugin_cls in blocking)
    assert all(
        declaration.control_role is not None
        for plugin_cls in blocking
        for declaration in plugin_cls.policy_capabilities
        if declaration.blocks_positive_detection
    )
