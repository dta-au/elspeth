"""Queue-aware typed graph coverage for required web controls."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol, cast

from elspeth.contracts.enums import Determinism
from elspeth.contracts.freeze import freeze_fields
from elspeth.contracts.plugin_capabilities import ControlRole, PluginCapability
from elspeth.contracts.trust_boundary import observation_boundary
from elspeth.core.dynaconf_normalization import output_name_in_a_run
from elspeth.core.expression_parser import ExpressionParser, ExpressionSecurityError, ExpressionSyntaxError
from elspeth.plugins.infrastructure.manager import PluginNotFoundError, get_shared_plugin_manager
from elspeth.web.composer._producer_resolver import published_success_connection, source_producer_id
from elspeth.web.composer.state import CompositionState, NodeSpec, SourceSpec, _coalesce_branch_connections

_DISCARD = "discard"
_FORK = "fork"


class _ControlEffectEvaluator(Protocol):
    @classmethod
    def is_effective_blocking_control(
        cls,
        *,
        capability: PluginCapability,
        role: ControlRole,
        options: Mapping[str, object],
    ) -> bool: ...


@dataclass(frozen=True, slots=True)
class OutputStreamGraph:
    """Canonical producer/consumer indexes for authored stream names.

    ``sources_by_stream`` names the sources that publish to a stream. A source
    is no node, so no other index holds it; :func:`producers_into` counts it.
    ``joins`` names every coalesce and row_union, see :func:`_node_output_streams`.
    """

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
class _OutputFieldState:
    protected: frozenset[str]
    carriers: frozenset[str]
    exposed: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class ControlCoverageFinding:
    """One uncovered required-control site, with enough detail to explain it.

    ``reason`` discriminates the diagnosis only — every variant is the same
    rejection with the same severity. ``output_error_route_not_post_dominated``
    is the narrow, fully-diagnosable output case: the node's own ``on_error``
    edge is the single uncovered stream, so the message can name the one
    authorable repair instead of a generic "not covered". The source-side
    ``output_validation_failure_route_not_post_dominated`` is the equivalent
    diagnosis for an unrepairable ``on_validation_failure`` route.
    ``uncovered_stream`` carries the offending target for either diagnosis.

    ``component_type`` keeps the stable component id nominal across every
    policy and execution validation boundary. ``source`` ids use the composer
    convention (``source`` or ``source:<name>``); transform ids are node ids.

    ``input_fields_unprovable`` is the second fully-diagnosable case: the
    node's protected field set is not an explicit declaration (its
    ``required_input_fields`` is ``[]``, the whole row, or absent), so a
    control scoped to a specific field list cannot be credited (only
    ``fields: all`` can). This reason remains authoritative even when the
    topology is also broken: ``input_not_dominated`` is auto-wirable, and
    auto-wiring from a guessed field list would install a control that still
    cannot cover what the template sees.
    ``protected_fields`` and ``scanned_fields`` carry the two sets the message
    can name; ``scanned_fields`` is populated only when a control structurally
    dominates, is diagnosis-only, and is never a credit decision.

    ``direct_queue_sources`` pairs a queue on the way into the node with a
    source that publishes straight to it, so that its rows meet no control
    before the queue. ``open_way`` says that the wiring is the cause: there is
    such a source, or one way into the node meets a control and another meets
    none. Diagnosis only as well.
    """

    component_id: str
    component_type: Literal["source", "transform"]
    capability: PluginCapability
    role: ControlRole
    reason: Literal[
        "input_not_dominated",
        "input_fields_unprovable",
        "output_not_post_dominated",
        "output_error_route_not_post_dominated",
        "output_validation_failure_route_not_post_dominated",
    ]
    uncovered_stream: str | None = None
    protected_fields: tuple[str, ...] = ()
    copied_fields: tuple[str, ...] = ()
    scanned_fields: tuple[str, ...] = ()
    direct_queue_sources: tuple[tuple[str, str], ...] = ()
    open_way: bool = False


def build_output_stream_graph(nodes: Sequence[NodeSpec], sources: Mapping[str, SourceSpec]) -> OutputStreamGraph:
    """Build insertion-order-independent queue-aware stream indexes."""
    queue_ids = {node.id for node in nodes if node.node_type == "queue"}
    joins = frozenset(_connection_name(node.id) for node in nodes if node.node_type in ("coalesce", "row_union"))
    ordinary: dict[str, dict[str, NodeSpec]] = {}
    queue_predecessors: dict[str, dict[str, NodeSpec]] = {queue_id: {} for queue_id in queue_ids}
    consumers: dict[str, dict[str, NodeSpec]] = {}

    def register_first(index: dict[str, dict[str, NodeSpec]], stream: str, node: NodeSpec) -> None:
        """Record ``node`` under ``stream`` unless that id is already indexed.

        First-wins on a repeated node id, spelled as an explicit membership
        test: the whole point of these indexes is that the answer does not
        depend on where a node sits in ``nodes``.
        """
        if stream not in index:
            index[stream] = {}
        entries = index[stream]
        if node.id not in entries:
            entries[node.id] = node

    def register(stream: str | None, producer: NodeSpec) -> None:
        if not stream:
            return
        if stream in queue_ids and producer.id != stream:
            register_first(queue_predecessors, stream, producer)
            return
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
        published = _valid_source_stream(sources[source_name].on_success)
        if published is not None:
            sources_by_stream.setdefault(published, []).append(source_name)

    return OutputStreamGraph(
        producers_by_stream={stream: tuple(entries[key] for key in sorted(entries)) for stream, entries in ordinary.items()},
        queue_predecessors={queue_id: tuple(entries[key] for key in sorted(entries)) for queue_id, entries in queue_predecessors.items()},
        consumers_by_stream={stream: tuple(entries[key] for key in sorted(entries)) for stream, entries in consumers.items()},
        sources_by_stream={stream: tuple(names) for stream, names in sources_by_stream.items()},
        joins=joins,
    )


def node_has_blocking_control(
    node: NodeSpec,
    capability: PluginCapability,
    role: ControlRole,
    *,
    protected_fields: frozenset[str] | None = None,
) -> bool:
    """Credit only registered typed blocking controls with effective config."""
    if node.plugin is None:
        return False
    try:
        plugin_cls = cast(
            "type[_ControlEffectEvaluator]",
            get_shared_plugin_manager().get_transform_by_name(node.plugin),
        )
    except PluginNotFoundError:
        return False
    effective = plugin_cls.is_effective_blocking_control(
        capability=capability,
        role=role,
        options=node.options,
    )
    if not effective:
        return False
    return protected_fields is None or _control_covers_fields(node, protected_fields)


@observation_boundary(
    tier=3,
    source="NodeSpec carrying web-authored control options (untrusted 'fields' scope value)",
    source_param="node",
    suppresses=("R1", "R5"),
    invariant=(
        "returns False (not credited) for any 'fields' scope value other than the literal string 'all' or a "
        "well-formed sequence of non-empty strings; never raises on a malformed scope. An ABSENT 'fields' key "
        "reads as None and takes that same not-credited path — the absent case is never a credit"
    ),
)
def _control_covers_fields(node: NodeSpec, protected_fields: frozenset[str]) -> bool:
    """Return whether a control scans every field whose content it protects.

    ``fields: all`` is decided FIRST because it is a superset of every
    protected set — provable or not — so it covers the empty set too. The
    empty-set bail-out below is the fail-closed rule for every OTHER scope: an
    empty protected set is not proof that no field needs protecting (an LLM
    node whose declaration is ``[]`` sees the whole row, and one with no
    provable declaration reads as the empty set — see ``_llm_input_fields``),
    so a control scoped to a specific field list cannot be credited against it.
    Ordering these the other way round rejected correctly-shielded pipelines
    outright (AWS acceptance run 2, R2-F17 / elspeth-5c0c09db31).
    """
    configured = node.options.get("fields")
    if configured == "all":
        return True
    if not protected_fields:
        return False
    if isinstance(configured, str):
        scanned_fields = frozenset({configured}) if configured.strip() else frozenset()
    elif isinstance(configured, Sequence) and not isinstance(configured, (str, bytes)):
        if any(not isinstance(field, str) or not field.strip() for field in configured):
            return False
        scanned_fields = frozenset(configured)
    else:
        return False
    return protected_fields.issubset(scanned_fields)


@observation_boundary(
    tier=3,
    source="NodeSpec carrying web-authored LLM options (untrusted required_input_fields and query definitions)",
    source_param="node",
    suppresses=("R1", "R5"),
    invariant=(
        "returns a _ProtectedFields with provable=False unless 'required_input_fields' is a non-empty sequence of "
        "non-empty strings, and whenever 'queries' or any query definition, its input_fields mapping, or a "
        "row-field name deviates from the expected shape; never raises on malformed options. An ABSENT "
        "'required_input_fields' is the plugin default (None: the template sees no field) and an absent 'queries' "
        "is a single-query node (LLMConfig.queries); neither is ever credited as a provable field set"
    ),
)
def _llm_input_fields(node: NodeSpec) -> _ProtectedFields:
    """The fields an LLM node's prompts can carry: its declaration, never what a template analysis found.

    At render a template's ``row`` (a query's ``row.source_row``) holds exactly
    the node's ``required_input_fields`` (ADR-051), and a query's
    ``input_fields`` values are read into its variables in the parent. So the
    protected set is the declaration plus every query's ``input_fields``
    values, whatever the template text reads. ``[]`` (the whole row) and an
    omitted or malformed declaration are not a provable set: only a control
    scanning ``fields: all`` can cover them.
    """
    declared = node.options.get("required_input_fields")
    if not isinstance(declared, Sequence) or isinstance(declared, (str, bytes)) or len(declared) == 0:
        return _ProtectedFields(frozenset(), False)
    if any(not isinstance(field, str) or not field.strip() for field in declared):
        return _ProtectedFields(frozenset(), False)
    fields = set(cast("Sequence[str]", declared))

    queries = node.options.get("queries")
    if queries is None:
        return _ProtectedFields(frozenset(fields), True)
    if not isinstance(queries, (Mapping, Sequence)) or isinstance(queries, (str, bytes)):
        return _ProtectedFields(frozenset(fields), False)
    # A mapping's query definitions are its VALUES; a value that is both a
    # Mapping and a Sequence keeps the mapping reading.
    definitions = tuple(queries.values()) if isinstance(queries, Mapping) else tuple(queries)
    for definition in definitions:
        if not isinstance(definition, Mapping):
            return _ProtectedFields(frozenset(fields), False)
        input_fields = definition.get("input_fields")
        if not isinstance(input_fields, Mapping):
            return _ProtectedFields(frozenset(fields), False)
        row_fields = tuple(input_fields.values())
        if any(not isinstance(field, str) or not field.strip() for field in row_fields):
            return _ProtectedFields(frozenset(fields), False)
        fields.update(cast("tuple[str, ...]", row_fields))
    return _ProtectedFields(frozenset(fields), True)


def _llm_output_fields(node: NodeSpec) -> frozenset[str]:
    """Return the raw model-response fields emitted by this LLM config."""
    return _llm_output_fields_from_options(node.options)


@observation_boundary(
    tier=3,
    source="NodeSpec.options for a web-authored LLM node (untrusted response_field/queries values)",
    source_param="options",
    suppresses=("R1", "R5"),
    invariant=(
        "returns an empty frozenset whenever response_field, or 'queries' (its keys, entries, or a query's "
        "'name'), deviates from the expected shape; never raises on malformed options. The 'llm_response' default "
        "for an absent response_field is the plugin's own declared default (LLMConfig.response_field, "
        "plugins/transforms/llm/base.py and plugins/sources/llm/config.py), so it names the field the node will "
        "actually write rather than assuming one; an absent 'queries' is a single-query node"
    ),
)
def _llm_output_fields_from_options(options: Mapping[str, object]) -> frozenset[str]:
    """Return only raw model-response fields, excluding operational diagnostics."""
    response_field = options.get("response_field", "llm_response")
    if not isinstance(response_field, str) or not response_field.strip():
        return frozenset()
    queries = options.get("queries")
    if queries is None:
        return frozenset({response_field})

    query_names: list[str] = []
    if isinstance(queries, Mapping):
        query_names.extend(name for name in queries if isinstance(name, str) and name.strip())
        if len(query_names) != len(queries):
            return frozenset()
    elif isinstance(queries, Sequence) and not isinstance(queries, (str, bytes)):
        for query in queries:
            if not isinstance(query, Mapping):
                return frozenset()
            name = query.get("name")
            if not isinstance(name, str) or not name.strip():
                return frozenset()
            query_names.append(name)
    else:
        return frozenset()
    return frozenset(f"{name}_{response_field}" for name in query_names)


@observation_boundary(
    tier=3,
    source="SourceSpec carrying web-authored/deserialized LLM source options (untrusted response_field value)",
    source_param="source",
    suppresses=("R1", "R5"),
    invariant=(
        "returns None whenever source.options or its response_field deviates from the expected shape; never raises "
        "on malformed options. An absent response_field takes the plugin's own declared default 'llm_response' "
        "(plugins/sources/llm/config.py), the field the source will actually write"
    ),
)
def _llm_source_output_fields(source: SourceSpec) -> frozenset[str] | None:
    """Return the one generated field, or ``None`` when options are malformed."""
    options: object = source.options
    if not isinstance(options, Mapping):
        return None
    response_field = options.get("response_field", "llm_response")
    if type(response_field) is not str or not response_field.strip():
        return None
    return frozenset({response_field})


def transform_plugin_has_capability(plugin: str | None, capability: PluginCapability) -> bool:
    """Resolve a transform capability through the nominal plugin registry."""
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
    """Resolve source capabilities through the nominal source registry."""
    if type(source.plugin) is not str:
        return False
    try:
        plugin_cls = get_shared_plugin_manager().get_source_by_name(source.plugin)
    except PluginNotFoundError:
        return False
    return any(declaration.capability is capability for declaration in plugin_cls.policy_capabilities)


def _source_component_id(source_name: str) -> str:
    """Return the stable component id for one source name."""
    return source_producer_id(source_name)


def _stable_source_items(state: CompositionState) -> tuple[tuple[str, SourceSpec], ...]:
    """Order source names lexically; ``CompositionState`` admits only text names."""
    return tuple(sorted(state.sources.items(), key=lambda item: item[0]))


def _valid_source_stream(value: object) -> str | None:
    """Return the name a run connects by, or ``None`` for anything but a non-empty string: fail closed."""
    return _connection_name(value) or None


def control_coverage_findings(
    state: CompositionState,
    capability: PluginCapability,
) -> tuple[ControlCoverageFinding, ...]:
    """Return one stable finding for each LLM lacking required coverage."""
    if capability not in (PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY):
        return ()
    graph = build_output_stream_graph(state.nodes, state.sources)
    source_items = _stable_source_items(state)
    # An output counts under the name as written and under the name a run gives it.
    sink_streams = frozenset(name for output in state.outputs for name in (output.name, output_name_in_a_run(output.name)))
    findings: list[ControlCoverageFinding] = []
    if capability is PluginCapability.CONTENT_SAFETY:
        for source_name, source in source_items:
            if not source_has_capability(source, PluginCapability.LLM):
                continue
            protected_fields = _llm_source_output_fields(source)
            uncovered_fields: dict[str, bool] = {}
            success_stream = _valid_source_stream(source.on_success)
            success_covered = (
                protected_fields is not None
                and success_stream is not None
                and _stream_proves_output_control(
                    success_stream,
                    graph,
                    sink_streams=sink_streams,
                    visited=frozenset(),
                    field_states=tuple(_OutputFieldState(*(frozenset({field}),) * 2) for field in protected_fields),
                    uncovered_fields=uncovered_fields,
                )
            )
            validation_failure_destination = source.on_validation_failure if type(source.on_validation_failure) is str else None
            validation_failure_covered = validation_failure_destination == "discard"
            if success_covered and validation_failure_covered:
                continue
            validation_failure_only = success_covered and not validation_failure_covered
            findings.append(
                ControlCoverageFinding(
                    component_id=_source_component_id(source_name),
                    component_type="source",
                    capability=capability,
                    role=ControlRole.OUTPUT,
                    reason=(
                        "output_validation_failure_route_not_post_dominated" if validation_failure_only else "output_not_post_dominated"
                    ),
                    uncovered_stream=validation_failure_destination if validation_failure_only else None,
                    protected_fields=tuple(sorted(uncovered_fields)),
                    copied_fields=tuple(sorted(field for field, copied in uncovered_fields.items() if copied)),
                )
            )
    for node in state.nodes:
        if not node_has_capability(node, PluginCapability.LLM):
            continue
        if capability is PluginCapability.PROMPT_SHIELD:
            input_fields = _llm_input_fields(node)
            if _input_control_gap(node, graph, protected_fields=input_fields, enforce_field_scope=True) is not None:
                # Only the diagnosis probe ignores the control's field scope.
                structurally_covered = _input_control_gap(node, graph, protected_fields=input_fields, enforce_field_scope=False) is None
                # Field sets are named only when a control provably dominates:
                # every control the scan then finds is a real dominator, so the
                # message cannot point at an irrelevant one.
                scanned_fields = _upstream_control_scan_scopes(node, graph, capability) if structurally_covered else None
                direct_queue_sources, open_way = _ways_past_the_control(node, graph, capability)
                findings.append(
                    ControlCoverageFinding(
                        component_id=node.id,
                        component_type="transform",
                        capability=capability,
                        role=ControlRole.INPUT,
                        reason=(
                            "input_fields_unprovable"
                            if not input_fields.provable or (not input_fields.fields and structurally_covered)
                            else "input_not_dominated"
                        ),
                        protected_fields=tuple(sorted(input_fields.fields)),
                        scanned_fields=scanned_fields or (),
                        direct_queue_sources=direct_queue_sources,
                        open_way=open_way,
                    )
                )
        else:
            protected_fields = _llm_output_fields(node)
            uncovered_fields = {}
            outputs = _node_output_streams(node, graph.joins - sink_streams)
            # Same predicate as before, evaluated per stream instead of through
            # a short-circuiting all(): ``covered`` is still "every authored
            # output stream is post-dominated by the control". The helpers are
            # pure, so dropping the short circuit changes cost on the failing
            # path only — never the verdict.
            uncovered = tuple(
                stream
                for stream in outputs
                if not _gate_route_drops(node, stream, graph, sink_streams)
                and not _stream_proves_output_control(
                    stream,
                    graph,
                    sink_streams=sink_streams,
                    visited=frozenset({node.id}),
                    field_states=tuple(_OutputFieldState(*(frozenset({field}),) * 2) for field in protected_fields),
                    uncovered_fields=uncovered_fields,
                )
            )
            if not outputs or uncovered:
                # Diagnosis only. The node's own on_error edge is singled out
                # when it is the SOLE uncovered stream, because that case has
                # exactly one authorable repair (on_error must name a sink,
                # 'discard' or the join of its own branch — engine invariant,
                # core/dag/builder.py — so no control can be interposed on an
                # error branch). Of these only a sink is an output stream; the
                # other two never land in ``uncovered``, so a failure elsewhere in the graph
                # keeps the general reason even when on_error is set.
                error_route = _connection_name(node.on_error) if node.on_error else None
                names_error_route = error_route is not None and error_route != _published_name(node) and uncovered == (error_route,)
                findings.append(
                    ControlCoverageFinding(
                        component_id=node.id,
                        component_type="transform",
                        capability=capability,
                        role=ControlRole.OUTPUT,
                        reason=("output_error_route_not_post_dominated" if names_error_route else "output_not_post_dominated"),
                        uncovered_stream=error_route if names_error_route else None,
                        protected_fields=tuple(sorted(uncovered_fields)),
                        copied_fields=tuple(sorted(field for field, copied in uncovered_fields.items() if copied)),
                    )
                )
    return tuple(findings)


def producers_into(node: NodeSpec, graph: OutputStreamGraph) -> tuple[NodeSpec | None, ...]:
    """Every way rows reach ``node``: one entry for each step that feeds one of its inputs.

    THE statement of which ways count. A queue is fed by whatever publishes to
    its id, a coalesce and a row_union by every branch, any other step by its
    ``input``. ``None`` stands for rows no step in the draft has handled: an
    input a source feeds, alone or beside steps, or a name nothing publishes.
    The result is never empty; a step without any input has the one entry
    ``None``.
    """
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
        # A source that feeds a queue is counted at the queue, not again here.
        if not producers or (stream in graph.sources_by_stream and stream not in graph.queue_predecessors):
            ways.append(None)
    return tuple(ways) or (None,)


def sources_into(node: NodeSpec, graph: OutputStreamGraph) -> tuple[str, ...]:
    """Name direct sources at their first step, counting a queue's sources only at the queue."""
    streams = (node.id,) if node.node_type == "queue" else tuple(s for s in _node_input_streams(node) if s not in graph.queue_predecessors)
    return tuple(sorted({name for stream in streams if stream in graph.sources_by_stream for name in graph.sources_by_stream[stream]}))


