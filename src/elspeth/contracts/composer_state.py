"""Writer records for Composer state and its private proposal projections.

The writer verifies the scalar and container types of the stored sections.
Plugin options and trigger objects are JSON without imposing plugin schemas.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Literal, Never, NotRequired, TypedDict

from pydantic import JsonValue

NodeType = Literal["transform", "gate", "aggregation", "coalesce", "row_union", "queue", "collector"]
EdgeType = Literal["on_success", "on_error", "route_true", "route_false", "fork"]

# Session columns carry source entries without validating their shapes.
# In-memory snapshots can also retain non-string keys, so keep both outer
# key types expressible (Mapping's key type is invariant).
type CompositionSourcesColumn = Mapping[str, object] | Mapping[object, object]
type CompositionObjectPayload = dict[str, object]
type CompositionJsonObject = dict[str, JsonValue]


class CompositionMetadataPayload(TypedDict):
    name: str
    description: str


class CompositionSourcePayload(TypedDict):
    plugin: str
    on_success: str
    options: CompositionJsonObject
    on_validation_failure: str
    description: NotRequired[str]


class CompositionNodePayload(TypedDict):
    id: str
    node_type: NodeType
    plugin: str | None
    input: str
    on_success: str | None
    on_error: str | None
    options: CompositionJsonObject
    condition: NotRequired[str]
    routes: NotRequired[dict[str, str]]
    fork_to: NotRequired[list[str]]
    branches: NotRequired[list[str] | dict[str, str]]
    policy: NotRequired[str]
    merge: NotRequired[str]
    trigger: NotRequired[CompositionJsonObject]
    output_mode: NotRequired[str]
    expected_output_count: NotRequired[int]
    timeout_seconds: NotRequired[int | float]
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
    options: CompositionJsonObject
    on_write_failure: str
    description: NotRequired[str]


class ReviewedSourceRecord(TypedDict):
    """One source as it was reviewed.

    The writer leaves ``observed_columns`` and ``sample_rows`` empty. A record
    without a content anchor leaves ``content_hash_prefix`` out.
    """

    name: str
    plugin: str
    options: Mapping[str, JsonValue]
    observed_columns: Sequence[Never]
    sample_rows: Sequence[Never]
    on_validation_failure: str
    content_hash_prefix: NotRequired[str]


class ReviewedSourceFacts(TypedDict):
    """The reviewed facts that the reviewed anchor hash covers, by stable source id.

    Facts without ``reviewed_sources`` grant no private source authority.
    """

    reviewed_sources: NotRequired[Mapping[str, ReviewedSourceRecord]]


class CompositionGraphPayload(TypedDict):
    """The sections shared by stored state and internal execution arguments."""

    metadata: CompositionMetadataPayload
    sources: dict[str, CompositionSourcePayload]
    nodes: list[CompositionNodePayload]
    edges: list[CompositionEdgePayload]


class CompositionContentPayload(CompositionGraphPayload):
    """The content sections shared by state and owned proposal authority."""

    outputs: list[CompositionOutputPayload]


class CompositionStatePayload(CompositionContentPayload):
    """Exact fields emitted by the stored Composer state writer."""

    version: int
