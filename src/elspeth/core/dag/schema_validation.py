"""Build-time schema/contract validation for the execution graph.

PHASE 2 (cross-plugin) validation: per-edge contract + type compatibility,
coalesce branch compatibility, sink required-field satisfaction, and the
effective-producer-schema resolution they share. Extracted from graph.py
(elspeth-b2c6ab6db8): validation policy is contract logic, not graph
topology. ExecutionGraph keeps thin delegators with the historical
signatures.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from itertools import combinations
from typing import TYPE_CHECKING

from elspeth.contracts import PluginSchema, RoutingMode, check_compatibility
from elspeth.contracts.data import CompatibilityResult, resolved_guarantee_type_mismatch
from elspeth.contracts.enums import NodeType
from elspeth.contracts.field_collision import can_overwrite_input_fields
from elspeth.contracts.field_spelling import (
    HEADER_SPELLING_RULE,
    DeclaredSpellings,
    FieldNameResolution,
    describe_header_spellings,
    describe_unreachable_spelled_lookups,
    freshly_created_fields,
    header_spelled_declarations,
    header_spelled_names,
    keeps_input_field_contracts,
    unreachable_spelled_lookups,
)
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.sink_payload import diverted_missing, fallback_missing, sink_payloads
from elspeth.contracts.types import NodeID
from elspeth.core.dag.direct_inputs import direct_input_conflict
from elspeth.core.dag.guarantees import (
    DefiniteEmitsCaches,
    EffectiveGuaranteeVote,
    ResolvedGuaranteeType,
    get_definite_emitted_fields,
    get_effective_guaranteed_fields,
    get_required_fields,
    resolve_guaranteed_field_type,
    walk_effective_guarantee_vote,
    walk_effective_guaranteed_fields,
)
from elspeth.core.dag.models import EdgeContractError, GraphValidationError
from elspeth.core.dag.schema_factory import build_coalesce_schema

if TYPE_CHECKING:
    from elspeth.core.dag.graph import ExecutionGraph


def validate_edge_compatibility(graph: ExecutionGraph) -> None:
    """Validate schema compatibility for all edges in the graph.

    Called AFTER graph construction is complete. Validates that each edge
    connects compatible schemas.

    Raises:
        ValueError: If any edge has incompatible schemas

    Note:
        This is PHASE 2 validation (cross-plugin compatibility). Plugin
        SELF-validation happens in PHASE 1 during plugin construction.
    """
    # Schema resolution cache shared across all edge validations.
    # Eliminates redundant recursion through long gate chains (O(N^2) → O(N)).
    schema_cache: dict[str, type[PluginSchema] | None] = {}
    # Definite-emits/presence caches shared the same way, for the same
    # O(N^2) → O(N) reason — the locked-consumer extras check re-walks
    # ancestry on every edge otherwise.
    definite_emits_caches = DefiniteEmitsCaches()

    # A header-spelled declaration speaks first: it is the root cause of the
    # missing/extra-field verdict any check below would report about the same
    # name, and only this check names the remedy (operator ruling 2026-09-25,
    # field-name spelling rule).
    validate_declared_field_spellings(graph)
    validate_spelled_row_lookups_reachable(graph)

    # Validate each edge (skip divert edges — quarantine/error data doesn't
    # conform to producer schemas because it failed validation or errored)
    for from_id, to_id, edge_data in graph._graph.edges(data=True):
        if edge_data["mode"] == RoutingMode.DIVERT:
            continue
        validate_single_edge(graph, from_id, to_id, _schema_cache=schema_cache, _definite_emits_caches=definite_emits_caches)

    # Validate all coalesce nodes (must have compatible schemas from all branches)
    coalesce_nodes = [node_id for node_id, data in graph._graph.nodes(data=True) if data["info"].node_type == NodeType.COALESCE]
    for coalesce_id in coalesce_nodes:
        validate_coalesce_compatibility(graph, coalesce_id, _schema_cache=schema_cache)

    # row_union releases every branch payload unchanged into one long-format
    # stream. Any branch contracts Composer/runtime can prove fixed must
    # therefore be mutually compatible; observed/unknown branches abstain.
    row_union_nodes = [node_id for node_id, data in graph._graph.nodes(data=True) if data["info"].node_type == NodeType.ROW_UNION]
    for row_union_id in row_union_nodes:
        validate_row_union_compatibility(graph, row_union_id, _schema_cache=schema_cache)

    # Validate sink required-field satisfaction against direct predecessors.
    # Catches mismatches between sink.declared_required_fields and upstream
    # output optionality at build time, rather than at runtime with a
    # generic PluginContractViolation. Walking sinks backward (rather than
    # coalesces forward) handles COALESCE → TRANSFORM → SINK topologies
    # and any future multi-hop shape.
    validate_sink_required_fields(graph)

    # Validate that no transform declares an output field its input already
    # carries. Output-side twin of the sink check above; runs last so a graph
    # tripping both keeps reporting the pre-existing sink error
    # (elspeth-cfcd333f83).
    validate_transform_output_field_collisions(graph)

    # Validate that every field a transform declares as REQUIRED input is
    # guaranteed by a participating upstream. Input-side twin of the two checks
    # above; runs last for the same reason they each cite — a graph tripping
    # several checks keeps reporting the pre-existing error
    # (elspeth-ada5a60249).
    validate_transform_declared_input_fields(graph)

    # Validate that no fail-closed text scanner targets a field its producer
    # provably types non-string. Type-side sibling of the check above; runs
    # last for the same pre-existing-error reason (elspeth-b19dfe41fb).
    validate_transform_string_typed_input_fields(graph)

    # Close the guaranteed-extras check over TYPED producers. Runs last for the
    # same pre-existing-error reason its neighbours each cite
    # (elspeth-1451ff385f).
    validate_typed_producer_guaranteed_extras(graph)

    # Type-check forgiven fields whose ancestor declared a type. Type-axis
    # sibling of the check above; runs last for the same pre-existing-error
    # reason (elspeth-85e8afa2f5).
    validate_forgiven_field_ancestor_types(graph)

    # Type-check a typed consumer's required fields across OBSERVED/dynamic
    # producers — the bypass the forgiven-field pass deliberately keeps
    # (it scopes to TYPED producers). Runs last for the same
    # pre-existing-error reason (elspeth-e6e552ce34).
    validate_observed_producer_declared_types(graph)

    resolutions: dict[str, FieldNameResolution] = {}
    for node_id in graph._graph:
        info = graph.get_node_info(node_id)
        condition = info.config["condition"] if info.node_type == NodeType.GATE and "condition" in info.config else None
        if not (condition or info.expression_input_fields or info.declared_string_input_fields or info.declared_numeric_input_fields):
            continue
        for parent in _live_predecessors(graph, node_id):
            result = direct_input_conflict(
                get_effective_producer_schema_config(graph, parent),
                _output_name_resolution(graph, parent, resolutions),
                condition=condition,
                expressions=info.expression_input_fields,
                strings=info.declared_string_input_fields,
                numbers=info.declared_numeric_input_fields,
                batch_required=info.batch_required_input_fields,
            )
            if result is not None:
                raise EdgeContractError(
                    f"Input to '{node_id}' from '{parent}' cannot satisfy {info.plugin_name}. {result.error_message}",
                    from_node_id=parent,
                    to_node_id=str(node_id),
                    producer_schema_name="upstream row",
                    consumer_schema_name=info.plugin_name,
                    compatibility_result=result,
                    component_type=info.node_type.value,
                    from_component_type=graph.get_node_info(parent).node_type.value,
                )


def validate_single_edge(
    graph: ExecutionGraph,
    from_node_id: str,
    to_node_id: str,
    *,
    _schema_cache: dict[str, type[PluginSchema] | None] | None = None,
    _definite_emits_caches: DefiniteEmitsCaches | None = None,
) -> None:
    """Validate schema compatibility for a single edge.

    Validation is performed in two phases:
    1. CONTRACT VALIDATION: Check required/guaranteed field names
    2. TYPE VALIDATION: Check field type compatibility

    Contract validation catches missing fields even for dynamic schemas,
    which is critical for template-based transforms (e.g., LLM) that
    reference specific row fields.

    Args:
        graph: The execution graph to validate against
        from_node_id: Source node ID
        to_node_id: Destination node ID
        _schema_cache: Shared memoization dict for schema resolution.
        _definite_emits_caches: Shared memoization for the locked-consumer
            definite-emits walk — same bulk-validation discipline.

    Raises:
        GraphValidationError: If schemas are incompatible or contracts violated
    """
    to_info = graph.get_node_info(to_node_id)

    # Skip edge validation for correlated barriers: their dedicated validators
    # compare all incoming branches together. row_union branch payloads are
    # released untouched, so consumer-style single-edge derivation does not
    # apply even though its known fixed branches must agree with each other.
    if to_info.node_type in (NodeType.COALESCE, NodeType.ROW_UNION):
        return

    # Rule 0: Gates must preserve schema (input == output)
    if (
        to_info.node_type == NodeType.GATE
        and to_info.input_schema is not None
        and to_info.output_schema is not None
        and to_info.input_schema != to_info.output_schema
    ):
        raise GraphValidationError(
            f"Gate '{to_node_id}' must preserve schema: "
            f"input_schema={to_info.input_schema.__name__}, "
            f"output_schema={to_info.output_schema.__name__}",
            component_id=str(to_node_id),
            component_type="gate",
        )

    # ===== PHASE 1: CONTRACT VALIDATION (field name requirements) =====
    # This catches missing fields even for dynamic schemas.
    #
    # SINK consumers are deliberately excluded: their required fields are
    # validated by validate_sink_required_fields, whose EffectiveGuaranteeVote
    # walk distinguishes an ABSTAINING upstream (no fields, no participation —
    # defer to SinkExecutor's per-row declared_required_fields enforcement)
    # from a participating upstream that genuinely misses fields (reject at
    # build). Running the name check here too would pre-empt that abstention
    # with a hard failure and make the dedicated sink check unreachable for
    # its target scenario (elspeth-3283f2eaec).
    consumer_required = frozenset() if to_info.node_type == NodeType.SINK else get_required_fields(graph, to_node_id)

    if consumer_required:
        # Get effective guaranteed fields (walks through pass-through nodes)
        producer_guaranteed = get_effective_guaranteed_fields(graph, from_node_id)

        missing = consumer_required - producer_guaranteed
        if missing:
            # Raise the structured subclass — not the bare parent — so the
            # composer runtime preflight formatter can build an LLM-actionable
            # suggestion for the missing-fields family too, instead of the
            # suggestion:null it previously carried (elspeth-41bcaa882e).
            # The prose message remains backwards-compatible for legacy
            # str(exc) consumers. The requirement set merges TWO authoring
            # surfaces (get_raw_node_required_fields: the
            # ``required_input_fields`` option and ``schema.required_fields``),
            # so the remediation must name both — g08-s2/s3 declared the
            # latter and were told to remove the former.
            from_info = graph.get_node_info(from_node_id)
            raise EdgeContractError(
                f"Schema contract violation: edge '{from_node_id}' → '{to_node_id}'\n"
                f"  Consumer ({to_info.plugin_name}) requires fields: {sorted(consumer_required)}\n"
                f"  Producer ({from_info.plugin_name}) guarantees: "
                f"{sorted(producer_guaranteed) if producer_guaranteed else '(none - dynamic schema)'}\n"
                f"  Missing fields: {sorted(missing)}\n"
                f"{header_spelling_hint(missing, producer_guaranteed, upstream_name_resolution(graph, to_node_id, {}))}"
                f"\n"
                f"Fix: Either:\n"
                f"  1. Add missing fields to producer's schema or guaranteed_fields, or\n"
                f"  2. Remove them from the consumer's declaration — its required_input_fields "
                f"option or its schema.required_fields, whichever declares them — if truly optional",
                from_node_id=str(from_node_id),
                to_node_id=str(to_node_id),
                producer_schema_name=from_info.output_schema.__name__ if from_info.output_schema is not None else "(dynamic)",
                consumer_schema_name=to_info.input_schema.__name__ if to_info.input_schema is not None else "(dynamic)",
                compatibility_result=CompatibilityResult(
                    compatible=False,
                    missing_fields=tuple(sorted(missing)),
                ),
                component_type=to_info.node_type.value,
                from_component_type=from_info.node_type.value,
            )

    # ===== PHASE 2: TYPE VALIDATION (schema compatibility) =====
    # Get EFFECTIVE producer schema (walks through gates if needed)
    producer_schema = get_effective_producer_schema(graph, from_node_id, _cache=_schema_cache)
    consumer_schema = to_info.input_schema

    # Rule 1: Dynamic schemas (None) bypass type validation — but a dynamic
    # producer can still make PROMISES (guaranteed_fields travels outside the
    # schema), so mirror composer Rule A before abandoning the edge.
    if producer_schema is None or consumer_schema is None:
        _validate_locked_consumer_guaranteed_extras(
            graph,
            from_node_id,
            to_node_id,
            producer_schema=producer_schema,
            consumer_schema=consumer_schema,
            definite_emits_caches=_definite_emits_caches,
        )
        return  # Types unknowable on one side - compatible with anything

    # Handle observed schemas (no explicit fields + extra='allow')
    # These are created by _create_dynamic_schema and accept anything
    # NOTE: We control all schemas via PluginSchema base class which sets model_config["extra"].
    # Direct access is correct per Tier 1 trust model - missing key would be our bug.
    producer_is_observed = len(producer_schema.model_fields) == 0 and producer_schema.model_config["extra"] == "allow"
    consumer_is_observed = len(consumer_schema.model_fields) == 0 and consumer_schema.model_config["extra"] == "allow"
    if producer_is_observed or consumer_is_observed:
        _validate_locked_consumer_guaranteed_extras(
            graph,
            from_node_id,
            to_node_id,
            producer_schema=producer_schema,
            consumer_schema=consumer_schema,
            definite_emits_caches=_definite_emits_caches,
        )
        return  # Observed schemas bypass static type validation

    # Rule 2: Full compatibility check (missing fields, type mismatches, extra
    # fields), then let the guarantee channel appeal a missing-only loss: the
    # missing arm forgives a consumer-required field the graph proves present
    # even though the producer never typed it (elspeth-7d68b04878), with
    # check_compatibility itself gating the forgiveness on the producer's
    # extras firewall. The walk runs only on edges that would otherwise fail —
    # on a passing edge its only product would be discarded (the cheap-guard
    # discipline validate_typed_producer_guaranteed_extras states), and
    # forgiveness touches no arm but the missing one, so the re-check is
    # verdict-identical to passing the walk eagerly.
    result = check_compatibility(producer_schema, consumer_schema)
    if not result.compatible and result.missing_fields:
        result = check_compatibility(
            producer_schema,
            consumer_schema,
            producer_guaranteed=get_effective_guaranteed_fields(graph, from_node_id),
        )
    if not result.compatible:
        # Raise the structured subclass so downstream layers (composer
        # runtime preflight error formatter at
        # web/execution/validation.py) can build LLM-actionable
        # suggestions without re-parsing the prose form. The prose
        # message remains backwards-compatible for legacy str(exc)
        # consumers.
        raise EdgeContractError(
            f"Edge from '{from_node_id}' to '{to_node_id}' invalid: "
            f"producer schema '{producer_schema.__name__}' incompatible with "
            f"consumer schema '{consumer_schema.__name__}': {result.error_message}",
            from_node_id=str(from_node_id),
            to_node_id=str(to_node_id),
            producer_schema_name=producer_schema.__name__,
            consumer_schema_name=consumer_schema.__name__,
            compatibility_result=result,
            component_type=to_info.node_type.value,
            from_component_type=graph.get_node_info(from_node_id).node_type.value,
        )


def validate_typed_producer_guaranteed_extras(graph: ExecutionGraph) -> None:
    """Apply the locked-consumer guarantee check to TYPED producers too.

    ``validate_single_edge`` mirrors composer Rule A only on its two bypass
    paths (dynamic producer, observed producer). An edge whose producer has
    real ``model_fields`` takes the ``check_compatibility`` path instead, and
    that function compares schema against schema — it never reads
    ``guaranteed_fields``. A producer can therefore promise fields its own
    model does not declare and still validate clean.

    A union coalesce is exactly that shape: the builder merges its typed
    ``fields`` from each branch's CONSTRUCTION-time schema but its
    ``guaranteed_fields`` from a separately graph-walked effective guarantee
    (elspeth-0b14977817), so a pass-through branch declaring only the field it
    rewrites yields a merged schema guaranteeing category/id/price/product
    while declaring description alone. Against a locked sink the build stayed
    green and every row died at the sink's input preflight
    (elspeth-1451ff385f).

    The two channels are decoupled BY DESIGN — ``fields`` is what the node
    typed, ``guaranteed_fields`` is what the graph proves will be present, and
    the walk yields names without types, so forcing them to agree could only
    declare the missing names as ``any``, which is incompatible with every
    concrete consumer type. The fix is to check the second channel, not to
    collapse it into the first.

    Runs as a final pass rather than inline in ``validate_single_edge`` so a
    graph tripping this AND a pre-existing check keeps reporting the
    pre-existing error — the ordering discipline
    ``validate_transform_output_field_collisions`` (elspeth-cfcd333f83) and
    its two siblings each cite. The bypass-path calls stay where they are:
    moving them here would relocate errors that shape is already reported at.

    Re-checking the bypass edges here is verdict-neutral by CONSTRUCTION, not
    by convention: their call site runs earlier in program order, so if the
    condition holds on such an edge that call has already raised and this one
    is unreachable as the raiser. The visible consequence is that error
    PRIORITY for this check varies with whether the producer is typed — the
    rejected SET does not. Do not "tidy" the two sites into one: collapsing
    them relocates the bypass errors elspeth-9615d6c75a pins.
    """
    # Same memoized resolution the edge loop uses — this pass walks every edge
    # again, and get_effective_producer_schema recurses through gate chains
    # (the O(N^2) → O(N) note on the loop above applies identically here).
    schema_cache: dict[str, type[PluginSchema] | None] = {}
    definite_emits_caches = DefiniteEmitsCaches()
    for from_id, to_id, edge_data in graph._graph.edges(data=True):
        if edge_data["mode"] == RoutingMode.DIVERT:
            continue
        to_info = graph.get_node_info(to_id)
        # Correlated barriers compare all incoming branches together in their
        # own validators — same exclusion validate_single_edge applies.
        if to_info.node_type in (NodeType.COALESCE, NodeType.ROW_UNION):
            continue
        consumer_schema = to_info.input_schema
        # Cheap guard first: the helper declines unless the consumer forbids
        # extras, and resolving the producer schema is the expensive half —
        # on a passing edge its only product is a name in an error never
        # raised.
        if consumer_schema is None or consumer_schema.model_config["extra"] != "forbid":
            continue
        producer_schema = get_effective_producer_schema(graph, from_id, _cache=schema_cache)
        # The producer's own EXTRAS FIREWALL, mirroring composer
        # `_producer_emit_profile`'s `extras_firewall`. A producer whose
        # output contract forbids extras emits EXACTLY its declared fields —
        # rows either match that set or die at its own preflight, never
        # downstream of it — so a name in its guarantee channel that is not
        # in its model provably never reaches this consumer and cannot kill
        # a row here.
        #
        # Skipping is required for soundness, not just economy. A REDUCTIVE
        # producer's guarantee channel can describe fields it consumes rather
        # than emits (batch_stats declaring `value` while emitting
        # count/sum), and the certainty this check rests on — "a guarantee
        # means every row WILL carry the field" — holds only for a guarantee
        # about OUTPUT. The firewall is what distinguishes the two: an
        # extras-allowing producer (a union coalesce's merged schema is
        # mode: flexible, as is an under-declaring pass-through transform's)
        # really does forward the fields it guarantees but never typed.
        if producer_schema is not None and producer_schema.model_config["extra"] != "allow":
            continue
        _validate_locked_consumer_guaranteed_extras(
            graph,
            from_id,
            to_id,
            producer_schema=producer_schema,
            consumer_schema=consumer_schema,
            definite_emits_caches=definite_emits_caches,
        )


def validate_forgiven_field_ancestor_types(graph: ExecutionGraph) -> None:
    """Type-check missing-arm-forgiven fields against their ancestor declarations.

    ``check_compatibility``'s missing arm forgives a consumer-required field
    the producer never typed when the guarantee channel proves it present and
    the producer's contract admits undeclared fields (elspeth-7d68b04878).
    The forgiveness is name-based, so the forgiven population exits the
    type-mismatch arm entirely — even when an ancestor DID declare the
    field's type and it provably conflicts with the consumer's declaration.
    The verdict then flips on how much a BRANCH declared: fully-declared
    branches are rejected by the type arm, under-declared branches build
    green and every row dies typed at the consumer's input preflight
    (elspeth-85e8afa2f5, the type-axis residue of the guarantee-aware
    missing arm).

    This pass restores the declared-control verdict where it is knowable:
    for each field the missing arm forgave, ``resolve_guaranteed_field_type``
    walks the guarantee topology for the NEAREST ancestor declaration and
    rejects only on a unanimous, concrete, incompatible type — the same
    ``FIELD_TYPE_MAP`` + ``_types_compatible`` policy the declared arm
    applies, via ``resolved_guarantee_type_mismatch``. Everywhere the type is
    genuinely unknowable (observed ancestors, ``any`` declarations,
    cross-branch disagreement) it ABSTAINS and the per-row preflight keeps
    the verdict — the posture the dynamic/observed bypass paths have always
    shipped. Monotonicity is the invariant: this pass may only reproduce
    verdicts that declaring the field on the producing branches would
    already produce, so declaring MORE can never flip a green build red or
    a red build green.

    Only an open typed producer can carry undeclared fields. An optional
    consumer field needs both guaranteed presence and a non-null value
    before an incompatible carried type rules out every row.

    Runs as a final pass, after every pre-existing check, for the ordering
    discipline its neighbours cite: a graph tripping this AND an earlier
    check keeps reporting the earlier error. Unlike
    ``_validate_locked_consumer_guaranteed_extras`` this raise site needs no
    sink-missing accumulation: ``validate_sink_required_fields`` runs before
    this pass, so a dual-violation graph already reported its missing-field
    verdict and never reaches here.
    """
    schema_cache: dict[str, type[PluginSchema] | None] = {}
    guarantee_cache: dict[str, frozenset[str]] = {}
    type_cache: dict[tuple[str, str], ResolvedGuaranteeType | None] = {}
    for from_id, to_id, edge_data in graph._graph.edges(data=True):
        if edge_data["mode"] == RoutingMode.DIVERT:
            continue
        to_info = graph.get_node_info(to_id)
        # Correlated barriers compare all incoming branches together in their
        # own validators — same exclusion the sibling passes apply.
        if to_info.node_type in (NodeType.COALESCE, NodeType.ROW_UNION):
            continue
        consumer_schema = to_info.input_schema
        if consumer_schema is None or not consumer_schema.model_fields:
            continue
        producer_schema = get_effective_producer_schema(graph, from_id, _cache=schema_cache)
        if producer_schema is None:
            continue
        # NOTE: We control all schemas via PluginSchema base class which sets
        # model_config["extra"]. Direct access is correct per Tier 1 trust
        # model - missing key would be our bug.
        if len(producer_schema.model_fields) == 0:
            continue  # observed producer: bypass paths keep their per-row posture
        if producer_schema.model_config["extra"] != "allow":
            continue  # extras firewall: a closed producer forwards nothing undeclared
        forgiven_candidates = [
            (field_name, consumer_field)
            for field_name, consumer_field in consumer_schema.model_fields.items()
            if field_name not in producer_schema.model_fields
        ]
        if not forgiven_candidates:
            continue
        producer_guaranteed = walk_effective_guaranteed_fields(graph, from_id, guarantee_cache)
        for field_name, consumer_field in forgiven_candidates:
            if field_name not in producer_guaranteed:
                continue
            resolved = resolve_guaranteed_field_type(graph, from_id, field_name, cache=type_cache)
            if resolved is None or (not consumer_field.is_required() and resolved.may_be_none):
                continue  # unknowable: the per-row preflight keeps the verdict
            mismatch = resolved_guarantee_type_mismatch(resolved.field_type, consumer_field.annotation)
            if mismatch is None:
                continue
            expected_name, actual_name = mismatch
            from_info = graph.get_node_info(from_id)
            declared_by = ", ".join(sorted(resolved.declared_by))
            raise EdgeContractError(
                f"Schema contract violation: edge '{from_id}' → '{to_id}'\n"
                f"  Consumer ({to_info.plugin_name}) declares '{field_name}' as {expected_name}{' (required)' if consumer_field.is_required() else ''}, "
                f"but rows arrive typed {actual_name}: the graph guarantees '{field_name}' is present — "
                f"the producing nodes never declare it — and the nearest ancestor declaration types it "
                f"{actual_name} (declared by: {declared_by}). Every row would fail the consumer's input "
                f"preflight at runtime.\n"
                f"\n"
                f"Fix: Either:\n"
                f"  1. Align the consumer's declared type ('{field_name}: {resolved.field_type}') if it "
                f"should accept what arrives, or\n"
                f"  2. Insert a type_coerce transform before this consumer converting '{field_name}' to "
                f"{expected_name} on a field every arriving row carries (declare the transform's arriving type in schema.fields), or\n"
                f"  3. Remove '{field_name}' from the consumer's declaration AND drop it before this "
                f"consumer (a field_mapper with select_only: true) if the consumer does not need it",
                from_node_id=str(from_id),
                to_node_id=str(to_id),
                producer_schema_name=producer_schema.__name__,
                consumer_schema_name=consumer_schema.__name__,
                compatibility_result=CompatibilityResult(
                    compatible=False,
                    type_mismatches=((field_name, expected_name, actual_name),),
                ),
                component_type=to_info.node_type.value,
                from_component_type=from_info.node_type.value,
            )


def validate_observed_producer_declared_types(graph: ExecutionGraph) -> None:
    """Type-check a typed consumer's fields across observed producers.

    ``validate_single_edge`` abandons an edge before Phase-2 type validation
    when either side is dynamic (None) or observed, and
    ``validate_forgiven_field_ancestor_types`` scopes itself to TYPED
    producers — so a consumer's concrete declared type was never checked
    against anything when the producer in between was observed, even where
    the arriving type is PROVABLE. The live shape (elspeth-e6e552ce34): an
    observed csv source (every cell str by construction) → value-preserving
    observed branches → observed union coalesce → field_mapper declaring
    ``id: int``. Authoring validation and preview passed twice; every merged
    row then died typed at the consumer's input preflight.

    This pass closes exactly that bypass: for each non-DIVERT edge whose
    EFFECTIVE producer schema is dynamic or observed and whose consumer
    declares model fields, ``resolve_guaranteed_field_type`` walks
    the guarantee topology (through value-preserving pass-throughs down to a
    structural source declaration — see the walk's docstring) and
    ``resolved_guarantee_type_mismatch`` applies the same declared-arm
    compatibility policy the forgiven-field pass uses. Everywhere the type
    is not provable — a non-preserving pass-through in the path, a source
    without a structural type, cross-branch disagreement, a mid-path
    INTRODUCED field no ancestor vouches for — the walk abstains and the
    per-row preflight keeps the verdict, the posture these edges have always
    shipped. Certain death is what makes rejection sound: a REQUIRED field
    either arrives carrying the provably-wrong type (dies at the type arm)
    or does not arrive (dies at the required arm). Optional fields are
    checked only when every row carries a non-null value.

    Scope notes: COALESCE/ROW_UNION consumers keep their dedicated
    validators (same exclusion every sibling pass applies); SINK consumers
    participate — a sink's typed declaration kills rows exactly like a
    transform's. Runs as a final pass after every pre-existing check, per
    the house ordering discipline: a graph tripping this AND an earlier
    check keeps reporting the earlier error.
    """
    schema_cache: dict[str, type[PluginSchema] | None] = {}
    guarantee_cache: dict[str, frozenset[str]] = {}
    type_cache: dict[tuple[str, str], ResolvedGuaranteeType | None] = {}
    for from_id, to_id, edge_data in graph._graph.edges(data=True):
        if edge_data["mode"] == RoutingMode.DIVERT:
            continue
        to_info = graph.get_node_info(to_id)
        if to_info.node_type in (NodeType.COALESCE, NodeType.ROW_UNION):
            continue
        consumer_schema = to_info.input_schema
        if consumer_schema is None or not consumer_schema.model_fields:
            continue
        producer_schema = get_effective_producer_schema(graph, from_id, _cache=schema_cache)
        if producer_schema is not None and producer_schema.model_fields:
            continue  # typed producer: check_compatibility + the forgiven pass own this edge
        for field_name, consumer_field in consumer_schema.model_fields.items():
            if not consumer_field.is_required() and field_name not in walk_effective_guaranteed_fields(graph, from_id, guarantee_cache):
                continue
            resolved = resolve_guaranteed_field_type(graph, from_id, field_name, cache=type_cache)
            if resolved is None or (not consumer_field.is_required() and resolved.may_be_none):
                continue  # unknowable: the per-row preflight keeps the verdict
            mismatch = resolved_guarantee_type_mismatch(resolved.field_type, consumer_field.annotation)
            if mismatch is None:
                continue
            expected_name, actual_name = mismatch
            from_info = graph.get_node_info(from_id)
            declared_by = ", ".join(sorted(resolved.declared_by))
            raise EdgeContractError(
                f"Observed-schema type violation: edge '{from_id}' → '{to_id}'\n"
                f"  Consumer ({to_info.plugin_name}) declares '{field_name}' as {expected_name}{' (required)' if consumer_field.is_required() else ''}, "
                f"but rows provably arrive typed {actual_name}: the producing chain is observed-schema, and "
                f"the value originates at {declared_by}, which types every cell it emits as {actual_name}. "
                f"Every row would fail the consumer's input preflight at runtime.\n"
                f"\n"
                f"Fix: Either:\n"
                f"  1. Align the consumer's declared type ('{field_name}: {resolved.field_type}') if it "
                f"should accept what arrives, or\n"
                f"  2. Insert a type_coerce transform before this consumer converting '{field_name}' to "
                f"{expected_name} and declaring it in the transform's schema.fields, or\n"
                f"  3. Declare '{field_name}: {expected_name}' in the SOURCE's schema.fields (mode: fixed "
                f"or flexible) if the column genuinely holds {expected_name} values — the source then "
                f"coerces at ingest and the declaration carries the type",
                from_node_id=str(from_id),
                to_node_id=str(to_id),
                producer_schema_name=producer_schema.__name__ if producer_schema is not None else "(dynamic)",
                consumer_schema_name=consumer_schema.__name__,
                compatibility_result=CompatibilityResult(
                    compatible=False,
                    type_mismatches=((field_name, expected_name, actual_name),),
                ),
                component_type=to_info.node_type.value,
                from_component_type=from_info.node_type.value,
            )


def _validate_locked_consumer_guaranteed_extras(
    graph: ExecutionGraph,
    from_node_id: str,
    to_node_id: str,
    *,
    producer_schema: type[PluginSchema] | None,
    consumer_schema: type[PluginSchema] | None,
    definite_emits_caches: DefiniteEmitsCaches | None = None,
) -> None:
    """Build-time mirror of composer Rule A: guaranteed extras vs a locked input.

    ``check_compatibility``'s extras arm compares schema against schema, so the
    edges it never sees (a dynamic producer, an observed producer — the two arms
    ``validate_single_edge`` abandons before Phase 2) used to leave a locked
    (``extra='forbid'``) consumer unchecked against a producer whose promises
    travel in the OTHER channel — ``guaranteed_fields``. A
    guarantee means every row WILL carry the field; a locked consumer that
    does not admit it kills every such row at the executor input preflight
    (``engine/executors/transform.py`` ``model_validate``; ``sink.py`` /
    ``aggregation.py`` / ``collector.py`` for their consumers — ``collector.py``
    is listed here only as of elspeth-c2fa61cf57, which added the preflight it
    had never had; until then this list named a runtime backstop that did not
    exist for collectors, and the deferral was unsound for that one kind).
    That certainty is what makes
    build-time rejection sound: reject only where the death is certain, never
    on a guess — an abstaining producer has no guarantees, so it cannot trip
    this.

    The composer half is Rule A (``locked_input_extras``,
    ``web/composer/state.py``); without this arm the compose-vs-runtime seam
    was open on the YAML surface (elspeth-9615d6c75a): the locked-input
    pipeline built green and died per-row on row 1.

    Admitted = every declared model field, required or optional — an optional
    declared field is legitimate input, not an extra (the boundary
    ``TestExtrasFirewallDirection`` pins).

    For a SINK consumer the rejection ACCUMULATES the sink required-fields
    verdict rather than pre-empting it — see the raise site for why ordering
    alone is not a fix.
    """
    if consumer_schema is None:
        return
    if consumer_schema.model_config["extra"] != "forbid":
        return

    # DEFINITE EMITS, not effective guarantees. The two agree everywhere except
    # at a node declaring ``forwards_input_fields`` — a transform that forwards
    # the whole row minus a named removal set but cannot claim
    # ``passes_through_input`` (line_explode drops its ``source_field``,
    # json_explode its ``array_field``, field_mapper its rename sources,
    # batch_outlier_annotator drops whole ROWS). The presence walk stops at
    # those nodes, which hid an upstream llm's ``<response_field>_usage`` /
    # ``_model`` from this check: the graph built green on both gates and every
    # row died at the locked consumer's per-row preflight
    # (elspeth-15c72686f2). The walk is additive over the presence answer, so
    # every rejection this function made before it still fires, unchanged.
    producer_guaranteed = get_definite_emitted_fields(graph, from_node_id, definite_emits_caches)
    extras = producer_guaranteed - frozenset(consumer_schema.model_fields)
    if not extras:
        return

    from_info = graph.get_node_info(from_node_id)
    to_info = graph.get_node_info(to_node_id)

    # A SINK consumer can violate BOTH rules on the same edge: the producer
    # guarantees a field the locked sink forbids AND fails to guarantee one
    # the sink requires. The dedicated sweep that reports the second half
    # (validate_sink_required_fields) runs strictly AFTER this edge loop and
    # is unreachable once this raises, so reporting extras alone left the
    # runtime proposing "insert a field_mapper with select_only: true to drop
    # the extras" — a repair that leaves the sink still requiring a field
    # nothing provides. That is a FALSE repair signal to an LLM authoring
    # loop, so the verdict is assembled here rather than ordered
    # (elspeth-9615d6c75a). Phase 1 already defers sink required-fields to the
    # sweep for the abstention reason documented above; consulting the rule's
    # single owner keeps this raise site honest without duplicating it.
    sink_missing = _sink_required_missing_fields(graph, to_node_id, from_node_id, {}) if to_info.node_type == NodeType.SINK else frozenset()

    extras_report = (
        f"Schema contract violation: edge '{from_node_id}' → '{to_node_id}'\n"
        f"  Consumer ({to_info.plugin_name}) input is locked (mode: fixed) and accepts: "
        f"{sorted(consumer_schema.model_fields)}\n"
        f"  Producer ({from_info.plugin_name}) guarantees fields: {sorted(producer_guaranteed)}\n"
        f"  Extra fields rejected by consumer input contract: {sorted(extras)}\n"
        f"\n"
        f"Fix: Either:\n"
        f"  1. Add the extra field(s) to the consumer's schema.fields if it should accept them "
        f"— their presence is proven by the guarantee, and declaring them on the producing "
        f"branches too restores build-time TYPE checking for them (left undeclared there, "
        f"their types are checked only per-row at the consumer preflight), or\n"
        f"  2. Relax the consumer schema to mode: flexible WITHOUT declaring the extra fields, "
        f"so it admits them as undeclared, or\n"
        f"  3. Insert a field_mapper with select_only: true to drop the extras before this consumer"
    )

    if sink_missing:
        message = (
            f"{_sink_required_violation_message(to_info.plugin_name, from_node_id, sink_missing, walk_effective_guarantee_vote(graph, from_node_id, {}).fields, upstream_name_resolution(graph, to_node_id, {}))}\n"
            f"\n"
            f"The same edge ALSO violates the consumer's locked input contract. "
            f"BOTH must be repaired — dropping the extras alone leaves the sink "
            f"requiring {sorted(sink_missing)} that nothing guarantees:\n"
            f"{extras_report}"
        )
    else:
        message = extras_report

    raise EdgeContractError(
        message,
        from_node_id=str(from_node_id),
        to_node_id=str(to_node_id),
        producer_schema_name=producer_schema.__name__ if producer_schema is not None else "(dynamic)",
        consumer_schema_name=consumer_schema.__name__,
        compatibility_result=CompatibilityResult(
            compatible=False,
            missing_fields=tuple(sorted(sink_missing)),
            extra_fields=tuple(sorted(extras)),
        ),
        component_type=to_info.node_type.value,
        from_component_type=from_info.node_type.value,
    )


def get_effective_producer_schema(
    graph: ExecutionGraph,
    node_id: str,
    _cache: dict[str, type[PluginSchema] | None] | None = None,
) -> type[PluginSchema] | None:
    """Get effective output schema, walking through pass-through nodes (gates, coalesce).

    Gates and coalesce nodes don't transform data - they inherit schema from their
    upstream producers. This method walks backwards through the graph to find the
    nearest schema-carrying producer.

    Results are memoized in ``_cache`` to avoid redundant recursion through
    long gate chains (O(N) depth per gate → O(1) with cache).

    Args:
        graph: The execution graph to resolve against
        node_id: Node to get effective schema for
        _cache: Internal memoization dict, created on first call.

    Returns:
        Output schema type, or None if dynamic

    Raises:
        GraphValidationError: If pass-through node has no incoming edges (graph construction bug)
    """
    if _cache is None:
        _cache = {}

    if node_id in _cache:
        return _cache[node_id]

    node_info = graph.get_node_info(node_id)

    # If node has output_schema, return it directly
    if node_info.output_schema is not None:
        _cache[node_id] = node_info.output_schema
        return node_info.output_schema

    # Coalesce nodes are NOT pass-throughs — they transform data via merge
    # strategy (nested wraps in {branch: data}, union merges fields, select
    # picks a branch).  Strategy-aware handling:
    #   - select: passes through one branch unchanged → trace that branch's schema
    #   - union:  builder synthesizes typed field schema → build PluginSchema class
    #   - nested: all fields are "any" type → return None (nothing useful to validate)
    if node_info.node_type == NodeType.COALESCE:
        merge_strategy = node_info.config["merge"]
        if merge_strategy == "select":
            # Select merge passes through the selected branch's data unchanged.
            # Trace back to that branch's producer schema for type validation.
            if "select_branch" not in node_info.config:
                raise GraphValidationError(
                    f"Coalesce node '{node_id}' has merge strategy 'select' but "
                    "no 'select_branch' in config. This indicates a graph construction bug.",
                    component_id=str(node_id),
                    component_type="coalesce",
                )
            select_branch = node_info.config["select_branch"]
            # Identity branch: COPY edge from gate to coalesce with label == select_branch
            for from_id, _, _key, edge_data in graph._graph.in_edges(node_id, keys=True, data=True):
                if edge_data["mode"] == RoutingMode.COPY and edge_data["label"] == select_branch:
                    result = get_effective_producer_schema(graph, from_id, _cache)
                    _cache[node_id] = result
                    return result
            # Transform branch: last transform's edge has label "continue", not
            # the branch name. Resolve the last node — for a NESTED branch
            # (select_branch names another coalesce, spec §7 rules 2/5) that
            # is the inner coalesce's own node, not a backward-walkable
            # transform chain; _resolve_branch_endpoints handles both shapes
            # declaratively (elspeth-0bd2cde19a round-2 F2).
            _first, last = graph._resolve_branch_endpoints(NodeID(node_id), select_branch)
            result = get_effective_producer_schema(graph, last, _cache)
            _cache[node_id] = result
            return result
        if merge_strategy == "union" and node_info.output_schema_config is not None and not node_info.output_schema_config.is_observed:
            # Union merge: the builder sets output_schema_config with concrete
            # field types.  Build a PluginSchema class from it so PHASE 2 edge
            # validation can type-check downstream.
            result = build_coalesce_schema(node_info.output_schema_config, coalesce_id=str(node_id))
            _cache[node_id] = result
            return result
        # nested merge, observed union, or no synthesized schema: return None (dynamic)
        _cache[node_id] = None
        return None

    # Gates are true pass-throughs — inherit schema from upstream producers
    if node_info.node_type == NodeType.GATE:
        incoming = list(graph._graph.in_edges(node_id, keys=True, data=True))

        if not incoming:
            # Pass-through node with no inputs is a graph construction bug - CRASH
            raise GraphValidationError(
                f"{node_info.node_type.capitalize()} node '{node_id}' has no incoming edges - this indicates a bug in graph construction",
                component_id=str(node_id),
                component_type=node_info.node_type.value,
            )

        # Gather all input schemas for validation
        all_schemas: list[tuple[str, type[PluginSchema] | None]] = []
        for from_id, _, _key, _ in incoming:
            schema = get_effective_producer_schema(graph, from_id, _cache)
            all_schemas.append((from_id, schema))

        # For multi-input nodes, check for mixed observed/explicit schemas first
        # Mixed observed/explicit branches create semantic mismatches that cause runtime failures
        if len(all_schemas) > 1:
            observed_branches = [(nid, s) for nid, s in all_schemas if is_observed_schema(s)]
            explicit_branches = [(nid, s) for nid, s in all_schemas if not is_observed_schema(s)]

            if observed_branches and explicit_branches:
                # Mixed observed/explicit - reject with clear error
                observed_names = [nid for nid, _ in observed_branches]
                # Schema is guaranteed non-None here (explicit_branches filtered out observed/None)
                explicit_names = [f"{nid} ({s.__name__})" for nid, s in explicit_branches if s is not None]
                raise GraphValidationError(
                    f"{node_info.node_type.capitalize()} '{node_id}' has mixed observed/explicit schemas - "
                    f"this is not allowed because observed branches may produce rows missing fields "
                    f"expected by downstream consumers. "
                    f"Observed branches: {observed_names}, explicit branches: {explicit_names}. "
                    f"Fix: ensure all branches produce explicit schemas with compatible fields, "
                    f"or all branches produce observed schemas.",
                    component_id=str(node_id),
                    component_type=node_info.node_type.value,
                )

            # All explicit - verify structural compatibility
            if len(explicit_branches) > 1:
                _first_id, first_schema = explicit_branches[0]
                for _other_id, other_schema in explicit_branches[1:]:
                    compatible, error_msg = schemas_structurally_compatible(first_schema, other_schema)
                    if not compatible:
                        # Schemas are guaranteed non-None here (explicit_branches filtered out observed/None)
                        first_name = first_schema.__name__ if first_schema is not None else "observed"
                        other_name = other_schema.__name__ if other_schema is not None else "observed"
                        raise GraphValidationError(
                            f"{node_info.node_type.capitalize()} '{node_id}' receives incompatible schemas from "
                            f"multiple inputs - this is a graph construction bug. "
                            f"First input: {first_name}, other input: {other_name}. {error_msg}",
                            component_id=str(node_id),
                            component_type=node_info.node_type.value,
                        )

        # Return first schema (all are now either all-observed or all-explicit-compatible)
        result = all_schemas[0][1]
        _cache[node_id] = result
        return result

    # Not a pass-through node and no schema - return None (observed)
    _cache[node_id] = None
    return None


def is_observed_schema(schema: type[PluginSchema] | None) -> bool:
    """Check if a schema is observed (accepts any fields, types inferred from data).

    A schema is observed if:
    - It is None (unspecified output_schema)
    - It has no fields and allows extra fields (structural observed)

    Args:
        schema: Schema class or None

    Returns:
        True if schema is observed, False if explicit (fixed/flexible)
    """
    if schema is None:
        return True

    # Structural observed: no fields + extra="allow"
    # NOTE: We control all schemas via PluginSchema base class which sets model_config["extra"].
    # Direct access is correct per Tier 1 trust model - missing key would be our bug.
    return len(schema.model_fields) == 0 and schema.model_config["extra"] == "allow"


def schemas_structurally_compatible(schema_a: type[PluginSchema] | None, schema_b: type[PluginSchema] | None) -> tuple[bool, str]:
    """Check if two schemas are structurally compatible (not by class identity).

    Uses check_compatibility() for structural comparison. Handles observed schemas
    which are compatible with anything.

    Args:
        schema_a: First schema (or None for observed)
        schema_b: Second schema (or None for observed)

    Returns:
        Tuple of (is_compatible, error_message). If compatible, error_message is empty.
    """
    # Both observed - compatible
    if is_observed_schema(schema_a) and is_observed_schema(schema_b):
        return True, ""

    # One observed, one explicit - for general compatibility, allow this
    # (Pass-through nodes use stricter checking via _check_passthrough_schema_homogeneity)
    if is_observed_schema(schema_a) or is_observed_schema(schema_b):
        return True, ""

    # Both explicit schemas - same class is trivially compatible
    if schema_a is schema_b:
        return True, ""

    # At this point both schemas are explicit (not None, not dynamic)
    # Type narrowing for mypy: we've already returned if either is dynamic/None
    assert schema_a is not None and schema_b is not None

    # Both explicit schemas - use bidirectional structural comparison
    # For coalesce/pass-through nodes, schemas must be mutually compatible
    result_ab = check_compatibility(schema_a, schema_b)
    result_ba = check_compatibility(schema_b, schema_a)

    if result_ab.compatible and result_ba.compatible:
        return True, ""

    # Build error message showing what's incompatible
    errors = []
    if not result_ab.compatible:
        errors.append(f"{schema_a.__name__} -> {schema_b.__name__}: {result_ab.error_message}")
    if not result_ba.compatible:
        errors.append(f"{schema_b.__name__} -> {schema_a.__name__}: {result_ba.error_message}")
    return False, "; ".join(errors)


def validate_coalesce_compatibility(
    graph: ExecutionGraph,
    coalesce_id: str,
    *,
    _schema_cache: dict[str, type[PluginSchema] | None] | None = None,
) -> None:
    """Validate all inputs to coalesce node have compatible schemas.

    Strategy-aware: only ``union`` requires cross-branch schema compatibility.
    ``nested`` and ``select`` strategies have no cross-branch constraint because
    branches are keyed separately (nested) or only one branch is used (select).

    Args:
        graph: The execution graph to validate against
        coalesce_id: Coalesce node ID
        _schema_cache: Shared memoization dict for schema resolution.

    Raises:
        GraphValidationError: If branches have incompatible schemas
    """
    incoming = list(graph._graph.in_edges(coalesce_id, keys=True, data=True))

    if not incoming:
        raise GraphValidationError(
            f"Coalesce '{coalesce_id}' has no incoming edges — this is a graph construction bug",
            component_id=str(coalesce_id),
            component_type="coalesce",
        )
    if len(incoming) < 2:
        return  # Degenerate case (1 branch) - always compatible

    # Determine merge strategy from node config.
    # Config is populated by the builder — direct access is correct (Tier 1).
    node_info = graph.get_node_info(coalesce_id)
    merge_strategy = node_info.config["merge"]

    # nested/select strategies have no cross-branch schema constraint
    if merge_strategy in ("nested", "select"):
        return

    # union strategy: gather all branch schemas and validate
    all_schemas: list[tuple[str, type[PluginSchema] | None]] = []
    for from_id, _, _key, _ in incoming:
        schema = get_effective_producer_schema(graph, from_id, _cache=_schema_cache)
        all_schemas.append((from_id, schema))

    # Reject mixed observed/explicit schemas
    observed_branches = [(nid, s) for nid, s in all_schemas if is_observed_schema(s)]
    explicit_branches = [(nid, s) for nid, s in all_schemas if not is_observed_schema(s)]

    if observed_branches and explicit_branches:
        observed_names = [nid for nid, _ in observed_branches]
        explicit_names = [f"{nid} ({s.__name__})" for nid, s in explicit_branches if s is not None]
        raise GraphValidationError(
            f"Coalesce '{coalesce_id}' has mixed observed/explicit schemas - "
            f"this is not allowed because observed branches may produce rows missing fields "
            f"expected by downstream consumers. "
            f"Observed branches: {observed_names}, explicit branches: {explicit_names}. "
            f"Fix: ensure all branches produce explicit schemas with compatible fields, "
            f"or all branches produce observed schemas.",
            component_id=str(coalesce_id),
            component_type="coalesce",
        )

    # All explicit: verify structural compatibility across branches
    if len(explicit_branches) > 1:
        _first_id, first_schema = explicit_branches[0]
        for other_id, other_schema in explicit_branches[1:]:
            compatible, error_msg = schemas_structurally_compatible(first_schema, other_schema)
            if not compatible:
                first_name = first_schema.__name__ if first_schema else "observed"
                other_name = other_schema.__name__ if other_schema else "observed"
                raise GraphValidationError(
                    f"Coalesce '{coalesce_id}' receives incompatible schemas from "
                    f"multiple branches: first branch has {first_name}, "
                    f"branch from '{other_id}' has {other_name}. {error_msg}",
                    component_id=str(coalesce_id),
                    component_type="coalesce",
                )


def validate_row_union_compatibility(
    graph: ExecutionGraph,
    row_union_id: str,
    *,
    _schema_cache: dict[str, type[PluginSchema] | None] | None = None,
) -> None:
    """Validate all provably fixed row_union branch schemas are compatible.

    row_union is a correlated ``UNION ALL``: it preserves every branch row
    unchanged and publishes them as one long-format stream. Two known fixed
    schemas that are not mutually compatible therefore make the stream's
    declared contract false. Observed/unknown schemas continue to abstain
    because their runtime rows may still be compatible.
    """
    incoming = list(graph._graph.in_edges(row_union_id, keys=True, data=True))
    explicit_branches: list[tuple[str, type[PluginSchema], SchemaConfig | None]] = []
    for from_id, _, _key, edge_data in incoming:
        if edge_data["mode"] == RoutingMode.DIVERT:
            # Failure/quarantine payloads do not conform to the producer's
            # success schema, so that declaration proves nothing here.
            continue
        schema = get_effective_producer_schema(graph, from_id, _cache=_schema_cache)
        if is_observed_schema(schema):
            continue
        assert schema is not None
        explicit_branches.append(
            (
                from_id,
                schema,
                get_effective_producer_schema_config(graph, from_id),
            )
        )

    if len(explicit_branches) < 2:
        return

    for (first_id, first_schema, first_config), (other_id, other_schema, other_config) in combinations(explicit_branches, 2):
        if first_config is not None and other_config is not None:
            compatible, conflicting_fields, error_msg = row_union_schema_configs_compatible(first_config, other_config)
        else:
            # An explicit model without its originating SchemaConfig cannot be
            # proven flexible. Preserve the historical fail-closed full-shape
            # comparison for that incomplete Tier-1 graph metadata.
            compatible, error_msg = schemas_structurally_compatible(first_schema, other_schema)
            conflicting_fields = ()
        if compatible:
            continue
        conflict_suffix = f" Conflicting fields: {list(conflicting_fields)}." if conflicting_fields else ""
        raise GraphValidationError(
            f"row_union '{row_union_id}' receives incompatible schemas from multiple branches: "
            f"branch from '{first_id}' has {first_schema.__name__}, "
            f"branch from '{other_id}' has {other_schema.__name__}.{conflict_suffix} {error_msg}",
            component_id=str(row_union_id),
            component_type="row_union",
        )


def get_effective_producer_schema_config(
    graph: ExecutionGraph,
    node_id: str,
    *,
    _visited: frozenset[str] = frozenset(),
) -> SchemaConfig | None:
    """Resolve a producer's schema mode through true pass-through gates."""
    if node_id in _visited:
        return None
    node_info = graph.get_node_info(node_id)
    if node_info.output_schema_config is not None:
        return node_info.output_schema_config
    if node_info.node_type != NodeType.GATE:
        return None

    incoming_configs = [
        get_effective_producer_schema_config(
            graph,
            from_id,
            _visited=_visited | {node_id},
        )
        for from_id, _, _key, edge_data in graph._graph.in_edges(node_id, keys=True, data=True)
        if edge_data["mode"] != RoutingMode.DIVERT
    ]
    if not incoming_configs or any(config is None for config in incoming_configs):
        return None
    first = incoming_configs[0]
    return first if all(config == first for config in incoming_configs[1:]) else None


def row_union_schema_configs_compatible(
    first: SchemaConfig,
    second: SchemaConfig,
) -> tuple[bool, tuple[str, ...], str]:
    """Compare two explicit row_union branch declarations.

    Fixed/fixed declarations are exact contracts and therefore require full
    mutual structural compatibility. If either side is flexible, undeclared
    fields remain possible on that branch; only incompatible types on fields
    both sides explicitly declare are mechanically provable.
    """
    if first.fields is None or second.fields is None:
        return True, (), ""

    first_fields = {field.name: field for field in first.fields}
    second_fields = {field.name: field for field in second.fields}
    if first.mode == "fixed" and second.mode == "fixed":
        first_schema = build_coalesce_schema(first)
        second_schema = build_coalesce_schema(second)
        compatible, error_msg = schemas_structurally_compatible(first_schema, second_schema)
        if compatible:
            return True, (), ""
        conflicting_fields = tuple(
            sorted(
                name
                for name in first_fields.keys() | second_fields.keys()
                if name not in first_fields or name not in second_fields or first_fields[name] != second_fields[name]
            )
        )
        return False, conflicting_fields, error_msg

    conflicting_fields = tuple(
        sorted(
            name
            for name in first_fields.keys() & second_fields.keys()
            if first_fields[name].field_type != "any"
            and second_fields[name].field_type != "any"
            and first_fields[name].field_type != second_fields[name].field_type
        )
    )
    if not conflicting_fields:
        return True, (), ""
    conflict_details = ", ".join(
        f"{name} ({first_fields[name].field_type} vs {second_fields[name].field_type})" for name in conflicting_fields
    )
    return False, conflicting_fields, f"Conflicting shared field types: {conflict_details}"


def _sink_required_missing_fields(
    graph: ExecutionGraph,
    sink_node_id: str,
    predecessor_id: str,
    cache: dict[str, EffectiveGuaranteeVote],
) -> frozenset[str]:
    """Evaluate the sink required-fields rule for ONE (sink, predecessor) pair.

    Single owner of the rule. ``validate_sink_required_fields`` sweeps every
    sink through it, and ``_validate_locked_consumer_guaranteed_extras``
    consults it for the one edge it is about to reject, so the two sites
    cannot drift into disagreeing about the same graph — the failure mode
    that produced elspeth-3283f2eaec and elspeth-cfcd333f83.

    ABSTENTION belongs to the rule, not to the caller: a predecessor that
    neither guarantees anything nor participated in the vote defers to
    SinkExecutor's per-row ``declared_required_fields`` enforcement and
    yields no build-time violation.
    """
    sink_required = graph.get_node_info(sink_node_id).declared_required_fields
    if not sink_required:
        return frozenset()

    vote = walk_effective_guarantee_vote(graph, predecessor_id, cache)
    if not vote.fields and not vote.participated:
        return frozenset()

    return sink_required - vote.fields


def upstream_name_resolution(graph: ExecutionGraph, node_id: str, cache: dict[str, FieldNameResolution]) -> FieldNameResolution:
    """The field-name spelling rule's build-time resolution for the rows arriving at ``node_id``, all predecessors united.

    For the missing-field verdicts' header-spelling hints, which speak of the
    node's whole input; the rule's refusal resolves each predecessor's vote
    through that predecessor's own output (``validate_declared_field_spellings``).

    A declaration names what the upstream makes of its spelling, so the build
    resolves it the way the rows' own contract will: through the renames of
    every source whose rows reach the node (``NodeInfo.field_renames``, each
    source's ``field_mapping``), followed through every transform rename on
    the way (``NodeInfo.renamed_input_fields``, e.g. field_mapper's
    ``mapping``), which carries the field's identity onto its new name. Where
    predecessors meet, their resolutions unite
    (``FieldNameResolution.union``). The walk follows live edges only
    (``_live_predecessors``), since a DIVERT edge delivers an error envelope,
    not the producer's row — the same reason the vote itself skips them.
    Membership in the node's upstream vote still decides whether a resolved
    name is refused. The Web Composer's Stage-1 mirror composes the same
    resolution over the same live wiring (``_live_name_resolution`` in
    web/composer/state.py).

    ``cache`` holds each node's OUTPUT resolution and may be shared across
    calls on one graph.
    """
    return FieldNameResolution.union(
        _output_name_resolution(graph, predecessor_id, cache) for predecessor_id in _live_predecessors(graph, node_id)
    )


def _output_name_resolution(graph: ExecutionGraph, node_id: str, cache: dict[str, FieldNameResolution]) -> FieldNameResolution:
    """The name resolution of the rows ``node_id`` emits: a source's own, else its input's past the node.

    At a source (``FieldNameResolution.of_source``): its renames and the
    closed upper bound of its output schema, which bounds the fields its
    rows can carry under a header's spelling. Past the node
    (``FieldNameResolution.past_node``): its renames, the fields a transform
    creates fresh (``freshly_created_fields``), its named removals, the
    closed upper bound of its output (``SchemaConfig.closed_field_names``) at
    a transform or aggregation, whose computed output schema the build
    assigns it, and whether its rows keep its input's field contracts at all
    (``keeps_input_field_contracts``: a reductive aggregation or collector
    records every field under its own name). The Web Composer's
    ``_producer_name_resolution`` passes the same facts. Iterative post-order
    over live predecessors, memoised in ``cache``, so a deep chain does not
    recurse.
    """
    pending: list[tuple[str, bool]] = [(node_id, False)]
    while pending:
        current, inputs_resolved = pending.pop()
        if current in cache:
            continue
        info = graph.get_node_info(current)
        if info.node_type is NodeType.SOURCE:
            cache[current] = FieldNameResolution.of_source(
                info.field_renames,
                carried_out=None if info.output_schema_config is None else info.output_schema_config.closed_field_names(),
            )
            continue
        predecessors = _live_predecessors(graph, current)
        if not inputs_resolved:
            pending.append((current, True))
            pending.extend((predecessor_id, False) for predecessor_id in predecessors if predecessor_id not in cache)
            continue
        output_config = info.output_schema_config
        cache[current] = FieldNameResolution.union(cache[predecessor_id] for predecessor_id in predecessors).past_node(
            renamed=info.renamed_input_fields,
            created=freshly_created_fields(
                declared_output_fields=info.declared_output_fields,
                renamed_input_fields=info.renamed_input_fields,
                passes_through_input=info.passes_through_input,
                forwards_input_fields=info.forwards_input_fields,
            ),
            removed=info.removed_input_fields,
            carried_out=(
                output_config.closed_field_names()
                if output_config is not None and info.node_type in (NodeType.TRANSFORM, NodeType.AGGREGATION)
                else None
            ),
            keeps_input_contracts=keeps_input_field_contracts(
                batch_output=info.node_type in (NodeType.AGGREGATION, NodeType.COLLECTOR),
                passes_through_input=info.passes_through_input,
                forwards_input_fields=info.forwards_input_fields,
            ),
        )
    return cache[node_id]


def header_spelling_hint(missing: frozenset[str], guaranteed: frozenset[str], resolution: FieldNameResolution) -> str:
    """One line naming each missing field that is a header spelling of a guaranteed one, or "".

    A required name is checked against a producer's guarantees fail-closed by
    set difference (Phase 1, the sink required-field rule), so a header
    spelling of a guaranteed field reads as simply "missing". When the
    predicate of the field-name spelling rule (operator ruling 2026-09-25)
    explains the miss, the verdict says so and names the remedy — the same
    sentence the source and ``validate_declared_field_spellings`` use.
    """
    spellings = header_spelled_names(missing, guaranteed, resolution, kind="read")
    if not spellings:
        return ""
    return f"  Header spellings: {describe_header_spellings(spellings)}.\n"


def _sink_required_violation_message(
    sink_plugin_name: str,
    predecessor_id: str,
    missing: frozenset[str],
    guaranteed: frozenset[str],
    resolution: FieldNameResolution,
) -> str:
    """The one wording of the sink required-fields verdict.

    Shared by the dedicated sweep and the per-edge combined report so a graph
    tripping BOTH rules states the sink half in exactly the words a graph
    tripping only the sink rule would use.

    The verdict states the CONTRACT, not only the symptom. ``guaranteed_fields``
    is a COMPLETE claim: a producer that declares any guarantee participates in
    the vote and is held to exactly the set it named, so ADDING a guarantee can
    narrow what build-time validation accepts (elspeth-e1f8a84c8b: three
    strictly-additive lines turn a green pipeline into a build-time reject).
    That is the ratified semantic — ``TestSinkRequiredFieldsAbstention`` pins
    the abstain/participate pair deliberately (elspeth-3283f2eaec) — but it is
    surprising enough that an author meets it only by hitting it, so the message
    is where it gets said.

    Route 2 is the one no author guesses, because "delete the declaration you
    just added" is counter-intuitive: a producer declaring NOTHING abstains, and
    ``SinkExecutor`` enforces the sink's requirement per row instead. Any edit
    here owes the enumeration all three routes — dropping one leaves an author
    with a rule they cannot discharge. The route COUNT is pinned by
    ``tests/unit/core/dag/test_sink_required_message_discharges.py`` rather than
    the wording, so rephrasing is free and silently losing a route is not.
    """
    return (
        f"Sink '{sink_plugin_name}' requires fields {sorted(missing)} "
        f"but its upstream '{predecessor_id}' does not guarantee them. "
        f"Likely causes: a coalesce union marked these fields optional "
        f"(branch-exclusive or AND-downgraded), or an upstream transform "
        f"did not declare them as guaranteed output.\n"
        f"\n"
        f"Contract: 'guaranteed_fields' is a COMPLETE claim, not a partial hint. "
        f"A producer that declares any guarantee is held to exactly that set at "
        f"build time, so ADDING a guarantee can narrow what validation accepts.\n"
        f"\n"
        f"Fix, any one of:\n"
        f"  1. Complete the upstream declaration so it guarantees "
        f"{sorted(missing)} as well.\n"
        f"  2. Remove 'guaranteed_fields' from the upstream entirely — a producer "
        f"that declares nothing ABSTAINS, and the sink's requirement is enforced "
        f"per row at runtime instead of at build time.\n"
        f"  3. Remove {sorted(missing)} from the sink's declared_required_fields."
        f"{_indented_header_spelling_hint(missing, guaranteed, resolution)}"
    )


def _indented_header_spelling_hint(missing: frozenset[str], guaranteed: frozenset[str], resolution: FieldNameResolution) -> str:
    """``header_spelling_hint`` as a trailing paragraph for a multi-line verdict, or ""."""
    hint = header_spelling_hint(missing, guaranteed, resolution)
    return f"\n\n{hint.strip()}" if hint else ""


def validate_sink_required_fields(graph: ExecutionGraph) -> None:
    """Validate each sink's declared_required_fields against upstream guarantees.

    For every SINK node with a non-empty declared_required_fields, check
    every direct predecessor's effective guaranteed fields (via the existing
    get_effective_guaranteed_fields() API). A sink's required fields must
    be a subset of its upstream guaranteed fields.

    This catches cases where:
    - A coalesce marks a field optional (branch-exclusive or AND-downgraded)
      and feeds a sink that requires it (direct or through a transform)
    - A transform's declared_output_fields don't include a field the sink requires
    - A source doesn't guarantee a field the sink requires

    Uses get_effective_guaranteed_fields() rather than reading
    output_schema_config.fields directly. The fields tuple is unreliable
    for shape-changing transforms that use the base _build_output_schema_config()
    — that base method copies INPUT fields into the output config, with
    only guaranteed_fields recomputed correctly. The effective-guarantees
    API is the single source of truth: it handles aggregations (dynamic
    output → no guarantees), coalesce strategies (union intersection,
    nested branch keys, select pass-through), and the base-class
    guaranteed_fields recomputation in one place.

    Parallel live and error routes retain their own payload origins.
    A failed step sends its input. A failed write adds metadata and
    enforces only required names at the fallback.

    Runs at build time rather than failing at runtime with a generic
    PluginContractViolation.

    Raises:
        GraphValidationError: if a sink's direct predecessor does not
            guarantee a field the sink requires.
    """
    # Shared cache across all sinks' predecessor walks. Mirrors the
    # schema_cache pattern at validate_edge_compatibility — avoids
    # re-walking common upstream nodes in fan-in topologies.
    effective_fields_cache: dict[str, EffectiveGuaranteeVote] = {}
    type_cache: dict[tuple[str, str], ResolvedGuaranteeType | None] = {}

    def payloads(sink: str) -> Iterator[tuple[str, str | None, bool]]:
        routes = ((str(sender), edge["mode"] == RoutingMode.DIVERT) for sender, _, edge in graph._graph.in_edges(sink, data=True))
        return sink_payloads(
            routes, lambda sender: () if graph.get_node_info(sender).node_type == NodeType.SINK else _live_predecessors(graph, sender)
        )

    for node_id, data in graph._graph.nodes(data=True):
        info = data["info"]
        if info.node_type != NodeType.SINK:
            continue

        for predecessor_id, origin, diverted in payloads(node_id):
            if diverted:
                sender = graph.get_node_info(predecessor_id)
                required = info.declared_required_fields
                schema = info.input_schema
                mismatches: list[tuple[str, str, str]] = []
                extras: frozenset[str] = frozenset()
                if sender.node_type == NodeType.SINK:
                    missing = fallback_missing(
                        required,
                        (
                            get_effective_producer_schema_config(graph, row) if row is not None else None
                            for _, row, _ in payloads(predecessor_id)
                        ),
                    )
                elif origin is not None:
                    fields = walk_effective_guarantee_vote(graph, origin, effective_fields_cache).fields
                    missing = diverted_missing(required, get_effective_producer_schema_config(graph, origin), fields)
                    if schema is not None:
                        if schema.model_config["extra"] == "forbid":
                            extras = fields.difference(schema.model_fields)
                        for name, field in schema.model_fields.items():
                            if name not in fields:
                                continue
                            resolved = resolve_guaranteed_field_type(graph, origin, name, cache=type_cache)
                            if resolved is None or resolved.may_be_none:
                                continue
                            mismatch = resolved_guarantee_type_mismatch(resolved.field_type, field.annotation)
                            if mismatch:
                                mismatches.append((name, *mismatch))
                else:
                    continue
                if missing or extras or mismatches:
                    result = CompatibilityResult(
                        False, missing_fields=tuple(sorted(missing)), extra_fields=tuple(sorted(extras)), type_mismatches=tuple(mismatches)
                    )
                    reason = f"requires fields {sorted(missing)}" if missing else "cannot accept the incoming row"
                    raise EdgeContractError(
                        f"Sink '{info.plugin_name}' {reason} on the error route from '{predecessor_id}'. {result.error_message}",
                        from_node_id=predecessor_id,
                        to_node_id=str(node_id),
                        producer_schema_name="incoming row",
                        consumer_schema_name=schema.__name__ if schema else "(dynamic)",
                        compatibility_result=result,
                        component_type="sink",
                        from_component_type=sender.node_type.value,
                    )
                continue

            missing = _sink_required_missing_fields(graph, node_id, predecessor_id, effective_fields_cache)
            if not missing:
                continue

            raise GraphValidationError(
                _sink_required_violation_message(
                    info.plugin_name,
                    predecessor_id,
                    missing,
                    walk_effective_guarantee_vote(graph, predecessor_id, effective_fields_cache).fields,
                    upstream_name_resolution(graph, node_id, {}),
                ),
                component_id=str(node_id),
                component_type="sink",
            )


def _live_predecessors(graph: ExecutionGraph, node_id: str) -> list[str]:
    """Predecessors reachable by a routing edge rows actually traverse.

    DIVERT edges are structural markers: rows reach their destination through
    exception handling, not by traversing the edge, and the payload is an
    error envelope rather than the producer's declared output. A guarantee
    inherited across a DIVERT edge is therefore not a guarantee about what
    arrives — the same reason ``validate_edge_compatibility`` and
    ``get_effective_producer_schema_config`` already skip them.

    A MultiDiGraph can carry both a MOVE and a DIVERT edge between the same
    pair, so a predecessor counts as live when ANY of its edges is non-DIVERT;
    filtering edge-wise without regrouping would drop a live predecessor.

    REACHABILITY: ``build_execution_graph`` cannot produce a DIVERT edge INTO
    a transform, but DIVERT edges do land on sinks (source quarantine,
    transform/gate ``on_error``, sink failsink) and, since spec §7 rule 9
    (Task 11), on an enclosing bound region's closer
    (coalesce/row_union/collector). The filter is LIVE for two callers:
    ``validate_declared_field_spellings`` walks the votes of sink, aggregation
    and collector consumers through it, and ``upstream_name_resolution``
    walks every ancestor of every kind through it, so a source whose rows reach
    a node only as an error envelope (a closer's ``on_error`` arm, a quarantine
    sink) contributes no renames. Pinned by
    ``test_divert_only_predecessor_is_not_checked`` and, for the resolution,
    by the composer/runtime agreement test on live-source reach.

    Deliberately NOT shared with ``validate_sink_required_fields``, which uses
    bare ``.predecessors()`` and IS DIVERT-reachable (sink → failsink sink):
    there, DIVERT-blindness only widens the set of graphs it rejects for
    missing guarantees, whereas here a spurious guarantee would reject a
    runnable pipeline. Do not "harmonize" these by giving this check the
    looser walk (elspeth-cfcd333f83).
    """
    live: dict[str, None] = {}
    for from_id, _to_id, edge_data in graph._graph.in_edges(node_id, data=True):
        # `==` not `is`: RoutingMode is a StrEnum and add_edge() stores whatever
        # it is handed without coercing, so an edge carrying the plain string
        # "divert" must still be recognised. Identity comparison would treat it
        # as live and reject a runnable pipeline. Matches the comparisons in
        # validate_edge_compatibility and get_effective_producer_schema_config.
        if edge_data["mode"] == RoutingMode.DIVERT:
            continue
        live[str(from_id)] = None
    return list(live)


def validate_transform_output_field_collisions(graph: ExecutionGraph) -> None:
    """Reject transforms that declare an output field their input already carries.

    Output-side twin of ``validate_sink_required_fields``. A transform's
    ``declared_output_fields`` are fields it ADDS to the row;
    ``TransformExecutor._run_preflight`` raises ``PluginContractViolation``
    ("would overwrite existing input fields") on the first row whose keys
    intersect that set. That is a pipeline *configuration* error, so it
    belongs on the build-time surface both ``elspeth run`` and the web
    ``POST /validate`` reach, not after execution has started
    (elspeth-cfcd333f83).

    Scope is TRANSFORM nodes only, and the honest reason is narrower than
    "aggregations cannot hit this". ``AggregationExecutor.execute_flush``
    indeed runs no centralized collision check — but two aggregation-eligible
    plugins that write onto their input rows check it themselves:
    ``batch_replicate`` (``copy_index``; it ships wired under
    ``aggregations:`` in examples/deaggregation/settings.yaml) and
    ``batch_outlier_annotator`` (its annotation fields). Each refuses an
    explicit schema declaring one of its output fields at construction, and a
    buffered row that already carries one fails the WHOLE batch with a
    ``field_collision`` batch error (``BatchRowFieldCollisionError``), routed
    through the aggregation's ``on_error`` like any failed batch. So an
    aggregation-wired instance of those DOES have a runtime failure path, and
    this check does not pre-empt it.

    Widening is deliberately left out of elspeth-cfcd333f83 because it needs a
    soundness argument this one does not have, not because the failure is
    absent: aggregations are reductive, so a predecessor's guarantees describe
    the rows going IN to the batch, not the row coming OUT. For a
    ``batch_stats`` emitting count/sum/mean that relationship simply does not
    hold, and intersecting upstream guarantees with declared outputs there
    would reject pipelines the engine runs. Only pass-through-shaped
    aggregations (``output_mode: transform``) carry the input row forward, and
    separating those is its own piece of work.

    ``NodeInfo`` enforces the same boundary by guarding
    ``declared_output_fields`` to TRANSFORM nodes.

    Soundness: reject only where the collision is certain. A predecessor is
    checked only when its effective-guarantee vote actually participated —
    an abstaining (dynamic/observed) upstream may or may not carry the field,
    and speculating would refuse runnable pipelines. Those stay enforced
    per-row by the executor preflight, mirroring the abstention discipline
    ``validate_sink_required_fields`` documents.

    Per-predecessor rejection is the correct granularity: if ONE live
    predecessor definitely guarantees a colliding field, then every row
    arriving from that predecessor crashes the preflight, whatever the other
    inbound paths carry.

    Raises:
        GraphValidationError: if a transform declares an output field that a
            live predecessor definitely guarantees on the arriving row.
    """
    # Shared cache across all transforms' predecessor walks — same pattern as
    # validate_sink_required_fields and the schema_cache in
    # validate_edge_compatibility.
    effective_fields_cache: dict[str, EffectiveGuaranteeVote] = {}

    for node_id, data in graph._graph.nodes(data=True):
        info = data["info"]
        if info.node_type != NodeType.TRANSFORM:
            continue

        declared_output = info.declared_output_fields
        if not declared_output:
            continue

        # Capability key, in lockstep with TransformExecutor._run_preflight and
        # composer Rule D: a declared output is only an overwrite when the
        # transform's write path preserves the input row. A fresh-dict writer
        # (select_only field_mapper) consumes and replaces — rejecting it here
        # was the elspeth-6ea3619737 false positive.
        if not can_overwrite_input_fields(
            passes_through_input=info.passes_through_input,
            forwards_input_fields=info.forwards_input_fields,
        ):
            continue

        for predecessor_id in _live_predecessors(graph, node_id):
            vote = walk_effective_guarantee_vote(graph, predecessor_id, effective_fields_cache)
            # Abstention skip. Today every walk branch that reports
            # participated=False also reports an empty field set, so this is
            # implied by the intersection below rather than load-bearing —
            # unlike validate_sink_required_fields, where set DIFFERENCE makes
            # abstention indistinguishable from "guarantees nothing" without
            # the flag. Stated explicitly anyway: it is the soundness rule this
            # check rests on, so a future vote shape that reported
            # possibly-present (rather than guaranteed) fields cannot silently
            # turn a build-time rejection into a guess (elspeth-cfcd333f83).
            if not vote.participated:
                continue

            collisions = sorted(declared_output & vote.fields)
            if not collisions:
                continue

            raise GraphValidationError(
                f"Transform '{info.plugin_name}' (node '{node_id}') declares output "
                f"fields {collisions} that its upstream '{predecessor_id}' already "
                f"guarantees on every row reaching it. The transform would overwrite "
                f"existing row data, which the engine rejects at run time as a "
                f"pipeline configuration error. "
                f"Fix: give the transform a different output field name (for the llm "
                f"transform, change 'response_field'), or drop/rename the existing "
                f"field upstream of this node before it arrives.",
                component_id=str(node_id),
                component_type="transform",
            )


@dataclass(frozen=True, slots=True)
class DeclaredInputDisposition:
    """What the build settles about one node's declared input fields.

    Both halves come from ONE walk of the predecessors' presence votes
    (``EffectiveGuaranteeVote``), so they cannot drift apart:

    - ``certain_missing`` — the REFUSAL: per live predecessor whose vote
      PARTICIPATED and is CLOSED, the declared fields it provably omits
      (``participated ∧ closed ∧ f ∉ vote.fields``; set difference proves
      absence, which needs the upper bound). In predecessor order, empty when
      nothing is certain.
    - ``proven`` — the PROOF: the declared fields every arriving row provably
      carries, ``declared ∩ ⋂_{p ∈ live preds} (vote(p).fields if
      vote(p).participated else ∅)``. ``fields`` is a LOWER bound, so presence
      needs no closedness term (an ``observed`` source naming
      ``guaranteed_fields`` proves them although it is open). Backed at run
      time by the upstream vals that stand behind each listed field (ADR-016
      source guarantees, ADR-011 declared outputs, ADR-008/009 pass-through).

    The two are disjoint by construction: a refused field is outside that
    predecessor's ``fields``, so it is outside the intersection.

    One edge of the intersection is stated rather than left to set algebra,
    because it errs toward PROVING, the direction that turns a routed row fact
    into a run abort: a node with NO live predecessor proves nothing (the empty
    intersection is the universe, not ∅). DIVERT predecessors are excluded
    from both halves (``_live_predecessors``). On a closer such an edge exists
    only under spec §7 rule 9, where it is a structural audit marker — the
    failing token settles as a lost member before the closer
    (engine/token_traversal.py) — so the only rows a collector buffers arrived
    over its live edges. A sink does receive failed rows over DIVERT edges, and
    nothing is proven for them: ``SinkExecutor.write`` applies the proof only
    to rows that did not fail.
    """

    certain_missing: tuple[tuple[str, tuple[str, ...]], ...]
    proven: frozenset[str]


def declared_input_disposition(
    graph: ExecutionGraph,
    node_id: str,
    declared: frozenset[str],
    cache: dict[str, EffectiveGuaranteeVote],
) -> DeclaredInputDisposition:
    """Settle ``declared`` against every predecessor of ``node_id`` in one vote walk.

    The single authority for both the build refusal
    (``validate_transform_declared_input_fields``) and the published proof
    (``compute_declared_input_proof``); see ``DeclaredInputDisposition``.
    """
    live_predecessors = _live_predecessors(graph, node_id)
    certain_missing: list[tuple[str, tuple[str, ...]]] = []
    presence: list[frozenset[str]] = []
    for predecessor_id in live_predecessors:
        vote = walk_effective_guarantee_vote(graph, predecessor_id, cache)
        if vote.participated and vote.closed:
            missing = tuple(sorted(declared - vote.fields))
            if missing:
                certain_missing.append((predecessor_id, missing))
        presence.append(vote.fields if vote.participated else frozenset())
    if not live_predecessors:
        proven: frozenset[str] = frozenset()
    else:
        proven = declared.intersection(*presence)
    return DeclaredInputDisposition(certain_missing=tuple(certain_missing), proven=proven)


def compute_declared_input_proof(graph: ExecutionGraph) -> dict[NodeID, frozenset[str]]:
    """The build's declared-input PROOF for every node that enforces an input declaration.

    One entry per TRANSFORM (its ``declared_input_fields``, enforced by the
    executor preflight), per AGGREGATION/COLLECTOR (its
    ``batch_required_input_fields``, enforced by ``validate_batch_inputs``) and
    per SINK (its ``declared_required_fields``, enforced by
    ``SinkExecutor._check_rows``) — including nodes that declare nothing, whose
    entry is the empty set, so a node missing from the map is a wiring defect
    the runtime refuses rather than a node that proves nothing.

    The runtime classifies a declared-input miss by this map (ADR-013
    Amendment 2026-09-27): a miss of a PROVEN field is our bug (Tier 1); a
    miss of fields the build never proved, absent from the row, is a fact
    about that row and routes. The builder calls this on the FINAL graph —
    after the rule-9 DIVERT-into-closer edges, which change what a closer's
    vote and its successors' proofs may claim — and publishes the result as
    frozen build metadata beside the node step map.
    """
    cache: dict[str, EffectiveGuaranteeVote] = {}
    proof: dict[NodeID, frozenset[str]] = {}
    for node_id, data in graph._graph.nodes(data=True):
        info = data["info"]
        if info.node_type == NodeType.TRANSFORM:
            declared = info.declared_input_fields
        elif info.node_type in (NodeType.AGGREGATION, NodeType.COLLECTOR):
            declared = info.batch_required_input_fields
        elif info.node_type == NodeType.SINK:
            declared = info.declared_required_fields
        else:
            continue
        proof[NodeID(str(node_id))] = declared_input_disposition(graph, str(node_id), declared, cache).proven if declared else frozenset()
    return proof


def validate_transform_declared_input_fields(graph: ExecutionGraph) -> None:
    """Reject transforms whose declared input fields no upstream guarantees.

    Input-side twin of ``validate_transform_output_field_collisions``. A
    transform's ``declared_input_fields`` are fields it REQUIRES on every
    arriving row; the executor subtracts them from the row's effective fields
    before ``process()`` runs and refuses the row on a miss (routed, or the
    Tier-1 ``DeclaredRequiredInputFieldsViolation`` for a proven field — see
    below). A declaration the upstream certainly cannot satisfy therefore
    fails 100% of rows, first row onward — a pipeline
    *configuration* error, so it belongs on the build-time surface both
    ``elspeth run`` and the web ``POST /validate`` reach (elspeth-ada5a60249).

    Why a dedicated validator rather than folding the set into the Phase-1
    ``consumer_required`` computation in ``validate_single_edge``: PARTICIPATION.
    Phase 1 fails closed — it compares an explicit, author-written
    ``required_input_fields`` against the producer's guarantees and rejects
    when they are missing, including against an observed producer that
    guarantees nothing. That is right for a promise the author made by hand.
    It is wrong for the six declarations projected here, which are DERIVED
    from ordinary options (web_scrape's ``url_field``, blob_csv_expand's
    ``blob_ref_field`` — which defaults to ``blob_ref``, so the set is
    non-empty even when the author wrote nothing at all). Enforcing those
    against an abstaining upstream would reject every observed-source pipeline
    that names an input column, which the engine runs successfully today.

    Soundness: reject only where the miss is certain, which takes BOTH of the
    vote's flags. Set DIFFERENCE proves ABSENCE, so it needs a field set that
    is complete in both directions:

    - PARTICIPATED — the vote has guarantees at all. Load-bearing here rather
      than implied: the output-side twin's set INTERSECTION is empty for an
      abstainer anyway, while difference cannot tell "abstained" from
      "participated and guarantees nothing" without the flag.
    - CLOSED — no row leaving the predecessor can carry a field outside
      ``vote.fields``. Reading participation ALONE as completeness is what
      produced the elspeth-9c5ff8fa7d family of false rejections, because
      participation only ever meant a LOWER bound. An ``observed`` source
      naming ``guaranteed_fields: [id]`` participates and still admits any
      other column: subtracting its guarantee reported a miss for the very
      pass-through columns its rows carry, and the same pipeline without that
      strictly ADDITIVE declaration ran green. Declaring more must never
      reject more. ``closed`` derives from ``SchemaConfig.allows_extra_fields``
      — the extras-firewall authority the contract layer owns.

    An upstream that is abstaining OR open is settled per row by the executor,
    so nothing is unguarded — enforcement moves to the surface that can see
    the row, which is the only surface that can settle a dynamic schema. The
    executor classifies a row's miss against the PROOF this same walk yields
    (``declared_input_disposition``; ADR-013 Amendment 2026-09-27): a field
    the build proved present, or one the payload carries while the contract
    lost it, still meets ``DeclaredRequiredFieldsContract`` and aborts (Tier
    1); an unproven field the row does not carry is a fact about that row and
    is routed through ``on_error`` (``missing_field``).

    ``_live_predecessors`` filters DIVERT edges for the same never-reject-a-
    runnable-pipeline reason the output twin cites, reached by the opposite
    route: a DIVERT payload is an error envelope rather than the producer's
    declared row, so subtracting its fields would report a miss that the rows
    actually traversing the graph never see.

    The vote's FIELD SET is still not firewall-aware — only its ``closed``
    flag is — and the resulting divergence from the composer runs in ONE
    direction only (elspeth-9c5ff8fa7d).
    ``walk_effective_guarantee_vote`` unions a predecessor's guarantees through
    every ``passes_through_input`` node without consulting that node's own
    extras firewall, so a ``mode: fixed`` transform mid-pipeline contributes
    upstream fields its ``extra='forbid'`` input model would never admit. The
    walk therefore OVER-promises; against set DIFFERENCE that can only shrink
    ``missing``, so this validator may under-reject through a firewall and can
    never over-reject through one. The composer's declared-input block shares
    the same un-gated union — what rejects there is the neighbouring Rule A
    (``locked_input_extras``, web/composer/state.py), whose emit profile stops
    propagation at a non-extras-allowing contract and reports the extras
    against the firewall node itself.

    Scope that before gating the walk. The union exceeds the firewall node's
    own effective guarantees only by fields its fixed schema does not declare,
    and a row carrying one of those dies AT that node — so wherever rows still
    flow the walk's answer is already correct, and the over-promise names a
    field at a point no row reaches. Firewall-gating this walk is therefore
    defensive — doubly so now that
    ``_validate_locked_consumer_guaranteed_extras`` (the build-time Rule A
    mirror, elspeth-9615d6c75a) rejects the edge INTO the firewall node
    whenever a participating producer guarantees a field the locked input
    would kill: any edge where this walk over-promises sits downstream of an
    edge that mirror already refuses to build. The remaining divergence is
    elspeth-9c5ff8fa7d's walk gating only; DAG-accept with composer-reject
    stays the expected asymmetry there and the reverse a defect.

    Per-predecessor rejection is the correct granularity: if ONE live
    participating predecessor definitely omits a declared field, every row
    arriving from it fails the executor's pre-emission check, whatever the
    other inbound paths carry.

    ``NodeInfo`` enforces the same boundary by guarding
    ``declared_input_fields`` to TRANSFORM nodes.

    Raises:
        GraphValidationError: if a transform declares an input field that a
            live, participating predecessor does not guarantee.
    """
    # Shared cache across all transforms' predecessor walks — same pattern as
    # validate_sink_required_fields and validate_transform_output_field_collisions.
    effective_fields_cache: dict[str, EffectiveGuaranteeVote] = {}

    for node_id, data in graph._graph.nodes(data=True):
        info = data["info"]
        if info.node_type != NodeType.TRANSFORM:
            continue

        declared_input = info.declared_input_fields
        if not declared_input:
            continue

        disposition = declared_input_disposition(graph, str(node_id), declared_input, effective_fields_cache)
        if disposition.certain_missing:
            predecessor_id, certain = disposition.certain_missing[0]
            missing = list(certain)
            raise GraphValidationError(
                f"Transform '{info.plugin_name}' (node '{node_id}') requires input "
                f"fields {missing} that its upstream '{predecessor_id}' does not "
                f"guarantee on the rows reaching it. The transform declares these "
                f"from its own options, and the engine rejects every row missing "
                f"one before the transform runs, so this pipeline fails on the "
                f"first row. "
                f"Fix: point the option that names the column at a field the "
                f"upstream actually emits (for web_scrape that is 'url_field', "
                f"for blob_csv_expand 'blob_ref_field'), or add the field to the "
                f"upstream's schema or guaranteed_fields.",
                component_id=str(node_id),
                component_type="transform",
            )


_SPELLING_COMPONENT_TYPE: dict[NodeType, str] = {
    NodeType.TRANSFORM: "transform",
    NodeType.AGGREGATION: "aggregation",
    NodeType.COLLECTOR: "collector",
    NodeType.SINK: "sink",
}


def validate_declared_field_spellings(graph: ExecutionGraph) -> None:
    """Refuse a declaration spelled by the header of a field its upstream carries.

    The field-name spelling rule (operator ruling 2026-09-25): a DECLARATION
    names the field as rows carry it, and an original-header spelling is
    refused with the source's own remedy. Row lookups keep resolving either
    spelling; only names a node commits to before any row exists are checked —
    ``NodeInfo.declared_read_fields`` (schema fields, required fields, every
    option projected onto ``declared_input_fields`` and the string-scan fields
    of ``declared_string_input_fields``, at transforms,
    aggregations, collectors and sinks) and ``NodeInfo.declared_created_fields``
    (the names a transform writes).

    The predicate is ``contracts.field_spelling``'s, and the gating is its
    ``header_spelled_declarations`` — the same call the Web Composer's Stage-1
    mirror makes, so the two surfaces cannot disagree about when a build may
    refuse. A declared name is resolved the way the upstream resolves it: its
    normalized form, renamed by the ``field_mapping`` of any source reaching the
    predecessor and by every transform rename on the way to it
    (``_output_name_resolution``) — so under ``field_mapping: {name: b}`` both
    ``Name`` and ``name`` are spellings of ``b``, and behind a field_mapper
    ``{b: c}`` of ``c``. Each predecessor's vote is checked through that
    predecessor's OWN resolution: at a fan-in, an alias one arm's rename gives
    a field is no spelling of a field another arm carries. Soundness, per
    predecessor vote:

    - a READ is refused only against a PARTICIPATING and CLOSED vote. Absence of
      the header literal needs an upper bound on the arriving fields; an open
      upstream may carry it as a field of its own (elspeth-9c5ff8fa7d).
    - a CREATED name is refused against a participating vote, checked against
      the fields the transform carries FORWARD (the vote minus its
      ``removed_input_fields``) and only where its write path preserves the
      input row (``can_overwrite_input_fields``, the collision validator's
      capability key): a transform that builds a fresh row, or removes the
      field it renames, shadows nothing.

    An abstaining or open upstream is enforced per row by the runtime residual
    (``TransformExecutor`` preflight, the batch flush preflight, the sink's
    pre-write validation), which applies the same predicate to the arriving
    row.

    Runs FIRST in ``validate_edge_compatibility``, unlike the checks that run
    last to keep an older error stable: a header-spelled declaration is the
    root cause of the missing- or extra-field verdict those checks would
    otherwise report about the same name, and only this one names the remedy.

    ``_live_predecessors`` skips DIVERT edges, whose payload is an error
    envelope rather than the producer's row — the never-reject-a-runnable-
    pipeline direction.

    Raises:
        GraphValidationError: if a node declares a header spelling of a field a
            participating predecessor carries.
    """
    effective_fields_cache: dict[str, EffectiveGuaranteeVote] = {}
    name_resolution_cache: dict[str, FieldNameResolution] = {}

    for node_id, data in graph._graph.nodes(data=True):
        info = data["info"]
        declared = DeclaredSpellings.of(
            reads=info.declared_read_fields,
            creates=(
                info.declared_created_fields
                if can_overwrite_input_fields(
                    passes_through_input=info.passes_through_input,
                    forwards_input_fields=info.forwards_input_fields,
                )
                else frozenset()
            ),
        )
        # A node that declares nothing has nothing any upstream could make a
        # header spelling, so no vote is walked.
        if declared.is_empty:
            continue

        for predecessor_id in _live_predecessors(graph, node_id):
            vote = walk_effective_guarantee_vote(graph, predecessor_id, effective_fields_cache)
            spellings = header_spelled_declarations(
                spellings=declared,
                present=vote.fields,
                forwarded=vote.fields - info.removed_input_fields,
                participated=vote.participated,
                closed=vote.closed,
                # THIS predecessor's resolution, never the union over the
                # node's whole reach: at a fan-in an alias one arm's rename
                # gives a field says nothing of another arm's field.
                resolution=_output_name_resolution(graph, predecessor_id, name_resolution_cache),
            )
            if not spellings:
                continue

            component_type = _SPELLING_COMPONENT_TYPE[info.node_type]
            raise GraphValidationError(
                f"Field name header spelling: {component_type} '{info.plugin_name}' (node '{node_id}') "
                f"declares field names its upstream '{predecessor_id}' carries under their canonical "
                f"spelling: {describe_header_spellings(spellings)}. {HEADER_SPELLING_RULE}",
                component_id=str(node_id),
                component_type=component_type,
            )


def validate_spelled_row_lookups_reachable(graph: ExecutionGraph) -> None:
    """Refuse a row lookup by a spelling no row arriving at the node can resolve to the field it names.

    A template may read a declared field by a header spelling of it
    (``row['Name']`` under ``required_input_fields: [name]``, ADR-051 (b)):
    at render the lookup resolves only when the arriving row records the
    literal as the field's original name. Configuration admits the spelling
    (it has no upstream); the node publishes it
    (``NodeInfo.header_spelled_lookups``) and this check proves it against
    the upstream's name resolution, united over every live predecessor
    (``upstream_name_resolution``): refused only when NO path can deliver the
    field under that spelling — a field some transform created fresh on every
    path records only its own name (``FieldNameResolution.past_node``), so
    ``row['Score_Text']`` over an llm's created ``score_text`` fails every row.
    Release refused that read at config; the one predicate is
    ``field_spelling.unreachable_spelled_lookups``, which the Web Composer's
    Stage-1 mirror calls with the same resolution.

    Raises:
        GraphValidationError: if a transform looks a field up by a spelling no
            arriving row can carry it under.
    """
    name_resolution_cache: dict[str, FieldNameResolution] = {}
    for node_id, data in graph._graph.nodes(data=True):
        info = data["info"]
        if not info.header_spelled_lookups:
            continue
        unreachable = unreachable_spelled_lookups(
            info.header_spelled_lookups, upstream_name_resolution(graph, node_id, name_resolution_cache)
        )
        if unreachable:
            raise GraphValidationError(
                f"Unreachable header spelling: transform '{info.plugin_name}' (node '{node_id}') reads fields by a "
                f"spelling no row arriving at it carries: {describe_unreachable_spelled_lookups(unreachable)}.",
                component_id=str(node_id),
                component_type="transform",
            )


def validate_transform_string_typed_input_fields(graph: ExecutionGraph) -> None:
    """Reject text scanners aimed at a field the producer provably types non-string.

    Type-side sibling of ``validate_transform_declared_input_fields``. A
    transform's ``declared_string_input_fields`` are fields it requires to be
    present AND string-valued on every arriving row — the fail-closed contract
    of keyword_filter's named ``fields``, document intelligence's
    ``source_field`` and truncate's ``fields`` keys, which quarantines the
    row otherwise. A producer whose
    schema declares such a field ``int``/``float``/``bool`` therefore fails
    100% of rows, first row onward — a pipeline *configuration* error whose
    fatality is knowable statically, so it belongs on the build-time surface
    both ``elspeth run`` and the web ``POST /validate`` reach
    (elspeth-b19dfe41fb). The guardrails are not in this family: a number has
    no text to check, so they record that and pass the row on.

    Why Phase 2 of ``validate_single_edge`` cannot catch this: the consumer's
    generated ``input_schema`` comes from its ``schema:`` block, which may be
    observed-mode — and an
    observed consumer bypasses type validation entirely. The scan-field
    options never fold into that block, so the type claim must travel on its
    own declaration surface.

    Soundness: reject only where the mismatch is certain. The producer's
    declared field types are read from its effective ``SchemaConfig``
    (resolved through pass-through gates); an observed/unknown producer, an
    undeclared field, or a field typed ``str``/``any`` all abstain, leaving
    enforcement per-row. ``required``/``nullable`` markers do not soften the
    proof: a present value violates the string contract and an absent or None
    value trips the same family's fail-closed missing/non-string handling.

    ``_live_predecessors`` filters DIVERT edges for the same
    never-reject-a-runnable-pipeline reason its siblings cite: a DIVERT
    payload is an error envelope, not the producer's declared row.

    Per-predecessor rejection is the correct granularity: if ONE live
    predecessor provably types a scanned field non-string, every row arriving
    from it dies at this node, whatever the other inbound paths carry.

    ``NodeInfo`` enforces the same boundary by guarding
    ``declared_string_input_fields`` to transforms, aggregations and collectors.

    Names are compared as written. A header spelling of a scanned field
    (``Count`` for ``count``) never reaches this check against a closed
    upstream: the scan fields are read declarations, and
    ``validate_declared_field_spellings`` has already refused it.

    Raises:
        GraphValidationError: if a transform declares a string-typed input
            field that a live predecessor's schema provably types non-string.
    """
    for node_id, data in graph._graph.nodes(data=True):
        info = data["info"]
        declared = info.declared_string_input_fields
        if not declared:
            continue

        for predecessor_id in _live_predecessors(graph, node_id):
            producer_config = get_effective_producer_schema_config(graph, predecessor_id)
            if producer_config is None or producer_config.fields is None:
                continue

            mismatches = sorted(
                (field_def.name, field_def.field_type)
                for field_def in producer_config.fields
                if field_def.name in declared and field_def.field_type not in ("str", "any")
            )
            if not mismatches:
                continue

            described = ", ".join(f"'{name}' is declared {field_type}" for name, field_type in mismatches)
            raise GraphValidationError(
                f"{info.node_type.value.capitalize()} "
                f"'{info.plugin_name}' (node '{node_id}') scans input "
                f"fields that must be text, but its upstream '{predecessor_id}' "
                f"declares them non-string: {described}. The transform fails "
                f"closed on any non-string value in an explicitly configured "
                f"input field, so every row from this producer reaches a failed "
                f"transform or batch. "
                f"Fix: point the configured input field at a text column, or declare the "
                f"field as 'str' in the upstream schema if the values are "
                f"genuinely text.",
                component_id=str(node_id),
                component_type=info.node_type.value,
            )