def declared_control_scan_scopes(node: NodeSpec) -> Literal["all"] | tuple[str, ...]:
    """For display only, distinguish all fields from a list containing the name 'all'."""
    if "fields" in node.options and node.options["fields"] == "all":
        return "all"
    fields = _declared_scan_scopes(node.options)
    return tuple(sorted(fields)) if all(field.strip() for field in fields) else ()


def _ways_past_the_control(
    node: NodeSpec, graph: OutputStreamGraph, capability: PluginCapability
) -> tuple[tuple[tuple[str, str], ...], bool]:
    """Each queue on an uncontrolled way into ``node`` with its direct sources, and whether the wiring is the cause.

    DIAGNOSIS ONLY, for the message. A queue behind a blocking control is not
    listed: that control handles its rows. The wiring is the cause when a source
    is listed, or when one way meets a control and another meets none. Without
    any control the message has to say as well which fields it must scan.
    """
    seen = {node.id}
    frontier = list(producers_into(node, graph))
    found: list[tuple[str, str]] = []
    meets_a_control = meets_none = False
    while frontier:
        producer = frontier.pop()
        if producer is None:
            meets_none = True
            continue
        if producer.id in seen:
            continue
        seen.add(producer.id)
        if node_has_blocking_control(producer, capability, ControlRole.INPUT):
            meets_a_control = True
            continue
        if producer.node_type == "queue" and producer.id in graph.sources_by_stream:
            found.extend((producer.id, source_name) for source_name in graph.sources_by_stream[producer.id])
        frontier.extend(producers_into(producer, graph))
    return tuple(sorted(found)), bool(found) or (meets_a_control and meets_none)


