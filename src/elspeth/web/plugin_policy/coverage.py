"""Adjacent required-control coverage for web-authored model steps."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, cast

from elspeth.contracts.freeze import freeze_fields
from elspeth.contracts.plugin_capabilities import ControlRole, PluginCapability
from elspeth.contracts.trust_boundary import observation_boundary
from elspeth.core.dynaconf_normalization import output_name_in_a_run
from elspeth.plugins.infrastructure.base import BaseTransform
from elspeth.plugins.infrastructure.manager import PluginNotFoundError, get_shared_plugin_manager
from elspeth.plugins.transforms.llm import generated_text_output_fields, query_input_fields
from elspeth.web.composer._producer_resolver import published_success_connection, source_producer_id
from elspeth.web.composer.state import (
    CompositionState,
    NodeSpec,
    SourceSpec,
    _coalesce_branch_connections,
    _coalesce_branch_names,
)

_DISCARD = "discard"
_FORK = "fork"
IMAGE_INPUT_REPAIR = "Read the text out of the document first, check it with the prompt shield, then give the text to the model."


@dataclass(frozen=True, slots=True)
class OutputStreamGraph:
    """Canonical producer/consumer indexes for authored stream names."""

    producers_by_stream: Mapping[str, tuple[NodeSpec, ...]]
    queue_predecessors: Mapping[str, tuple[NodeSpec, ...]]
    consumers_by_stream: Mapping[str, tuple[NodeSpec, ...]]
    sources_by_stream: Mapping[str, tuple[str, ...]]
    joins: frozenset[str]

    def __post_init__(self) -> None:
        freeze_fields(self, "producers_by_stream", "queue_predecessors", "consumers_by_stream", "sources_by_stream")


@dataclass(frozen=True, slots=True)
class _ProtectedFields:
    """Known prompt fields plus whether that set is statically complete."""

    fields: frozenset[str]
    provable: bool


@dataclass(frozen=True, slots=True)
class ControlCoverageFinding:
    """One model site that lacks the required adjacent control coverage."""

    component_id: str
    component_type: Literal["source", "transform"]
    capability: PluginCapability
    role: ControlRole
    reason: Literal[
        "input_not_dominated",
        "input_fields_unprovable",
        "input_media_unsupported",
        "output_not_post_dominated",
        "output_error_route_not_post_dominated",
        "output_validation_failure_route_not_post_dominated",
        "partial_group_required_control",
        "inter_query_control_required",
    ]
    uncovered_stream: str | None = None
    protected_fields: tuple[str, ...] = ()
    neighbor_steps: tuple[str, ...] = ()
    neighbor_streams: tuple[str, ...] = ()
    group_id: str | None = None
    branch_id: str | None = None
    group_kind: Literal["join", "collector"] | None = None
    group_opener_id: str | None = None
    affected_model_steps: tuple[str, ...] = ()
    branch_model_fields: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class InputControlGap:
    """The adjacent input-control proof that failed for one model step."""

    step_id: str | None
    unchecked_fields: tuple[str, ...] = ()
    neighbor_steps: tuple[str, ...] = ()
    neighbor_streams: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _OutputCoverage:
    covered: bool
    control_ids: frozenset[str]
    neighbor_steps: frozenset[str]
    neighbor_streams: frozenset[str]
    queue_steps: frozenset[str]


@dataclass(frozen=True, slots=True)
class _OutputSite:
    component_id: str
    component_type: Literal["source", "transform"]
    protected_fields: frozenset[str] | None
    coverage: _OutputCoverage
    validation_failure_stream: str | None = None
    error_stream: str | None = None


def build_output_stream_graph(nodes: Sequence[NodeSpec], sources: Mapping[str, SourceSpec]) -> OutputStreamGraph:
    """Build insertion-order-independent queue-aware stream indexes."""
    queue_ids = {node.id for node in nodes if node.node_type == "queue"}
    joins = frozenset(_connection_name(node.id) for node in nodes if node.node_type in ("coalesce", "row_union"))
    ordinary: dict[str, dict[str, NodeSpec]] = {}
    queue_predecessors: dict[str, dict[str, NodeSpec]] = {queue_id: {} for queue_id in queue_ids}
    consumers: dict[str, dict[str, NodeSpec]] = {}

    def register_first(index: dict[str, dict[str, NodeSpec]], stream: str, node: NodeSpec) -> None:
        if stream not in index:
            index[stream] = {}
        if node.id not in index[stream]:
            index[stream][node.id] = node

    def register(stream: str | None, producer: NodeSpec) -> None:
        if not stream:
            return
        if stream in queue_ids and producer.id != stream:
            register_first(queue_predecessors, stream, producer)
        else:
            register_first(ordinary, stream, producer)

    for node in nodes:
        for stream in _node_output_streams(node, joins):
            register(stream, node)
        for stream in _node_input_streams(node):
            if stream:
                register_first(consumers, stream, node)

    for node in nodes:
        if node.node_type == "queue":
            ordinary[node.id] = {node.id: node}

    sources_by_stream: dict[str, list[str]] = {}
    for source_name in sorted(sources):
        if (published := _valid_source_stream(sources[source_name].on_success)) is not None:
            sources_by_stream.setdefault(published, []).append(source_name)

    return OutputStreamGraph(
        producers_by_stream={stream: tuple(entries[key] for key in sorted(entries)) for stream, entries in ordinary.items()},
        queue_predecessors={stream: tuple(entries[key] for key in sorted(entries)) for stream, entries in queue_predecessors.items()},
        consumers_by_stream={stream: tuple(entries[key] for key in sorted(entries)) for stream, entries in consumers.items()},
        sources_by_stream={stream: tuple(names) for stream, names in sources_by_stream.items()},
        joins=joins,
    )


def _control_class(node: NodeSpec) -> type[BaseTransform] | None:
    if node.plugin is None:
        return None
    try:
        plugin_cls = cast("type[BaseTransform]", get_shared_plugin_manager().get_transform_by_name(node.plugin))
    except PluginNotFoundError:
        return None
    return plugin_cls


def _control_scan_scope(node: NodeSpec) -> Literal["all"] | frozenset[str] | None:
    plugin_cls = _control_class(node)
    if plugin_cls is None:
        return None
    return plugin_cls.control_scan_scope(node.options)


def node_has_blocking_control(
    node: NodeSpec,
    capability: PluginCapability,
    role: ControlRole,
    *,
    protected_fields: frozenset[str] | None = None,
) -> bool:
    """Credit only registered typed blocking controls with effective config."""
    plugin_cls = _control_class(node)
    if plugin_cls is None or not plugin_cls.is_effective_blocking_control(capability=capability, role=role, options=node.options):
        return False
    if protected_fields is None:
        return True
    scope = _control_scan_scope(node)
    return scope == "all" or (isinstance(scope, frozenset) and bool(protected_fields) and protected_fields.issubset(scope))


def _control_covers_field(node: NodeSpec, capability: PluginCapability, role: ControlRole, field: str | None) -> bool:
    if not node_has_blocking_control(node, capability, role):
        return False
    scope = _control_scan_scope(node)
    return scope == "all" or (field is not None and isinstance(scope, frozenset) and field in scope)


@observation_boundary(
    tier=3,
    source="NodeSpec carrying web-authored LLM input declarations",
    source_param="node",
    suppresses=("R1", "R5"),
    invariant="returns provable=False for every malformed or whole-row declaration and never raises",
)
def _llm_input_fields(node: NodeSpec) -> _ProtectedFields:
    """Return the exact row fields the model declaration makes prompt-visible."""
    declared = node.options.get("required_input_fields")
    if not isinstance(declared, Sequence) or isinstance(declared, (str, bytes)) or len(declared) == 0:
        return _ProtectedFields(frozenset(), False)
    if any(not isinstance(field, str) or not field.strip() for field in declared):
        return _ProtectedFields(frozenset(), False)
    fields = set(cast("Sequence[str]", declared))
    query_fields = query_input_fields(node.options)
    if query_fields is None:
        return _ProtectedFields(frozenset(fields), False)
    fields.update(query_fields.external)
    return _ProtectedFields(frozenset(fields), True)


def _may_read_earlier_answers(node: NodeSpec) -> bool:
    """Options that leave it open count as yes."""
    if node.options.get("query_input_mode", "upstream") == "upstream":
        return False
    fields = query_input_fields(node.options)
    return fields is None or bool(fields.earlier_answers)


def llm_sends_images(node: NodeSpec) -> bool:
    """Return whether image_inputs is present and not null or an empty list."""
    configured = node.options["image_inputs"] if "image_inputs" in node.options else None
    return configured is not None and not (type(configured) in (list, tuple) and len(configured) == 0)


def _llm_output_fields(node: NodeSpec) -> frozenset[str] | None:
    """Ask the model plugin for every raw or structured text field it writes."""
    return generated_text_output_fields(node.options)


def _llm_source_output_fields(source: SourceSpec) -> frozenset[str] | None:
    """Ask the model plugin for every raw or structured source text field."""
    return generated_text_output_fields(source.options) if isinstance(source.options, Mapping) else None


def transform_plugin_has_capability(plugin: str | None, capability: PluginCapability) -> bool:
    if plugin is None:
        return False
    try:
        plugin_cls = get_shared_plugin_manager().get_transform_by_name(plugin)
    except PluginNotFoundError:
        return False
    return any(declaration.capability is capability for declaration in plugin_cls.policy_capabilities)


def node_has_capability(node: NodeSpec, capability: PluginCapability) -> bool:
    return transform_plugin_has_capability(node.plugin, capability)


def source_has_capability(source: SourceSpec, capability: PluginCapability) -> bool:
    if type(source.plugin) is not str:
        return False
    try:
        plugin_cls = get_shared_plugin_manager().get_source_by_name(source.plugin)
    except PluginNotFoundError:
        return False
    return any(declaration.capability is capability for declaration in plugin_cls.policy_capabilities)


def _source_component_id(source_name: str) -> str:
    return source_producer_id(source_name)


def _stable_source_items(state: CompositionState) -> tuple[tuple[str, SourceSpec], ...]:
    return tuple(sorted(state.sources.items(), key=lambda item: item[0]))


def _valid_source_stream(value: object) -> str | None:
    return _connection_name(value) or None


def _is_transparent_check(node: NodeSpec) -> bool:
    """A typed check is transparent only when its runtime class promises pass-through."""
    if not (node_has_capability(node, PluginCapability.PROMPT_SHIELD) or node_has_capability(node, PluginCapability.CONTENT_SAFETY)):
        return False
    plugin_cls = _control_class(node)
    return plugin_cls is not None and plugin_cls.passes_through_input is True


def _is_adjacent_passthrough(node: NodeSpec) -> bool:
    """The closed set allowed after a model and before its required control."""
    structural = node.node_type in ("queue", "row_union") or (node.node_type == "gate" and node.plugin is None)
    return structural or _is_transparent_check(node)


def _is_input_adjacent_passthrough(node: NodeSpec) -> bool:
    """The closed set allowed after a required control and before its model.

    A union is allowed because the walk follows every branch into it and each
    field keeps its name. A nested merge puts a whole branch row under a new
    name, so fields the control did not name come along. A transform belongs
    here only when it changes no value and adds no field.
    """
    if node.node_type == "coalesce":
        return node.merge == "union"
    unchanged = node.node_type == "transform" and node.plugin in ("passthrough", "keyword_filter")
    return unchanged or _is_adjacent_passthrough(node)


def _upstream_nodes_until(stream: str, opener_id: str, graph: OutputStreamGraph) -> tuple[NodeSpec, ...]:
    """Return every node on a closer arm, stopping at its group opener."""
    stack = list(graph.producers_by_stream[stream] if stream in graph.producers_by_stream else ())
    seen: set[str] = set()
    found: list[NodeSpec] = []
    while stack:
        node = stack.pop()
        if node.id == opener_id or node.id in seen:
            continue
        seen.add(node.id)
        found.append(node)
        stack.extend(producer for producer in producers_into(node, graph) if producer is not None)
    return tuple(sorted(found, key=lambda node: node.id))


def _field_is_branch_model_output(control: NodeSpec, field: str, opener_id: str, graph: OutputStreamGraph) -> bool:
    """Prove every path to one checked field ends at an in-group model writer."""
    stack: list[tuple[NodeSpec | None, bool]] = [(producer, False) for producer in producers_into(control, graph)]
    active: set[str] = set()
    proven: set[str] = set()
    while stack:
        producer, leaving = stack.pop()
        if producer is None or producer.id == opener_id:
            return False
        if leaving:
            active.remove(producer.id)
            proven.add(producer.id)
            continue
        if producer.id in active:
            return False
        if producer.id in proven:
            continue
        if node_has_capability(producer, PluginCapability.LLM):
            fields = _llm_output_fields(producer)
            if fields is None or field not in fields:
                return False
            proven.add(producer.id)
            continue
        if not _is_input_adjacent_passthrough(producer):
            return False
        active.add(producer.id)
        stack.append((producer, True))
        stack.extend((way, False) for way in producers_into(producer, graph))
    return bool(proven)


def _partial_group_findings(
    state: CompositionState,
    capability: PluginCapability,
    graph: OutputStreamGraph,
) -> tuple[ControlCoverageFinding, ...]:
    """Find required checks inside groups whose policy can release without them.

    The model that a check serves may be in the branch, before the split or
    after the join. Only a pipeline without a model needs no check.
    """
    if not any(source_has_capability(source, PluginCapability.LLM) for source in state.sources.values()) and not any(
        node_has_capability(node, PluginCapability.LLM) for node in state.nodes
    ):
        return ()
    groups: list[tuple[NodeSpec, NodeSpec, tuple[tuple[str, str], ...], Literal["join", "collector"]]] = []
    node_by_id = {node.id: node for node in state.nodes}
    for closer in state.nodes:
        if closer.node_type == "coalesce" and closer.policy != "require_all" and closer.branches:
            branches = tuple(zip(_coalesce_branch_names(closer.branches), _coalesce_branch_connections(closer.branches), strict=True))
            roster = frozenset(name for name, _connection in branches)
            openers = [node for node in state.nodes if node.node_type == "gate" and frozenset(node.fork_to or ()) == roster]
            if len(openers) == 1:
                groups.append((closer, openers[0], branches, "join"))
        elif closer.node_type == "collector" and closer.scope_policy == "best_effort" and closer.scope_opener:
            opener = node_by_id[closer.scope_opener] if closer.scope_opener in node_by_id else None
            if opener is not None:
                groups.append((closer, opener, ((closer.scope_name or closer.id, closer.input),), "collector"))

    role = ControlRole.INPUT if capability is PluginCapability.PROMPT_SHIELD else ControlRole.OUTPUT
    findings: list[ControlCoverageFinding] = []
    for closer, opener, branches, group_kind in groups:
        for branch_id, connection in branches:
            branch_nodes = _upstream_nodes_until(connection, opener.id, graph)
            model_nodes = tuple(node for node in branch_nodes if node_has_capability(node, PluginCapability.LLM))
            model_fields: frozenset[str] = frozenset().union(*(_llm_output_fields(node) or frozenset() for node in model_nodes))
            for control in branch_nodes:
                if not node_has_blocking_control(control, capability, role):
                    continue
                scope = _control_scan_scope(control)
                proven = frozenset(field for field in model_fields if _field_is_branch_model_output(control, field, opener.id, graph))
                if isinstance(scope, frozenset) and bool(scope) and scope.issubset(proven):
                    continue
                findings.append(
                    ControlCoverageFinding(
                        component_id=control.id,
                        component_type="transform",
                        capability=capability,
                        role=role,
                        reason="partial_group_required_control",
                        protected_fields=tuple(sorted(scope)) if isinstance(scope, frozenset) else (),
                        group_id=closer.id,
                        branch_id=branch_id,
                        group_kind=group_kind,
                        group_opener_id=opener.id,
                        affected_model_steps=tuple(node.id for node in model_nodes),
                        branch_model_fields=tuple(sorted(proven)),
                    )
                )
    return tuple(findings)


def control_coverage_findings(state: CompositionState, capability: PluginCapability) -> tuple[ControlCoverageFinding, ...]:
    """Return one stable finding for each model site lacking adjacent coverage."""
    if capability not in (PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY):
        return ()
    graph = build_output_stream_graph(state.nodes, state.sources)
    sink_streams = frozenset(name for output in state.outputs for name in (output.name, output_name_in_a_run(output.name)))
    role = ControlRole.INPUT if capability is PluginCapability.PROMPT_SHIELD else ControlRole.OUTPUT
    inter_query_findings = [
        ControlCoverageFinding(node.id, "transform", capability, role, "inter_query_control_required")
        for node in state.nodes
        if node_has_capability(node, PluginCapability.LLM) and _may_read_earlier_answers(node)
    ]
    if capability is PluginCapability.PROMPT_SHIELD:
        findings = inter_query_findings
        for node in state.nodes:
            if not node_has_capability(node, PluginCapability.LLM):
                continue
            if llm_sends_images(node):
                findings.append(
                    ControlCoverageFinding(
                        component_id=node.id,
                        component_type="transform",
                        capability=capability,
                        role=ControlRole.INPUT,
                        reason="input_media_unsupported",
                    )
                )
                continue
            input_fields = _llm_input_fields(node)
            gap = prompt_shield_input_gap(node, graph)
            if gap is None:
                continue
            findings.append(
                ControlCoverageFinding(
                    component_id=node.id,
                    component_type="transform",
                    capability=capability,
                    role=ControlRole.INPUT,
                    reason="input_not_dominated" if input_fields.provable else "input_fields_unprovable",
                    protected_fields=tuple(sorted(input_fields.fields)),
                    neighbor_steps=gap.neighbor_steps,
                    neighbor_streams=gap.neighbor_streams,
                )
            )
        findings.extend(_partial_group_findings(state, capability, graph))
        return tuple(findings)

    sites: list[_OutputSite] = []
    for source_name, source in _stable_source_items(state):
        if not source_has_capability(source, PluginCapability.LLM):
            continue
        source_fields = _llm_source_output_fields(source)
        stream = _valid_source_stream(source.on_success)
        coverage = _output_coverage((stream,) if stream is not None else (), source_fields, graph, sink_streams)
        failure = (
            source.on_validation_failure if type(source.on_validation_failure) is str and source.on_validation_failure != _DISCARD else None
        )
        sites.append(_OutputSite(_source_component_id(source_name), "source", source_fields, coverage, validation_failure_stream=failure))

    for node in state.nodes:
        if not node_has_capability(node, PluginCapability.LLM):
            continue
        output_fields = _llm_output_fields(node)
        coverage = _output_coverage(_node_success_output_streams(node), output_fields, graph, sink_streams)
        error = _connection_name(node.on_error) if node.on_error else None
        ends_at_join = error in graph.joins - sink_streams and node.node_type in ("transform", "gate")
        error_stream = error if error and error != _DISCARD and not ends_at_join else None
        sites.append(_OutputSite(node.id, "transform", output_fields, coverage, error_stream=error_stream))

    # One explicit-scope control after a fan-in cannot safely satisfy model
    # sites that write different field sets: a row from either arm lacks the
    # other arm's generated field. An all-fields control inspects what exists
    # and is therefore the one valid shared form.
    users: dict[str, list[_OutputSite]] = {}
    for site in sites:
        if site.coverage.covered:
            for control_id in site.coverage.control_ids:
                users.setdefault(control_id, []).append(site)
    controls = {node.id: node for node in state.nodes}
    shared_conflicts: set[tuple[str, str]] = set()
    for control_id, control_sites in users.items():
        field_sets = {site.protected_fields for site in control_sites}
        control = controls[control_id] if control_id in controls else None
        if len(field_sets) > 1 and control is not None and _control_scan_scope(control) != "all":
            shared_conflicts.update((site.component_type, site.component_id) for site in control_sites)

    findings = inter_query_findings
    for site in sites:
        shared = (site.component_type, site.component_id) in shared_conflicts
        success_covered = site.coverage.covered and not shared
        queue_neighbors = site.coverage.queue_steps if shared else frozenset()
        reasons: list[
            tuple[
                Literal[
                    "output_not_post_dominated",
                    "output_error_route_not_post_dominated",
                    "output_validation_failure_route_not_post_dominated",
                ],
                str | None,
            ]
        ] = []
        if not success_covered:
            reasons.append(("output_not_post_dominated", None))
        if site.error_stream is not None:
            reasons.append(("output_error_route_not_post_dominated", site.error_stream))
        if site.validation_failure_stream is not None:
            reasons.append(("output_validation_failure_route_not_post_dominated", site.validation_failure_stream))
        for reason, uncovered_stream in reasons:
            findings.append(
                ControlCoverageFinding(
                    component_id=site.component_id,
                    component_type=site.component_type,
                    capability=capability,
                    role=ControlRole.OUTPUT,
                    reason=reason,
                    uncovered_stream=uncovered_stream,
                    protected_fields=tuple(sorted(site.protected_fields or ())),
                    neighbor_steps=tuple(sorted(site.coverage.neighbor_steps | queue_neighbors)),
                    neighbor_streams=tuple(sorted(site.coverage.neighbor_streams)),
                )
            )
    findings.extend(_partial_group_findings(state, capability, graph))
    return tuple(findings)


def control_coverage_repair(finding: ControlCoverageFinding) -> str:
    """Render the one adjacent placement that closes this finding."""
    if finding.reason == "partial_group_required_control":
        if finding.group_kind == "collector":
            return (
                f"Required check {finding.component_id!r} is inside partial collector {finding.group_id!r}. "
                f"Use require_all, or move the model and its required check before {finding.group_opener_id!r}, "
                "the step that opens the group."
            )
        if finding.branch_model_fields:
            fields = ", ".join(finding.branch_model_fields)
            return (
                f"Required check {finding.component_id!r} is inside branch {finding.branch_id!r} of partial group "
                f"{finding.group_id!r}. Use require_all, or let the check read only the model's answers (fields [{fields}])."
            )
        return (
            f"Required check {finding.component_id!r} is inside branch {finding.branch_id!r} of partial group "
            f"{finding.group_id!r}. Use require_all or, when the text exists before the split and isn't checked there yet, put the check there."
        )
    if finding.reason == "inter_query_control_required":
        return "Make two model steps and put the required control between them."
    if finding.reason == "input_media_unsupported":
        return f'The step "{finding.component_id}" sends images to the model, and no prompt shield can read images. {IMAGE_INPUT_REPAIR}'
    if finding.reason == "output_error_route_not_post_dominated":
        return f"Set {finding.component_id!r} on_error to 'discard'."
    if finding.reason == "output_validation_failure_route_not_post_dominated":
        return f"Set {finding.component_id!r} on_validation_failure to 'discard'."
    if finding.reason == "input_fields_unprovable":
        repair = (
            f"Name every row field the prompt of {finding.component_id!r} reads in its required_input_fields, and put the "
            "same fields into the prompt shield step directly before it. A shield that accepts fields: 'all' can use that "
            "instead."
        )
        if finding.neighbor_steps:
            repair += f" Move {_bounded_neighbor_text(finding.neighbor_steps)} before the prompt shield step."
        return (
            f"{repair} If one shield cannot name every field at once, use consecutive prompt shield steps directly before "
            f"{finding.component_id!r}."
        )
    field_text = "fields [" + ", ".join(finding.protected_fields) + "]"
    control = "prompt shield" if finding.role is ControlRole.INPUT else "content safety"
    direction = "before" if finding.role is ControlRole.INPUT else "after"
    move_direction = "before" if finding.role is ControlRole.INPUT else "behind"
    parts = [f"Put the {control} step directly {direction} {finding.component_id!r}, with {field_text}"]
    if finding.neighbor_steps:
        neighbors = _bounded_neighbor_text(finding.neighbor_steps)
        parts.append(f"move {neighbors} {move_direction} it")
    if finding.neighbor_streams:
        neighbors = _bounded_neighbor_text(finding.neighbor_streams)
        if finding.neighbor_steps:
            parts.append(f"cover the ways from {neighbors}")
        else:
            relation = "after" if finding.role is ControlRole.INPUT else "before"
            parts.append(f"place it {relation} {neighbors}")
    parts.append("use consecutive controls if the selected control cannot name every field at once")
    return "; ".join(parts) + "."


_MAX_NAMED_NEIGHBORS = 3


def _bounded_neighbor_text(values: tuple[str, ...]) -> str:
    shown = ", ".join(repr(value) for value in values[:_MAX_NAMED_NEIGHBORS])
    remaining = len(values) - _MAX_NAMED_NEIGHBORS
    return f"{shown} and {remaining} more" if remaining > 0 else shown


def _output_coverage(
    starts: Sequence[str],
    fields: frozenset[str] | None,
    graph: OutputStreamGraph,
    sink_streams: frozenset[str],
) -> _OutputCoverage:
    controls: set[str] = set()
    steps: set[str] = set()
    streams: set[str] = set()
    queues: set[str] = set()
    terminal = False
    for field in sorted(fields) if fields else (None,):
        frontier = list(starts)
        seen: set[tuple[str, str | None]] = set()
        if not frontier:
            streams.add("no success stream")
        while frontier:
            stream = frontier.pop()
            key = (stream, field)
            if key in seen:
                continue
            seen.add(key)
            if stream in graph.queue_predecessors:
                queues.add(stream)
            if stream in sink_streams:
                streams.add(stream)
                continue
            consumers = graph.consumers_by_stream[stream] if stream in graph.consumers_by_stream else ()
            if not consumers:
                streams.add(stream)
                continue
            for consumer in consumers:
                if _control_covers_field(consumer, PluginCapability.CONTENT_SAFETY, ControlRole.OUTPUT, field):
                    controls.add(consumer.id)
                    continue
                if not _is_adjacent_passthrough(consumer):
                    steps.add(consumer.id)
                    continue
                outputs = _node_success_output_streams(consumer)
                if not node_has_capability(consumer, PluginCapability.CONTENT_SAFETY):
                    outputs = _node_output_streams(consumer, graph.joins - sink_streams)
                if outputs:
                    frontier.extend(outputs)
                elif consumer.node_type == "gate" and consumer.routes and _DISCARD in consumer.routes.values():
                    terminal = True
                else:
                    steps.add(consumer.id)
    return _OutputCoverage(
        (bool(controls) or terminal) and not steps and not streams,
        frozenset(controls),
        frozenset(steps),
        frozenset(streams),
        frozenset(queues),
    )


def prompt_shield_input_gap(node: NodeSpec, graph: OutputStreamGraph) -> InputControlGap | None:
    """The one adjacency check shared by REQUIRED policy and advisory UI."""
    protected = _llm_input_fields(node)
    fields: tuple[str | None, ...] = tuple(sorted(protected.fields)) if protected.provable and protected.fields else (None,)
    neighbor_steps: set[str] = set()
    neighbor_streams: set[str] = set()
    adjacent_steps: set[str] = set()
    incomplete_controls: dict[str, set[str]] = {}
    for field in fields:
        active: set[int] = set()
        proven: set[int] = set()
        immediate = producers_into(node, graph)
        adjacent_steps.update(producer.id for producer in immediate if producer is not None)
        stack: list[tuple[NodeSpec | None, NodeSpec, bool]] = [(producer, node, False) for producer in reversed(immediate)]
        while stack:
            producer, consumer, leaving = stack.pop()
            if producer is None:
                direct_sources = sources_into(consumer, graph)
                if direct_sources:
                    neighbor_streams.update(_source_component_id(name) for name in direct_sources)
                else:
                    neighbor_streams.update(_node_input_streams(consumer) or (consumer.id,))
                continue
            key = id(producer)
            if leaving:
                active.remove(key)
                proven.add(key)
                continue
            if key in active:
                neighbor_steps.add(producer.id)
                continue
            if key in proven:
                continue
            if _control_covers_field(producer, PluginCapability.PROMPT_SHIELD, ControlRole.INPUT, field):
                proven.add(key)
                continue
            if node_has_blocking_control(producer, PluginCapability.PROMPT_SHIELD, ControlRole.INPUT):
                missing = incomplete_controls.setdefault(producer.id, set())
                if field is not None:
                    missing.add(field)
            if not _is_input_adjacent_passthrough(producer):
                neighbor_steps.add(producer.id)
                continue
            active.add(key)
            stack.append((producer, consumer, True))
            stack.extend((way, producer, False) for way in reversed(producers_into(producer, graph)))
    if not neighbor_steps and not neighbor_streams:
        return None
    if not neighbor_steps and not incomplete_controls:
        neighbor_steps.update(adjacent_steps)
    first_control = min(incomplete_controls) if incomplete_controls else None
    unchecked = tuple(sorted(incomplete_controls[first_control])) if first_control is not None else ()
    return InputControlGap(
        step_id=first_control or (min(neighbor_steps) if neighbor_steps else None),
        unchecked_fields=unchecked,
        neighbor_steps=tuple(sorted(neighbor_steps)),
        neighbor_streams=tuple(sorted(neighbor_streams)),
    )


def producers_into(node: NodeSpec, graph: OutputStreamGraph) -> tuple[NodeSpec | None, ...]:
    """Every way rows reach ``node``; ``None`` stands for an unhandled source way."""
    if node.node_type == "queue":
        predecessors = graph.queue_predecessors[node.id] if node.id in graph.queue_predecessors else ()
        return predecessors if predecessors and node.id not in graph.sources_by_stream else (*predecessors, None)
    ways: list[NodeSpec | None] = []
    for stream in _node_input_streams(node):
        if not stream:
            ways.append(None)
            continue
        producers = graph.producers_by_stream[stream] if stream in graph.producers_by_stream else ()
        ways.extend(producers)
        if not producers or (stream in graph.sources_by_stream and stream not in graph.queue_predecessors):
            ways.append(None)
    return tuple(ways) or (None,)


def sources_into(node: NodeSpec, graph: OutputStreamGraph) -> tuple[str, ...]:
    streams = (node.id,) if node.node_type == "queue" else tuple(s for s in _node_input_streams(node) if s not in graph.queue_predecessors)
    return tuple(sorted({name for stream in streams if stream in graph.sources_by_stream for name in graph.sources_by_stream[stream]}))


def declared_control_scan_scopes(node: NodeSpec) -> Literal["all"] | tuple[str, ...]:
    """Return the scope after the control plugin's own field validation."""
    scope = _control_scan_scope(node)
    if scope == "all":
        return "all"
    return tuple(sorted(scope)) if isinstance(scope, frozenset) else ()


