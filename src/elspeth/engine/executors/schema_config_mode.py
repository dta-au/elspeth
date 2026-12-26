"""Runtime verification of transform ``_output_schema_config`` mode semantics (ADR-014).

This contract registers for TWO dispatch sites:

    * ``post_emission_check`` — single-token path from ``TransformExecutor``.
    * ``batch_flush_check``   — batch-aware flush path from ``RowProcessor``.

The contract is intentionally scoped to transforms that expose
``_output_schema_config``. ``applies_to`` is O(1): it reads only that single
flag and does not inspect the config shape until the runtime check runs.

Whose fault (ADR-014 Amendment 2026-12-27)
------------------------------------------

``_output_schema_config`` holds the author's options and the plugin's own
declaration. A break of the first by a row that came that way is a fact about
the row and must not end the run; everything else is the plugin's code and
must. ``row_side_miss`` decides, for one whole emission:

- a promised field is missing that only the options promise
  (``author_promised_output_fields()``) and that did not arrive: the row;
- under ``mode: fixed``, a field too many whose name comes from the data, i.e.
  stamped ``declared`` on this emission but outside the plugin's static table
  (``dynamic_created_fields``), and that did not arrive: the row;
- any other missing or extra field, and every difference in mode, lock or
  field metadata: the code.

One finding on the code side makes the whole emission a fault of the code. It
is never split.

``verify_schema_promises_of_row`` and ``verify_schema_promises_of_batch``
raise the row side (``SchemaPromiseUnmetByRowViolation``, routed). At a step
the check runs AFTER the declaration contracts, so that any fault they find
wins, and ``post_emission_check`` stands back for an emission that is the
row's alone. At an aggregation it has to run BEFORE them, because a violation
there has already written each member's outcome; it therefore leaves alone what
``batch_flush_check`` or the pass-through contract will refuse, and
``batch_flush_check`` itself stands back for nothing.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, ClassVar

from elspeth.contracts.declaration_contracts import (
    BatchFlushInputs,
    BatchFlushOutputs,
    DeclarationContract,
    DispatchSite,
    ExampleBundle,
    PostEmissionInputs,
    PostEmissionOutputs,
    derive_effective_input_fields,
    implements_dispatch_site,
    register_declaration_contract,
)
from elspeth.contracts.errors import (
    FrameworkBugError,
    OrchestrationInvariantError,
    SchemaConfigFieldMetadataMismatch,
    SchemaConfigModePayload,
    SchemaConfigModeViolation,
    SchemaPromiseUnmetByRowViolation,
)
from elspeth.contracts.plugin_protocols import BatchTransformProtocol, TransformProtocol
from elspeth.contracts.plugin_roles import require_author_promised_output_fields, require_output_declaring_plugin
from elspeth.contracts.results import TransformResult
from elspeth.contracts.schema import FieldDefinition, SchemaConfig
from elspeth.contracts.schema_contract import (
    FieldContract,
    PipelineRow,
    SchemaContract,
)
from elspeth.contracts.schema_contract_factory import expected_runtime_output_contract, field_definition_python_type
from elspeth.engine.aggregation_result import readable_quarantined_indices

_CANONICAL_RUNTIME_MODES = frozenset({"FIXED", "FLEXIBLE", "OBSERVED"})


def _build_contract(
    fields: tuple[str, ...],
    *,
    mode: str = "OBSERVED",
    locked: bool = True,
) -> SchemaContract:
    return SchemaContract(
        mode=mode,  # type: ignore[arg-type]  # test/example helper uses closed-set literals
        fields=tuple(
            FieldContract(
                normalized_name=name,
                original_name=name,
                python_type=str,
                required=True,
                source="inferred",
                nullable=False,
            )
            for name in fields
        ),
        locked=locked,
    )


def _build_row(
    fields: tuple[str, ...],
    *,
    mode: str = "OBSERVED",
    locked: bool = True,
) -> PipelineRow:
    return PipelineRow(dict.fromkeys(fields, "v"), _build_contract(fields, mode=mode, locked=locked))


@dataclass(frozen=True, slots=True)
class _SchemaExpectation:
    mode: str
    locked: bool
    allowed_fields: frozenset[str]
    required_fields: frozenset[str]
    typed_fields: tuple[tuple[FieldDefinition, type], ...]


def _compile_expectation(config: SchemaConfig) -> _SchemaExpectation:
    mode, locked = expected_runtime_output_contract(config)
    fields = config.fields or ()
    declared_names = frozenset(field.name for field in fields)
    if len(declared_names) != len(fields):
        raise ValueError("Duplicate field names in declared output schema")
    return _SchemaExpectation(
        mode=mode,
        locked=locked,
        allowed_fields=declared_names | frozenset(config.guaranteed_fields or ()) | frozenset(config.audit_fields or ()),
        required_fields=config.get_effective_guaranteed_fields(),
        typed_fields=tuple((field, field_definition_python_type(field)) for field in fields if field.field_type != "any"),
    )


def _collect_field_metadata_mismatches(
    *,
    typed_fields: tuple[tuple[FieldDefinition, type], ...],
    runtime_row_fields: frozenset[str],
    emitted_row: PipelineRow,
) -> list[SchemaConfigFieldMetadataMismatch]:
    mismatches: list[SchemaConfigFieldMetadataMismatch] = []
    for declared_field, python_type in typed_fields:
        field_name = declared_field.name
        if field_name not in runtime_row_fields:
            continue

        observed_field = emitted_row.contract.find_field(field_name)
        if (
            observed_field is not None
            and observed_field.python_type is python_type
            and observed_field.required == declared_field.required
            and observed_field.nullable == declared_field.nullable
        ):
            continue

        mismatches.append(
            {
                "field": field_name,
                "expected_type": python_type.__name__,
                "observed_type": observed_field.python_type.__name__ if observed_field is not None else "<missing>",
                "expected_required": declared_field.required,
                "observed_required": observed_field.required if observed_field is not None else False,
                "expected_nullable": declared_field.nullable,
                "observed_nullable": observed_field.nullable if observed_field is not None else False,
                "observed_present": observed_field is not None,
            }
        )

    return mismatches


def _undeclared_extra_fields(expectation: _SchemaExpectation, emitted: PipelineRow) -> frozenset[str]:
    """Fields of the emitted row, in payload or contract, that a fixed schema does not name."""
    if expectation.mode != "FIXED":
        return frozenset()
    return (frozenset(emitted) | {fc.normalized_name for fc in emitted.contract.fields}) - expectation.allowed_fields


def _holds_the_named_fields(config: SchemaConfig, emitted_rows: Sequence[PipelineRow]) -> bool:
    """Whether no emitted row misses a promised field or, under ``mode: fixed``, has one too many."""
    if config.mode == "fixed":
        expectation = _compile_expectation(config)
        if any(_undeclared_extra_fields(expectation, emitted) for emitted in emitted_rows):
            return False
    promised = config.get_effective_guaranteed_fields()
    return not promised or all(promised.issubset(emitted) for emitted in emitted_rows)


@dataclass(frozen=True, slots=True)
class SchemaPromiseMiss:
    """What the data of one emission breaks: promised names from the options, and a count of names from the data."""

    absent_fields: tuple[str, ...]
    unnamed_field_count: int


def row_side_miss(
    *,
    plugin: TransformProtocol | BatchTransformProtocol,
    emitted_rows: Sequence[PipelineRow],
    arrived: Sequence[frozenset[str]],
) -> SchemaPromiseMiss | None:
    """The emission's miss when the data alone made it, else ``None`` (see the module docstring).

    ``arrived`` holds, for each emitted row, the payload keys of the input it
    was made from. The payload counts, not the contract: a field that the
    payload carries and the contract lost is our fault, never the row's.
    """
    config = plugin._output_schema_config
    if config is None:
        return None
    expectation = _compile_expectation(config)
    absent: set[str] = set()
    unnamed: set[str] = set()
    for emitted, came in zip(emitted_rows, arrived, strict=True):
        if emitted.contract.mode != expectation.mode or emitted.contract.locked != expectation.locked:
            return None
        if _collect_field_metadata_mismatches(
            typed_fields=expectation.typed_fields, runtime_row_fields=frozenset(emitted), emitted_row=emitted
        ):
            return None
        missing = expectation.required_fields - frozenset(emitted)
        extra = _undeclared_extra_fields(expectation, emitted)
        if (missing | extra) & came:
            return None
        stamped = {fc.normalized_name for fc in emitted.contract.fields if fc.source == "declared"}
        if extra - stamped:
            return None
        absent |= missing
        unnamed |= extra
    if not absent and not unnamed:
        return None
    if absent and not absent <= require_author_promised_output_fields(plugin):
        return None
    if unnamed and unnamed & require_output_declaring_plugin(plugin).output_field_declared_by().keys():
        return None
    return SchemaPromiseMiss(absent_fields=tuple(sorted(absent)), unnamed_field_count=len(unnamed))


def verify_schema_promises_of_row(
    *,
    transform: TransformProtocol,
    input_row: PipelineRow,
    emitted_rows: Sequence[PipelineRow],
) -> None:
    """Per-row seam, after the declaration contracts: refuse the row whose data breaks the author's options.

    An emission that breaks them for any other reason was refused by
    ``post_emission_check`` before. If one gets here, the two disagree, and
    the run ends rather than release it.
    """
    config = transform._output_schema_config
    if config is None or _holds_the_named_fields(config, emitted_rows):
        return
    miss = row_side_miss(plugin=transform, emitted_rows=emitted_rows, arrived=(frozenset(input_row),) * len(emitted_rows))
    if miss is None:
        raise OrchestrationInvariantError(f"Transform {transform.name!r} broke its output schema and no declaration contract refused it.")
    raise SchemaPromiseUnmetByRowViolation(
        component=f"Transform '{transform.name}'",
        absent_fields=miss.absent_fields,
        unnamed_field_count=miss.unnamed_field_count,
        several_inputs=False,
    )


def verify_schema_promises_of_batch(
    *,
    transform: BatchTransformProtocol,
    component: str,
    input_rows: Sequence[PipelineRow],
    result: TransformResult,
    emitted_rows: Sequence[PipelineRow],
    one_row_per_input: bool,
) -> None:
    """Batch seam, before the declaration contracts: refuse the batch whose data breaks the author's options.

    ``one_row_per_input`` (a passthrough aggregation) compares each emitted
    row with its own input. Otherwise nothing says which inputs made a row, so
    a field arrived when every input that was not quarantined carried it, the
    rule of ``BatchFlushInputs.effective_input_fields``. A field that only
    some inputs carried and that the step dropped is therefore not seen as the
    step's fault (ADR-009, note of 2026-09-26).

    Returns without a word where an aggregation's own checks end the run: a
    quarantine record that contradicts the emission, a passthrough result of
    another shape, a field lost by a pass-through step, a declared output
    field that was not written.
    """
    config = transform._output_schema_config
    if config is None or _holds_the_named_fields(config, emitted_rows):
        return
    quarantined = readable_quarantined_indices(result, buffered_token_count=len(input_rows))
    if quarantined is None:
        return
    emitting = [frozenset(row) for index, row in enumerate(input_rows) if index not in quarantined]
    if one_row_per_input:
        if quarantined or result.rows is None or len(emitted_rows) != len(input_rows):
            return
        arrived = emitting
    else:
        if not emitting:
            return
        arrived = [frozenset.intersection(*emitting)] * len(emitted_rows)
    for emitted, came in zip(emitted_rows, arrived, strict=True):
        owed = transform.declared_output_fields | came if transform.passes_through_input else transform.declared_output_fields
        if owed - derive_effective_input_fields(emitted):
            return
    miss = row_side_miss(plugin=transform, emitted_rows=emitted_rows, arrived=arrived)
    if miss is not None:
        raise SchemaPromiseUnmetByRowViolation(
            component=component,
            absent_fields=miss.absent_fields,
            unnamed_field_count=miss.unnamed_field_count,
            several_inputs=True,
        )


def verify_schema_config_mode(
    *,
    output_schema_config: SchemaConfig,
    emitted_rows: Sequence[PipelineRow],
    plugin_name: str,
    node_id: str,
    run_id: str,
    row_id: str,
    token_id: str,
) -> None:
    """Verify emitted contracts reflect the transform's declared schema mode."""
    if not emitted_rows:
        return

    expectation = _compile_expectation(output_schema_config)
    expected_mode, declared_locked = expectation.mode, expectation.locked
    # Audit payloads serialize the config-side lowercase casing (pinned by the
    # schema-config-mode serialization roundtrip tests); comparison below stays
    # in lowercase space on both sides, so the expectation source is the shared
    # ADR-014 helper while the violation payload format is unchanged.
    declared_mode = expected_mode.lower()

    for emitted_index, emitted in enumerate(emitted_rows):
        if emitted.contract is None:
            raise FrameworkBugError(f"Transform {plugin_name!r} emitted row with no contract. Framework invariant violated.")

        observed_raw_mode = emitted.contract.mode
        observed_mode = observed_raw_mode.lower()
        noncanonical_runtime_mode = observed_raw_mode not in _CANONICAL_RUNTIME_MODES
        observed_locked = emitted.contract.locked
        runtime_row_fields = frozenset(emitted)
        undeclared_extra_fields = sorted(_undeclared_extra_fields(expectation, emitted)) or None

        missing_required_fields: list[str] | None = None
        missing = expectation.required_fields - runtime_row_fields
        if missing:
            missing_required_fields = sorted(missing)

        field_metadata_mismatches = _collect_field_metadata_mismatches(
            typed_fields=expectation.typed_fields,
            runtime_row_fields=runtime_row_fields,
            emitted_row=emitted,
        )

        if (
            observed_mode == declared_mode
            and not noncanonical_runtime_mode
            and observed_locked == declared_locked
            and undeclared_extra_fields is None
            and missing_required_fields is None
            and not field_metadata_mismatches
        ):
            continue

        payload: SchemaConfigModePayload = {
            "emitted_index": emitted_index,
            "declared_mode": declared_mode,
            "observed_mode": observed_mode,
            "declared_locked": declared_locked,
            "observed_locked": observed_locked,
        }
        problem_details: list[str] = []
        if noncanonical_runtime_mode:
            problem_details.append(f"noncanonical runtime mode {observed_raw_mode!r}; expected canonical {expected_mode!r}")
        if observed_mode != declared_mode:
            problem_details.append(f"mode {observed_mode!r} != declared {declared_mode!r}")
        if observed_locked != declared_locked:
            problem_details.append(f"locked={observed_locked!r} != declared {declared_locked!r}")
        if undeclared_extra_fields is not None:
            payload["undeclared_extra_fields"] = undeclared_extra_fields
            problem_details.append(f"undeclared extra fields {undeclared_extra_fields!r}")
        if missing_required_fields is not None:
            payload["runtime_observed_fields"] = sorted(runtime_row_fields)
            payload["missing_required_fields"] = missing_required_fields
            problem_details.append(f"missing required fields {missing_required_fields!r}")
        if field_metadata_mismatches:
            payload["field_metadata_mismatches"] = field_metadata_mismatches
            mismatch_fields = [mismatch["field"] for mismatch in field_metadata_mismatches]
            problem_details.append(f"field metadata mismatches for {mismatch_fields!r}")

        raise SchemaConfigModeViolation(
            plugin=plugin_name,
            node_id=node_id,
            run_id=run_id,
            row_id=row_id,
            token_id=token_id,
            payload=payload,
            message=(
                f"Transform {plugin_name!r} (node {node_id!r}) emitted output schema "
                f"semantics inconsistent with its declaration for row {row_id!r}: "
                f"{'; '.join(problem_details)}."
            ),
        )