_MAX_NAMED_QUEUE_SOURCES = 3


def direct_queue_sources_text(pairs: Sequence[tuple[str, str]]) -> str:
    """Name the sources that feed a queue past the control, and the repair; empty without any."""
    named = sorted(set(pairs))
    if not named:
        return ""
    listed = ", ".join(f"source '{source}' into queue '{queue}'" for queue, source in named[:_MAX_NAMED_QUEUE_SOURCES])
    more = f" and {len(named) - _MAX_NAMED_QUEUE_SOURCES} more" if len(named) > _MAX_NAMED_QUEUE_SOURCES else ""
    return (
        f" Rows go straight from {listed}{more}, with no control before the queue. "
        "Send each of these sources through the control before the queue, or put the control behind the queue."
    )


def _upstream_control_scan_scopes(
    node: NodeSpec,
    graph: OutputStreamGraph,
    capability: PluginCapability,
) -> tuple[str, ...] | None:
    """Return the field scopes of the nearest upstream blocking controls.

    DIAGNOSIS ONLY. This never decides coverage — ``_input_control_gap``
    is the sole credit authority and this walk deliberately ignores the
    field-scope, mapper-translation and overwrite rules that make coverage
    sound. It answers exactly one question for the message: is there a blocking
    control upstream at all, and what does it scan? ``None`` means none was
    found on any path, which keeps "no control anywhere" reported as a topology
    failure rather than a field-scope failure.
    """
    seen = {node.id}
    frontier = [way for way in producers_into(node, graph) if way is not None]
    scopes: set[str] = set()
    found = False
    while frontier:
        producer = frontier.pop()
        if producer.id in seen:
            continue
        seen.add(producer.id)
        if node_has_blocking_control(producer, capability, ControlRole.INPUT):
            found = True
            scopes.update(_declared_scan_scopes(producer.options))
            continue
        frontier.extend(way for way in producers_into(producer, graph) if way is not None)
    return tuple(sorted(scopes)) if found else None


