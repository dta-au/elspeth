"""Closed writer records for stored Composer state and proposal authority."""

from __future__ import annotations

from typing import Literal, NotRequired, TypedDict

NodeType = Literal["transform", "gate", "aggregation", "coalesce", "row_union", "queue", "collector"]
EdgeType = Literal["on_success", "on_error", "route_true", "route_false", "fork"]


class CompositionMetadataPayload(TypedDict):
    name: str
    description: str


class CompositionSourcePayload(TypedDict):
    plugin: str
    on_success: str
    options: dict[str, object]
    on_validation_failure: str
    description: NotRequired[str]


class CompositionNodePayload(TypedDict):
    id: str
    node_type: NodeType
    plugin: str | None
    input: str
    on_success: str | None
    on_error: str | None
    options: dict[str, object]
    condition: NotRequired[str]
    routes: NotRequired[dict[str, str]]
    fork_to: NotRequired[list[str]]
    branches: NotRequired[list[str] | dict[str, str]]
    policy: NotRequired[str]
    merge: NotRequired[str]
    trigger: NotRequired[dict[str, object]]
    output_mode: NotRequired[str]
    expected_output_count: NotRequired[int]
    timeout_seconds: NotRequired[float]
    description: NotRequired[str]
    scope_name: NotRequired[str]
    scope_opener: NotRequired[str]
    scope_policy: NotRequired[str]


class CompositionEdgePayload(TypedDict):
    id: str
    from_node: str
    to_node: str
    edge_type: EdgeType
    label: str | None


class CompositionOutputPayload(TypedDict):
    name: str
    plugin: str
    options: dict[str, object]
    on_write_failure: str
    description: NotRequired[str]


class CompositionGraphPayload(TypedDict):
    """The sections shared by stored state and internal execution arguments."""

    metadata: CompositionMetadataPayload
    sources: dict[str, CompositionSourcePayload]
    nodes: list[CompositionNodePayload]
    edges: list[CompositionEdgePayload]


class CompositionContentPayload(CompositionGraphPayload):
    """The authored sections shared by state and owned proposal authority."""

    outputs: list[CompositionOutputPayload]


class CompositionStatePayload(CompositionContentPayload):
    """Exact fields emitted by the stored Composer state writer."""

    version: int