class SchemaConfigModeContract(DeclarationContract):
    """ADR-014 adopter for transform output schema mode declarations."""

    name: ClassVar[str] = "schema_config_mode"
    payload_schema: ClassVar[type] = SchemaConfigModePayload
    violation_class: ClassVar[type[SchemaConfigModeViolation]] = SchemaConfigModeViolation

    def applies_to(self, plugin: Any) -> bool:
        return plugin._output_schema_config is not None

    @implements_dispatch_site("post_emission_check")
    def post_emission_check(
        self,
        inputs: PostEmissionInputs,
        outputs: PostEmissionOutputs,
    ) -> None:
        output_schema_config = inputs.plugin._output_schema_config
        if output_schema_config is None:
            return
        transform_node_id = inputs.plugin.node_id
        if transform_node_id is None:
            raise OrchestrationInvariantError(f"Transform {inputs.plugin.name!r} has no node_id set at schema-config-mode check time.")
        try:
            verify_schema_config_mode(
                output_schema_config=output_schema_config,
                emitted_rows=outputs.emitted_rows,
                plugin_name=inputs.plugin.name,
                node_id=transform_node_id,
                run_id=inputs.run_id,
                row_id=inputs.row_id,
                token_id=inputs.token_id,
            )
        except SchemaConfigModeViolation:
            # The row's data alone broke the author's options: the executor's
            # verify_schema_promises_of_row, right after this dispatch, routes it.
            arrived = (frozenset(inputs.input_row),) * len(outputs.emitted_rows)
            if row_side_miss(plugin=inputs.plugin, emitted_rows=outputs.emitted_rows, arrived=arrived) is None:
                raise

    @implements_dispatch_site("batch_flush_check")
    def batch_flush_check(
        self,
        inputs: BatchFlushInputs,
        outputs: BatchFlushOutputs,
    ) -> None:
        output_schema_config = inputs.plugin._output_schema_config
        if output_schema_config is None:
            return
        transform_node_id = inputs.plugin.node_id
        if transform_node_id is None:
            raise OrchestrationInvariantError(
                f"Transform {inputs.plugin.name!r} has no node_id set at schema-config-mode batch-flush check time."
            )
        verify_schema_config_mode(
            output_schema_config=output_schema_config,
            emitted_rows=outputs.emitted_rows,
            plugin_name=inputs.plugin.name,
            node_id=transform_node_id,
            run_id=inputs.run_id,
            row_id=inputs.row_id,
            token_id=inputs.token_id,
        )

    @classmethod
    def negative_example(cls) -> ExampleBundle:
        class _MinimalTransform:
            name = "NegativeSchemaConfigModeExample"
            node_id = "schema-config-mode-neg-1"
            passes_through_input = False
            declared_input_fields: ClassVar[frozenset[str]] = frozenset()
            is_batch_aware = False
            _output_schema_config = SchemaConfig.from_dict(
                {
                    "mode": "fixed",
                    "fields": [{"name": "source", "type": "str", "required": True, "nullable": False}],
                }
            )

        inputs = PostEmissionInputs(
            plugin=_MinimalTransform(),
            node_id="schema-config-mode-neg-1",
            run_id="schema-config-mode-neg-run",
            row_id="schema-config-mode-neg-row",
            token_id="schema-config-mode-neg-token",
            input_row=_build_row(("source",), mode="FIXED"),
            static_contract=frozenset({"source"}),
            effective_input_fields=frozenset({"source"}),
        )
        outputs = PostEmissionOutputs(emitted_rows=(_build_row(("source",), mode="OBSERVED"),))
        return ExampleBundle(site=DispatchSite.POST_EMISSION, args=(inputs, outputs))

    @classmethod
    def negative_example_batch_flush(cls) -> ExampleBundle:
        class _MinimalBatchTransform:
            name = "NegativeSchemaConfigModeBatchExample"
            node_id = "schema-config-mode-batch-neg-1"
            passes_through_input = False
            declared_input_fields: ClassVar[frozenset[str]] = frozenset()
            is_batch_aware = True
            _output_schema_config = SchemaConfig.from_dict(
                {
                    "mode": "fixed",
                    "fields": [{"name": "source", "type": "str", "required": True, "nullable": False}],
                }
            )

        token_row = _build_row(("source",), mode="FIXED")
        inputs = BatchFlushInputs(
            plugin=_MinimalBatchTransform(),
            node_id="schema-config-mode-batch-neg-1",
            run_id="schema-config-mode-batch-neg-run",
            row_id="schema-config-mode-batch-neg-row",
            token_id="schema-config-mode-batch-neg-token",
            buffered_tokens=(token_row,),
            static_contract=frozenset({"source"}),
            effective_input_fields=frozenset({"source"}),
        )
        outputs = BatchFlushOutputs(emitted_rows=(_build_row(("source", "extra"), mode="FIXED"),))
        return ExampleBundle(site=DispatchSite.BATCH_FLUSH, args=(inputs, outputs))

    @classmethod
    def positive_example_does_not_apply(cls) -> ExampleBundle:
        class _NonApplyingTransform:
            name = "NonApplyingSchemaConfigModeExample"
            node_id = "schema-config-mode-non-fire-1"
            passes_through_input = False
            declared_input_fields: ClassVar[frozenset[str]] = frozenset()
            is_batch_aware = False
            _output_schema_config = None

        inputs = PostEmissionInputs(
            plugin=_NonApplyingTransform(),
            node_id="schema-config-mode-non-fire-1",
            run_id="schema-config-mode-non-fire-run",
            row_id="schema-config-mode-non-fire-row",
            token_id="schema-config-mode-non-fire-token",
            input_row=_build_row(("source",)),
            static_contract=frozenset(),
            effective_input_fields=frozenset({"source"}),
        )
        outputs = PostEmissionOutputs(emitted_rows=(_build_row(("source",), mode="FIXED"),))
        return ExampleBundle(site=DispatchSite.POST_EMISSION, args=(inputs, outputs))

    @classmethod
    def positive_example_does_not_apply_batch_flush(cls) -> ExampleBundle:
        class _NonApplyingBatchTransform:
            name = "NonApplyingSchemaConfigModeBatchExample"
            node_id = "schema-config-mode-batch-non-fire-1"
            passes_through_input = False
            declared_input_fields: ClassVar[frozenset[str]] = frozenset()
            is_batch_aware = True
            _output_schema_config = None

        token_row = _build_row(("source",))
        inputs = BatchFlushInputs(
            plugin=_NonApplyingBatchTransform(),
            node_id="schema-config-mode-batch-non-fire-1",
            run_id="schema-config-mode-batch-non-fire-run",
            row_id="schema-config-mode-batch-non-fire-row",
            token_id="schema-config-mode-batch-non-fire-token",
            buffered_tokens=(token_row,),
            static_contract=frozenset(),
            effective_input_fields=frozenset({"source"}),
        )
        outputs = BatchFlushOutputs(emitted_rows=(_build_row(("source",), mode="FIXED"),))
        return ExampleBundle(site=DispatchSite.BATCH_FLUSH, args=(inputs, outputs))


register_declaration_contract(SchemaConfigModeContract())