@observation_boundary(
    tier=3,
    source="the 'fields' scope value authored on a web control node (NodeSpec.options, untrusted)",
    source_param="options",
    suppresses=("R1", "R5"),
    invariant=(
        "returns only the field names the scope literally contains as strings; a non-string entry contributes "
        "nothing and is never rendered into a name. Returns an empty frozenset whenever 'fields' is absent or is "
        "neither a string nor a non-string sequence; never raises on a malformed scope. DIAGNOSIS ONLY — never a "
        "credit decision"
    ),
)
def _declared_scan_scopes(options: Mapping[str, object]) -> frozenset[str]:
    """Return the field names a control's ``fields`` scope literally states.

    DIAGNOSIS ONLY, and deliberately weaker than ``_control_covers_fields``:
    that function decides credit and refuses a malformed scope outright, while
    this one reports what the author wrote so the rejection message can name it.
    Weaker on ADMISSION, never on honesty — a non-string entry is DROPPED rather
    than stringified. The set is echoed verbatim into an author-facing rejection
    that ``web/composer/required_controls.py`` also renders into a proposal
    message, so ``str(7)`` there would state that the control scans a field
    named ``7``, which is not a field name and not something the author wrote.
    Dropping instead means the message under-reports a malformed scope, which is
    the safe direction: the rejection stands either way, and only its explanatory
    field list is affected.

    ``Sequence`` (not ``list``) is required because ``NodeSpec.__post_init__``
    deep-freezes ``options``, so an authored list arrives here as a ``tuple``.
    """
    configured = options["fields"] if "fields" in options else None
    if isinstance(configured, str):
        return frozenset({configured})
    if isinstance(configured, Sequence) and not isinstance(configured, (str, bytes)):
        return frozenset(field for field in configured if isinstance(field, str))
    return frozenset()


