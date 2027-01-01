"""Graph-only conversational recovery contracts and local checkpoint qualification.

Qualification proves that the editor can represent a checkpoint, never that it
can execute. It performs no plugin construction, resource discovery or preflight.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import MISSING, dataclass, fields
from types import MappingProxyType
from typing import Literal

from pydantic import TypeAdapter, ValidationError

from elspeth.contracts.composer_state import CompositionNodePayload
from elspeth.contracts.declaration_contracts import resolve_payload_schema_key_sets
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.literal_values import literal_values
from elspeth.web.composer.state import (
    _DISCARD_ROUTE_TARGET,
    CompositionState,
    EdgeSpec,
    NodeSpec,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
    _composer_node_id_validation_message,
    _routing_label_errors,
    queue_node_contract_error,
    structural_node_plugin_error,
    validate_composer_output_name,
    validate_composer_source_name,
)
from elspeth.web.resource_identity import canonical_resource_uuid

GraphRecoveryAction = Literal["park", "reset_to_turn_start", "reset_to_safe_checkpoint", "restore_parked_graph"]
_GRAPH_RECOVERY_ACTIONS = frozenset(literal_values(GraphRecoveryAction))


def _require_recovery_action(value: object) -> None:
    """Check the runtime constructor boundary independently of Literal typing."""
    if type(value) is not str or value not in _GRAPH_RECOVERY_ACTIONS:
        raise ValueError("Graph recovery action is invalid")


@dataclass(frozen=True, slots=True)
class GraphRecoveryIntent:
    """One provider-authored terminal control, awaiting fenced settlement."""

    action: GraphRecoveryAction
    message: str
    park_id: str | None
    tool_call_id: str

    def __post_init__(self) -> None:
        _require_recovery_action(self.action)
        for value, limit, field_name in ((self.message, 16000, "message"), (self.tool_call_id, 1024, "tool_call_id")):
            if type(value) is not str or not value.strip() or len(value) > limit:
                raise ValueError(f"Graph recovery {field_name} must be a bounded nonblank string")
        if self.action == "restore_parked_graph":
            if type(self.park_id) is not str or not self.park_id.strip() or len(self.park_id) > 128:
                raise ValueError("Graph recovery restore requires a bounded nonblank park_id")
            canonical_park_id = canonical_resource_uuid(self.park_id.strip())
            if canonical_park_id is not None:
                object.__setattr__(self, "park_id", canonical_park_id)
        elif self.park_id is not None:
            raise ValueError("Only parked graph restoration accepts park_id")


@dataclass(frozen=True, slots=True)
class GraphRecoveryPark:
    """Session-scoped bookmark identity; contains no graph option values."""

    park_id: str
    state_id: str
    version: int


@dataclass(frozen=True, slots=True)
class GraphRecoveryContext:
    """Trusted admission identities, usable even when graph hydration fails."""

    turn_start_state_id: str | None
    turn_start_version: int
    current_state_id: str | None
    current_version: int
    parked_graphs: tuple[GraphRecoveryPark, ...] = ()


@dataclass(frozen=True, slots=True)
class EditableCheckpointQualification:
    """A local editor verdict with categorical, non-disclosing failure codes."""

    eligible: bool
    reason_codes: tuple[str, ...] = ()


_SOURCE_SHAPE = TypeAdapter(SourceSpec)
_NODE_SHAPE = TypeAdapter(NodeSpec)
_EDGE_SHAPE = TypeAdapter(EdgeSpec)
_OUTPUT_SHAPE = TypeAdapter(OutputSpec)
_METADATA_SHAPE = TypeAdapter(PipelineMetadata)

# Storage omits absent optionals, but NodeSpec's constructor requires some of them.
_, _OPTIONAL_NODE_STORAGE_FIELDS = resolve_payload_schema_key_sets(CompositionNodePayload)
_ABSENT_NODE_CONSTRUCTOR_FIELDS = tuple(
    field.name
    for field in fields(NodeSpec)
    if field.name in _OPTIONAL_NODE_STORAGE_FIELDS and field.init and field.default is MISSING and field.default_factory is MISSING
)


def _checkpoint_has_owned_sections(state: CompositionState) -> bool:
    """Reject malformed section objects before calling their serializers."""
    return (
        type(state) is CompositionState
        and type(state.version) is int
        and state.version >= 1
        and type(state.metadata) is PipelineMetadata
        and type(state.sources) is MappingProxyType
        and all(type(name) is str and type(source) is SourceSpec for name, source in state.sources.items())
        and type(state.nodes) is tuple
        and all(type(node) is NodeSpec for node in state.nodes)
        and type(state.edges) is tuple
        and all(type(edge) is EdgeSpec for edge in state.edges)
        and type(state.outputs) is tuple
        and all(type(output) is OutputSpec for output in state.outputs)
    )


def _reconstruct_checkpoint_shapes(state: CompositionState) -> CompositionState:
    """Validate spec annotations without importing or constructing any plugin.

    The normal state loader trusts persisted scalar annotations. Recovery cannot
    trust a possibly malformed checkpoint, so it validates those annotations
    and then requires a byte-exact canonical round trip. That comparison rejects
    Pydantic coercions instead of silently repairing checkpoint content.
    """
    # ``deep_thaw`` also turns a frozenset into a list, which would hide an
    # unrepresentable authored value. Check option bags before that projection.
    for source in state.sources.values():
        canonical_json(source.options)
    for node in state.nodes:
        canonical_json(node.options)
        canonical_json(node.trigger)
    for output in state.outputs:
        canonical_json(output.options)
    payload = state.to_dict()
    absent_node_fields = dict.fromkeys(_ABSENT_NODE_CONSTRUCTOR_FIELDS)
    reconstructed = CompositionState(
        version=state.version,
        metadata=_METADATA_SHAPE.validate_python(payload["metadata"]),
        sources={name: _SOURCE_SHAPE.validate_python(payload["sources"][name]) for name in state.sources},
        nodes=tuple(_NODE_SHAPE.validate_python(absent_node_fields | node) for node in payload["nodes"]),
        edges=tuple(_EDGE_SHAPE.validate_python(edge) for edge in payload["edges"]),
        outputs=tuple(_OUTPUT_SHAPE.validate_python(output) for output in payload["outputs"]),
    )
    if canonical_json(payload) != canonical_json(reconstructed.to_dict()):
        raise ValueError("Recovery checkpoint shape does not round-trip exactly")
    return reconstructed


def dangling_edge_ids(state: CompositionState) -> tuple[str, ...]:
    """Identify each edge needing repair once, in candidate order."""
    # The default source slot stays addressable in an unfinished draft.
    node_ids = {node.id for node in state.nodes}
    valid_from = node_ids | set(state.sources) | {"source"}
    valid_to = node_ids | {output.name for output in state.outputs}
    return tuple(edge.id for edge in state.edges if edge.from_node not in valid_from or edge.to_node not in valid_to)


@dataclass(frozen=True, slots=True)
class ComponentNameClash:
    """One name or ID that a candidate gives to more than one component."""

    reason: Literal["duplicate_node_id", "duplicate_output_name", "duplicate_edge_id", "graph_namespace_collision"]
    name: str
    source: bool = False
    node_type: str | None = None
    output: bool = False

    def sentence(self) -> str:
        return _CLASH_SENTENCES[self.reason].format(name=self.name, users=self.describe_users())

    def describe_users(self) -> str:
        """Name the kinds of component that share this name."""
        users = ["a source"] if self.source else []
        if self.node_type is not None:
            users.append(f"a node of type {self.node_type}")
        if self.output:
            users.append("an output")
        return " and ".join(users)


def component_name_clashes(state: CompositionState) -> tuple[ComponentNameClash, ...]:
    """Identify each repeated or shared name once, in candidate order within its reason."""
    clashes = [ComponentNameClash("duplicate_node_id", name) for name in _repeated(node.id for node in state.nodes)]
    clashes += [ComponentNameClash("duplicate_output_name", name) for name in _repeated(output.name for output in state.outputs)]
    clashes += [ComponentNameClash("duplicate_edge_id", name) for name in _repeated(edge.id for edge in state.edges)]
    node_types = {node.id: node.node_type for node in state.nodes}
    output_names = {output.name for output in state.outputs}
    for name in dict.fromkeys((*state.sources, *node_types)):
        is_source, is_node, is_output = name in state.sources, name in node_types, name in output_names
        if is_source + is_node + is_output > 1:
            clashes.append(
                ComponentNameClash(
                    "graph_namespace_collision",
                    name,
                    source=is_source,
                    node_type=node_types[name] if is_node else None,
                    output=is_output,
                )
            )
    return tuple(clashes)


def _repeated(names: Iterable[str]) -> tuple[str, ...]:
    return tuple(name for name, count in Counter(names).items() if count > 1)


_CLASH_SENTENCES = {
    "duplicate_node_id": "More than one node has the ID '{name}'.",
    "duplicate_output_name": "More than one output has the name '{name}'.",
    "duplicate_edge_id": "More than one edge has the ID '{name}'.",
    "graph_namespace_collision": "The name '{name}' is used by {users}.",
}


def checkpoint_identity_problems(state: CompositionState) -> tuple[tuple[str, str], ...]:
    """Every intrinsic identity and editor reference the editor cannot take, as its code and a sentence for the author.

    Partial drafts are allowed. The sentences hold candidate names, so only
    the author of the candidate may receive them.
    """
    problems: list[tuple[str, str]] = [(clash.reason, clash.sentence()) for clash in component_name_clashes(state)]
    for source_name in state.sources:
        try:
            validate_composer_source_name(source_name)
        except ValueError as exc:
            problems.append(("source_name_invalid", str(exc)))
    for output in state.outputs:
        try:
            validate_composer_output_name(output.name)
        except ValueError as exc:
            problems.append(("output_name_invalid", str(exc)))
    for problem in _routing_label_errors(sources=state.sources, nodes=state.nodes, outputs=state.outputs):
        if problem.error_code == "connection_label_invalid" and problem.rejected_name == _DISCARD_ROUTE_TARGET:
            problems.append(("connection_label_invalid", problem.message))
    for node in state.nodes:
        node_id_error = _composer_node_id_validation_message(node.id, node.node_type)
        if node_id_error is not None:
            problems.append(("node_id_invalid", node_id_error))
        if node.id == "source" or node.id.startswith("source:"):
            problems.append(("reserved_node_id", f"The node ID '{node.id}' is reserved for a source."))
        structural_error = structural_node_plugin_error(node)
        if structural_error is not None:
            problems.append(("structural_node_plugin_forbidden", structural_error))
        queue_error = queue_node_contract_error(node)
        if queue_error is not None:
            problems.append(("queue_shape_invalid", queue_error))
    if any(not edge.id.strip() for edge in state.edges):
        problems.append(("edge_id_invalid", "An edge has no ID."))
    problems += [
        ("edge_unknown_node", f"The edge '{edge_id}' leads from or to a part that does not exist.") for edge_id in dangling_edge_ids(state)
    ]
    return tuple(problems)


def qualify_editable_checkpoint(state: CompositionState) -> EditableCheckpointQualification:
    """Qualify an owned snapshot for graph editing, not execution or approval.

    Missing sources, sinks, routes, credentials, external resources and review
    decisions are legitimate unfinished work. Duplicate identities, malformed
    spec fields, dangling rendered edges and non-serializable option values
    cannot be faithfully restored into the editor. No candidate content or raw
    exception text is included in the returned diagnostic codes.

    An ineligible candidate is an explicit result: callers may abandon it and
    recover another checkpoint without capturing or persisting the bad draft.
    """
    if not _checkpoint_has_owned_sections(state):
        return EditableCheckpointQualification(False, ("checkpoint_sections_malformed",))
    try:
        reconstructed = _reconstruct_checkpoint_shapes(state)
    except ValidationError:
        return EditableCheckpointQualification(False, ("checkpoint_spec_malformed",))
    except (TypeError, ValueError, OverflowError, RecursionError):
        return EditableCheckpointQualification(False, ("checkpoint_not_representable",))
    failures = tuple(sorted({code for code, _ in checkpoint_identity_problems(reconstructed)}))
    return EditableCheckpointQualification(not failures, failures)
