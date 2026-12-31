"""Contract preflight/postflight shared by every executor that runs a batch transform.

``AggregationExecutor`` and ``CollectorExecutor`` run the SAME plugin contract —
a batch transform whose input/output schemas are declared under an ``options``
key. ``contracts/schema.py``'s ``NESTED_CONTRACT_OPTIONS_NODE_TYPES``
(``{AGGREGATION, COLLECTOR}``) is the repo's existing statement of exactly that
set, and it is what the closing tests derive from.

The message names the row index, field and error type, never the row VALUE
(``contracts.safe_validation_errors``): it becomes the routed reason. An absent
field is named from the transform's CONFIG, never from the row's own keys; the
buffered row's INDEX locates the member (as the spelling residual's does), which
is a position in the batch, not row content.

Before presence, the input check applies the field-name spelling rule's runtime
residual (operator ruling 2026-09-25): a declared read spelled by the header of
a field the buffered row carries fails the batch with
``HeaderSpelledDeclarationViolation`` (a ``PluginContractViolation``, routed the
same way), naming only the config literal and its canonical form. The build
refuses the same declaration wherever a participating, closed upstream proves
it; this settles an abstaining or open one.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from pydantic import ValidationError

from elspeth.contracts import BatchTransformProtocol, PipelineRow, TokenInfo, TransformResult
from elspeth.contracts.declaration_contracts import BatchFlushInputs, BatchFlushOutputs, derive_effective_input_fields
from elspeth.contracts.errors import (
    BatchDeclaredInputFieldsViolation,
    BatchQuarantineContradictionError,
    BatchQuarantineContradictionKind,
    DeclaredInputFieldAbsentViolation,
    HeaderSpelledDeclarationViolation,
    OrchestrationInvariantError,
    PluginContractViolation,
)
from elspeth.contracts.field_spelling import DeclaredSpellings
from elspeth.contracts.safe_validation_errors import safe_validation_error_text
from elspeth.contracts.types import NodeID
from elspeth.engine.aggregation_result import validated_quarantined_indices
from elspeth.engine.executors.declaration_dispatch import run_batch_flush_checks
from elspeth.engine.executors.declared_input_miss import classify_declared_input_miss, declared_input_proof_entry
from elspeth.engine.executors.declared_output_types import verify_created_output_types
from elspeth.engine.executors.non_canonical_output import output_validation_violation
from elspeth.engine.executors.schema_config_mode import verify_schema_promises_of_batch


def batch_declared_input_proof(
    proof: Mapping[NodeID, frozenset[str]],
    *,
    node_id: NodeID,
    transform: BatchTransformProtocol,
    node_kind: str,
) -> frozenset[str]:
    """The batch node's entry in the build's declared-input proof, for ``validate_batch_inputs``.

    A node whose plugin requires no field has nothing to classify. One that
    does must have an entry (``declared_input_proof_entry`` refuses a missing
    one rather than reading it as "proves nothing").
    """
    required = transform.schema_required_input_fields()
    if not required:
        return frozenset()
    return declared_input_proof_entry(proof, node_id=node_id, declared=required, component=f"{node_kind} transform '{transform.name}'")


def validate_batch_inputs(
    transform: BatchTransformProtocol,
    rows: Sequence[PipelineRow],
    *,
    node_kind: str,
    proven: frozenset[str],
) -> None:
    """Validate reconstructed batch input rows before plugin execution.

    Args:
        transform: The batch transform whose declared input contract governs.
        rows: The buffered rows about to be handed to ``process``.
        node_kind: Operator-facing name for the node kind ("Aggregation",
            "Collector") — message text only, never control flow.
        proven: The node's entry in the build's declared-input proof — the
            required fields every arriving row provably carries.

    Presence is checked before the model, for the reason the per-row preflight
    runs its declaration check first: an absent field is reported as absent,
    not diluted into a schema failure.

    Raises:
        DeclaredInputFieldAbsentViolation: A buffered row lacks required fields
            the build never proved present (routed, like any
            ``PluginContractViolation`` here).
        BatchDeclaredInputFieldsViolation: A buffered row lacks a PROVEN field,
            or its payload carries a required field its contract lost (Tier 1).
        PluginContractViolation: A buffered row fails the declared input schema.
    """
    required = transform.schema_required_input_fields()
    declared_spellings = DeclaredSpellings.of(reads=transform.declared_read_fields, creates=())
    for idx, row in enumerate(rows):
        # The field-name spelling rule's runtime residual, checked before the
        # presence check below: ``in`` on a PipelineRow resolves a header
        # spelling to the field it names, so a header-spelled ``group_by`` or
        # ``value_field`` passes presence while the plugin keys its output by
        # the literal. Created names are not checked at a batch seam: its
        # output does not carry the buffered rows forward (the build's
        # TRANSFORM-only scope, elspeth-cfcd333f83).
        if not declared_spellings.is_empty:
            spellings = declared_spellings.in_row(row_keys=frozenset(row), forwarded_keys=(), contract=row.contract)
            if spellings:
                raise HeaderSpelledDeclarationViolation(
                    component=f"{node_kind} transform '{transform.name}' (buffered row {idx})",
                    spellings=spellings,
                )
        # The row's effective fields (contract names ∩ payload keys) — the set
        # the per-row seam checks. After the spelling check above, every
        # required name is canonical, so a field present here is present under
        # the name the plugin reads and cannot raise KeyError inside it.
        missing = required - derive_effective_input_fields(row)
        if missing:
            miss_kind = classify_declared_input_miss(missing=missing, proven=proven, payload_keys=frozenset(row))
            if miss_kind == "absent":
                raise DeclaredInputFieldAbsentViolation(
                    component=f"{node_kind} transform '{transform.name}' (buffered row {idx})",
                    fields=tuple(sorted(missing)),
                )
            raise BatchDeclaredInputFieldsViolation(
                f"{node_kind} transform '{transform.name}': buffered row {idx} lacks required input field(s) {sorted(missing)} "
                + (
                    "that the build proved present on every arriving row. "
                    if miss_kind == "proven"
                    else "that its payload carries but its contract does not. "
                )
                + "This is an engine defect (contract propagation, merge or restore), not a fact about the row.",
                failure_kind="proven_field_absent" if miss_kind == "proven" else "contract_payload_divergence",
                plugin=transform.name,
                node_kind=node_kind,
                missing=frozenset(missing),
            )
        try:
            transform.input_schema.model_validate(row.to_dict(), strict=True)
        except ValidationError as exc:
            raise PluginContractViolation(
                f"{node_kind} transform '{transform.name}' input validation failed for buffered row {idx}: "
                f"{safe_validation_error_text(exc, transform.input_schema)}."
            ) from exc


def validate_transform_batch_declarations(
    transform: BatchTransformProtocol,
    result: TransformResult,
    *,
    node_id: NodeID,
    run_id: str,
    buffered_tokens: Sequence[TokenInfo],
    identity_token: TokenInfo,
) -> frozenset[int]:
    """Check a transform-mode batch's declared fields before completion or release."""
    emitted_rows = (result.row,) if result.row is not None else tuple(result.rows or ())

    def contradiction(message: str, failure_kind: BatchQuarantineContradictionKind) -> BatchQuarantineContradictionError:
        return BatchQuarantineContradictionError(
            message,
            failure_kind=failure_kind,
            plugin=transform.name,
            node_id=str(node_id),
            run_id=run_id,
            buffered_token_count=len(buffered_tokens),
            emitted_row_count=len(emitted_rows),
        )

    try:
        quarantined_indices = frozenset(
            validated_quarantined_indices(
                result,
                buffered_token_count=len(buffered_tokens),
                aggregation_name=transform.name,
            )
        )
    except OrchestrationInvariantError as invariant:
        raise contradiction(str(invariant), "quarantine_metadata_invalid") from invariant
    per_input_field_sets = [derive_effective_input_fields(token.row_data) for token in buffered_tokens]
    if emitted_rows:
        emitting_field_sets = [fields for index, fields in enumerate(per_input_field_sets) if index not in quarantined_indices]
        if not emitting_field_sets:
            raise contradiction(
                f"Batch transform {transform.name!r} emitted {len(emitted_rows)} output row(s) but all {len(buffered_tokens)} buffered token(s) were quarantined",
                "every_input_quarantined_with_emission",
            )
        input_fields = frozenset.intersection(*emitting_field_sets)
    else:
        input_fields = frozenset.intersection(*per_input_field_sets)
    inputs = BatchFlushInputs(
        plugin=transform,
        node_id=str(node_id),
        run_id=run_id,
        row_id=identity_token.row_id,
        token_id=identity_token.token_id,
        buffered_tokens=tuple(buffered_tokens),
        static_contract=transform.effective_static_contract(),
        effective_input_fields=input_fields,
    )
    outputs = BatchFlushOutputs(emitted_rows=emitted_rows, used_success_empty=result.rows == ())
    run_batch_flush_checks(inputs, outputs)
    return quarantined_indices