def _connection_name(authored: object) -> str:
    return authored.strip() if type(authored) is str else ""


def _published_name(node: NodeSpec) -> str | None:
    published = published_success_connection(node)
    return published if published is None or node.node_type == "queue" else _connection_name(published)


def _node_success_output_streams(node: NodeSpec) -> tuple[str, ...]:
    """Every success/routing stream; error handling is a separate released rule."""
    streams: list[str] = []
    if (published := _published_name(node)) is not None:
        streams.append(published)
    if node.node_type == "gate" and node.routes:
        streams.extend(
            destination for destination in node.routes.values() if destination != _DISCARD and (destination != _FORK or not node.fork_to)
        )
    if node.node_type == "gate" and node.fork_to:
        streams.extend(_connection_name(branch) for branch in node.fork_to)
    return tuple(dict.fromkeys(stream for stream in streams if stream))


def _node_output_streams(node: NodeSpec, joins: frozenset[str] = frozenset()) -> tuple[str, ...]:
    """Every success, routing and independently authored error stream."""
    streams = list(_node_success_output_streams(node))
    if node.on_error:
        error_route = _connection_name(node.on_error)
        ends_at_its_join = error_route in joins and node.node_type in ("transform", "gate")
        if error_route != _DISCARD and not ends_at_its_join:
            streams.append(error_route)
    return tuple(dict.fromkeys(stream for stream in streams if stream))


def _node_input_streams(node: NodeSpec) -> tuple[str, ...]:
    if node.node_type == "queue":
        return ()
    if node.node_type in ("coalesce", "row_union"):
        return tuple(_connection_name(branch) for branch in _coalesce_branch_connections(node.branches))
    return (_connection_name(node.input),) if node.input else ()
