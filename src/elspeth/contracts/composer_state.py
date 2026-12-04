"""Writer records for Composer state and its private proposal projections.

The stored reader accepts historical field values without validating their
types. The writer owns the keys and the containers it builds, not the types
of the stored leaves. A proposal's exact round trip does not validate them.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal, NotRequired, TypedDict

NodeType = Literal["transform", "gate", "aggregation", "coalesce", "row_union", "queue", "collector"]
EdgeType = Literal["on_success", "on_error", "route_true", "route_false", "fork"]

# The session DTOs also pass in-memory snapshots through before any database
# JSON decoding. Either source key type can reach those callers. Mapping's
# key type is invariant, so keep the string-keyed storage path expressible.
type CompositionSourcesColumn = Mapping[str, Mapping[str, object]] | Mapping[object, Mapping[str, object]]


class CompositionMetadataPayload(TypedDict):
    name: object
    description: object


class CompositionSourcePayload(TypedDict):
    plugin: object
    on_success: object
    options: object
    on_validation_failure: object
    description: NotRequired[object]


class CompositionNodePayload(TypedDict):
    id: object
    node_type: object
    plugin: object
    input: object
    on_success: object
    on_error: object
    options: object
    condition: NotRequired[object]
    routes: NotRequired[object]
    fork_to: NotRequired[list[object]]
    branches: NotRequired[list[object] | dict[object, object]]
    policy: NotRequired[object]
    merge: NotRequired[object]
    trigger: NotRequired[object]
    output_mode: NotRequired[object]
    expected_output_count: NotRequired[object]
    timeout_seconds: NotRequired[object]
    description: NotRequired[object]
    scope_name: NotRequired[object]
    scope_opener: NotRequired[object]
    scope_policy: NotRequired[object]


class CompositionEdgePayload(TypedDict):
    id: object
    from_node: object
    to_node: object
    edge_type: object
    label: object


class CompositionOutputPayload(TypedDict):
    name: object
    plugin: object
    options: object
    on_write_failure: object
    description: NotRequired[object]


class CompositionGraphPayload[SourceName = object](TypedDict):
    """The sections shared by stored state and internal execution arguments."""

    metadata: CompositionMetadataPayload
    sources: dict[SourceName, CompositionSourcePayload]
    nodes: list[CompositionNodePayload]
    edges: list[CompositionEdgePayload]


class CompositionContentPayload[SourceName = object](CompositionGraphPayload[SourceName]):
    """The content sections shared by state and owned proposal authority."""

    outputs: list[CompositionOutputPayload]


class CompositionStatePayload(CompositionContentPayload):
    """Exact fields emitted by the stored Composer state writer."""

    version: object