def _connection_name(authored: object) -> str:
    """The name a run connects by, for the kinds the settings of a run trim (``core/config.py``).

    A value that is not text is no name and gives ``""``, which joins nothing:
    the check of the draft names the wrong field, and what stands behind it has
    an unknown producer.

    Trimmed: a step's ``input``, ``on_success`` and ``on_error``, a source's
    ``on_success``, fork branches, the branches of a join, and the id of a step
    that publishes under its own id. Taken as written: gate routes, and the
    names of queues, sources and outputs. For the case of an output's name see
    ``output_name_in_a_run``.
    """
    return authored.strip() if type(authored) is str else ""


def _published_name(node: NodeSpec) -> str | None:
    """The name a run publishes the step's success output under; a queue's own id is taken as written."""
    published = published_success_connection(node)
    return published if published is None or node.node_type == "queue" else _connection_name(published)


def _node_output_streams(node: NodeSpec, joins: frozenset[str] = frozenset()) -> tuple[str, ...]:
    """Every name the step sends rows to, as a run reads it.

    ``on_error: discard`` drops the row at every kind of step, also beside an
    output of that name, and the gate route ``fork`` stands for the fork
    branches: neither is a name. A gate route ``discard`` can be one, see
    :func:`_gate_route_drops`.

    ``joins`` are the names of joins that are no output. A step or gate on a
    branch may name the join that closes it in ``on_error``: a run ends the
    failed row there as with ``discard``, and the join never gets it. The graph
    check of a run refuses the name of any other join, and of a join at an
    aggregation.
    """
    # ``published_success_connection`` is the statement of this rule: an
    # aggregation, a queue or a coalesce without ``on_success`` publishes under
    # its own id.
    published = _published_name(node)
    streams: list[str] = []
    if published:
        streams.append(published)
    if node.on_error:
        error_route = _connection_name(node.on_error)
        ends_at_its_join = error_route in joins and node.node_type in ("transform", "gate")
        if error_route != _DISCARD and not ends_at_its_join:
            streams.append(error_route)
    if node.routes:
        streams.extend(destination for destination in node.routes.values() if destination != _FORK or not node.fork_to)
    if node.fork_to:
        streams.extend(_connection_name(branch) for branch in node.fork_to)
    return tuple(dict.fromkeys(stream for stream in streams if stream))


