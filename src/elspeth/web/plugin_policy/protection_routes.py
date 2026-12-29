"""Adapt authored Composer topology to the shared protection-route rule."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Protocol

from elspeth.contracts.plugin_capabilities import ControlMode
from elspeth.contracts.protection_routes import BlockingControlRoute, BlockingControlSharedOutput
from elspeth.core.dag.protection_routes import (
    blocking_control_shared_output_message,
    find_blocking_control_shared_outputs,
)
from elspeth.web.catalog.schemas import PluginKind, PluginSchemaInfo
from elspeth.web.composer._producer_resolver import published_success_connection
from elspeth.web.composer.state import CompositionState, NodeSpec
from elspeth.web.plugin_policy.coverage import build_output_stream_graph
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot, PluginId


class ProtectionRouteCatalog(Protocol):
    """The catalogue read needed to identify class-declared controls."""

    def get_schema(self, plugin_type: PluginKind, name: str) -> PluginSchemaInfo: ...


def authored_protection_route_message(
    finding: BlockingControlSharedOutput,
    snapshot: PluginAvailabilitySnapshot,
) -> str:
    """Choose the approved sentence from the deployment's control mode."""

    allow_remove = not any(
        mode is ControlMode.REQUIRED and capability in finding.capabilities for capability, mode in snapshot.control_modes
    )
    return blocking_control_shared_output_message(finding, allow_remove=allow_remove)


def _success_streams(node: NodeSpec) -> tuple[str, ...]:
    streams: list[str] = []
    published = published_success_connection(node)
    if published:
        streams.append(published.strip() if node.node_type != "queue" else published)
    if node.routes:
        streams.extend(destination for destination in node.routes.values() if destination != "fork" or not node.fork_to)
    if node.fork_to:
        streams.extend(branch.strip() for branch in node.fork_to)
    return tuple(dict.fromkeys(stream for stream in streams if stream))


def content_protection_shared_outputs(
    state: CompositionState,
    *,
    snapshot: PluginAvailabilitySnapshot,
    catalog: ProtectionRouteCatalog,
) -> tuple[BlockingControlSharedOutput, ...]:
    """Return shared outputs from one authored-state topology adaptation."""

    output_vertices = {output.name: f"sink:{output.name}" for output in state.outputs}
    sink_names = {vertex: name for name, vertex in output_vertices.items()}
    controls: list[BlockingControlRoute] = []

    for node in state.nodes:
        if node.plugin is None or node.on_error is None or node.on_error.strip() not in output_vertices:
            continue
        plugin_id = PluginId("transform", node.plugin)
        if plugin_id not in snapshot.available:
            continue
        declarations = catalog.get_schema("transform", node.plugin).policy_capabilities
        capabilities = frozenset(declaration.capability for declaration in declarations if declaration.blocks_positive_detection)
        if not capabilities:
            continue
        error_name = node.on_error.strip()
        controls.append(
            BlockingControlRoute(
                node_id=f"node:{node.id}",
                node_name=node.id,
                capabilities=capabilities,
                error_sink_id=output_vertices[error_name] if error_name in output_vertices else None,
            )
        )

    if not controls:
        return ()

    stream_graph = build_output_stream_graph(state.nodes, state.sources)
    nodes_by_vertex = {f"node:{node.id}": node for node in state.nodes}

    def success_targets(vertex: str) -> Iterable[str]:
        if vertex not in nodes_by_vertex:
            return ()
        targets: list[str] = []
        for stream in _success_streams(nodes_by_vertex[vertex]):
            if stream in output_vertices:
                targets.append(output_vertices[stream])
            consumers = stream_graph.consumers_by_stream[stream] if stream in stream_graph.consumers_by_stream else ()
            targets.extend(f"node:{consumer.id}" for consumer in consumers)
        return tuple(dict.fromkeys(targets))

    return find_blocking_control_shared_outputs(
        controls,
        success_targets=success_targets,
        sink_names=sink_names,
    )