def validate_success_outputs(
    transform: BatchTransformProtocol,
    result: TransformResult,
    *,
    node_kind: str,
    input_rows: Sequence[PipelineRow],
    one_row_per_input: bool,
) -> None:
    """Validate successful batch output rows before audit completion.

    Three checks, all Tier 2: the promises of the author's schema options
    that the batch's data broke (ADR-014, ``verify_schema_promises_of_batch``;
    at an aggregation a fault of the plugin's code is left to the declaration contracts), the
    declared output schema (pydantic strict, which types nothing for an
    observed output model), then the ADR-050 VALUE check — every created field (``declared_output_fields`` and
    ``created_output_fields()``) whose stamped type is concrete, against the
    emitted value, through the same ``declared_output_types`` module the
    per-row seam uses. Input fields a passthrough batch output carries are
    not checked here: the buffer preflight validated their INPUT values, and
    a batch output row has no single input row to detect a rewrite against,
    so a passthrough batch plugin that rewrote a carried input field would
    not be caught at the flush (no shipped batch plugin does; both
    passthrough shapes only add fields). A batch transform's emitted
    contract carries the declaration stamp
    (``BaseTransform._batch_output_contract`` and the passthrough shapes'
    ``_apply_declared_output_field_contracts`` call), so a plugin computing
    the wrong type for its own statistic is caught here, value-free, with
    ``authorship: computed`` and the declarer of the broken type
    (``declared_by: plugin`` for a type the plugin fixes, ``operator`` for
    the pipeline's ``schema.fields``), and fails the whole batch like any
    other violation of this postflight.

    Args:
        transform: The batch transform whose declared output contract governs.
        result: The successful result whose emitted rows are checked.
        node_kind: Operator-facing name for the node kind — message text only.
        input_rows: The buffered rows the plugin processed, in its order.
        one_row_per_input: The aggregation's passthrough mode: emitted row N
            belongs to buffered row N.

    Raises:
        SchemaPromiseUnmetByRowViolation: The buffered rows did not bring a
            field that the author's options promise.
        PluginContractViolation: If any emitted row fails the declared output
            schema, or (``DeclaredOutputTypeViolation``) a created field's
            value breaks the type the transform declared for it.
    """
    if result.row is not None:
        emitted_rows: tuple[PipelineRow, ...] = (result.row,)
    elif result.rows is not None:
        emitted_rows = tuple(result.rows)
    else:
        emitted_rows = ()

    verify_schema_promises_of_batch(
        transform=transform,
        component=f"{node_kind} transform '{transform.name}'",
        input_rows=input_rows,
        result=result,
        emitted_rows=emitted_rows,
        one_row_per_input=one_row_per_input,
    )

    for idx, row in enumerate(emitted_rows):
        try:
            transform.output_schema.model_validate(row.to_dict(), strict=True)
        except ValidationError as exc:
            raise output_validation_violation(
                producer=f"{node_kind} transform '{transform.name}'",
                emitted_row_index=idx,
                output_schema=transform.output_schema,
                exc=exc,
            ) from exc

    verify_created_output_types(transform=transform, emitted_rows=emitted_rows)