def _node_input_streams(node: NodeSpec) -> tuple[str, ...]:
    if node.node_type == "queue":
        return ()
    if node.node_type in ("coalesce", "row_union"):
        return tuple(_connection_name(branch) for branch in _coalesce_branch_connections(node.branches))
    return (_connection_name(node.input),) if node.input else ()


@observation_boundary(
    tier=3,
    source="NodeSpec carrying web-authored field_mapper options (untrusted mapping/select_only values)",
    source_param="node",
    suppresses=("R1", "R5"),
    invariant=(
        "returns None whenever node.options['mapping'] or node.options['select_only'], or a mapping entry's "
        "source/target, deviates from the expected shape; never raises on a malformed mapper config. The absent-key "
        "defaults are the plugin's own (FieldMapperConfig.mapping default_factory=dict, select_only default False), "
        "so an absent key models what the mapper will actually do — an empty mapping renames nothing and passes "
        "every protected field through unchanged"
    ),
)
def _translate_protected_fields_through_mapper(
    node: NodeSpec,
    protected_fields: frozenset[str],
    *,
    direction: Literal["upstream", "downstream"] = "downstream",
    allow_dropped: bool = False,
) -> frozenset[str] | None:
    """Translate protected field names across an exact field-mapper node.

    ``None`` means the mapper configuration or resulting field lineage is
    unprovable, so required-control coverage must fail closed on that path.
    """
    if node.plugin != "field_mapper":
        return protected_fields

    configured_mapping = node.options.get("mapping", {})
    select_only = node.options.get("select_only", False)
    if not isinstance(configured_mapping, Mapping) or not isinstance(select_only, bool):
        return None

    mapping: dict[str, str] = {}
    for source, target in configured_mapping.items():
        if not isinstance(source, str) or not source.strip() or not isinstance(target, str) or not target.strip():
            return None
        mapping[source] = target

    targets = tuple(mapping.values())
    sources = frozenset(mapping)
    if len(frozenset(targets)) != len(targets):
        return None
    if any(source != target and target in sources for source, target in mapping.items()):
        return None

    translated: set[str] = set()
    if direction == "upstream":
        source_by_target = {target: source for source, target in mapping.items()}
        for field in protected_fields:
            if field in source_by_target:
                source = source_by_target[field]
                if "." in source:
                    # FieldMapper resolves dotted sources by nested traversal,
                    # while controls scan exact top-level row keys.
                    return None
                translated.add(source)
            elif field in sources:
                if "." in field and not select_only:
                    # Nested extraction does not remove a same-named literal
                    # top-level key from the passthrough row.
                    translated.add(field)
                else:
                    return None
            elif select_only:
                return None
            else:
                translated.add(field)
    else:
        target_fields = frozenset(targets)
        for field in protected_fields:
            if field in mapping:
                target = mapping[field]
                if "." in field:
                    translated.add(target)
                    if not select_only:
                        # Exact dotted keys are copied to the target but are
                        # not deleted from a passthrough row.
                        translated.add(field)
                else:
                    translated.add(target)
            elif field in target_fields or select_only:
                if allow_dropped:
                    continue
                return None
            else:
                translated.add(field)
    return frozenset(translated)


@observation_boundary(
    tier=3,
    source="NodeSpec carrying web-authored value_transform options (untrusted operations list)",
    source_param="node",
    suppresses=("R1", "R5"),
    invariant=(
        "returns None whenever node.options['operations'], including an ABSENT one, or an operation's 'target' "
        "deviates from the expected shape; never raises on a malformed operations list. Absent reads as None and "
        "takes the same fail-closed path as malformed: an unproven write set means coverage cannot be credited"
    ),
)
def _deterministic_written_fields(node: NodeSpec) -> frozenset[str] | None:
    """Return the top-level row fields a deterministic transform writes.

    ``None`` means the write set is unprovable, so required-control coverage
    must fail closed on that path: an unproven transform may overwrite a
    shielded field with unscanned content. ``field_mapper`` is excluded here
    because ``_translate_protected_fields_through_mapper`` models its writes.
    """
    if node.plugin == "passthrough":
        return frozenset()
    if node.plugin != "value_transform":
        return None
    operations = node.options.get("operations")
    if not isinstance(operations, Sequence) or isinstance(operations, (str, bytes)):
        return None
    targets: set[str] = set()
    for operation in operations:
        if not isinstance(operation, Mapping):
            return None
        target = operation.get("target")
        if not isinstance(target, str) or not target.strip():
            return None
        targets.add(target)
    return frozenset(targets)


