"""CompositionState and supporting data models for pipeline composition.

All dataclasses are frozen with slots. Container fields (options, routes,
fork_to, branches) are deep-frozen via freeze_fields() in __post_init__.
Mutation methods return new instances — they never modify the original.

Layer: L3 (application).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Hashable, Iterator, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from math import isfinite
from pathlib import PurePosixPath
from types import MappingProxyType, TracebackType
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, NotRequired, Self, TypedDict, TypeGuard, cast, get_args

from jinja2 import TemplateSyntaxError
from pydantic import TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from elspeth.contracts.composer_state import (
    CompositionEdgePayload,
    CompositionJsonObject,
    CompositionMetadataPayload,
    CompositionNodePayload,
    CompositionObjectPayload,
    CompositionOutputPayload,
    CompositionSourcePayload,
    CompositionStatePayload,
    StandingDecisionTerm,
    StoredCompositionMetadataPayload,
)
from elspeth.contracts.composer_state import EdgeType as EdgeType
from elspeth.contracts.composer_state import NodeType as NodeType
from elspeth.contracts.enums import UNIQUE_NODE_NAMES_RULE, OutputMode
from elspeth.contracts.enums import NodeType as RuntimeNodeType
from elspeth.contracts.field_collision import can_overwrite_input_fields
from elspeth.contracts.field_spelling import (
    HEADER_SPELLING_RULE,
    NO_SOURCE_RENAMES,
    DeclaredSpellings,
    FieldNameResolution,
    describe_header_spellings,
    describe_unreachable_spelled_lookups,
    freshly_created_fields,
    header_spelled_declarations,
    keeps_input_field_contracts,
    unreachable_spelled_lookups,
)
from elspeth.contracts.freeze import FrozenJsonArray, deep_thaw, freeze_fields
from elspeth.contracts.guarantee_propagation import compose_propagation
from elspeth.contracts.open_mappings import PluginOptions, UnparsedObject
from elspeth.contracts.plugin_capabilities import ControlRole, PluginCapability
from elspeth.contracts.plugin_protocols import BatchTransformProtocol, SourceProtocol, TransformProtocol
from elspeth.contracts.plugin_semantics import SemanticEdgeContract
from elspeth.contracts.schema import (
    FieldDefinition,
    SchemaConfig,
    get_aggregation_contract_options,
    get_raw_node_required_fields,
    get_raw_producer_guaranteed_fields,
    get_raw_schema_config,
    get_raw_sink_required_fields,
    node_type_nests_contract_options,
    raw_options_have_schema,
)
from elspeth.contracts.schema_contract import declared_type_name_admits
from elspeth.contracts.sink import (
    FAILSINK_ELIGIBLE_PLUGIN_TEXT,
    FAILSINK_ELIGIBLE_SINK_PLUGINS,
    FILE_SINK_PLUGINS,
    LOCAL_RECOVERY_SINK_PLUGINS,
    validate_raw_csv_headers,
)
from elspeth.contracts.sink_payload import diverted_missing, fallback_missing, sink_payloads
from elspeth.contracts.trust_boundary import observation_boundary, trust_boundary
from elspeth.contracts.union_merge import (
    KnownBranchFieldType,
    UnionTypeConflictError,
    certain_union_type_conflict,
    merge_union_field_flags,
    union_type_conflict_message,
)
from elspeth.contracts.wire_visible_identity import is_wire_visible_placeholder
from elspeth.core.config import (
    _MAX_NODE_NAME_LENGTH,
    _RESERVED_EDGE_LABELS,
    _VALID_NODE_NAME_RE,
    CoalesceSettings,
    QueueSettings,
    ScopeSettings,
    TriggerConfig,
    _validate_connection_or_sink_name,
    _validate_max_length,
    _validate_node_name_chars,
    input_copy_error,
    validate_sink_name,
)
from elspeth.core.dag.bound_regions import BOUND_REGION_EXIT_RULE, nested_collector_output_error
from elspeth.core.dag.coalesce_merge import merge_coalesce_schema, merge_guaranteed_fields
from elspeth.core.dag.direct_inputs import direct_input_conflict
from elspeth.core.dag.guarantees import ResolutionMode
from elspeth.core.dag.models import GraphValidationError
from elspeth.core.expression_types import UNRESOLVED, ResultKinds, SchemaFieldType, Unresolved, expression_kinds, input_kinds
from elspeth.core.templates import PromptTemplateRefusal, extract_jinja2_field_usage
from elspeth.plugins.infrastructure.base import aggregation_batch_cap_notice, aggregation_trigger_count_cap_error
from elspeth.plugins.infrastructure.templates import TemplateError, create_sandboxed_environment, find_runtime_unbound_variables
from elspeth.plugins.sources.field_normalization import (
    describe_undeclared_row_fields,
    undeclared_row_fields,
)
from elspeth.plugins.transforms.field_mapper import FieldMapperConfig
from elspeth.plugins.transforms.llm.base import (
    MULTI_QUERY_GENERATED_INPUT_EXPLANATION,
    MULTI_QUERY_GENERATED_INPUT_REMEDY,
    MULTI_QUERY_UNDECLARED_COLUMNS_REMEDY,
    LLMConfig,
    multi_query_context_names,
    multi_query_generated_input_conflicts,
    multi_query_generated_input_message,
    multi_query_source_row_columns,
    multi_query_undeclared_columns_message,
)
from elspeth.plugins.transforms.llm.image_inputs import ImageInputConfig
from elspeth.plugins.transforms.llm.multi_query import (
    OrderedQueryPlanError,
    QueryDefinition,
    QueryInputMode,
    compile_ordered_query_plan,
    resolve_queries,
    unique_query_generated_fields,
)
from elspeth.web.composer._state_json import admit_composition_json_object, project_composition_json_object
from elspeth.web.composer._validation_probe import (
    DeferredBlobContractProbe,
    deferred_created_fields,
    holds_inline_content_reference,
    is_inline_content_reference,
    only_marker_errors,
    prepare_query_definition_probe,
    prepare_validation_probe_options,
)
from elspeth.web.paths import NESTED_LOCAL_PATH_OPTION_KEYS, SINK_LOCAL_PATH_OPTION_KEYS, SOURCE_LOCAL_PATH_OPTION_KEYS
from elspeth.web.validation import INTERPRETATION_PLACEHOLDER_RE

if TYPE_CHECKING:
    from elspeth.plugins.transforms.value_transform import ValueTransform

    # Runtime import would be circular: the resolver imports this module.
    from elspeth.web.composer._producer_resolver import ProducerEntry, ProducerResolver

CoalesceBranches = tuple[str, ...] | Mapping[str, str]

# DERIVED from the shared ``NodeType`` Literal, never restated: this one
# constant is an operand of BOTH node-kind drift guards (yaml_generator's
# lowering guard and the capability-skill guidance pin), so deriving it here
# re-points both at the authority ``NodeSpec.node_type`` is annotated
# against. Their OTHER operands stay hand-written on purpose — a guard with
# both operands derived is ``x != x`` (elspeth-b3117ec3ac, comment 7980).
COMPOSER_NODE_TYPES: frozenset[str] = frozenset(get_args(NodeType))
_COMPOSER_EDGE_TYPES: frozenset[str] = frozenset(get_args(EdgeType))

# The composer-authorable vocabulary is a PARTITION of the runtime graph
# vocabulary (``contracts.enums.NodeType``, stored in ``nodes.node_type``):
# every runtime kind except the two the composer authors as ``sources:`` and
# ``outputs`` rather than as nodes. The Literal stays hand-written
# (it is the type ``NodeSpec.node_type`` carries); the enum is the derived
# operand, so a kind added on either side without the other fails at import.
_RUNTIME_KINDS_THE_COMPOSER_DOES_NOT_AUTHOR_AS_NODES: Final[frozenset[str]] = frozenset(
    {RuntimeNodeType.SOURCE.value, RuntimeNodeType.SINK.value}
)


def check_composer_vocabulary_partitions_runtime(composer_kinds: frozenset[str], runtime_kinds: frozenset[str]) -> None:
    """Refuse a composer vocabulary that is not runtime minus {source, sink}.

    A function rather than a bare ``assert`` so it survives ``python -O``
    (a module-load guard that only exists un-optimised is a guard that does
    not exist in a deployment — elspeth-37941f1731) and so a test can feed
    it a drifted pair.
    """

    expected = runtime_kinds - _RUNTIME_KINDS_THE_COMPOSER_DOES_NOT_AUTHOR_AS_NODES
    if composer_kinds != expected:
        raise RuntimeError(
            "Composer node-kind vocabulary drift against contracts.enums.NodeType: "
            f"composer-only kinds {sorted(composer_kinds - expected)}; "
            f"runtime kinds the composer does not author {sorted(expected - composer_kinds)}. "
            "Add the kind to BOTH the composer NodeType Literal and the runtime enum, or to neither."
        )


check_composer_vocabulary_partitions_runtime(COMPOSER_NODE_TYPES, frozenset(member.value for member in RuntimeNodeType))

# Structural marker the bind tools stamp into a composer/LLM-authored source's
# options (content-hash-bound authoring metadata; ``tools/sources.py`` writes
# it, ``interpretation_state._source_authoring_metadata`` parses it). Canonical
# definition — ``elspeth.web.interpretation_state`` re-exports it beside the
# other authoring-metadata option keys, and ``source_demand`` reads it here to
# stay free of the requirement-vocabulary import cycle.
SOURCE_AUTHORING_KEY: Final[str] = "source_authoring"

_DECLARED_INPUT_FIELDS_OPTION = "required_input_fields"
_MISSING_DECLARED_INPUT_FIELDS = object()
_DISCARD_ROUTE_TARGET = "discard"
_FORK_ROUTE_TARGET = "fork"
# A queue node's options are limited to fields declared by its runtime model.
_QUEUE_OPTION_KEYS: frozenset[str] = frozenset(QueueSettings.model_fields)
# Read from the runtime model rather than copied as literals: these values exist
# so the two surfaces cannot disagree about what an omitted coalesce field
# means, and a copied literal would drift silently the day CoalesceSettings
# changes its default — the exact drift the normalisation is here to prevent.
_COALESCE_RUNTIME_POLICY_DEFAULT: Final[str] = CoalesceSettings.model_fields["policy"].default
_COALESCE_RUNTIME_MERGE_DEFAULT: Final[str] = CoalesceSettings.model_fields["merge"].default
# Coalesce merge strategies whose guarantee math Composer mirrors from the
# runtime authority (``core/dag/coalesce_merge.merge_coalesce_schema``). Not a
# restatement of that authority's vocabulary — it is the subset this surface can
# ANSWER FOR, and the exclusion is load-bearing: ``select`` forwards ONE branch's
# raw schema keyed by a ``select_branch`` a composer ``NodeSpec`` cannot carry,
# so Composer has nothing to mirror and validation rejects the node outright
# (``coalesce_merge_select_unsupported``). Anything outside this set keeps the
# honest "not yet checked" abstention rather than a guessed guarantee.
_MIRRORED_COALESCE_MERGES: Final[frozenset[str]] = frozenset({"union", "nested"})
# What a composer node can author: the validator and the repair text both read these.
COMPOSER_COALESCE_POLICIES: Final[tuple[str, ...]] = ("require_all", "best_effort", "first")
COMPOSER_COALESCE_MERGES: Final[tuple[str, ...]] = ("union", "nested")
BATCH_VALUE_FIELD_TYPES: Final[tuple[str, ...]] = ("int", "float")
# Same one-owner rule for the scope binding: ``ScopeSettings.policy`` is
# REQUIRED with no default (spec §3), so it deliberately has NO constant here —
# a Stage-1 default may only RECORD a runtime default, never invent one.
# Closed vocabulary of the scope binding, read from the runtime Literal so
# the two surfaces cannot disagree (typing.get_args over the annotation).
_SCOPE_POLICY_VOCABULARY: Final[tuple[str, ...]] = get_args(ScopeSettings.model_fields["policy"].annotation)


def _is_text_branch_tuple(value: tuple[object, ...]) -> TypeGuard[tuple[str, ...]]:
    return all(type(branch) is str for branch in value)


def _row_union_normalized_branches(branches: object) -> tuple[str, ...] | dict[str, str]:
    """Normalize sequence branches once the boundary has selected that arm.

    A list whose entries are NOT unique is returned as the tuple it was, not
    as a mapping: a dict comprehension would silently erase the duplicate and
    with it the authoring error, so the invalid shape is preserved long enough
    for ``validate()`` to reject it. Unique hashable entries normalize to the
    runtime's ordered identity mapping. Errors from equality, hashing, or
    traversal propagate to the caller.

    The persisted reader requires the canonical form already written, while
    ordinary authored construction provides the normalization.
    """
    if type(branches) is tuple:
        if not _is_text_branch_tuple(branches):
            raise CompositionRestoreError("node.branches entries must be text")
        branch_tuple = branches
    elif type(branches) is list or type(branches) is FrozenJsonArray:
        branch_tuple = tuple(_restore_text(branch, "node.branches entry") for branch in branches)
    else:
        raise CompositionRestoreError("node.branches must be an array or object")
    if len(branch_tuple) != len(set(branch_tuple)):
        return branch_tuple
    return {branch: branch for branch in branch_tuple}


class _ProducerEmitProfile(NamedTuple):
    """What a producer puts on its outgoing edge, for the EXTRAS direction.

    Answer of ``_producer_emit_profile``; see that function for how each field
    is derived and why the emit set differs from the producer's declared
    guarantees.

    ``emits`` are the fields this producer itself puts on the row.
    ``propagates_upstream`` says the fields definitely arriving at its own
    input survive onto that row too, and ``removes_upstream`` names the ones
    that do not — a transform consuming a column it does not forward
    (line_explode's ``source_field``, field_mapper's rename sources).
    ``removes_upstream`` is meaningful only when ``propagates_upstream``;
    a non-propagating profile carries the empty set.

    Subtracting rather than folding the removal into ``emits`` is load-bearing:
    the removal applies to names this node never sees at construction time, so
    it can only be resolved against the upstream set at the union site.
    """

    emits: frozenset[str]
    propagates_upstream: bool
    removes_upstream: frozenset[str]


def validate_composer_source_name(source_name: str) -> None:
    """Validate a composer source name against runtime settings constraints."""
    if not source_name or not source_name.strip():
        raise ValueError("source_name must be a non-empty string.")
    if source_name != source_name.lower():
        raise ValueError(f"Source name '{source_name}' must be lowercase. Suggested fix: '{source_name.lower()}'.")
    _validate_max_length(source_name, field_label="Source name", max_length=_MAX_NODE_NAME_LENGTH)
    _validate_node_name_chars(source_name, field_label="Source name")
    if source_name in _RESERVED_EDGE_LABELS:
        raise ValueError(f"Source name '{source_name}' is reserved. Reserved source/edge labels: {sorted(_RESERVED_EDGE_LABELS)}")
    if source_name.startswith("__"):
        raise ValueError(f"Source name '{source_name}' starts with '__', which is reserved for system edges")


def validate_composer_output_name(output_name: str) -> None:
    """Validate an output's routing label against runtime settings constraints."""

    if not output_name or not output_name.strip() or output_name != output_name.strip():
        raise ValueError("Output name must be a non-empty string without surrounding whitespace")
    validate_sink_name(output_name, field_label="Output name")


_NODE_TYPE_NAME_LABELS: Final[dict[str, str]] = {
    "transform": "Transform name",
    "gate": "Gate name",
    "aggregation": "Aggregation name",
    "coalesce": "Coalesce name",
    "row_union": "row_union name",
    "queue": "Queue name",
    "collector": "Collector name",
}
_LOWERCASE_ONLY_NODE_TYPES: Final[frozenset[str]] = frozenset({"queue"})


def _composer_node_id_validation_message(node_id: str, node_type: str) -> str | None:
    """Return the runtime-equivalent node-name rejection for a composer node id, if any.

    Mirrors ``core/config.py::validate_runtime_node_name`` — the rule every
    runtime node kind (Transform/Gate/Aggregation/Coalesce/row_union settings
    and the ``queues`` mapping) applies to its ``name``: non-empty, at most
    ``_MAX_NODE_NAME_LENGTH`` characters, ``_VALID_NODE_NAME_RE``, not a
    reserved edge label, no ``__`` prefix. Queue names are additionally
    lowercase-only (``ElspethSettings.validate_queue_names``). Stage 1
    mirrored these for SOURCE names only; a 60-character transform id
    validated green and died at ``settings_load`` (elspeth-2ed41f0a4a).
    Wording tracks the runtime's so a repair loop reads one message on both
    surfaces.
    """
    # Explicit membership rather than .get(default): _NODE_TYPE_NAME_LABELS
    # covers every COMPOSER_NODE_TYPES member, so an unknown node_type here is
    # an unvalidated web-authored value that validate()'s unknown_node_type
    # check rejects in the SAME result set (it runs after this message pass).
    # The generic label only words this pass's messages for that not-yet-
    # rejected shape; it never substitutes for the rejection.
    label = _NODE_TYPE_NAME_LABELS[node_type] if node_type in _NODE_TYPE_NAME_LABELS else "Node name"
    if not node_id or not node_id.strip():
        return f"{label} must not be empty"
    if node_type in _LOWERCASE_ONLY_NODE_TYPES and node_id != node_id.lower():
        return f"{label} '{node_id}' must be lowercase. Suggested fix: '{node_id.lower()}'."
    if len(node_id) > _MAX_NODE_NAME_LENGTH:
        return f"{label} exceeds max length {_MAX_NODE_NAME_LENGTH} (got {len(node_id)})"
    if not _VALID_NODE_NAME_RE.fullmatch(node_id):
        return (
            f"{label} '{node_id}' contains invalid characters. "
            "Node names must start with a letter and contain only letters, digits, underscores, and hyphens."
        )
    if node_id in _RESERVED_EDGE_LABELS:
        return f"{label} '{node_id}' is reserved. Reserved: {sorted(_RESERVED_EDGE_LABELS)}"
    if node_type == "queue" and (message := _label_message(node_id, field_label=label)) is not None:
        return message
    if node_id.startswith("__"):
        return f"{label} '{node_id}' starts with '__', which is reserved for system edges"
    return None


def _label_message(value: str, *, field_label: str, allow_discard: bool = False) -> str | None:
    """Return the runtime's own rejection for a connection/sink label, or ``None``.

    Calls ``core/config.py::_validate_connection_or_sink_name`` — the exact
    function every ``*Settings`` validator runs on connection, route, branch
    and sink-reference labels — and captures its ``ValueError`` text, so the
    Stage-1 message is the runtime message by construction (max 64,
    connection character class, reserved edge labels, ``__`` prefix).
    Callers own the empty-check wording, which differs per field upstream.
    """
    try:
        _validate_connection_or_sink_name(value, field_label=field_label, allow_discard=allow_discard)
    except ValueError as exc:
        return str(exc)
    return None


def on_error_guidance(
    input_name: str | None, sources: Mapping[str, SourceSpec], nodes: tuple[NodeSpec, ...], *, brief: bool = False
) -> str:
    """Describe gate and transform choices. Only the DAG decides actual group membership."""
    possible_group = (
        bool(input_name)
        and not any(source.on_success == input_name for source in sources.values())
        and any(node.node_type in ("coalesce", "row_union", "collector") for node in nodes)
    )
    if brief:
        if possible_group:
            return "on_error: sink, 'discard' or group's last step (row counts as lost)."
        return "Set on_error to a sink name or 'discard'."
    choices = "Use a sink name to keep failed rows or 'discard' for no output."
    if possible_group:
        return choices + " In a group, name the step that closes it to count the row as lost."
    return choices


@trust_boundary(
    tier=3,
    source="NodeSpec.from_dict accepts only text labels, but directly constructed nodes can contain non-text branch entries.",
    source_param="nodes",
    suppresses=("R5",),
    invariant="Label validation skips non-text branch names and connections so the coalesce and row_union shape checks can report them.",
    non_raising=True,
)
def _routing_label_errors(
    *,
    sources: Mapping[str, SourceSpec],
    nodes: tuple[NodeSpec, ...],
    outputs: tuple[OutputSpec, ...],
) -> list[ValidationEntry]:
    """Mirror every label rule ``core/config.py`` applies at ``settings_load``.

    Stage 1 previously noticed a bad routing label only INDIRECTLY, through
    the dangling-reference rules — which go silent exactly when the bad
    label is CONSISTENT: a blank ``on_success`` feeding a blank ``input``,
    a connection named ``continue`` on both ends, an ``__``-prefixed fork
    branch that a coalesce also declares. Each validated green and died at
    ``settings_load`` (elspeth-2ed41f0a4a census, 2026-08-17). Sink names
    were unvalidated on the freeform path altogether (elspeth-88a4db09f9).

    Field-by-field the wording tracks the runtime validator that owns the
    field (empty-check text is per field there too); label rules come from
    :func:`_label_message`. Source ``on_validation_failure`` carries no
    ``config.py`` validator — the DAG builder resolves it — so it is
    deliberately absent here; the dangling-target rules already cover it.
    """
    found: list[ValidationEntry] = []

    def add(component: str, message: str, code: str = "connection_label_invalid") -> None:
        found.append(ValidationEntry(component, message, "high", code))

    def label(component: str, value: str, field_label: str, *, allow_discard: bool = False) -> None:
        message = _label_message(value, field_label=field_label, allow_discard=allow_discard)
        if message is not None:
            found.append(ValidationEntry(component, message, "high", "connection_label_invalid", rejected_name=value))

    for source_name, source in sources.items():
        component = "source" if source_name == "source" else f"source:{source_name}"
        if not source.on_success or not source.on_success.strip():
            add(component, "Source on_success must be a connection name or sink name")
        else:
            label(component, source.on_success, "Source on_success connection name")

    for node in nodes:
        component = f"node:{node.id}"
        if node.id == "discard" and node.node_type in ("aggregation", "coalesce") and node.on_success is None:
            label(component, node.id, f"{node.node_type.capitalize()} output connection name")
        if node.node_type in ("transform", "aggregation", "gate"):
            kind = {"transform": "Transform", "aggregation": "Aggregation", "gate": "Gate"}[node.node_type]
            if node.input is None or not node.input.strip():
                add(component, f"{kind} input connection must not be empty")
            else:
                label(component, node.input, f"{kind} input connection name")
        if node.node_type == "transform":
            if node.on_success is not None:
                if not node.on_success.strip():
                    add(component, "on_success must be a connection name or sink name")
                else:
                    label(component, node.on_success, "Transform on_success connection name")
            if node.on_error is not None:
                if not node.on_error.strip():
                    add(component, on_error_guidance(node.input, sources, nodes, brief=True))
                elif node.on_error != _DISCARD_ROUTE_TARGET:
                    label(component, node.on_error, "Transform on_error destination")
        elif node.node_type == "aggregation":
            if node.on_success is not None:
                if not node.on_success.strip():
                    add(component, "on_success must be a connection name, sink name, or omitted entirely")
                else:
                    label(component, node.on_success, "Aggregation on_success connection name")
            if node.on_error is not None:
                if not node.on_error.strip():
                    add(component, "on_error must be a sink name or 'discard'")
                elif node.on_error != _DISCARD_ROUTE_TARGET:
                    label(component, node.on_error, "Aggregation on_error sink name")
        elif node.node_type == "gate":
            for route_label, destination in (node.routes or {}).items():
                if not route_label:
                    add(component, "Route labels must not be empty")
                else:
                    label(component, route_label, "Route label", allow_discard=True)
                if destination in (_FORK_ROUTE_TARGET, _DISCARD_ROUTE_TARGET):
                    continue
                if destination == "continue":
                    add(component, "Route destination 'continue' has been removed. Use an explicit connection name or sink name.")
                    continue
                label(component, destination, f"Route destination for label '{route_label}'")
            if node.on_error is not None:
                if not node.on_error.strip():
                    add(component, on_error_guidance(node.input, sources, nodes, brief=True))
                elif node.on_error != _DISCARD_ROUTE_TARGET:
                    label(component, node.on_error, "Gate on_error destination")
            for branch in node.fork_to or ():
                if not branch or not branch.strip():
                    add(component, "Fork branch names must not be empty")
                else:
                    label(component, branch, "Fork branch name", allow_discard=True)
        elif node.node_type == "collector":
            # Wording tracks CollectorSettings' own validators (core/config.py)
            # so a repair loop reads one message on both surfaces.
            if node.input is None or not node.input.strip():
                add(component, "Collector input connection must not be empty")
            else:
                label(component, node.input, "Collector input connection name")
            if node.on_success is None or not node.on_success.strip():
                add(component, "Collector on_success must be a connection name or sink name")
            else:
                label(component, node.on_success, "Collector on_success connection name")
        elif node.node_type in ("coalesce", "row_union"):
            kind = "Coalesce" if node.node_type == "coalesce" else "row_union"
            raw_branches = node.branches
            # The coalesce and row_union shape checks report non-text branch entries in directly constructed nodes.
            items: list[tuple[str, str]]
            if isinstance(raw_branches, Mapping):
                items = [
                    (name, connection) for name, connection in raw_branches.items() if isinstance(name, str) and isinstance(connection, str)
                ]
            elif raw_branches is not None:
                listed = [name for name in raw_branches if isinstance(name, str)]
                duplicates = sorted({name for name in listed if listed.count(name) > 1})
                if duplicates:
                    # The runtime's ``normalize_branches`` raises here before
                    # the per-branch validator runs; report once, then walk
                    # the distinct names so the same duplicate is not
                    # re-reported as a trim collision.
                    add(component, f"Duplicate branch names in list: {duplicates}")
                items = [(name, name) for name in dict.fromkeys(listed)]
            else:
                items = []
            seen_keys: set[str] = set()
            for branch_name, connection in items:
                if not branch_name or not branch_name.strip():
                    add(component, f"{kind} branch names must not be empty")
                    continue
                if not connection or not connection.strip():
                    add(component, f"{kind} branch '{branch_name}' input connection must not be empty")
                    continue
                key = branch_name.strip()
                if key in seen_keys:
                    add(component, f"{kind} branch names collide after trimming whitespace: '{key}' is declared twice")
                seen_keys.add(key)
                label(component, key, f"{kind} branch name", allow_discard=True)
                label(component, connection.strip(), f"{kind} branch '{key}' input connection")
            if node.node_type == "coalesce":
                if node.on_success is not None:
                    if not node.on_success.strip():
                        add(component, "on_success must be a sink name or omitted entirely")
                    else:
                        label(component, node.on_success, "Coalesce on_success sink name")
            elif node.on_success is None or not node.on_success.strip():
                add(component, "row_union on_success must not be empty")
            else:
                label(component, node.on_success, "row_union on_success connection name")

    for output in outputs:
        component = f"output:{output.name}"
        try:
            validate_composer_output_name(output.name)
        except ValueError as exc:
            found.append(
                ValidationEntry(
                    component=component,
                    message=str(exc),
                    severity="high",
                    error_code="output_name_invalid",
                    rejected_name=output.name,
                )
            )
        if not output.on_write_failure or not output.on_write_failure.strip():
            add(component, "on_write_failure must be a sink name or 'discard'")
        elif output.on_write_failure != _DISCARD_ROUTE_TARGET:
            label(component, output.on_write_failure, "Sink on_write_failure sink name")

    return found


# ``ElspethSettings`` collection caps (``Field(max_length=...)`` in
# core/config.py); the composer's node types map onto the runtime sections
# they export to.
_RUNTIME_COLLECTION_CAPS: Final[dict[str, int]] = {
    "sources": 50,
    "sinks": 50,
    "queues": 100,
    "transforms": 500,
    "gates": 100,
    "coalesce": 100,
    "row_unions": 100,
    "aggregations": 100,
    # ``scopes`` shares the same cap and needs no row of its own: the composer
    # emits exactly one scopes: entry per collector, so the collectors cap
    # bounds both sections.
    "collectors": 100,
}
_RUNTIME_SECTION_BY_NODE_TYPE: Final[dict[str, str]] = {
    "transform": "transforms",
    "gate": "gates",
    "aggregation": "aggregations",
    "coalesce": "coalesce",
    "row_union": "row_unions",
    "queue": "queues",
    "collector": "collectors",
}
_RUNTIME_GATE_MAPPING_CAP: Final = 32  # GateSettings.routes / fork_to max_length


def _collection_cap_errors(
    *,
    sources: Mapping[str, SourceSpec],
    nodes: tuple[NodeSpec, ...],
    outputs: tuple[OutputSpec, ...],
) -> list[ValidationEntry]:
    """Mirror the runtime's declarative collection caps.

    ``ElspethSettings.sources/sinks/...`` and ``GateSettings.routes/fork_to``
    carry ``Field(max_length=...)`` — a settings-load rejection with no raise
    site, invisible to a raise census and to Stage 1 until now. A composer
    could author a 51st sink and read ``is_valid: true``.
    """
    found: list[ValidationEntry] = []
    counts: Counter[str] = Counter({"sources": len(sources), "sinks": len(outputs)})
    for node in nodes:
        if node.node_type in _RUNTIME_SECTION_BY_NODE_TYPE:
            counts[_RUNTIME_SECTION_BY_NODE_TYPE[node.node_type]] += 1
    for section, count in counts.items():
        cap = _RUNTIME_COLLECTION_CAPS[section]
        if count > cap:
            found.append(
                ValidationEntry(
                    "pipeline",
                    f"Pipeline declares {count} {section}; the runtime accepts at most {cap}.",
                    "high",
                    "pipeline_collection_cap_exceeded",
                )
            )
    for node in nodes:
        if node.node_type != "gate":
            continue
        if node.routes is not None and len(node.routes) > _RUNTIME_GATE_MAPPING_CAP:
            found.append(
                ValidationEntry(
                    f"node:{node.id}",
                    f"Gate '{node.id}' declares {len(node.routes)} routes; the runtime accepts at most {_RUNTIME_GATE_MAPPING_CAP}.",
                    "high",
                    "pipeline_collection_cap_exceeded",
                )
            )
        if node.fork_to is not None and len(node.fork_to) > _RUNTIME_GATE_MAPPING_CAP:
            found.append(
                ValidationEntry(
                    f"node:{node.id}",
                    f"Gate '{node.id}' declares {len(node.fork_to)} fork branches; the runtime accepts at most {_RUNTIME_GATE_MAPPING_CAP}.",
                    "high",
                    "pipeline_collection_cap_exceeded",
                )
            )
    return found


def _composer_source_name_validation_message(source_name: str) -> str | None:
    """Return the runtime-equivalent source-name validation error, if any."""
    if not source_name or not source_name.strip():
        return "source_name must be a non-empty string."
    if source_name != source_name.lower():
        return f"Source name '{source_name}' must be lowercase. Suggested fix: '{source_name.lower()}'."
    if len(source_name) > _MAX_NODE_NAME_LENGTH:
        return f"Source name exceeds max length {_MAX_NODE_NAME_LENGTH} (got {len(source_name)})"
    if not _VALID_NODE_NAME_RE.fullmatch(source_name):
        return (
            f"Source name '{source_name}' contains invalid characters. "
            "Node names must start with a letter and contain only letters, digits, underscores, and hyphens."
        )
    if source_name in _RESERVED_EDGE_LABELS:
        return f"Source name '{source_name}' is reserved. Reserved source/edge labels: {sorted(_RESERVED_EDGE_LABELS)}"
    if source_name.startswith("__"):
        return f"Source name '{source_name}' starts with '__', which is reserved for system edges"
    return None


STANDING_DECISION_TERMS: Final[tuple[StandingDecisionTerm, ...]] = get_args(StandingDecisionTerm)


@dataclass(frozen=True, slots=True)
class PipelineMetadata:
    """Pipeline-level metadata.

    ``owed_decisions`` is the server's own note, never an author's: for each
    kind of decision whose step went without being replaced by a decided one,
    the ids of the steps of that kind that stood then and have stood ever
    since. Every other step of the kind owes the decision. Only
    ``reconcile_authoritative_reviews``, the user's decision on such a step
    and a draft the user picks change it.
    """

    name: str = "Untitled Pipeline"
    description: str = ""
    owed_decisions: Mapping[StandingDecisionTerm, tuple[str, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _restore_metadata_name(self.name)
        _restore_text(self.description, "metadata.description")
        freeze_fields(self, "owed_decisions")
        for term, node_ids in self.owed_decisions.items():
            if term not in STANDING_DECISION_TERMS:
                raise CompositionRestoreError("metadata.owed_decisions names an unknown decision")
            if node_ids != tuple(sorted({_restore_text(node_id, "metadata.owed_decisions") for node_id in node_ids})):
                raise CompositionRestoreError("metadata.owed_decisions must list each step once, in order")

    @classmethod
    def from_dict(cls, data: object) -> Self:
        """Admit both required text fields before constructing owned metadata."""
        d = _restore_object(data, "metadata", allowed_fields={"name", "description", "owed_decisions"})
        return cls(
            name=_restore_metadata_name(d["name"]),
            description=_restore_text(d["description"], "metadata.description"),
            owed_decisions=_restore_owed_decisions(
                _restore_object(d["owed_decisions"], "metadata.owed_decisions", allowed_fields=set(STANDING_DECISION_TERMS))
            )
            if "owed_decisions" in d
            else {},
        )


class PipelineMetadataPatch(TypedDict, total=False):
    """The metadata fields one edit replaces. An absent field keeps its value."""

    name: str
    description: str


class CompositionRestoreError(ValueError):
    """A composition cannot be stored or restored in its given shape."""


class CompositionOptionalNullError(CompositionRestoreError):
    """An absent optional field was written out instead of being omitted."""


class CompositionNormalizationMismatchError(CompositionRestoreError):
    """A stored shape would change if an authoring default were applied."""


class CompositionMetadataNameError(CompositionRestoreError):
    """A saved pipeline name is not text."""


def _restore_owed_decisions(stored: CompositionObjectPayload) -> dict[StandingDecisionTerm, tuple[str, ...]]:
    """Restore the note; the writer leaves the key out when there is nothing to note."""
    if not stored:
        raise CompositionRestoreError("metadata.owed_decisions must name a decision")
    return {
        term: tuple(
            _restore_text(node_id, "metadata.owed_decisions") for node_id in _restore_array(stored[term], "metadata.owed_decisions")
        )
        for term in STANDING_DECISION_TERMS
        if term in stored
    }


def _restore_metadata_name(value: object) -> str:
    if type(value) is not str:
        raise CompositionMetadataNameError("metadata.name must be text")
    return value


def _restore_object(value: object, field: str, *, allowed_fields: set[str] | None = None) -> CompositionObjectPayload:
    if type(value) is not dict or any(type(key) is not str for key in value):
        raise CompositionRestoreError(f"{field} must be an object with text keys")
    if allowed_fields is not None and set(value) - allowed_fields:
        raise CompositionRestoreError(f"{field} contains undeclared fields")
    return value


def _restore_text(value: object, field: str) -> str:
    if type(value) is not str:
        raise CompositionRestoreError(f"{field} must be text")
    return value


def _restore_array(value: object, field: str) -> list[object]:
    if type(value) is not list:
        raise CompositionRestoreError(f"{field} must be an array")
    return value


def _restore_version(value: object) -> int:
    if type(value) is not int or value < 1:
        raise CompositionRestoreError("CompositionState.version must be a positive exact integer")
    return value


def _restore_omittable_text(value: object, field: str) -> str:
    return _restore_text(_require_present_optional(value, field), field)


def _require_present_optional(value: object, field: str) -> object:
    if value is None:
        raise CompositionOptionalNullError(f"{field} must be omitted when absent")
    return value


def _restore_nullable_text(value: object, field: str) -> str | None:
    return None if value is None else _restore_text(value, field)


def _is_node_type(value: object) -> TypeGuard[NodeType]:
    return type(value) is str and value in COMPOSER_NODE_TYPES


def _is_edge_type(value: object) -> TypeGuard[EdgeType]:
    return type(value) is str and value in _COMPOSER_EDGE_TYPES


def _restore_node_type(value: object) -> NodeType:
    if not _is_node_type(value):
        raise CompositionRestoreError("node.node_type must be a known composer node kind")
    return value


def _restore_edge_type(value: object) -> EdgeType:
    if not _is_edge_type(value):
        raise CompositionRestoreError("edge.edge_type must be a known composer edge kind")
    return value


def _restore_config_object(value: object, field: str) -> CompositionJsonObject:
    try:
        return admit_composition_json_object(value, field)
    except ValueError as exc:
        raise CompositionRestoreError(str(exc)) from exc


def _write_config_object(value: object, field: str) -> CompositionJsonObject:
    try:
        return project_composition_json_object(value, field)
    except ValueError as exc:
        raise CompositionRestoreError(str(exc)) from exc


def _project_text_map(value: object, field: str) -> dict[str, str]:
    if type(value) is not dict and type(value) is not MappingProxyType:
        raise CompositionRestoreError(f"{field} must be an object with text keys")
    return {_restore_text(key, f"{field} key"): _restore_text(child, f"{field} value") for key, child in value.items()}


def _restore_integer(value: object, field: str) -> int:
    if type(value) is not int:
        raise CompositionRestoreError(f"{field} must be an integer")
    return value


def _restore_finite_number(value: object, field: str) -> int | float:
    if type(value) is int:
        return value
    if type(value) is not float or not isfinite(value):
        raise CompositionRestoreError(f"{field} must be a finite number")
    return value


@dataclass(frozen=True, slots=True)
class SourceSpec:
    """Pipeline source configuration.

    Attributes:
        plugin: Source plugin name (e.g. "csv", "json", "dataverse").
        on_success: Named connection point for the first downstream node.
        options: Plugin-specific configuration (path, schema, etc.).
        on_validation_failure: How to handle rows that fail schema validation.
        description: Optional composer-authored one-sentence prose describing
            what this step does, rendered on the Spec tab. Informational only:
            it never participates in validation, lowering, or review hashes.
    """

    plugin: str
    on_success: str
    options: Mapping[str, Any]
    on_validation_failure: str
    description: str | None = None

    def __post_init__(self) -> None:
        freeze_fields(self, "options")

    @classmethod
    def from_dict(cls, data: object) -> Self:
        """Admit the current stored source shape before constructing a spec."""
        d = _restore_object(data, "source", allowed_fields={"plugin", "on_success", "options", "on_validation_failure", "description"})
        return cls(
            plugin=_restore_text(d["plugin"], "source.plugin"),
            on_success=_restore_text(d["on_success"], "source.on_success"),
            options=_restore_config_object(d["options"], "source.options"),
            on_validation_failure=_restore_text(d["on_validation_failure"], "source.on_validation_failure"),
            description=_restore_omittable_text(d["description"], "source.description") if "description" in d else None,
        )


@dataclass(frozen=True, slots=True)
class NodeSpec:
    """Transform, gate, aggregation, coalesce, row_union, or queue node.

    Attributes:
        id: Unique node identifier within the pipeline.
        node_type: One of the composer-supported node discriminators.
        plugin: Plugin name. None for structural nodes.
        input: Named connection point this node reads from.
        on_success: Named connection point for successful output. None for gates.
        on_error: Named connection point for error output. None if not diverted.
        options: Plugin-specific configuration.
        condition: Gate expression. None for non-gates.
        routes: Gate route mapping. None for non-gates.
        fork_to: Fork destinations for fork gates. None for non-fork nodes.
        branches: Branch inputs for coalesce/row_union nodes. None otherwise.
        policy: Coalesce arrival policy, defaulted to "require_all" when a
            coalesce omits it so composer state carries the policy the runtime
            will actually run. None for non-coalesce nodes.
        merge: Coalesce merge strategy, defaulted to "union" when a coalesce
            omits it so composer state carries the strategy the runtime will
            actually run. None for non-coalesce nodes.
        trigger: Aggregation batch trigger config. None for non-aggregation nodes.
        output_mode: Aggregation output mode ("passthrough" or "transform"). None for non-aggregation nodes.
        expected_output_count: Aggregation expected output count. None for non-aggregation nodes.
        timeout_seconds: Structural barrier timeout. None for other node types.
        description: Optional composer-authored one-sentence prose describing
            what this step does, rendered on the Spec tab. Informational only:
            it never participates in validation, lowering, or review hashes.
        scope_name: Collector scope identifier (the scopes: entry's ``name``,
            barrier-scopes spec §3). None for non-collector nodes.
        scope_opener: Multi-row transform that opens the collector's EXPAND
            group (the scopes: entry's ``opener``). None for non-collector nodes.
        scope_policy: Group arrival policy ("require_all" or "best_effort").
            REQUIRED for a collector with no default — ``ScopeSettings.policy``
            has none (spec §3), so Stage 1 must not invent one. None for
            non-collector nodes.
    """

    id: str
    node_type: NodeType
    plugin: str | None
    input: str
    on_success: str | None
    on_error: str | None
    options: Mapping[str, Any]
    condition: str | None
    routes: Mapping[str, str] | None
    fork_to: tuple[str, ...] | None
    branches: CoalesceBranches | None
    policy: str | None
    merge: str | None
    trigger: UnparsedObject | None = None
    output_mode: str | None = None
    expected_output_count: int | None = None
    timeout_seconds: int | float | None = None
    description: str | None = None
    scope_name: str | None = None
    scope_opener: str | None = None
    scope_policy: str | None = None

    def __post_init__(self) -> None:
        # ``CoalesceSettings`` DEFAULTS both optional coalesce fields —
        # ``merge`` to "union", ``policy`` to "require_all" (core/config.py) —
        # so a coalesce authored without them is a require_all union merge at
        # run time. Carrying None into composer state made every union rule —
        # which gates on ``merge == "union"`` — read the node as "not a union"
        # and skip it, so a type-incompatible merge validated green and died at
        # the DAG build; the same None on ``policy`` made Stage 1 REJECT a
        # pipeline the runtime accepts and runs (elspeth-deb2f5ed93) and made
        # the require_all-keyed call sites — ``merge_union_field_flags`` and
        # ``merge_guaranteed_fields`` — read the node as "not require_all".
        # Normalising HERE rather than at each gate is the point: it is the one
        # construction boundary every path routes through (``from_dict``,
        # ``upsert_node``, ``set_pipeline``, ``replace``), so a third union rule
        # added later cannot inherit the hole. This defaults the fields, it
        # never requires them — the runtime accepts both unset, and Stage 1 must
        # not be stricter than the runtime.
        if self.node_type == "coalesce" and self.merge is None:
            object.__setattr__(self, "merge", _COALESCE_RUNTIME_MERGE_DEFAULT)
        if self.node_type == "coalesce" and self.policy is None:
            object.__setattr__(self, "policy", _COALESCE_RUNTIME_POLICY_DEFAULT)
        # ``scope_policy`` is deliberately NOT defaulted: ``ScopeSettings.policy``
        # is REQUIRED with no default (spec §3), and a Stage-1 default may only
        # record a runtime default, never invent one — ``validate()`` rejects
        # the absence (collector_missing_scope) instead.
        # Preserve a saved null so Stage 1 can request the author's failure
        # route for a transform, aggregation, or gate.
        branches = self.branches
        if self.node_type == "row_union" and branches is not None and not isinstance(branches, Mapping):
            object.__setattr__(self, "branches", _row_union_normalized_branches(branches))
        # Mapping fields must be deep-frozen. Scalar, enum, and tuple fields
        # are already immutable and need no guard.
        freeze_fields(self, "options")
        if self.routes is not None:
            freeze_fields(self, "routes")
        if self.branches is not None:
            freeze_fields(self, "branches")
        if self.trigger is not None:
            freeze_fields(self, "trigger")

    @classmethod
    def from_dict(cls, data: object) -> Self:
        """Restore a stored node without applying draft-authoring migrations."""
        d = _restore_object(
            data,
            "node",
            allowed_fields={
                "id",
                "node_type",
                "plugin",
                "input",
                "on_success",
                "on_error",
                "options",
                "condition",
                "routes",
                "fork_to",
                "branches",
                "policy",
                "merge",
                "trigger",
                "output_mode",
                "expected_output_count",
                "timeout_seconds",
                "description",
                "scope_name",
                "scope_opener",
                "scope_policy",
            },
        )
        node_type = _restore_node_type(d["node_type"])
        if node_type == "coalesce" and ("policy" not in d or "merge" not in d):
            raise CompositionNormalizationMismatchError("stored coalesce node must carry its explicit policy and merge")
        return cls(
            id=_restore_text(d["id"], "node.id"),
            node_type=node_type,
            plugin=_restore_nullable_text(d["plugin"], "node.plugin"),
            input=_restore_text(d["input"], "node.input"),
            on_success=_restore_nullable_text(d["on_success"], "node.on_success"),
            on_error=_restore_nullable_text(d["on_error"], "node.on_error"),
            options=_restore_config_object(d["options"], "node.options"),
            condition=_restore_omittable_text(d["condition"], "node.condition") if "condition" in d else None,
            routes=_restore_node_routes(d["routes"]) if "routes" in d else None,
            fork_to=_restore_node_fork(d["fork_to"]) if "fork_to" in d else None,
            branches=_restore_node_branches(d["branches"], node_type) if "branches" in d else None,
            policy=_restore_omittable_text(d["policy"], "node.policy") if "policy" in d else None,
            merge=_restore_omittable_text(d["merge"], "node.merge") if "merge" in d else None,
            trigger=_restore_config_object(_require_present_optional(d["trigger"], "node.trigger"), "node.trigger")
            if "trigger" in d
            else None,
            output_mode=_restore_omittable_text(d["output_mode"], "node.output_mode") if "output_mode" in d else None,
            expected_output_count=_restore_integer(
                _require_present_optional(d["expected_output_count"], "node.expected_output_count"), "node.expected_output_count"
            )
            if "expected_output_count" in d
            else None,
            timeout_seconds=_restore_finite_number(
                _require_present_optional(d["timeout_seconds"], "node.timeout_seconds"), "node.timeout_seconds"
            )
            if "timeout_seconds" in d
            else None,
            description=_restore_omittable_text(d["description"], "node.description") if "description" in d else None,
            scope_name=_restore_omittable_text(d["scope_name"], "node.scope_name") if "scope_name" in d else None,
            scope_opener=_restore_omittable_text(d["scope_opener"], "node.scope_opener") if "scope_opener" in d else None,
            scope_policy=_restore_omittable_text(d["scope_policy"], "node.scope_policy") if "scope_policy" in d else None,
        )


def _has_text_values(value: dict[str, object]) -> TypeGuard[dict[str, str]]:
    return all(type(child) is str for child in value.values())


def _restore_text_map(value: object, field: str) -> dict[str, str]:
    parsed = _restore_object(value, field)
    if not _has_text_values(parsed):
        raise CompositionRestoreError(f"{field} must have text values")
    return parsed


def _restore_node_routes(value: object) -> dict[str, str]:
    return _restore_text_map(_require_present_optional(value, "node.routes"), "node.routes")


def _restore_node_fork(value: object) -> tuple[str, ...]:
    values = _restore_array(_require_present_optional(value, "node.fork_to"), "node.fork_to")
    return tuple(_restore_text(item, "node.fork_to entry") for item in values)


def _restore_node_branches(value: object, node_type: NodeType) -> CoalesceBranches:
    _require_present_optional(value, "node.branches")
    if type(value) is dict:
        return _restore_text_map(value, "node.branches")
    sequence = _restore_array(value, "node.branches")
    branches = tuple(_restore_text(item, "node.branches entry") for item in sequence)
    # Duplicate names are a present, unresolved draft error and are written as
    # a list. Distinct row-union branches already went through normalization.
    if node_type == "row_union" and len(branches) == len(set(branches)):
        raise CompositionNormalizationMismatchError("stored distinct row-union branches must be an object")
    return branches


def _coalesce_branch_names(branches: CoalesceBranches | None) -> tuple[str, ...]:
    """Return branch identities declared by a coalesce node."""
    if branches is None:
        return ()
    if isinstance(branches, Mapping):
        return tuple(branches.keys())
    return branches


def _coalesce_branch_connections(branches: CoalesceBranches | None) -> tuple[str, ...]:
    """Return input connections consumed by a coalesce node."""
    if branches is None:
        return ()
    if isinstance(branches, Mapping):
        return tuple(branches.values())
    return branches


def _coalesce_mapped_branch_connections(branches: CoalesceBranches | None) -> tuple[str, ...]:
    """Return branch connections registered as runtime consumers.

    Identity branches (``branch_name == input_connection``), including every
    list-form branch, are direct gate-to-coalesce COPY edges. Only mapped
    branches traverse the ordinary connection registry and claim a consumer.
    """
    return tuple(
        input_connection
        for branch_name, input_connection in zip(
            _coalesce_branch_names(branches),
            _coalesce_branch_connections(branches),
            strict=True,
        )
        if branch_name != input_connection
    )


def _connection_consumer_claims(nodes: Sequence[NodeSpec]) -> list[tuple[str, str, str]]:
    """Return ``(connection, node id, description)`` for every binding that consumes a connection.

    Queue and row_union ``NodeSpec.input`` fields are structural placeholders,
    not consuming bindings. Coalesce/row_union identity branches are direct
    COPY edges; only mapped branches claim their input connection. One node
    can claim one connection twice (two mapped branches of one barrier).

    Each duplicate-consumer error uses these claims to name its connection and readers.
    One shared hint points to those errors without repeating the graph details.
    """
    claims: list[tuple[str, str, str]] = [
        (node.input, node.id, f"node '{node.id}'") for node in nodes if node.node_type not in ("coalesce", "queue", "row_union")
    ]
    for node in nodes:
        if node.node_type == "coalesce":
            claims.extend(
                (connection_name, node.id, f"coalesce '{node.id}' mapped branch")
                for connection_name in _coalesce_mapped_branch_connections(node.branches)
            )
        elif node.node_type == "row_union":
            claims.extend(
                (connection_name, node.id, f"row_union '{node.id}' mapped branch")
                for connection_name in _coalesce_mapped_branch_connections(node.branches)
            )
    return claims


def _serialize_branches(branches: CoalesceBranches) -> list[str] | dict[str, str]:
    """Serialize branches preserving the current draft's list-vs-map distinction."""
    if type(branches) is tuple or type(branches) is FrozenJsonArray:
        return _project_text_array(branches, "node.branches")
    return _project_text_map(branches, "node.branches")


def _project_text_array(value: object, field: str) -> list[str]:
    if type(value) is not list and type(value) is not tuple and type(value) is not FrozenJsonArray:
        raise CompositionRestoreError(f"{field} must be an array")
    return [_restore_text(item, f"{field} entry") for item in value]


@observation_boundary(
    tier=3,
    source="a NodeSpec.timeout_seconds value re-read from a persisted session payload via NodeSpec.from_dict",
    source_param="value",
    suppresses=("R5",),
    invariant=(
        "returns True (invalid) for any value that is not int/float, is bool, or converts to a "
        "non-finite/non-positive magnitude; float()'s OverflowError on an arbitrary-precision JSON "
        "int is caught, so this boundary never raises"
    ),
)
def _timeout_seconds_is_invalid(value: int | float) -> bool:
    """Return whether a structural barrier timeout violates runtime bounds.

    Persisted session payloads reach this helper through ``NodeSpec.from_dict``
    without crossing the Pydantic ``_StrictTimeoutSeconds`` tool boundary, and
    JSON has no integer ceiling — so an arbitrary-precision int can arrive
    here. ``float()`` raises ``OverflowError`` on those, which would abort
    ``validate()`` instead of producing a rejection, so the conversion is
    guarded and an unrepresentable magnitude is classified INVALID. Mirrors
    ``yaml_importer._finite_positive_timeout``. The isinstance guard above
    leaves ``int`` as the only value ``float()`` can reject, so OverflowError
    is the only reachable failure.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return True
    try:
        normalized = float(value)
    except OverflowError:
        return True
    return not isfinite(normalized) or normalized <= 0


_PLUGINLESS_STRUCTURAL_NODE_TYPES: Final[frozenset[str]] = frozenset({"gate", "coalesce"})


def structural_node_plugin_error(node: NodeSpec) -> str | None:
    """Return the contract violation for a plugin authored onto a gate or coalesce.

    Every structural node type is wired with ``plugin=null`` — the tool schema
    says so and the YAML generator never emits a plugin for them — but only
    queues (``queue_node_contract_error``) and row_unions (their forbidden-
    fields block in ``validate()``) enforced it. A gate or coalesce could carry
    an authored token in ``plugin`` while validating clean, and later consumers
    that read ``plugin or node_type`` (the composer RGR scorer, for one) would
    classify the node by that token. The token itself is not echoed: it is
    arbitrary authored text, not closed composer vocabulary. Returns None for
    every other node type and for a plugin-less gate/coalesce.
    """
    if node.node_type not in _PLUGINLESS_STRUCTURAL_NODE_TYPES or node.plugin is None:
        return None
    return (
        f"{node.node_type} '{node.id}' does not accept a plugin: '{node.node_type}' is a built-in "
        "node_type wired with plugin=null. Re-emit the node with plugin=null."
    )


@observation_boundary(
    tier=3,
    source="NodeSpec carrying composer/LLM/user-authored options (untrusted options.description value)",
    source_param="node",
    suppresses=("R1", "R5"),
    invariant=(
        "returns an error string only for a concretely malformed queue shape; a non-string "
        "options.description is one such violation, and the function never raises"
    ),
)
def queue_node_contract_error(node: NodeSpec) -> str | None:
    """Return the intrinsic (topology-free) contract violation for a queue node.

    A queue is a structural pass-through fan-in point (elspeth-a5b86149d4). Its
    canonical shape is ``id == input``, no plugin/routing/coalesce/aggregation
    fields, implicit output under its own id (``on_success is None``), and at
    most a string ``description`` option. This helper is the SINGLE source of
    truth for that shape so state validation, the mutation tools, and YAML
    generation all reject the same malformed queues identically. It performs no
    state/topology lookup — producer/consumer/namespace checks live in
    ``validate()``. Returns None for a non-queue node or a canonical queue.
    """
    if node.node_type != "queue":
        return None
    if node.input != node.id:
        return f"Queue '{node.id}' input must equal its id."
    forbidden = {
        "plugin": node.plugin,
        "on_success": node.on_success,
        "on_error": node.on_error,
        "condition": node.condition,
        "routes": node.routes,
        "fork_to": node.fork_to,
        "branches": node.branches,
        "policy": node.policy,
        "merge": node.merge,
        "trigger": node.trigger,
        "output_mode": node.output_mode,
        "expected_output_count": node.expected_output_count,
        "timeout_seconds": node.timeout_seconds,
        "scope_name": node.scope_name,
        "scope_opener": node.scope_opener,
        "scope_policy": node.scope_policy,
    }
    present = sorted(name for name, value in forbidden.items() if value is not None)
    if present:
        return f"Queue '{node.id}' does not accept field(s): {present}."
    unknown = sorted(set(node.options) - _QUEUE_OPTION_KEYS)
    if unknown:
        return f"Queue '{node.id}' contains unknown option(s): {unknown}."
    description = node.options.get("description")
    if description is not None and not isinstance(description, str):
        return f"Queue '{node.id}' options.description must be a string."
    return None


_COLLECTOR_SCOPE_BINDING_FIELDS: Final[tuple[str, ...]] = ("scope_name", "scope_opener", "scope_policy")

# The node kinds whose top-level ``timeout_seconds`` the composer accepts. A
# queue is excluded from the rule that reads this for a different reason —
# it refuses the field through ``queue_node_contract_error`` — so queue is
# named at that rule, not here, and the message derives from THIS tuple so
# it cannot describe a membership it does not report on (elspeth-1768ad240c).
_TIMEOUT_ACCEPTING_NODE_TYPES: Final[tuple[str, ...]] = ("coalesce", "row_union")


def _scope_binding_value(node: NodeSpec, field_name: str) -> str | None:
    """Return a collector scope-binding field as an authored string, or None.

    A persisted payload can carry a non-string or blank value through
    ``NodeSpec.from_dict``; both mean "not authored" here — the missing-field
    rejection names the field, which is the honest repair for a malformed
    value too (set it to a real name).
    """
    value = {
        "scope_name": node.scope_name,
        "scope_opener": node.scope_opener,
        "scope_policy": node.scope_policy,
    }[field_name]
    if type(value) is not str or not value.strip():
        return None
    return value


def _collector_intrinsic_errors(node: NodeSpec, *, nodes: tuple[NodeSpec, ...]) -> list[ValidationEntry]:
    """Intrinsic (per-node) collector shape checks (barrier-scopes spec §3).

    Mirrors, at composition time, the runtime rejections a collector NodeSpec
    would otherwise only meet at settings load or DAG build:
    ``CollectorSettings`` (plugin required, no trigger or on_error,
    extra="forbid"),
    ``ScopeSettings`` (name rules, closed policy vocabulary), the builder's
    is_batch_aware requirement, and spec §7 rule 1 (a collector requires its
    scope binding). Cross-node scope checks (duplicate scope names/openers,
    escalate-at-outermost) live in :func:`_collector_scope_topology_errors`.
    """
    errors: list[ValidationEntry] = []
    _err = ValidationEntry
    component = f"node:{node.id}"

    if not node.plugin:
        errors.append(
            _err(
                component,
                f"Collector '{node.id}' is missing required field 'plugin'. Collectors reuse the "
                "batch-transform plugin contract (the same plugins aggregations use).",
                "high",
                "collector_missing_plugin",
            )
        )
    elif node.plugin in _known_transform_plugin_names() and node.plugin not in _known_batch_aware_transform_plugins():
        # Mirror of the builder's "Collector '{}' plugin '{}' has
        # is_batch_aware=False" rejection. An unknown plugin name is owned by
        # the plugin-availability checks, not this rule.
        errors.append(
            _err(
                component,
                f"Collector '{node.id}' plugin '{node.plugin}' has is_batch_aware=False. Collectors "
                "reuse the batch-transform plugin contract; choose a batch-aware plugin.",
                "high",
                "collector_plugin_not_batch_aware",
            )
        )

    if node.trigger is not None:
        # CollectorSettings has NO trigger field (extra="forbid"): a closer
        # flushes on end_of_group ONLY — a timeout/count trigger on a closer
        # would silently short the group (spec §5).
        errors.append(
            _err(
                component,
                f"Collector '{node.id}' does not accept 'trigger': a collector flushes on end_of_group "
                "only (count/timeout/condition triggers are inexpressible on a closer). Remove trigger.",
                "high",
                "collector_has_trigger_invalid",
            )
        )

    if node.on_error is not None:
        errors.append(
            _err(
                component,
                f"Collector '{node.id}' does not accept 'on_error': collector failures are whole-group "
                "verdicts settled through the scope's group policy and nesting, not per-row diversions. "
                "Remove on_error.",
                "high",
                "collector_has_on_error_invalid",
            )
        )

    # timeout_seconds is deliberately absent here: the shared
    # node_timeout_unsupported check in validate() owns that field for every
    # non-barrier node type, collectors included.
    forbidden = {
        "condition": node.condition,
        "routes": node.routes,
        "fork_to": node.fork_to,
        "branches": node.branches,
        "policy": node.policy,
        "merge": node.merge,
        "output_mode": node.output_mode,
        "expected_output_count": node.expected_output_count,
    }
    present = sorted(name for name, value in forbidden.items() if value is not None)
    if present:
        errors.append(
            _err(
                component,
                f"Collector '{node.id}' does not accept field(s): {present}. A collector carries "
                "plugin/input/on_success/options plus its scope binding "
                "(scope_name/scope_opener/scope_policy).",
                "high",
                "collector_config_invalid",
            )
        )

    missing_scope_fields = [name for name in _COLLECTOR_SCOPE_BINDING_FIELDS if _scope_binding_value(node, name) is None]
    if missing_scope_fields:
        errors.append(
            _err(
                component,
                f"Collector '{node.id}' has no complete scope binding: missing {missing_scope_fields}. "
                "A collector is an EXPAND-group closer and requires a scope (spec §7 rule 1) — set "
                "scope_name (the scope identifier), scope_opener (the multi-row transform that opens "
                "the group), and scope_policy ('require_all' or 'best_effort').",
                "high",
                "collector_missing_scope",
            )
        )

    scope_policy = _scope_binding_value(node, "scope_policy")
    if scope_policy is not None and scope_policy not in _SCOPE_POLICY_VOCABULARY:
        errors.append(
            _err(
                component,
                f"Collector '{node.id}' scope_policy {scope_policy!r} is not a valid policy. "
                f"Valid values: {', '.join(_SCOPE_POLICY_VOCABULARY)}.",
                "high",
                "collector_scope_policy_invalid",
            )
        )

    scope_name = _scope_binding_value(node, "scope_name")
    if scope_name is not None:
        # Mirror ScopeSettings.validate_name (max length, character class,
        # reserved labels) so a committed scope name cannot die at settings
        # load. The empty case is the missing-field arm above.
        try:
            _validate_max_length(scope_name, field_label="Scope name", max_length=_MAX_NODE_NAME_LENGTH)
            _validate_node_name_chars(scope_name, field_label="Scope name")
            if scope_name in _RESERVED_EDGE_LABELS:
                raise ValueError(f"Scope name '{scope_name}' is reserved. Reserved: {sorted(_RESERVED_EDGE_LABELS)}")
        except ValueError as exc:
            errors.append(_err(component, str(exc), "high", "scope_name_invalid"))

    scope_opener = _scope_binding_value(node, "scope_opener")
    if scope_opener is not None:
        opener_node = next((candidate for candidate in nodes if candidate.id == scope_opener), None)
        if opener_node is None or opener_node.node_type != "transform":
            errors.append(
                _err(
                    component,
                    f"Collector '{node.id}' scope_opener '{scope_opener}' does not name a transform node "
                    "in the pipeline. A scope opener is a multi-row transform (creates_tokens=True); set "
                    "scope_opener to the transform whose expanded rows this collector closes.",
                    "high",
                    "scope_opener_unknown",
                )
            )
        elif (
            opener_node.plugin is not None
            and opener_node.plugin in _known_transform_plugin_names()
            and opener_node.plugin not in _known_multi_row_transform_plugins()
        ):
            # Mirror of the builder's "Scope '{}' opener '{}' is not a
            # multi-row transform (creates_tokens=False)" rejection. An
            # unknown plugin name is owned by the plugin-availability checks.
            errors.append(
                _err(
                    component,
                    f"Collector '{node.id}' scope_opener '{scope_opener}' names transform '{opener_node.plugin}', "
                    "which is not a multi-row transform (creates_tokens=False), so it expands no rows into "
                    "the group this collector would close. Set scope_opener to an expanding transform "
                    "(for example json_explode or line_explode).",
                    "high",
                    "scope_opener_not_multi_row",
                )
            )

    return errors


def _collector_scope_topology_errors(nodes: tuple[NodeSpec, ...]) -> list[ValidationEntry]:
    """Cross-collector scope checks (spec §7 rule 1, parse-time half).

    Mirrors ``ElspethSettings._validate_scope_bindings``' authorable rejections
    — "Scope name '{}' is declared twice" and "Transform '{}' opens two scopes
    — one scope per opener". The former rule-8 mirror (escalate with provably
    no enclosing bound group) is deleted with ``on_group_failure`` itself
    (ADR-042 §6): group-failure handling is structural, so there is no
    declarable escalation target left to check.
    """
    errors: list[ValidationEntry] = []
    _err = ValidationEntry
    collectors = [node for node in nodes if node.node_type == "collector"]
    if not collectors:
        return errors

    scope_name_owners: dict[str, list[str]] = {}
    scope_opener_owners: dict[str, list[str]] = {}
    for node in collectors:
        scope_name = _scope_binding_value(node, "scope_name")
        if scope_name is not None:
            scope_name_owners.setdefault(scope_name, []).append(node.id)
        scope_opener = _scope_binding_value(node, "scope_opener")
        if scope_opener is not None:
            scope_opener_owners.setdefault(scope_opener, []).append(node.id)

    for scope_name, owners in scope_name_owners.items():
        if len(owners) > 1:
            errors.append(
                _err(
                    f"node:{owners[1]}",
                    f"Scope name '{scope_name}' is declared twice (collectors {owners}). Scope names must "
                    "be unique — give each collector its own scope_name.",
                    "high",
                    "scope_name_duplicate",
                )
            )
    for scope_opener, owners in scope_opener_owners.items():
        if len(owners) > 1:
            errors.append(
                _err(
                    f"node:{owners[1]}",
                    f"Transform '{scope_opener}' opens two scopes (collectors {owners}) — one scope per "
                    "opener. Point each collector's scope_opener at its own multi-row transform.",
                    "high",
                    "scope_opener_duplicate",
                )
            )

    return errors


@dataclass(frozen=True, slots=True)
class EdgeSpec:
    """Connection between two nodes.

    Attributes:
        id: Unique edge identifier.
        from_node: Source node ID (or "source" for the pipeline source).
        to_node: Destination node ID or sink name.
        edge_type: One of "on_success", "on_error", "route_true", "route_false", "fork".
        label: Display label (e.g. the route key for gate edges).
    """

    id: str
    from_node: str
    to_node: str
    edge_type: EdgeType
    label: str | None

    @classmethod
    def from_dict(cls, data: object) -> Self:
        """Restore all five stored keys, including a possibly null label."""
        d = _restore_object(data, "edge", allowed_fields={"id", "from_node", "to_node", "edge_type", "label"})
        return cls(
            id=_restore_text(d["id"], "edge.id"),
            from_node=_restore_text(d["from_node"], "edge.from_node"),
            to_node=_restore_text(d["to_node"], "edge.to_node"),
            edge_type=_restore_edge_type(d["edge_type"]),
            label=_restore_nullable_text(d["label"], "edge.label"),
        )


@dataclass(frozen=True, slots=True)
class OutputSpec:
    """Sink configuration.

    Attributes:
        name: Sink name (used as connection point in edges and routes).
        plugin: Sink plugin name (e.g. "csv", "json", "database").
        options: Plugin-specific configuration.
        on_write_failure: How to handle write failures ("discard" or a sink name).
        description: Optional composer-authored one-sentence prose describing
            what this step does, rendered on the Spec tab. Informational only:
            it never participates in validation, lowering, or review hashes.
    """

    name: str
    plugin: str
    options: Mapping[str, Any]
    on_write_failure: str
    description: str | None = None

    def __post_init__(self) -> None:
        freeze_fields(self, "options")

    @classmethod
    def from_dict(cls, data: object) -> Self:
        """Admit a current sink record without applying plugin schema rules."""
        d = _restore_object(data, "output", allowed_fields={"name", "plugin", "options", "on_write_failure", "description"})
        return cls(
            name=_restore_text(d["name"], "output.name"),
            plugin=_restore_text(d["plugin"], "output.plugin"),
            options=_restore_config_object(d["options"], "output.options"),
            on_write_failure=_restore_text(d["on_write_failure"], "output.on_write_failure"),
            description=_restore_omittable_text(d["description"], "output.description") if "description" in d else None,
        )


Severity = Literal["high", "medium", "low"]


class SchemaContractDetailDict(TypedDict):
    """JSON representation of :class:`SchemaContractDetail`."""

    producer: str
    consumer: str
    missing_fields: NotRequired[list[str]]
    extra_fields: NotRequired[list[str]]


@dataclass(frozen=True, slots=True)
class SchemaContractDetail:
    """Redaction-safe structural facts for a schema-contract rejection.

    The planner's repair feedback (``_allowlisted_candidate_feedback``)
    strips raw validation messages — they can quote plugin option values or
    row content — and keys enrichment on the closed ``error_code`` alone. A
    bare ``schema_contract_violation`` is not repairable within the repair
    budget: the planner must know WHICH edge failed and WHICH fields are
    missing. This detail carries exactly those facts and nothing else:
    ``producer``/``consumer`` are pipeline component identifiers (node ids /
    ``output:<name>`` / source producer ids) and the field tuples are schema
    FIELD NAMES from validated contract config — pipeline metadata the
    session owner authored, never user row content — so forwarding them does
    not re-open the message redaction boundary.
    """

    producer: str
    consumer: str
    missing_fields: tuple[str, ...] = ()
    extra_fields: tuple[str, ...] = ()

    def to_dict(self) -> SchemaContractDetailDict:
        """Serialize to a plain dict for JSON responses."""
        result = SchemaContractDetailDict(producer=self.producer, consumer=self.consumer)
        if self.missing_fields:
            result["missing_fields"] = list(self.missing_fields)
        if self.extra_fields:
            result["extra_fields"] = list(self.extra_fields)
        return result


class RowUnionFieldSchemaDetailDict(TypedDict):
    """One validated field declaration in row_union repair facts."""

    name: str
    field_type: str
    required: bool
    nullable: bool


@dataclass(frozen=True, slots=True)
class RowUnionFieldSchemaDetail:
    """Redaction-safe field metadata from validated schema configuration."""

    name: str
    field_type: str
    required: bool
    nullable: bool

    def to_dict(self) -> RowUnionFieldSchemaDetailDict:
        return RowUnionFieldSchemaDetailDict(
            name=self.name,
            field_type=self.field_type,
            required=self.required,
            nullable=self.nullable,
        )


class RowUnionBranchSchemaDetailDict(TypedDict):
    """One row_union branch's explicit schema declaration."""

    branch: str
    mode: Literal["fixed", "flexible"]
    fields: list[RowUnionFieldSchemaDetailDict]


@dataclass(frozen=True, slots=True)
class RowUnionBranchSchemaDetail:
    """Redaction-safe branch schema facts for planner repair."""

    branch: str
    mode: Literal["fixed", "flexible"]
    fields: tuple[RowUnionFieldSchemaDetail, ...]

    def to_dict(self) -> RowUnionBranchSchemaDetailDict:
        return RowUnionBranchSchemaDetailDict(
            branch=self.branch,
            mode=self.mode,
            fields=[field.to_dict() for field in self.fields],
        )


def _row_union_branch_schema_detail(
    branch: str,
    schema_config: SchemaConfig,
) -> RowUnionBranchSchemaDetail:
    """Project one already-proven explicit branch declaration."""
    mode = schema_config.mode
    assert mode in ("fixed", "flexible")
    assert schema_config.fields is not None
    return RowUnionBranchSchemaDetail(
        branch=branch,
        mode=mode,
        fields=tuple(
            RowUnionFieldSchemaDetail(
                name=field.name,
                field_type=field.field_type,
                required=field.required,
                nullable=field.nullable,
            )
            for field in schema_config.fields
        ),
    )


class RowUnionSchemaDetailDict(TypedDict):
    """Structured facts for a row_union schema incompatibility."""

    branches: list[RowUnionBranchSchemaDetailDict]
    conflicting_fields: list[str]


@dataclass(frozen=True, slots=True)
class RowUnionSchemaDetail:
    """Exact validated branch declarations needed to repair a row_union."""

    branches: tuple[RowUnionBranchSchemaDetail, ...]
    conflicting_fields: tuple[str, ...]

    def to_dict(self) -> RowUnionSchemaDetailDict:
        return RowUnionSchemaDetailDict(
            branches=[branch.to_dict() for branch in self.branches],
            conflicting_fields=list(self.conflicting_fields),
        )


class CoalesceUnionTypeDetailDict(TypedDict):
    """Structured facts for a union-coalesce shared-field type conflict."""

    field: str
    branch_a: str
    type_a: str
    branch_b: str
    type_b: str


@dataclass(frozen=True, slots=True)
class CoalesceUnionTypeDetail:
    """The exact conflicting declaration a union coalesce cannot merge.

    Same custody class as :class:`RowUnionSchemaDetail`: a field name and two
    branch names plus their declared types, all read from validated schema
    config — pipeline identifiers and schema field names, never user row
    content. The planner's feedback projection withholds raw validation
    messages, so without these facts the closed code names the failing NODE but
    not which FIELD conflicts. That gap is not hypothetical here: a branch can
    conflict on a field it never declared, because a plugin contributes its own
    computed output fields (``value_transform`` adds an operation target as
    ``any``), and no amount of re-reading the authored candidate reveals it.
    """

    field: str
    branch_a: str
    type_a: str
    branch_b: str
    type_b: str

    def to_dict(self) -> CoalesceUnionTypeDetailDict:
        return CoalesceUnionTypeDetailDict(
            field=self.field,
            branch_a=self.branch_a,
            type_a=self.type_a,
            branch_b=self.branch_b,
            type_b=self.type_b,
        )


@dataclass(frozen=True, slots=True)
class CandidateReviewReferenceFacts:
    """Candidate-local facts stamped only from a typed unknown-reference rejection.

    Internal transport to the planner; disclosure still requires per-entry
    option custody. Deliberately omitted from validation wire serialization.
    """

    unknown_requirement_id: str
    valid_requirement_ids: tuple[str, ...]


class MissingRequiredControlDict(TypedDict):
    """JSON representation of :class:`MissingRequiredControl`."""

    control_capability: str
    control_role: str
    control_plugin: str
    uncovered_llm_steps: int


@dataclass(frozen=True, slots=True)
class MissingRequiredControl:
    """One required control an edit would leave missing, as the refusal names it.

    ``control_plugin`` is the deployment's selected plugin for the capability,
    the thing to add; ``uncovered_llm_steps`` counts the LLM steps the edit
    leaves without it. Built only by the required-control admission authority.
    """

    capability: PluginCapability
    role: ControlRole
    plugin: str
    uncovered_llm_steps: int

    def __post_init__(self) -> None:
        if type(self.uncovered_llm_steps) is not int or self.uncovered_llm_steps < 1:
            raise ValueError("A missing required control leaves at least one LLM step uncovered")

    def to_dict(self) -> MissingRequiredControlDict:
        return MissingRequiredControlDict(
            control_capability=self.capability.value,
            control_role=self.role.value,
            control_plugin=self.plugin,
            uncovered_llm_steps=self.uncovered_llm_steps,
        )


class ValidationEntryDict(TypedDict):
    """JSON representation of :class:`ValidationEntry`."""

    component: str
    message: str
    severity: Severity
    error_code: NotRequired[str]
    contract: NotRequired[SchemaContractDetailDict]
    row_union_schema: NotRequired[RowUnionSchemaDetailDict]
    coalesce_union_type: NotRequired[CoalesceUnionTypeDetailDict]
    rejected_component: NotRequired[str]
    missing_controls: NotRequired[list[MissingRequiredControlDict]]


@dataclass(frozen=True, slots=True)
class ValidationEntry:
    """Structured validation message with component attribution.

    Scalar fields plus an optional frozen ``contract`` detail; frozen=True
    is sufficient for immutability.
    """

    component: str
    message: str
    severity: Severity
    error_code: str | None = None
    contract: SchemaContractDetail | None = None
    row_union_schema: RowUnionSchemaDetail | None = None
    coalesce_union_type: CoalesceUnionTypeDetail | None = None
    # The ``(kind, plugin)`` this entry is ABOUT, recorded by the producer at
    # the moment it builds the failure — where the identity is known
    # authoritatively — for the in-process consumer that would otherwise have
    # to recover it by parsing ``message``. Parsing is not recoverable here:
    # these messages interpolate model-authored option values, option KEYS,
    # and the component name itself, and three successive parsers were each
    # defeated by a different one of those (elspeth-1d8fc3da83).
    #
    # Set it ONLY where the identity has already been resolved through the
    # request's policy view; a name that has not been is exactly the input
    # that makes a downstream catalog lookup raise. Absent is the safe value —
    # consumers must fail closed on ``None`` rather than fall back to parsing.
    #
    # Deliberately IN-MEMORY ONLY: absent from ``ValidationEntryDict`` and
    # from ``to_dict`` below, so no wire shape, redaction manifest, or audit
    # projection moves. Keep it that way unless a wire consumer genuinely
    # needs it.
    plugin_identity: tuple[str, str] | None = None
    # The name or connection label that a naming rule refused. In-memory only,
    # for the same reason: the consumer must not read it out of ``message``.
    rejected_name: str | None = None
    # The validation-component ref (``source`` / ``source:<name>`` /
    # ``node:<id>`` / ``output:<name>``) a ``rejected_mutation`` entry is
    # ABOUT. ``component`` stays the literal discriminator
    # ``"rejected_mutation"`` — the merge, dispatch, and planner filters key on
    # it — so the subject rides here, stamped by the set_pipeline
    # per-component loops (``build_set_pipeline_candidate``) where the loop
    # variable IS the subject. Before this the subject lived only in the
    # message prefix (``Output 'main': ...``) and the planner's withholding
    # decision parsed it back with a regex; on a two-component rejection the
    # model had to match prose to learn which component each entry named
    # (elspeth-e405ad7cd2, F10). Absent means unattributable: consumers fail
    # closed rather than parse, exactly as for ``plugin_identity``. Unlike
    # ``plugin_identity`` this IS wire-carried — it exists so the model can
    # read it.
    rejected_component: str | None = None
    review_reference: CandidateReviewReferenceFacts | None = None
    # The required controls a ``required_control_coverage`` refusal names, as
    # typed entries; empty on every other entry. Wire-carried so the model and
    # the accept surfaces read the controls to add without parsing ``message``.
    missing_controls: tuple[MissingRequiredControl, ...] = ()

    def to_dict(self) -> ValidationEntryDict:
        """Serialize to a plain dict for JSON responses."""
        result = ValidationEntryDict(component=self.component, message=self.message, severity=self.severity)
        if self.error_code is not None:
            result["error_code"] = self.error_code
        if self.contract is not None:
            result["contract"] = self.contract.to_dict()
        if self.row_union_schema is not None:
            result["row_union_schema"] = self.row_union_schema.to_dict()
        if self.coalesce_union_type is not None:
            result["coalesce_union_type"] = self.coalesce_union_type.to_dict()
        if self.rejected_component is not None:
            result["rejected_component"] = self.rejected_component
        if self.missing_controls:
            result["missing_controls"] = [control.to_dict() for control in self.missing_controls]
        return result


EdgeContractDict = TypedDict(
    "EdgeContractDict",
    {
        "from": str,
        "to": str,
        "producer_guarantees": list[str],
        "consumer_requires": list[str],
        "missing_fields": list[str],
        "satisfied": bool,
    },
)


@dataclass(frozen=True, slots=True)
class EdgeContract:
    """Schema contract for a payload origin and consumer.

    Success routes from the same origin share a check. Source review
    distinguishes each step diverting that origin's rows to the output.
    """

    from_id: str
    to_id: str
    producer_guarantees: tuple[str, ...]
    consumer_requires: tuple[str, ...]
    missing_fields: tuple[str, ...]
    satisfied: bool
    diverted_by: str | None = None

    def to_dict(self) -> EdgeContractDict:
        """Serialize to a plain dict for JSON responses."""
        return {
            "from": self.from_id,
            "to": self.to_id,
            "producer_guarantees": list(self.producer_guarantees),
            "consumer_requires": list(self.consumer_requires),
            "missing_fields": list(self.missing_fields),
            "satisfied": self.satisfied,
        }


@dataclass(frozen=True, slots=True)
class ValidationSummary:
    """Stage 1 validation result.

    errors block execution. warnings are advisory but actionable.
    suggestions are optional improvements. edge_contracts shows one
    schema contract check per payload route. The producer is the real upstream walked past
    forwarding nodes, a node pair is emitted only where the consumer
    requires fields, and a sink pair is deduped per origin and diversion and
    emitted only where the sink requires fields AND the producer makes a
    static claim (the ADR-007 abstention clause). An absent pair is
    therefore "not checked", never "checked and satisfied".
    semantic_contracts shows one check per declared consumer requirement
    for each real upstream producer, including requirements sharing a field
    or code. An unresolvable producer is recorded under a ``"?"`` from_id.
    All are tuples for structured component attribution.
    """

    is_valid: bool
    errors: tuple[ValidationEntry, ...]
    warnings: tuple[ValidationEntry, ...] = ()
    suggestions: tuple[ValidationEntry, ...] = ()
    edge_contracts: tuple[EdgeContract, ...] = ()
    semantic_contracts: tuple[SemanticEdgeContract, ...] = ()


def _source_options_have_schema(options: Mapping[str, Any]) -> bool:
    """Return whether source options carry a schema under the current contract.

    Composer state can contain either the user-facing ``schema`` alias or the
    internal ``schema_config`` field name, because plugin config parsing allows
    population by either key. Read-only summaries and validation must use the
    same rule so they cannot drift.
    """
    return raw_options_have_schema(options)


def _known_batch_aware_transform_plugins() -> frozenset[str]:
    """Return transform names whose runtime config rejects declared inputs."""
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

    transforms = get_shared_plugin_manager().get_transforms()
    return frozenset(cls.name for cls in transforms if cls.is_batch_aware)


def _known_transform_plugin_names() -> frozenset[str]:
    """Return every registered transform plugin name (batch-aware or not)."""
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

    return frozenset(cls.name for cls in get_shared_plugin_manager().get_transforms())


def _known_multi_row_transform_plugins() -> frozenset[str]:
    """Return registered transform names that expand rows (creates_tokens=True).

    The scope-opener candidates (barrier-scopes spec §7 rule 5) — read from
    the same plugin attribute the builder's opener check and the rule-5
    census read, so the Stage-1 mirror cannot drift from the runtime.
    """
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

    return frozenset(cls.name for cls in get_shared_plugin_manager().get_transforms() if cls.creates_tokens)


def _known_batch_aware_transform_plugins_requiring_aggregation() -> frozenset[str]:
    """Return batch-aware transform names that do not support row-mode dispatch."""
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

    transforms = get_shared_plugin_manager().get_transforms()
    return frozenset(cls.name for cls in transforms if cls.is_batch_aware and not cls.supports_row_mode_when_batch_aware)


def _known_transform_plugins_emitting_one_row_per_buffered_row() -> frozenset[str]:
    """Return batch-aware transform names that ``output_mode: passthrough`` can carry (one output row per buffered row)."""
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

    transforms = get_shared_plugin_manager().get_transforms()
    return frozenset(cls.name for cls in transforms if cls.is_batch_aware and cls.flush_emits_one_row_per_buffered_row)


def _known_transform_plugins_requiring_aggregation_batch_context() -> frozenset[str]:
    """Return transform names that read the aggregation flush window (``ctx.aggregation_batch``)."""
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

    transforms = get_shared_plugin_manager().get_transforms()
    return frozenset(cls.name for cls in transforms if cls.requires_aggregation_batch_context)


def _known_transform_plugins_requiring_complete_source_batch() -> frozenset[str]:
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

    return frozenset(cls.name for cls in get_shared_plugin_manager().get_transforms() if cls.requires_complete_source_batch)


def _known_transform_plugin_batch_caps() -> Mapping[str, int]:
    """Return each capped transform's declared ``max_batch_rows`` (runtime_factory reads the same)."""
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

    return {cls.name: cls.max_batch_rows for cls in get_shared_plugin_manager().get_transforms() if cls.max_batch_rows is not None}


def _declared_input_fields_option(options: Mapping[str, Any]) -> object:
    """Return the raw declared-input-field option, including wrapper-shaped aggregations."""
    if _DECLARED_INPUT_FIELDS_OPTION in options:
        return options[_DECLARED_INPUT_FIELDS_OPTION]

    if "options" in options:
        nested_options = options["options"]
        if isinstance(nested_options, Mapping) and _DECLARED_INPUT_FIELDS_OPTION in nested_options:
            return nested_options[_DECLARED_INPUT_FIELDS_OPTION]

    return _MISSING_DECLARED_INPUT_FIELDS


def _batch_aware_required_input_fields_error(
    node_id: str,
    plugin_name: str | None,
    options: Mapping[str, Any],
) -> str | None:
    """Reject ADR-013 declared input fields on batch-aware transform configs."""
    if plugin_name is None or plugin_name not in _known_batch_aware_transform_plugins():
        return None

    declared_input_fields = _declared_input_fields_option(options)
    if declared_input_fields is _MISSING_DECLARED_INPUT_FIELDS or declared_input_fields in (None, [], ()):
        return None

    return (
        f"Node '{node_id}' sets required_input_fields={declared_input_fields!r}, "
        f"but transform '{plugin_name}' is batch-aware. ADR-013 declared input "
        "fields only have a non-batch pre-emission dispatch site; remove "
        "required_input_fields and express batch input requirements with "
        "schema.required_fields."
    )


def _batch_aware_placement_error(
    node_id: str,
    node_type: str,
    plugin_name: str | None,
    output_mode: str | None,
    trigger: UnparsedObject | None,
) -> str | None:
    """Reject a batch-aware transform from a node kind it cannot run in.

    Mirrors runtime_factory's placement refusals, from the same plugin class
    declarations: a batch-only plugin as a row transform, a plugin that reads
    the aggregation flush window as a collector, and a plugin whose flush does
    not emit exactly one row per buffered row as an aggregation under
    ``output_mode: passthrough``, and an aggregation whose trigger count
    exceeds the plugin's declared ``max_batch_rows``. An absent
    ``output_mode`` is the runtime default, ``transform``. A trigger that does
    not parse says nothing about the placement: the trigger check reports it
    with its own code and repair.
    """
    if plugin_name is None:
        return None

    if node_type == "aggregation" and plugin_name in _known_transform_plugins_requiring_complete_source_batch():
        parsed, _ = _parse_aggregation_trigger(node_id, trigger or {})
        if parsed is not None and (parsed.has_count or parsed.has_timeout or parsed.has_condition):
            return f"Node '{node_id}' uses '{plugin_name}', which requires an EOF-only trigger; omit trigger or use {{}}"

    batch_caps = _known_transform_plugin_batch_caps() if node_type == "aggregation" else {}
    if plugin_name in batch_caps:
        parsed, _ = _parse_aggregation_trigger(node_id, trigger or {})
        if parsed is not None:
            cap_error = aggregation_trigger_count_cap_error(node_id, plugin_name, batch_caps[plugin_name], parsed.count)
            if cap_error is not None:
                return cap_error

    if node_type == "collector" and plugin_name in _known_transform_plugins_requiring_aggregation_batch_context():
        return (
            f"Node '{node_id}' uses '{plugin_name}' as a collector, but the plugin requires an aggregation "
            "flush window (its trigger and row positions), which a collector's end_of_group flush does not have. "
            "Close the scope with a batch-aware plugin that reads no flush window; to keep this plugin, run it as an "
            "aggregation (with a trigger) downstream of the collector."
        )

    if plugin_name not in _known_batch_aware_transform_plugins_requiring_aggregation():
        return None

    if node_type == "transform":
        message = (
            f"Node '{node_id}' uses batch-aware transform '{plugin_name}' as node_type='transform'. "
            "Batch-aware transforms require the aggregation/batch path unless the plugin explicitly supports row mode. "
            "Configure this node as node_type='aggregation' with an aggregation trigger, or use a row-level transform instead."
        )
        if plugin_name not in _known_transform_plugins_emitting_one_row_per_buffered_row():
            message += (
                f" '{plugin_name}' does not declare that its flush emits exactly one row per buffered row, so "
                "give the aggregation output_mode: transform (the default)."
            )
        return message

    if (
        node_type == "aggregation"
        and output_mode == "passthrough"
        and plugin_name not in _known_transform_plugins_emitting_one_row_per_buffered_row()
    ):
        return (
            f"Node '{node_id}' uses '{plugin_name}' as an aggregation with output_mode: passthrough, but "
            f"'{plugin_name}' does not declare that its flush emits exactly one row per buffered row, which is what "
            "passthrough carries. "
            "Use output_mode: transform, so the rows its flush emits become new downstream tokens."
        )

    return None


def _batch_distribution_profile_contract_options(node: NodeSpec) -> Mapping[str, Any]:
    if not node_type_nests_contract_options(node.node_type):
        return node.options
    contract_options, _owner = get_aggregation_contract_options(node.options, owner=f"node:{node.id}")
    return contract_options


def _batch_distribution_profile_value_field_message(
    *,
    value_field: str,
    field_type: str,
) -> str:
    return (
        f"batch_distribution_profile.value_field '{value_field}' is numeric-only, "
        f"but upstream declares type {field_type} "
        "(batch_distribution_profile.value_field.numeric). "
        "Categorical distributions, barrier counts, and theme frequency should use batch_top_k "
        "with field set to the categorical column and group_by as needed, not batch_distribution_profile."
    )


def _producer_declared_field_type(
    producer_id: str,
    plugin_name: str | None,
    options: Mapping[str, Any],
    *,
    node_by_id: Mapping[str, NodeSpec],
    field_name: str,
) -> str | None:
    """Return a declared schema field type for a producer, or None when unknown."""
    is_source_producer = producer_id == "source" or producer_id.startswith("source:")
    owner = producer_id if is_source_producer else f"node:{producer_id}"
    raw_schema = get_raw_schema_config(options, owner=owner)
    if raw_schema is not None and raw_schema.fields is not None:
        for field in raw_schema.fields:
            if field.name == field_name:
                return field.field_type
        return None

    if is_source_producer:
        return None

    if producer_id not in node_by_id:
        return None
    producer_node = node_by_id[producer_id]
    if producer_node.plugin is None:
        return None
    if producer_node.node_type not in {"transform", "aggregation"}:
        return None

    try:
        from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

        transform = get_shared_plugin_manager().create_transform(
            producer_node.plugin,
            prepare_validation_probe_options(producer_node.options, plugin=producer_node.plugin),
        )
    except Exception as exc:
        if _is_config_probe_exception(exc):
            return None
        raise

    try:
        output_schema = transform._output_schema_config
        if output_schema is None or output_schema.fields is None:
            return None
        for field in output_schema.fields:
            if field.name == field_name:
                return field.field_type
        return None
    finally:
        transform.close()


# ``PluginManager._raise_if_invalid`` reports a failed plugin config as a bare
# ``ValueError`` whose message it builds as
# ``f"Invalid configuration for {label} '{name}':\n..."``. There is no type to
# match on, so this prefix is the only signal separating an expected draft
# config from a genuine engine defect. Coupled to that raise site: changing the
# message there must change these constants.
#
# The label is part of the prefix on purpose. Each probe knows which factory it
# called, so it tolerates only that factory's draft-config failure: a transform
# probe that swallowed "Invalid configuration for sink" would be swallowing an
# error it could not have produced, which is the shape of a masked defect.
_TRANSFORM_CONFIG_ERROR_PREFIX = "Invalid configuration for transform "
_SINK_CONFIG_ERROR_PREFIX = "Invalid configuration for sink "
_SOURCE_CONFIG_ERROR_PREFIX = "Invalid configuration for source "


# Repair advice for the two per-transform contract rules in
# ``_check_schema_contracts``. ``tools.generation`` imports these for its
# code-keyed catalogue rather than restating them, and
# ``test_transform_contract_advice_has_exactly_one_owner`` fails if a copy
# reappears there.
#
# The invariant is that the two surfaces do not CONTRADICT, not that they are
# identical: the message additionally carries per-target advice computed from
# the authored mapping, which a code-keyed catalogue cannot hold. So each text
# must stand alone on the path that reads it. In particular this catalogue text
# must never say "see the message" — the repair turn is the only reader of it
# and receives no message. That exact shape is a known live failure:
# ``plugin_options_invalid``'s fix once opened with "Apply exactly what 'detail'
# names" when no detail was present, which sent live planners chasing a field
# that did not exist and burned the repair budget.
#
# Why single ownership is load-bearing rather than tidy (elspeth-920bd88299).
# The two surfaces reach the planner on DISJOINT paths, so a divergence is
# invisible to whoever writes it:
#
# * the tool-call path (``upsert_node`` / ``preview_pipeline``) returns the
#   rendered message below and never the catalogue text;
# * the one-shot planner's REPAIR TURN gets only the catalogue text, because
#   ``pipeline_planner._allowlisted_candidate_feedback`` projects
#   ``explanation``/``suggested_fix`` from the ``error_code`` alone and withholds
#   the message (a custody boundary — the message quotes authored option values).
#
# 88137581b rewrote the message here and left the catalogue on advice authored
# in 7015a561f a month earlier, so the planner alternated remedy sets depending
# on how it had learned of the error and could not converge. Neither surface's
# text was pinned by any test, which is why the drift landed green.
_TRANSFORM_DECLARED_NOT_GUARANTEED_EXPLANATION: Final[str] = (
    "A field_mapper with select_only: true produced contradictory internal contract metadata: a required output field "
    "was absent from the mapping's computed guarantees. Since d4ae04b374 the mapping itself is the required-read "
    "authority; every configured target must therefore be present on every successful row. The rejection's 'contract' "
    "facts carry 'producer' and 'consumer' both set to that field_mapper's own node id — the contradiction is "
    "internal to one node, not an edge — and 'missing_fields', those absent fields."
)
_TRANSFORM_DECLARED_NOT_GUARANTEED_FIX: Final[str] = (
    "Do not mutate the pipeline to work around this error. Preserve the authored mapping and report the node and "
    "missing_fields as an internal field_mapper contract defect: the plugin must derive every mapping target into "
    "its output guarantees. For a fixed input schema, independently ensure it declares each configured flat source "
    "or dotted source's top-level root; emitted target names are not substitutes for those input fields."
)
_TRANSFORM_OUTPUT_COLLISION_EXPLANATION: Final[str] = (
    "A transform declares an output field that already arrives on its input row. The engine rejects a transform that "
    "would overwrite an existing input field, so the run fails on the first row. The rejection's 'contract' facts "
    "name the collision: 'producer' and 'consumer' both carry this same transform's own node id — not an upstream "
    "edge, because the colliding field can arrive from several upstream arms at once, so no single upstream producer "
    "is named — and 'extra_fields' lists the declared output field names that already definitely arrive on the input "
    "row (a lower bound: more names may collide than are listed)."
)
_TRANSFORM_OUTPUT_COLLISION_FIX: Final[str] = (
    "Change ONLY this node's output name, or the field(s) upstream of it: rename this transform's output to a name "
    "the row does not already carry — for an llm transform, change whichever option produced the colliding name: "
    "`response_field`, or the output_fields entry that equals it — OR rename or drop each name in 'extra_fields' "
    "upstream with a field_mapper before this node; resolve every listed name, not just one."
)
_PROMPT_TEMPLATE_UNDECLARED_ROW_FIELDS_EXPLANATION: Final[str] = (
    "A single-prompt llm node's prompt_template reads row fields its own options.required_input_fields does not "
    "declare. That declaration IS the node's input contract: it is what edge validation checks against the upstream "
    "producer's guarantees and what the engine verifies on every row, and at render the template sees only the "
    "declared fields. A reference outside it is required by nothing, so no producer is obliged to supply the field, "
    "and every row fails the whole node at render with 'Undeclared field'. The rejection names the node, the fields "
    "read, and the fields declared."
)
# The FIX text leads with rewrite-the-reference DELIBERATELY, and the ordering
# is the finding, not a style choice. Declaring the read name is correct only
# when the producer guarantees that exact spelling, and neither authoring layer
# can tell: ``SchemaContract.find_name`` matches a field's ``normalized_name``
# OR its ``original_name``, so ``{{ row.Name }}`` may resolve against a header
# ``Name`` while the row key is ``name``, and a ``field_mapper`` rename leaves
# an ``original_name`` no declaration can carry. ``verify_declared_required_fields``
# is a plain set difference over row keys with NO dual-name limb — measured,
# declaring the read name in either shape is ACCEPTED at config time and then
# raises ``DeclaredRequiredInputFieldsViolation`` on EVERY row. Leading with it
# would hand the planner a repair that clears this error and breaks the run.
_PROMPT_TEMPLATE_UNDECLARED_ROW_FIELDS_FIX: Final[str] = (
    "Change ONLY that node. Rewrite each reference to a field the node already declares, by its declared name — that "
    "always applies, and 'correcting' the declaration to match a template typo moves the failure rather than "
    "clearing it. Add a name to "
    "options.required_input_fields ONLY if the upstream producer guarantees that exact name: declaring one it does "
    "not guarantee is refused when the pipeline is validated. "
    'Where the rejection shows a parenthesised form, declare THAT — a bracket literal such as row["Original Header"] '
    "is not a legal declaration entry and is rejected on application. Send the full list: "
    "a patch replaces the option's value, it does not append. Do not answer this by emptying "
    "required_input_fields: [] withdraws the contract for every field the node reads, including the unconditional ones."
)

# Shared by the live ``fork_branch_multiple_barriers`` message and the catalogue
# records for a split fork: a nested merge publishes one field per branch name,
# so moving or renaming a branch changes what its readers can name.
NESTED_MERGE_FIELDS_REWIRE: Final[str] = (
    "A nested merge publishes one field per branch name: update every downstream reference to a branch you rename or move."
)

# Catalogue guidance for ``query_input_columns_undeclared``. The FIX is the
# plugin layer's remedy verbatim — the rejection message ends with it too — so
# the tool-call surface and the planner's repair turn cannot drift
# (elspeth-a10d15055b).
_QUERY_INPUT_COLUMNS_UNDECLARED_EXPLANATION: Final[str] = (
    "A multi-query llm node declares options.required_input_fields, but one of its queries reads a row column that "
    "declaration does not cover — through an input_fields value (template variable → row column) or a "
    "'row.source_row.<column>' reference. The declaration IS the node's input contract, the only thing edge "
    "validation checks against the upstream producer, so nothing obliges a producer to supply that column and every "
    "row without it fails the query with template_context_failed. The rejection names the query, the columns read, "
    "and the fields declared."
)
_QUERY_INPUT_COLUMNS_UNDECLARED_FIX: Final[str] = MULTI_QUERY_UNDECLARED_COLUMNS_REMEDY
_QUERY_GENERATED_FIELDS_REQUIRED_EXPLANATION: Final[str] = MULTI_QUERY_GENERATED_INPUT_EXPLANATION
_QUERY_GENERATED_FIELDS_REQUIRED_FIX: Final[str] = MULTI_QUERY_GENERATED_INPUT_REMEDY

# Catalogue guidance for the two prompt-role codes. The plugin runtime accepts
# an llm node with no system prompt (a YAML author may omit one); the composer
# does not, because every composer-authored llm node is reviewed role by role
# and an absent role is a decision nobody saw. Session 60ab6a67 shipped two
# nodes with a user prompt only: the skill said to fill the missing role and
# nothing at Stage 1 pushed back. The FIX never offers a default text — the
# planner authors the role or asks the user; the server writes neither.
_LLM_SYSTEM_PROMPT_MISSING_EXPLANATION: Final[str] = (
    "An llm node has no system prompt. Every composer-authored llm node carries both prompt roles — "
    "options.system_prompt (the model's role and task constraints) and a user prompt (the row data and the requested "
    "reply) — and both are shown to the user for approval. An absent, null, or blank system_prompt sends the model "
    "the user prompt alone, with a role nobody wrote or reviewed. This applies in single-prompt and multi-query mode "
    "alike: system_prompt is shared by every query on the node."
)
_LLM_SYSTEM_PROMPT_MISSING_FIX: Final[str] = (
    "Change ONLY that node: set options.system_prompt. If the user supplied system-prompt "
    "text, use it verbatim. If they supplied only the user prompt, keep their user prompt unchanged and author a "
    "short task-specific system prompt from what they asked the LLM to do — the role and the constraints on the "
    "reply — and tell them you drafted it; it appears on the prompt approval card for them to edit or accept. If you "
    "cannot tell what role the LLM should take, ask the user before proceeding. Never send an empty or placeholder "
    "system prompt, and never move the user's prompt text into system_prompt to satisfy this check."
)
_LLM_USER_PROMPT_MISSING_EXPLANATION: Final[str] = (
    "An llm node has no user prompt. Every composer-authored llm node carries both prompt roles, and the user prompt "
    "is the one that passes row data to the model: options.prompt_template in single-prompt mode, or in multi-query "
    "mode each query's own template, falling back to the node-level options.prompt_template for a query without "
    "one. The rejection names the node and, in multi-query mode, each query left without a template."
)
_LLM_USER_PROMPT_MISSING_FIX: Final[str] = (
    "Change ONLY that node: set options.prompt_template (or the named queries' template). "
    "Use the user's prompt text verbatim if they supplied it; otherwise author a template that passes the upstream "
    "fields the task needs as '{{ row.<field> }}', declares them in options.required_input_fields, and asks for the "
    "requested reply. If the user has not said what the LLM should do, ask before proceeding."
)


def _is_plugin_config_probe_exception(exc: Exception, *, config_error_prefix: str) -> bool:
    """Return True only for expected draft/config failures from probe construction.

    The single probe-tolerance taxonomy for this module and for every other
    composer consumer (including ``_semantic_validator``), which
    reuses it rather than restating it. Composer probes construct plugins from in-progress composer/
    LLM/user-authored config, so a config, lookup, or template failure is
    ordinary external input and the caller abstains. Anything else is a
    genuine engine defect and must crash through.

    The typed exceptions are shared across plugin kinds — a missing plugin or a
    bad template is the same draft-config event whichever factory raised it.
    Only the untyped ``ValueError`` needs the per-kind prefix.
    A missing fingerprint key is a deployment setting the probe cannot supply,
    so it abstains.
    """
    from elspeth.contracts.security import SecretFingerprintError
    from elspeth.plugins.infrastructure.config_base import PluginConfigError
    from elspeth.plugins.infrastructure.manager import PluginNotFoundError
    from elspeth.plugins.infrastructure.templates import TemplateError
    from elspeth.plugins.infrastructure.validation import UnknownPluginTypeError

    if isinstance(
        exc,
        (DeferredBlobContractProbe, PluginConfigError, PluginNotFoundError, SecretFingerprintError, TemplateError, UnknownPluginTypeError),
    ):
        return True
    return type(exc) is ValueError and str(exc).startswith(config_error_prefix)


def _is_config_probe_exception(exc: Exception) -> bool:
    """Transform-probe tolerance — the established name, unchanged in behaviour."""
    return _is_plugin_config_probe_exception(exc, config_error_prefix=_TRANSFORM_CONFIG_ERROR_PREFIX)


def _is_sink_config_probe_exception(exc: Exception) -> bool:
    """Sink-probe tolerance.

    Verified against the live registry rather than assumed to match the
    transform set: a partial ``text`` config (missing ``schema``, a ``field``
    that is not an identifier, an unsupported ``encoding``) all surface as the
    prefixed ``ValueError``, and an unregistered sink name as
    ``UnknownPluginTypeError``.
    """
    return _is_plugin_config_probe_exception(exc, config_error_prefix=_SINK_CONFIG_ERROR_PREFIX)


def _is_source_config_probe_exception(exc: Exception) -> bool:
    """Source-probe tolerance."""
    return _is_plugin_config_probe_exception(exc, config_error_prefix=_SOURCE_CONFIG_ERROR_PREFIX)


@dataclass(frozen=True, slots=True)
class _ValidationProbeEntry:
    """One cached construction outcome: the instance, or the exception it raised.

    ``holder`` is retained only so the options object whose identity keys
    the entry cannot be collected and its id recycled while the cache lives.
    """

    holder: NodeSpec | ProducerEntry
    instance: TransformProtocol | None
    failure: Exception | None


class ValidationProbeCache:
    """One validation-only transform instance per node for the life of one ``validate()``.

    Stage 1 asks a constructed transform six questions per node — its output
    schema, collision surface, declared inputs, pass-through vote, emit
    profile and, in the semantic validator, its input requirements — and
    every question used to construct and close an instance of its own. Each
    construction is a pydantic parse of the plugin config, so an 80-node llm
    chain paid for 480 parses per validate, and the composer's review-debt
    check runs validate four times per import (elspeth-97b15928bc). The
    questions are pure reads of the same declared surfaces, so one instance
    per node answers all of them.

    Keyed on the plugin name and the IDENTITY of the node's deep-frozen
    options object: ``ProducerEntry.options`` IS ``NodeSpec.options`` (the
    resolver stores the same object), so every site that names a node lands
    on one entry. A construction failure is cached and re-raised at every
    site, so each site's own tolerance arm still decides what a failed draft
    node means for its rule. Instances are built under
    ``plugin_preflight_mode`` — a validate is a question, not a run, exactly
    as ``_semantic_validator._side_effect_free_probe`` documents — and are
    closed exactly once, when the owning ``validate()`` returns.
    """

    __slots__ = ("_entries",)

    def __init__(self) -> None:
        self._entries: dict[tuple[str, int], _ValidationProbeEntry] = {}

    def __enter__(self) -> ValidationProbeCache:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc_value: BaseException | None, traceback: TracebackType | None) -> None:
        self.close()

    def transform(self, plugin: str, holder: NodeSpec | ProducerEntry) -> TransformProtocol:
        """Return the node's probe instance, constructing it on first use.

        Raises the construction exception — the same object, every time —
        when the plugin does not build from the node's options; callers apply
        ``_is_config_probe_exception`` exactly as they did to their own
        construction.
        """
        key = (plugin, id(holder.options))
        if key not in self._entries:
            return self._construct(key, plugin, holder)
        entry = self._entries[key]
        if entry.failure is not None:
            raise entry.failure
        if entry.instance is None:
            raise AssertionError(f"probe entry for {plugin!r} holds neither an instance nor a failure")
        return entry.instance

    def _construct(self, key: tuple[str, int], plugin: str, holder: NodeSpec | ProducerEntry) -> TransformProtocol:
        # Imported at call time, like every probe site before it: tests
        # substitute the shared manager by patching this module attribute.
        from elspeth.plugins.infrastructure.config_base import PluginConfigError
        from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
        from elspeth.plugins.infrastructure.preflight import plugin_preflight_mode
        from elspeth.plugins.infrastructure.validation import get_transform_config_model

        try:
            # A batch-aware transform refuses ADR-013 declared input fields in its
            # constructor with FrameworkBugError, which no probe site tolerates, so
            # an authored option would crash validate(). The node rules report it
            # typed (``batch_required_fields_invalid``); to the probe it is a
            # config failure. Only whether the helper refuses is read here, and
            # the registry is consulted only when the option is present.
            if (
                _declared_input_fields_option(holder.options) is not _MISSING_DECLARED_INPUT_FIELDS
                and _batch_aware_required_input_fields_error(plugin, plugin, holder.options) is not None
            ):
                raise PluginConfigError(
                    f"Invalid configuration for transform '{plugin}': required_input_fields on a batch-aware transform",
                    cause="batch_aware_declared_input_fields",
                    plugin_name=plugin,
                    component_type="transform",
                )
            probe_options = prepare_validation_probe_options(holder.options, plugin=plugin)
            with plugin_preflight_mode(True):
                try:
                    instance = get_shared_plugin_manager().create_transform(plugin, probe_options)
                except Exception as exc:
                    if not _is_config_probe_exception(exc):
                        raise
                    # A marker can live in an unused option while construction
                    # still computes a valid contract. Defer only after failure,
                    # and only when every typed error is explained by a valid
                    # marker (``only_marker_errors``: at or under its path, the
                    # other branch of its union, or a min_length container
                    # holding it). Unknown fields and mixed config errors
                    # remain failures, even if their values are markers.
                    try:
                        config_model = get_transform_config_model(plugin, probe_options)
                    except ValueError:
                        # Provider dispatch rejects before a config model exists;
                        # retain the manager's original classified config error.
                        raise exc from None
                    if config_model is not None:
                        try:
                            config_model.from_dict(probe_options, plugin_name=plugin)
                        except (PluginConfigError, PydanticValidationError) as config_error:
                            cause = config_error if isinstance(config_error, PydanticValidationError) else config_error.__cause__
                            if isinstance(cause, PydanticValidationError):
                                details = cause.errors(include_url=False)
                                if only_marker_errors(details, probe_options):
                                    raise DeferredBlobContractProbe from exc
                    raise
        except Exception as exc:
            # Remembered so every later site sees the same failure, then
            # re-raised for this site's own tolerance arm.
            self._entries[key] = _ValidationProbeEntry(holder, instance=None, failure=exc)
            raise
        self._entries[key] = _ValidationProbeEntry(holder, instance=instance, failure=None)
        return instance

    def close(self) -> None:
        """Close every constructed instance once.

        ``ExitStack`` runs every close even when one raises, so a failing
        plugin close cannot leak its siblings; the failures chain out.
        """
        entries, self._entries = self._entries, {}
        with ExitStack() as stack:
            for entry in entries.values():
                if entry.instance is not None:
                    stack.callback(entry.instance.close)


class _SinkDeclarations(NamedTuple):
    """What one constructed sink declares: its required fields and its read declarations."""

    required: frozenset[str]
    reads: frozenset[str]


def _probe_sink_declarations(plugin: str, options: Mapping[str, Any]) -> _SinkDeclarations:
    """Read ``plugin``'s ``declared_required_fields`` and ``declared_read_fields`` off ONE constructed sink.

    ``declared_read_fields`` is Rule S's sink input (the field-name spelling
    rule): the same property ``core/dag/builder.py`` feeds to ``NodeInfo`` for
    ``validate_declared_field_spellings`` and ``SinkExecutor`` checks per row.
    Both answers come off one construction, and ``_check_schema_contracts``
    asks once per output per validate, so the second question costs no second
    pydantic parse. The rest of this docstring is about the required half.

    Sink-side twin of ``_probe_transform_declared_inputs``, and for the same
    reason: a sink's requirement is not a pure function of its ``schema:``
    block. ``text`` and ``document`` union the field they WRITE FROM into their
    requirement (``get_effective_required_fields() | {self._field}``), which is
    an ordinary option — ``field:`` — that ``required_input_fields`` never names
    and the schema block never declares. Reading the raw config surfaces alone
    therefore under-computes the requirement to the empty set, and Rule B's
    ``if not sink_required and sink_locked_input is None: continue`` then skips
    the whole sink. Composer validated GREEN a pipeline the DAG build rejects
    with "Sink 'text' requires fields ['body']", leaving the authoring loop no
    error to repair against. Both plugins are in ``REQUIRED_WEB_PLUGIN_IDS``, so
    this was live on the web surface.

    ``declared_required_fields`` is read through ``sink_declared_required_fields``
    — the SAME accessor the engine's own check uses
    (``engine/executors/sink_required_fields.py``) on the SAME attribute
    ``core/dag/builder.py`` feeds to ``NodeInfo`` and
    ``validate_sink_required_fields`` then enforces. One implementation, not a
    mirror free to drift: a sink that computes its requirement from any option
    is picked up here for free, with no arm to add. That is the point — an
    enumeration of "the sinks that consume a field" would be a hand-restated
    set, i.e. this defect again for whichever sink is written next.

    Construction runs under ``plugin_preflight_mode`` because asking a sink what
    it declares must not do what a run does: ``CSVSink``/``JSONSink`` resolve an
    output collision path in ``__init__`` unless the guard is set, which
    inspects the filesystem and, under ``auto_increment``, picks a name no run
    claimed. ``_semantic_validator._side_effect_free_probe`` documents the same
    seam ("semantic validation is a QUESTION, not a run").

    A construction failure abstains with the empty set, matching both transform
    probes: a draft sink whose options do not yet build is owned by the existing
    config-validation paths, and this rule must not turn an incomplete draft
    into a hard error. ``validate()`` runs on every composer tool call, so a
    raise here would be a live 500 — strictly worse than the false accept. The
    tolerated set is verified rather than assumed (see
    ``_is_sink_config_probe_exception``); a non-config exception is a genuine
    engine defect and crashes through.
    """
    from elspeth.contracts.plugin_roles import sink_declared_required_fields
    from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
    from elspeth.plugins.infrastructure.preflight import plugin_preflight_mode

    try:
        with plugin_preflight_mode(True):
            sink = get_shared_plugin_manager().create_sink(
                plugin,
                prepare_validation_probe_options(options, plugin=plugin),
            )
    except Exception as exc:
        if not _is_sink_config_probe_exception(exc):
            raise
        return _SinkDeclarations(frozenset(), frozenset())
    try:
        declared = sink_declared_required_fields(sink)
        reads = sink.declared_read_fields
    finally:
        sink.close()
    # None means "not a sink-role plugin" to the accessor's structural test.
    # Abstain rather than invent: the raw-config union at the call site keeps
    # whatever the schema block declared.
    return _SinkDeclarations(declared if declared is not None else frozenset(), reads)


def _sink_probe_defers(output: OutputSpec) -> bool:
    """Whether ``output``'s config fails only where a valid file reference stands.

    ``_probe_sink_declarations`` abstains to the empty requirement on any
    construction failure, so a ``text`` or ``document`` sink whose ``path`` or
    ``field`` holds a file reference loses the ``field`` it requires. The
    runtime preflight decides that requirement on the real bytes; this is the
    test for saying so. The rule is the transform probe's (``only_marker_errors``):
    unknown fields and mixed config errors are config failures, not deferrals.
    """
    if _sink_path_file_reference_errors(output) or not holds_inline_content_reference(deep_thaw(output.options)):
        return False
    from elspeth.plugins.infrastructure.config_base import PluginConfigError
    from elspeth.plugins.infrastructure.validation import get_sink_config_model

    probe_options = prepare_validation_probe_options(output.options, plugin=output.plugin)
    try:
        config_model = get_sink_config_model(output.plugin)
        if config_model is not None:
            config_model.from_dict(probe_options, plugin_name=output.plugin)
    except PluginConfigError as config_error:
        # ``from_dict`` chains the error ``model_validate`` raised, always pydantic's own
        # class; a pre-check refusal has no cause. Anything else is a config failure.
        cause = config_error.__cause__
        return type(cause) is PydanticValidationError and only_marker_errors(cause.errors(include_url=False), probe_options)
    except Exception as exc:
        if not _is_sink_config_probe_exception(exc):
            raise
    return False


# A file reference where a local path stands can never run. The save path
# (``web/execution/_validation_authoring.py``) and run admission
# (``web/execution/service.py``) confine the keys in ``web/paths.py`` and admit
# only a non-empty string there; a reference
# is neither, so the reference alone decides it here, over the same keys.
def _local_path_file_reference_entry(component: str, subject: str, key: str) -> ValidationEntry:
    return ValidationEntry(
        component,
        f"{subject} {key} must be a string path; an attached file cannot stand there.",
        "high",
        "plugin_options_invalid",
    )


def _source_path_file_reference_errors(source_name: str, source: SourceSpec) -> tuple[ValidationEntry, ...]:
    """A file reference at a ``SOURCE_LOCAL_PATH_OPTION_KEYS`` key of a source."""
    component = "source" if source_name == "source" else f"source:{source_name}"
    return tuple(
        _local_path_file_reference_entry(component, f"Source '{source_name}'", key)
        for key in SOURCE_LOCAL_PATH_OPTION_KEYS
        if key in source.options and is_inline_content_reference(deep_thaw(source.options[key]))
    )


def _sink_path_file_reference_errors(output: OutputSpec) -> tuple[ValidationEntry, ...]:
    """A file reference at a ``SINK_LOCAL_PATH_OPTION_KEYS`` key of an output."""
    return tuple(
        _local_path_file_reference_entry(f"output:{output.name}", f"Sink '{output.name}'", key)
        for key in SINK_LOCAL_PATH_OPTION_KEYS
        if key in output.options and is_inline_content_reference(deep_thaw(output.options[key]))
    )


def _nested_path_file_reference_errors(node: NodeSpec) -> tuple[ValidationEntry, ...]:
    """A file reference at a ``NESTED_LOCAL_PATH_OPTION_KEYS`` key of a node's ``provider_config``."""
    if node.plugin is None or "provider_config" not in node.options:
        return ()
    provider_config = deep_thaw(node.options["provider_config"])
    if type(provider_config) is not dict:
        return ()
    return tuple(
        _local_path_file_reference_entry(f"node:{node.id}", f"{node.node_type.capitalize()} '{node.id}'", f"provider_config.{key}")
        for key in NESTED_LOCAL_PATH_OPTION_KEYS
        if key in provider_config and is_inline_content_reference(provider_config[key])
    )


def _batch_distribution_profile_warnings(
    sources: Mapping[str, SourceSpec],
    nodes: tuple[NodeSpec, ...],
) -> tuple[ValidationEntry, ...]:
    """Advise on unknown profile inputs. The shared declaration check owns refusals."""
    from elspeth.web.composer._producer_resolver import ProducerResolver

    warnings: list[ValidationEntry] = []
    node_by_id = {node.id: node for node in nodes}
    resolver = ProducerResolver.build(
        source=None,
        sources=sources,
        nodes=nodes,
        sink_names=frozenset(),
    )

    for node in nodes:
        if node.plugin != "batch_distribution_profile":
            continue
        options = _batch_distribution_profile_contract_options(node)
        if "value_field" not in options:
            continue
        value_field = options["value_field"]
        if type(value_field) is not str or not value_field.strip():
            continue
        value_field = value_field.strip()

        producer = resolver.walk_to_real_producer(node.input)
        if producer is None:
            warnings.append(
                ValidationEntry(
                    f"node:{node.id}",
                    (
                        f"batch_distribution_profile.value_field '{value_field}' is numeric-only, "
                        "but the upstream producer is unresolved "
                        "(batch_distribution_profile.value_field.numeric). "
                        "If this field is categorical, use batch_top_k instead."
                    ),
                    "high",
                )
            )
            continue

        field_type = _producer_declared_field_type(
            producer.producer_id,
            producer.plugin_name,
            producer.options,
            node_by_id=node_by_id,
            field_name=value_field,
        )
        if field_type is None:
            warnings.append(
                ValidationEntry(
                    f"node:{node.id}",
                    (
                        f"batch_distribution_profile.value_field '{value_field}' is numeric-only, "
                        "but upstream schema is observed or does not declare the field type. "
                        "Inspect a data sample before execute "
                        "(batch_distribution_profile.value_field.numeric); "
                        "categorical distributions should use batch_top_k."
                    ),
                    "high",
                )
            )

    return tuple(warnings)


def _runtime_connection_targets(
    sources: Mapping[str, SourceSpec],
    nodes: tuple[NodeSpec, ...],
) -> set[str]:
    """Collect runtime routing targets from connection fields.

    Stage 1 validity must follow the same routing model as generate_yaml()
    and DAG build: source/node connection fields define runtime topology, while
    non-sink UI edges are advisory/editor state.
    """
    from elspeth.web.composer._producer_resolver import _SELF_PUBLISHING_KINDS_REACHABLE_AS_TARGETS

    targets: set[str] = set()
    for source in sources.values():
        targets.add(source.on_success)
    for node in nodes:
        # Deliberately NOT ``published_success_connection`` — this is the one
        # site that must exclude ``queue``, because a queue's ``input`` IS its
        # own id and putting that id into the reachable TARGET set would let an
        # orphan queue satisfy its own input, deleting the
        # ``node_input_not_reachable`` check this function exists to make
        # possible. The exclusion and its full reasoning live with the
        # authority, at ``_producer_resolver``'s
        # ``_SELF_PUBLISHING_KINDS_REACHABLE_AS_TARGETS``.
        #
        # DERIVED rather than enumerated here on purpose: this site previously
        # hand-wrote the subset as a literal and drifted from the authority —
        # it listed only ``coalesce``, so a pipeline the runtime builds and
        # runs was rejected with ``node_input_not_reachable`` on the
        # aggregation's consumer. A fourth implicit-publisher kind must not be
        # able to go the same way, so do not re-inline a literal here.
        if node.on_success is not None:
            targets.add(node.on_success)
        elif node.node_type in _SELF_PUBLISHING_KINDS_REACHABLE_AS_TARGETS:
            targets.add(node.id)
        if node.on_error is not None and node.on_error != "discard":
            targets.add(node.on_error)
        if node.routes is not None:
            targets.update(target for target in node.routes.values() if target != _DISCARD_ROUTE_TARGET)
        if node.fork_to is not None:
            targets.update(node.fork_to)
    return targets


# Node kinds that declare their inbound wiring through ``branches`` rather than
# the scalar ``input``. The frontend's FAN_IN_NODE_TYPES mirrors this tuple, and
# test_graph_topology_parity imports it to check the two agree.
_FAN_IN_NODE_TYPES: Final[tuple[str, ...]] = ("coalesce", "row_union")


def _runtime_node_input_connections(node: NodeSpec) -> tuple[str, ...]:
    """Return a node's input connections, including identity branches for barriers."""
    return _coalesce_branch_connections(node.branches) if node.node_type in _FAN_IN_NODE_TYPES else (node.input,)


def _runtime_consumer_connections(nodes: tuple[NodeSpec, ...]) -> set[str]:
    """Return connection names runtime can resolve to processing nodes."""
    return {connection for node in nodes for connection in _runtime_node_input_connections(node)}


def _runtime_connection_is_downstream(
    origin: str,
    target: str,
    sources: Mapping[str, SourceSpec],
    nodes: tuple[NodeSpec, ...],
) -> bool:
    """Return whether ``target`` is exclusively derived from ``origin``."""
    is_downstream, _lineage = _runtime_connection_lineage(origin, target, sources, nodes)
    return is_downstream


def _runtime_connection_lineage(
    origin: str,
    target: str,
    sources: Mapping[str, SourceSpec],
    nodes: tuple[NodeSpec, ...],
) -> tuple[bool, tuple[NodeSpec, ...]]:
    """Return exclusive lineage from ``origin`` to ``target``.

    Ordinary connections have one producer (the duplicate-producer check owns
    ambiguity), so one proven predecessor establishes lineage. A queue is the
    deliberate exception: it can have many producers, and every predecessor
    must derive from the mapped fork alias. Otherwise one valid branch path
    could hide unrelated queue traffic and bypass row_union correlation.

    The lineage excludes the producer of ``origin`` itself. For a fork alias,
    this makes the originating fork gate the traversal boundary while retaining
    every node inside the branch for row_union hazard checks.
    """
    from elspeth.web.composer._producer_resolver import ProducerResolver, is_source_producer_id

    resolver = ProducerResolver.build(
        source=None,
        sources=sources,
        nodes=nodes,
        sink_names=frozenset(),
    )
    connection_memo: dict[str, tuple[bool, frozenset[str]]] = {}

    def _producer_is_compatible(
        producer: ProducerEntry,
        *,
        visiting: frozenset[str],
    ) -> tuple[bool, frozenset[str]]:
        if is_source_producer_id(producer.producer_id):
            return False, frozenset()
        producer_node = resolver.get_node(producer.producer_id)
        if producer_node is None:
            return False, frozenset()
        if producer_node.node_type in _FAN_IN_NODE_TYPES:
            dependencies = _coalesce_branch_connections(producer_node.branches)
            if not dependencies:
                return False, frozenset()
            lineage = frozenset((producer_node.id,))
            for dependency in dependencies:
                is_compatible, dependency_lineage = _connection_is_compatible(dependency, visiting=visiting)
                if not is_compatible:
                    return False, frozenset()
                lineage |= dependency_lineage
            return True, lineage
        if producer_node.node_type == "queue":
            # Queue compatibility is resolved through every registered
            # predecessor in _connection_is_compatible(), never through the
            # queue's structural input placeholder.
            return _connection_is_compatible(producer_node.id, visiting=visiting)
        is_compatible, lineage = _connection_is_compatible(producer_node.input, visiting=visiting)
        if not is_compatible:
            return False, frozenset()
        return True, lineage | {producer_node.id}

    def _connection_is_compatible(
        connection_name: str,
        *,
        visiting: frozenset[str],
    ) -> tuple[bool, frozenset[str]]:
        if connection_name == origin:
            return True, frozenset()
        if connection_name in visiting:
            return False, frozenset()
        if connection_name in connection_memo:
            return connection_memo[connection_name]
        next_visiting = visiting | {connection_name}
        producer = resolver.find_producer_for(connection_name)
        if producer is None:
            result: tuple[bool, frozenset[str]] = (False, frozenset())
            connection_memo[connection_name] = result
            return result
        producer_node = resolver.get_node(producer.producer_id)
        if producer_node is not None and producer_node.node_type == "queue":
            predecessors = resolver.queue_predecessors(producer_node.id)
            if not predecessors:
                result = (False, frozenset())
                connection_memo[connection_name] = result
                return result
            lineage = frozenset((producer_node.id,))
            for predecessor in predecessors:
                is_compatible, predecessor_lineage = _producer_is_compatible(predecessor, visiting=next_visiting)
                if not is_compatible:
                    result = (False, frozenset())
                    connection_memo[connection_name] = result
                    return result
                lineage |= predecessor_lineage
            result = (True, lineage)
            connection_memo[connection_name] = result
            return result
        result = _producer_is_compatible(producer, visiting=next_visiting)
        connection_memo[connection_name] = result
        return result

    is_compatible, lineage_ids = _connection_is_compatible(target, visiting=frozenset())
    if not is_compatible:
        return False, ()
    return True, tuple(node for node in nodes if node.id in lineage_ids)


def _runtime_nodes_downstream_of_connection(
    connection_name: str,
    nodes: tuple[NodeSpec, ...],
) -> tuple[NodeSpec, ...]:
    """Return processing nodes reachable from a runtime connection.

    Mirrors the runtime builder's forward graph walk closely enough for the
    row_union group-indivisibility guard: all success/error/route/fork outputs
    are traversed, identity and mapped barrier inputs are both topology edges,
    and structural queue placeholders are skipped.
    """
    from elspeth.web.composer._producer_resolver import published_success_connection

    reachable_connections = {connection_name}
    reachable_node_ids: set[str] = set()
    ordered_nodes: list[NodeSpec] = []
    changed = True
    while changed:
        changed = False
        for node in nodes:
            if node.id in reachable_node_ids or node.node_type == "queue":
                continue
            inputs = _runtime_node_input_connections(node)
            if reachable_connections.isdisjoint(inputs):
                continue
            reachable_node_ids.add(node.id)
            ordered_nodes.append(node)
            changed = True
            # DERIVED, not restated. Queues are skipped above, so this only
            # ever sees a coalesce or an aggregation publishing under its own
            # id; both name a connection DIFFERENT from their own input, so
            # the walk still needs a real upstream producer to reach them.
            published_success = published_success_connection(node)
            if published_success is not None:
                reachable_connections.add(published_success)
            if node.on_error is not None and node.on_error != _DISCARD_ROUTE_TARGET:
                reachable_connections.add(node.on_error)
            if node.routes is not None:
                reachable_connections.update(
                    target for target in node.routes.values() if target not in (_DISCARD_ROUTE_TARGET, _FORK_ROUTE_TARGET)
                )
            if node.fork_to is not None:
                reachable_connections.update(node.fork_to)
    return tuple(ordered_nodes)


def _closer_backward_reach_connections(nodes: tuple[NodeSpec, ...], closer_node: NodeSpec) -> set[str]:
    """Connections that (transitively) reach the closer via non-DIVERT edges.

    Composer-side counterpart of core/dag/bound_regions.py's
    ``_backward_reach`` (spec §7 rule 4, F1 fix): used to widen the
    fork-branch forward-walk anchor the same way the runtime does — a
    gate's non-roster route target still counts as a legitimate branch
    start when that connection is itself backward-reachable from the
    closer (e.g. an intermediate non-fork gate re-entering the region
    before reaching the closer). Seeded from the closer's own declared
    branch connections and expanded backward through every node's
    non-DIVERT published connections (``on_error`` excluded, matching this
    module's own forward walk — deliberately NOT ``_node_published_connections``,
    which includes ``on_error``).
    """
    from elspeth.web.composer._producer_resolver import published_success_connection

    target_connections = set(_coalesce_branch_connections(closer_node.branches))
    seen_node_ids: set[str] = set()
    changed = True
    while changed:
        changed = False
        for node in nodes:
            if node.id in seen_node_ids or node.id == closer_node.id:
                continue
            published: set[str] = set()
            # DERIVED, not restated. Queue-inert: this walk only visits a node
            # whose published set already intersects the target set, and a
            # queue's sole input IS its own id — so a queue is reached only
            # when its id is already present, and re-adding it is a no-op.
            published_success = published_success_connection(node)
            if published_success is not None:
                published.add(published_success)
            if node.routes is not None:
                published.update(target for target in node.routes.values() if target not in (_DISCARD_ROUTE_TARGET, _FORK_ROUTE_TARGET))
            if node.fork_to is not None:
                published.update(node.fork_to)
            if published.isdisjoint(target_connections):
                continue
            seen_node_ids.add(node.id)
            changed = True
            inputs = _coalesce_branch_connections(node.branches) if node.node_type in _FAN_IN_NODE_TYPES else (node.input,)
            target_connections.update(inputs)
    return target_connections


def _fork_branch_reaches_sink_before_closer(
    fork_branches: Sequence[str],
    closer_id: str,
    nodes: tuple[NodeSpec, ...],
    sink_names: set[str],
) -> str | None:
    """Stage-1 mirror of the SINK-inside-region forward walk (spec §7 rule 4,
    sink limb only — the backward walk and no-path limb are `abstains`, see
    generation.py's catalogue note).

    Walks non-DIVERT edges (``on_error`` excluded — pinned decision 1)
    forward from a whole-roster-bound fork's own branch connections. Does
    not expand past ``closer_id``: a bound region's only legal exit is its
    closer, so anything reached from a branch OTHER than the closer itself
    is still "inside" the region for this check, mirroring
    ``_runtime_nodes_downstream_of_connection``'s edge model but stopping at
    the closer and dropping the ``on_error`` edge it otherwise follows.
    Traverses queue nodes like any other node (review F5, 2026-08-23 fix
    round): a queue's own id IS the connection its producers publish to and
    its consumers read from, so admitting it into the walk costs nothing —
    excluding it previously left the mirror unable to pick up a sink reached
    downstream of an in-region queue in every topology shape that isn't
    already covered by a direct producer/consumer match.

    ``fork_branches`` is the caller's WIDENED seed set (roster branches plus
    any of the gate's other route targets that are backward-reachable from
    the closer — review F1's anchor fix, mirrored here since the runtime and
    Stage-1 shared the same narrow-anchor blind spot).

    Requires the closer to ALSO be reached by the same walk, or returns
    None even when a sink was hit: a branch that never reaches the closer
    at all is the "no path to closer" limb (Stage-1 abstains — the roster's
    declared VALUES having no producer at all is
    ``coalesce_branch_unreachable``/``row_union_branch_unreachable``'s job,
    already a more specific, planner-actionable diagnostic). Firing here too would silently duplicate that
    single-code guarantee with a less specific message.
    """
    from elspeth.web.composer._producer_resolver import published_success_connection

    reachable_connections = set(fork_branches)
    visited_node_ids: set[str] = set()
    changed = True
    while changed:
        changed = False
        for node in nodes:
            if node.id in visited_node_ids:
                continue
            inputs = _coalesce_branch_connections(node.branches) if node.node_type in _FAN_IN_NODE_TYPES else (node.input,)
            if reachable_connections.isdisjoint(inputs):
                continue
            visited_node_ids.add(node.id)
            changed = True
            if node.id == closer_id:
                continue
            # DERIVED, not restated. Queue-inert for the same reason as the
            # backward walk above: entry is gated on the node's inputs already
            # intersecting the reachable set, and a queue's only input is its
            # own id.
            published_success = published_success_connection(node)
            if published_success is not None:
                reachable_connections.add(published_success)
            if node.routes is not None:
                reachable_connections.update(
                    target for target in node.routes.values() if target not in (_DISCARD_ROUTE_TARGET, _FORK_ROUTE_TARGET)
                )
            if node.fork_to is not None:
                reachable_connections.update(node.fork_to)
    if closer_id not in visited_node_ids:
        return None
    sink_hits = sorted(reachable_connections & sink_names)
    return sink_hits[0] if sink_hits else None


def _node_published_connections(node: NodeSpec) -> frozenset[str]:
    """Connections a node publishes rows to — the forward edges of the runtime graph walk.

    The success channel is DERIVED from ``published_success_connection``, the
    one place the publishing rule is stated. Restating it here by hand as
    "a coalesce with no ``on_success``" silently omitted the other implicit
    self-publishers, and for the only caller — the cycle detector — that is a
    FALSE ACCEPT: an aggregation that omits ``on_success`` publishes under
    its own id (``core/dag/builder.py`` registers ``agg_settings.name``), so
    ``agg.input="b"`` + ``t2.input="agg"`` + ``t2.on_success="b"`` is a real
    2-cycle that this function reported no edge for. The composer validated
    it green, with zero errors, and ``ExecutionGraph.validate()`` then killed
    it at build with "Pipeline contains a cycle".

    ``on_error`` and gate ``routes`` skip the ``discard``/``fork`` keywords;
    ``fork_to`` branch names are connections. Sinks are terminal and never
    consume, so a sink-named target contributes no node edge.

    Carries NO queue carve-out, and that is a DEPENDENCY rather than an
    oversight: a queue publishes under its own id and its ``input`` IS that
    id, so a queue reaching here would produce a self-edge. It cannot,
    because ``_node_topology_cycle`` — the only caller — skips queues in both
    its consumer map and its successor map, so this is never called for one.
    If that skip is ever removed, this function needs the carve-out in the
    same commit.
    """
    from elspeth.web.composer._producer_resolver import published_success_connection

    published: set[str] = set()
    published_success = published_success_connection(node)
    if published_success is not None:
        published.add(published_success)
    if node.on_error is not None and node.on_error != _DISCARD_ROUTE_TARGET:
        published.add(node.on_error)
    if node.routes is not None:
        published.update(target for target in node.routes.values() if target not in (_DISCARD_ROUTE_TARGET, _FORK_ROUTE_TARGET))
    if node.fork_to is not None:
        published.update(node.fork_to)
    return frozenset(published)


def _node_topology_cycle(nodes: tuple[NodeSpec, ...]) -> tuple[str, ...] | None:
    """Return one processing-node cycle as an ordered id path, or ``None`` when acyclic.

    Mirrors ``ExecutionGraph.validate()``'s cycle rejection
    (``core/dag/graph.py``, ``nx.find_cycle``) on the composer's connection
    model. Stage 1 had NO cycle detection (elspeth-2ed41f0a4a): the per-node
    "input has a producer" check is satisfied on every node of a cycle, so
    ``t1.input=b, t1.on_success=c; t2.input=c, t2.on_success=b`` validated
    green with no warning and died at the DAG build.

    Edges are node -> node through connections: ``a -> b`` when ``a``
    publishes a connection ``b`` consumes (``input`` for ordinary nodes,
    ``branches`` values for coalesce/row_union). A structural queue is
    transparent, exactly as in the downstream walker — its producers reach its
    consumers directly. Iterative three-colour DFS; the returned path starts
    and ends on the same node so the message reads like the runtime's
    ``a -> b -> a``.
    """
    consumers_by_connection: dict[str, list[str]] = {}
    for node in nodes:
        # LOAD-BEARING, not an optimisation. This skip and its twin in the
        # successor loop below are what let ``_node_published_connections``
        # ask ``published_success_connection`` without a queue carve-out.
        #
        # A queue's ``input`` IS its own id (``queue_node_contract_error``
        # enforces it) and a queue publishes under that same id. If a queue
        # entered EITHER map, the id it publishes would resolve straight back
        # to itself through ``consumers_by_connection`` — a self-edge, and a
        # spurious cycle reported on every pipeline containing a queue.
        #
        # Remove either skip and you must give ``_node_published_connections``
        # a queue carve-out in the same commit.
        if node.node_type == "queue":
            continue
        inputs = _coalesce_branch_connections(node.branches) if node.node_type in _FAN_IN_NODE_TYPES else (node.input,)
        for connection in inputs:
            if connection is not None:
                consumers_by_connection.setdefault(connection, []).append(node.id)
    successors: dict[str, list[str]] = {}
    for node in nodes:
        # The twin of the skip above — see it for why both are load-bearing.
        if node.node_type == "queue":
            continue
        targets: list[str] = []
        for connection in sorted(_node_published_connections(node)):
            if connection in consumers_by_connection:
                targets.extend(consumers_by_connection[connection])
        successors[node.id] = targets

    white, grey, black = 0, 1, 2
    colour: dict[str, int] = dict.fromkeys(successors, white)
    for root in successors:
        if colour[root] != white:
            continue
        path: list[str] = [root]
        cursors: list[int] = [0]
        colour[root] = grey
        while path:
            current = path[-1]
            index = cursors[-1]
            children = successors[current]
            if index < len(children):
                cursors[-1] = index + 1
                child = children[index]
                if colour[child] == grey:
                    start = path.index(child)
                    return (*path[start:], child)
                if colour[child] == white:
                    colour[child] = grey
                    path.append(child)
                    cursors.append(0)
                continue
            colour[current] = black
            path.pop()
            cursors.pop()
    return None


class SinkLureDict(TypedDict):
    """The sink-publishing hop that lures one unreachable coalesce branch."""

    node_id: str
    publishes_to_sink: str


class UnreachableBranchDict(TypedDict):
    """One coalesce branch whose consumed connection nothing produces.

    Carries its own ``sink_lure`` rather than exposing a parallel list keyed
    by connection name: the repair needs "this branch is broken AND this is
    the node that broke it" as one fact, not two the reader must join on a
    string.

    ``branch`` matches the identity key of the sibling per-member record
    ``RowUnionBranchSchemaDetailDict`` — one envelope should not name one
    concept three ways.
    """

    branch: str
    consumed_connection: str
    sink_lure: NotRequired[SinkLureDict]


class CoalesceReachabilityFactDict(TypedDict):
    """Redaction-safe repair facts for one coalesce's unreachable branches."""

    unreachable_branches: list[UnreachableBranchDict]
    produced_connections: list[str]


def coalesce_reachability_facts(state: CompositionState) -> dict[str, CoalesceReachabilityFactDict]:
    """Redaction-safe wiring facts for coalesce branch-reachability rejections.

    Maps each coalesce node id whose ``branches`` values name connections no
    runtime routing field produces to the facts a repair needs:
    ``unreachable_branches`` (one record per broken branch, naming the branch
    and the connection it consumes exactly as authored — for list-form
    branches the two are the same string, which the record states plainly
    rather than encoding as a self-mapping) and ``produced_connections`` (the
    membership set ``validate()``'s ``coalesce_branch_unreachable`` check
    tests, minus sink names and the coalesce's own published id — both pass
    the walk but are never a correct branch value, so the facts must not
    steer a repair toward them).

    Branch transforms publishing straight to a sink are invisible from the
    bare ``coalesce_branch_unreachable`` code, and repair feedback strips raw
    messages. Everything here is a node id or connection name the
    session owner / planner authored — the same redaction judgment as
    ``SchemaContractDetail`` — so forwarding it through the message-stripped
    repair feedback does not re-open the redaction boundary.

    A MAPPED branch whose branch-side transform CHAIN terminates in a
    sink-publishing hop carries ``sink_lure``: that transform's id and the
    sink it publishes to. The repair needs the exact miswired node named. The lure rides
    on the branch record it explains, so nothing has to be joined back by
    connection name; the connection the coalesce expects is that record's
    own ``consumed_connection``.

    An IDENTITY branch (list form, or a mapping entry whose value equals
    its key) never carries a lure: the walk starts from the branch name,
    which for such a branch is the consumed connection itself, so it finds
    a competing consumer rather than a producer. See the guard at the
    append site.

    Every field here is taught to the planner per-key in
    ``tools/generation.py``'s ``coalesce_branch_unreachable`` guidance. A
    fact the model is never told how to read cannot repair anything, so a
    new field is a change to BOTH surfaces.
    """
    targets = _runtime_connection_targets(state.sources, state.nodes)
    sink_names = {output.name for output in state.outputs}
    transform_by_input: dict[str, NodeSpec] = {}
    for node in state.nodes:
        if node.node_type == "transform" and node.input not in transform_by_input:
            transform_by_input[node.input] = node

    def _sink_lure(branch_key: str) -> SinkLureDict | None:
        """Follow the transform chain consuming ``branch_key`` to a sink hop."""
        connection = branch_key
        for _ in range(len(state.nodes)):
            if connection not in transform_by_input:
                return None
            consumer = transform_by_input[connection]
            if consumer.on_success is None:
                return None
            if consumer.on_success in sink_names:
                return {"node_id": consumer.id, "publishes_to_sink": consumer.on_success}
            connection = consumer.on_success
        return None

    facts: dict[str, CoalesceReachabilityFactDict] = {}
    for node in state.nodes:
        if node.node_type != "coalesce" or node.branches is None:
            continue
        unreachable: list[UnreachableBranchDict] = []
        for branch_name, branch_connection in zip(
            _coalesce_branch_names(node.branches),
            _coalesce_branch_connections(node.branches),
            strict=True,
        ):
            if branch_connection in targets:
                continue
            record: UnreachableBranchDict = {"branch": branch_name, "consumed_connection": branch_connection}
            # Only a MAPPED branch can carry a lure. _sink_lure walks from the
            # branch NAME, which for a mapped branch is the fork alias — so the
            # transform consuming it is that branch's producer, and re-pointing
            # its on_success at the consumed connection is the correct repair.
            # For an identity branch (list form, or a mapping entry whose value
            # equals its key) the name IS the consumed connection, so that walk
            # finds a competing CONSUMER of the connection the coalesce awaits.
            # Naming it would tell the planner to set that node's on_success to
            # its own input — a self-loop, rejected as pipeline_cycle, spending
            # a repair turn in the one payload that exists to stop repair
            # budgets burning on coalesce_branch_unreachable.
            if branch_name != branch_connection:
                lure = _sink_lure(branch_name)
                if lure is not None:
                    record["sink_lure"] = lure
            unreachable.append(record)
        if not unreachable:
            continue
        facts[node.id] = {
            "unreachable_branches": unreachable,
            # _FORK_ROUTE_TARGET is the reserved route keyword ("go to
            # fork_to"), not a connection — it rides the membership set but
            # must not be advertised as a wirable name.
            "produced_connections": sorted(targets - sink_names - {node.id, _FORK_ROUTE_TARGET}),
        }
    return facts


class RouteDestinationFactDict(TypedDict):
    """Redaction-safe repair facts for one unresolved route destination."""

    dangling_on_success: NotRequired[str]
    dangling_on_error: NotRequired[str]
    declared_sinks: list[str]
    consumable_connections: NotRequired[list[str]]


def route_destination_facts(state: CompositionState) -> dict[str, RouteDestinationFactDict]:
    """Redaction-safe wiring facts for dangling routing-destination rejections.

    Maps each component whose ``on_success`` / ``on_error`` names a destination
    that ``_validate_runtime_route_destinations`` cannot resolve — keyed exactly
    as those validation entries name their component (``source`` /
    ``source:<name>`` / ``node:<id>``) — to the facts a repair needs:
    the dangling value itself, ``declared_sinks`` (the candidate's
    ``outputs[].sink_name`` set), and for on_success failures
    ``consumable_connections`` (connections read by nodes). For a node,
    ``consumable_connections`` excludes its own inputs. ``on_error`` may only
    target a sink or — from inside a bound region — that region's closer
    (spec §7 rule 9; a closer-shaped ``on_error`` is accepted, never dangling,
    so it never reaches this dict). Coalesce ``on_success`` may only target sinks.
    Neither carries ``consumable_connections``.

    AWS acceptance runs 2026-07-30 (ticket elspeth-5904b1683a): the canonical
    CSV-to-JSON prompt intermittently exhausted its repair budget on
    ``source_on_success_dangling`` because the bare code names neither the
    value that dangled nor the sink it should have matched, and the static
    guidance pointed at ``get_pipeline_state`` — which reads the BASELINE
    session state (empty on a fresh compose), not the rejected candidate.
    Everything here is a sink name, node id, or connection name the planner
    itself authored in the rejected candidate — the same redaction judgment as
    :func:`coalesce_reachability_facts` — so forwarding it through the
    message-stripped repair feedback does not re-open the redaction boundary.
    """
    output_names = {output.name for output in state.outputs}
    consumer_connections = _runtime_consumer_connections(state.nodes)
    declared_sinks = sorted(output_names)
    consumable = sorted(consumer_connections)
    # Same rule-9 relax as _validate_runtime_route_destinations, kept in
    # sync: a closer-shaped on_error is no longer dangling, so it must not
    # generate a "dangling_on_error" repair fact either.
    closer_names = {node.id for node in state.nodes if node.node_type in ("coalesce", "row_union", "collector")}
    facts: dict[str, RouteDestinationFactDict] = {}

    def _merge(component: str, entry: RouteDestinationFactDict) -> None:
        if component in facts:
            facts[component].update(entry)
        else:
            facts[component] = entry

    for source_name, source in state.sources.items():
        target = source.on_success
        if target not in output_names and target not in consumer_connections:
            component = "source" if source_name == "source" else f"source:{source_name}"
            _merge(
                component,
                {
                    "dangling_on_success": target,
                    "declared_sinks": declared_sinks,
                    "consumable_connections": consumable,
                },
            )

    for node in state.nodes:
        component = f"node:{node.id}"
        if node.node_type in ("transform", "aggregation", "row_union", "gate"):
            if node.on_success is not None and node.on_success not in output_names and node.on_success not in consumer_connections:
                _merge(
                    component,
                    {
                        "dangling_on_success": node.on_success,
                        "declared_sinks": declared_sinks,
                        "consumable_connections": sorted(consumer_connections.difference(_runtime_node_input_connections(node))),
                    },
                )
            node_on_error = node.on_error
            # An aggregation on_error has no rule-9 closer relax (rule 6 bans
            # aggregations inside every bound region), so a closer-shaped
            # value is still dangling there — matching the
            # aggregation_on_error_unknown_sink rule, which checks sinks only.
            on_error_closer_relaxed = node.node_type != "aggregation" and node_on_error in closer_names
            if (
                node.node_type in ("transform", "aggregation", "gate")
                and node_on_error is not None
                and node_on_error != "discard"
                and node_on_error not in output_names
                and not on_error_closer_relaxed
            ):
                _merge(
                    component,
                    {
                        "dangling_on_error": node_on_error,
                        "declared_sinks": declared_sinks,
                    },
                )
        elif (
            node.node_type == "coalesce"
            and node.on_success is not None
            and node.on_success not in output_names
            and node.on_success not in consumer_connections
        ):
            # coalesce_on_success_unknown_sink: the destination must be a sink.
            _merge(
                component,
                {
                    "dangling_on_success": node.on_success,
                    "declared_sinks": declared_sinks,
                },
            )
    return facts


def _validate_runtime_route_destinations(
    sources: Mapping[str, SourceSpec],
    nodes: tuple[NodeSpec, ...],
    outputs: tuple[OutputSpec, ...],
) -> tuple[ValidationEntry, ...]:
    """Mirror runtime DAG routing destination checks for terminal fields."""
    errors: list[ValidationEntry] = []
    output_names = {output.name for output in outputs}
    consumer_connections = _runtime_consumer_connections(nodes)
    # Spec §7 rule 9 (Task 11): on_error may target the ENCLOSING bound
    # region's closer (coalesce/row_union), not only a sink. Stage 1 does
    # not compute bound regions at all (established abstention, Task 7's
    # own parity note), so this RELAXES rather than mirrors the runtime's
    # region-membership check: any real coalesce/row_union node name is
    # accepted unconditionally, whether or not this node's chain actually
    # lies inside that closer's region. Accepting is the safe drift
    # direction — Stage 2 preview_pipeline runs the real builder and
    # rejects a genuinely out-of-region target with the runtime message;
    # rejecting a legal in-region target here instead would be
    # composer-red/runtime-green, the drift that strands the authoring
    # loop. Collector closers joined the set with the collector node kind
    # (Task 12) — the builder's rule-9 closer_name_to_node accepts all
    # three closer kinds (coalesce/row_union/collector).
    closer_names = {node.id for node in nodes if node.node_type in ("coalesce", "row_union", "collector")}
    _err = ValidationEntry

    for source_name, source in sources.items():
        target = source.on_success
        if target not in output_names and target not in consumer_connections:
            component = "source" if source_name == "source" else f"source:{source_name}"
            message = (
                f"Source on_success '{target}' is neither a sink nor a known connection."
                if source_name == "source"
                else f"Source '{source_name}' on_success '{target}' is neither a sink nor a known connection."
            )
            errors.append(
                _err(
                    component,
                    message,
                    "high",
                    "source_on_success_dangling",
                )
            )

    # Mirror the engine's fork-branch destination rule: every gate fork_to
    # name must be a key in a correlated barrier's branches mapping (arrival
    # is tracked by FORK BRANCH NAME, not by the connection that reaches the
    # barrier) or match a sink name exactly.
    barrier_branch_names = {
        str(branch_name)
        for candidate in nodes
        if candidate.node_type in ("coalesce", "row_union") and candidate.branches is not None
        for branch_name in (candidate.branches.keys() if isinstance(candidate.branches, Mapping) else candidate.branches)
    }
    # Fourth path (spec §7 E2): a branch consumed by an ordinary downstream
    # transform/gate `input` is legal pure fan-out — no barrier claims it.
    # A SET, not a count: ambiguity (two nodes sharing the same `input`) is
    # already reported once, clearly, by the duplicate_connection_consumer
    # check below — this predicate only needs "at least one" to admit the
    # branch as having a destination.
    unbound_consumer_fed_inputs = {node.input for node in nodes if node.node_type in ("transform", "gate")}
    for node in nodes:
        if node.node_type == "gate" and node.fork_to:
            for branch in node.fork_to:
                if branch not in barrier_branch_names and branch not in output_names and branch not in unbound_consumer_fed_inputs:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Gate '{node.id}' fork branch '{branch}' has no destination: it must be a key "
                            "in some coalesce/row_union 'branches' mapping, match a sink name exactly, or be "
                            "consumed by exactly one downstream transform/gate 'input'. "
                            f"Barrier branch keys: {sorted(barrier_branch_names)}; sinks: {sorted(output_names)}. "
                            "Key barrier branches by FORK BRANCH NAME, with each value naming the connection "
                            "that arrives at the barrier after any per-branch transforms.",
                            "high",
                            "fork_branch_no_destination",
                        )
                    )

    for node in nodes:
        if node.node_type == "gate":
            if (
                node.on_error is not None
                and node.on_error != "discard"
                and node.on_error not in output_names
                and node.on_error not in closer_names
            ):
                errors.append(
                    _err(
                        f"node:{node.id}",
                        f"Gate '{node.id}' on_error '{node.on_error}' references unknown sink.",
                        "high",
                        "gate_on_error_unknown_sink",
                    )
                )
            # Mirror the DAG builder's route resolution: every non-reserved
            # route destination must resolve to a sink or a consumed
            # connection, or the routed rows dead-end at graph compilation.
            for route_label, route_target in (node.routes or {}).items():
                if route_target in (_DISCARD_ROUTE_TARGET, _FORK_ROUTE_TARGET):
                    continue
                if route_target not in output_names and route_target not in consumer_connections:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Gate '{node.id}' route '{route_label}' destination '{route_target}' is neither "
                            "a sink nor a known connection.",
                            "high",
                            "gate_route_target_unknown",
                        )
                    )
            continue

        if node.node_type == "transform":
            if node.on_success is not None and node.on_success not in output_names and node.on_success not in consumer_connections:
                errors.append(
                    _err(
                        f"node:{node.id}",
                        f"Transform '{node.id}' on_success '{node.on_success}' is neither a sink nor a known connection.",
                        "high",
                        "transform_on_success_dangling",
                    )
                )
            if (
                node.on_error is not None
                and node.on_error != "discard"
                and node.on_error not in output_names
                and node.on_error not in closer_names
            ):
                errors.append(
                    _err(
                        f"node:{node.id}",
                        f"Transform '{node.id}' on_error '{node.on_error}' references unknown sink.",
                        "high",
                        "transform_on_error_unknown_sink",
                    )
                )
            continue

        if node.node_type == "aggregation":
            if node.on_success is not None and node.on_success not in output_names and node.on_success not in consumer_connections:
                errors.append(
                    _err(
                        f"node:{node.id}",
                        f"Aggregation '{node.id}' on_success '{node.on_success}' is neither a sink nor a known connection.",
                        "high",
                        "aggregation_on_success_dangling",
                    )
                )
            # AggregationSettings.on_error is a sink name or 'discard': every
            # input row of a failed batch goes there. The DAG builder refuses a
            # ghost sink while wiring the __error_<name>__ edge
            # (elspeth-d2e3f29d10); rejecting it here keeps the planner from
            # authoring a pipeline the runtime will not build. No closer relax:
            # aggregations never sit inside a bound region (rule 6).
            if node.on_error is not None and node.on_error != _DISCARD_ROUTE_TARGET and node.on_error not in output_names:
                errors.append(
                    _err(
                        f"node:{node.id}",
                        f"Aggregation '{node.id}' on_error '{node.on_error}' references unknown sink.",
                        "high",
                        "aggregation_on_error_unknown_sink",
                    )
                )
            continue

        if node.node_type == "coalesce":
            if node.on_success is None:
                continue
            if node.on_success in consumer_connections:
                errors.append(
                    _err(
                        f"node:{node.id}",
                        f"Coalesce '{node.id}' has on_success='{node.on_success}'. "
                        "Coalesce on_success must point to a sink when configured.",
                        "high",
                        "coalesce_on_success_must_be_sink",
                    )
                )
            elif node.on_success not in output_names:
                errors.append(
                    _err(
                        f"node:{node.id}",
                        f"Coalesce '{node.id}' on_success references unknown sink '{node.on_success}'.",
                        "high",
                        "coalesce_on_success_unknown_sink",
                    )
                )
            continue

        if node.node_type == "row_union":
            if node.on_success in output_names:
                errors.append(
                    _err(
                        f"node:{node.id}",
                        f"row_union '{node.id}' on_success '{node.on_success}' names a sink. "
                        "A released group must continue on a processing connection.",
                        "high",
                        "row_union_on_success_must_be_connection",
                    )
                )
            elif node.on_success is not None and node.on_success not in consumer_connections:
                errors.append(
                    _err(
                        f"node:{node.id}",
                        f"row_union '{node.id}' on_success '{node.on_success}' is not a known processing connection.",
                        "high",
                        "row_union_on_success_dangling",
                    )
                )
            continue

        # Mirror the builder's collector on_success resolution ("Collector
        # '{name}' on_success '{target}' is neither a sink nor a known
        # connection"): a sink or a consumed connection, like a transform.
        if (
            node.node_type == "collector"
            and node.on_success is not None
            and node.on_success not in output_names
            and node.on_success not in consumer_connections
        ):
            errors.append(
                _err(
                    f"node:{node.id}",
                    f"Collector '{node.id}' on_success '{node.on_success}' is neither a sink nor a known connection.",
                    "high",
                    "collector_on_success_dangling",
                )
            )

    return tuple(errors)


def _validate_gate_expression(condition: str) -> str | None:
    """Validate a gate condition expression at composition time.

    Returns an error message if the expression is syntactically invalid or
    contains forbidden constructs, or None if valid.

    Uses a deferred import to keep the expression-parser dependency local to
    the validation path. The import is L3→L1, which is layer-legal.
    """
    from elspeth.core.expression_parser import (
        ExpressionParser,
        ExpressionSecurityError,
        ExpressionSyntaxError,
    )

    try:
        ExpressionParser(condition)
    except ExpressionSyntaxError as e:
        return f"Invalid gate condition syntax: {e}"
    except ExpressionSecurityError as e:
        return f"Forbidden construct in gate condition: {e}"
    return None


def gate_condition_is_constant(condition: str) -> bool:
    """Return whether a gate condition is a bare literal that reads no row data.

    Diagnosis only — a constant condition is legal and is the documented
    fan-out idiom. Syntactically invalid or forbidden conditions answer False;
    ``_validate_gate_expression`` is the check that rejects those.
    """
    from elspeth.core.expression_parser import (
        ExpressionParser,
        ExpressionSecurityError,
        ExpressionSyntaxError,
    )

    try:
        return ExpressionParser(condition).is_constant_expression()
    except (ExpressionSyntaxError, ExpressionSecurityError):
        return False


def gate_route_destinations(node: NodeSpec, route_target: str) -> frozenset[str]:
    """Resolve one gate route target to the destinations it delivers rows to.

    Mirrors the engine's gate route vocabulary (``core/config.py:768-770``,
    whose composition-time counterpart is the fork-branch destination rule in
    :func:`_validate_runtime_route_destinations`): ``discard`` delivers
    nowhere, ``fork`` delivers to every ``fork_to`` branch, and any other value
    is one named destination. Callers must not re-derive this — the reserved
    keywords are not connection names.
    """
    if route_target == _DISCARD_ROUTE_TARGET:
        return frozenset()
    if route_target == _FORK_ROUTE_TARGET:
        return frozenset(node.fork_to or ())
    return frozenset({route_target})


# --- Edge/route reconciliation contract (elspeth-67b44040ee) -----------------
#
# Visual edges and scalar routing fields describe ONE runtime routing model.
# The scalar fields are the runtime authority (generate_yaml() and DAG build
# read only them); sink-targeting edges are their operator-facing mirror and
# must agree, while node-targeting on_success edges remain advisory editor
# state. The helpers below are the single source of truth for which
# (component kind, edge type, target kind) combinations can lower at all —
# shared by the mutation tools (admission) and validate() (every entry path).

ComponentKind = Literal["source", "output", "transform", "gate", "aggregation", "coalesce", "row_union", "queue", "collector"]


def composer_component_kind(
    component_id: str,
    sources: Mapping[str, SourceSpec],
    nodes: tuple[NodeSpec, ...],
    outputs: tuple[OutputSpec, ...],
) -> ComponentKind | None:
    """Classify an edge endpoint. None when the id resolves to nothing yet."""
    if component_id in sources or component_id == "source":
        return "source"
    for node in nodes:
        if node.id == component_id:
            return node.node_type
    for output in outputs:
        if output.name == component_id:
            return "output"
    return None


def edge_lowering_error(edge: EdgeSpec, *, from_kind: ComponentKind | None, to_kind: ComponentKind | None) -> str | None:
    """Return why this edge cannot lower to a runtime route, or None.

    Unknown endpoints (kind None) are tolerated for the axes they blind:
    incremental authoring may reference a component before it exists, and the
    edge_unknown_node check owns unresolved ids at Stage 1. Every verdict here
    is therefore based only on facts already present in the state.
    """
    if from_kind is None or from_kind == "output":
        return None
    edge_type = edge.edge_type
    if from_kind == "source":
        if edge_type != "on_success":
            return f"Source edges must use 'on_success'; '{edge_type}' has no source runtime route."
        return None
    if from_kind == "gate":
        if edge_type == "on_success":
            # A labeled route to a connection has no dedicated EdgeType, so an
            # on_success edge into a processing node is the advisory picture
            # for it. A sink target is different: it would demand an
            # on_success scalar a gate does not have.
            if to_kind == "output":
                return f"Gate '{edge.from_node}' sink edges must use route_true, route_false, or fork."
            return None
        if edge_type == "on_error":
            return (
                f"Gate '{edge.from_node}' evaluation-error routing is node-level: use upsert_node with on_error="
                f"'{edge.to_node}' (or 'discard'). upsert_edge(edge_type='on_error') is unsupported for gates."
            )
        return None
    if edge_type in ("route_true", "route_false", "fork"):
        return f"Only gates can use '{edge_type}' edges; '{edge.from_node}' is a {from_kind}."
    if from_kind in ("transform", "aggregation"):
        if edge_type == "on_error" and to_kind is not None and to_kind != "output":
            return f"{from_kind.capitalize()} '{edge.from_node}' on_error edges must target a sink; '{edge.to_node}' is a {to_kind}."
        return None
    if from_kind == "collector":
        if edge_type == "on_error":
            return (
                f"Collector '{edge.from_node}' has no on_error route: collector failures are whole-group "
                "verdicts settled through scope policy and nesting."
            )
        return None
    if from_kind == "coalesce":
        if edge_type == "on_error":
            # elspeth-032ec69c41: this rejection is the only place the model
            # learns the limit, so it also names the supported alternatives.
            # The policy names are ``CoalesceSettings.policy`` (core/config.py).
            return (
                f"Coalesce '{edge.from_node}' has no on_error route: coalesce outcomes are governed by its arrival policy. "
                "To capture a failed branch row, set the on_error of each branch transform to a sink instead; "
                "a branch row diverted that way never reaches the coalesce, and under the default policy 'require_all' "
                "the whole merge group then fails — the branches that did arrive are recorded as failed too — so this "
                "pattern normally needs policy 'best_effort' as well (merge whatever arrived once every branch is "
                "accounted for). 'quorum' merges once the configured number of branches arrive; 'first' merges on the "
                "first arrival alone. When operator policy requires a branch check, use 'require_all' or put that check "
                "before the split. These are different semantics: ask the user which they want."
            )
        return None
    if from_kind == "row_union":
        if edge_type == "on_error":
            return f"row_union '{edge.from_node}' has no on_error route."
        if to_kind == "output":
            return (
                f"row_union '{edge.from_node}' on_success '{edge.to_node}' names a sink. "
                "A released group must continue on a processing connection."
            )
        return None
    # from_kind == "queue"
    if edge_type == "on_error":
        return f"Queue '{edge.from_node}' has no on_error route: queues are structural pass-through points."
    if to_kind == "output":
        return (
            f"Queue '{edge.from_node}' cannot route to sink '{edge.to_node}': queues release rows on the "
            "connection named by their id, and only processing nodes may consume it."
        )
    return None


def sink_edge_route_mismatch(
    edge: EdgeSpec,
    *,
    sources: Mapping[str, SourceSpec],
    nodes: tuple[NodeSpec, ...],
) -> str | None:
    """Return why a sink-targeting edge disagrees with its scalar mirror.

    Callers must only pass edges whose to_node is a declared output and whose
    shape already passed edge_lowering_error — this checks agreement, not
    legality. Returns None when the scalar carries the route the edge draws.
    """
    if edge.from_node in sources:
        source = sources[edge.from_node]
        if source.on_success != edge.to_node:
            return f"Edge '{edge.id}' draws source on_success to sink '{edge.to_node}' but the source routes to '{source.on_success}'."
        return None
    node = next((candidate for candidate in nodes if candidate.id == edge.from_node), None)
    if node is None:
        return None
    if edge.edge_type == "on_success":
        if node.on_success != edge.to_node:
            return f"Edge '{edge.id}' draws '{node.id}' on_success to sink '{edge.to_node}' but the node routes to '{node.on_success}'."
        return None
    if edge.edge_type == "on_error":
        if node.on_error != edge.to_node:
            return f"Edge '{edge.id}' draws '{node.id}' on_error to sink '{edge.to_node}' but the node routes to '{node.on_error}'."
        return None
    if edge.edge_type in ("route_true", "route_false"):
        route_key = "true" if edge.edge_type == "route_true" else "false"
        routes = node.routes or {}
        actual = routes[route_key] if route_key in routes else None
        if actual != edge.to_node:
            return (
                f"Edge '{edge.id}' draws gate '{node.id}' route '{route_key}' to sink '{edge.to_node}' "
                f"but the gate routes it to '{actual}'."
            )
        return None
    # fork
    if edge.to_node not in (node.fork_to or ()):
        return f"Edge '{edge.id}' draws gate '{node.id}' fork branch to sink '{edge.to_node}' but fork_to does not include it."
    return None


def _validate_edge_route_contract(
    sources: Mapping[str, SourceSpec],
    nodes: tuple[NodeSpec, ...],
    outputs: tuple[OutputSpec, ...],
    edges: tuple[EdgeSpec, ...],
) -> tuple[ValidationEntry, ...]:
    """Stage-1 edge/route contract: lowerability, slot uniqueness, mirror truth.

    Runs on the raw edge tuple so bulk entry paths (set_pipeline, session
    deserialization) meet the same contract as the incremental mutation tools.
    Edges with unresolved endpoints are skipped per axis — edge_unknown_node
    owns those.
    """
    errors: list[ValidationEntry] = []
    _err = ValidationEntry
    output_names = {output.name for output in outputs}

    sink_slot_claims: dict[tuple[str, str], list[str]] = {}
    fork_claims: dict[tuple[str, str], list[str]] = {}
    for edge in edges:
        from_kind = composer_component_kind(edge.from_node, sources, nodes, outputs)
        to_kind = composer_component_kind(edge.to_node, sources, nodes, outputs)
        lowering_error = edge_lowering_error(edge, from_kind=from_kind, to_kind=to_kind)
        if lowering_error is not None:
            errors.append(_err(f"edge:{edge.id}", lowering_error, "high", "edge_not_lowerable"))
            continue
        if edge.to_node not in output_names:
            continue
        if edge.edge_type == "fork":
            fork_claims.setdefault((edge.from_node, edge.to_node), []).append(edge.id)
        else:
            sink_slot_claims.setdefault((edge.from_node, edge.edge_type), []).append(edge.id)
        if from_kind is None:
            continue
        mismatch = sink_edge_route_mismatch(edge, sources=sources, nodes=nodes)
        if mismatch is not None:
            errors.append(_err(f"edge:{edge.id}", mismatch, "high", "edge_route_mismatch"))

    for (from_node, edge_type), edge_ids in sink_slot_claims.items():
        if len(edge_ids) > 1:
            errors.append(
                _err(
                    f"edge:{edge_ids[1]}",
                    f"Edges {sorted(edge_ids)} all claim the single '{edge_type}' sink route of '{from_node}'. "
                    "One routing slot has one edge: remove or retarget the duplicates.",
                    "high",
                    "edge_route_conflict",
                )
            )
    for (from_node, to_node), edge_ids in fork_claims.items():
        if len(edge_ids) > 1:
            errors.append(
                _err(
                    f"edge:{edge_ids[1]}",
                    f"Edges {sorted(edge_ids)} duplicate the fork branch from '{from_node}' to sink '{to_node}'.",
                    "high",
                    "edge_route_conflict",
                )
            )
    return tuple(errors)


def _validate_gate_route_parity(condition: str, routes: Mapping[str, str] | None) -> str | None:
    """Validate gate route labels match the condition's static return type.

    Composition-time mirror of the runtime contract
    ``GateSettings.validate_boolean_routes`` (core/config.py): a boolean-typed
    condition (comparison, and/or/not, literal ``True``/``False``) must use route
    labels exactly ``{"true", "false"}``, and a provably-numeric condition can
    never produce a route label. Without this, ``CompositionState.validate()``
    would green-light a pipeline that runtime ``GateSettings`` construction later
    rejects.

    This is a deliberate second copy of the runtime predicate built on the same
    shared ``ExpressionParser`` substrate that ``_validate_gate_expression``
    already uses (durable unification is deferred to follow-up
    elspeth-2f93076878, which moves the route-label predicates out of
    ``ExpressionParser``). It must mirror ``validate_boolean_routes`` faithfully:
    same predicates, same ``boolean … elif non_routable`` precedence.

    Returns an error message when the route labels are inconsistent with the
    condition, or None when consistent (notably for string-returning conditions,
    which are routable by any label). The caller must only invoke this after the
    syntax/security check passed, so ``ExpressionParser(condition)`` does not
    re-raise here.
    """
    from elspeth.core.expression_parser import ExpressionParser

    parser = ExpressionParser(condition)
    if parser.is_boolean_expression():
        route_labels = set(routes or {})
        expected_labels = {"true", "false"}
        if route_labels != expected_labels:
            missing = expected_labels - route_labels
            extra = route_labels - expected_labels
            msg_parts = [f"Gate has a boolean condition ({condition!r}) but route labels don't match."]
            if extra:
                msg_parts.append(f"Found labels {sorted(extra)!r} but boolean expressions evaluate to True/False, not these values.")
            if missing:
                msg_parts.append(f"Missing required labels: {sorted(missing)!r}.")
            msg_parts.append('Use routes: {"true": <destination>, "false": <destination>}')
            return " ".join(msg_parts)
    elif parser.is_provably_non_routable():
        return (
            f"Gate condition ({condition!r}) statically returns a numeric value, "
            f"which can never be a route label. Gate conditions must evaluate to a boolean "
            f'(routes "true"/"false"; compare the number with a value to get one) or to a string route label.'
        )
    return None


# RFC 2606 / RFC 6761 reserved/special-use domain labels. Emails at these
# domains are not deliverable to anyone; values at these domains in
# `web_scrape.http.abuse_contact` are fabrications that ship as HTTP headers
# to scraped third parties — a Tier-1 audit-integrity defect — regardless of
# any prose rationale ("placeholder", "internal default") the composer LLM
# attached to them. Mechanical backstop for the skill-prompt rule in
# pipeline_composer.md (web_scrape.http section).
_RFC_RESERVED_DOMAIN_LABELS: tuple[str, ...] = (
    "example.com",
    "example.org",
    "example.net",
    "example",
    "test",
    "invalid",
    "localhost",
)


@observation_boundary(
    tier=3,
    source="NodeSpec carrying web-authored web_scrape options (untrusted abuse_contact value)",
    source_param="node",
    suppresses=("R1", "R5"),
    invariant=(
        "returns a high-severity ValidationEntry only for a well-formed abuse_contact at an "
        "RFC-reserved domain; absent, mistyped, or malformed values yield None (sibling "
        "plugin-schema rules report those) and never raise"
    ),
)
def _validate_web_scrape_abuse_contact_not_reserved(node: NodeSpec) -> ValidationEntry | None:
    """Reject web_scrape.http.abuse_contact values at RFC-reserved domains.

    abuse_contact is wire-visible: it ships as an HTTP header on every
    outbound scrape request, and the receiving operator uses it to contact us.
    A reserved-domain address (`example.com`, `*.test`, etc.) is not
    deliverable and constitutes a fabricated identity on the wire.

    Returns None when the field is absent, has an unexpected type, lacks an
    `@`, or uses a real domain. Returns a high-severity ValidationEntry when
    the domain matches one of the RFC 2606/6761 reserved labels.
    """
    if node.plugin != "web_scrape":
        return None
    # node.options is statically Mapping[str, Any]; the value at "http" is
    # unstructured (Any) and may be absent or non-Mapping, so the inner
    # isinstance guard below remains.
    http = node.options.get("http")
    if not isinstance(http, Mapping):
        return None  # Plugin schema rule reports missing/malformed http block.
    abuse_contact = http.get("abuse_contact")
    if not isinstance(abuse_contact, str):
        return None
    if "@" not in abuse_contact:
        return None  # Malformed email — let the plugin schema rule report it.
    domain = abuse_contact.rsplit("@", 1)[1].strip().lower()
    for reserved in _RFC_RESERVED_DOMAIN_LABELS:
        if domain == reserved or domain.endswith("." + reserved):
            return ValidationEntry(
                component=f"node:{node.id}",
                message=(
                    f"web_scrape.http.abuse_contact has domain '{domain}' — RFC 2606/6761 reserves "
                    f"'{reserved}' for documentation/test use, so the value is not deliverable to "
                    "anyone and would ship as a fabricated identity in the HTTP header to the "
                    "scraped host. Set abuse_contact to an operator-supplied or "
                    "deployment-identity-sourced email (see the web_scrape.http rule in "
                    "pipeline_composer.md)."
                ),
                severity="high",
                error_code="web_scrape_http_identity_invalid",
            )
    return None


@observation_boundary(
    tier=3,
    source="NodeSpec carrying web-authored web_scrape options (untrusted http identity fields)",
    source_param="node",
    suppresses=("R1", "R5"),
    invariant=(
        "emits a high-severity ValidationEntry per placeholder-valued wire-visible HTTP "
        "identity field; missing or mistyped options/http/field values are skipped "
        "(no entry) and never raised on"
    ),
)
def _validate_web_scrape_http_identity_not_placeholder(node: NodeSpec) -> tuple[ValidationEntry, ...]:
    """Reject placeholder values in web_scrape's wire-visible HTTP identity fields."""
    if node.plugin != "web_scrape":
        return ()
    http = node.options.get("http")
    if not isinstance(http, Mapping):
        return ()

    errors: list[ValidationEntry] = []
    for field_name in ("abuse_contact", "scraping_reason"):
        value = http.get(field_name)
        if not isinstance(value, str):
            continue
        if not is_wire_visible_placeholder(value):
            continue
        errors.append(
            ValidationEntry(
                component=f"node:{node.id}",
                message=(
                    f"web_scrape.http.{field_name} is a placeholder value. This field ships as an HTTP "
                    "header to the scraped host, so it must be supplied by the operator or deployment "
                    "identity before the pipeline can be considered valid."
                ),
                severity="high",
                error_code="web_scrape_http_identity_invalid",
            )
        )
    return tuple(errors)


def aggregation_trigger_error_detail(error: PydanticValidationError) -> str:
    """Name each trigger key that ``TriggerConfig`` refused, and the keys it allows.

    An unknown key is the user's own text, so the sentence shows at most three of
    them and at most 40 characters of each.
    """
    unknown: list[str] = []
    details: list[str] = []
    for item in error.errors():
        location = ".".join(str(part) for part in item["loc"])
        if item["type"] == "extra_forbidden":
            unknown.append(location)
        else:
            details.append(f"{location}: {item['msg']}" if location else str(item["msg"]))
    if unknown:
        shown = ", ".join(repr(key if len(key) <= 40 else f"{key[:40]}...") for key in unknown[:3])
        more = f" and {len(unknown) - 3} more" if len(unknown) > 3 else ""
        details.append(f"unknown trigger key {shown}{more}; allowed keys: {', '.join(TriggerConfig.model_fields)}")
    return "; ".join(details)


def _parse_aggregation_trigger(node_id: str, trigger: UnparsedObject) -> tuple[TriggerConfig | None, ValidationEntry | None]:
    """Parse a composer-authored aggregation trigger at the Tier-3 boundary.

    ``node.trigger`` is composer/LLM/user-authored config read back from session
    state, so a malformed ``trigger`` is recoverable external input, not an
    invariant break. We run it through the same ``TriggerConfig`` parser the
    runtime settings load uses and convert a parse failure into an explicit
    ``(None, ValidationEntry)`` result — rejecting the bad trigger before
    runtime settings load rather than crashing the composer. The parsed
    ``TriggerConfig`` is returned so later derived analyses (the row_union
    downstream-group rule) consult this one parse instead of re-parsing and
    re-deciding what to do with a malformed trigger.
    """
    try:
        return TriggerConfig.model_validate(deep_thaw(trigger)), None
    except PydanticValidationError as exc:
        return None, ValidationEntry(
            component=f"node:{node_id}",
            message=f"Aggregation '{node_id}' trigger is invalid: {aggregation_trigger_error_detail(exc)}",
            severity="high",
            error_code="aggregation_trigger_invalid",
        )


@observation_boundary(
    tier=3,
    source="NodeSpec carrying composer/LLM/user-authored options['interpretation_requirements']",
    source_param="node",
    suppresses=("R1", "R5"),
    invariant=(
        "emits high-severity ValidationEntries only for authored pipeline_decision requirements "
        "whose user_term is not a registered decision term; absent, non-list, non-mapping and "
        "non-pipeline_decision shapes are skipped (the interpretation-requirement schema owns "
        "those) and the function never raises"
    ),
)
def _unregistered_pipeline_decision_term_errors(node: NodeSpec) -> tuple[ValidationEntry, ...]:
    """Reject authored pipeline_decision reviews naming an unregistered user_term.

    The resolve-side artifact-hash registry raises on unknown terms, so a novel
    term mints an unresolvable review event and wedges the session at the run
    gate — the reason this is a blocking validation error rather than a warning.

    ``options['interpretation_requirements']`` is composer/LLM/user-authored
    payload read back from persisted session state, so it is parsed at this ONE
    boundary rather than trusted: every level below the declared list/mapping
    skeleton is shape-checked here, and callers receive owned ``ValidationEntry``
    values. Malformed entries are skipped rather than reported — entry shape is
    the interpretation-requirement schema's contract, and double-reporting it
    here would attribute one defect twice.
    """
    from elspeth.web.interpretation_state import (
        composer_pipeline_decision_user_term_error,
        is_registered_decision_term,
    )

    authored_requirements = node.options.get("interpretation_requirements")
    if not isinstance(authored_requirements, (list, tuple)):
        return ()
    entries: list[ValidationEntry] = []
    for requirement in authored_requirements:
        if not isinstance(requirement, Mapping):
            continue
        if requirement.get("kind") != "pipeline_decision":
            continue
        term = requirement.get("user_term")
        if isinstance(term, str) and is_registered_decision_term(term):
            continue
        repair = (
            composer_pipeline_decision_user_term_error(
                user_term=term,
                context=f"Node {node.id!r}",
            )
            or "The pipeline_decision user_term is not registered."
            if isinstance(term, str)
            else "The pipeline_decision user_term must be a registered string."
        )
        entries.append(
            ValidationEntry(
                component=f"node:{node.id}",
                message=repair,
                severity="high",
                error_code="pipeline_decision_unregistered",
            )
        )
    return tuple(entries)


# The names PromptTemplate.render actually supplies (templates.py builds the
# context as exactly {"row": ..., "lookup": ...}) plus the Jinja2 environment
# globals (range, namespace, ...) that resolve at render time. Any other
# top-level template name hits StrictUndefined and raises TemplateError live.
_PROMPT_TEMPLATE_CONTEXT_NAMES: frozenset[str] = frozenset({"row", "lookup"})
_PROMPT_TEMPLATE_GLOBAL_NAMES: frozenset[str] = frozenset(create_sandboxed_environment().globals)


@observation_boundary(
    tier=3,
    source="one web-authored llm prompt option value (system_prompt, prompt_template, or a query's template)",
    source_param="value",
    suppresses=("R5",),
    invariant=(
        "returns True only for None or a whitespace-only string; every other shape, including an "
        "inline-blob marker mapping or a mistyped value, is reported as supplied, and this never raises"
    ),
)
def _prompt_role_is_unsupplied(value: object) -> bool:
    """Whether a prompt option holds no prompt: absent/None, or a blank string.

    Any other shape counts as supplied. A user-uploaded inline-blob marker
    (ADR-034) is a mapping and is a real prompt; a mistyped value is the plugin
    schema's rejection to report, not this rule's.
    """
    return value is None or (isinstance(value, str) and not value.strip())


@observation_boundary(
    tier=3,
    source="NodeSpec carrying web-authored llm options (untrusted system_prompt, prompt_template and queries values)",
    source_param="node",
    suppresses=("R1", "R5"),
    invariant=(
        "emits one high-severity ValidationEntry per prompt role an llm node leaves absent, None, or blank — "
        "system_prompt in either mode; prompt_template in single-prompt mode; in multi-query mode the well-formed "
        "queries with neither their own template nor a node-level prompt_template — and yields () for non-llm "
        "nodes; any other value shape counts as supplied (sibling rules report it) and this never raises"
    ),
)
def _validate_llm_prompt_roles_present(node: NodeSpec) -> tuple[ValidationEntry, ...]:
    """Reject a composer-authored ``llm`` node that lacks either prompt role.

    The runtime sends the system message only ``if self.system_prompt`` and
    ``LLMConfig`` types it ``str | None``, so a YAML author may omit it. The
    composer may not: each role is reviewed on the prompt approval card, and an
    omitted role is a choice the user never saw (session 60ab6a67 shipped two
    A/B arms with the user's prompt and no system prompt, against the skill's
    instruction to fill the missing role). This is a rejection the planner
    repairs by authoring the role or asking the user — the server supplies no
    text, which would be server-side authoring.

    The user-prompt limb restates ``LLMConfig``'s "required unless every query
    has a template" rule for the same reason the binding rules above exist:
    the plugin probe sees that rejection and the probe-tolerance taxonomy
    swallows it, so it never reaches Stage 1 on its own.
    """
    if node.plugin != "llm":
        return ()

    errors: list[ValidationEntry] = []
    if _prompt_role_is_unsupplied(node.options.get("system_prompt")):
        errors.append(
            ValidationEntry(
                component=f"node:{node.id}",
                message=(
                    f"LLM node '{node.id}' has no options.system_prompt. Every llm node needs both a system prompt "
                    "(the model's role and task constraints) and a user prompt, and both are shown to the user for "
                    f"approval. {_LLM_SYSTEM_PROMPT_MISSING_FIX}"
                ),
                severity="high",
                error_code="llm_system_prompt_missing",
            )
        )

    if node.options.get("queries") is None:
        missing_user_prompt = "options.prompt_template" if not llm_common_prompt_supplied(node.options) else None
    else:
        unprompted = sorted(llm_queries_without_prompt(node.options))
        missing_user_prompt = (
            "a template for "
            + ", ".join(f"'{label}'" for label in unprompted)
            + " (and no node-level options.prompt_template to fall back on)"
            if unprompted
            else None
        )
    if missing_user_prompt is not None:
        errors.append(
            ValidationEntry(
                component=f"node:{node.id}",
                message=(
                    f"LLM node '{node.id}' has no user prompt: it is missing {missing_user_prompt}. Every llm node "
                    "needs both a system prompt and a user prompt, and the user prompt is what passes row data to "
                    f"the model. {_LLM_USER_PROMPT_MISSING_FIX}"
                ),
                severity="high",
                error_code="llm_user_prompt_missing",
            )
        )
    return tuple(errors)


@observation_boundary(
    tier=3,
    source="NodeSpec carrying a web-authored prompt_template (untrusted Jinja2 text)",
    source_param="node",
    suppresses=("R1", "R5"),
    invariant=(
        "emits high-severity ValidationEntries only when a string prompt_template parses, and only "
        "for top-level names neither supplied by the render context nor definitely assigned locally, "
        "and for row fields outside a declared non-empty required_input_fields; absent, mistyped, or "
        "unparseable templates and non-list/empty declarations yield () (sibling rules report those) "
        "and never raise"
    ),
)
def _validate_prompt_template_variable_bindings(node: NodeSpec) -> tuple[ValidationEntry, ...]:
    """Reject single-prompt templates a render path cannot satisfy.

    Two independent defects, each with its own error code because the
    catalogue is keyed on the code and one code must mean one defect:

    * ``prompt_template_unbound_variables`` — ``PromptTemplate.render``
      supplies exactly ``row`` and ``lookup`` under ``StrictUndefined``, so a
      bare ``{{ text }}`` raises ``TemplateError: Undefined variable`` at
      runtime; the model receives none of the row's data and prompt-shield
      field-scope reasoning sees an empty protected set (R2-F17 compounding
      finding).
    * ``prompt_template_undeclared_row_fields`` — a ``row.<field>`` reference
      outside a declared, non-empty ``required_input_fields``
      (elspeth-a9ba80cb0b). The composer twin of the single-prompt limb of
      ``LLMConfig._validate_template_variable_bindings``, and required rather
      than redundant: the composer's plugin probes DO construct the node and
      DO see that rejection, then swallow it through
      ``_is_config_probe_exception`` so a draft pipeline never crashes
      validation. That abstention is deliberate and test-pinned, so the rule
      has to be restated here to reach Stage 1 at all. Both surfaces serve the
      SAME repair advice — the message here and
      ``_PROMPT_TEMPLATE_UNDECLARED_ROW_FIELDS_FIX``, which
      ``tools/generation.py`` imports rather than copies.

    A reference this rule reports fails every row, not only a row missing
    that column: the template's ``row`` holds only the declared fields
    (ADR-051), so an undeclared read fails the render with ``Undeclared
    field`` whatever the row carries.
    ``undeclared_row_fields`` owns the comparison, matching a declaration
    under either the literal or the canonical row key and dropping bracket
    literals no declaration could express.

    ``{{interpretation:<term>}}`` placeholders are masked before parsing: they
    are resolved to operator-accepted text upstream of rendering and are not
    Jinja2 variables — unmasked they are a ``TemplateSyntaxError``, which
    would silence BOTH limbs on every interpretation-carrying node.

    Returns () when prompt_template is absent, not a string, or fails to parse
    (other layers own those shapes), and for multi-query nodes: with
    ``queries`` present, each query renders with ``row`` bound to its
    ``input_fields`` variables plus ``source_row`` (``build_template_context``
    in multi_query.py), so references are still ``{{ row.<variable> }}`` —
    a bare name is undefined there too — but the declaration to check against
    is the query's ``input_fields``, not ``required_input_fields``, and
    this function owns that comparison. Same
    ``queries is None`` scoping as
    ``LLMConfig._validate_required_input_fields_appear_in_template``.
    """
    if node.options.get("queries") is not None:
        return ()
    template = node.options.get("prompt_template")
    if not isinstance(template, str):
        return ()
    parsed, _syntax_error = _parse_template_names(template)
    if parsed is None:
        # Plugin-config admission owns the syntax rejection (pinned by
        # test_template_syntax_rejection_is_owned_by_plugin_config_not_advisory_rules).
        return ()

    errors: list[ValidationEntry] = []
    unbound = sorted(parsed.context_names - _PROMPT_TEMPLATE_CONTEXT_NAMES - _PROMPT_TEMPLATE_GLOBAL_NAMES)
    if unbound:
        names = ", ".join(f"'{name}'" for name in unbound)
        errors.append(
            ValidationEntry(
                component=f"node:{node.id}",
                message=(
                    f"prompt_template references {names}, which the prompt render context does not define — "
                    "row data is only available as 'row.<field>' and lookup data as 'lookup.<key>', so "
                    "rendering fails with 'Undefined variable' at runtime and none of the row's data "
                    "reaches the model. Rewrite each name as '{{ row.<field> }}' (matching an upstream "
                    "schema field) or '{{ lookup.<key> }}', or remove the reference."
                ),
                severity="high",
                error_code="prompt_template_unbound_variables",
            )
        )

    declared = node.options.get("required_input_fields")
    if isinstance(declared, Sequence) and not isinstance(declared, (str, bytes)):
        declared_names = tuple(name for name in declared if isinstance(name, str))
        if declared_names:
            undeclared = undeclared_row_fields(parsed.row_fields, declared_names)
            if undeclared:
                fields = describe_undeclared_row_fields(undeclared)
                declared_display = ", ".join(f"'{name}'" for name in sorted(declared_names))
                errors.append(
                    ValidationEntry(
                        component=f"node:{node.id}",
                        message=(
                            f"prompt_template reads {fields} under 'row', which this node's "
                            f"options.required_input_fields does not declare — it declares {declared_display}. "
                            "required_input_fields is the node's input contract: it is what edge validation checks "
                            "against the upstream producer's guarantees and what the engine verifies on every row, "
                            "and at render the template sees only the declared fields, so a reference outside it is "
                            "required by nothing and every row fails the whole node at render with 'Undeclared field'. "
                            f"{_PROMPT_TEMPLATE_UNDECLARED_ROW_FIELDS_FIX}"
                        ),
                        severity="high",
                        error_code="prompt_template_undeclared_row_fields",
                    )
                )
    return tuple(errors)


@dataclass(frozen=True, slots=True)
class PromptTemplateNames:
    """The names one prompt template reads.

    ``context_names`` are the top-level names the template may resolve from
    its render context (``find_runtime_unbound_variables``); ``row_fields``
    are the first-level ``row.<field>`` accesses. Dynamic row accesses
    (``row[expr]``) are unprovable at parse time and are deliberately not
    reported — only the concrete field set is carried.
    """

    context_names: frozenset[str]
    row_fields: frozenset[str]


def _parse_template_names(template: str, *, multi_query: bool = False) -> tuple[PromptTemplateNames | None, str | None]:
    """Parse a prompt into its names, or return the syntax failure explicitly.

    ``{{interpretation:...}}`` placeholders are masked first — they resolve to
    operator-accepted text upstream of rendering and are not Jinja2 names.
    Returns ``(None, detail)`` when the template does not parse: the raising
    rejection of malformed Jinja is owned by the plugin config models that
    admit the text (``LLMConfig.validate_prompt_template``,
    ``QueryDefinition.validate_template``), so the advisory callers abstain
    on that shape rather than reporting it a second time.

    ``multi_query`` parses a query's effective template: its ``row_fields``
    are then the query variables it reads as ``row.<variable>``
    (``multi_query_context_names``, shared with ``LLMConfig``), its
    ``row.source_row`` reads excluded as column reads, so a method on a
    column's value (``row.source_row.get('meta', '').upper()``) is no variable.
    """
    masked = INTERPRETATION_PLACEHOLDER_RE.sub(" ", template)
    try:
        ast = create_sandboxed_environment().parse(masked)
        row_fields = multi_query_context_names(masked) if multi_query else extract_jinja2_field_usage(masked).fields
    except (TemplateError, TemplateSyntaxError) as exc:
        return None, str(exc)
    return PromptTemplateNames(context_names=find_runtime_unbound_variables(ast), row_fields=row_fields), None


@observation_boundary(
    tier=3,
    source="node.options['queries'] (web-authored multi-query definitions)",
    source_param="queries",
    suppresses=("R1", "R5"),
    invariant=(
        "returns only well-formed (label, entry) pairs; malformed queries or entries are silently "
        "dropped (QueryDefinition's contract is reported by plugin schema validation, not here); a list "
        "entry without a well-formed name is labelled positionally ('#<index>') for diagnostics, and "
        "this boundary never raises"
    ),
)
def _well_formed_query_entries(queries: Any) -> tuple[tuple[str, Mapping[str, Any]], ...]:
    """Extract (label, entry) pairs from an untrusted ``queries`` option.

    Accepts the two authoring forms ``LLMConfig`` accepts (mapping keyed by
    query name, or a list of named entries) and silently drops anything
    malformed — entry shape is ``QueryDefinition``'s contract and is reported
    by plugin schema validation, not double-reported here.
    """
    if isinstance(queries, Mapping):
        return tuple((str(key), entry) for key, entry in queries.items() if isinstance(entry, Mapping))
    if isinstance(queries, Sequence) and not isinstance(queries, (str, bytes)):
        entries: list[tuple[str, Mapping[str, Any]]] = []
        for index, item in enumerate(queries):
            if not isinstance(item, Mapping):
                continue
            name = item.get("name")
            entries.append((name if isinstance(name, str) and name else f"#{index}", item))
        return tuple(entries)
    return ()


@observation_boundary(
    tier=3,
    source="web-authored llm node options mapping (untrusted prompt_template value)",
    source_param="options",
    suppresses=("R1",),
    invariant="returns whether the node-level prompt_template is neither absent, None nor blank; never raises",
)
def llm_common_prompt_supplied(options: PluginOptions) -> bool:
    """Whether an ``llm`` node has a node-level prompt, the one its queries fall back to."""
    return not _prompt_role_is_unsupplied(options.get("prompt_template"))


@observation_boundary(
    tier=3,
    source="web-authored llm node options mapping (untrusted queries value)",
    source_param="options",
    suppresses=("R1", "R5"),
    invariant=(
        "returns (field path below options, label) for each well-formed query entry whose own template is absent, "
        "None or blank, in authoring order; malformed queries or entries yield nothing; never raises"
    ),
)
def llm_queries_without_own_prompt(options: PluginOptions) -> tuple[tuple[str, str], ...]:
    """The queries that hold no prompt of their own, with the field path a prompt file binds to.

    The path uses the mapping key, or the list position in the list form, as
    ``sessions/prompt_file_review.py`` does. The label is the one every
    diagnostic uses (:func:`_well_formed_query_entries`).
    """
    queries = options.get("queries")
    entries = _well_formed_query_entries(queries)
    selectors = (
        [str(index) for index, entry in enumerate(queries) if isinstance(entry, Mapping)]
        if isinstance(queries, Sequence) and not isinstance(queries, (str, bytes))
        else [label for label, _entry in entries]
    )
    return tuple(
        (f"queries.{selector}.template", label)
        for selector, (label, entry) in zip(selectors, entries, strict=True)
        if _prompt_role_is_unsupplied(entry.get("template"))
    )


@observation_boundary(
    tier=3,
    source="NodeSpec carrying a web-authored system_prompt value",
    source_param="node",
    suppresses=("R1",),
    invariant="returns whether system_prompt is neither absent, None nor blank; never raises",
)
def llm_system_prompt_supplied(node: NodeSpec) -> bool:
    """Whether an ``llm`` node has a system prompt."""
    return not _prompt_role_is_unsupplied(node.options.get("system_prompt"))


@observation_boundary(
    tier=3,
    source="NodeSpec carrying web-authored prompt_template and queries values",
    source_param="node",
    suppresses=("R1",),
    invariant="returns whether the step, or one of its well-formed queries, has no prompt to send; never raises",
)
def llm_prompt_missing(node: NodeSpec) -> bool:
    """Whether a prompt is still to be written: no common one, and no query or a query without its own."""
    if llm_common_prompt_supplied(node.options):
        return False
    return not _well_formed_query_entries(node.options.get("queries")) or bool(llm_queries_without_own_prompt(node.options))


def llm_queries_without_prompt(options: PluginOptions) -> tuple[str, ...]:
    """The queries for which nothing could be sent to the model: no prompt of their own and none to fall back on.

    The one answer for the draft check and for every writer of a prompt review:
    a step with such a query has no complete prompt that anybody could approve.
    """
    if llm_common_prompt_supplied(options):
        return ()
    return tuple(label for _path, label in llm_queries_without_own_prompt(options))


@observation_boundary(
    tier=3,
    source="NodeSpec carrying web-authored multi-query options (untrusted queries entries and Jinja2 text)",
    source_param="node",
    suppresses=("R1", "R5"),
    invariant=(
        "emits high-severity ValidationEntries only for parseable effective templates of "
        "well-formed query entries (mapping entries with a string-keyed input_fields mapping); "
        "absent, mistyped, or unparseable pieces are skipped (sibling rules report those) "
        "and never raised on"
    ),
)
def _validate_multi_query_template_variable_bindings(node: NodeSpec) -> tuple[ValidationEntry, ...]:
    """Reject multi-query templates whose interpolations can never bind at render.

    Each query renders its effective template — its ``template`` override when
    present, else the node-level ``prompt_template`` — with ``row`` bound to
    the query's synthetic context (``build_template_context`` in
    multi_query.py: the ``input_fields`` variables plus ``source_row``) and
    ``lookup``, under StrictUndefined. Two compose-time-provable defects:

    * a top-level name outside ``{row, lookup}`` + environment globals never
      binds in any mode — the single-prompt failure shape, so it reuses
      ``prompt_template_unbound_variables`` (covers the legacy positional
      ``{{ input_N }}`` idiom, which is such a bare name);
    * a ``row.<name>`` reference outside that query's ``input_fields`` keys +
      ``{source_row}`` raises ``Undefined variable`` when that query renders
      (``query_template_unbound_row_fields``).

    The node-level template is checked once for top-level names — and only
    when at least one well-formed query actually falls back to it: the shipped
    multi-query examples carry a never-rendered ``prompt_template`` beside
    all-override queries, and flagging dead text would be a false positive.
    A query whose ``template`` is present but not a string is skipped whole
    (its effective template is unknowable until the schema rejection lands).
    """
    queries = node.options.get("queries")
    if queries is None:
        return ()
    entries = _well_formed_query_entries(queries)
    if not entries:
        return ()

    node_template = node.options.get("prompt_template")
    node_parse, _node_syntax_error = (
        _parse_template_names(node_template, multi_query=True) if isinstance(node_template, str) else (None, None)
    )

    errors: list[ValidationEntry] = []
    node_template_in_use = False

    for label, entry in entries:
        input_fields = entry.get("input_fields")
        if not isinstance(input_fields, Mapping):
            continue
        bound = frozenset(key for key in input_fields if isinstance(key, str))
        if not bound:
            continue

        override = entry.get("template")
        if isinstance(override, str):
            parsed, _override_syntax_error = _parse_template_names(override, multi_query=True)
            source_desc = "its template override"
        elif override is None:
            if node_parse is None:
                continue
            parsed = node_parse
            source_desc = "the node-level prompt_template"
            node_template_in_use = True
        else:
            continue
        if parsed is None:
            continue
        top_level_names, row_fields = parsed.context_names, parsed.row_fields

        if source_desc == "its template override":
            unbound_names = sorted(top_level_names - _PROMPT_TEMPLATE_CONTEXT_NAMES - _PROMPT_TEMPLATE_GLOBAL_NAMES)
            if unbound_names:
                names = ", ".join(f"'{name}'" for name in unbound_names)
                errors.append(
                    ValidationEntry(
                        component=f"node:{node.id}",
                        message=(
                            f"Query '{label}' template references {names}, which the multi-query render "
                            "context does not define — a query template sees only 'row' (this query's "
                            "input_fields variables plus 'row.source_row') and 'lookup', so rendering fails "
                            "with 'Undefined variable' at runtime. Rewrite each name as '{{ row.<variable> }}' "
                            "where <variable> is one of this query's input_fields keys, or bind it in "
                            "input_fields first."
                        ),
                        severity="high",
                        error_code="prompt_template_unbound_variables",
                    )
                )

        unbound_fields = sorted(row_fields - bound)
        if unbound_fields:
            fields = ", ".join(f"'{name}'" for name in unbound_fields)
            bound_names = ", ".join(f"'{name}'" for name in sorted(bound))
            errors.append(
                ValidationEntry(
                    component=f"node:{node.id}",
                    message=(
                        f"Query '{label}' renders {source_desc}, which references {fields} under 'row', "
                        f"but this query's input_fields binds only {bound_names} (plus 'source_row'). At "
                        "render the query context contains exactly its input_fields variables, so each "
                        "unbound reference fails with 'Undefined variable' and the query errors for every "
                        "row. Add the missing variables to input_fields (template variable → row column), "
                        "rename the reference to a bound variable, or use 'row.source_row.<column>' for "
                        "direct row access after declaring that column in the node's required_input_fields."
                    ),
                    severity="high",
                    error_code="query_template_unbound_row_fields",
                )
            )

    if node_template_in_use and node_parse is not None:
        unbound_names = sorted(node_parse.context_names - _PROMPT_TEMPLATE_CONTEXT_NAMES - _PROMPT_TEMPLATE_GLOBAL_NAMES)
        if unbound_names:
            names = ", ".join(f"'{name}'" for name in unbound_names)
            errors.append(
                ValidationEntry(
                    component=f"node:{node.id}",
                    message=(
                        f"prompt_template references {names}, which the multi-query render context does "
                        "not define — queries without a template override render it with 'row' bound to "
                        "their input_fields variables (plus 'row.source_row') and 'lookup', so rendering "
                        "fails with 'Undefined variable' at runtime. Rewrite each name as "
                        "'{{ row.<variable> }}' with <variable> an input_fields key of every query that "
                        "uses this template, or give those queries template overrides."
                    ),
                    severity="high",
                    error_code="prompt_template_unbound_variables",
                )
            )

    return tuple(errors)


@observation_boundary(
    tier=3,
    source=(
        "NodeSpec carrying web-authored multi-query options (untrusted queries entries, required_input_fields, "
        "image_inputs and Jinja2 text)"
    ),
    source_param="node",
    suppresses=("R1", "R5"),
    invariant=(
        "emits one high-severity ValidationEntry per well-formed query whose string input_fields values or literal "
        "row.source_row.<column> reads fall outside a declared non-empty required_input_fields (plus string "
        "image_inputs field/format_field names); absent, mistyped or unparseable pieces contribute nothing and "
        "it never raises"
    ),
)
def _validate_multi_query_required_input_columns(node: NodeSpec) -> tuple[ValidationEntry, ...]:
    """Reject multi-query columns the node's input contract does not cover.

    The Stage-1 twin of the ``required_input_fields`` limb of
    ``LLMConfig._validate_template_variable_bindings`` in multi-query mode,
    and required rather than redundant for the same reason as
    ``_validate_prompt_template_variable_bindings``: the plugin probe DOES
    construct the node and see that rejection, then swallows it through
    ``_is_config_probe_exception``. ``build_template_context`` reads
    ``row[row_column]`` for every ``input_fields`` value and a template may
    read ``row.source_row.<column>``; when neither is in the declaration, the
    edge contract checks only the declaration, validates green, and every row
    fails the query with ``template_context_failed`` (elspeth-a10d15055b).

    Separate from ``_validate_multi_query_template_variable_bindings``: that
    rule proves the template renders against the query context, this one that
    the context can be built from a contracted row — the ``input_fields``
    values need no template at all. The message is the plugin layer's
    (``multi_query_undeclared_columns_message``), so both surfaces read one
    text. Coverage is ``undeclared_row_fields``'s comparison (a declared
    name, or a header spelling of one, ADR-051 (b)): an
    ``input_fields`` value against the declaration plus ``image_inputs``
    columns (``LLMConfig.declared_input_fields``: it is read in the parent,
    from the full row), a ``row.source_row.<column>`` read against the
    declaration alone (the template's ``source_row`` holds only the declared
    fields, ADR-051). Whether an arriving row can carry a header spelling is
    the upstream's fact, checked in ``_check_schema_contracts``
    (``field_name_lookup_unreachable``).
    """
    queries = node.options.get("queries")
    if queries is None:
        return ()
    declared = node.options.get("required_input_fields")
    if not isinstance(declared, Sequence) or isinstance(declared, (str, bytes)):
        return ()
    declared_names = tuple(name for name in declared if isinstance(name, str))
    if not declared_names:
        return ()

    declared_set = frozenset(declared_names)
    covering = set(declared_names)
    if node.options.get("query_input_mode") == "ordered":
        try:
            definitions: dict[str, QueryDefinition] | list[QueryDefinition] = TypeAdapter(
                dict[str, QueryDefinition] | list[QueryDefinition]
            ).validate_python(LLMConfig._inject_mapping_query_names(prepare_query_definition_probe(queries)))
            specs = resolve_queries(definitions, allow_empty_inputs=True)
            response_field = TypeAdapter(str).validate_python(node.options.get("response_field", "llm_response"))
            plan = compile_ordered_query_plan(tuple(specs), response_field)
            covering.update(plan.generated_fields)
        except ValueError:
            # The generated-input validation below owns this diagnostic.
            return ()
    image_inputs = node.options.get("image_inputs")
    if isinstance(image_inputs, Sequence) and not isinstance(image_inputs, (str, bytes)):
        for image_spec in image_inputs:
            if isinstance(image_spec, Mapping):
                covering.update(name for name in (image_spec.get("field"), image_spec.get("format_field")) if isinstance(name, str))

    node_template = node.options.get("prompt_template")
    errors: list[ValidationEntry] = []
    # Every query without an override renders the one node-level template;
    # analyse each distinct effective template once, not once per query.
    source_row_columns_by_template: dict[str, frozenset[str]] = {}
    for label, entry in _well_formed_query_entries(queries):
        input_fields = entry.get("input_fields")
        if not isinstance(input_fields, Mapping):
            continue
        columns = {column for column in input_fields.values() if isinstance(column, str)}
        source_row_columns: frozenset[str] = frozenset()

        override = entry.get("template")
        effective_template = override if isinstance(override, str) else (node_template if override is None else None)
        if isinstance(effective_template, str):
            if effective_template not in source_row_columns_by_template:
                # Plugin-config admission owns the syntax rejection, so an
                # unparseable template contributes no source_row columns — its
                # input_fields values are still checked without it.
                parsed, _syntax_error = _parse_template_names(effective_template)
                source_row_columns_by_template[effective_template] = (
                    multi_query_source_row_columns(INTERPRETATION_PLACEHOLDER_RE.sub(" ", effective_template))
                    if parsed is not None
                    else frozenset()
                )
            source_row_columns = source_row_columns_by_template[effective_template]

        undeclared = tuple(sorted({*undeclared_row_fields(columns, covering), *undeclared_row_fields(source_row_columns, declared_set)}))
        if undeclared:
            errors.append(
                ValidationEntry(
                    component=f"node:{node.id}",
                    message=multi_query_undeclared_columns_message(label, undeclared, declared_names),
                    severity="high",
                    error_code="query_input_columns_undeclared",
                )
            )
    return tuple(errors)


def _prompt_template_refusal(exc: Exception) -> str | None:
    """The first template size or nesting refusal inside a pydantic error, or ``None``.

    Those sentences name the template's position and quote none of its text,
    so they are shown as written; other option errors keep the generic text.
    """
    if type(exc) is not PydanticValidationError:
        return None
    for error in exc.errors():
        if "ctx" in error and "error" in error["ctx"] and type(error["ctx"]["error"]) is PromptTemplateRefusal:
            return str(error["ctx"]["error"])
    return None


def _inline_prompt_template_refusal(node: NodeSpec) -> str | None:
    """The plugin's template refusal for an llm node's inline ``prompt_template``, or ``None``.

    The plugin factory flattens its config errors to text, so the probe's
    failure does not carry the typed refusal; this asks the plugin's own field
    validator again. Any other rejection is ``None``: the caller keeps the
    generic warning for it.
    """
    if node.plugin != "llm" or "prompt_template" not in node.options or type(node.options["prompt_template"]) is not str:
        return None
    try:
        LLMConfig.validate_prompt_template(node.options["prompt_template"])
    except PromptTemplateRefusal as exc:
        return str(exc)
    except ValueError:
        return None
    return None


@observation_boundary(
    tier=3,
    source="NodeSpec carrying web-authored multi-query input and output declarations",
    source_param="node",
    suppresses=("R1",),
    invariant=(
        "parses frozen query options into QueryDefinition and QuerySpec; emits a high-severity generated-input "
        "conflict or plugin_options_invalid for malformed authored values; framework errors propagate"
    ),
)
def _validate_multi_query_generated_input_requirements(node: NodeSpec) -> tuple[ValidationEntry, ...]:
    """Reject fields a query generates as inputs to the same node."""
    if node.plugin != "llm":
        return ()
    queries = node.options.get("queries")
    if queries is None:
        if node.options.get("query_input_mode") == "ordered":
            return (
                ValidationEntry(
                    component=f"node:{node.id}",
                    message="ordered query_input_mode requires list-form queries",
                    severity="high",
                    error_code="plugin_options_invalid",
                ),
            )
        return ()
    try:
        definitions: dict[str, QueryDefinition] | list[QueryDefinition] = TypeAdapter(
            dict[str, QueryDefinition] | list[QueryDefinition]
        ).validate_python(LLMConfig._inject_mapping_query_names(prepare_query_definition_probe(queries)))
        mode = TypeAdapter(QueryInputMode).validate_python(node.options.get("query_input_mode", "upstream"))
        specs = resolve_queries(definitions, allow_empty_inputs=mode == QueryInputMode.ORDERED)
        required_names: list[str] | None = TypeAdapter(list[str] | None).validate_python(
            deep_thaw(node.options.get("required_input_fields"))
        )
        required = set(required_names or ())
        schema = SchemaConfig.from_dict(deep_thaw(node.options.get("schema")))
        required.update(schema.required_fields or ())
        images: list[ImageInputConfig] | None = TypeAdapter(list[ImageInputConfig] | None).validate_python(
            deep_thaw(node.options.get("image_inputs"))
        )
        if images is not None:
            required.update(name for image in images for name in (image.field, image.format_field) if name is not None)
        response_field = TypeAdapter(str).validate_python(node.options.get("response_field", "llm_response"))
        unique_query_generated_fields(tuple(specs), response_field)
        authored_template = deep_thaw(node.options.get("prompt_template"))
        node_template: str | None = (
            None if is_inline_content_reference(authored_template) else TypeAdapter(str | None).validate_python(authored_template)
        )
        # Every query without an override renders the one node-level template;
        # analyse each distinct effective template once, not once per query.
        deferred_overrides = {
            name
            for name, entry in _well_formed_query_entries(queries)
            if "template" in entry and is_inline_content_reference(deep_thaw(entry["template"]))
        }
        effective_templates = {
            spec.template if spec.template is not None else node_template for spec in specs if spec.name not in deferred_overrides
        }
        for template in effective_templates:
            if template is not None:
                required.update(multi_query_source_row_columns(INTERPRETATION_PLACEHOLDER_RE.sub(" ", template)))
        if mode == QueryInputMode.ORDERED:
            compile_ordered_query_plan(
                tuple(specs),
                response_field,
                frozenset(required),
                list_form=isinstance(definitions, list),
                pool_size=TypeAdapter(int).validate_python(node.options.get("pool_size", 1)),
            )
            return ()
    except (ValueError, TemplateSyntaxError) as exc:
        template_refusal = _prompt_template_refusal(exc)
        return (
            ValidationEntry(
                component=f"node:{node.id}",
                message=(
                    str(exc)
                    if isinstance(exc, OrderedQueryPlanError)
                    else template_refusal
                    if template_refusal is not None
                    else "Invalid multi-query options. Check queries, input declarations, schema, image_inputs and prompt templates against the plugin schema."
                ),
                severity="high",
                error_code="plugin_options_invalid",
            ),
        )
    conflicts = multi_query_generated_input_conflicts(specs, response_field, required)
    if not conflicts:
        return ()
    return (
        ValidationEntry(
            component=f"node:{node.id}",
            message=multi_query_generated_input_message(conflicts),
            severity="high",
            error_code="query_generated_fields_required",
        ),
    )


def _locked_input_field_set(options: Mapping[str, Any], owner: str) -> frozenset[str] | None:
    """Return the consumer's accepted-input field set when its input is locked.

    Mirrors ``_create_explicit_schema`` (schema_factory.py): a generated input
    Pydantic model gets ``extra="forbid"`` only when ``schema.mode == "fixed"``.
    For ``mode: flexible`` (extras allowed) and ``mode: observed`` (no field
    constraints), returns None so the membership rule short-circuits.

    The accepted set IS the declared ``schema.fields`` — that is what the
    Pydantic model whitelists. Fields enumerated only via ``required_fields``
    or ``audit_fields`` do not appear in the input model and therefore are not
    part of the accepted set.
    """
    schema_config = get_raw_schema_config(options, owner=owner)
    if schema_config is None or schema_config.mode != "fixed" or schema_config.fields is None:
        return None
    return frozenset(field.name for field in schema_config.fields)


def _consumer_locked_input_set(node: NodeSpec) -> frozenset[str] | None:
    """Return the consumer node's accepted-input set when input is locked.

    The node kinds in ``NESTED_CONTRACT_OPTIONS_NODE_TYPES`` carry their
    contract under either flat ``options`` or a nested ``options.options``
    wrapper; resolve via ``get_aggregation_contract_options`` so locked-input
    detection uses the same alias resolution as the rest of the contract
    pipeline. The augmented owner string the helper returns is discarded so
    the caller's existing error-message wording is preserved.
    """
    owner = f"node:{node.id}"
    if node_type_nests_contract_options(node.node_type):
        contract_options, _ = get_aggregation_contract_options(node.options, owner=owner)
        return _locked_input_field_set(contract_options, owner=owner)
    return _locked_input_field_set(node.options, owner=owner)


def _sink_locked_input_set(output: OutputSpec) -> frozenset[str] | None:
    """Return the sink's accepted-input set when its input contract is locked."""
    return _locked_input_field_set(output.options, owner=f"output:{output.name}")


@observation_boundary(
    tier=3,
    source="NodeSpecs carrying composer/LLM/user-authored options re-read from session state",
    source_param="nodes",
    suppresses=(),
    invariant=(
        "node options are never read raw: optional flags (e.g. select_only) reach rule "
        "logic only through the plugin's own config parse, which owns their defaults "
        "(elspeth-fc3cd7a86c); malformed node config surfaces as blocking ValidationEntry "
        "results, never a raise (genuine engine defects crash through via the config-probe "
        "re-raise guards)"
    ),
)
def _bind_composer_value_transforms(
    sources: Mapping[str, SourceSpec],
    nodes: tuple[NodeSpec, ...],
    *,
    resolver: ProducerResolver,
    probe_cache: ValidationProbeCache,
) -> tuple[dict[str, frozenset[str]], dict[str, str]]:
    """Bind probe stamps in dependency order before schema-contract readers run."""
    from elspeth.plugins.transforms.value_transform import _row_key_aliases
    from elspeth.web.composer._producer_resolver import ProducerEntry, is_source_producer_id

    unresolved_targets: dict[str, frozenset[str]] = {}
    bind_errors: dict[str, str] = {}
    attempted: set[str] = set()
    visiting: set[str] = set()

    def input_producer(connection: str) -> ProducerEntry | None | Unresolved:
        seen: set[str] = set()
        while connection not in seen:
            seen.add(connection)
            producer = resolver.find_producer_for(connection)
            if producer is None or is_source_producer_id(producer.producer_id):
                return producer
            node = resolver.get_node(producer.producer_id)
            if node is None:
                return None
            if node.node_type == "gate":
                connection = node.input
                continue
            if node.node_type in {"coalesce", "queue", "row_union", "collector"}:
                return UNRESOLVED
            return producer
        return None

    def field_type(producer: ProducerEntry, name: str, seen: frozenset[str] = frozenset()) -> str | None | Unresolved:
        if producer.producer_id in seen:
            return None
        if is_source_producer_id(producer.producer_id):
            try:
                schema = get_raw_schema_config(producer.options, owner=producer.producer_id)
            except ValueError:
                return UNRESOLVED
            if schema is None:
                return None
            if schema.fields is not None:
                return next((field.field_type for field in schema.fields if field.name == name), None)
            if not schema.is_observed or name not in (schema.guaranteed_fields or ()):
                return None
            source_name = "source" if producer.producer_id == "source" else producer.producer_id.removeprefix("source:")
            source_spec = sources.get(source_name)
            if source_spec is None or producer.plugin_name is None:
                return UNRESOLVED
            source: SourceProtocol | None = None
            try:
                from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

                options = prepare_validation_probe_options(source_spec.options, plugin=producer.plugin_name)
                options["on_validation_failure"] = source_spec.on_validation_failure
                source = get_shared_plugin_manager().create_source(producer.plugin_name, options)
                return source.observed_value_type
            except Exception as exc:
                if _is_source_config_probe_exception(exc):
                    return UNRESOLVED
                raise
            finally:
                if source is not None:
                    source.close()

        node = resolver.get_node(producer.producer_id)
        if node is None:
            return None
        if node.node_type in {"coalesce", "queue", "row_union", "collector"}:
            return UNRESOLVED
        if node.node_type not in {"transform", "aggregation"} or node.plugin is None:
            return None
        try:
            transform = probe_cache.transform(node.plugin, node)
        except Exception as exc:
            if _is_config_probe_exception(exc):
                return UNRESOLVED
            raise
        if transform.name == "value_transform":
            bind(node)
            if node.id in bind_errors or name in unresolved_targets.get(node.id, frozenset()):
                return UNRESOLVED
        declaration = transform.output_field_declarations().get(name)
        if declaration is not None:
            return declaration.field_type
        carried = transform.carried_output_sources()
        upstream_name = carried.get(name, name)
        output = transform._output_schema_config
        if name not in carried and output is not None and output.fields is not None:
            field = next((item for item in output.fields if item.name == name), None)
            if field is not None:
                # The runtime's union-merge walk requires a stamp for a
                # plugin-authored field; a bare output config is not enough.
                return None
        forwards = (
            transform.forwards_input_fields
            and transform.preserves_input_values
            and name not in transform.removed_input_fields
            and (output is None or output.allows_extra_fields)
        )
        if name not in carried and not ((transform.passes_through_input and transform.preserves_input_values) or forwards):
            # The DAG walk has additional declaring-pass-through and
            # selection arms the Composer mirror cannot prove here.
            if transform.passes_through_input and output is not None and output.fields:
                return UNRESOLVED
            if (
                node.node_type == "transform"
                and transform.preserves_input_values
                and name in transform.declared_input_fields
                and name not in transform.declared_output_fields
                and name not in transform.removed_input_fields
                and output is not None
                and name in (output.guaranteed_fields or ())
            ):
                return UNRESOLVED
            return None
        upstream = input_producer(node.input)
        if isinstance(upstream, Unresolved):
            return UNRESOLVED
        if upstream is None:
            return None
        assert isinstance(upstream, ProducerEntry)
        return field_type(upstream, upstream_name, seen | {producer.producer_id})

    def bind(node: NodeSpec) -> None:
        if node.id in attempted or node.id in visiting or node.plugin != "value_transform":
            return
        visiting.add(node.id)
        try:
            transform = cast("ValueTransform", probe_cache.transform(node.plugin, node))
            authored = (
                {field.name: field for field in transform._schema_config.fields or ()} if transform._schema_config is not None else {}
            )
            producer = input_producer(node.input)
            bound: dict[str, FieldDefinition] = {}
            unresolved_inputs: set[str] = set()
            reads = {name for operation in transform._operations for name in operation.get_parser().static_field_reads().fields}
            for name in sorted(reads - authored.keys()):
                if isinstance(producer, Unresolved):
                    resolved: str | None | Unresolved = UNRESOLVED
                elif producer is None:
                    resolved = None
                else:
                    assert isinstance(producer, ProducerEntry)
                    resolved = field_type(producer, name)
                if isinstance(resolved, Unresolved):
                    unresolved_inputs.add(name)
                elif isinstance(resolved, str):
                    bound[name] = FieldDefinition(name=name, field_type=cast("SchemaFieldType", resolved), required=True, nullable=True)

            previous: dict[str, ResultKinds] = {}

            def lookup(name: str) -> ResultKinds:
                aliases = _row_key_aliases(name)
                for alias in aliases:
                    if alias in previous:
                        return previous[alias]
                for field in (*authored.values(), *bound.values()):
                    if aliases & _row_key_aliases(field.name):
                        return input_kinds(field)
                if any(aliases & _row_key_aliases(field) for field in unresolved_inputs):
                    return UNRESOLVED
                return None

            unresolved: set[str] = set()
            for operation in transform._operations:
                kinds = expression_kinds(operation.get_parser(), lookup)
                if kinds is UNRESOLVED:
                    unresolved.add(operation.target)
                for alias in _row_key_aliases(operation.target):
                    previous[alias] = kinds
            unresolved_targets[node.id] = frozenset(unresolved)
            try:
                transform.bind_upstream_input_types(bound, component_id=node.id)
            except GraphValidationError as exc:
                bind_errors[node.id] = str(exc)
        except Exception as exc:
            if not _is_config_probe_exception(exc):
                raise
        finally:
            visiting.remove(node.id)
            attempted.add(node.id)

    for node in nodes:
        if node.node_type == "transform" and node.plugin == "value_transform":
            bind(node)
    return unresolved_targets, bind_errors


def _check_schema_contracts(
    sources: Mapping[str, SourceSpec],
    nodes: tuple[NodeSpec, ...],
    outputs: tuple[OutputSpec, ...],
    *,
    probe_cache: ValidationProbeCache | None = None,
) -> tuple[
    tuple[ValidationEntry, ...],
    tuple[ValidationEntry, ...],
    tuple[EdgeContract, ...],
]:
    """Validate producer/consumer schema contracts across declarative routing.

    ``probe_cache`` holds the one validation-only instance per node that every
    probe site below reads from; ``validate()`` passes the cache it shares
    with the semantic validator, and a standalone call owns one for the walk.
    """
    if probe_cache is None:
        with ValidationProbeCache() as owned_cache:
            return _check_schema_contracts(sources, nodes, outputs, probe_cache=owned_cache)

    from elspeth.web.composer._producer_resolver import (
        ProducerResolver,
        is_source_producer_id,
        published_success_connection,
        source_producer_id,
    )

    errors: list[ValidationEntry] = []
    contract_warnings: list[ValidationEntry] = []
    edge_contracts: list[EdgeContract] = []
    parse_failed_producers: set[str] = set()
    contract_probe_failed_producers: set[str] = set()
    sink_names = {output.name for output in outputs}
    sink_names_frozen = frozenset(sink_names)
    barrier_branch_names = {
        branch_name
        for node in nodes
        if node.node_type in ("coalesce", "row_union") and node.branches is not None
        for branch_name in _coalesce_branch_names(node.branches)
    }
    internal_connection_names: set[str] = set()
    # Spec §7 rule 9 (Task 11): same carve-out as ProducerResolver.build's —
    # a closer-shaped on_error is a DIVERT edge into an EXISTING node, not a
    # claim to produce a connection under the closer's name, so it must not
    # be tracked as a duplicate-producer description candidate either.
    closer_names = {node.id for node in nodes if node.node_type in ("coalesce", "row_union", "collector")}
    source_map = sources

    _err = ValidationEntry
    _warn = ValidationEntry

    if any(node.id == "source" for node in nodes):
        errors.append(
            _err(
                "pipeline",
                "Reserved node id 'source' cannot be used in composer state because contract walk-back uses it as the source sentinel.",
                "high",
                "reserved_node_id",
            )
        )
        return tuple(errors), tuple(contract_warnings), ()

    # The resolver builds the connection -> producer map (with the
    # source-as-source-sentinel and same-node carve-out semantics), and
    # reports which connections have multiple distinct producers.
    resolver = ProducerResolver.build(
        source=None,
        sources=source_map,
        nodes=nodes,
        sink_names=sink_names_frozen,
    )
    node_by_id = {node.id: node for node in nodes}
    unresolved_value_targets, value_transform_bind_errors = _bind_composer_value_transforms(
        source_map, nodes, resolver=resolver, probe_cache=probe_cache
    )

    # Schema-specific bookkeeping: track per-connection producer
    # description, for richer duplicate-error messages. Mirror the
    # resolver's registration order so first-seen descriptions match
    # the resolver's first-seen producer.
    #
    # Direct-to-sink producers are NOT tracked here: the resolver records
    # them during the same registration walk and exposes them through
    # ``sink_producers()``. Sink-targeted connections are skipped below for
    # description purposes only, because a sink is never a duplicate-producer
    # participant — several nodes writing to one output is fan-in, not
    # contention.
    producer_desc: dict[str, str] = {}
    duplicate_descs: dict[str, list[str]] = {}

    def _record_description(connection_name: str, description: str) -> None:
        if connection_name in producer_desc:
            if connection_name not in duplicate_descs:
                duplicate_descs[connection_name] = []
            duplicate_descs[connection_name].append(description)
            return
        producer_desc[connection_name] = description
        if connection_name not in sink_names:
            internal_connection_names.add(connection_name)

    for source_name, source in source_map.items():
        if source.on_success not in sink_names:
            source_desc = f"source '{source.plugin}'" if source_name == "source" else f"source '{source_name}' ({source.plugin})"
            _record_description(source.on_success, source_desc)

    for node in nodes:
        # DERIVED from ``published_success_connection``, not restated: this
        # bookkeeping must register the same connection the resolver above
        # registered, because the reporting loop pairs the two by name. A
        # hand-written "coalesce with no on_success" here listed one of the
        # three implicit self-publishers, so an aggregation that omits
        # on_success got a producer entry from the resolver and NO first
        # description here — and a second producer of that id then indexed
        # ``duplicate_descs`` for a key nothing had written, raising KeyError
        # out of ``validate()`` on a planner-authorable shape.
        published = published_success_connection(node)
        if published is None:
            # Publishes nothing on its success channel — a fork gate, whose
            # output is described by routes / fork_to below instead.
            pass
        elif node.on_success is None:
            # An implicit self-publisher: name the kind, so the duplicate
            # message says WHICH node the author has to fix rather than
            # reporting only the node that contended with it.
            _record_description(published, f"{node.node_type} '{node.id}'")
        elif published not in sink_names:
            _record_description(published, f"node '{node.id}' on_success")
        if (
            node.on_error is not None
            and node.on_error != "discard"
            and node.on_error not in sink_names
            and node.on_error not in closer_names
        ):
            _record_description(node.on_error, f"node '{node.id}' on_error")
        if node.routes is not None:
            for route_label, target in node.routes.items():
                if target == _DISCARD_ROUTE_TARGET:
                    continue
                if target == _FORK_ROUTE_TARGET:
                    # Reserved fork-mode keyword, not a connection. The
                    # resolver applies the same carve-out; description
                    # tracking must mirror it (see same-node carve-out
                    # below).
                    continue
                if target in sink_names:
                    continue
                # Same-node carve-out: a gate with multiple route labels
                # mapping to the same target is idempotent, not a
                # duplicate. The resolver applies the same carve-out, so
                # description tracking must mirror it to keep error
                # messages aligned.
                resolver_owner = resolver.find_producer_for(target)
                if resolver_owner is not None and resolver_owner.producer_id == node.id and target in producer_desc:
                    continue
                _record_description(target, f"gate '{node.id}' route '{route_label}'")
        if node.fork_to is not None:
            for branch_name in node.fork_to:
                if branch_name in sink_names:
                    # Fork branches that terminate at sinks behave like
                    # direct-to-sink edges from the gate: the runtime
                    # contract walks from the sink back through the gate
                    # to the gate's upstream producer (matched in
                    # _walk_producer_entry_to_real_producer's fork-vs-sink
                    # branch). The resolver records the producer entry; no
                    # description is kept, because a sink is not a
                    # duplicate-producer participant.
                    continue
                _record_description(branch_name, f"gate '{node.id}' fork '{branch_name}'")

    # Surface duplicate-producer errors using the captured descriptions.
    for connection_name in sorted(resolver.duplicate_connections):
        first_desc = producer_desc[connection_name]
        # duplicate_descs may be missing if the duplicate was suppressed
        # by the same-node route carve-out; in that case the resolver
        # would not flag a duplicate either, so this branch is purely
        # defensive against future divergence.
        second_desc = duplicate_descs[connection_name][0]
        errors.append(
            _err(
                f"connection:{connection_name}",
                f"Duplicate producer for connection '{connection_name}': {first_desc} and {second_desc}.",
                "high",
                "duplicate_connection_producer",
            )
        )

    consumer_claims = _connection_consumer_claims(nodes)
    consumer_counts = Counter(connection_name for connection_name, _node_id, _desc in consumer_claims)
    duplicate_consumers = sorted(name for name, count in consumer_counts.items() if count > 1)
    for connection_name in duplicate_consumers:
        named = [f"{desc} ({node_id})" for name, node_id, desc in consumer_claims if name == connection_name]
        # Every consumer is named. At exactly two the message is the one
        # shipped before every consumer was named, byte for byte.
        listed = ", ".join(named[:-1]) + " and " + named[-1]
        errors.append(
            _err(
                f"connection:{connection_name}",
                f"Duplicate consumer for connection '{connection_name}': {listed}. Use a gate for fan-out.",
                "high",
                "duplicate_connection_consumer",
            )
        )

    internal_connection_names.update(connection_name for connection_name, _node_id, _desc in consumer_claims)
    # Runtime fork routing resolves coalesce branch names before sink names.
    # A branch identity that also names a sink would make composer preview treat
    # the branch as direct-to-sink while execution sends it to coalesce.
    internal_connection_names.update(barrier_branch_names)
    overlap = sorted(internal_connection_names & sink_names)
    if overlap:
        errors.append(
            _err(
                "pipeline",
                f"Connection names overlap with sink names: {overlap}. Connection names and sink names must be disjoint.",
                "high",
                "connection_sink_name_overlap",
            )
        )

    if errors:
        return tuple(errors), tuple(contract_warnings), ()

    def _walk_producer_entry_to_real_producer(
        producer: ProducerEntry,
        *,
        connection_name: str,
        warnings: list[ValidationEntry],
        fan_in_abstentions: list[ProducerEntry] | None = None,
    ) -> ProducerEntry | None:
        """Schema-specific walk-back with coalesce/fork warning emission.

        Differs from ``ProducerResolver.walk_to_real_producer`` in two ways: it
        traverses structural producers to emit skip-with-warning entries (the
        resolver returns or abstains silently), and it stops at a fan-in
        boundary whose branches it cannot resolve into one sound guarantee.
        Each fan-in kind now has a participation escape hatch — queue and
        row_union return the branch intersection, a union coalesce returns the
        builder's own merge — so the abstention is a statement about THIS
        composition rather than about the node kind.

        ``fan_in_abstentions``, when given, receives the queue or row_union
        entry the walk abstained at because its fan-in vote did not
        participate. The abstention is right for the sink direction, where the
        runtime defers to per-row enforcement. A NODE consumer's explicit
        required fields are not deferred: the runtime refuses that edge, so
        the node loop reads this to report it. A fan-in whose vote could not
        be parsed is not recorded; that arm owns its own rejection.
        """
        visited_connections: set[str] = set()
        current_producer = producer
        while True:
            if is_source_producer_id(current_producer.producer_id):
                return current_producer

            producer_node = resolver.get_node(current_producer.producer_id)
            if producer_node is None:
                return None
            if producer_node.node_type == "coalesce":
                # Engine parity (elspeth-ae83a6b60c), the third sibling of the
                # queue and row_union rules below: a coalesce's merged
                # guarantee is exactly what the DAG builder stamps on it, so
                # the contract check proceeds against the coalesce as producer
                # (the guarantee parsers resolve it through
                # ``_producer_entry_propagation_vote``). Abstaining here
                # unconditionally is what made every union-coalesce pipeline
                # validate green while the runtime build rejected it, with no
                # error for the authoring loop to repair against; the same
                # abstention survived for ``merge: nested`` until the vote
                # learned the runtime's strategy dispatch. A merge Composer
                # cannot mirror, and a non-participating vote, keep the honest
                # "not yet checked" warning — see
                # ``_mirrored_coalesce_merged_guarantees`` for the population.
                if _mirrored_coalesce_merged_guarantees(current_producer) is not None:
                    return current_producer
                warnings.append(
                    _warn(
                        f"node:{producer_node.id}",
                        f"Contract check skipped because connection '{connection_name}' is produced by coalesce node '{producer_node.id}'; runtime validator will check this edge.",
                        "medium",
                    )
                )
                return None
            if producer_node.node_type == "queue":
                # Engine parity (83a53388a / elspeth-5a372d3267): when every
                # fan-in arm participates, the queue's effective guarantee is
                # the arm intersection and the contract check proceeds against
                # the queue as producer (the guarantee parsers resolve it
                # through ``_producer_entry_propagation_vote``). The check
                # still never compares against a single arbitrary upstream
                # (elspeth-a5b86149d4) — the intersection is the fan-in-sound
                # aggregate. When any arm abstains the vote collapses to
                # abstention: for a sink the runtime defers to per-row
                # enforcement, and the skip warning stays the honest "not yet
                # checked" signal. A node consumer's explicit required fields
                # are not deferred; ``fan_in_abstentions`` carries the queue
                # to the node loop, which reports them.
                try:
                    queue_participates, _queue_fields = _producer_entry_propagation_vote(
                        current_producer,
                        visited_fan_in_ids=frozenset(),
                    )
                except ValueError:
                    # A fan-in ARM may sit later in ``nodes`` than the consumer
                    # being checked, so this vote can be the first parse of that
                    # arm's ``options["schema"]`` — ordinary recoverable external
                    # input, not a defect in our own code. Abstain exactly as the
                    # ``_mirrored_coalesce_merged_guarantees`` sibling already does
                    # rather than crashing /validate with an unhandled ValueError.
                    queue_participates = False
                else:
                    if not queue_participates and fan_in_abstentions is not None:
                        fan_in_abstentions.append(current_producer)
                if queue_participates:
                    return current_producer
                warnings.append(
                    _warn(
                        f"node:{producer_node.id}",
                        f"Contract check skipped because connection '{connection_name}' is produced by queue node '{producer_node.id}' with observed schema.",
                        "medium",
                    )
                )
                return None
            if producer_node.node_type == "row_union":
                # Engine parity (elspeth-41bcaa882e), sibling of the queue rule
                # above: when every branch participates, the union's effective
                # guarantee is the branch intersection and the contract check
                # proceeds against the row_union as producer (the guarantee
                # parsers resolve it through
                # ``_producer_entry_propagation_vote``). Unconditionally
                # skipping here let the composer author union-consumer
                # requirements the engine then deterministically rejected at
                # /validate (battery-2026-08-06 g08-s2/s3). When any branch
                # abstains the vote collapses to abstention: for a sink the
                # runtime defers to per-row enforcement, and the skip warning
                # stays the honest "not yet checked" signal. A node consumer's
                # explicit required fields are not deferred (see the queue
                # rule above).
                try:
                    union_participates, _union_fields = _producer_entry_propagation_vote(
                        current_producer,
                        visited_fan_in_ids=frozenset(),
                    )
                except ValueError:
                    # Same reason as the queue branch above and the
                    # ``_mirrored_coalesce_merged_guarantees`` sibling: a branch may
                    # sit later in ``nodes``, so this can be the first parse of
                    # its schema block. Abstain rather than crash /validate.
                    union_participates = False
                else:
                    if not union_participates and fan_in_abstentions is not None:
                        fan_in_abstentions.append(current_producer)
                if union_participates:
                    return current_producer
                warnings.append(
                    _warn(
                        f"node:{producer_node.id}",
                        f"Contract check skipped because connection '{connection_name}' is produced by "
                        f"row_union node '{producer_node.id}' with observed schema.",
                        "medium",
                    )
                )
                return None
            if producer_node.node_type != "gate":
                return current_producer
            if producer_node.fork_to is not None and connection_name not in sink_names:
                warnings.append(
                    _warn(
                        f"node:{producer_node.id}",
                        f"Contract check skipped because fork gate '{producer_node.id}' produces connection '{connection_name}'; branch-aware contract validation is out of scope for composer preview.",
                        "medium",
                    )
                )
                return None
            current_connection = producer_node.input
            if current_connection in visited_connections:
                warnings.append(
                    _warn(
                        f"connection:{connection_name}",
                        f"Contract check skipped for connection '{connection_name}' because producer walk-back encountered a routing loop.",
                        "medium",
                    )
                )
                return None
            visited_connections.add(current_connection)
            next_producer = resolver.find_producer_for(current_connection)
            if next_producer is None:
                return None
            current_producer = next_producer

    def _walk_to_real_producer(
        connection_name: str,
        *,
        warnings: list[ValidationEntry],
        fan_in_abstentions: list[ProducerEntry] | None = None,
    ) -> ProducerEntry | None:
        producer = resolver.find_producer_for(connection_name)
        if producer is None:
            return None
        return _walk_producer_entry_to_real_producer(
            producer,
            connection_name=connection_name,
            warnings=warnings,
            fan_in_abstentions=fan_in_abstentions,
        )

    def _producer_owner(producer: ProducerEntry) -> str:
        return producer.producer_id if is_source_producer_id(producer.producer_id) else f"node:{producer.producer_id}"

    def _producer_label(producer: ProducerEntry) -> str:
        if producer.plugin_name is not None:
            return producer.plugin_name
        return node_by_id[producer.producer_id].node_type

    def _known_pass_through_plugins() -> frozenset[str]:
        """Lazily compute the set of pass-through plugin names from the live registry.

        Re-derived per call rather than cached at module-load — a plugin
        registered after composer module import (dynamic packs, test fixture
        ordering) was previously invisible to the fail-closed path. Cardinality
        is bounded by the annotated-transform set (short, known at startup).

        Reads ``cls.passes_through_input`` directly — no ``getattr`` defensive
        default. After the Phase A annotation, ``BaseTransform`` supplies the
        field for every transform class; a missing attribute IS a framework
        bug and must crash here loudly, not be silently coerced to ``False``.
        """
        from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

        transforms = get_shared_plugin_manager().get_transforms()
        return frozenset(cls.name for cls in transforms if cls.passes_through_input)

    def _probe_transform_output_schema(plugin: str, node: NodeSpec) -> tuple[bool, SchemaConfig | None]:
        """Read ``plugin``'s output schema from the node's shared probe instance.

        The boolean distinguishes an expected construction failure from a
        successfully constructed plugin that abstains from an output schema.
        Genuine engine defects crash through. The instance belongs to
        ``probe_cache``, which closes it once when validate() returns.
        """
        try:
            transform = probe_cache.transform(plugin, node)
        except Exception as exc:
            if not _is_config_probe_exception(exc):
                raise
            return False, None
        return True, transform._output_schema_config

    def _probe_field_mapper_config(options: Mapping[str, Any]) -> FieldMapperConfig | None:
        """Parse ``options`` through the plugin's own config class, or abstain.

        Returns None for an expected draft/config failure — the config-parse
        rules own reporting those. Genuine engine defects crash through,
        matching ``_probe_transform_output_schema``'s tolerance exactly.
        """
        try:
            return FieldMapperConfig.from_dict(
                prepare_validation_probe_options(options, plugin="field_mapper"),
                plugin_name="field_mapper",
            )
        except Exception as exc:
            if not _is_config_probe_exception(exc):
                raise
            return None

    class _CollisionProbe(NamedTuple):
        declared_output_fields: frozenset[str]
        can_overwrite_input: bool

    def _probe_transform_collision_surface(plugin: str, node: NodeSpec) -> _CollisionProbe:
        """Read ``plugin``'s collision surface from the node's shared probe instance.

        Two facts, both only on a constructed instance: ``declared_output_fields``
        (the set the executor's collision preflight actually tests) and the
        ``can_overwrite_input_fields`` capability (whether the write path
        preserves the input row — ``passes_through_input`` /
        ``forwards_input_fields`` are instance-level on field_mapper and the
        explode transforms, so the class alone cannot answer). Both come from
        the one instance ``probe_cache`` holds for the node.

        Deliberately NOT served from ``_probe_transform_output_schema``:
        ``_output_schema_config.guaranteed_fields`` is a documented SUPERSET of
        ``declared_output_fields`` (the invariant asserted in the LLM transform's
        constructor), because guarantees also cover fields the transform merely
        passes through or renames from. Only ``declared_output_fields`` is the
        set the executor's collision preflight actually tests, so Rule D reads it
        directly — substituting guarantees would reject rename sources and
        pass-through fields the runtime never flags (elspeth-cfcd333f83).

        A construction failure abstains (empty set, gate disarmed): a draft node
        whose options do not yet build is owned by the existing config-validation
        paths, and Rule D must not turn an incomplete draft into a hard error.
        """
        try:
            transform = probe_cache.transform(plugin, node)
        except Exception as exc:
            if not _is_config_probe_exception(exc):
                raise
            return _CollisionProbe(frozenset(), False)
        return _CollisionProbe(
            transform.declared_output_fields,
            can_overwrite_input_fields(
                passes_through_input=transform.passes_through_input,
                forwards_input_fields=transform.forwards_input_fields,
            ),
        )

    class _DeclaredInputs(NamedTuple):
        fields: frozenset[str] = frozenset()
        string_fields: frozenset[str] = frozenset()
        numeric_fields: frozenset[str] = frozenset()
        batch_required: frozenset[str] = frozenset()
        expressions: frozenset[str] = frozenset()

    def _probe_transform_declared_inputs(plugin: str, node: NodeSpec) -> _DeclaredInputs:
        """Read input declarations from the node's shared probe instance.

        Both live only on a constructed instance (``keyword_filter`` sets its
        string-typed scan fields from ``fields``; the Azure document
        transforms from ``source_field``), and the one instance ``probe_cache``
        holds for the node answers both.

        Input-side twin of ``_probe_transform_collision_surface``. Six
        transform configs compute this as a property over their own options
        (web_scrape's ``url_field``, blob_fetch's ``url_field``,
        blob_csv_expand's ``blob_ref_field`` — which DEFAULTS to ``blob_ref``,
        so the set is non-empty even when the author wrote no option at all —
        textract's ``key_field`` plus optionally ``bucket_field``/
        ``version_field``, azure document_intelligence's ``source_field``, and
        rag's ``query_field``). None of those names reach the raw
        ``required_input_fields`` option or the ``schema:`` block, so reading
        the config surfaces alone misses every one of them; only a constructed
        instance knows (elspeth-ada5a60249).

        A construction failure abstains with the empty set, for the same reason
        the output probe does: a draft node whose options do not yet build is
        owned by the existing config-validation paths, and this rule must not
        turn an incomplete draft into a hard error.
        """
        batch = node_type_nests_contract_options(node.node_type)
        if batch and "options" in node.options:
            try:
                options, _ = get_aggregation_contract_options(node.options, owner=node.id)
            except ValueError:
                return _DeclaredInputs()
            node = replace(node, options=options)
        try:
            transform = probe_cache.transform(plugin, node)
        except Exception as exc:
            if not _is_config_probe_exception(exc):
                raise
            return _DeclaredInputs()
        return _DeclaredInputs(
            transform.declared_input_fields,
            transform.declared_string_input_fields,
            transform.declared_numeric_input_fields,
            cast("BatchTransformProtocol", transform).schema_required_input_fields() if batch and transform.is_batch_aware else frozenset(),
            cast("ValueTransform", transform).mandatory_row_fields() if plugin == "value_transform" else frozenset(),
        )

    def _probe_consumer_model_required(node: NodeSpec, declared_required: frozenset[str]) -> frozenset[str]:
        """Narrow ``declared_required`` to what the node's constructed input model requires.

        The runtime Phase-2 check (``check_compatibility``) reads the
        consumer's constructed ``input_schema`` and demands only the fields
        that model marks required. For a transform, aggregation or collector
        that model is ``BaseTransform.input_schema``, which demotes to optional
        every declared field the transform CREATES and does not read
        (``demoted_input_fields``, elspeth-d6eeb3a71d): field_mapper's
        ``{Name: Name}`` or ``{name: Name}`` with a required ``Name: str``
        writes ``Name``, so no input row is asked for it. Reading the same
        model keeps the composer on that one authority instead of the raw
        ``schema:`` block, which cannot see the demotion (P1 review r3 F1).
        Only a field the model carries AND marks optional is dropped — a
        plugin whose input model is not built from the node's ``schema:``
        block keeps the raw declaration, as before.

        A construction failure abstains to the raw declaration (the node's
        config-validation paths own a draft that does not build), which keeps
        the composer's pre-existing refusal rather than inventing an
        acceptance.
        """
        if not declared_required or node.plugin is None or node.node_type not in {"transform", "aggregation", "collector"}:
            return declared_required
        try:
            transform = probe_cache.transform(node.plugin, node)
        except DeferredBlobContractProbe:
            # The constructed model would demote every declared field the node
            # CREATES; without the file only the names its config shape fixes
            # are known to be created, and only those are dropped. Everything
            # else keeps the raw declaration.
            created = deferred_created_fields(node.plugin, deep_thaw(node.options))
            return declared_required if created is None else declared_required - created
        except Exception as exc:
            if not _is_config_probe_exception(exc):
                raise
            return declared_required
        model_fields = transform.input_schema.model_fields
        return frozenset(name for name in declared_required if name not in model_fields or model_fields[name].is_required())

    def _string_input_field_type_conflict(
        producer: ProducerEntry,
        node: NodeSpec,
        declared_string_input: frozenset[str],
    ) -> ValidationEntry | None:
        """Mirror ``validate_transform_string_typed_input_fields`` for a typed-source producer.

        A transform that names explicit scan fields (``keyword_filter``
        ``fields``, document-intelligence ``source_field``) fails closed on the
        first non-string value, so a producer that provably types one of them
        non-string quarantines every row. The runtime checks EVERY live
        predecessor's output schema config; Stage 1 checks the typed-SOURCE
        producer only (the same gate as ``_edge_field_type_conflict``), because
        a transform producer's runtime output config may be computed rather
        than its raw ``schema:`` block and a raw-block comparison there would
        risk a false red. That narrower reach is a documented abstention, not
        parity (elspeth-2ed41f0a4a).
        """
        try:
            producer_schema_config = get_raw_schema_config(producer.options, owner=_producer_owner(producer))
        except ValueError:
            return None
        if producer_schema_config is None or producer_schema_config.fields is None:
            return None
        mismatches = sorted(
            (field.name, field.field_type)
            for field in producer_schema_config.fields
            if field.name in declared_string_input and field.field_type not in ("str", "any")
        )
        if not mismatches:
            return None
        described = ", ".join(f"'{name}' is declared {field_type}" for name, field_type in mismatches)
        return _err(
            f"node:{node.id}",
            f"Transform '{node.plugin}' (node '{node.id}') scans input fields that must be text, but its upstream "
            f"'{producer.producer_id}' declares them non-string: {described}. Point the scan option at a text column, "
            "or declare the field as 'str' in the upstream schema if the values are genuinely text.",
            "high",
            "transform_string_input_field_type_incompatible",
        )

    # One vote per producer per walk (elspeth-e5a38115a6). The pass-through
    # vote below recurses upstream through _connection_propagation_vote, and
    # each hop used to construct that producer's transform afresh, so a chain
    # of n pass-through transforms re-derived edge k's k upstream votes:
    # n(n+1)/2 constructions per validate (820 at n=40), on every import,
    # seed and review-debt check. The memo lives and dies with THIS
    # _check_schema_contracts call, so it is cached against exactly the
    # sources/nodes/outputs the walk reads and never outlives them. The key
    # is exact: a producer id names one resolver entry (ProducerEntry is
    # built only by ProducerResolver.build, one per node or source), and the
    # cycle-guard set is part of the key because a revisited fan-in votes
    # abstention. The warning/probe-failed side effects were already
    # set-deduped per producer, so a memoized call emits what a repeat
    # call would have: nothing.
    _producer_vote_memo: dict[tuple[str, str | None, frozenset[str]], tuple[bool, frozenset[str]]] = {}

    def _effective_producer_vote(
        producer: ProducerEntry,
        *,
        visited_fan_in_ids: frozenset[str] = frozenset(),
    ) -> tuple[bool, frozenset[str]]:
        """Return (participates, guarantees) for preview propagation, memoized per walk.

        See ``_effective_producer_vote_uncached`` for the vote itself.
        """
        key = (producer.producer_id, producer.plugin_name, visited_fan_in_ids)
        if key in _producer_vote_memo:
            return _producer_vote_memo[key]
        vote = _effective_producer_vote_uncached(producer, visited_fan_in_ids=visited_fan_in_ids)
        _producer_vote_memo[key] = vote
        return vote

    def _effective_producer_vote_uncached(
        producer: ProducerEntry,
        *,
        visited_fan_in_ids: frozenset[str] = frozenset(),
    ) -> tuple[bool, frozenset[str]]:
        """Return (participates, guarantees) for preview propagation.

        Raw schema blocks are the baseline. For transform/aggregation nodes,
        prefer the plugin's computed output contract when construction succeeds;
        this keeps composer preview aligned with runtime for shape-changing
        producers like field_mapper/json_explode without turning incomplete
        draft configs into hard Stage 1 errors.

        Pass-through parity (ADR-007): for a transform whose plugin class is
        annotated ``passes_through_input=True``, the composer preview must
        mirror the runtime propagation — intersect the effective guarantees
        of upstream producers with the transform's own declared output. If
        the constructor probe fails for a *known* pass-through plugin, the
        composer fails closed (returns ``frozenset()``) so Stage 1 rejects
        the pipeline rather than silently serving a permissive preview that
        would diverge from runtime rejection.
        """
        raw_schema = get_raw_schema_config(
            producer.options,
            owner=_producer_owner(producer),
        )
        raw_guaranteed = get_raw_producer_guaranteed_fields(
            producer.plugin_name,
            producer.options,
            owner=_producer_owner(producer),
        )
        raw_participates = raw_schema is not None and raw_schema.participates_in_propagation
        if not raw_participates and raw_guaranteed:
            # Text-source heuristics can synthesize guarantees even when the
            # observed-mode schema itself abstains.
            raw_participates = True

        if is_source_producer_id(producer.producer_id):
            return raw_participates, raw_guaranteed

        producer_node = node_by_id[producer.producer_id]
        if producer_node.node_type not in {"transform", "aggregation"} or producer_node.plugin is None:
            return raw_participates, raw_guaranteed

        is_known_pass_through = producer_node.plugin in _known_pass_through_plugins()

        try:
            transform = probe_cache.transform(producer_node.plugin, producer_node)
            is_pass_through_instance = transform.passes_through_input
            output_schema_config = transform._output_schema_config
        except Exception as exc:
            if not _is_config_probe_exception(exc):
                raise
            if isinstance(exc, DeferredBlobContractProbe):
                # The node's contract is checked before the run starts, once
                # its file is read; the notice is emitted once per node at the
                # end of this walk (``_deferred_contract_notice``). Unknown
                # content proves nothing the node ADDS: its own authored
                # guaranteed_fields are never promoted to a verified contract.
                # A known pass-through still forwards its input, so it votes
                # with exactly the guarantees it inherits (and abstains when
                # its upstream abstains). Any other plugin abstains wholly:
                # its output is its own, and none of it is known.
                if not is_known_pass_through:
                    return False, frozenset()
                inherited_participates, inherited_fields = _connection_propagation_vote(
                    producer_node.input,
                    visited_fan_in_ids=visited_fan_in_ids,
                )
                return inherited_participates, inherited_fields if inherited_participates else frozenset()
            # Keep Stage 1 tolerant of partially configured draft nodes for
            # non-pass-through transforms — constructor-time errors must not
            # crash preview/export endpoints. For known pass-through plugins
            # we fail closed instead, because returning the raw (more permissive)
            # guarantees would let the composer accept pipelines the runtime
            # would reject.
            #
            # REDACTED: ``str(exc)`` from plugin constructors can carry
            # plugin option values (API URLs, file paths, DSN fragments,
            # occasionally secrets if an option is mis-typed into a connection
            # string), file system paths from credential-file readers, and
            # arbitrary library text routed from third-party validators. The
            # preview response surfaces these warnings directly to the
            # composer UI, where they render into an unauthenticated-
            # reachable error payload (preview is open to any logged-in
            # session owner, not just operators with secret-read grants).
            # Class name only — the triage signal ("something about this
            # plugin's config is wrong") is preserved; detailed diagnosis
            # belongs in server logs, not the UI warning list.
            #
            # The one exception: the plugin's template size, nesting or
            # number-literal refusal. Its sentence names the template's
            # position and quotes none of its text, and with many llm steps
            # the user needs the step, so it is an error naming the step.
            template_refusal = _inline_prompt_template_refusal(producer_node)
            if producer.producer_id not in contract_probe_failed_producers and template_refusal is not None:
                contract_probe_failed_producers.add(producer.producer_id)
                errors.append(_err(f"node:{producer.producer_id}", template_refusal, "high", "plugin_options_invalid"))
            elif producer.producer_id not in contract_probe_failed_producers:
                contract_probe_failed_producers.add(producer.producer_id)
                if is_known_pass_through:
                    contract_warnings.append(
                        _warn(
                            f"node:{producer.producer_id}",
                            f"Computed contract probe for node '{producer.producer_id}' failed during preview "
                            f"({type(exc).__name__}); pass-through output guarantees could not be established. "
                            "Check this node's plugin options and run execution validation for an authoritative result.",
                            "high",
                            "contract_probe_failed",
                        )
                    )
                else:
                    contract_warnings.append(
                        _warn(
                            f"node:{producer.producer_id}",
                            f"Computed contract probe for node '{producer.producer_id}' failed during preview "
                            f"({type(exc).__name__}); falling back to raw schema declarations.",
                            "medium",
                        )
                    )
            if is_known_pass_through:
                return True, frozenset()
            return raw_participates, raw_guaranteed

        forwards_input = transform.forwards_input_fields
        forwards_through_open_contract = forwards_input and (output_schema_config is None or output_schema_config.allows_extra_fields)
        if is_pass_through_instance or forwards_through_open_contract:
            base = output_schema_config.get_effective_guaranteed_fields() if output_schema_config is not None else frozenset()
            inherited_participates, inherited_fields = _connection_propagation_vote(
                producer_node.input,
                visited_fan_in_ids=visited_fan_in_ids,
            )
            removals = frozenset() if is_pass_through_instance else transform.removed_input_fields
            # ADR-009 §Clause 1: share the aggregation rule with graph.py.
            # Composer's producer-graph is single-upstream at this level
            # (coalesce absorbs fan-in via pre-computed output), so we pass a
            # one-element predecessor_guarantees list to compose_propagation.
            # An abstaining predecessor contributes None (skipped), not an
            # explicit empty set — same distinction the runtime walker makes.
            own_participates = output_schema_config.participates_in_propagation if output_schema_config is not None else raw_participates
            # Mirror walk_effective_guarantee_vote: a pass-through inherits
            # participation from its predecessors — own vote OR any upstream
            # vote. Dropping the inherited flag would let an own-abstaining
            # pass-through downstream of a participating producer read as
            # abstained here while the runtime marks it participated (and
            # validate_sink_required_fields rejects accordingly).
            return (
                own_participates or inherited_participates,
                compose_propagation(base, [inherited_fields - removals if inherited_participates else None]),
            )

        if output_schema_config is None:
            return raw_participates, raw_guaranteed

        base = output_schema_config.get_effective_guaranteed_fields()
        return output_schema_config.participates_in_propagation, base

    def _effective_producer_guarantees(producer: ProducerEntry) -> frozenset[str]:
        """Return the producer guarantees Stage 1 should compare."""
        _participates, guarantees = _effective_producer_vote(producer)
        return guarantees

    def _parse_producer_raw_schema(
        producer: ProducerEntry,
    ) -> tuple[SchemaConfig | None, ValidationEntry | None]:
        """Lazy ``contract_config_invalid`` parser for a producer's declared schema.

        Honours the nested contract-options alias for the kinds in
        ``NESTED_CONTRACT_OPTIONS_NODE_TYPES`` and, like the ``_parse_*``
        family below, converts the parser's ValueError into an explicit
        ``(None, ValidationEntry)`` result. ``(None, None)`` means the
        producer declares no schema block at all.
        """
        contract_options = producer.options
        contract_owner = _producer_owner(producer)
        try:
            if not is_source_producer_id(producer.producer_id):
                producer_node = node_by_id[producer.producer_id]
                if node_type_nests_contract_options(producer_node.node_type):
                    contract_options, contract_owner = get_aggregation_contract_options(
                        producer.options,
                        owner=f"node:{producer.producer_id}",
                    )
            return get_raw_schema_config(contract_options, owner=contract_owner), None
        except ValueError as exc:
            return None, _err(_producer_owner(producer), f"Invalid contract config: {exc}", "high", "contract_config_invalid")

    def _known_producer_schema_config(producer: ProducerEntry) -> SchemaConfig | None:
        """Return the runtime producer schema when Composer can prove it.

        The DAG builder assigns each transform/aggregation its computed output
        ``SchemaConfig`` and falls back to the raw declaration only when the
        plugin has no computed output contract. Draft config/probe failures
        abstain: a declaration that does not parse is reported as
        ``contract_config_invalid`` against the same owner by the eager
        syntax sweep at the end of this function, and a plugin that does not
        construct is rejected by its own probe path.
        """
        raw_schema, parse_error = _parse_producer_raw_schema(producer)
        if parse_error is not None:
            return None

        if is_source_producer_id(producer.producer_id):
            schema_config = raw_schema
        else:
            producer_node = node_by_id[producer.producer_id]
            if producer_node.node_type not in {"transform", "aggregation"} or producer_node.plugin is None:
                return None
            constructed, computed_schema = _probe_transform_output_schema(producer_node.plugin, producer_node)
            if not constructed:
                return None
            schema_config = computed_schema or raw_schema

        if schema_config is None:
            return None
        return schema_config

    def _known_connection_schema_mode(
        connection_name: str,
        *,
        visited: frozenset[str] = frozenset(),
    ) -> Literal["observed", "explicit"] | None:
        """Resolve a branch connection's mode through structural producers.

        Derived from :func:`_known_connection_schema_config` rather than
        walking the producer graph a second time. The union-coalesce checks
        rely on the two answers describing the same branch set: the mode-mixed
        entry short-circuits the type check, which is only sound while
        "resolves to an explicit mode" and "resolves to a typed schema config"
        cannot disagree. Deriving makes that structural instead of a convention
        two hand-maintained traversals would have to keep in lockstep.
        """
        schema_config = _known_connection_schema_config(connection_name, visited=visited)
        if schema_config is None:
            return None
        if schema_config.is_observed:
            return "observed"
        return "explicit" if schema_config.fields is not None else None

    def _known_connection_schema_config(
        connection_name: str,
        *,
        visited: frozenset[str] = frozenset(),
    ) -> SchemaConfig | None:
        """Resolve a branch's known schema through structural producers."""
        if connection_name in visited:
            return None
        producer = resolver.find_producer_for(connection_name)
        if producer is None:
            return None
        if is_source_producer_id(producer.producer_id):
            return _known_producer_schema_config(producer)

        producer_node = node_by_id[producer.producer_id]
        if producer_node.node_type == "gate":
            return _known_connection_schema_config(
                producer_node.input,
                visited=visited | {connection_name},
            )
        if producer_node.node_type in ("queue", "row_union"):
            return SchemaConfig(mode="observed", fields=None)
        if producer_node.node_type == "coalesce":
            return None
        return _known_producer_schema_config(producer)

    # Runtime rejects a union coalesce whose known branch schemas mix observed
    # and explicit modes. Composer has enough information to mirror that rule
    # for sources, gates, queues, transforms, and aggregations. Unresolved
    # branches are omitted: one known mode plus unknowns abstains, while an
    # observed/explicit conflict already proven by known branches still rejects.
    # (coalesce id, require_all, ordered (branch name, branch connection) pairs)
    certain_conflict_candidates: list[tuple[str, bool, tuple[tuple[str, str], ...]]] = []
    for coalesce_node in nodes:
        if coalesce_node.node_type != "coalesce" or coalesce_node.merge != "union" or not coalesce_node.branches:
            continue
        branch_modes: dict[str, Literal["observed", "explicit"]] = {}
        for branch_name, branch_connection in zip(
            _coalesce_branch_names(coalesce_node.branches),
            _coalesce_branch_connections(coalesce_node.branches),
            strict=True,
        ):
            mode = _known_connection_schema_mode(branch_connection)
            if mode is None:
                continue
            branch_modes[branch_name] = mode

        observed_branches = sorted(branch for branch, mode in branch_modes.items() if mode == "observed")
        explicit_branches = sorted(branch for branch, mode in branch_modes.items() if mode == "explicit")
        if observed_branches and explicit_branches:
            errors.append(
                _err(
                    f"node:{coalesce_node.id}",
                    f"Coalesce '{coalesce_node.id}' has mixed observed/explicit schemas, which union merge does not allow. "
                    f"Observed branches: {observed_branches}; explicit branches: {explicit_branches}. "
                    "Ensure every branch uses an explicit schema with compatible fields, or every branch uses an observed schema.",
                    "high",
                    "coalesce_schema_mode_mixed",
                )
            )
            # Report the mode conflict alone, mirroring the runtime's ordering
            # (``merge_union_fields`` raises on mode before it builds any typed
            # field set). The tradeoff is deliberate rather than free: a node
            # carrying both defects now costs two repair round-trips. It is
            # taken because a type entry here is only conditionally real —
            # under the "make every branch observed" repair the observed
            # branches stop contributing typed fields and the conflict
            # disappears, so reporting it would send the loop after a target
            # that one of the two valid repairs deletes.
            continue

        # Runtime merges the typed branch fields through the canonical union
        # algorithm and rejects a shared field whose branches declare different
        # types. Composer resolves the same computed producer schemas, so it
        # mirrors that rule here rather than leaving the whole class to the DAG
        # build: a mutation that reports is_valid=true gives the compose loop no
        # reason to repair, which is how battery round-6 g03 handed back a
        # type-incompatible union merge believing it was done
        # (elspeth-85f3cc3022). Non-contributing branches are excluded exactly
        # as ``merge_union_fields`` excludes them.
        branch_typed_fields: dict[str, list[tuple[str, Hashable, bool, bool]]] = {}
        for branch_name, branch_connection in zip(
            _coalesce_branch_names(coalesce_node.branches),
            _coalesce_branch_connections(coalesce_node.branches),
            strict=True,
        ):
            schema_config = _known_connection_schema_config(branch_connection)
            if schema_config is None or schema_config.is_observed or schema_config.fields is None:
                continue
            branch_typed_fields[branch_name] = [
                (field.name, field.field_type, field.required, field.nullable) for field in schema_config.fields
            ]
        # ``require_all`` is derived from the policy alone, where the runtime
        # uses ``CoalesceSettings.has_all_branch_semantics`` — which is ALSO
        # true for a quorum whose count equals the branch count. The two cannot
        # disagree here: a composer NodeSpec has no ``quorum_count`` field
        # (``yaml_importer`` lists it unsupported) while the runtime makes it
        # mandatory for quorum, so the diverging case is unreachable from this
        # surface. Independently, the conflict raises before either this flag or
        # ``collision_policy`` is read, and the merged flags are discarded here.
        # Both hold today; the first is the one that would still hold if a
        # future caller consumed the returned flags.
        try:
            if len(branch_typed_fields) >= 2:
                merge_union_field_flags(
                    branch_typed_fields,
                    require_all=coalesce_node.policy == "require_all",
                    branch_order=_coalesce_branch_names(coalesce_node.branches),
                )
        except UnionTypeConflictError as conflict:
            errors.append(
                _err(
                    f"node:{coalesce_node.id}",
                    f"Coalesce '{coalesce_node.id}' receives incompatible types for field '{conflict.field}' in union merge: "
                    f"branch '{conflict.branch_a}' has {conflict.type_a!r}, branch '{conflict.branch_b}' has {conflict.type_b!r}. "
                    "Union merge requires one compatible actual type for a shared field on every branch; any is a type, not a wildcard. "
                    "Align the branch outputs or give a rewritten value a distinct name. A declaration does not convert values.",
                    "high",
                    "coalesce_union_type_incompatible",
                    coalesce_union_type=CoalesceUnionTypeDetail(
                        field=conflict.field,
                        branch_a=conflict.branch_a,
                        type_a=str(conflict.type_a),
                        branch_b=conflict.branch_b,
                        type_b=str(conflict.type_b),
                    ),
                )
            )
            # The runtime's typed-schema merge raises before the certain-
            # conflict check below runs; report this coalesce's type defect once.
            continue

        # Every schema mode, the all-observed case included: the certain-
        # conflict check runs further down, once the union-merge type walk it
        # needs (``_resolved_producer_field_type``) is defined.
        certain_conflict_candidates.append(
            (
                coalesce_node.id,
                coalesce_node.policy == "require_all",
                tuple(
                    zip(
                        _coalesce_branch_names(coalesce_node.branches),
                        _coalesce_branch_connections(coalesce_node.branches),
                        strict=True,
                    )
                ),
            )
        )

    # row_union publishes every branch row unchanged into one long-format
    # stream. Exact fixed/fixed schemas need full mutual compatibility.
    # Flexible declarations allow undeclared fields, so only conflicting types
    # on fields both branches explicitly declare are provable. Observed/unknown
    # branches abstain, but cannot hide a conflict between known declarations.
    from itertools import combinations

    from elspeth.core.dag.schema_validation import row_union_schema_configs_compatible

    for row_union_node in nodes:
        if row_union_node.node_type != "row_union" or not row_union_node.branches:
            continue
        explicit_branch_schemas: list[tuple[str, SchemaConfig]] = []
        for branch_name, branch_connection in zip(
            _coalesce_branch_names(row_union_node.branches),
            _coalesce_branch_connections(row_union_node.branches),
            strict=True,
        ):
            schema_config = _known_connection_schema_config(branch_connection)
            if schema_config is None or schema_config.is_observed or schema_config.fields is None:
                continue
            explicit_branch_schemas.append((branch_name, schema_config))
        if len(explicit_branch_schemas) < 2:
            continue
        for (first_branch, first_schema), (other_branch, other_schema) in combinations(explicit_branch_schemas, 2):
            compatible, conflicting_fields, error_msg = row_union_schema_configs_compatible(first_schema, other_schema)
            if compatible:
                continue
            branch_details = tuple(
                _row_union_branch_schema_detail(branch_name, schema_config)
                for branch_name, schema_config in (
                    (first_branch, first_schema),
                    (other_branch, other_schema),
                )
            )
            errors.append(
                _err(
                    f"node:{row_union_node.id}",
                    f"row_union '{row_union_node.id}' has incompatible branch schemas for its long-format stream: "
                    f"branch '{first_branch}' and branch '{other_branch}'; "
                    f"conflicting fields {list(conflicting_fields)}. {error_msg}",
                    "high",
                    "row_union_schema_incompatible",
                    row_union_schema=RowUnionSchemaDetail(
                        branches=branch_details,
                        conflicting_fields=conflicting_fields,
                    ),
                )
            )
            break

    def _connection_propagation_vote(
        connection_name: str,
        *,
        visited_fan_in_ids: frozenset[str] = frozenset(),
    ) -> tuple[bool, frozenset[str]]:
        """Resolve a connection's propagation vote across structural nodes.

        Unlike ``_walk_to_real_producer()``, this helper is only used for
        pass-through inheritance and therefore follows structural fan-out/fan-in
        nodes instead of treating them as preview-stopping boundaries.

        Per ADR-009 §Clause 1, the aggregation rule (``compose_propagation``)
        and the participation predicate (``SchemaConfig.participates_in_propagation``)
        are shared with the runtime walker (``core/dag/guarantees.py``). The
        traversal logic remains separate — the composer walks a producer-graph
        (L3, connection-by-connection) while the runtime walks the DAG (L1,
        multi-predecessor). The two views legitimately differ; unifying
        traversal would pollute layers without eliminating duplication.
        """
        producer = resolver.find_producer_for(connection_name)
        if producer is None:
            return False, frozenset()
        return _producer_entry_propagation_vote(producer, visited_fan_in_ids=visited_fan_in_ids)

    _structural_vote_memo: dict[str, tuple[bool, frozenset[str]]] = {}

    def _producer_entry_propagation_vote(
        producer: ProducerEntry,
        *,
        visited_fan_in_ids: frozenset[str],
    ) -> tuple[bool, frozenset[str]]:
        """Return one producer's structural vote, memoized for this validation walk."""
        if producer.producer_id in visited_fan_in_ids:
            return False, frozenset()
        if producer.producer_id in _structural_vote_memo:
            return _structural_vote_memo[producer.producer_id]
        vote = _producer_entry_propagation_vote_uncached(
            producer,
            visited_fan_in_ids=visited_fan_in_ids | {producer.producer_id},
        )
        _structural_vote_memo[producer.producer_id] = vote
        return vote

    def _producer_entry_propagation_vote_uncached(
        producer: ProducerEntry,
        *,
        visited_fan_in_ids: frozenset[str],
    ) -> tuple[bool, frozenset[str]]:
        """Structural dispatch for one producer entry's propagation vote.

        Factored out of ``_connection_propagation_vote`` because queue fan-in
        arms are several producers publishing the SAME connection (the queue
        id), so an arm's vote must be resolved per-entry, not per-connection.

        ``visited_fan_in_ids`` is the historical name for the active producer
        path. It terminates routing loops through every producer kind
        — drafts are not DAG-checked at Stage 1, so a composition can route a
        barrier's own output back into one of its branches, and a revisited
        barrier votes conservative abstention instead of recursing unboundedly
        into a /validate 500. All three fan-in kinds share ONE set because node
        ids are unique across kinds, so a kind can only ever turn back its own
        revisit; the guard therefore fires on cycles alone and never abstains
        on an acyclic diamond. Sibling branches each recurse with their own
        ``| {id}`` value, so they cannot mask each other.
        """
        if is_source_producer_id(producer.producer_id):
            return _effective_producer_vote(producer, visited_fan_in_ids=visited_fan_in_ids)

        producer_node = node_by_id[producer.producer_id]
        if producer_node.node_type == "gate":
            return _connection_propagation_vote(producer_node.input, visited_fan_in_ids=visited_fan_in_ids)

        if producer_node.node_type == "queue":
            # Engine parity (83a53388a / elspeth-5a372d3267, mirrored here for
            # elspeth-3619b8774f): the queue is the sanctioned fan-in point,
            # so the walk aggregates arms with fan-in-sound semantics —
            # intersection when every arm participates, total abstention when
            # any arm abstains. ``compose_propagation``'s abstainer-skip is
            # deliberately NOT reused: it is sound only for same-row
            # pass-throughs, and queue rows arrive from exactly one arm, so
            # promoting a single arm's guarantee to the interleaved stream
            # would over-claim — the elspeth-a5b86149d4 hazard this branch
            # previously abstained over entirely.
            arm_entries = resolver.queue_predecessors(producer_node.id)
            if not arm_entries:
                return False, frozenset()
            arm_votes = [
                _producer_entry_propagation_vote(arm, visited_fan_in_ids=visited_fan_in_ids | {producer_node.id}) for arm in arm_entries
            ]
            if all(arm_participates for arm_participates, _ in arm_votes):
                return True, frozenset.intersection(*[arm_fields for _, arm_fields in arm_votes])
            return False, frozenset()

        if producer_node.node_type == "row_union":
            # Engine parity (elspeth-41bcaa882e, mirroring the queue rule
            # above): row_union releases every branch payload unchanged as one
            # long-format stream, so a field is guaranteed on the stream only
            # when EVERY branch vouches for it — intersection when all
            # branches participate, total abstention when any abstains. It
            # still must not invent guarantees from a SINGLE branch:
            # released rows arrive from exactly one branch, so
            # ``compose_propagation``'s abstainer-skip would over-claim.
            branch_connections = _coalesce_branch_connections(producer_node.branches)
            if not branch_connections:
                return False, frozenset()
            branch_votes = [
                _connection_propagation_vote(connection, visited_fan_in_ids=visited_fan_in_ids | {producer_node.id})
                for connection in branch_connections
            ]
            if all(branch_participates for branch_participates, _ in branch_votes):
                return True, frozenset.intersection(*[branch_fields for _, branch_fields in branch_votes])
            return False, frozenset()

        if producer_node.node_type == "coalesce":
            if not producer_node.branches:
                return False, frozenset()

            branch_names = _coalesce_branch_names(producer_node.branches)
            # ``require_all`` derives from the policy alone, where the runtime
            # uses ``CoalesceSettings.has_all_branch_semantics`` — ALSO true for
            # a quorum whose count equals the branch count. The diverging case is
            # unreachable from this surface for the reason already recorded at
            # the ``merge_union_field_flags`` call site above: a composer
            # ``NodeSpec`` carries no ``quorum_count``, and the validation pass
            # rejects ``policy: quorum`` outright
            # (``coalesce_policy_quorum_unsupported``).
            require_all = producer_node.policy == "require_all"

            # Strategy dispatch, mirroring ``merge_coalesce_schema``. A merge
            # Composer cannot mirror ABSTAINS here rather than falling through
            # to the union arm below, so this vote and
            # ``_mirrored_coalesce_merged_guarantees`` read ONE predicate and
            # cannot give two answers to the same question.
            #
            # ``select`` is that population: it forwards ONE branch's raw schema
            # keyed by a ``select_branch`` a composer ``NodeSpec`` cannot carry
            # (``select_branch`` is on ``yaml_importer``'s
            # ``_UNSUPPORTED_COALESCE_FIELDS`` and nothing under
            # ``web/composer/`` reads it from ``node.options``), so there is
            # nothing to mirror and no honest answer but abstention.
            #
            # Falling through to the union arm was WRONG even though the node is
            # separately rejected at authoring
            # (``coalesce_merge_select_unsupported``). A select coalesce is still
            # REACHED by this walk as a BRANCH of another coalesce, and there it
            # contributed the union of ALL its branches where the runtime
            # forwards exactly ONE — an over-claim whenever the branches differ,
            # the same polarity as the nested defect one layer down. It gates no
            # acceptance today only because authoring refuses the node; the day
            # ``select`` is legalised, that fall-through would have been a live
            # false accept. Abstention is correct by construction instead.
            if producer_node.merge not in _MIRRORED_COALESCE_MERGES:
                return False, frozenset()

            if producer_node.merge == "nested":
                # A nested merge does NOT publish the branches' inner fields:
                # the runtime's own ``merge_coalesce_schema`` keys the merged
                # schema BY BRANCH NAME, so the guarantee set is a pure function
                # of the declared branch names and ``require_all`` and never
                # reads a branch's guarantees at all. That is why this dispatches
                # BEFORE the per-branch vote below — the walk is dead work here,
                # and the union merge's abstention rule (an abstaining branch
                # under a non-require_all policy abstains the whole vote) would
                # under-report the branch-name set.
                #
                # Running the union arm on a nested merge claimed the branches'
                # inner fields, so Stage 1 validated GREEN a pipeline the DAG
                # builder rejects at construction with ``EdgeContractError`` —
                # a green preview leaves the authoring loop no error to repair
                # against (sibling of elspeth-ae83a6b60c, opposite polarity:
                # that one abstained, this one over-claimed).
                nested_schema = merge_coalesce_schema(
                    {branch: SchemaConfig(mode="observed", fields=None) for branch in branch_names},
                    merge_strategy="nested",
                    require_all=require_all,
                    branch_order=branch_names,
                    coalesce_id=producer_node.id,
                )
                return True, nested_schema.get_effective_guaranteed_fields()

            branch_schemas: dict[str, SchemaConfig] = {}
            for branch_name, branch_connection in zip(
                branch_names,
                _coalesce_branch_connections(producer_node.branches),
                strict=True,
            ):
                branch_participates, branch_guarantees = _connection_propagation_vote(
                    branch_connection,
                    visited_fan_in_ids=visited_fan_in_ids | {producer_node.id},
                )
                # EVERY branch enters, an abstainer as a schema without
                # guarantees, exactly as the DAG builder builds its
                # ``guarantee_branch_schemas``: ``merge_guaranteed_fields``
                # skips it under require_all and abstains on it under every
                # other policy (a merged row can be that branch alone), so
                # this vote and the runtime's read one rule (R2 fix round 1).
                branch_schemas[branch_name] = SchemaConfig(
                    mode="observed",
                    fields=None,
                    guaranteed_fields=tuple(sorted(branch_guarantees)) if branch_participates else None,
                )

            merged = merge_guaranteed_fields(
                branch_schemas,
                require_all=require_all,
            )
            # None is the abstention channel ``merge_guaranteed_fields``
            # documents (no branch vouches, or a non-require_all policy with an
            # abstaining branch); () is a participating empty merge. Flattening
            # None into frozenset() would make the three consumers of
            # ``_mirrored_coalesce_merged_guarantees`` adjudicate the coalesce
            # as a zero-guarantee producer and false-reject a downstream sink.
            if merged is None:
                return False, frozenset()
            return True, frozenset(merged)

        return _effective_producer_vote(producer, visited_fan_in_ids=visited_fan_in_ids)

    # The fields deferring nodes could add, resolved along exactly the paths
    # the vote walks (pass-throughs, gates, fan-ins), memoized per producer
    # for this walk like the structural vote. Kept beside the vote, never in
    # it: a possible addition is not a guarantee and reaches no edge contract.
    _possible_additions_memo: dict[str, _PossibleAdditions] = {}
    # Only a marker can defer a probe, so a graph without one has nothing to
    # walk, and the notice sweep below asks only these nodes.
    marker_holding_node_ids = frozenset(
        candidate.id
        for candidate in nodes
        if candidate.node_type in {"transform", "aggregation"}
        and candidate.plugin is not None
        and holds_inline_content_reference(deep_thaw(candidate.options))
    )

    def _possibly_added(producer: ProducerEntry, missing: frozenset[str]) -> frozenset[str]:
        """The ``missing`` fields a deferring node on ``producer``'s path could add; walks only when there is a question."""
        if not missing or not marker_holding_node_ids:
            return frozenset()
        return _producer_possible_additions(producer).among(missing)

    def _path_names_its_additions(producer: ProducerEntry) -> bool:
        """Every deferring node on ``producer``'s path names the fields it could add (``_PossibleAdditions.named``).

        Its constructed twin would participate with those fields; with them
        held as possible additions, what is still missing is what the twin
        would refuse too, so the edge can be checked like the twin's.
        """
        if not marker_holding_node_ids:
            return False
        return _producer_possible_additions(producer).named

    def _connection_possible_additions(connection_name: str, *, visited: frozenset[str]) -> _PossibleAdditions:
        producer = resolver.find_producer_for(connection_name)
        if producer is None:
            return _NO_POSSIBLE_ADDITIONS
        return _producer_possible_additions(producer, visited=visited)

    def _producer_possible_additions(producer: ProducerEntry, *, visited: frozenset[str] = frozenset()) -> _PossibleAdditions:
        """What deferring nodes on ``producer``'s vote path could add beyond its guarantees."""
        if producer.producer_id in visited:
            return _NO_POSSIBLE_ADDITIONS
        if producer.producer_id in _possible_additions_memo:
            return _possible_additions_memo[producer.producer_id]
        additions = _producer_possible_additions_uncached(producer, visited=visited | {producer.producer_id})
        _possible_additions_memo[producer.producer_id] = additions
        return additions

    def _fan_in_possible_additions(arms: list[tuple[tuple[bool, frozenset[str]], _PossibleAdditions]]) -> _PossibleAdditions:
        """An intersecting fan-in: a field is possible where EVERY arm guarantees it or could add it.

        Subtracting what every arm guarantees leaves only what the vote's
        intersection does not already carry.
        """
        guaranteed = [fields if participates else frozenset() for (participates, fields), _additions in arms]
        bounded = [
            fields | additions.fields for fields, (_vote, additions) in zip(guaranteed, arms, strict=True) if not additions.unbounded
        ]
        certain = frozenset.intersection(*guaranteed) if guaranteed else frozenset()
        if not bounded:
            return _PossibleAdditions(unbounded=bool(arms))
        partly = any(additions.has_unnamed for _vote, additions in arms)
        return _PossibleAdditions(frozenset.intersection(*bounded) - certain, partly_unbounded=partly)

    def _producer_possible_additions_uncached(producer: ProducerEntry, *, visited: frozenset[str]) -> _PossibleAdditions:
        if is_source_producer_id(producer.producer_id):
            return _NO_POSSIBLE_ADDITIONS
        producer_node = node_by_id[producer.producer_id]
        if producer_node.node_type == "gate":
            return _connection_possible_additions(producer_node.input, visited=visited)
        if producer_node.node_type == "queue":
            return _fan_in_possible_additions(
                [
                    (
                        _producer_entry_propagation_vote(arm, visited_fan_in_ids=visited),
                        _producer_possible_additions(arm, visited=visited),
                    )
                    for arm in resolver.queue_predecessors(producer_node.id)
                ]
            )
        if producer_node.node_type in {"row_union", "coalesce"}:
            if producer_node.node_type == "coalesce" and producer_node.merge != "union":
                # Nested merges guarantee branch NAMES; unmirrored merges abstain.
                return _NO_POSSIBLE_ADDITIONS
            branches = [
                (
                    _connection_propagation_vote(connection, visited_fan_in_ids=visited),
                    _connection_possible_additions(connection, visited=visited),
                )
                for connection in _coalesce_branch_connections(producer_node.branches)
            ]
            if producer_node.node_type == "coalesce" and producer_node.policy == "require_all":
                # Every branch arrives: the merged row carries any branch's additions.
                combined = _NO_POSSIBLE_ADDITIONS
                for _vote, additions in branches:
                    combined = combined.union(additions)
                return combined
            return _fan_in_possible_additions(branches)
        if producer_node.node_type not in {"transform", "aggregation"} or producer_node.plugin is None:
            return _NO_POSSIBLE_ADDITIONS
        try:
            transform = probe_cache.transform(producer_node.plugin, producer_node)
        except DeferredBlobContractProbe:
            created = deferred_created_fields(producer_node.plugin, deep_thaw(producer_node.options))
            own = _PossibleAdditions(unbounded=True) if created is None else _PossibleAdditions(created)
            if producer_node.plugin not in _known_pass_through_plugins():
                return own
            return own.union(_connection_possible_additions(producer_node.input, visited=visited))
        except Exception as exc:
            if not _is_config_probe_exception(exc):
                raise
            return _NO_POSSIBLE_ADDITIONS
        output_schema_config = transform._output_schema_config
        open_contract = output_schema_config is None or output_schema_config.allows_extra_fields
        if not (transform.passes_through_input or (transform.forwards_input_fields and open_contract)):
            # Its output is its own and constructed: nothing upstream can add to it.
            return _NO_POSSIBLE_ADDITIONS
        inherited = _connection_possible_additions(producer_node.input, visited=visited)
        closed_names = output_schema_config.closed_field_names() if output_schema_config is not None else None
        return inherited if closed_names is None else inherited.within(closed_names)

    def _mirrored_coalesce_merged_guarantees(producer: ProducerEntry) -> frozenset[str] | None:
        """Return a coalesce's merged guarantee set, or None to abstain.

        The one seam the three coalesce sites below consult, so a coalesce
        whose merge strategy Composer can mirror stops being opaque to Rule
        A/B (elspeth-ae83a6b60c: Stage 1 abstained at every coalesce while the
        runtime rejected the identical pipeline at build, leaving the authoring
        loop no error to repair).

        It computes nothing itself. The merge lives in
        ``_producer_entry_propagation_vote``'s coalesce branch, which dispatches
        on the merge STRATEGY exactly as the runtime's own
        ``merge_coalesce_schema`` does, and calls that same authority — the
        runtime's ``merge_guaranteed_fields`` for a union, ``merge_coalesce_schema``
        itself for a nested merge. That is the same code, on the same shape of
        branch schemas, that the DAG builder stamps the coalesce's guarantees
        with (``core/dag/builder.py``, ``guarantee_branch_schemas``) and that
        ``validate_typed_producer_guaranteed_extras``
        (``core/dag/schema_validation.py``) then enforces. The two surfaces
        read ONE implementation instead of two mirrors free to drift.

        None means "Composer knows nothing here", and every caller keeps its
        pre-existing abstention on it. Three causes:

        * A merge strategy Composer cannot mirror — see
          ``_MIRRORED_COALESCE_MERGES``. ``__post_init__`` defaults an unset
          ``merge`` to "union", so this gate cannot miss a coalesce that merely
          omitted the field.
        * The vote abstained — an unresolvable branch, or a routing cycle the
          fan-in guard turned back.
        * A branch node's contract options do not parse. The Rule A/B call
          sites deliberately let a ValueError crash, because THEIR producer was
          already parsed in the same iteration and a fault there would be a
          non-determinism bug in our own code. A coalesce BRANCH is the other
          case: it may sit later in ``nodes`` than the consumer under check and
          be parsed here for the first time, which is ordinary recoverable
          external input, reported against its real owner by that node's own
          iteration. So this abstains for the same reason
          ``_arm_emit_profile`` does rather than crashing /validate.

        No extras-firewall mirror is needed for the mirrored population:
        ``merge_union_fields`` returns observed or flexible mode and never
        fixed, and ``merge_coalesce_schema``'s nested arm returns flexible, so
        a mirrored coalesce's merged schema always allows extras and the
        runtime's firewall skip can never exclude the edge.
        """
        producer_node = resolver.get_node(producer.producer_id)
        if producer_node is None or producer_node.node_type != "coalesce" or producer_node.merge not in _MIRRORED_COALESCE_MERGES:
            return None
        try:
            participates, merged = _producer_entry_propagation_vote(producer, visited_fan_in_ids=frozenset())
        except ValueError:
            return None
        return merged if participates else None

    def _format_fields(fields: frozenset[str]) -> str:
        return ", ".join(sorted(fields)) if fields else "(none)"

    # Same memo discipline as _effective_producer_vote (elspeth-e5a38115a6):
    # _connection_definite_emits walks upstream through every propagating
    # transform and asked for each hop's emit profile afresh, constructing
    # the transform every time — the second n(n+1)/2 walk on a chain. The
    # profile is a pure function of the resolver entry; a ValueError (Tier-3
    # parse fault, caught per arm by _arm_emit_profile) is deliberately not
    # cached so a repeat call still raises exactly as an uncached one did.
    _producer_emit_profile_memo: dict[tuple[str, str | None], _ProducerEmitProfile] = {}

    def _producer_emit_profile(producer: ProducerEntry) -> _ProducerEmitProfile:
        """Return the producer's emit profile, memoized per walk.

        See ``_producer_emit_profile_uncached`` for the derivation.
        """
        key = (producer.producer_id, producer.plugin_name)
        if key in _producer_emit_profile_memo:
            return _producer_emit_profile_memo[key]
        profile = _producer_emit_profile_uncached(producer)
        _producer_emit_profile_memo[key] = profile
        return profile

    def _producer_emit_profile_uncached(producer: ProducerEntry) -> _ProducerEmitProfile:
        """Return ``(predicted emit set, propagates upstream arrivals, removals)``.

        The emit set is distinct from ``_effective_producer_guarantees``: that
        one returns the producer's *declared* output set
        (``get_effective_guaranteed_fields``, which unions ``guaranteed_fields``
        with declared-required ``fields``). Field-set membership rules need the
        *actual* emission — the set the runtime will see — which equals
        ``_output_schema_config.guaranteed_fields`` for a REDUCTIVE transform
        whose plugin computes its own emit set (``field_mapper`` renaming a
        field away, ``batch_stats``): there the declared-required fields are
        exactly the ones dropped, so using the declared set for downstream
        Rule A/B checks would invent extras the runtime never emits.

        The two sets diverging is NOT by itself an inconsistency to report.
        Rule C below is deliberately gated to ``field_mapper`` with
        ``select_only: true`` for that reason (see its comment): for an
        ADDITIVE plugin ``guaranteed_fields`` is only a LOWER BOUND on
        emission — the fields the transform itself adds, never the ones it
        forwards — so a generic divergence check would mis-attribute every
        passed-through field as missing. Which regime applies is answered by
        ``passes_through_input``, below.

        For sources (no instance) and probe-failed transforms, falls back to
        the declared set — those are the cases where we don't have a separate
        emission inference, and the declared/raw set is the best signal.

        The second element answers the extras-direction question a producer's
        own emit set cannot (elspeth-902fc354b2): does every field arriving at
        this transform's input definitely survive to its emitted rows? True
        iff the transform declares ``passes_through_input=True`` — an ADR-008
        contract the runtime cross-checks, so mis-declaration fails the run
        rather than silently skewing this walk — AND its output contract
        allows extra fields. A non-extras-allowing (``mode: fixed``) contract
        is enforced with ``extra='forbid'`` at the transform's own input
        preflight: rows either match the declared set exactly or die AT this
        node, never downstream of it — so propagation always stops here, and
        Rule A at this node's own locked input owns reporting the extras.

        Behind that firewall the EMIT set splits on the same declaration
        (elspeth-9a8367078f). ``passes_through_input=True`` is defined on
        ``BaseTransform`` as "unconditionally emits every field present on the
        input row, plus ``declared_output_fields``", so declaring it IS the
        statement that the transform is additive; one that may drop, rename or
        filter cannot declare it. For an additive producer the firewall pins
        the arriving row exactly — every declared-required field must be
        present or the row dies here, and the runtime pass-through cross-check
        guarantees it survives — so ``get_effective_guaranteed_fields()``
        (computed guarantees UNION declared-required) is a sound lower bound
        on emission, and predicting the computed set alone instead let a
        locked downstream consumer/sink pass a pipeline the runtime kills on
        row 1. For a reductive producer the plugin-computed
        ``guaranteed_fields`` stays authoritative, because there the
        declared-required fields are the dropped ones. Only when no computed
        set exists does the firewall pin the emit prediction to the declared
        effective set, which also stops the declared-set fallback composing
        upstream fields through it and re-reporting the same defect one
        consumer downstream.

        The THIRD element carries the second propagation regime
        (elspeth-15c72686f2). ``passes_through_input`` is all-or-nothing, so a
        transform that forwards the whole row except one column it consumed
        cannot declare it — line_explode drops its ``source_field``,
        json_explode its ``array_field``, field_mapper its rename sources, and
        batch_outlier_annotator drops whole ROWS rather than fields. Those
        nodes reported ``propagates_upstream=False``, which stopped this walk
        at them and hid an upstream llm's ``<response_field>_usage`` /
        ``_model`` from Rule A: the composition validated clean and every row
        died at the locked sink's per-row preflight. ``forwards_input_fields``
        is the weaker declaration those plugins CAN make, and
        ``removed_input_fields`` names what it subtracts from the propagated
        set. Same firewall gate as the pass-through arm, for the same reason:
        behind ``extra='forbid'`` the arriving row dies at THIS node, so
        nothing propagates past it.
        """
        if is_source_producer_id(producer.producer_id):
            return _ProducerEmitProfile(_effective_producer_guarantees(producer), False, frozenset())

        if producer.producer_id not in node_by_id:
            # Sources have producer_id == "source" and are not members of the
            # locally-built node_by_id map; this is expected internal control
            # flow, not a missing-key anomaly, so fall back to the declared set.
            return _ProducerEmitProfile(_effective_producer_guarantees(producer), False, frozenset())
        producer_node = node_by_id[producer.producer_id]
        if producer_node.node_type == "row_union":
            # The two directions have opposite safety polarities
            # (elspeth-9d13900064): the union's GUARANTEE is the branch
            # intersection (a field must arrive on every released row), but its
            # EMIT set is the branch union — rows from any single arm carry that
            # arm's fields, so a locked consumer forbidding one is a definite
            # runtime rejection. Now that the guarantee walk-back resolves a
            # participating row_union (elspeth-41bcaa882e) instead of abstaining
            # into the dedicated boundary path, this profile must answer with
            # the same arm-emit union that path computes.
            return _ProducerEmitProfile(_row_union_definite_emits(producer_node, visited_connections=frozenset()), False, frozenset())
        if producer_node.node_type == "coalesce":
            # Must precede the ``plugin is None`` fallback below: a coalesce has
            # no plugin, so ordering this after it would return the coalesce
            # node's own (empty) declared set and leave this branch dead code —
            # which is precisely the state that made the walk-back escape above
            # insufficient on its own. ``propagates_upstream=False`` because the
            # vote has already folded in every branch arrival; unioning the
            # coalesce's input arrivals on top would re-report one branch's
            # fields as if they arrived on every row.
            #
            # Runtime mirror: ``core/dag/builder.py`` stamps this same merge on
            # the coalesce via ``merge_guaranteed_fields``, and
            # ``validate_typed_producer_guaranteed_extras``
            # (``core/dag/schema_validation.py``) enforces it against the
            # consumer — the check this profile feeds Rule A/B.
            merged = _mirrored_coalesce_merged_guarantees(producer)
            if merged is not None:
                return _ProducerEmitProfile(merged, False, frozenset())
        if producer_node.plugin is None:
            return _ProducerEmitProfile(_effective_producer_guarantees(producer), False, frozenset())
        if producer_node.node_type not in {"transform", "aggregation"}:
            return _ProducerEmitProfile(_effective_producer_guarantees(producer), False, frozenset())

        try:
            transform = probe_cache.transform(producer_node.plugin, producer_node)
        except Exception as exc:
            if not _is_config_probe_exception(exc):
                raise
            return _ProducerEmitProfile(_effective_producer_guarantees(producer), False, frozenset())

        output_config = transform._output_schema_config
        passes_through = transform.passes_through_input
        # The forwarding declaration is the weaker sibling of
        # passes_through_input (elspeth-15c72686f2); a plugin that can make
        # the stronger claim never needs this one, so the two are unioned
        # rather than ordered, and `removes` is empty for a pass-through.
        forwards = passes_through or transform.forwards_input_fields
        removes = frozenset() if passes_through else transform.removed_input_fields
        if output_config is None:
            return _ProducerEmitProfile(_effective_producer_guarantees(producer), forwards, removes)
        extras_firewall = not output_config.allows_extra_fields
        propagates = forwards and not extras_firewall
        if output_config.guaranteed_fields is not None:
            if extras_firewall and passes_through:
                # ADDITIVE behind the firewall: the computed set names only
                # what this plugin ADDS, so it must be unioned with the
                # declared-required fields the transform forwards.
                return _ProducerEmitProfile(output_config.get_effective_guaranteed_fields(), False, frozenset())
            # The plugin computed its own emit set — authoritative, and the
            # only set that stays correct for REDUCTIVE transforms. For a
            # forwarding plugin it names what this node ADDS (line_explode's
            # output_field); the propagated upstream arrives on top of it.
            return _ProducerEmitProfile(frozenset(output_config.guaranteed_fields), propagates, removes)
        if extras_firewall:
            return _ProducerEmitProfile(output_config.get_effective_guaranteed_fields(), False, frozenset())
        # No computed emit set available — fall back to declared.
        return _ProducerEmitProfile(_effective_producer_guarantees(producer), propagates, removes)

    def _arm_emit_profile(producer: ProducerEntry) -> _ProducerEmitProfile:
        """Return one resolved row_union arm's predicted emit profile.

        Tier-3 parse boundary. At the Rule A/B call sites the producer's
        contract config was already parsed earlier in the same iteration, so a
        ValueError there would be a bug in our own code. An arm is different:
        it may sit later in ``nodes`` than the consumer under check, so its
        options are parsed here for the first time and a malformed declaration
        is ordinary recoverable external input. The arm's own node iteration
        reports it as ``contract_config_invalid`` against the right owner —
        re-raising here would instead crash /validate, and re-reporting here
        would duplicate the entry once per downstream consumer. An unparseable
        arm is simply knowledge Composer does not have.
        """
        try:
            return _producer_emit_profile(producer)
        except ValueError:
            return _ProducerEmitProfile(frozenset(), False, frozenset())

    def _connection_definite_emits(
        connection_name: str,
        *,
        visited_connections: frozenset[str],
    ) -> frozenset[str]:
        """Return the fields that will DEFINITELY arrive on ``connection_name``.

        The extras-direction twin of ``_connection_propagation_vote``, and
        deliberately not sharing its math: the two ask questions with opposite
        safety polarities. The presence direction asks "is every required field
        guaranteed?" and must abstain at a fan-in rather than promote one arm's
        guarantee to the whole stream. The extras direction asks "does any
        field arrive that a locked consumer forbids?" — and a field guaranteed
        by ONE arm definitely arrives on that arm's rows, so this UNIONS arm
        emit sets where ``merge_guaranteed_fields`` would intersect them.

        The result is a lower bound: an arm Composer cannot resolve contributes
        nothing. That makes it sound to raise an error ON this set but never
        sound to clear a graph WITH it, which is why the presence walk's
        abstention warning stays unconditional.

        Gates are traversed because routing changes which rows travel an edge,
        never which fields a row carries. Transforms declaring
        ``passes_through_input=True`` (runtime-verified, ADR-008) with an
        extras-allowing output contract are traversed *additively*: their own
        emits union with everything definitely arriving at their input
        (elspeth-902fc354b2 — the runtime rejection this walk predicts fires
        on the ENTIRE arriving row, not on the nearest producer's own emits).
        Transforms declaring ``forwards_input_fields`` traverse the same way
        minus their ``removed_input_fields`` (elspeth-15c72686f2) — the
        weaker declaration verified by the ADR-009 probe harness rather than
        a runtime cross-check.
        """
        if connection_name in visited_connections:
            return frozenset()
        producer = resolver.find_producer_for(connection_name)
        if producer is None:
            return frozenset()
        if is_source_producer_id(producer.producer_id):
            return _arm_emit_profile(producer)[0]

        producer_node = node_by_id[producer.producer_id]
        if producer_node.node_type == "gate":
            return _connection_definite_emits(
                producer_node.input,
                visited_connections=visited_connections | {connection_name},
            )
        if producer_node.node_type == "row_union":
            return _row_union_definite_emits(
                producer_node,
                visited_connections=visited_connections | {connection_name},
            )
        if producer_node.node_type == "coalesce":
            # A mirrored coalesce's merged guarantee DOES definitely arrive, so
            # it must be contributed here — this is the arm that carries it across
            # an intervening extras-allowing pass-through, where the walk-back
            # and the emit profile never see the coalesce at all. Ordered before
            # the opaque arm below, which would otherwise swallow it.
            merged = _mirrored_coalesce_merged_guarantees(producer)
            if merged is not None:
                return merged
        if producer_node.node_type in ("queue", "coalesce"):
            # Opaque to Composer preview: a queue publishes an observed schema
            # and never merges its predecessors' guarantees, and an UNMIRRORED
            # coalesce's merged output is one Composer cannot reconstruct
            # (``select`` forwards one branch's raw schema, keyed by a
            # ``select_branch`` a ``NodeSpec`` cannot carry).
            # Contributing nothing keeps the lower bound honest. Extending the
            # extras rule to a queue producer is a drop-in branch here, left to
            # the track that owns queue contract semantics.
            return frozenset()
        emit_set, propagates_upstream, removes_upstream = _arm_emit_profile(producer)
        if not propagates_upstream:
            return emit_set
        upstream = _connection_definite_emits(
            producer_node.input,
            visited_connections=visited_connections | {connection_name},
        )
        return emit_set | (upstream - removes_upstream)

    def _row_union_definite_emits(
        row_union_node: NodeSpec,
        *,
        visited_connections: frozenset[str],
    ) -> frozenset[str]:
        """Union every arm's definite emits; a nested row_union arm recurses."""
        branch_connections = _coalesce_branch_connections(row_union_node.branches)
        if not branch_connections:
            return frozenset()
        return frozenset().union(
            *(
                _connection_definite_emits(branch_connection, visited_connections=visited_connections)
                for branch_connection in branch_connections
            )
        )

    def _producer_entry_row_union_boundary(producer: ProducerEntry) -> tuple[NodeSpec, frozenset[str]] | None:
        """Resolve a row_union the presence walk abstained at, and what it emits.

        Returns ``(row_union node, definite emit fields)``, or None when this
        producer has no row_union behind it — including when the presence walk
        abstained at some other boundary (coalesce, queue, routing loop) that
        tells Composer nothing about emitted fields.

        A coalesce needs no sibling of this walker, which is why
        elspeth-ae83a6b60c left it alone: a PARTICIPATING union coalesce no
        longer abstains upstream of here, so it reaches Rule A/B through the
        ordinary resolved-producer path, and an abstaining one has an empty
        guarantee merge on the runtime side too — abstention there is parity,
        not a hole.
        """
        visited_connections: frozenset[str] = frozenset()
        current_producer = producer
        while True:
            if is_source_producer_id(current_producer.producer_id):
                return None
            # ``resolver.get_node`` rather than indexing ``node_by_id``: like
            # ``_walk_producer_entry_to_real_producer`` — the walker this
            # mirrors — this one is also handed ``resolver.sink_producers``
            # entries, which are registered outside the producer map and so
            # are not guaranteed to name a registered NodeSpec.
            producer_node = resolver.get_node(current_producer.producer_id)
            if producer_node is None:
                return None
            if producer_node.node_type == "row_union":
                return producer_node, _row_union_definite_emits(
                    producer_node,
                    visited_connections=visited_connections,
                )
            if producer_node.node_type != "gate" or producer_node.input in visited_connections:
                return None
            visited_connections |= {producer_node.input}
            next_producer = resolver.find_producer_for(producer_node.input)
            if next_producer is None:
                return None
            current_producer = next_producer

    def _row_union_boundary_emits(connection_name: str) -> tuple[NodeSpec, frozenset[str]] | None:
        """Connection-level entry point for ``_producer_entry_row_union_boundary``."""
        producer = resolver.find_producer_for(connection_name)
        if producer is None:
            return None
        return _producer_entry_row_union_boundary(producer)

    def _locked_input_extras_error(
        node: NodeSpec,
        *,
        producer_id: str,
        producer_label: str,
        producer_emit: frozenset[str],
        consumer_locked_input: frozenset[str],
    ) -> ValidationEntry | None:
        """Build Rule A's entry, or None when nothing extra is emitted.

        Shared by the resolved-producer path and the row_union boundary path so
        both report one wording, one error code and one fact shape.
        """
        extras = producer_emit - consumer_locked_input
        if not extras:
            return None
        # When consumer is itself a field_mapper, suggesting "insert a
        # field_mapper upstream" is degenerate — the operator is already
        # at one. The same applies to declared `fields` expansion: for
        # field_mapper, the input contract IS the declared output schema,
        # so widening fields means widening the schema declaration too.
        if node.plugin == "field_mapper":
            fix_suggestion = (
                f"Fix by adding {sorted(extras)!r} to the consumer's schema.fields, "
                f"OR by setting schema.mode: flexible on the consumer, "
                f"OR by adjusting upstream config so the extra field(s) are not emitted."
            )
        else:
            fix_suggestion = (
                "Fix by relaxing the consumer schema (mode: flexible) or by inserting a "
                "field_mapper with select_only: true to drop the extras before this consumer."
            )
        return _err(
            f"node:{node.id}",
            f"Schema contract violation: '{producer_id}' -> '{node.id}'. "
            f"Consumer ({node.plugin or node.node_type}) input is locked (mode: fixed) and accepts: "
            f"[{_format_fields(consumer_locked_input)}]. "
            f"Producer ({producer_label}) will emit: "
            f"[{_format_fields(producer_emit)}]. "
            f"Extra fields rejected by consumer input contract: [{_format_fields(extras)}]. "
            f"{fix_suggestion}",
            "high",
            "locked_input_extras",
            # Identifiers + field names only (see SchemaContractDetail).
            contract=SchemaContractDetail(
                producer=producer_id,
                consumer=node.id,
                extra_fields=tuple(sorted(extras)),
            ),
        )

    def _sink_locked_extras_error(
        output: OutputSpec,
        *,
        producer_id: str,
        producer_label: str,
        producer_emit: frozenset[str],
        sink_locked_input: frozenset[str],
    ) -> ValidationEntry | None:
        """Build Rule B's entry, or None when nothing extra is emitted."""
        extras = producer_emit - sink_locked_input
        if not extras:
            return None
        return _err(
            f"output:{output.name}",
            f"Schema contract violation: '{producer_id}' -> 'output:{output.name}'. "
            f"Sink '{output.name}' input is locked (mode: fixed) and accepts: "
            f"[{_format_fields(sink_locked_input)}]. "
            f"Producer ({producer_label}) will emit: "
            f"[{_format_fields(producer_emit)}]. "
            f"Extra fields rejected by sink input contract: [{_format_fields(extras)}]. "
            f"Fix by relaxing the sink schema (mode: flexible) or by inserting a "
            f"field_mapper with select_only: true to drop the extras before this sink.",
            "high",
            "sink_locked_extras",
            # Identifiers + field names only (see SchemaContractDetail).
            contract=SchemaContractDetail(
                producer=producer_id,
                consumer=f"output:{output.name}",
                extra_fields=tuple(sorted(extras)),
            ),
        )

    # Tier-3 contract-config parse boundary. node.options / output.options are
    # composer/LLM/user-authored config read back from session state, so a
    # malformed schema declaration is recoverable external input, not an
    # invariant break. These helpers convert the parser's ValueError into an
    # explicit (value, ValidationEntry) result the caller aggregates into the
    # validation report — the boundary surfaces the defect as a blocking entry
    # rather than crashing /validate on the first bad node.
    def _parse_node_required_fields(
        node: NodeSpec,
    ) -> tuple[frozenset[str] | None, ValidationEntry | None]:
        try:
            return (
                get_raw_node_required_fields(
                    node.options,
                    owner=f"node:{node.id}",
                    node_type=node.node_type,
                ),
                None,
            )
        except ValueError as exc:
            return None, _err(f"node:{node.id}", f"Invalid contract config: {exc}", "high", "contract_config_invalid")

    def _parse_consumer_locked_input(
        node: NodeSpec,
    ) -> tuple[frozenset[str] | None, ValidationEntry | None]:
        try:
            return _consumer_locked_input_set(node), None
        except ValueError as exc:
            return None, _err(f"node:{node.id}", f"Invalid contract config: {exc}", "high", "contract_config_invalid")

    def _parse_sink_required_fields(
        output: OutputSpec,
    ) -> tuple[frozenset[str] | None, ValidationEntry | None]:
        try:
            raw_required = get_raw_sink_required_fields(output.options, owner=f"output:{output.name}")
            validate_raw_csv_headers(output.plugin, output.options)
        except ValueError as exc:
            return None, _err(f"output:{output.name}", f"Invalid contract config: {exc}", "high", "contract_config_invalid")
        # UNION, not replace. On a successful probe the plugin's value is the
        # superset — every sink builds it from ``get_effective_required_fields()``
        # and text/document add their written-from field — so the union equals
        # the probe and the raw term is inert. It earns its place on the ABSTAIN
        # path: a draft sink that does not yet construct still has whatever its
        # ``schema:`` block declared, and dropping that would trade this false
        # accept for a new false negative. Verified across the live registry
        # that no sink's declared set is a strict subset of the raw set, which
        # is what makes union safe rather than merely conservative.
        return raw_required | _sink_declarations(output).required, None

    # Keyed like ValidationProbeCache: the plugin name and the IDENTITY of the
    # output's deep-frozen options, so two outputs never share an answer.
    sink_declarations_by_output: dict[tuple[str, int], _SinkDeclarations] = {}

    def _sink_declarations(output: OutputSpec) -> _SinkDeclarations:
        """One sink construction per output per validate, shared by the required-field rule and Rule S."""
        key = (output.plugin, id(output.options))
        if key not in sink_declarations_by_output:
            sink_declarations_by_output[key] = _probe_sink_declarations(output.plugin, output.options)
        return sink_declarations_by_output[key]

    def _parse_sink_locked_input(
        output: OutputSpec,
    ) -> tuple[frozenset[str] | None, ValidationEntry | None]:
        try:
            return _sink_locked_input_set(output), None
        except ValueError as exc:
            return None, _err(f"output:{output.name}", f"Invalid contract config: {exc}", "high", "contract_config_invalid")

    def _parse_producer_guarantees(
        producer: ProducerEntry,
    ) -> tuple[frozenset[str] | None, ValidationEntry | None]:
        """Guarantees for the NODE direction, which does NOT defer on abstention.

        Discarding ``participated`` is deliberate and is NOT drift from
        ``_parse_producer_vote`` below. The two spell the vote differently
        because they feed two different ENGINE rules, measured on both
        surfaces against the SAME abstaining (observed, no guarantees)
        producer:

        * NODE direction (a transform's explicit ``required_input_fields``) —
          the engine REJECTS (``EdgeContractError``, "Producer (csv)
          guarantees: (none - dynamic schema)"), and Composer rejects with the
          same shape. An abstention IS a missing guarantee here, so folding it
          to the empty set is the correct encoding.
        * SINK direction (``required_fields``) — the engine BUILDS, deferring
          to per-row enforcement, and Composer stays valid. That direction must
          keep the flag, which is why ``_parse_producer_vote`` exists.

        Engine-side confirmation of the same asymmetry: Phase 1
        (``core/dag/schema_validation.py``) has no participation check at all,
        and sinks are excluded from it precisely BECAUSE their own vote walk
        performs the deferral (elspeth-3283f2eaec).

        Converging the two spellings would therefore either be a no-op or would
        start honouring the flag in this direction and accept pipelines the
        engine rejects — a false accept. Do not "tidy" them into one.
        """
        try:
            _participates, guarantees = _producer_entry_propagation_vote(producer, visited_fan_in_ids=frozenset())
            return guarantees, None
        except ValueError as exc:
            return None, _err(_producer_owner(producer), f"Invalid contract config: {exc}", "high", "contract_config_invalid")

    def _parse_producer_vote(
        producer: ProducerEntry,
    ) -> tuple[tuple[bool, frozenset[str]] | None, ValidationEntry | None]:
        """Like ``_parse_producer_guarantees`` but preserves participation.

        The sink required-fields check needs to distinguish "abstained" from
        "participated and guarantees collapsed to empty" — the runtime twin
        (``validate_sink_required_fields``) skips abstaining producers and
        defers to per-row validation, and the composer must mirror that.

        Both parsers resolve through the STRUCTURAL vote so a walked-back
        queue entry (engine-parity fan-in, elspeth-3619b8774f) yields the arm
        intersection; for the source/transform entries the walk-back returned
        historically, the structural dispatch falls through to
        ``_effective_producer_vote`` unchanged.

        The two spellings are two ENGINE rules, not one rule spelled twice, and
        the difference is measured rather than inferred: against the SAME
        abstaining producer the engine BUILDS a sink declaring
        ``required_fields`` (deferring to per-row) but REJECTS a transform
        declaring ``required_input_fields``. Composer mirrors both. See
        ``_parse_producer_guarantees`` above for the full table and for why
        collapsing the flag there is correct — merging these two into one
        helper would reintroduce a false accept on one of the directions.
        """
        try:
            return _producer_entry_propagation_vote(producer, visited_fan_in_ids=frozenset()), None
        except ValueError as exc:
            return None, _err(_producer_owner(producer), f"Invalid contract config: {exc}", "high", "contract_config_invalid")

    def _consumer_effective_required_set(node: NodeSpec) -> frozenset[str]:
        """Return the consumer's EFFECTIVE required-input fields.

        Unlike ``get_raw_node_required_fields`` (explicit ``required_fields``
        only — what runtime Phase-1 name-requirement checking consumes), this
        folds in a fixed/flexible schema's *implicitly* required declared
        fields via ``SchemaConfig.get_effective_required_fields``. Runtime
        marks those declared fields as required on the generated input Pydantic
        model, so Phase-2 type validation rejects a typed producer that does
        not guarantee one. This helper mirrors that, honouring the nested
        contract-options alias the rest of the contract pipeline uses for the
        kinds in ``NESTED_CONTRACT_OPTIONS_NODE_TYPES``. It reads config only;
        the caller narrows it by the constructed input model's demotion
        (``_probe_consumer_model_required``).
        """
        contract_options = node.options
        contract_owner = f"node:{node.id}"
        if node_type_nests_contract_options(node.node_type):
            contract_options, contract_owner = get_aggregation_contract_options(node.options, owner=contract_owner)
        schema_config = get_raw_schema_config(contract_options, owner=contract_owner)
        if schema_config is None:
            return frozenset()
        return schema_config.get_effective_required_fields()

    def _parse_consumer_effective_required(
        node: NodeSpec,
    ) -> tuple[frozenset[str] | None, ValidationEntry | None]:
        try:
            return _consumer_effective_required_set(node), None
        except ValueError as exc:
            return None, _err(f"node:{node.id}", f"Invalid contract config: {exc}", "high", "contract_config_invalid")

    def _producer_is_typed_source(producer: ProducerEntry) -> bool:
        """Return whether the producer presents a TYPED (non-observed) schema.

        Mirrors the runtime Phase-2 bypass (``graph.py:1392-1403``): type
        validation fires only when the effective producer schema is a typed
        Pydantic model. A fixed/flexible *source* carries such a typed model;
        observed sources (including text-source auto-guarantee) and
        transform/gate/coalesce producers resolve to a dynamic (None) effective
        producer schema at runtime and are therefore skipped here. Gating on
        producer MODE — not guarantee-emptiness — avoids false rejection of the
        observed-source-with-auto-guaranteed-column case the runtime accepts.
        """
        if not is_source_producer_id(producer.producer_id):
            # transform/aggregation/gate/coalesce producers => dynamic effective
            # producer schema at runtime; the consumer's implicit requirement is
            # not statically enforced against them. Named sources mint
            # ``source:<name>`` producer ids, so match on the predicate, not the
            # literal "source" — else the parity check silently skips every
            # named typed source (elspeth-3332619032).
            return False
        # ABSTAIN on a malformed declaration rather than raising. This predicate
        # is a bool gate, not a reporter: the malformed block owns its rejection
        # through the lazy ``contract_config_invalid`` parsers and the eager
        # syntax sweep, both of which run in this same function. Letting the
        # ValueError escape would leave ``validate()`` — the authoring
        # validator — raising a 500 where its whole contract is to return a
        # verdict, which is the defect class tracked as elspeth-bceffeba19.
        # Safe today only by loop ordering (``_parse_producer_guarantees`` runs
        # first on the same options and ``continue``s); that invariant is
        # implicit, and this range made this predicate MORE load-bearing by
        # gating ``_edge_field_type_conflict`` on it.
        try:
            schema_config = get_raw_schema_config(producer.options, owner=_producer_owner(producer))
        except ValueError:
            return False
        return schema_config is not None and not schema_config.is_observed

    @trust_boundary(
        tier=3,
        source="the composer sources mapping (source name -> SourceSpec) admitted un-typed from persisted session payloads",
        source_param="source_map",
        suppresses=("R1",),
        invariant=(
            "a ``source:``-namespaced producer id naming no declared source resolves to None "
            "(type unknown) instead of inventing a SourceSpec or a field type; such a draft is "
            "rejected by the reserved-node-id checks in CompositionState.validate, not here; "
            "never raises on an absent source name"
        ),
        non_raising=True,
    )
    def _resolved_producer_field_type(
        producer: ProducerEntry,
        field_name: str,
        *,
        source_map: Mapping[str, SourceSpec],
        mode: ResolutionMode = "edge",
        non_null_only: bool = False,
        visited: frozenset[str] = frozenset(),
    ) -> KnownBranchFieldType | None:
        """Resolve a declared type through truthful value-preserving forwarders.

        The composer mirror of ``core/dag/guarantees.resolve_guaranteed_field_type``
        over the producer graph, in both of its modes. ``edge`` (the edge type
        check): the nearest declared type, a declared ``any`` abstaining.
        ``union_merge`` (the certain union-coalesce conflict): the contract type
        the field will carry at runtime — a plugin node answers from its stamp
        table (``output_field_declarations()`` on the node's ONE probe instance,
        the table the runtime stamps from) with ``any`` a known type, a carried
        rename (``carried_output_sources()``) continues upstream under its
        source name, and a field the output config declares but the table does
        not abstains. The result names the declaring node(s) for a refusal
        message, in the label shape the DAG build uses.

        ``source_map`` is threaded in as a parameter rather than read from the
        enclosing closure so the Tier-3 boundary declaration above can name it:
        boundary metadata does not cross a nested-function scope, and
        ``source_param`` must name a real parameter of the decorated function.
        """
        if producer.producer_id in visited:
            return None
        if is_source_producer_id(producer.producer_id):
            source_name = "source" if producer.producer_id == "source" else producer.producer_id.removeprefix("source:")
            source_label = (f"source '{source_name}' ({producer.plugin_name})",)
            try:
                raw_schema = get_raw_schema_config(producer.options, owner=_producer_owner(producer))
            except ValueError:
                # A malformed declaration owns its rejection through the
                # ``contract_config_invalid`` parsers; the walk abstains.
                return None
            if raw_schema is None:
                return None
            if raw_schema.fields is not None:
                for field in raw_schema.fields:
                    if field.name == field_name:
                        if non_null_only and (field.nullable or not field.required):
                            return None
                        if field.field_type == "any" and mode == "edge":
                            return None
                        return KnownBranchFieldType(field_type=field.field_type, declared_by=source_label)
                return None
            if not raw_schema.is_observed or field_name not in (raw_schema.guaranteed_fields or ()):
                return None

            source_spec = source_map.get(source_name)
            if source_spec is None or producer.plugin_name is None:
                return None
            source: SourceProtocol | None = None
            try:
                from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager

                probe_options = prepare_validation_probe_options(source_spec.options, plugin=producer.plugin_name)
                probe_options["on_validation_failure"] = source_spec.on_validation_failure
                source = get_shared_plugin_manager().create_source(producer.plugin_name, probe_options)
                if source.observed_value_type is None:
                    return None
                return KnownBranchFieldType(field_type=source.observed_value_type, declared_by=source_label)
            except Exception as exc:
                if _is_source_config_probe_exception(exc):
                    return None
                raise
            finally:
                if source is not None:
                    source.close()

        producer_node = node_by_id[producer.producer_id]
        if producer_node.node_type not in {"transform", "aggregation"} or producer_node.plugin is None:
            return None

        upstream_field_name = field_name
        try:
            transform = probe_cache.transform(producer_node.plugin, producer_node)
        except Exception as exc:
            if _is_config_probe_exception(exc):
                return None
            raise
        if transform.name == "value_transform" and (
            producer_node.id in value_transform_bind_errors or field_name in unresolved_value_targets.get(producer_node.id, frozenset())
        ):
            return None
        output_config = transform._output_schema_config
        config_declares_field = (
            output_config is not None
            and output_config.fields is not None
            and any(field.name == field_name for field in output_config.fields)
        )
        node_label = (f"{producer_node.node_type} '{producer_node.id}' ({producer_node.plugin})",)
        if mode == "edge":
            declaration = transform.output_field_declarations().get(field_name)
            if declaration is not None:
                if non_null_only and (declaration.contract.nullable or not declaration.contract.required):
                    return None
                if declaration.field_type == "any":
                    return None
                return KnownBranchFieldType(field_type=declaration.field_type, declared_by=node_label)
        if mode == "union_merge":
            declarations = transform.output_field_declarations()
            carried_sources = transform.carried_output_sources()
            if field_name in declarations:
                return KnownBranchFieldType(field_type=declarations[field_name].field_type, declared_by=node_label)
            if field_name in carried_sources:
                upstream_field_name = carried_sources[field_name]
            elif config_declares_field:
                return None
        if upstream_field_name == field_name:
            if output_config is not None and output_config.fields is not None:
                for field in output_config.fields:
                    if field.name == field_name:
                        if non_null_only and (field.nullable or not field.required):
                            return None
                        if field.field_type == "any":
                            return None
                        return KnownBranchFieldType(field_type=field.field_type, declared_by=node_label)

            forwards_field_unchanged = (
                transform.forwards_input_fields
                and transform.preserves_input_values
                and field_name not in transform.removed_input_fields
                and (output_config is None or output_config.allows_extra_fields)
            )
            if not ((transform.passes_through_input and transform.preserves_input_values) or forwards_field_unchanged):
                return None

        if mode == "union_merge":
            upstream = _value_producer_through_gates(producer_node.input)
        else:
            upstream = resolver.find_producer_for(producer_node.input)
            if upstream is None:
                return None
            upstream = _walk_producer_entry_to_real_producer(
                upstream,
                connection_name=producer_node.input,
                warnings=[],
            )
        if upstream is None:
            return None
        # Annotated because the recursive reference resolves to the DECORATED
        # name, whose type mypy cannot infer from inside the function it is
        # still defining; the annotation restores the declared return type.
        upstream_type: KnownBranchFieldType | None = _resolved_producer_field_type(
            upstream,
            upstream_field_name,
            source_map=source_map,
            mode=mode,
            non_null_only=non_null_only,
            visited=visited | {producer.producer_id},
        )
        return upstream_type

    def _value_producer_through_gates(connection_name: str) -> ProducerEntry | None:
        """The source or plugin node whose row VALUES arrive on ``connection_name``, walking back through gates.

        For the union-merge type walk only. A gate — a fork included — routes
        the row it received unchanged (a fork copies it to every branch), so a
        field's runtime contract type on a gate's output is its type on the
        gate's input; the DAG walk recurses through gates for the same reason.
        ``_walk_producer_entry_to_real_producer`` stops at a fork because
        branch-aware GUARANTEE checks are out of its scope, which is not a
        question about value types. A fan-in node (coalesce, queue,
        row_union) abstains here: the composer does not mirror the DAG walk's
        recursion into branches, so it under-refuses there and the runtime
        residual stays.
        """
        visited_connections: set[str] = set()
        current_connection = connection_name
        while current_connection not in visited_connections:
            visited_connections.add(current_connection)
            producer = resolver.find_producer_for(current_connection)
            if producer is None:
                return None
            if is_source_producer_id(producer.producer_id):
                return producer
            producer_node = resolver.get_node(producer.producer_id)
            if producer_node is None:
                return None
            if producer_node.node_type != "gate":
                return producer if producer_node.node_type in {"transform", "aggregation"} else None
            current_connection = producer_node.input
        return None

    def _consumer_typed_declarations(consumer: NodeSpec | OutputSpec, *, owner: str) -> tuple[FieldDefinition, ...]:
        """Return the consumer's declared fields whose type an edge can conflict with.

        The runtime Phase-2 check (``check_compatibility``) compares the type
        of EVERY consumer model field the producer also declares, optional
        ones included, so this is every field of an explicit (fixed or
        flexible) ``schema:`` block except those typed ``any`` — a declared
        abstention on both sides: the author has said the type is not pinned,
        so no conflict is mechanically provable.

        It is the one reading behind both ``_edge_field_type_conflict`` and
        the consumer loops' "nothing to check" guards, so a guard cannot skip
        a consumer the type check has fields for (review-F1-final-minors-r1
        F2: a consumer whose only required field the transform creates, or
        that requires nothing, still has its optional typed fields checked by
        the runtime).
        """
        try:
            consumer_options = consumer.options
            consumer_owner = owner
            if type(consumer) is NodeSpec and node_type_nests_contract_options(consumer.node_type):
                consumer_options, consumer_owner = get_aggregation_contract_options(consumer.options, owner=consumer_owner)
            consumer_schema_config = get_raw_schema_config(consumer_options, owner=consumer_owner)
        except ValueError:
            # Malformed declarations own their rejection through the
            # ``contract_config_invalid`` parsers; do not double-report.
            return ()
        if consumer_schema_config is None or consumer_schema_config.is_observed or consumer_schema_config.fields is None:
            return ()
        return tuple(field_def for field_def in consumer_schema_config.fields if field_def.field_type != "any")

    def _edge_field_type_conflict(
        producer: ProducerEntry, consumer: NodeSpec | OutputSpec, *, diverted_fields: frozenset[str] | None = None
    ) -> ValidationEntry | None:
        """Mirror the runtime's Phase-2 edge TYPE check on declared field specs.

        Stage 1's edge-contract accounting compares field NAMES only, so a
        producer declaring ``age: int`` into a consumer declaring ``age: str``
        validated green while the DAG build raised ``EdgeContractError``
        (elspeth-f2eb8fef9f) — a divergence needing no coalesce, no row_union
        and no special topology. The consumer may be a node OR a sink: the
        first cut covered nodes only, and ``csv(value: str) -> sink(value:
        int)`` — the registry's own Shape-10-adjacent example — stayed green
        (elspeth-2ed41f0a4a census, 2026-08-17). The runtime runs the same
        ``validate_single_edge`` on both edge kinds.

        Compares the DECLARED ``field_type`` strings directly, the way the
        union-coalesce mirror a few hundred lines above does through
        ``merge_union_field_flags`` and the way
        ``row_union_schema_configs_compatible`` does on its non-fixed branch.

        AN EARLIER VERSION RECONSTRUCTED BOTH SIDES AS PluginSchema MODELS VIA
        ``build_coalesce_schema`` AND CALLED ``check_compatibility``. That was
        wrong and produced FALSE REDS, which for a validator gating an LLM
        authoring loop is worse than the gap it closed.
        ``build_coalesce_schema`` widens a field to ``X | None`` when
        ``fd.nullable or not fd.required`` (``core/dag/schema_factory.py``),
        because a coalesce branch can lose a ``last_wins`` collision and yield
        None. The factory that actually builds ordinary source/transform
        schemas — ``plugins/infrastructure/schema_factory.py::_get_python_type``
        — widens ONLY on ``not required`` and never reads ``nullable`` at all.
        So a producer declaring ``{required: true, nullable: true}`` into a
        consumer declaring ``{required: true, nullable: false}``, both ``int``,
        reconstructed as ``int | None`` vs ``int`` and was REJECTED, while the
        real schemas are both plain ``int`` and build fine. Reusing a canonical
        function is only safe when it is canonical FOR THIS EDGE; that one is
        built for coalesce OUTPUT.

        Comparing declared type strings cannot drift that way because it
        reconstructs nothing. It is deliberately the weaker check: it abstains
        wherever either side declares ``any``, and it does not model coercion.
        The two names are compared by ``declared_type_name_admits``, the
        runtime's one declared-type rule (an ``int`` producer satisfies a
        ``float`` consumer; ``bool`` satisfies neither), so this mirror and the
        DAG edge check admit exactly the same pairs. Under-rejecting is the correct direction here — the runtime remains
        authoritative, and a false red misdirects the authoring loop while a
        missed one is caught downstream.

        Only the type direction is reported. Field NAMES are the surrounding
        loop's job and extras belong to the Rule A/B walkers; reporting either
        here would double-attribute one defect.

        A direct typed source settles its own fields. A transform with an open
        output may additionally carry an ancestor declaration only when its
        explicit forwarding and value-preservation contracts prove the field
        survives unchanged. Removed fields, fixed output firewalls, rewriting
        transforms, and unresolved fan-in all abstain.
        """
        # ``consumer`` is a closed union of two exact, unsubclassed frozen
        # dataclasses this module owns, so the exact-type form is the house
        # idiom for discriminating it, and the terminal arm is the nominal
        # fail-closed check over that closed union (ADR-032): a first-party
        # typing-contract breach, so it crashes as ``TypeError``.
        if type(consumer) is OutputSpec:
            consumer_id = f"output:{consumer.name}"
            consumer_component = consumer_id
        elif type(consumer) is NodeSpec:
            consumer_id = consumer.id
            consumer_component = f"node:{consumer.id}"
        else:
            raise TypeError(f"edge consumer must be a NodeSpec or OutputSpec, got {type(consumer).__name__}")

        mismatches: list[tuple[str, str, str]] = []
        for field_def in _consumer_typed_declarations(consumer, owner=consumer_component):
            if diverted_fields is not None and field_def.name not in diverted_fields:
                continue
            producer_type = _resolved_producer_field_type(
                producer, field_def.name, source_map=source_map, non_null_only=diverted_fields is not None
            )
            if producer_type is not None and not declared_type_name_admits(field_def.field_type, producer_type.field_type):
                mismatches.append((field_def.name, field_def.field_type, producer_type.field_type))
        if not mismatches:
            return None
        detail = ", ".join(f"{name} (consumer expects {expected}, producer emits {actual})" for name, expected, actual in mismatches)
        return _err(
            consumer_component,
            f"Schema contract violation: '{producer.producer_id}' -> '{consumer_id}'. Incompatible field types: {detail}.",
            "high",
            "edge_field_type_incompatible",
        )

    for node_id, message in value_transform_bind_errors.items():
        errors.append(_err(f"node:{node_id}", message, "high", "value_transform_result_type_incompatible"))

    # A union coalesce whose every row would fail the runtime merge (two
    # branches each guaranteeing a field and certainly typing it differently —
    # a declared ``any`` rewrite against a carried concrete type is the common
    # shape) is refused in EVERY schema mode, the all-observed case included,
    # like the DAG build refuses it (``builder._refuse_certain_union_type_conflict``),
    # through the same predicate over the same stamp tables. A coalesce whose
    # mode-mix or typed-schema conflict is already reported is not a candidate:
    # the runtime raises those before this check runs.
    for coalesce_id, all_branches_merge, coalesce_branches in certain_conflict_candidates:
        known_branch_fields: dict[str, dict[str, KnownBranchFieldType]] = {}
        for branch_name, branch_connection in coalesce_branches:
            try:
                participated, present_fields = _connection_propagation_vote(branch_connection)
            except ValueError:
                # A branch whose schema block does not parse is reported by the
                # ``contract_config_invalid`` parsers; its presence is unprovable.
                continue
            if not participated:
                continue
            branch_producer = _value_producer_through_gates(branch_connection)
            if branch_producer is None:
                continue
            known: dict[str, KnownBranchFieldType] = {}
            for field_name in sorted(present_fields):
                resolved = _resolved_producer_field_type(branch_producer, field_name, source_map=source_map, mode="union_merge")
                if resolved is not None:
                    known[field_name] = resolved
            known_branch_fields[branch_name] = known
        certain_conflict = certain_union_type_conflict(
            known_branch_fields,
            all_branches_merge=all_branches_merge,
            branch_order=tuple(branch_name for branch_name, _connection in coalesce_branches),
        )
        if certain_conflict is not None:
            errors.append(
                _err(
                    f"node:{coalesce_id}",
                    union_type_conflict_message(f"'{coalesce_id}'", certain_conflict),
                    "high",
                    "coalesce_union_type_incompatible",
                    coalesce_union_type=CoalesceUnionTypeDetail(
                        field=certain_conflict.field,
                        branch_a=certain_conflict.branch_a,
                        type_a=certain_conflict.type_a.field_type,
                        branch_b=certain_conflict.branch_b,
                        type_b=certain_conflict.type_b.field_type,
                    ),
                )
            )

    direct_reads: dict[int, _DeclaredInputs] = {}
    for node in nodes:
        consumer_required, consumer_required_error = _parse_node_required_fields(node)
        if consumer_required_error is not None:
            errors.append(consumer_required_error)
            continue
        assert consumer_required is not None  # No error => resolved.

        consumer_locked_input, consumer_locked_error = _parse_consumer_locked_input(node)
        if consumer_locked_error is not None:
            errors.append(consumer_locked_error)
            continue

        consumer_effective_required, consumer_effective_error = _parse_consumer_effective_required(node)
        if consumer_effective_error is not None:
            errors.append(consumer_effective_error)
            continue
        assert consumer_effective_required is not None  # No error => resolved.
        # The runtime demands what the constructed input model requires, after
        # the transform's self-created-field demotion — not the raw declaration.
        consumer_effective_required = _probe_consumer_model_required(node, consumer_effective_required)

        # Projected input declarations (elspeth-ada5a60249). Read off the
        # constructed plugin because neither surface above carries them: the
        # six property-computing configs derive the field name from an ordinary
        # option, so ``required_input_fields`` is empty and the ``schema:``
        # block never names it. Probe row and batch steps here. A sink's
        # requirement is read by the same means on its own path, through
        # ``_probe_sink_declarations`` in
        # ``_parse_sink_required_fields``, and checked in the outputs loop
        # below. (This comment previously said sinks declare their input
        # requirements through ``get_raw_sink_required_fields``. That was the
        # defect stated as fact: the raw config surfaces miss a written-from
        # field exactly as they miss a transform's projected input.)
        declared_inputs = (
            _probe_transform_declared_inputs(node.plugin, node)
            if node.plugin is not None and (node.node_type == "transform" or node_type_nests_contract_options(node.node_type))
            else _DeclaredInputs()
        )
        direct_reads[id(node)] = declared_inputs
        declared_input = declared_inputs.fields
        declared_string_input = declared_inputs.string_fields

        # ``consumer_effective_required`` folds in a fixed/flexible consumer's
        # *implicitly* required declared fields (which the explicit-only
        # ``consumer_required`` misses), so a flexible consumer — whose input is
        # NOT locked (``consumer_locked_input is None``) and whose explicit
        # ``required_fields`` is empty — still reaches producer resolution.
        # ``declared_input`` joins the same disjunction: a web_scrape with no
        # explicit contract and an unlocked input carries its requirement
        # ONLY there, and omitting it here would leave the rule permanently
        # inert. The consumer's typed declarations join it for the edge TYPE
        # check: the runtime compares an optional field's type as well, so a
        # consumer that requires nothing — or whose only required field the
        # transform creates and the narrowing above dropped — still reaches it.
        if (
            not consumer_required
            and consumer_locked_input is None
            and not consumer_effective_required
            and not declared_input
            and not declared_string_input
            and not _consumer_typed_declarations(node, owner=f"node:{node.id}")
        ):
            continue

        fan_in_abstentions: list[ProducerEntry] = []
        actual_producer = _walk_to_real_producer(
            node.input,
            warnings=contract_warnings,
            fan_in_abstentions=fan_in_abstentions,
        )
        if actual_producer is None:
            # The presence walk abstained. That is right for the direction it
            # checks — an arm's guarantee is not the union's — but Rule A runs
            # the opposite polarity, where an arm's guarantee IS decisive
            # (elspeth-9d13900064). Re-resolve the extras direction only.
            if consumer_locked_input is not None:
                boundary = _row_union_boundary_emits(node.input)
                if boundary is not None:
                    boundary_node, boundary_emits = boundary
                    extras_error = _locked_input_extras_error(
                        node,
                        producer_id=boundary_node.id,
                        producer_label=boundary_node.node_type,
                        producer_emit=boundary_emits,
                        consumer_locked_input=consumer_locked_input,
                    )
                    if extras_error is not None:
                        errors.append(extras_error)
            # Engine parity: the node direction does not defer on abstention
            # (see ``_parse_producer_guarantees``). A queue or row_union whose
            # vote abstained guarantees nothing, and the runtime's Phase-1
            # name check refuses a consumer's EXPLICIT required fields against
            # it at build ("guarantees: (none - dynamic schema)"). Skipping
            # here validated that pipeline green with only the skip warning.
            # Fields a deferring node on the path could still add are left to
            # the run check, as on the resolved-producer path below.
            if consumer_required and fan_in_abstentions:
                abstaining_fan_in = fan_in_abstentions[0]
                fan_in_missing = consumer_required - _possibly_added(abstaining_fan_in, consumer_required)
                if fan_in_missing:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Schema contract violation: '{abstaining_fan_in.producer_id}' -> '{node.id}'. "
                            f"Consumer ({node.plugin or node.node_type}) requires fields: [{_format_fields(consumer_required)}]. "
                            f"Producer ({_producer_label(abstaining_fan_in)}) guarantees: [{_format_fields(frozenset())}]. "
                            f"Missing fields: [{_format_fields(fan_in_missing)}].",
                            "high",
                            "schema_contract_violation",
                            # Same redaction judgment as the resolved-producer
                            # site below: identifiers + field names only.
                            contract=SchemaContractDetail(
                                producer=abstaining_fan_in.producer_id,
                                consumer=node.id,
                                missing_fields=tuple(sorted(fan_in_missing)),
                            ),
                        )
                    )
            continue
        if actual_producer.producer_id in parse_failed_producers:
            continue

        producer_guaranteed, producer_error = _parse_producer_guarantees(actual_producer)
        if producer_error is not None:
            errors.append(producer_error)
            parse_failed_producers.add(actual_producer.producer_id)
            continue
        assert producer_guaranteed is not None  # No error => guarantees resolved.

        producer_is_typed_source = _producer_is_typed_source(actual_producer)
        contract_required = consumer_required
        type_error = _edge_field_type_conflict(actual_producer, node)
        if type_error is not None:
            errors.append(type_error)
        if producer_is_typed_source:
            contract_required = consumer_required | consumer_effective_required
            if declared_string_input:
                string_type_error = _string_input_field_type_conflict(actual_producer, node, declared_string_input)
                if string_type_error is not None:
                    errors.append(string_type_error)

        # A field a node upstream could add once its file is read is neither
        # guaranteed nor missing: the runtime preflight decides it on the
        # bytes (``contract_probe_deferred`` names the node). Only the fields
        # nothing on the path could supply are reported, in the error and in
        # the edge contract.
        if contract_required:
            contract_missing_fields = contract_required - producer_guaranteed
            contract_possibly_added = _possibly_added(actual_producer, contract_missing_fields)
            contract_missing_fields -= contract_possibly_added
            # Only an edge whose every missing field could be added is left
            # without a verdict. Fields nothing could add stay an unsatisfied
            # entry: the source data-contract review reads it to offer the
            # card that would let the source promise them.
            if contract_missing_fields or not contract_possibly_added:
                edge_contracts.append(
                    EdgeContract(
                        from_id=actual_producer.producer_id,
                        to_id=node.id,
                        producer_guarantees=tuple(sorted(producer_guaranteed)),
                        consumer_requires=tuple(sorted(contract_required)),
                        missing_fields=tuple(sorted(contract_missing_fields)),
                        satisfied=not contract_missing_fields,
                    )
                )

        if consumer_required:
            missing_fields = consumer_required - producer_guaranteed
            missing_fields -= _possibly_added(actual_producer, missing_fields)
            if missing_fields:
                error_component = (
                    _producer_owner(actual_producer) if is_source_producer_id(actual_producer.producer_id) else f"node:{node.id}"
                )
                errors.append(
                    _err(
                        error_component,
                        f"Schema contract violation: '{actual_producer.producer_id}' -> '{node.id}'. "
                        f"Consumer ({node.plugin or node.node_type}) requires fields: [{_format_fields(consumer_required)}]. "
                        f"Producer ({_producer_label(actual_producer)}) guarantees: [{_format_fields(producer_guaranteed)}]. "
                        f"Missing fields: [{_format_fields(missing_fields)}].",
                        "high",
                        "schema_contract_violation",
                        # Producer/consumer ids + schema field names are
                        # pipeline identifiers from validated config, never
                        # user row content — safe for the planner's redacted
                        # repair feedback (see SchemaContractDetail).
                        contract=SchemaContractDetail(
                            producer=actual_producer.producer_id,
                            consumer=node.id,
                            missing_fields=tuple(sorted(missing_fields)),
                        ),
                    )
                )

        # Implicit-required parity: a fixed/flexible consumer schema implicitly
        # requires its declared (non-optional) fields. Runtime Phase-2 type
        # validation rejects a TYPED producer that does not guarantee one of
        # them; authoring's explicit-only ``consumer_required`` above misses
        # this. Mirror runtime by checking the consumer's *effective* required
        # set, but only against a typed (non-observed) producer — exactly the
        # producers runtime does NOT bypass (graph.py:1392-1403). Report only
        # the increment beyond the explicit set already handled above, so a
        # field is never double-reported.
        if producer_is_typed_source:
            implicit_missing = consumer_effective_required - consumer_required - producer_guaranteed
            if implicit_missing:
                errors.append(
                    _err(
                        f"node:{node.id}",
                        f"Schema contract violation: '{actual_producer.producer_id}' -> '{node.id}'. "
                        f"Consumer ({node.plugin or node.node_type}) requires fields: [{_format_fields(consumer_effective_required)}]. "
                        f"Producer ({_producer_label(actual_producer)}) guarantees: [{_format_fields(producer_guaranteed)}]. "
                        f"Missing fields: [{_format_fields(implicit_missing)}].",
                        "high",
                        "schema_contract_violation",
                        # Same redaction judgment as the explicit-required
                        # site above: identifiers + field names only.
                        contract=SchemaContractDetail(
                            producer=actual_producer.producer_id,
                            consumer=node.id,
                            missing_fields=tuple(sorted(implicit_missing)),
                        ),
                    )
                )

        # Projected declared-input enforcement (elspeth-ada5a60249). The
        # runtime surface is DeclaredRequiredFieldsContract.pre_emission_check,
        # which subtracts the transform's declared_input_fields from the row's
        # effective fields and raises before process() runs — so a declaration
        # the upstream cannot satisfy fails 100% of rows. Authoring previously
        # accepted it: a web_scrape whose `url_field` named a column no producer
        # emits composed clean, passed /validate, and died on row 1.
        #
        # PARTICIPATION-GATED, unlike the explicit ``consumer_required`` check
        # above, which fails closed against any producer. That asymmetry is the
        # point: an author who writes ``required_input_fields`` has made a
        # promise by hand, whereas this set is DERIVED from ordinary options
        # (blob_csv_expand's ``blob_ref_field`` defaults to ``blob_ref``, so it
        # is non-empty even when the author wrote nothing). Enforcing a derived
        # declaration against an abstaining producer would reject every
        # observed-source pipeline that names an input column — pipelines the
        # engine runs today. Those stay enforced per-row at runtime. This
        # mirrors the sink required-fields gate below and the runtime twin
        # ``validate_transform_declared_input_fields``.
        #
        # Report only the increment beyond the explicit set already handled
        # above, so a field is never double-reported — same discipline as the
        # implicit-required parity block that follows.
        if declared_input:
            # _effective_producer_guarantees(actual_producer) already succeeded
            # above (else we continued via parse_failed_producers), so this
            # producer's contract config parsed cleanly and the vote walks the
            # same paths on the same options deterministically. A ValueError
            # here would be a non-determinism bug in our own code, not a fresh
            # Tier-3 parse fault — same judgment as the Rule A site below.
            producer_participates, _producer_vote_fields = _effective_producer_vote(actual_producer)
            # CLOSEDNESS, the runtime's second gate (core/dag/guarantees.py,
            # ``EffectiveGuaranteeVote.closed``). ``producer_guaranteed`` is a
            # LOWER bound — fields definitely present — while
            # ``declared_missing`` below is a set DIFFERENCE, which proves
            # ABSENCE and therefore needs an UPPER one. Only an
            # extras-forbidding schema supplies that: a row carrying an
            # undeclared column dies at that node's ``extra='forbid'`` input
            # model, so what leaves is exactly the declared set. An ``observed``
            # producer naming ``guaranteed_fields: [id]`` participates AND
            # admits any other column, so subtracting its guarantee reported a
            # miss for the very pass-through columns its rows carry
            # (elspeth-9c5ff8fa7d).
            #
            # Read from the same ``allows_extra_fields`` the runtime walker
            # reads, via the helper that already resolves a producer's computed
            # output schema — not restated here. ``None`` (draft config, failed
            # probe) reads as OPEN and skips: an unknown producer proves no
            # absence, the same polarity ``parse_failed_producers`` takes.
            producer_schema = _known_producer_schema_config(actual_producer)
            producer_closed = producer_schema is not None and not producer_schema.allows_extra_fields
            if (producer_participates or producer_guaranteed) and producer_closed:
                declared_missing = declared_input - consumer_required - producer_guaranteed
                # A closed producer bounds what deferring nodes behind it could
                # add to its own declared names (``_PossibleAdditions.within``);
                # an optional one among them is decided before the run.
                declared_missing -= _possibly_added(actual_producer, declared_missing)
                if declared_missing:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Schema contract violation: '{actual_producer.producer_id}' -> '{node.id}'. "
                            f"Consumer ({node.plugin or node.node_type}) requires input fields: "
                            f"[{_format_fields(declared_input)}] (declared by its own options, not by "
                            f"`required_input_fields`). "
                            f"Producer ({_producer_label(actual_producer)}) guarantees: [{_format_fields(producer_guaranteed)}]. "
                            f"Missing fields: [{_format_fields(declared_missing)}]. "
                            f"The engine rejects every row missing one of these before the transform runs, "
                            f"so this pipeline fails on the first row. "
                            f"Fix by pointing the option that names the column (for web_scrape 'url_field', "
                            f"for blob_csv_expand 'blob_ref_field') at a field the upstream emits, OR by "
                            f"adding the field to the upstream's schema.",
                            "high",
                            # Same family and same closed repair-feedback code as
                            # the explicit-required site above: a consumer needs a
                            # field its producer does not deliver.
                            "schema_contract_violation",
                            # Identifiers + field names only, same redaction
                            # judgment as the sibling contract sites.
                            contract=SchemaContractDetail(
                                producer=actual_producer.producer_id,
                                consumer=node.id,
                                missing_fields=tuple(sorted(declared_missing)),
                            ),
                        )
                    )

        # Rule A: producer emits a field that consumer's locked input forbids.
        # The runtime check is the auto-generated input Pydantic model with
        # ``extra="forbid"`` (schema_factory.py: triggered by ``mode: fixed``);
        # composer-time we mirror the same predicate against the fields that
        # definitely ARRIVE at the consumer — the producer's *predicted emit
        # set* (not its declared set — see _producer_emit_profile) plus, for a
        # pass-through producer, everything definitely arriving at its own
        # input (elspeth-902fc354b2: the runtime model validates the entire
        # row, so fields passed through from upstream reject just as hard as
        # fields the producer minted).
        if consumer_locked_input is not None:
            # _effective_producer_guarantees(actual_producer) already succeeded
            # above (else we continued via parse_failed_producers), so this
            # producer's contract config parsed cleanly. _producer_emit_profile
            # walks the same parse paths (create_transform /
            # _effective_producer_guarantees) on the same options,
            # deterministically — any ValueError here would be a
            # non-determinism bug in our own code, not a fresh Tier-3 parse
            # fault, so it is left to crash rather than silently swallowed.
            producer_emit, producer_propagates_upstream, producer_removes_upstream = _producer_emit_profile(actual_producer)
            if producer_propagates_upstream:
                # The profile only reports propagation for transforms it
                # resolved through node_by_id, so this index cannot miss.
                producer_emit |= (
                    _connection_definite_emits(
                        node_by_id[actual_producer.producer_id].input,
                        visited_connections=frozenset({node.input}),
                    )
                    - producer_removes_upstream
                )
            extras_error = _locked_input_extras_error(
                node,
                producer_id=actual_producer.producer_id,
                producer_label=_producer_label(actual_producer),
                producer_emit=producer_emit,
                consumer_locked_input=consumer_locked_input,
            )
            if extras_error is not None:
                errors.append(extras_error)

    def _step_inputs(sender: ProducerEntry) -> tuple[ProducerEntry, ...]:
        upstream = resolver.find_producer_for(node_by_id[sender.producer_id].input)
        return () if upstream is None else (upstream,)

    source_rejects = {source.on_validation_failure for source in sources.values()}
    primaries: dict[str, list[str]] = {}
    for primary in outputs:
        if primary.on_write_failure != "discard":
            primaries.setdefault(primary.on_write_failure, []).append(primary.name)

    def _primary_inputs(primary: str) -> Iterator[SchemaConfig | None]:
        if primary in source_rejects:
            yield None
            return
        routes = ((entry, entry.is_divert) for entry in resolver.sink_producers(primary))
        for _, origin, _ in sink_payloads(routes, _step_inputs):
            producer = resolver.walk_entry_to_real_producer(origin) if origin is not None else None
            yield _known_producer_schema_config(producer) if producer is not None else None

    for output in outputs:
        sink_required, sink_required_error = _parse_sink_required_fields(output)
        if sink_required_error is not None:
            errors.append(sink_required_error)
            continue

        sink_locked_input, sink_locked_error = _parse_sink_locked_input(output)
        if sink_locked_error is not None:
            errors.append(sink_locked_error)
            continue

        # A sink's typed declarations keep it in the loop for the edge TYPE
        # check even when it requires nothing: the runtime compares an optional
        # field's type as well (a flexible ``value: int?`` behind a ``value:
        # str`` producer is an EdgeContractError at build).
        if not sink_required and sink_locked_input is None and not _consumer_typed_declarations(output, owner=f"output:{output.name}"):
            continue

        sink_producers = resolver.sink_producers(output.name)
        if not sink_producers:
            actual_producer = _walk_to_real_producer(
                output.name,
                warnings=contract_warnings,
            )
            sink_producers = () if actual_producer is None else (actual_producer,)

        # Rule B shares Rule A's walker and therefore shared its row_union
        # fail-open (elspeth-9d13900064). Deduplicated on the boundary node:
        # several routes from one gate converge on a sink as separate producer
        # entries, and all of them resolve back to the same row_union.
        if sink_locked_input is not None:
            seen_sink_boundaries: set[str] = set()
            for sink_producer in sink_producers:
                if sink_producer.is_divert:
                    continue
                sink_boundary = _producer_entry_row_union_boundary(sink_producer)
                if sink_boundary is None:
                    continue
                boundary_node, boundary_emits = sink_boundary
                if boundary_node.id in seen_sink_boundaries:
                    continue
                seen_sink_boundaries.add(boundary_node.id)
                sink_extras_error = _sink_locked_extras_error(
                    output,
                    producer_id=boundary_node.id,
                    producer_label=boundary_node.node_type,
                    producer_emit=boundary_emits,
                    sink_locked_input=sink_locked_input,
                )
                if sink_extras_error is not None:
                    errors.append(sink_extras_error)

        if sink_required and output.name in primaries:
            for primary_name in primaries[output.name]:
                absent = fallback_missing(sink_required, _primary_inputs(primary_name))
                if absent:
                    errors.append(
                        _err(
                            f"output:{output.name}",
                            f"Rows refused by '{primary_name}' cannot supply [{_format_fields(absent)}] to '{output.name}'.",
                            "high",
                            "sink_contract_violation",
                            contract=SchemaContractDetail(
                                producer=f"output:{primary_name}", consumer=f"output:{output.name}", missing_fields=tuple(sorted(absent))
                            ),
                        )
                    )

        seen_sink_contract_producers: set[tuple[str, str | None]] = set()
        routes = ((entry, entry.is_divert) for entry in sorted(sink_producers, key=lambda entry: entry.is_divert))
        for sink_producer, origin, diverted in sink_payloads(routes, _step_inputs):
            if origin is None:
                continue
            actual_producer = _walk_producer_entry_to_real_producer(
                origin,
                connection_name=output.name,
                warnings=contract_warnings,
            )
            if actual_producer is None:
                continue
            diverted_by = sink_producer.producer_id if diverted else None
            route_key = (actual_producer.producer_id, diverted_by)
            if route_key in seen_sink_contract_producers:
                continue
            seen_sink_contract_producers.add(route_key)
            if actual_producer.producer_id in parse_failed_producers:
                continue

            producer_vote, producer_error = _parse_producer_vote(actual_producer)
            if producer_error is not None:
                errors.append(producer_error)
                parse_failed_producers.add(actual_producer.producer_id)
                continue
            assert producer_vote is not None  # No error => guarantees resolved.
            producer_participates, producer_guaranteed = producer_vote

            # Field-TYPE conflict on the producer -> sink edge. Direct typed
            # declarations and safely forwarded ancestor types share the same
            # resolver as node consumers above.
            sink_type_error = _edge_field_type_conflict(actual_producer, output, diverted_fields=producer_guaranteed if diverted else None)
            if sink_type_error is not None and (not diverted or sink_type_error not in errors):
                errors.append(sink_type_error)
            if diverted and sink_locked_input is not None:
                extra_error = _sink_locked_extras_error(
                    output,
                    producer_id=actual_producer.producer_id,
                    producer_label=_producer_label(actual_producer),
                    producer_emit=producer_guaranteed,
                    sink_locked_input=sink_locked_input,
                )
                if extra_error is not None and extra_error not in errors:
                    errors.append(extra_error)

            # ADR-007 parity: mirror the runtime abstention clause in
            # validate_sink_required_fields (core/dag/schema_validation.py).
            # An abstaining producer — no guarantees AND no participation, e.g.
            # a select_only field_mapper with an observed schema — makes no
            # static claim; the runtime builds the pipeline and enforces the
            # sink's required fields per-row. Emitting no EdgeContract renders
            # the edge as "not yet checked" rather than asserting a
            # satisfaction verdict the composer cannot support.
            # A deferring step that names what it adds (``_path_names_its_additions``)
            # is checked like its constructed twin, which participates: only a
            # field neither forwarded nor nameable by the file is reported.
            if sink_required and (producer_guaranteed or producer_participates or _path_names_its_additions(actual_producer)):
                missing_fields = sink_required - producer_guaranteed
                if diverted:
                    missing_fields = diverted_missing(sink_required, _known_producer_schema_config(actual_producer), producer_guaranteed)
                    if not missing_fields and not sink_required <= producer_guaranteed:
                        continue
                # As at the node consumers above: what a deferring node on the
                # path could add is decided before the run, not refused here.
                possibly_added = _possibly_added(actual_producer, missing_fields)
                missing_fields -= possibly_added
                if missing_fields or not possibly_added:
                    edge_contracts.append(
                        EdgeContract(
                            from_id=actual_producer.producer_id,
                            to_id=f"output:{output.name}",
                            diverted_by=diverted_by,
                            producer_guarantees=tuple(sorted(producer_guaranteed)),
                            consumer_requires=tuple(sorted(sink_required)),
                            missing_fields=tuple(sorted(missing_fields)),
                            satisfied=not missing_fields,
                        )
                    )
                if missing_fields:
                    errors.append(
                        _err(
                            f"output:{output.name}",
                            f"Schema contract violation: '{actual_producer.producer_id}' -> 'output:{output.name}'. "
                            f"Sink '{output.name}' requires fields: [{_format_fields(sink_required)}]. "
                            f"Producer ({_producer_label(actual_producer)}) guarantees: [{_format_fields(producer_guaranteed)}]. "
                            f"Missing fields: [{_format_fields(missing_fields)}].",
                            "high",
                            "sink_contract_violation",
                            # Identifiers + field names only (see SchemaContractDetail).
                            contract=SchemaContractDetail(
                                producer=actual_producer.producer_id,
                                consumer=f"output:{output.name}",
                                missing_fields=tuple(sorted(missing_fields)),
                            ),
                        )
                    )

            # Rule B: producer emits a field that sink's locked input forbids.
            # Same predicate as Rule A but routed at the sink boundary; runtime
            # surface is the auto-generated sink Pydantic model with
            # ``extra="forbid"`` triggered by ``mode: fixed`` on the sink schema.
            if sink_locked_input is not None and not diverted:
                # See Rule A above: _effective_producer_guarantees(actual_producer)
                # already succeeded for this producer in this iteration, so its
                # contract config parsed cleanly. _producer_emit_profile walks the
                # same deterministic parse paths on the same options — a ValueError
                # here would be a non-determinism bug in our own code, not a fresh
                # Tier-3 fault, so it is left to crash rather than silently
                # swallowed. Pass-through producers union in their own input's
                # definite arrivals for the same reason as Rule A
                # (elspeth-902fc354b2).
                sink_producer_emit, sink_producer_propagates_upstream, sink_producer_removes_upstream = _producer_emit_profile(
                    actual_producer
                )
                if sink_producer_propagates_upstream:
                    # The profile only reports propagation for transforms it
                    # resolved through node_by_id, so this index cannot miss.
                    sink_producer_emit |= (
                        _connection_definite_emits(
                            node_by_id[actual_producer.producer_id].input,
                            visited_connections=frozenset({output.name}),
                        )
                        - sink_producer_removes_upstream
                    )
                sink_extras_error = _sink_locked_extras_error(
                    output,
                    producer_id=actual_producer.producer_id,
                    producer_label=_producer_label(actual_producer),
                    producer_emit=sink_producer_emit,
                    sink_locked_input=sink_locked_input,
                )
                if sink_extras_error is not None:
                    errors.append(sink_extras_error)

    # Rule C: internal self-consistency tripwire between the declared output
    # schema and the *actual* predicted emit set. For ``field_mapper`` with
    # ``select_only=True`` the successful emit set is exactly
    # ``mapping.values()``. Since d4ae04b374 the mapping is also the
    # required-read authority: representable sources are checked before
    # ``process()``, and unrepresentable misses route to error. Consequently
    # every target MUST be in the plugin-computed guarantee set. A finding here
    # is framework drift, not an author-repairable schema choice.
    #
    # Why this is plugin-scoped rather than generic: ``_output_schema_config.
    # guaranteed_fields`` has plugin-specific semantics. For a select-only
    # field_mapper it IS the actual emit set (computed by
    # ``_build_field_mapper_output_schema_config`` from the mapping). For
    # additive plugins like ``line_explode``/``web_scrape``
    # it is a *lower bound* on emission (only the fields the transform itself
    # adds — passes-through input fields are not enumerated), so a generic
    # ``get_effective_guaranteed_fields() - guaranteed_fields`` check would
    # mis-attribute every passthrough field as "missing". The runtime check
    # ``verify_schema_config_mode`` only sees the actually emitted row, so it
    # does not have this disambiguation problem; we earn that ambiguity-free
    # signal composer-time only by restricting to plugins where emit is fully
    # determined by config.
    #
    # As more reductive plugins land, extend the predicate below — do NOT
    # generalize by removing the plugin gate without first lifting an
    # ``actual_emit_set`` declaration onto each plugin class.
    for node in nodes:
        if node.node_type not in {"transform", "aggregation"} or node.plugin is None:
            continue
        if node.plugin != "field_mapper":
            continue
        if node.id in parse_failed_producers:
            continue
        # Gate on the PLUGIN'S parse of select_only, not raw-JSON truthiness;
        # pydantic-False strings and Python bool() disagree. An unparseable
        # config belongs to the config-parse rules, never this tripwire.
        node_cfg = _probe_field_mapper_config(node.options)
        if node_cfg is None:
            continue
        if not node_cfg.select_only:
            # Without select_only, field_mapper preserves input fields by
            # default and falls into the additive/loose-bound regime that we
            # cannot adjudicate without knowing the upstream emit set.
            continue
        _constructed, output_config = _probe_transform_output_schema(node.plugin, node)
        if output_config is None:
            continue

        predicted_emit = frozenset(output_config.guaranteed_fields or ())
        declared_required = output_config.get_effective_guaranteed_fields()
        missing = declared_required - predicted_emit
        if not missing:
            continue
        errors.append(
            _err(
                f"node:{node.id}",
                f"Transform output guarantee violation: node '{node.id}' ({node.plugin}) declares output fields "
                f"[{_format_fields(declared_required)}] (required) but with select_only: true the mapping can only "
                f"guarantee [{_format_fields(predicted_emit)}]. "
                f"Declared required output fields not guaranteed by this transform: [{_format_fields(missing)}]. "
                + _TRANSFORM_DECLARED_NOT_GUARANTEED_FIX,
                "high",
                "transform_declared_output_not_guaranteed",
                # Self-inconsistency: producer and consumer are the same node.
                # Missing fields are mapping TARGETS. Since the mapping itself
                # is now the required-read authority, this is internal plugin
                # contract drift rather than an author-repairable declaration.
                contract=SchemaContractDetail(
                    producer=node.id,
                    consumer=node.id,
                    missing_fields=tuple(sorted(missing)),
                ),
            )
        )

    # Rule D: a transform whose declared output fields collide with a field that
    # DEFINITELY arrives on its input row (elspeth-cfcd333f83). The runtime
    # surface is TransformExecutor._run_preflight, which calls
    # ``detect_field_collisions(set(input_dict.keys()), transform.declared_output_fields)``
    # and raises PluginContractViolation on the first row. Authoring previously
    # accepted this shape — a "rewrite in place" llm transform whose
    # ``response_field`` names a field the source already emits composed and
    # passed /validate, then died on row 1.
    #
    # Why this is sound rather than a guess, in the two directions that matter:
    #
    # * The output side is an IDENTITY, not an inference. ``declared_output_fields``
    #   is the very attribute the executor tests, read off a constructed instance,
    #   so no per-plugin emit modelling is needed and no plugin gate applies —
    #   unlike Rule C above, which must scope itself because it reasons about
    #   *schema* semantics that differ per plugin. Plugins that legitimately
    #   overwrite a field opt out at the source by keeping the set empty
    #   (``ValueTransform`` does exactly this, precisely so the executor's
    #   collision check does not fire), so Rule D inherits their abstention for
    #   free and cannot second-guess it.
    # * The input side is a LOWER BOUND. ``_connection_definite_emits`` reports
    #   only fields that definitely arrive, contributing nothing for arms
    #   Composer cannot resolve, and ``input_dict`` at the runtime call site is
    #   the whole arriving row (``token.row_data.to_dict()``) with no projection
    #   applied before the collision check. So every field this walk names is
    #   genuinely a key the executor will see, and the intersection of an exact
    #   set with a lower bound is a subset of the real collision set: non-empty
    #   means a guaranteed row-1 failure, never a maybe.
    #
    # Scoped to ``node_type == "transform"`` and NOT to aggregations, which Rule C
    # does include. NOT because aggregations cannot collide — ``batch_replicate``
    # and ``batch_outlier_annotator`` hand-roll the identical check in their own
    # bodies and raise the same message — but because aggregations are reductive:
    # a producer's definite arrivals describe the rows entering the batch, not the
    # row leaving it, so intersecting them with the aggregation's declared outputs
    # is unsound. Widening needs its own argument; see
    # ``validate_transform_output_field_collisions`` in core/dag/schema_validation.py
    # for the runtime-side twin of this decision (elspeth-cfcd333f83).
    for node in nodes:
        if node.node_type != "transform" or node.plugin is None:
            continue
        if node.id in parse_failed_producers:
            continue
        declared_output, node_can_overwrite = _probe_transform_collision_surface(node.plugin, node)
        if not declared_output:
            continue
        # Capability key, in lockstep with TransformExecutor._run_preflight and
        # the build-time twin: a declared output only overwrites when the write
        # path preserves the input row. A select_only field_mapper builds its
        # output from a fresh dict — flagging it here was the
        # elspeth-6ea3619737 false positive.
        if not node_can_overwrite:
            continue
        # Seeded empty, NOT with ``{node.input}``: Rule A seeds its own input
        # because it resolves the producer first and unions from the producer's
        # input upward, whereas Rule D starts the walk AT this node's input.
        # Pre-seeding it would trip the visited guard on the first call and make
        # the rule silently inert.
        definite_arrivals = _connection_definite_emits(node.input, visited_connections=frozenset())
        collisions = declared_output & definite_arrivals
        if not collisions:
            continue
        errors.append(
            _err(
                f"node:{node.id}",
                f"Transform contract violation: node '{node.id}' ({node.plugin}) declares output fields "
                f"[{_format_fields(declared_output)}] but [{_format_fields(collisions)}] already arrive(s) on its input row. "
                f"The engine rejects a transform that would overwrite an existing input field, so this pipeline fails on the first row. "
                f"Fix by renaming this transform's output (for an llm transform, set `response_field` to a name the row does not "
                f"already carry, e.g. '{sorted(collisions)[0]}_result'), OR by renaming/dropping the incoming field upstream with a "
                f"field_mapper before this node.",
                "high",
                # Rule C used to share this code, on the reasoning that both are
                # per-transform contracts the node violates on its own and one
                # catalogue entry would enrich both. It does not: the catalogue
                # is keyed on the CODE, so a single entry was served to both, and
                # a Rule D rejection on an `llm` node received field_mapper
                # advice naming `mapping` and `select_only` — options that node
                # does not have. Rule C now carries
                # ``transform_declared_output_not_guaranteed``; this code stays
                # here, where the runtime parity manifest already binds it to
                # ``validate_transform_output_field_collisions``
                # (elspeth-920bd88299).
                "transform_contract_violation",
                # producer and consumer are both this node: the colliding field
                # can arrive from several arms at once (a row_union unions them),
                # so naming any single upstream producer would be arbitrary. The
                # defect is node-scoped — this transform cannot run on the rows
                # its own input delivers.
                contract=SchemaContractDetail(
                    producer=node.id,
                    consumer=node.id,
                    extra_fields=tuple(sorted(collisions)),
                ),
            )
        )

    # Rule S: the field-name spelling rule (operator ruling 2026-09-25). Stage-1
    # mirror of ``validate_declared_field_spellings`` (core/dag/schema_validation.py),
    # making the SAME call — ``header_spelled_declarations`` — on the same
    # plugin-declared surfaces (``declared_read_fields`` / ``declared_created_fields``
    # read off the constructed instance), so the two cannot disagree about when a
    # build refuses. ``closed`` is read the way the declared-input block above
    # reads it: from the producer's own computed schema config's extras firewall;
    # an unknown producer (draft config, failed probe) reads as open. A consumer
    # whose producer the walk cannot resolve abstains, and so does a construction
    # failure — both are owned by other rules, and the runtime residual enforces
    # the rule per row whatever Stage 1 abstained on.
    #
    # Two further abstentions, both recorded in the runtime_rejection_parity
    # entry for validate_declared_field_spellings. Aggregation and collector
    # consumers: their batch plugin is not probed here (an aggregation whose
    # options carry required_input_fields does not construct, and that shape is
    # refused by its own rule), so Stage 2's real build refuses them. And a
    # composition with a node cycle, already refused as ``pipeline_cycle``: the
    # producer vote recurses through pass-through transforms, which a cycle
    # makes unbounded.
    spelling_rule_abstains = _node_topology_cycle(nodes) is not None

    # The rule resolves a declared name the way the upstream does: through the
    # ``field_mapping`` of every source whose rows reach the consumer, read off
    # a probe instance's ``field_renames`` exactly as the builder reads the real
    # source's, followed through every transform's ``renamed_input_fields`` on
    # the way (``upstream_name_resolution`` in core/dag/schema_validation.py).
    source_resolution_memo: dict[str, FieldNameResolution] = {}

    def _source_name_resolution(producer: ProducerEntry) -> FieldNameResolution:
        """A source producer's resolution (``FieldNameResolution.of_source``), read off a probe as the builder reads the source.

        Its ``field_renames``, and the closed bound of the output schema the
        builder assigns the source node: the probe's computed
        ``_output_schema_config``, else its declared schema. A source that
        does not build is refused by its own validation, and the build that
        would read it never runs, so it contributes no rename and no bound.
        """
        source_name = "source" if producer.producer_id == "source" else producer.producer_id.removeprefix("source:")
        if source_name in source_resolution_memo:
            return source_resolution_memo[source_name]
        from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
        from elspeth.plugins.infrastructure.preflight import plugin_preflight_mode

        source_spec = source_map[source_name]
        probe: SourceProtocol | None = None
        resolution: FieldNameResolution
        try:
            probe_options = prepare_validation_probe_options(source_spec.options, plugin=source_spec.plugin)
            probe_options["on_validation_failure"] = source_spec.on_validation_failure
            with plugin_preflight_mode(True):
                probe = get_shared_plugin_manager().create_source(source_spec.plugin, probe_options)
            schema_config = probe._output_schema_config
            if schema_config is None:
                schema_config, _ = _parse_producer_raw_schema(producer)
            resolution = FieldNameResolution.of_source(
                probe.field_renames, carried_out=None if schema_config is None else schema_config.closed_field_names()
            )
        except Exception as exc:
            if not _is_source_config_probe_exception(exc):
                raise
            resolution = FieldNameResolution.of_source(NO_SOURCE_RENAMES, carried_out=None)
        finally:
            if probe is not None:
                probe.close()
        source_resolution_memo[source_name] = resolution
        return resolution

    def _node_input_connections(node: NodeSpec) -> tuple[str, ...]:
        return _coalesce_branch_connections(node.branches) if node.node_type in _FAN_IN_NODE_TYPES else (node.input,)

    def _publishes_live(entry: ProducerEntry, connection: str) -> bool:
        """Whether the producer delivers ROWS on ``connection`` — success, a route or a fork, never ``on_error``.

        The builder's non-DIVERT edges; a source registers only its ``on_success``.
        """
        if is_source_producer_id(entry.producer_id):
            return True
        node = node_by_id[entry.producer_id]
        return (
            connection == published_success_connection(node)
            or (node.routes is not None and connection in node.routes.values())
            or (node.fork_to is not None and connection in node.fork_to)
        )

    def _live_producers_of(connection: str) -> tuple[ProducerEntry, ...]:
        if connection in sink_names:
            return tuple(entry for entry in resolver.sink_producers(connection) if _publishes_live(entry, connection))
        producer = resolver.find_producer_for(connection)
        if producer is None:
            return ()
        if not is_source_producer_id(producer.producer_id) and node_by_id[producer.producer_id].node_type == "queue":
            return tuple(
                entry for entry in resolver.queue_predecessors(producer.producer_id) if _publishes_live(entry, producer.producer_id)
            )
        return (producer,) if _publishes_live(producer, connection) else ()

    live_reach_memo: dict[tuple[str, ...], FieldNameResolution] = {}
    producer_resolution_memo: dict[str, FieldNameResolution] = {}

    def _past_producer_node(node: NodeSpec, resolution: FieldNameResolution, producer: ProducerEntry) -> FieldNameResolution:
        """``resolution`` on the far side of ``node``: the facts the builder threads onto its ``NodeInfo``, read off its shared probe.

        Mirrors ``_output_name_resolution``: renames and freshly created fields
        at a TRANSFORM, the named removal set at a transform, aggregation or
        collector, the closed upper bound of their output schema (the one
        ``_known_producer_schema_config`` proves, as the builder assigns it),
        and whether a batch output keeps its input's field contracts at all
        (``keeps_input_field_contracts``). Any other node kind, and a node
        whose draft options do not construct (refused by its own validation,
        so the build that would follow it never runs), passes every name
        through, as ``_source_name_resolution`` abstains.
        """
        if node.node_type not in ("transform", "aggregation", "collector") or node.plugin is None:
            return resolution.past_node(renamed={}, created=(), removed=(), carried_out=None, keeps_input_contracts=True)
        try:
            transform = probe_cache.transform(node.plugin, node)
        except Exception as exc:
            if not _is_config_probe_exception(exc):
                raise
            return resolution.past_node(renamed={}, created=(), removed=(), carried_out=None, keeps_input_contracts=True)
        is_transform = node.node_type == "transform"
        renamed = transform.renamed_input_fields if is_transform else {}
        output_config = _known_producer_schema_config(producer)
        return resolution.past_node(
            renamed=renamed,
            created=(
                freshly_created_fields(
                    declared_output_fields=transform.declared_output_fields,
                    renamed_input_fields=renamed,
                    passes_through_input=transform.passes_through_input,
                    forwards_input_fields=transform.forwards_input_fields,
                )
                if is_transform
                else ()
            ),
            removed=transform.removed_input_fields,
            carried_out=None if output_config is None else output_config.closed_field_names(),
            keeps_input_contracts=keeps_input_field_contracts(
                batch_output=not is_transform,
                passes_through_input=transform.passes_through_input,
                forwards_input_fields=transform.forwards_input_fields,
            ),
        )

    def _producer_name_resolution(producer: ProducerEntry) -> FieldNameResolution:
        """The name resolution of the rows ``producer`` emits (``_output_name_resolution`` in the builder's validator)."""
        if producer.producer_id in producer_resolution_memo:
            return producer_resolution_memo[producer.producer_id]
        if is_source_producer_id(producer.producer_id):
            resolution = _source_name_resolution(producer)
        else:
            node = node_by_id[producer.producer_id]
            resolution = _past_producer_node(node, _live_name_resolution(_node_input_connections(node)), producer)
        producer_resolution_memo[producer.producer_id] = resolution
        return resolution

    def _live_name_resolution(connections: tuple[str, ...]) -> FieldNameResolution:
        """The name resolution of the rows arriving over ``connections`` (``upstream_name_resolution``'s mirror).

        The renames of every source whose rows reach them over live wiring,
        followed through every transform rename on the way. Asked only once a
        producer vote participates (``_header_spelling_error``), so a source is
        probed only when a verdict can depend on its renames. A node cycle never
        reaches here: the rule abstains on one (``spelling_rule_abstains``).
        """
        if connections in live_reach_memo:
            return live_reach_memo[connections]
        live_reach_memo[connections] = FieldNameResolution.union(
            _producer_name_resolution(producer) for connection in connections for producer in _live_producers_of(connection)
        )
        return live_reach_memo[connections]

    def _header_spelling_error(
        *,
        component: str,
        consumer_id: str,
        consumer_label: str,
        declared: DeclaredSpellings,
        removed: frozenset[str],
        producer: ProducerEntry,
        delivered_by: tuple[ProducerEntry, ...],
    ) -> ValidationEntry | None:
        """The spelling verdict for one consumer against one producer vote.

        ``delivered_by`` is the live producers whose rows that vote describes:
        the declared names resolve through THEIR renames only (the builder's
        per-predecessor ``_output_name_resolution``), never the union over a
        fan-in consumer's whole reach, where an alias one arm's rename gives a
        field would match an unrelated field another arm carries.
        """
        participates, vote_fields = _effective_producer_vote(producer)
        # An abstaining vote settles nothing (``header_spelled_declarations``),
        # so no source is probed for its renames.
        if not participates:
            return None
        producer_schema = _known_producer_schema_config(producer)
        spellings = header_spelled_declarations(
            spellings=declared,
            present=vote_fields,
            forwarded=vote_fields - removed,
            participated=participates,
            closed=producer_schema is not None and not producer_schema.allows_extra_fields,
            resolution=FieldNameResolution.union(_producer_name_resolution(entry) for entry in delivered_by),
        )
        if not spellings:
            return None
        return _err(
            component,
            f"Field name header spelling: '{producer.producer_id}' -> '{consumer_id}'. {consumer_label} declares field "
            f"names its producer carries under their canonical spelling: {describe_header_spellings(spellings)}. "
            f"{HEADER_SPELLING_RULE}",
            "high",
            "field_name_header_spelling",
            # Config literals only (field names the author wrote), never the
            # header a row carried: see SchemaContractDetail.
            contract=SchemaContractDetail(
                producer=producer.producer_id,
                consumer=consumer_id,
                missing_fields=tuple(spelling.literal for spelling in spellings),
            ),
        )

    def _unreachable_lookup_error(node: NodeSpec) -> ValidationEntry | None:
        """The builder's ``validate_spelled_row_lookups_reachable`` for one transform node, or None.

        The node's ``header_spelled_lookups`` (read off its shared probe; a
        node whose options do not construct is refused by its own validation)
        against the resolution united over every live producer of its input,
        through the one predicate ``unreachable_spelled_lookups``.
        """
        if node.plugin is None:
            return None
        try:
            lookups = probe_cache.transform(node.plugin, node).header_spelled_lookups
        except Exception as exc:
            if not _is_config_probe_exception(exc):
                raise
            return None
        if not lookups:
            return None
        unreachable = unreachable_spelled_lookups(lookups, _live_name_resolution(_node_input_connections(node)))
        if not unreachable:
            return None
        return _err(
            f"node:{node.id}",
            f"Unreachable header spelling: Transform '{node.id}' ({node.plugin}) reads fields by a spelling no row "
            f"arriving at it carries: {describe_unreachable_spelled_lookups(unreachable)}.",
            "high",
            "field_name_lookup_unreachable",
        )

    class _SpellingSurfaces(NamedTuple):
        declared: DeclaredSpellings
        removed: frozenset[str]

    def _probe_transform_spelling_surfaces(plugin: str, node: NodeSpec) -> _SpellingSurfaces | None:
        """Read the spelling rule's surfaces off the node's shared probe instance, or None.

        Created names only where the write path keeps the input row, in
        lockstep with the build rule and the executor preflight. A construction
        failure abstains (None), as the sibling probes do: a draft node whose
        options do not yet build is owned by the config-validation paths.
        """
        try:
            transform = probe_cache.transform(plugin, node)
        except Exception as exc:
            if not _is_config_probe_exception(exc):
                raise
            return None
        creates = (
            transform.declared_created_fields
            if can_overwrite_input_fields(
                passes_through_input=transform.passes_through_input,
                forwards_input_fields=transform.forwards_input_fields,
            )
            else frozenset()
        )
        return _SpellingSurfaces(
            DeclaredSpellings.of(reads=transform.declared_read_fields, creates=creates),
            transform.removed_input_fields,
        )

    # The producer walk reports the connections it cannot resolve ("Contract
    # check skipped …"). The presence rules above already walked most of the
    # same connections and reported them, so this pass collects its walk's
    # reports apart and keeps only the ones no earlier rule made: one warning
    # per skipped check, not one per rule that met it.
    spelling_walk_warnings: list[ValidationEntry] = []

    for node in () if spelling_rule_abstains else nodes:
        reads = direct_reads[id(node)] if id(node) in direct_reads else _DeclaredInputs()
        condition = node.condition if node.node_type == "gate" else None
        if condition or reads.expressions or reads.string_fields or reads.numeric_fields:
            direct_error = direct_input_conflict(
                _known_connection_schema_config(node.input),
                _live_name_resolution(_node_input_connections(node)),
                condition=condition,
                expressions=reads.expressions,
                strings=reads.string_fields - reads.fields,
                numbers=reads.numeric_fields,
                batch_required=reads.batch_required,
            )
            if direct_error is not None:
                direct_code = "schema_contract_violation" if direct_error.missing_fields else "edge_field_type_incompatible"
                direct_message = f"Input to '{node.id}' cannot satisfy {node.plugin or node.node_type}. {direct_error.error_message}"
                if direct_error.type_mismatches and node.plugin == "batch_distribution_profile":
                    profile_field, _, actual_type = direct_error.type_mismatches[0]
                    direct_code = "batch_value_field_not_numeric"
                    direct_message = _batch_distribution_profile_value_field_message(value_field=profile_field, field_type=actual_type)
                errors.append(_err(f"node:{node.id}", direct_message, "high", direct_code))
        if node.node_type != "transform" or node.plugin is None:
            continue
        if node.id in parse_failed_producers:
            continue
        lookup_error = _unreachable_lookup_error(node)
        if lookup_error is not None:
            errors.append(lookup_error)
        surfaces = _probe_transform_spelling_surfaces(node.plugin, node)
        # A node that declares nothing has nothing any upstream could make a
        # header spelling, so no producer is walked for it.
        if surfaces is None or surfaces.declared.is_empty:
            continue
        spelling_producer = _walk_to_real_producer(node.input, warnings=spelling_walk_warnings)
        if spelling_producer is None or spelling_producer.producer_id in parse_failed_producers:
            continue
        spelling_error = _header_spelling_error(
            component=f"node:{node.id}",
            consumer_id=node.id,
            consumer_label=f"Transform '{node.id}' ({node.plugin})",
            declared=surfaces.declared,
            removed=surfaces.removed,
            producer=spelling_producer,
            delivered_by=_live_producers_of(node.input),
        )
        if spelling_error is not None:
            errors.append(spelling_error)

    for output in () if spelling_rule_abstains else outputs:
        sink_declared = DeclaredSpellings.of(reads=_sink_declarations(output).reads, creates=())
        if sink_declared.is_empty:
            continue
        sink_spelling_producers = resolver.sink_producers(output.name)
        if not sink_spelling_producers:
            direct_producer = _walk_to_real_producer(output.name, warnings=spelling_walk_warnings)
            sink_spelling_producers = () if direct_producer is None else (direct_producer,)
        seen_spelling_producers: set[str] = set()
        for sink_producer in sink_spelling_producers:
            # The builder's ``_live_predecessors`` skips error routes.
            if not _publishes_live(sink_producer, output.name):
                continue
            real_producer = _walk_producer_entry_to_real_producer(
                sink_producer,
                connection_name=output.name,
                warnings=spelling_walk_warnings,
            )
            if real_producer is None or real_producer.producer_id in seen_spelling_producers:
                continue
            seen_spelling_producers.add(real_producer.producer_id)
            if real_producer.producer_id in parse_failed_producers:
                continue
            spelling_error = _header_spelling_error(
                component=f"output:{output.name}",
                consumer_id=f"output:{output.name}",
                consumer_label=f"Sink '{output.name}' ({output.plugin})",
                declared=sink_declared,
                removed=frozenset(),
                producer=real_producer,
                delivered_by=(sink_producer,),
            )
            if spelling_error is not None:
                errors.append(spelling_error)

    for walk_warning in spelling_walk_warnings:
        if walk_warning not in contract_warnings:
            contract_warnings.append(walk_warning)

    # Eager schema-SYNTAX sweep (elspeth-33738eedb6). Every parser above is
    # LAZY: it resolves a declaration only when some contract comparison needs
    # it. So a declared schema block that nothing consumes was never parsed at
    # all, and a malformed field spec validated GREEN — `source -> sink` with a
    # plain unschema'd sink is among the most common pipeline shapes — then
    # died at plugin construction with PluginConfigError. A declared schema
    # block is authored config: its SYNTAX is checkable with no topology
    # context whatsoever, so it must not depend on who reads it.
    #
    # Deduped by OWNER against the lazy parsers above: where a contract
    # comparison already reported contract_config_invalid for an owner, the
    # sweep stays silent for that owner entirely. One owner therefore owes at
    # most one contract-config error per pass — a node carrying both a bad
    # required_input_fields and a bad schema block reports only the first
    # defect reached; the second surfaces on the following pass once the
    # first is fixed.
    schema_config_reported = {error.component for error in errors if error.error_code == "contract_config_invalid"}

    def _sweep_schema_syntax(owner: str, options: Mapping[str, Any], *, node_type: str | None = None) -> None:
        if owner in schema_config_reported:
            return
        try:
            contract_options = options
            if node_type_nests_contract_options(node_type):
                contract_options, _ = get_aggregation_contract_options(options, owner=owner)
            get_raw_schema_config(contract_options, owner=owner)
        except ValueError as exc:
            schema_config_reported.add(owner)
            errors.append(_err(owner, f"Invalid contract config: {exc}", "high", "contract_config_invalid"))

    for sweep_source_name, sweep_source in sources.items():
        _sweep_schema_syntax(source_producer_id(sweep_source_name), sweep_source.options)
    for sweep_node in nodes:
        _sweep_schema_syntax(f"node:{sweep_node.id}", sweep_node.options, node_type=sweep_node.node_type)
    for sweep_output in outputs:
        _sweep_schema_syntax(f"output:{sweep_output.name}", sweep_output.options)

    # One notice per node whose contract this walk could not read because it
    # sits in a file the authoring check does not open. Every check above that
    # met such a node abstained on what the file decides (the vote, the edge
    # type check, the coalesce and row_union comparisons, the value_transform
    # binding); this is where that abstention is said, whichever check met it.
    # Asked of every plugin node holding a valid marker, not only those a check
    # happened to consult, so the notice does not depend on which checks a
    # graph shape triggers. Only a marker can defer a probe, so a node without
    # one is never constructed here (a construction no check asked for could
    # raise what no check would have met). The cache makes this a lookup for
    # every node already probed.
    def _probe_defers(node: NodeSpec, plugin: str) -> bool:
        """Whether ``node``'s probe deferred on a file; other config failures belong to the config rules."""
        try:
            probe_cache.transform(plugin, node)
        except DeferredBlobContractProbe:
            return True
        except Exception as exc:
            if not _is_config_probe_exception(exc):
                raise
        return False

    for deferred_node in nodes:
        if deferred_node.id not in marker_holding_node_ids or deferred_node.plugin is None:
            continue
        if _nested_path_file_reference_errors(deferred_node):
            continue
        if _probe_defers(deferred_node, deferred_node.plugin):
            contract_warnings.append(_deferred_contract_notice(deferred_node))
    # The same notice for a sink: its required fields were not read either.
    contract_warnings.extend(_deferred_sink_notice(output) for output in outputs if _sink_probe_defers(output))

    return tuple(errors), tuple(contract_warnings), tuple(edge_contracts)


@dataclass(frozen=True, slots=True)
class _PossibleAdditions:
    """Fields a node whose contract waits on a file could add on a producer's path: never a guarantee.

    A missing-field check subtracts these from what it reports, because the
    runtime preflight decides them on the file's bytes. ``fields`` are the
    names the deferring nodes' config shapes fix (``deferred_created_fields``);
    ``unbounded`` means a deferring node on the path adds fields its config
    cannot name, so any missing field could be one of them. ``partly_unbounded``
    means such a node sits on the path but the result is bounded anyway (a
    closed schema after it, or an intersecting fan-in where another arm
    bounds it): the fields are still right to subtract, but what that node's
    constructed twin would vote is unknown, so the path does not NAME all it
    adds.
    """

    fields: frozenset[str] = frozenset()
    unbounded: bool = False
    partly_unbounded: bool = False

    def union(self, other: _PossibleAdditions) -> _PossibleAdditions:
        return _PossibleAdditions(
            self.fields | other.fields, self.unbounded or other.unbounded, self.partly_unbounded or other.partly_unbounded
        )

    def within(self, declared: frozenset[str]) -> _PossibleAdditions:
        """What survives a closed schema declaring ``declared``: nothing else passes it."""
        return _PossibleAdditions(declared if self.unbounded else self.fields & declared, partly_unbounded=self.has_unnamed)

    @property
    def has_unnamed(self) -> bool:
        """A deferring node on the path adds fields no config names."""
        return self.unbounded or self.partly_unbounded

    @property
    def named(self) -> bool:
        """Every deferring node on the path names what it adds, and at least one adds something."""
        return bool(self.fields) and not self.has_unnamed

    def among(self, missing: frozenset[str]) -> frozenset[str]:
        """The missing fields one of these could supply."""
        return missing if self.unbounded else missing & self.fields


_NO_POSSIBLE_ADDITIONS: Final = _PossibleAdditions()


def _key_field_held_in_file(options: object) -> bool:
    """``key_field`` (or a ``lookups[].key_field``) of a named-additions plugin is an attached file: the step READS that field."""
    if type(options) is not dict:
        return False
    if "key_field" in options and is_inline_content_reference(options["key_field"]):
        return True
    lookups = options["lookups"] if "lookups" in options else None
    return type(lookups) is list and any(
        type(lookup) is dict and "key_field" in lookup and is_inline_content_reference(lookup["key_field"]) for lookup in lookups
    )


def _deferred_contract_notice(node: NodeSpec) -> ValidationEntry:
    """The ``contract_probe_deferred`` notice: node, fields and fact, in two sentences, no content.

    Names come from the node's config shape (``deferred_created_fields``)
    only where they are certain; otherwise the notice says "the fields this
    step reads and adds" without naming any: the file may hold a field the
    step reads (``blob_text_expand.blob_ref_field``) as well as one it adds. It carries no repair hint: nothing on the
    node is wrong, and the runtime preflight decides the question.
    """
    plugin = node.plugin if node.plugin is not None else node.node_type
    created = deferred_created_fields(plugin, deep_thaw(node.options))
    if not created:
        fields = "the fields this step reads and adds"
    elif _key_field_held_in_file(deep_thaw(node.options)):
        fields = f"the key field it reads and the fields it adds ({', '.join(sorted(created))})"
    else:
        fields = f"the fields it adds ({', '.join(sorted(created))})"
    return ValidationEntry(
        f"node:{node.id}",
        f"Node '{node.id}' ({plugin}) reads an attached file that this check does not open, so {fields}, "
        "their types and whether they can be empty are checked before the run starts. No change is needed.",
        "medium",
        "contract_probe_deferred",
    )


def _deferred_sink_notice(output: OutputSpec) -> ValidationEntry:
    """``contract_probe_deferred`` for an output: the fields it requires are decided on the file's bytes."""
    return ValidationEntry(
        f"output:{output.name}",
        f"Output '{output.name}' ({output.plugin}) reads an attached file that this check does not open, so the fields "
        "it requires are checked before the run starts. No change is needed.",
        "medium",
        "contract_probe_deferred",
    )


def _serialize_composition_metadata(metadata: PipelineMetadata) -> CompositionMetadataPayload:
    """The metadata as its author wrote it: what a tool answer shows and ``set_pipeline`` accepts."""
    return {
        "name": _restore_metadata_name(metadata.name),
        "description": _restore_text(metadata.description, "metadata.description"),
    }


def serialize_stored_metadata(metadata: PipelineMetadata) -> StoredCompositionMetadataPayload:
    authored = _serialize_composition_metadata(metadata)
    stored: StoredCompositionMetadataPayload = {"name": authored["name"], "description": authored["description"]}
    if metadata.owed_decisions:
        stored["owed_decisions"] = {term: list(node_ids) for term, node_ids in metadata.owed_decisions.items()}
    return stored


def _serialize_composition_source(source: SourceSpec) -> CompositionSourcePayload:
    source_dict: CompositionSourcePayload = {
        "plugin": _restore_text(source.plugin, "source.plugin"),
        "on_success": _restore_text(source.on_success, "source.on_success"),
        "options": _write_config_object(source.options, "source.options"),
        "on_validation_failure": _restore_text(source.on_validation_failure, "source.on_validation_failure"),
    }
    # Optional fields serialise only when present so states authored
    # before ``description`` existed keep byte-identical dicts (and
    # therefore stable composition_content_hash values).
    if source.description is not None:
        source_dict["description"] = _restore_text(source.description, "source.description")
    return source_dict


def _serialize_composition_node(node: NodeSpec) -> CompositionNodePayload:
    node_dict: CompositionNodePayload = {
        "id": _restore_text(node.id, "node.id"),
        "node_type": _restore_node_type(node.node_type),
        "plugin": _restore_nullable_text(node.plugin, "node.plugin"),
        "input": _restore_text(node.input, "node.input"),
        "on_success": _restore_nullable_text(node.on_success, "node.on_success"),
        "on_error": _restore_nullable_text(node.on_error, "node.on_error"),
        "options": _write_config_object(node.options, "node.options"),
    }
    if node.condition is not None:
        node_dict["condition"] = _restore_text(node.condition, "node.condition")
    if node.routes is not None:
        node_dict["routes"] = _project_text_map(node.routes, "node.routes")
    if node.fork_to is not None:
        node_dict["fork_to"] = _project_text_array(node.fork_to, "node.fork_to")
    if node.branches is not None:
        node_dict["branches"] = _serialize_branches(node.branches)
    if node.policy is not None:
        node_dict["policy"] = _restore_text(node.policy, "node.policy")
    if node.merge is not None:
        node_dict["merge"] = _restore_text(node.merge, "node.merge")
    if node.trigger is not None:
        node_dict["trigger"] = _write_config_object(node.trigger, "node.trigger")
    if node.output_mode is not None:
        node_dict["output_mode"] = _restore_text(node.output_mode, "node.output_mode")
    if node.expected_output_count is not None:
        node_dict["expected_output_count"] = _restore_integer(node.expected_output_count, "node.expected_output_count")
    if node.timeout_seconds is not None:
        node_dict["timeout_seconds"] = _restore_finite_number(node.timeout_seconds, "node.timeout_seconds")
    if node.description is not None:
        node_dict["description"] = _restore_text(node.description, "node.description")
    if node.scope_name is not None:
        node_dict["scope_name"] = _restore_text(node.scope_name, "node.scope_name")
    if node.scope_opener is not None:
        node_dict["scope_opener"] = _restore_text(node.scope_opener, "node.scope_opener")
    if node.scope_policy is not None:
        node_dict["scope_policy"] = _restore_text(node.scope_policy, "node.scope_policy")
    return node_dict


def _serialize_composition_edge(edge: EdgeSpec) -> CompositionEdgePayload:
    return {
        "id": _restore_text(edge.id, "edge.id"),
        "from_node": _restore_text(edge.from_node, "edge.from_node"),
        "to_node": _restore_text(edge.to_node, "edge.to_node"),
        "edge_type": _restore_edge_type(edge.edge_type),
        "label": _restore_nullable_text(edge.label, "edge.label"),
    }


def _serialize_composition_output(output: OutputSpec) -> CompositionOutputPayload:
    output_dict: CompositionOutputPayload = {
        "name": _restore_text(output.name, "output.name"),
        "plugin": _restore_text(output.plugin, "output.plugin"),
        "options": _write_config_object(output.options, "output.options"),
        "on_write_failure": _restore_text(output.on_write_failure, "output.on_write_failure"),
    }
    if output.description is not None:
        output_dict["description"] = _restore_text(output.description, "output.description")
    return output_dict


@dataclass(frozen=True, slots=True, init=False)
class CompositionState:
    """Immutable, versioned snapshot of a pipeline under construction.

    Every edit produces a new instance with incremented version.
    All container fields are deep-frozen via freeze_fields().

    Attributes:
        sources: Named source roots keyed by stable composer/audit-visible name.
        nodes: Ordered tuple of transform, gate, aggregation, coalesce,
            row_union, and queue nodes.
        edges: Connections between nodes.
        outputs: Sink configurations.
        metadata: Pipeline name and description.
        version: Monotonically increasing per session, starting at 1.
    """

    nodes: tuple[NodeSpec, ...]
    edges: tuple[EdgeSpec, ...]
    outputs: tuple[OutputSpec, ...]
    metadata: PipelineMetadata
    version: int
    sources: Mapping[str, SourceSpec] = field(default_factory=dict)
    # Write-once memo slot for ``pipeline_proposal.composition_content_hash``:
    # the hash serializes the whole state, and preflight identity keys rebuild
    # it several times per composer turn. Content is immutable per instance,
    # and every mutation constructor (``replace``/``with_*``) re-runs
    # ``__init__``, which resets the memo — so a stale hash can never survive
    # onto a modified copy. Excluded from comparison and repr: it is derived
    # state, not composition content.
    _content_hash_memo: str | None = field(default=None, init=False, compare=False, repr=False)

    def __init__(
        self,
        *,
        nodes: tuple[NodeSpec, ...],
        edges: tuple[EdgeSpec, ...],
        outputs: tuple[OutputSpec, ...],
        metadata: PipelineMetadata,
        version: int,
        sources: Mapping[str, SourceSpec] | None = None,
        source: SourceSpec | None = None,
    ) -> None:
        version = _restore_version(version)
        if source is not None and sources:
            raise ValueError("CompositionState accepts either source or sources, not both")
        source_map = {"source": source} if source is not None else dict(sources or {})
        _restore_object(source_map, "composition.sources")
        object.__setattr__(self, "nodes", nodes)
        object.__setattr__(self, "edges", edges)
        object.__setattr__(self, "outputs", outputs)
        object.__setattr__(self, "metadata", metadata)
        object.__setattr__(self, "version", version)
        object.__setattr__(self, "sources", source_map)
        object.__setattr__(self, "_content_hash_memo", None)
        freeze_fields(self, "sources")

    # --- Mutation methods ---

    def with_source(self, source: SourceSpec) -> CompositionState:
        """Return new state with the default named source, version incremented."""
        return self.with_named_source("source", source)

    def without_source(self) -> CompositionState:
        """Return new state with all sources removed, version incremented."""
        return replace(self, sources={}, version=self.version + 1)

    def with_named_source(self, source_name: str, source: SourceSpec) -> CompositionState:
        """Add or replace a named source root. Version incremented."""
        validate_composer_source_name(source_name)
        sources = dict(self.sources)
        sources[source_name] = source
        return replace(self, sources=sources, version=self.version + 1)

    def without_named_source(self, source_name: str) -> CompositionState | None:
        """Remove one named source. Returns None if the source is not found."""
        if source_name not in self.sources:
            return None
        sources = dict(self.sources)
        del sources[source_name]
        return replace(self, sources=sources, version=self.version + 1)

    def with_node(self, node: NodeSpec) -> CompositionState:
        """Add or replace a node (matched by id). Version incremented."""
        existing_ids = [n.id for n in self.nodes]
        if node.id in existing_ids:
            # Replace at original position to preserve order
            idx = existing_ids.index(node.id)
            node_list = list(self.nodes)
            node_list[idx] = node
            nodes = tuple(node_list)
        else:
            # Append new node
            nodes = (*self.nodes, node)
        return replace(self, nodes=nodes, version=self.version + 1)

    def without_node(self, node_id: str) -> CompositionState | None:
        """Remove node by id. Returns None if node not found."""
        if not any(n.id == node_id for n in self.nodes):
            return None
        nodes = tuple(n for n in self.nodes if n.id != node_id)
        # Also remove edges referencing this node
        edges = tuple(e for e in self.edges if e.from_node != node_id and e.to_node != node_id)
        return replace(self, nodes=nodes, edges=edges, version=self.version + 1)

    def with_edge(self, edge: EdgeSpec) -> CompositionState:
        """Add or replace an edge (matched by id). Version incremented."""
        existing_ids = [e.id for e in self.edges]
        if edge.id in existing_ids:
            idx = existing_ids.index(edge.id)
            edge_list = list(self.edges)
            edge_list[idx] = edge
            edges = tuple(edge_list)
        else:
            edges = (*self.edges, edge)
        return replace(self, edges=edges, version=self.version + 1)

    def without_edge(self, edge_id: str) -> CompositionState | None:
        """Remove edge by id. Returns None if edge not found."""
        if not any(e.id == edge_id for e in self.edges):
            return None
        edges = tuple(e for e in self.edges if e.id != edge_id)
        return replace(self, edges=edges, version=self.version + 1)

    def with_output(self, output: OutputSpec) -> CompositionState:
        """Add or replace an output (matched by name). Version incremented."""
        existing_names = [o.name for o in self.outputs]
        if output.name in existing_names:
            idx = existing_names.index(output.name)
            output_list = list(self.outputs)
            output_list[idx] = output
            outputs = tuple(output_list)
        else:
            outputs = (*self.outputs, output)
        return replace(self, outputs=outputs, version=self.version + 1)

    def without_output(self, output_name: str) -> CompositionState | None:
        """Remove output by name. Returns None if output not found."""
        if not any(o.name == output_name for o in self.outputs):
            return None
        outputs = tuple(o for o in self.outputs if o.name != output_name)
        edges = tuple(e for e in self.edges if e.from_node != output_name and e.to_node != output_name)
        return replace(self, outputs=outputs, edges=edges, version=self.version + 1)

    def with_metadata(self, patch: PipelineMetadataPatch) -> CompositionState:
        """Replace the metadata fields that ``patch`` carries. Version incremented."""
        current = self.metadata
        name = patch["name"] if "name" in patch else current.name
        description = patch["description"] if "description" in patch else current.description
        return replace(self, metadata=replace(current, name=name, description=description), version=self.version + 1)

    # --- Serialization ---

    def to_dict(self) -> CompositionStatePayload:
        """Recursively unwrap frozen containers to plain Python types.

        Validates the current stored shape and projects owned configuration
        containers as plain JSON. Graph and plugin semantics are not checked.
        """

        return {
            "version": self.version,
            "metadata": serialize_stored_metadata(self.metadata),
            "sources": {name: _serialize_composition_source(source) for name, source in self.sources.items()},
            "nodes": [_serialize_composition_node(node) for node in self.nodes],
            "edges": [_serialize_composition_edge(edge) for edge in self.edges],
            "outputs": [_serialize_composition_output(output) for output in self.outputs],
        }

    @classmethod
    def from_dict(cls, data: object) -> Self:
        """Restore only the current stored composition envelope and its sections.

        Every refusal leaves as one ``CompositionRestoreError`` (subclasses kept),
        so callers classify an unreadable composition by a single owned type. A
        missing required field names that field; the original error is the cause.
        """
        try:
            return cls._restore(data)
        except CompositionRestoreError:
            raise
        except KeyError as exc:
            raise CompositionRestoreError(f"composition is missing required field {exc.args[0]!r}") from exc
        except (TypeError, ValueError, RecursionError) as exc:
            raise CompositionRestoreError(str(exc)) from exc

    @classmethod
    def _restore(cls, data: object) -> Self:
        d = _restore_object(data, "composition", allowed_fields={"version", "sources", "nodes", "edges", "outputs", "metadata"})
        raw_sources = _restore_object(d["sources"], "composition.sources")
        sources = {name: SourceSpec.from_dict(source) for name, source in raw_sources.items()}
        nodes = tuple(NodeSpec.from_dict(node) for node in _restore_array(d["nodes"], "composition.nodes"))
        edges = tuple(EdgeSpec.from_dict(edge) for edge in _restore_array(d["edges"], "composition.edges"))
        outputs = tuple(OutputSpec.from_dict(row) for row in _restore_array(d["outputs"], "composition.outputs"))
        return cls(
            sources=sources,
            nodes=nodes,
            edges=edges,
            outputs=outputs,
            metadata=PipelineMetadata.from_dict(d["metadata"]),
            version=_restore_version(d["version"]),
        )

    # --- Validation ---

    def validate(self) -> ValidationSummary:
        """Run Stage 1 composition-time validation.

        Owns the ``ValidationProbeCache`` for this walk: one validation-only
        transform instance per node, shared by the schema-contract and
        semantic stages and closed once here (elspeth-97b15928bc).
        """
        with ValidationProbeCache() as probe_cache:
            return self._validate_with_probe_cache(probe_cache)

    def _validate_with_probe_cache(self, probe_cache: ValidationProbeCache) -> ValidationSummary:
        """Run Stage 1 composition-time validation against ``probe_cache``.

        Pure function of the current state — no DAG build or session mutation.
        Returns ValidationSummary with is_valid and human-readable errors.
        """
        errors: list[ValidationEntry] = []
        _err = ValidationEntry  # local alias for brevity
        invalid_row_union_branch_nodes: set[str] = set()
        runtime_lineage_cache: dict[tuple[str, str], tuple[bool, tuple[NodeSpec, ...]]] = {}

        def runtime_connection_lineage(origin: str, target: str) -> tuple[bool, tuple[NodeSpec, ...]]:
            """Resolve one lineage query at most once during this validation walk."""
            cache_key = (origin, target)
            if cache_key not in runtime_lineage_cache:
                runtime_lineage_cache[cache_key] = _runtime_connection_lineage(origin, target, self.sources, self.nodes)
            return runtime_lineage_cache[cache_key]

        def check_nested_collectors(lineage: tuple[NodeSpec, ...], enclosing: str) -> None:
            """Use the same configured output shape as rule 5 on each proved branch."""
            for ancestor in lineage:
                if ancestor.node_type != "collector" or not ancestor.plugin:
                    continue
                try:
                    plugin = probe_cache.transform(ancestor.plugin, ancestor)
                except Exception as exc:
                    if not _is_config_probe_exception(exc):
                        raise
                    continue  # Plugin config errors have their own diagnostics.
                message = nested_collector_output_error(plugin, ancestor.id, enclosing)
                if message is not None:
                    errors.append(_err(f"node:{ancestor.id}", message, "high", "collector_nested_output_invalid"))

        # 1. Source exists
        if not self.sources:
            errors.append(_err("source", "No source configured.", "high", "no_source_configured"))
        for source_name in self.sources:
            source_name_error = _composer_source_name_validation_message(source_name)
            if source_name_error is not None:
                component = "source" if source_name == "source" else f"source:{source_name}"
                errors.append(_err(component, source_name_error, "high", "source_name_invalid"))
            errors.extend(_source_path_file_reference_errors(source_name, self.sources[source_name]))
            options = self.sources[source_name].options
            if "snapshot_for_resume" in options and (copy_error := input_copy_error(len(self.sources), options["snapshot_for_resume"])):
                component = "source" if source_name == "source" else f"source:{source_name}"
                errors.append(_err(component, copy_error, "high", "input_copy_requires_one_source"))

        # 1b. Every routing label the runtime settings model validates
        # (elspeth-2ed41f0a4a): connection/route/branch labels and sink names.
        errors.extend(_routing_label_errors(sources=self.sources, nodes=self.nodes, outputs=self.outputs))

        # 1c. Collection caps — ``ElspethSettings``/``GateSettings`` declare
        # them as pydantic ``Field(max_length=...)`` constraints, which reject
        # at settings load with no raise site of their own (elspeth-2ed41f0a4a).
        errors.extend(_collection_cap_errors(sources=self.sources, nodes=self.nodes, outputs=self.outputs))

        # 2. At least one output
        if not self.outputs:
            errors.append(_err("pipeline", "No sinks configured.", "high", "no_sinks_configured"))

        # 3. Edge references valid
        node_ids = {n.id for n in self.nodes}
        output_names = {o.name for o in self.outputs}
        valid_from = node_ids | set(self.sources) | {"source"}
        valid_to = node_ids | output_names
        for edge in self.edges:
            if edge.from_node not in valid_from:
                errors.append(
                    _err(
                        f"edge:{edge.id}",
                        f"Edge '{edge.id}' references unknown node '{edge.from_node}' as from_node.",
                        "high",
                        "edge_unknown_node",
                    )
                )
            if edge.to_node not in valid_to:
                errors.append(
                    _err(
                        f"edge:{edge.id}",
                        f"Edge '{edge.id}' references unknown node '{edge.to_node}' as to_node.",
                        "high",
                        "edge_unknown_node",
                    )
                )

        # 4. Node IDs unique and runtime-valid
        seen_node_ids: set[str] = set()
        # The runtime requires ONE namespace across every node kind, sources
        # and sinks (ElspethSettings.validate_globally_unique_node_names);
        # Stage 1 checked node-vs-node and queue-vs-source only
        # (elspeth-2ed41f0a4a census, 2026-08-17).
        source_names = frozenset(self.sources)
        for node in self.nodes:
            if node.id in seen_node_ids:
                errors.append(_err(f"node:{node.id}", f"Duplicate node ID: '{node.id}'.", "high", "duplicate_node_id"))
            elif node.id in output_names or (node.id in source_names and node.node_type != "queue"):
                other = "sink" if node.id in output_names else "source"
                errors.append(
                    _err(
                        f"node:{node.id}",
                        f"Node name '{node.id}' is used by both {node.node_type} and {other}. {UNIQUE_NODE_NAMES_RULE}",
                        "high",
                        "node_id_collides_with_source_or_sink",
                    )
                )
            node_id_message = _composer_node_id_validation_message(node.id, node.node_type)
            if node_id_message is not None:
                errors.append(ValidationEntry(f"node:{node.id}", node_id_message, "high", "node_id_invalid", rejected_name=node.id))
            if node.id == "source" or node.id.startswith("source:"):
                errors.append(
                    _err(
                        f"node:{node.id}",
                        f"Reserved node id '{node.id}' cannot use the source producer namespace.",
                        "high",
                        "reserved_node_id",
                    )
                )
            seen_node_ids.add(node.id)
            errors.extend(_nested_path_file_reference_errors(node))

        # 5. Output names unique
        seen_output_names: set[str] = set()
        for output in self.outputs:
            if output.name in seen_output_names:
                errors.append(_err(f"output:{output.name}", f"Duplicate output name: '{output.name}'.", "high", "duplicate_output_name"))
            seen_output_names.add(output.name)
            errors.extend(_sink_path_file_reference_errors(output))

        # 6. Edge IDs unique
        seen_edge_ids: set[str] = set()
        for edge in self.edges:
            if edge.id in seen_edge_ids:
                errors.append(_err(f"edge:{edge.id}", f"Duplicate edge ID: '{edge.id}'.", "high", "duplicate_edge_id"))
            seen_edge_ids.add(edge.id)

        # 7. Node type field consistency
        # Every aggregation trigger that parses, keyed by node id: the derived
        # row_union downstream-group rule below consults this instead of
        # re-parsing, so a malformed trigger is decided exactly once (by the
        # intrinsic check that reports it).
        parsed_aggregation_triggers: dict[str, TriggerConfig] = {}
        for node in self.nodes:
            if node.node_type not in COMPOSER_NODE_TYPES:
                expected = ", ".join(sorted(COMPOSER_NODE_TYPES))
                errors.append(
                    _err(
                        f"node:{node.id}",
                        f"Node '{node.id}' has unknown node_type '{node.node_type}'. Expected one of: {expected}.",
                        "high",
                        "unknown_node_type",
                    )
                )
                continue

            # Authored pipeline_decision reviews must use a registered decision
            # term: the resolve-side artifact-hash registry raises on unknown
            # terms, so a novel term mints an unresolvable review event and
            # wedges the session at the run gate. The requirement payload is
            # parsed at ONE boundary — see the helper's decorator.
            errors.extend(_unregistered_pipeline_decision_term_errors(node))

            batch_placement_error = _batch_aware_placement_error(node.id, node.node_type, node.plugin, node.output_mode, node.trigger)
            if batch_placement_error is not None:
                errors.append(_err(f"node:{node.id}", batch_placement_error, "high", "batch_transform_misplaced"))

            batch_required_error = _batch_aware_required_input_fields_error(node.id, node.plugin, node.options)
            if batch_required_error is not None:
                errors.append(_err(f"node:{node.id}", batch_required_error, "high", "batch_required_fields_invalid"))

            abuse_contact_error = _validate_web_scrape_abuse_contact_not_reserved(node)
            if abuse_contact_error is not None:
                errors.append(abuse_contact_error)
            errors.extend(_validate_web_scrape_http_identity_not_placeholder(node))

            # The catalog hides this reserved option, but authored state can
            # still contain it. Match the runtime's disabled auth boundary
            # before reporting that an authenticated pipeline is runnable.
            if node.plugin == "web_scrape" and "auth" in node.options and node.options["auth"] is not None:
                errors.append(
                    _err(
                        f"node:{node.id}",
                        "Authenticated web_scrape is unavailable until response evidence is secret safe. Remove the auth option.",
                        "high",
                        "web_scrape_auth_unavailable",
                    )
                )

            errors.extend(_validate_llm_prompt_roles_present(node))
            errors.extend(_validate_prompt_template_variable_bindings(node))
            errors.extend(_validate_multi_query_template_variable_bindings(node))
            errors.extend(_validate_multi_query_required_input_columns(node))
            errors.extend(_validate_multi_query_generated_input_requirements(node))

            # ``timeout_seconds`` is a top-level structural-barrier field.
            # Queue rejects it through queue_node_contract_error below so every
            # queue consumer shares the same canonical-shape guard.
            if node.timeout_seconds is not None and node.node_type not in (*_TIMEOUT_ACCEPTING_NODE_TYPES, "queue"):
                accepting = " and ".join(_TIMEOUT_ACCEPTING_NODE_TYPES)
                errors.append(
                    _err(
                        f"node:{node.id}",
                        f"Node '{node.id}' of type '{node.node_type}' does not accept top-level timeout_seconds; "
                        f"only {accepting} nodes accept that field.",
                        "high",
                        "node_timeout_unsupported",
                    )
                )

            # scope_* fields belong to collector nodes only. Queues are
            # excluded here because queue_node_contract_error — the single
            # source of truth for the canonical queue shape, shared with the
            # YAML generator — already rejects them there.
            if node.node_type not in ("collector", "queue"):
                scope_fields_present = sorted(
                    name
                    for name, value in (
                        ("scope_name", node.scope_name),
                        ("scope_opener", node.scope_opener),
                        ("scope_policy", node.scope_policy),
                    )
                    if value is not None
                )
                if scope_fields_present:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Node '{node.id}' of type '{node.node_type}' does not accept collector scope "
                            f"field(s): {scope_fields_present}; only collector nodes carry "
                            "scope_name/scope_opener/scope_policy.",
                            "high",
                            "node_scope_fields_unsupported",
                        )
                    )

            structural_plugin_error = structural_node_plugin_error(node)
            if structural_plugin_error is not None:
                errors.append(_err(f"node:{node.id}", structural_plugin_error, "high", "structural_node_plugin_forbidden"))

            if node.node_type == "gate":
                # ``GateSettings`` is a built-in structural contract with no
                # options field, and ``_lower_gate_nodes`` never emits
                # NodeSpec.options, so a runtime-looking gate option is
                # authored state that disappears before the pipeline runs —
                # the gate analogue of ``coalesce_config_invalid``. Unlike a
                # coalesce, a gate legitimately carries web-only authoring
                # metadata (a ``gate_condition_authored`` pipeline_decision
                # row rides in ``interpretation_requirements``), which lowering
                # strips by design, so only keys outside that set are refused.
                # Local import: interpretation_state imports NodeSpec from here.
                from elspeth.web.interpretation_state import AUTHORING_METADATA_OPTION_KEYS

                stray_gate_option_keys = sorted(key for key in node.options if key not in AUTHORING_METADATA_OPTION_KEYS)
                if stray_gate_option_keys:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Gate '{node.id}' does not accept options {stray_gate_option_keys}; a gate is configured "
                            "only by condition, routes, fork_to, and on_error.",
                            "high",
                            "gate_config_invalid",
                        )
                    )
                if not node.on_error or not node.on_error.strip():
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Gate '{node.id}' needs on_error. " + on_error_guidance(node.input, self.sources, self.nodes),
                            "high",
                            "gate_missing_on_error",
                        )
                    )
                if node.condition is None:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Gate '{node.id}' is missing required field 'condition'.",
                            "high",
                            "gate_missing_condition",
                        )
                    )
                else:
                    # Validate expression content — defense-in-depth catches
                    # malformed conditions from any entry path (including
                    # session deserialization).
                    expr_error = _validate_gate_expression(node.condition)
                    if expr_error is not None:
                        errors.append(_err(f"node:{node.id}", f"Gate '{node.id}': {expr_error}", "high", "gate_condition_invalid"))
                    elif node.routes is not None:
                        # Route-label / condition-return-type parity — mirror of
                        # GateSettings.validate_boolean_routes so the composer does
                        # not green-light a pipeline runtime config later rejects.
                        parity_error = _validate_gate_route_parity(node.condition, node.routes)
                        if parity_error is not None:
                            errors.append(
                                _err(f"node:{node.id}", f"Gate '{node.id}': {parity_error}", "high", "gate_route_labels_mismatch")
                            )
                if node.routes is None:
                    errors.append(
                        _err(f"node:{node.id}", f"Gate '{node.id}' is missing required field 'routes'.", "high", "gate_missing_routes")
                    )
                elif not node.routes:
                    # GateSettings.validate_routes requires at least one entry;
                    # an empty mapping is a deterministic runtime rejection.
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Gate '{node.id}' routes must have at least one entry.",
                            "high",
                            "gate_routes_empty",
                        )
                    )
                else:
                    # Mirror GateSettings.validate_fork_consistency: 'fork'
                    # route destinations and fork_to require each other.
                    has_fork_route = any(target == _FORK_ROUTE_TARGET for target in node.routes.values())
                    if has_fork_route and not node.fork_to:
                        errors.append(
                            _err(
                                f"node:{node.id}",
                                f"Gate '{node.id}' routes to 'fork' but fork_to is missing: fork_to is required "
                                "when any route destination is 'fork'.",
                                "high",
                                "gate_fork_route_without_fork_to",
                            )
                        )
                    if node.fork_to and not has_fork_route:
                        errors.append(
                            _err(
                                f"node:{node.id}",
                                f"Gate '{node.id}' declares fork_to but no route destination is 'fork': "
                                "fork_to is only valid when a route destination is 'fork'.",
                                "high",
                                "gate_fork_to_without_fork_route",
                            )
                        )
                    # An EMPTY fork_to is not "no fork" — the runtime settings
                    # model rejects it (GateSettings.validate_fork_to_labels)
                    # and, before that guard existed, it crashed the DAG
                    # builder (elspeth-2ed41f0a4a). Both consistency checks
                    # above read ``()`` as falsy, so this needs its own arm.
                    if node.fork_to is not None and len(node.fork_to) == 0:
                        errors.append(
                            _err(
                                f"node:{node.id}",
                                f"Gate '{node.id}' fork_to must not be an empty list; omit it (or use null) for no fork.",
                                "high",
                                "gate_fork_to_empty",
                            )
                        )
            elif node.node_type == "transform":
                # Negative constraints — transforms must not have gate fields
                if node.condition is not None:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Transform '{node.id}' must not have 'condition' field.",
                            "high",
                            "transform_unexpected_condition",
                        )
                    )
                if node.routes is not None:
                    errors.append(
                        _err(
                            f"node:{node.id}", f"Transform '{node.id}' must not have 'routes' field.", "high", "transform_unexpected_routes"
                        )
                    )
                # Positive constraints — engine requires these as non-empty strings
                # (TransformSettings.plugin, .on_success, .on_error in config.py
                #  — field validators call .strip() and reject empty/blank)
                if not node.plugin:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Transform '{node.id}' is missing required field 'plugin'.",
                            "high",
                            "transform_missing_plugin",
                        )
                    )
                if not node.on_success or not node.on_success.strip():
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Transform '{node.id}' is missing required field 'on_success'.",
                            "high",
                            "transform_missing_on_success",
                        )
                    )
                if not node.on_error or not node.on_error.strip():
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Transform '{node.id}' is missing required field 'on_error'.",
                            "high",
                            "transform_missing_on_error",
                        )
                    )
            elif node.node_type == "coalesce":
                # ``CoalesceSettings`` is a built-in structural contract and
                # has no plugin options field.  The YAML generator therefore
                # cannot lower NodeSpec.options for this node kind.  Refuse
                # any non-empty mapping here instead of validating authored
                # metadata that disappears before runtime (elspeth-15b400881f).
                if node.options:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Coalesce '{node.id}' does not accept options; author branches, policy, merge, and optional timeout_seconds instead.",
                            "high",
                            "coalesce_config_invalid",
                        )
                    )
                if node.branches is None:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Coalesce '{node.id}' is missing required field 'branches'.",
                            "high",
                            "coalesce_missing_branches",
                        )
                    )
                elif len(dict.fromkeys(_coalesce_branch_names(node.branches))) < 2:
                    # ``CoalesceSettings.branches`` is ``Field(min_length=2)`` —
                    # a DECLARATIVE constraint, so no raise site names it and
                    # the AST census could not see it; found by probe
                    # (elspeth-2ed41f0a4a, 2026-08-17). A one-branch coalesce
                    # merges nothing and the runtime refuses it at settings load.
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Coalesce '{node.id}' requires at least two branches.",
                            "high",
                            "coalesce_branches_invalid",
                        )
                    )
                if node.branches is not None:
                    # Direct construction can supply non-text branch names or connections that NodeSpec.from_dict rejects.
                    for branch_name, connection_name in zip(
                        _coalesce_branch_names(node.branches),
                        _coalesce_branch_connections(node.branches),
                        strict=True,
                    ):
                        for value, field_label in (
                            (branch_name, "branch name"),
                            (connection_name, f"branch '{branch_name}' input connection"),
                        ):
                            if type(value) is not str:
                                errors.append(
                                    _err(
                                        f"node:{node.id}",
                                        f"Coalesce {field_label} must be a string (got {type(value).__name__}).",
                                        "high",
                                        "coalesce_branches_invalid",
                                    )
                                )
                # Mirror the engine's closed vocabularies (core/config.py
                # CoalesceSettings) at composition time: a committed value
                # outside them passes composer validation but fails engine
                # pre-run validation — valid-but-not-runnable. An UNSET policy
                # is not one of those values: ``__post_init__`` has already
                # normalised it to the runtime's own default.
                #
                # A value INSIDE the runtime vocabulary can still be unrunnable
                # as authored (elspeth-2ed41f0a4a census, 2026-08-17). The
                # runtime couples ``quorum`` to ``quorum_count`` and ``select``
                # to ``select_branch`` (``CoalesceSettings.validate_policy_requirements``
                # / ``validate_merge_requirements``); ``NodeSpec`` carries
                # neither field and the YAML importer lists both as
                # unsupported, so those two menu items can NEVER run from this
                # surface and are rejected outright with the reason. ``best_effort``
                # is coupled to ``timeout_seconds``, which NodeSpec CAN carry, so
                # that one is a plain coupling check.
                if node.policy == "quorum":
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Coalesce '{node.id}' policy 'quorum' requires quorum_count, which the composer cannot author. "
                            "Use require_all, best_effort (with timeout_seconds), or first.",
                            "high",
                            "coalesce_policy_quorum_unsupported",
                        )
                    )
                elif node.policy not in COMPOSER_COALESCE_POLICIES:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Coalesce '{node.id}' policy {node.policy!r} is not a valid policy. "
                            f"Valid values: {', '.join(COMPOSER_COALESCE_POLICIES)}.",
                            "high",
                            "coalesce_policy_invalid",
                        )
                    )
                if node.policy == "best_effort" and node.timeout_seconds is None:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Coalesce '{node.id}': best_effort policy requires timeout_seconds.",
                            "high",
                            "coalesce_best_effort_requires_timeout",
                        )
                    )
                if node.merge == "select":
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Coalesce '{node.id}' merge 'select' requires select_branch, which the composer cannot author. "
                            "Use union or nested.",
                            "high",
                            "coalesce_merge_select_unsupported",
                        )
                    )
                elif node.merge is not None and node.merge not in COMPOSER_COALESCE_MERGES:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Coalesce '{node.id}' merge {node.merge!r} is not a valid merge mode. "
                            f"Valid values: {', '.join(COMPOSER_COALESCE_MERGES)}.",
                            "high",
                            "coalesce_merge_invalid",
                        )
                    )
                if node.timeout_seconds is not None and _timeout_seconds_is_invalid(node.timeout_seconds):
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Coalesce '{node.id}' timeout_seconds must be a finite positive number or None.",
                            "high",
                            "coalesce_timeout_invalid",
                        )
                    )
            elif node.node_type == "row_union":
                try:
                    if not node.id or not node.id.strip():
                        raise ValueError("row_union name must not be empty")
                    row_union_name = node.id
                    _validate_max_length(
                        row_union_name,
                        field_label="row_union name",
                        max_length=_MAX_NODE_NAME_LENGTH,
                    )
                    _validate_node_name_chars(row_union_name, field_label="row_union name")
                    if row_union_name in _RESERVED_EDGE_LABELS:
                        raise ValueError(f"row_union name '{row_union_name}' is reserved. Reserved: {sorted(_RESERVED_EDGE_LABELS)}")
                    if row_union_name.startswith("__"):
                        raise ValueError(f"row_union name '{row_union_name}' starts with '__', which is reserved for system edges")
                except ValueError as exc:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            str(exc),
                            "high",
                            "row_union_name_invalid",
                        )
                    )

                forbidden = {
                    "plugin": node.plugin,
                    "on_error": node.on_error,
                    "condition": node.condition,
                    "routes": node.routes,
                    "fork_to": node.fork_to,
                    "policy": node.policy,
                    "merge": node.merge,
                    "trigger": node.trigger,
                    "output_mode": node.output_mode,
                    "expected_output_count": node.expected_output_count,
                }
                present = sorted(name for name, value in forbidden.items() if value is not None)
                if node.options:
                    present.append("options")
                if present:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"row_union '{node.id}' does not accept field(s): {sorted(present)}.",
                            "high",
                            "row_union_config_invalid",
                        )
                    )

                branch_names = _coalesce_branch_names(node.branches)
                branch_connections = _coalesce_branch_connections(node.branches)
                if len(branch_names) < 2:
                    invalid_row_union_branch_nodes.add(node.id)
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"row_union '{node.id}' requires at least two ordered branches.",
                            "high",
                            "row_union_branches_invalid",
                        )
                    )
                elif any(branch_name in branch_names[:index] for index, branch_name in enumerate(branch_names)):
                    invalid_row_union_branch_nodes.add(node.id)
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"row_union '{node.id}' branch aliases must be unique.",
                            "high",
                            "row_union_branches_invalid",
                        )
                    )

                for branch_name, connection_name in zip(branch_names, branch_connections, strict=True):
                    for value, field_label, allow_discard in (
                        (branch_name, "branch name", True),
                        (connection_name, f"branch '{branch_name}' input connection", False),
                    ):
                        try:
                            if type(value) is not str or not value.strip():
                                raise ValueError(f"row_union {field_label} must be a non-empty string")
                            _validate_connection_or_sink_name(
                                value,
                                field_label=f"row_union {field_label}",
                                allow_discard=allow_discard,
                            )
                        except ValueError as exc:
                            invalid_row_union_branch_nodes.add(node.id)
                            errors.append(
                                _err(
                                    f"node:{node.id}",
                                    str(exc),
                                    "high",
                                    "row_union_branch_invalid",
                                )
                            )

                if branch_connections and node.input != branch_connections[0]:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"row_union '{node.id}' input must equal its first branch connection "
                            f"'{branch_connections[0]}'; input is only a serialization placeholder.",
                            "high",
                            "row_union_input_mismatch",
                        )
                    )

                if type(node.on_success) is not str or not node.on_success.strip():
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"row_union '{node.id}' requires a non-empty on_success processing connection.",
                            "high",
                            "row_union_on_success_invalid",
                        )
                    )
                else:
                    try:
                        _validate_connection_or_sink_name(
                            node.on_success,
                            field_label="row_union on_success connection name",
                        )
                    except ValueError as exc:
                        errors.append(
                            _err(
                                f"node:{node.id}",
                                str(exc),
                                "high",
                                "row_union_on_success_invalid",
                            )
                        )

                if node.timeout_seconds is not None and _timeout_seconds_is_invalid(node.timeout_seconds):
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"row_union '{node.id}' timeout_seconds must be a finite positive number or None.",
                            "high",
                            "row_union_timeout_invalid",
                        )
                    )
            elif node.node_type == "aggregation":
                if not node.plugin:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Aggregation '{node.id}' is missing required field 'plugin'.",
                            "high",
                            "aggregation_missing_plugin",
                        )
                    )
                # Engine requires on_error as non-empty string
                # (AggregationSettings.on_error in config.py)
                if not node.on_error or not node.on_error.strip():
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Aggregation '{node.id}' is missing required field 'on_error'.",
                            "high",
                            "aggregation_missing_on_error",
                        )
                    )
                # Runtime treats a missing/empty trigger as end-of-source-only.
                # If early triggers are present, validate them through the same
                # TriggerConfig parser used by settings load.
                if node.trigger is not None:
                    parsed_trigger, trigger_error = _parse_aggregation_trigger(node.id, node.trigger)
                    if trigger_error is not None:
                        errors.append(trigger_error)
                    if parsed_trigger is not None:
                        parsed_aggregation_triggers[node.id] = parsed_trigger
                # output_mode must be a valid OutputMode value when present.
                # Both the test AND the message derive from the enum, never
                # restate it: a hand-listed tuple here made OutputMode a third
                # vocabulary beside this check and the upsert_node wire enum, so
                # growing the enum would have left this rejecting a value the
                # wire advertises while the message named only the old two
                # (elspeth-30dc596c79). Same shape as _SCOPE_POLICY_VOCABULARY.
                valid_output_modes = tuple(member.value for member in OutputMode)
                if node.output_mode is not None and node.output_mode not in valid_output_modes:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Aggregation '{node.id}' output_mode must be "
                            f"{' or '.join(repr(mode) for mode in valid_output_modes)}, got '{node.output_mode}'.",
                            "high",
                            "aggregation_output_mode_invalid",
                        )
                    )
                else:
                    mode = OutputMode.TRANSFORM if node.output_mode is None else OutputMode(node.output_mode)
                    count_error = mode.expected_output_count_error(node.expected_output_count)
                    if count_error is not None:
                        errors.append(_err(f"node:{node.id}", count_error, "high", "aggregation_expected_output_count_mode_invalid"))
            elif node.node_type == "queue":
                # Intrinsic (topology-free) queue shape: id == input, no
                # plugin/routing, description-only options (elspeth-a5b86149d4).
                # Producer/consumer/namespace checks run in the queue-structure
                # block after connection completeness.
                queue_error = queue_node_contract_error(node)
                if queue_error is not None:
                    errors.append(_err(f"node:{node.id}", queue_error, "high", "queue_config_invalid"))
            elif node.node_type == "collector":
                errors.extend(_collector_intrinsic_errors(node, nodes=self.nodes))
                opener = next((candidate for candidate in self.nodes if candidate.id == node.scope_opener), None)
                if opener is not None and opener.node_type == "transform" and opener.on_success:
                    is_downstream, lineage = runtime_connection_lineage(opener.on_success, node.input)
                    if is_downstream:
                        check_nested_collectors(lineage, node.id)

        errors.extend(_collector_scope_topology_errors(self.nodes))
        errors.extend(_validate_runtime_route_destinations(self.sources, self.nodes, self.outputs))
        errors.extend(_validate_edge_route_contract(self.sources, self.nodes, self.outputs, self.edges))

        # 8. Connection completeness
        runtime_connections = _runtime_connection_targets(self.sources, self.nodes)
        for candidate in self.nodes:
            if candidate.node_type != "gate" or candidate.fork_to is None:
                continue
            duplicate_branches = sorted(branch for branch, count in Counter(candidate.fork_to).items() if count > 1)
            if duplicate_branches:
                errors.append(
                    _err(
                        f"node:{candidate.id}",
                        f"Gate '{candidate.id}' has duplicate fork branches: {duplicate_branches}. Each fork branch name must be unique.",
                        "high",
                        "gate_duplicate_fork_branch",
                    )
                )
        gate_fork_branches_by_id = {
            candidate.id: frozenset(candidate.fork_to)
            for candidate in self.nodes
            if candidate.node_type == "gate" and candidate.fork_to is not None
        }
        gate_fork_branches = {branch for branches in gate_fork_branches_by_id.values() for branch in branches}

        # Fork branch names are GLOBALLY unique across gates (builder.py
        # "Fork branch '{}' is declared by multiple gates"). The
        # duplicate-producer accounting catches most of this incidentally, but
        # it deliberately skips branch names that are also SINK names — so two
        # gates each forking to ['main', 'other'] over declared sinks validated
        # green (elspeth-2ed41f0a4a census, 2026-08-17). Check the rule
        # directly, in gate declaration order, so the report matches the
        # runtime's "'first' and 'second'".
        fork_branch_owner: dict[str, str] = {}
        for candidate in self.nodes:
            if candidate.node_type != "gate" or candidate.fork_to is None:
                continue
            for branch in dict.fromkeys(candidate.fork_to):
                if branch in fork_branch_owner and fork_branch_owner[branch] != candidate.id:
                    owner = fork_branch_owner[branch]
                    errors.append(
                        _err(
                            f"node:{candidate.id}",
                            f"Fork branch '{branch}' is declared by multiple gates: '{owner}' and '{candidate.id}'. "
                            "Fork branch names must be globally unique across all gates.",
                            "high",
                            "fork_branch_declared_by_multiple_gates",
                        )
                    )
                    continue
                fork_branch_owner[branch] = candidate.id

        # Mirror the engine's one-barrier-per-fork-branch rule. The DAG builder
        # raises GraphValidationError when a branch name is claimed twice —
        # by two coalesces, by a coalesce and a row_union, or by two row_unions
        # ("Each fork branch can only join at one barrier"): the branch's
        # arrival is delivered to exactly one barrier's pending map, so a
        # second claimant has no runtime meaning. The engine compares raw
        # branch NAMES before any reachability reasoning, so this check is
        # unconditional too — a dual claim is invalid whether or not the
        # aliases resolve to a gate fork_to. This is a cross-node TOPOLOGY
        # finding, so it carries its own code rather than either barrier's
        # intrinsic node-shape code: completing one barrier from an unrelated
        # node must not roll that node's mutation back.
        barrier_claimants: dict[str, list[str]] = {}
        for node in self.nodes:
            if node.node_type not in ("coalesce", "row_union"):
                continue
            # dict.fromkeys dedupes within a single barrier: a repeated alias
            # inside one node is that node's own intrinsic branches error.
            for branch_alias in dict.fromkeys(_coalesce_branch_names(node.branches)):
                barrier_claimants.setdefault(branch_alias, []).append(node.id)
        for branch_alias, claimants in barrier_claimants.items():
            if len(claimants) < 2:
                continue
            # Name two claimants and count the rest: the message must not grow with the graph.
            named = f"'{claimants[0]}' and '{claimants[1]}'"
            if len(claimants) > 2:
                named = f"'{claimants[0]}', '{claimants[1]}' and {len(claimants) - 2} more"
            errors.append(
                _err(
                    f"node:{claimants[1]}",
                    f"Fork branch '{branch_alias}' is claimed by more than one barrier: {named}. "
                    "Resubmit the complete set_pipeline proposal with each barrier closing one bound fork's complete roster "
                    "of at least two branches. Remove or replace each stray claim. Set row_union.input to the first branch connection. "
                    "For separate barriers sharing a fork, use an unbound fan-out outside all bound regions. Give each arm its own fork gate "
                    f"with globally unique branch names and preserve its processing. {NESTED_MERGE_FIELDS_REWIRE}",
                    "high",
                    "fork_branch_multiple_barriers",
                )
            )

        # Stage-1 mirror of the DAG builder's whole-roster fork closure rule
        # (core/dag/builder.py "WHOLE-ROSTER FORK CLOSURE", spec §7 rule 2 /
        # ruling 23): a fork gate is either fully bound — every fork_to
        # branch closes at the SAME barrier, roster-equal — or fully unbound
        # (pure fan-out to sinks). Reuses gate_fork_branches_by_id and
        # barrier_claimants computed above; a branch claimed by >1 barrier is
        # already reported by fork_branch_multiple_barriers above, so this
        # picks the first claimant and does not duplicate that finding.
        barrier_node_by_id = {node.id: node for node in self.nodes if node.node_type in ("coalesce", "row_union")}
        fork_closure_sink_names = {output.name for output in self.outputs}
        # Fourth path (spec §7 E2): a branch consumed by an ordinary
        # downstream transform/gate is unbound (pure fan-out), same as a
        # direct sink match — mirrors builder.py's WHOLE-ROSTER FORK CLOSURE,
        # which classifies unbound identically regardless of WHY it is
        # unbound (sink match vs. consumer-fed).
        fork_closure_consumer_fed_inputs = {node.input for node in self.nodes if node.node_type in ("transform", "gate")}
        # closer_gate_rosters accumulates every fork gate that contributes a
        # branch to a given closer, checked in one closer-centric pass below
        # rather than per-gate — mirrors core/dag/builder.py's rule-2
        # restructuring (maintainer ruling 2026-08-23): a closer whose
        # roster is produced by more than one gate can never equal any
        # single contributing gate's own fork_to, so a per-gate compare
        # would let a multi-gate roster whose union happens to equal the
        # declared set slip through as "legal".
        closer_gate_rosters: dict[str, dict[str, list[str]]] = {}
        for gate_id, fork_branches in gate_fork_branches_by_id.items():
            closer_labels: dict[str, str] = {}
            unbound_branches: list[str] = []
            for branch in fork_branches:
                if branch in barrier_claimants and barrier_claimants[branch]:
                    branch_claimants = barrier_claimants[branch]
                    first_claimant = branch_claimants[0]
                    claimant_node = barrier_node_by_id[first_claimant] if first_claimant in barrier_node_by_id else None
                    claimant_kind = claimant_node.node_type if claimant_node is not None else "coalesce"
                    closer_labels[branch] = f"{claimant_kind}:{first_claimant}"
                elif branch in fork_closure_sink_names or branch in fork_closure_consumer_fed_inputs:
                    unbound_branches.append(branch)
                # Neither a barrier alias, a sink name, nor a downstream
                # consumer: an undeclared destination, owned by the
                # runtime-connection/edge-route checks elsewhere in this
                # method. Skip it here rather than report a misleading
                # mixed-closure/roster finding on top.
            if closer_labels and unbound_branches:
                errors.append(
                    _err(
                        f"node:{gate_id}",
                        f"Fork gate '{gate_id}' has mixed closure: branches {sorted(closer_labels)} close at a "
                        f"barrier while branches {sorted(unbound_branches)} go direct to a sink or an ordinary "
                        "consumer. A fork is either "
                        "fully bound — every declared branch flows to the fork's single closer — or fully "
                        "unbound (pure fan-out). Route every branch to the closer, or none (spec §7 rule 2).",
                        "high",
                        "fork_mixed_closure_invalid",
                    )
                )
                continue
            distinct_closers = sorted(set(closer_labels.values()))
            if len(distinct_closers) > 1:
                errors.append(
                    _err(
                        f"node:{gate_id}",
                        f"Fork gate '{gate_id}' closes at multiple barriers: {distinct_closers}. "
                        "A fork closes entirely at ONE closer (spec §7 rule 2). Split into nested forks — an "
                        "outer pure fan-out whose branches each contain their own fork→closer pair.",
                        "high",
                        "fork_multiple_closers_invalid",
                    )
                )
                continue
            if len(distinct_closers) == 1:
                closer_label = distinct_closers[0]
                if closer_label not in closer_gate_rosters:
                    closer_gate_rosters[closer_label] = {}
                closer_gate_rosters[closer_label][gate_id] = sorted(fork_branches)

        # Roster equality, checked once per CLOSER across every contributing
        # gate. "One gate, no orphans" is the only legal shape: mixed
        # closure and multi-closer splits are already ruled out above, so a
        # single contributing gate's own roster is always a subset of the
        # closer's declared roster — legality collapses to that one case.
        for closer_label, gate_rosters in closer_gate_rosters.items():
            closer_kind, _, closer_id = closer_label.partition(":")
            closer_node = barrier_node_by_id[closer_id] if closer_id in barrier_node_by_id else None
            declared = set(_coalesce_branch_names(closer_node.branches)) if closer_node is not None else set()
            produced: set[str] = set()
            for roster in gate_rosters.values():
                produced.update(roster)
            orphaned = sorted(declared - produced)
            if len(gate_rosters) == 1 and not orphaned:
                # Whole-roster fork closure holds — this pair is a candidate
                # bound region. Stage-1 mirror of spec §7 rule 4's sink-inside
                # limb only (backward walk + no-path limb `abstains`; see
                # generation.py's parity note): a plain in-region routing
                # gate can still leak straight to a sink without ever
                # forking, exactly the shape rule 2 above cannot see.
                if closer_node is not None:
                    _gate_id, roster = next(iter(gate_rosters.items()))
                    # F1 anchor fix (review, 2026-08-23): widen the seed set
                    # with any of the gate's OWN non-fork route targets that
                    # are themselves backward-reachable from the closer — the
                    # roster-only seed missed an intermediate non-fork gate
                    # re-entering the region before the closer, the same
                    # blind spot the runtime walk had.
                    widened_roster = list(roster)
                    gate_node = next((n for n in self.nodes if n.id == _gate_id), None)
                    if gate_node is not None and gate_node.routes is not None:
                        backward_reach = _closer_backward_reach_connections(self.nodes, closer_node)
                        for route_target in gate_node.routes.values():
                            if route_target in (_DISCARD_ROUTE_TARGET, _FORK_ROUTE_TARGET, *roster):
                                continue
                            if route_target in backward_reach and route_target not in widened_roster:
                                widened_roster.append(route_target)
                    sink_hit = _fork_branch_reaches_sink_before_closer(widened_roster, closer_id, self.nodes, fork_closure_sink_names)
                    if sink_hit is not None:
                        errors.append(
                            _err(
                                f"node:{closer_id}",
                                f"A path inside bound group '{closer_id}' (fork branches {roster}) reaches sink "
                                f"'{sink_hit}' before the group's closer. {BOUND_REGION_EXIT_RULE} "
                                f"Route the in-region chain to '{closer_id}' and move the sink after it.",
                                "high",
                                "bound_region_sink_inside",
                            )
                        )
                continue
            closer_word = "Coalesce" if closer_kind == "coalesce" else "row_union"
            gate_summary = "; ".join(f"'{name}' declares {roster}" for name, roster in sorted(gate_rosters.items()))
            orphan_clause = f"; no gate produces {orphaned}" if orphaned else ""
            errors.append(
                _err(
                    f"node:{closer_id}",
                    f"{closer_word} '{closer_id}' roster mismatch: closer declares {sorted(declared)}, "
                    f"drawn from {len(gate_rosters)} fork gate(s): {gate_summary}{orphan_clause}. Whole-roster "
                    f"closure requires the closer's branches to come from exactly ONE gate's fork_to, with the "
                    f"rosters exactly equal (spec §7 rule 2).",
                    "high",
                    "fork_roster_mismatch",
                )
            )

        for node in self.nodes:
            if node.node_type == "coalesce":
                missing_branches = sorted(
                    branch for branch in _coalesce_branch_connections(node.branches) if branch not in runtime_connections
                )
                if missing_branches:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Coalesce '{node.id}' branches {missing_branches} are not reachable from any runtime connection.",
                            "high",
                            "coalesce_branch_unreachable",
                        )
                    )
                # Branch ALIASES (the mapping keys) must each be a gate
                # fork_to name — the row_union twin of this rule already
                # existed (``row_union_branch_alias_unreachable``); the
                # coalesce side checked only the VALUES against runtime
                # connections, so a coalesce declaring a branch no gate forks
                # validated green and died at the DAG build ("Coalesce '{}'
                # declares branch '{}', but no gate produces this branch";
                # elspeth-2ed41f0a4a census, 2026-08-17).
                missing_aliases = sorted(
                    branch for branch in dict.fromkeys(_coalesce_branch_names(node.branches)) if branch not in gate_fork_branches
                )
                if missing_aliases:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"Coalesce '{node.id}' declares branches {missing_aliases} that no gate produces via fork_to. "
                            "Branches must be listed in a gate's fork_to.",
                            "high",
                            "coalesce_branch_alias_unreachable",
                        )
                    )
                # Spec §7 rule 6 (ruling 25): aggregators are banned inside
                # EVERY bound region, both output modes — flat, unlike the
                # row_union twin below (`row_union_branch_aggregation_invalid`),
                # which only flags output_mode: transform (that check targets
                # a NARROWER, transform-mode-specific hazard: a single
                # buffered parent's flush colliding on one row_id). This
                # check stays beside it, keyed to coalesce-bound branches —
                # scope/collector regions are not yet composer-authorable
                # (Task 12), so they are not covered here either.
                if not missing_branches and not missing_aliases:
                    coalesce_branch_aliases = _coalesce_branch_names(node.branches)
                    coalesce_branch_connections = _coalesce_branch_connections(node.branches)
                    coalesce_branch_aggregations: dict[str, tuple[NodeSpec, str]] = {}
                    for branch_alias, branch_connection in zip(coalesce_branch_aliases, coalesce_branch_connections, strict=True):
                        is_downstream, lineage = runtime_connection_lineage(branch_alias, branch_connection)
                        if not is_downstream:
                            continue
                        check_nested_collectors(lineage, node.id)
                        for ancestor in lineage:
                            if ancestor.node_type == "aggregation" and ancestor.id not in coalesce_branch_aggregations:
                                coalesce_branch_aggregations[ancestor.id] = (ancestor, branch_alias)
                    for aggregation, branch_alias in coalesce_branch_aggregations.values():
                        errors.append(
                            _err(
                                f"node:{node.id}",
                                f"Aggregation '{aggregation.id}' is inside fork branch '{branch_alias}' that feeds "
                                f"coalesce '{node.id}'. Aggregators are banned inside all bound regions (spec §7 "
                                "rule 6, ruling 25): a batch flush consumes members the group's roster must "
                                f"account for. Move '{aggregation.id}' before the fork or after "
                                f"the release from '{node.id}'. Inside the region, use a scoped expansion "
                                "with a collector that emits one summary per group.",
                                "high",
                                "bound_region_aggregation_invalid",
                            )
                        )
                continue
            if node.node_type == "row_union":
                # Intrinsic validation owns malformed external branch values.
                # Do not pass them into topology set/sort/walk operations,
                # which assume runtime-valid strings.
                if node.id in invalid_row_union_branch_nodes:
                    continue
                branch_aliases = _coalesce_branch_names(node.branches)
                branch_connections = _coalesce_branch_connections(node.branches)
                missing_aliases = sorted(branch for branch in branch_aliases if branch not in gate_fork_branches)
                if missing_aliases:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"row_union '{node.id}' branch aliases {missing_aliases} are not produced by any gate fork_to.",
                            "high",
                            "row_union_branch_alias_unreachable",
                        )
                    )
                missing_branches = sorted(branch for branch in branch_connections if branch not in runtime_connections)
                if missing_branches:
                    errors.append(
                        _err(
                            f"node:{node.id}",
                            f"row_union '{node.id}' branch connections {missing_branches} are not reachable from any runtime connection.",
                            "high",
                            "row_union_branch_unreachable",
                        )
                    )
                # Downstream-lineage checks. These are topology findings like
                # their unreachable siblings above, so they carry their own
                # codes: sharing the intrinsic ``row_union_branch_invalid``
                # code put them in the tool layer's mutation-blocking
                # preflight, where completing the topology from an unrelated
                # node rolled that node's mutation back with an error naming
                # the mis-wired row_union.
                #
                # The correlation-origin check that used to gate this section
                # (aliases must share one common gate fork_to) is deleted:
                # the Stage-1 mirror of core/dag/builder.py's WHOLE-ROSTER
                # FORK CLOSURE rule (fork_roster_mismatch, above) provably
                # pre-empts it for every shape it caught — a closer whose
                # roster spans more than one gate's fork_to can never equal
                # any single contributing gate's own roster (maintainer
                # ruling 2026-08-23; dead code deleted per prerelease
                # no-dead-code doctrine, mirroring the builder-side deletion
                # of the same analysis). Lineage/aggregation/nested-fork
                # checks below don't depend on a single common origin, so
                # they now run unconditionally once aliases/connections are
                # reachable.
                if not missing_aliases and not missing_branches:
                    branch_lineages: list[tuple[str, tuple[NodeSpec, ...]]] = []
                    lineage_is_valid = True
                    for branch_alias, branch_connection in zip(branch_aliases, branch_connections, strict=True):
                        is_downstream, lineage = runtime_connection_lineage(branch_alias, branch_connection)
                        if is_downstream:
                            branch_lineages.append((branch_alias, lineage))
                            continue
                        lineage_is_valid = False
                        errors.append(
                            _err(
                                f"node:{node.id}",
                                f"row_union '{node.id}' branch alias '{branch_alias}' maps to input connection "
                                f"'{branch_connection}', which is not downstream of that alias's fork edge. "
                                "Wire each branches[alias] value through processing that starts at the same gate fork branch.",
                                "high",
                                "row_union_branch_not_downstream",
                            )
                        )
                    if lineage_is_valid:
                        branch_aggregations: dict[str, tuple[NodeSpec, str]] = {}
                        nested_forks: dict[str, tuple[NodeSpec, str]] = {}
                        # Spec §7 rule 6 (ruling 25): unlike branch_aggregations
                        # above (transform-mode only — a narrower, DIFFERENT
                        # hazard: single-buffered-parent identity collision),
                        # ruling 25 bans aggregators inside every bound region
                        # regardless of output_mode. Collected separately so a
                        # transform-mode node can be reported by BOTH checks —
                        # both rejections are correct for that node — with this
                        # loop's own errors.append() running strictly AFTER
                        # branch_aggregations' below, so the twin's more
                        # specific message stays FIRST in the errors list for
                        # the overlap case (pinned by
                        # test_transform_mode_overlap_reports_the_specific_twin_message_first).
                        row_union_branch_any_mode_aggregations: dict[str, tuple[NodeSpec, str]] = {}
                        for branch_alias, lineage in branch_lineages:
                            check_nested_collectors(lineage, node.id)
                            for ancestor in lineage:
                                if (
                                    ancestor.node_type == "aggregation"
                                    and ancestor.output_mode in (None, "transform")
                                    and ancestor.id not in branch_aggregations
                                ):
                                    branch_aggregations[ancestor.id] = (ancestor, branch_alias)
                                if ancestor.node_type == "aggregation" and ancestor.id not in row_union_branch_any_mode_aggregations:
                                    row_union_branch_any_mode_aggregations[ancestor.id] = (ancestor, branch_alias)
                                if ancestor.node_type == "gate" and ancestor.fork_to and ancestor.id not in nested_forks:
                                    nested_forks[ancestor.id] = (ancestor, branch_alias)
                        for aggregation, branch_alias in branch_aggregations.values():
                            errors.append(
                                _err(
                                    f"node:{node.id}",
                                    f"Aggregation '{aggregation.id}' is inside fork branch '{branch_alias}' that feeds "
                                    f"row_union '{node.id}' and uses output_mode 'transform' (the default). "
                                    "A transform-mode flush emits its rows from a single buffered parent token, "
                                    "so every emitted row carries that parent's row_id and the union group can never "
                                    f"be satisfied. Move '{aggregation.id}' upstream of the originating fork, or "
                                    "downstream of its release — aggregators are banned inside every bound region "
                                    "regardless of output_mode (spec §7 rule 6).",
                                    "high",
                                    "row_union_branch_aggregation_invalid",
                                )
                            )
                        for aggregation, branch_alias in row_union_branch_any_mode_aggregations.values():
                            errors.append(
                                _err(
                                    f"node:{node.id}",
                                    f"Aggregation '{aggregation.id}' is inside fork branch '{branch_alias}' that feeds "
                                    f"row_union '{node.id}'. Aggregators are banned inside all bound regions (spec §7 "
                                    "rule 6, ruling 25): a batch flush consumes members the group's roster must "
                                    f"account for. Move '{aggregation.id}' before the fork or after "
                                    f"the release from '{node.id}'. Inside the region, use a scoped expansion "
                                    "with a collector that emits one summary per group.",
                                    "high",
                                    "bound_region_aggregation_invalid",
                                )
                            )
                        for nested_fork, branch_alias in nested_forks.values():
                            errors.append(
                                _err(
                                    f"node:{node.id}",
                                    f"Fork gate '{nested_fork.id}' is nested inside fork branch '{branch_alias}' that "
                                    f"feeds row_union '{node.id}', replacing the enclosing branch identity. Resubmit the complete "
                                    "set_pipeline proposal with fan-out outside all bound regions, before the row_union fork. "
                                    f"Keep every branch of that fork wired to '{node.id}'. Repeat bypassed processing that supplies "
                                    "readers' required fields.",
                                    "high",
                                    "row_union_nested_fork_invalid",
                                )
                            )
                    # NOT ``published_success_connection`` — and that is the
                    # point, because every sibling in this family was fixed by
                    # calling it. It returns ``None`` for a row_union with no
                    # ``on_success`` (row_union is DELIBERATELY absent from
                    # ``_IMPLICIT_SELF_PUBLISHING_NODE_TYPES`` precisely because
                    # it REQUIRES ``on_success`` and so never publishes
                    # implicitly — see ``_producer_resolver.py``), so calling it
                    # here would change nothing.
                    #
                    # The defect was ``or ""``. An empty connection name is not
                    # a no-op to this walk: ``NodeSpec`` accepts ``input=""``,
                    # so the walk MATCHED any node with an empty input and this
                    # ban accused it of being downstream of the row_union. A
                    # row_union with no ``on_success`` plus any empty-input
                    # coalesce produced "coalesce 'X' is downstream of
                    # row_union 'Y'" for two nodes with no relationship at all
                    # (elspeth-6b48bda677).
                    #
                    # The state is already invalid here — ``row_union_on_success_invalid``
                    # reports it in the same pass, since that guard COLLECTS
                    # rather than short-circuiting — so this ban has no
                    # connection to walk and must skip, not substitute a
                    # sentinel that resolves to unrelated nodes.
                    published_connection = node.on_success or None
                    for downstream in (
                        _runtime_nodes_downstream_of_connection(published_connection, self.nodes) if published_connection else ()
                    ):
                        if downstream.node_type in ("coalesce", "row_union"):
                            errors.append(
                                _err(
                                    f"node:{node.id}",
                                    f"{downstream.node_type} '{downstream.id}' is downstream of row_union '{node.id}' "
                                    "with no intervening sink. row_union releases an indivisible N-to-N group, "
                                    "and a correlated barrier cannot safely consume multiple tokens sharing one row_id. "
                                    "Move the downstream barrier upstream of the fork or terminate the released group at a sink.",
                                    "high",
                                    "row_union_downstream_group_invalid",
                                )
                            )
                            break
                        if downstream.node_type != "aggregation" or downstream.id not in parsed_aggregation_triggers:
                            # No early trigger (implicit end_of_source), or a
                            # malformed one the intrinsic trigger check above
                            # already rejected: nothing to analyse here.
                            continue
                        trigger = parsed_aggregation_triggers[downstream.id]
                        if trigger.has_count or trigger.has_timeout or trigger.has_condition:
                            errors.append(
                                _err(
                                    f"node:{node.id}",
                                    f"Aggregation '{downstream.id}' is downstream of row_union '{node.id}' "
                                    "but declares a count/timeout/condition trigger. Such triggers can fire "
                                    "between variants of one source row, splitting an indivisible union group. "
                                    "Use the implicit end_of_source trigger or move the aggregation upstream of the fork.",
                                    "high",
                                    "row_union_downstream_group_invalid",
                                )
                            )
                            break
                continue

            if node.input not in runtime_connections:
                errors.append(
                    _err(
                        f"node:{node.id}",
                        f"Node '{node.id}' input '{node.input}' is not reachable from any runtime connection "
                        "(source.on_success, node.on_success/on_error, routes, or fork_to).",
                        "high",
                        "node_input_not_reachable",
                    )
                )

        # Cycles (elspeth-2ed41f0a4a). Every node of a cycle passes the
        # per-node reachability check above, so this is a whole-graph rule.
        cycle = _node_topology_cycle(self.nodes)
        if cycle is not None:
            errors.append(
                _err(
                    f"node:{cycle[0]}",
                    f"Pipeline contains a cycle: {' -> '.join(cycle)}. Rows would loop forever; "
                    "route the last node's on_success/routes to a sink or a downstream connection instead.",
                    "high",
                    "pipeline_cycle",
                )
            )

        # Structural queue topology (elspeth-a5b86149d4). At-least-one-producer
        # is covered by the input-reachability check above (a queue's input is
        # its id, which its producers publish to); more-than-one ordinary
        # consumer is covered by the duplicate-consumer check. Here we require
        # exactly one runtime downstream consumer (reject zero) and a name disjoint from
        # the source keys and the reserved source producer namespace, mirroring
        # the runtime's global source/queue name uniqueness. Sink-name disjoint-
        # ness rides the existing connection/sink overlap check via the queue's
        # consumer claim.
        sink_output_names = {output.name for output in self.outputs}
        for node in self.nodes:
            if node.node_type != "queue":
                continue
            downstream_consumers = [
                n.id for n in self.nodes if n.node_type not in ("coalesce", "queue", "row_union") and n.input == node.id
            ]
            downstream_consumers.extend(
                n.id for n in self.nodes if n.node_type == "coalesce" and node.id in _coalesce_mapped_branch_connections(n.branches)
            )
            downstream_consumers.extend(
                n.id for n in self.nodes if n.node_type == "row_union" and node.id in _coalesce_mapped_branch_connections(n.branches)
            )
            if not downstream_consumers:
                errors.append(
                    _err(
                        f"node:{node.id}",
                        f"Queue '{node.id}' has no downstream consumer; a queue must feed exactly one runtime node.",
                        "high",
                        "queue_no_consumer",
                    )
                )
            if node.id in self.sources:
                errors.append(
                    _err(
                        f"node:{node.id}",
                        f"Queue '{node.id}' collides with a source of the same name; source and queue names must be globally unique.",
                        "high",
                        "queue_name_collision",
                    )
                )
            if node.id == "source" or node.id.startswith("source:"):
                # Mirrors _producer_resolver.is_source_producer_id — a queue may
                # not shadow the reserved source producer namespace.
                errors.append(
                    _err(
                        f"node:{node.id}",
                        f"Queue '{node.id}' uses the reserved source producer namespace ('source' / 'source:<name>').",
                        "high",
                        "reserved_node_id",
                    )
                )
            if node.id in sink_output_names:
                errors.append(
                    _err(
                        f"node:{node.id}",
                        f"Queue '{node.id}' collides with a sink of the same name; connection and sink names must be disjoint.",
                        "high",
                        "connection_sink_name_overlap",
                    )
                )

        # Generic semantic-contract check.
        from elspeth.web.composer._semantic_validator import validate_semantic_contracts

        semantic_errors, semantic_warnings, semantic_contracts = validate_semantic_contracts(self, probe_cache=probe_cache)
        errors.extend(semantic_errors)

        # --- Warnings (advisory, non-blocking) ---
        warnings: list[ValidationEntry] = []
        _warn = ValidationEntry
        warnings.extend(_batch_distribution_profile_warnings(self.sources, self.nodes))
        warnings.extend(semantic_warnings)
        from elspeth.web.interpretation_state import prompt_shield_recommendation_warning_groups

        for component, message in prompt_shield_recommendation_warning_groups(self):
            warnings.append(_warn(component, message, "medium"))

        caps = _known_transform_plugin_batch_caps()
        for node in self.nodes:
            if node.node_type != "aggregation" or node.plugin is None or node.plugin not in caps:
                continue
            batch_trigger, _ = _parse_aggregation_trigger(node.id, node.trigger or {})
            if batch_trigger is None:
                continue
            notice = aggregation_batch_cap_notice(
                node.id,
                node.plugin,
                caps[node.plugin],
                has_count=batch_trigger.has_count,
                needs_whole_source=node.plugin in _known_transform_plugins_requiring_complete_source_batch(),
            )
            if notice is not None:
                warnings.append(_warn(f"node:{node.id}", notice, "medium"))

        # Build connection-field targets (wiring that doesn't require edges)
        connection_targets = _runtime_connection_targets(self.sources, self.nodes)

        # W1: Output has no runtime routing reference (on_success / on_error / routes)
        # Edges are UI-only — generate_yaml() uses only connection fields,
        # so an edge to a sink without a matching connection field is a
        # false positive for reachability.
        #
        # Also count implicit engine-level routes: on_validation_failure
        # and on_write_failure route data to outputs without explicit
        # connection fields.
        implicit_targets: set[str] = set()
        for source in self.sources.values():
            if source.on_validation_failure != "discard":
                implicit_targets.add(source.on_validation_failure)
        for output in self.outputs:
            if output.on_write_failure != "discard":
                implicit_targets.add(output.on_write_failure)
        for output in self.outputs:
            if output.name not in connection_targets and output.name not in implicit_targets:
                warnings.append(
                    _warn(
                        f"output:{output.name}",
                        f"Output '{output.name}' is not referenced by any on_success, on_error, or route — it will never receive data.",
                        "medium",
                    )
                )

        # W2: Source on_success target doesn't match any node input or output name
        node_inputs = _runtime_consumer_connections(self.nodes)
        for source_name, source in self.sources.items():
            source_on_success = source.on_success
            if source_on_success not in node_inputs and source_on_success not in output_names:
                component = "source" if source_name == "source" else f"source:{source_name}"
                message = (
                    f"Source on_success '{source_on_success}' does not match any node input or output — data may not flow."
                    if source_name == "source"
                    else f"Source '{source_name}' on_success '{source_on_success}' does not match any node input or output — data may not flow."
                )
                warnings.append(
                    _warn(
                        component,
                        message,
                        "medium",
                    )
                )

        # W3: Node has no outgoing edges and no connection-field targets.
        #
        # `on_success is not None` is NOT the question — it is a hand-written
        # restatement of the producer model that a non-terminal coalesce (and
        # every queue) falsifies: both publish under their own node id with
        # on_success omitted, and a downstream node reaches them by naming
        # that id in its `input`. Asking published_success_connection derives
        # the answer from the one place that rule is stated, so this warning
        # cannot drift back into accusing a correctly-wired node of being
        # unconnected (elspeth session 3f02c8fa: a valid, executed fork ->
        # 2x llm -> coalesce -> field_mapper pipeline was warned about here).
        from elspeth.web.composer._producer_resolver import published_success_connection

        edge_sources = {e.from_node for e in self.edges}
        for node in self.nodes:
            has_edge_out = node.id in edge_sources
            published = published_success_connection(node)
            if published is not None and published == node.id:
                # An IMPLICIT self-publisher publishes under its own id, so
                # "publishes something" is vacuously true for it and cannot be
                # the test — asking only that traded this warning's false
                # POSITIVE for a false NEGATIVE, and a genuinely dead-ended
                # coalesce went unreported. The real question is whether
                # anything CONSUMES that id.
                #
                # In practice this arm is load-bearing for COALESCE ALONE, and
                # saying otherwise was the previous version of this comment.
                # A queue reaching here is already named by the dedicated
                # ``queue_no_consumer`` error, and an aggregation cannot reach
                # it at all: ``on_error`` is REQUIRED for an aggregation
                # (``aggregation_missing_on_error``), so the ``on_error`` limb
                # of ``has_connection_out`` below is satisfied first and this
                # value is discarded. Coalesce is the only implicit publisher
                # with no required on_error to keep the warning quiet on its
                # behalf — which is exactly why it was the kind that flipped.
                #
                # A dangling AGGREGATION reaches this arm only because the
                # ``on_error`` limb below no longer counts ``discard`` — see
                # the note on ``has_connection_out``.
                published_is_consumed = published in node_inputs or published in output_names
            else:
                published_is_consumed = published is not None
            # ``on_error: "discard"`` is NOT a connection out. It is a hole:
            # the rows go nowhere, and counting it here made this warning
            # contradict its own message, which promises the output is "not
            # connected to any downstream node or sink" — discard is neither.
            # ``_runtime_connection_targets`` in this same module already
            # excludes it (``node.on_error is not None and node.on_error !=
            # "discard"``); W3 was the inconsistent sibling.
            #
            # This is what makes a dangling aggregation reportable. ``on_error``
            # is REQUIRED for an aggregation (``aggregation_missing_on_error``),
            # so before this, an aggregation could satisfy the limb with
            # ``discard`` and dead-end in silence.
            #
            # Deliberately measured, not assumed: across all 715 saved
            # composition states this changes nothing (5 warned before, 5
            # after). That is not evidence of safety — it is evidence the
            # corpus cannot exercise it. ``on_error`` takes only ``discard``
            # (830) or None (203) across 1033 saved nodes, and every one of
            # those 830 already satisfies the ``published_is_consumed`` limb
            # first. The regression tests are the whole evidence base here.
            has_connection_out = (
                published_is_consumed
                or (node.on_error is not None and node.on_error != "discard")
                or (node.routes is not None and len(node.routes) > 0)
            )
            if not has_edge_out and not has_connection_out:
                warnings.append(
                    _warn(
                        f"node:{node.id}",
                        f"Node '{node.id}' has no outgoing edges — its output is not connected to any downstream node or sink.",
                        "medium",
                    )
                )

        # W4: Sink plugin/filename extension mismatch
        _plugin_exts: dict[str, set[str]] = {
            "csv": {".csv"},
            "json": {".json", ".jsonl"},
            "jsonl": {".jsonl"},
        }
        for output in self.outputs:
            if "path" not in output.options:
                continue
            path_val = output.options["path"]
            if type(path_val) is not str:
                continue

            ext = PurePosixPath(path_val).suffix.lower()
            if output.plugin not in _plugin_exts:
                continue
            accepted = _plugin_exts[output.plugin]
            if ext and ext not in accepted:
                warnings.append(
                    _warn(
                        f"output:{output.name}",
                        f"Output '{output.name}' uses plugin '{output.plugin}' but filename extension suggests a different format.",
                        "low",
                    )
                )

        # W5: Transform/aggregation node has empty or incomplete options
        # These plugins require configuration to do anything useful.
        _plugins_requiring_config: dict[str, tuple[str, str]] = {
            "value_transform": ("operations", "no operations defined — nothing will be computed"),
            "type_coerce": ("conversions", "no conversions defined — no types will be changed"),
            "field_mapper": ("mapping", "no mapping defined — no fields will be renamed"),
            "truncate": ("fields", "no fields specified — nothing will be truncated"),
            "keyword_filter": ("blocked_patterns", "no blocked_patterns defined — configure the patterns to block"),
            "web_scrape": ("url_field", "no url_field specified — cannot determine which field contains URLs"),
            "json_explode": ("array_field", "no array_field specified — cannot determine which field to explode"),
        }
        for node in self.nodes:
            # LLM queries may each supply their own template; a top-level
            # fallback is not required in that case. The plugin config parser
            # validates individual queries and their effective templates.
            if node.plugin == "llm" and not any(
                key in node.options and node.options[key] not in ([], (), {}, None, "") for key in ("prompt_template", "queries")
            ):
                warnings.append(
                    _warn(
                        f"node:{node.id}",
                        f"Transform '{node.id}' (llm) appears incomplete: no prompt_template or queries defined.",
                        "medium",
                    )
                )
            if node.plugin in _plugins_requiring_config:
                required_key, reason = _plugins_requiring_config[node.plugin]
                if not node.options or required_key not in node.options:
                    warnings.append(
                        _warn(
                            f"node:{node.id}",
                            f"Transform '{node.id}' ({node.plugin}) appears incomplete: {reason}.",
                            "medium",
                        )
                    )
                # Also check for empty list/dict/tuple values (lists are frozen to tuples)
                elif node.options[required_key] in ([], (), {}, None, ""):
                    warnings.append(
                        _warn(
                            f"node:{node.id}",
                            f"Transform '{node.id}' ({node.plugin}) has empty '{required_key}': {reason}.",
                            "medium",
                        )
                    )

        # W6: File sink missing required path
        for output in self.outputs:
            if output.plugin in FILE_SINK_PLUGINS:
                if not output.options or "path" not in output.options:
                    warnings.append(
                        _warn(
                            f"output:{output.name}",
                            f"Output '{output.name}' ({output.plugin}) has no path configured — cannot write to file.",
                            "medium",
                        )
                    )
                elif not output.options["path"]:
                    warnings.append(
                        _warn(
                            f"output:{output.name}",
                            f"Output '{output.name}' ({output.plugin}) has empty path — cannot write to file.",
                            "medium",
                        )
                    )

        # Failsink (on_write_failure) reference validation. Mirrors
        # engine/orchestrator/validation.py validate_sink_failsink_destinations,
        # where every one of these rules raises RouteValidationError at
        # pipeline initialization — deterministic runtime-fatal routes are
        # Stage-1 ERRORS, not advisory warnings (elspeth-eb4127fb49).
        _failsink_eligible = FAILSINK_ELIGIBLE_SINK_PLUGINS
        output_name_set = {o.name for o in self.outputs}
        output_by_name = {o.name: o for o in self.outputs}
        for output in self.outputs:
            dest = output.on_write_failure
            if dest == "discard":
                continue
            # Rule 2: must reference an existing output
            if dest not in output_name_set:
                errors.append(
                    _err(
                        f"output:{output.name}",
                        f"Output '{output.name}' on_write_failure references '{dest}' which is not a configured output.",
                        "high",
                        "failsink_unknown_output",
                    )
                )
                continue  # Skip dependent checks
            # Rule 3: no self-reference
            if dest == output.name:
                errors.append(
                    _err(
                        f"output:{output.name}",
                        f"Output '{output.name}' on_write_failure references itself — a sink cannot be its own failsink.",
                        "high",
                        "failsink_self_reference",
                    )
                )
                continue
            # Rule 4: target must use an eligible file plugin
            target = output_by_name[dest]
            if target.plugin not in _failsink_eligible:
                errors.append(
                    _err(
                        f"output:{output.name}",
                        f"Output '{output.name}' on_write_failure references '{dest}' (plugin='{target.plugin}'), but failsinks must use {FAILSINK_ELIGIBLE_PLUGIN_TEXT}.",
                        "high",
                        "failsink_ineligible_plugin",
                    )
                )
            # Rule 5: no chains — target must use 'discard'
            if target.on_write_failure != "discard":
                errors.append(
                    _err(
                        f"output:{output.name}",
                        f"Output '{output.name}' on_write_failure references '{dest}', but '{dest}' has on_write_failure='{target.on_write_failure}' — failsink targets must use 'discard' (no chains).",
                        "high",
                        "failsink_chain",
                    )
                )

        # Source on_validation_failure (quarantine) reference validation.
        # Mirrors validate_source_quarantine_destination, which raises
        # RouteValidationError at pipeline initialization — same promotion
        # rationale as the failsink rules above.
        for source_name, source in self.sources.items():
            vf_dest = source.on_validation_failure
            if vf_dest != "discard" and vf_dest not in output_name_set:
                component = "source" if source_name == "source" else f"source:{source_name}"
                if source_name == "source":
                    message = (
                        f"Source on_validation_failure references '{vf_dest}' which is not a configured output — "
                        "validation failures will cause a pipeline build error."
                    )
                else:
                    message = (
                        f"Source '{source_name}' on_validation_failure references '{vf_dest}' which is not a configured output — "
                        "validation failures will cause a pipeline build error."
                    )
                errors.append(
                    _err(
                        component,
                        message,
                        "high",
                        "quarantine_unknown_output",
                    )
                )

        # --- Suggestions (optional improvements) ---
        suggestions: list[ValidationEntry] = []
        _sug = ValidationEntry

        # S1: Discard sends failed rows to no output. This is a pipeline-level
        # nudge, deliberately neutral about which node should change
        # (control-covered llm nodes may legitimately have to keep "discard" —
        # elspeth-184d9c9686).
        has_gate = any(n.node_type == "gate" for n in self.nodes)
        has_retaining_error_routing = any(e.edge_type == "on_error" for e in self.edges) or any(
            n.on_error is not None and n.on_error != "discard" for n in self.nodes
        )
        if not has_gate and not has_retaining_error_routing and self.nodes:
            suggestions.append(
                _sug(
                    "pipeline",
                    "Consider adding error routing to a retention output — failed rows are currently discarded rather than kept for review.",
                    "low",
                )
            )

        # S2: Single output to external sink — suggest a local fallback
        # Local file sinks don't benefit from a backup:
        # if the filesystem is failing, a second file will fail too.
        # External sinks (database, azure_blob, dataverse, http) benefit from a
        # local recovery file when the external system is unavailable.
        if len(self.outputs) == 1:
            output = self.outputs[0]
            if output.plugin not in LOCAL_RECOVERY_SINK_PLUGINS:
                suggestions.append(
                    _sug(
                        "pipeline",
                        f"Single external output ('{output.plugin}'). Consider adding a local file output for recovery if the external system is unavailable.",
                        "low",
                    )
                )

        # S3: Source has no schema under the current composer/plugin config contract
        for source_name, source in self.sources.items():
            has_schema = _source_options_have_schema(source.options)
            if not has_schema:
                component = "source" if source_name == "source" else f"source:{source_name}"
                message = (
                    "Source has no explicit schema. Downstream field references depend on runtime column names."
                    if source_name == "source"
                    else f"Source '{source_name}' has no explicit schema. Downstream field references depend on runtime column names."
                )
                suggestions.append(_sug(component, message, "low"))

        # 9. Schema contract validation
        contract_errors, contract_warnings, edge_contracts = _check_schema_contracts(
            self.sources, self.nodes, self.outputs, probe_cache=probe_cache
        )
        errors.extend(contract_errors)
        warnings.extend(contract_warnings)

        return ValidationSummary(
            is_valid=len(errors) == 0,
            errors=tuple(errors),
            warnings=tuple(warnings),
            suggestions=tuple(suggestions),
            edge_contracts=edge_contracts,
            semantic_contracts=semantic_contracts,
        )