def _output_field_state_after(node: NodeSpec, state: _OutputFieldState) -> _OutputFieldState | None:
    carriers = set(state.carriers)
    exposed = set(state.exposed)
    if node.plugin == "value_transform":
        operations = node.options.get("operations")
        if not isinstance(operations, Sequence) or isinstance(operations, (str, bytes)):
            return None
        for operation in operations:
            match operation:
                case {"target": str(target), "expression": str(expression)} if target.strip():
                    pass
                case _:
                    return None
            try:
                parser = ExpressionParser(expression)
                carries = parser.value_may_carry_field(frozenset(carriers))
                carries_exposed = parser.value_may_carry_field(frozenset(exposed))
            except (ExpressionSyntaxError, ExpressionSecurityError):
                return None
            if target in state.protected:
                exposed.update(carriers - state.protected)
            if carries_exposed and target not in state.protected:
                exposed.add(target)
            else:
                exposed.discard(target)
            carriers.add(target) if carries else carriers.discard(target)
    elif node.plugin == "truncate":
        fields = node.options.get("fields", {})
        if not isinstance(fields, Mapping) or not all(isinstance(field, str) and field.strip() for field in fields):
            return None
        if not state.protected.isdisjoint(fields):
            exposed.update(carriers - state.protected)
    return _OutputFieldState(state.protected, frozenset(carriers), frozenset(exposed))


def _may_write_protected_field(node: NodeSpec, protected: frozenset[str]) -> bool:
    """A step whose written fields are not known counts as a writer."""
    if node.plugin is None or any(node_has_capability(node, c) for c in (PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY)):
        return False
    if node_has_capability(node, PluginCapability.LLM):
        written = _llm_output_fields(node) or None
    elif node.plugin == "truncate":
        fields = node.options.get("fields", {})
        written = frozenset(fields) if isinstance(fields, Mapping) else None
    elif node.plugin == "field_mapper":
        mapping = node.options.get("mapping", {})
        named = isinstance(mapping, Mapping) and all(isinstance(new, str) for new in mapping.values())
        written = frozenset(new for old, new in mapping.items() if old != new) if named else None
    else:
        written = _deterministic_written_fields(node)
    return written is None or not protected.isdisjoint(written)


def _other_union_branch_writes_protected(
    node: NodeSpec, graph: OutputStreamGraph, incoming_stream: str, protected: frozenset[str], visited: frozenset[str]
) -> bool:
    if node.node_type != "coalesce" or node.merge != "union":
        return False
    streams = set(_coalesce_branch_connections(node.branches)) - {incoming_stream}
    frontier = [producer for stream in streams for producer in graph.producers_by_stream.get(stream, ())]
    seen: set[int] = set()
    while frontier:
        producer = frontier.pop()
        if id(producer) in seen:
            continue
        seen.add(id(producer))
        if producer.id in visited:
            continue
        if _may_write_protected_field(producer, protected):
            return True
        frontier.extend(way for way in producers_into(producer, graph) if way is not None)
    return False


@dataclass(frozen=True, slots=True)
class InputControlGap:
    """The first input the policy could not prove covered, in the field names at that step."""

    step_id: str | None
    unchecked_fields: tuple[str, ...] = ()
    written_fields: tuple[str, ...] = ()


def prompt_shield_input_gap(node: NodeSpec, graph: OutputStreamGraph) -> InputControlGap | None:
    """Use the required control's proof for an advisory without applying enforcement."""
    return _input_control_gap(node, graph, protected_fields=_llm_input_fields(node), enforce_field_scope=True)


def _input_control_gap(
    node: NodeSpec,
    graph: OutputStreamGraph,
    *,
    protected_fields: _ProtectedFields,
    enforce_field_scope: bool,
) -> InputControlGap | None:
    """Return None only when a blocking control dominates every way into the step.

    The diagnosis probe switches off field scope alone. Keep the walk iterative
    for long drafts. Two branches can reach the same step through different
    renames, so only reuse a proof for the same fields.
    """
    active: set[str] = set()
    proven: set[tuple[int, _ProtectedFields]] = set()
    stack: list[tuple[NodeSpec | None, _ProtectedFields, bool]] = [
        (way, protected_fields, False) for way in reversed(producers_into(node, graph))
    ]
    while stack:
        producer, fields, leaving = stack.pop()
        if producer is None:
            return InputControlGap(None)
        # An unfinished draft can contain distinct producers with the same authored id.
        key = (id(producer), fields)
        if leaving:
            active.remove(producer.id)
            proven.add(key)
            continue
        if producer.id in active:
            return InputControlGap(producer.id)
        if key in proven:
            continue
        match _input_control_step(producer, fields, enforce_field_scope=enforce_field_scope):
            case InputControlGap() as gap:
                return gap
            case None:
                proven.add(key)
            case _ProtectedFields() as upstream:
                active.add(producer.id)
                stack.append((producer, fields, True))
                stack.extend((way, upstream, False) for way in reversed(producers_into(producer, graph)))
    return None


def _input_control_step(
    producer: NodeSpec,
    protected_fields: _ProtectedFields,
    *,
    enforce_field_scope: bool,
) -> _ProtectedFields | InputControlGap | None:
    """Stop at a covering shield (None), report a gap or follow the fields upstream."""
    fields = protected_fields.fields if protected_fields.provable else frozenset()
    if node_has_blocking_control(
        producer, PluginCapability.PROMPT_SHIELD, ControlRole.INPUT, protected_fields=fields if enforce_field_scope else None
    ):
        return None
    if producer.node_type in ("queue", "row_union") or (producer.node_type == "gate" and producer.plugin is None):
        # Queues, row unions and config gates route rows without changing them.
        return protected_fields
    if producer.plugin is None:
        return InputControlGap(producer.id)
    try:
        plugin_cls = get_shared_plugin_manager().get_transform_by_name(producer.plugin)
    except PluginNotFoundError:
        return InputControlGap(producer.id)
    if plugin_cls.determinism is Determinism.EXTERNAL_CALL:
        if node_has_blocking_control(producer, PluginCapability.PROMPT_SHIELD, ControlRole.INPUT):
            return InputControlGap(producer.id, unchecked_fields=tuple(sorted(fields - _declared_scan_scopes(producer.options))))
        return InputControlGap(producer.id)
    if producer.plugin != "field_mapper":
        written_fields = _deterministic_written_fields(producer)
        if written_fields is None:
            return InputControlGap(producer.id)
        changed = written_fields & protected_fields.fields if protected_fields.provable else written_fields
        if changed:
            return InputControlGap(producer.id, written_fields=tuple(sorted(changed)))
        return protected_fields
    translated_fields = _translate_protected_fields_through_mapper(producer, protected_fields.fields, direction="upstream")
    if translated_fields is None:
        return InputControlGap(producer.id)
    return _ProtectedFields(translated_fields, protected_fields.provable)


def _gate_route_drops(node: NodeSpec, stream: str, graph: OutputStreamGraph, sink_streams: frozenset[str]) -> bool:
    """Whether ``stream`` is a gate route ``discard`` that no output, no step and no queue of that name takes."""
    return (
        stream == _DISCARD
        and bool(node.routes)
        and stream not in {_connection_name(branch) for branch in node.fork_to or ()}
        and stream not in sink_streams
        and stream not in graph.consumers_by_stream
        and stream not in graph.queue_predecessors
    )


def _stream_proves_output_control(
    stream: str,
    graph: OutputStreamGraph,
    *,
    sink_streams: frozenset[str],
    visited: frozenset[str],
    field_states: tuple[_OutputFieldState, ...],
    uncovered_fields: dict[str, bool],
) -> bool:
    if stream in sink_streams:
        return False
    consumers = graph.consumers_by_stream[stream] if stream in graph.consumers_by_stream else ()
    if not consumers:
        return False
    return all(
        _consumer_proves_output_control(
            consumer,
            graph,
            incoming_stream=stream,
            sink_streams=sink_streams,
            visited=visited,
            field_states=field_states,
            uncovered_fields=uncovered_fields,
        )
        for consumer in consumers
    )


def _consumer_proves_output_control(
    consumer: NodeSpec,
    graph: OutputStreamGraph,
    *,
    incoming_stream: str,
    sink_streams: frozenset[str],
    visited: frozenset[str],
    field_states: tuple[_OutputFieldState, ...],
    uncovered_fields: dict[str, bool],
) -> bool:
    if consumer.id in visited:
        return False
    visited = visited | {consumer.id}
    required_fields = frozenset().union(*(state.protected | state.exposed for state in field_states))
    if node_has_blocking_control(
        consumer,
        PluginCapability.CONTENT_SAFETY,
        ControlRole.OUTPUT,
        protected_fields=required_fields,
    ):
        return True
    if node_has_blocking_control(consumer, PluginCapability.CONTENT_SAFETY, ControlRole.OUTPUT):
        all_exposed = frozenset().union(*(state.exposed for state in field_states))
        for field in required_fields - _declared_scan_scopes(consumer.options):
            uncovered_fields[field] = uncovered_fields.get(field, False) or field in all_exposed
    mapped: list[_OutputFieldState] = []
    for state in field_states:
        protected = _translate_protected_fields_through_mapper(consumer, state.protected)
        carriers = _translate_protected_fields_through_mapper(consumer, state.carriers, allow_dropped=True)
        exposed = _translate_protected_fields_through_mapper(consumer, state.exposed, allow_dropped=True)
        if protected is None or carriers is None or exposed is None:
            return False
        if (next_state := _output_field_state_after(consumer, _OutputFieldState(protected, carriers, exposed))) is None:
            return False
        if _other_union_branch_writes_protected(consumer, graph, incoming_stream, next_state.protected, visited):
            next_state = _OutputFieldState(
                next_state.protected, next_state.carriers, next_state.exposed | (next_state.carriers - next_state.protected)
            )
        mapped.append(next_state)
    outputs = _node_output_streams(consumer, graph.joins - sink_streams)
    return bool(outputs) and all(
        _gate_route_drops(consumer, stream, graph, sink_streams)
        or _stream_proves_output_control(
            stream,
            graph,
            sink_streams=sink_streams,
            visited=visited,
            field_states=tuple(mapped),
            uncovered_fields=uncovered_fields,
        )
        for stream in outputs
    )
