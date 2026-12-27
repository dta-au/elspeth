# tests/unit/engine/test_batch_contract_validation_parity.py
"""Every node kind that runs a batch-transform contract must check it (elspeth-c2fa61cf57).

`CollectorExecutor` called `transform.process` with no contract preflight while
`AggregationExecutor` validated both halves, so a row violating a collector's
own `mode: fixed` contract reached the plugin and the run banked a clean
COMPLETED over it.

The obligation is DERIVED, not restated. `NESTED_CONTRACT_OPTIONS_NODE_TYPES`
(`contracts/schema.py`) is already the repo's answer to "which node kinds run a
batch-transform plugin under an `options` schema". A third such kind added
there inherits this requirement automatically and fails
`test_the_registry_is_total_over_the_derived_node_kinds` until someone wires it
— which is the whole point of deriving from the set rather than listing the two
executors we happen to have today.

The ticket also recorded that `grep -rn "_validate_batch_inputs|_validate_success_outputs" tests/`
returned nothing: NEITHER half was pinned for aggregation either. These cases
cover both node kinds, so the aggregation half is no longer unpinned.
"""

from __future__ import annotations

import inspect
from types import ModuleType
from typing import ClassVar

import pytest
from pydantic import ConfigDict

from elspeth.contracts import PluginSchema, TransformResult
from elspeth.contracts.enums import NodeType
from elspeth.contracts.errors import DeclaredInputFieldAbsentViolation, PluginContractViolation
from elspeth.contracts.schema import NESTED_CONTRACT_OPTIONS_NODE_TYPES
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.engine.executors import aggregation as aggregation_module
from elspeth.engine.executors import collector as collector_module
from elspeth.engine.executors.batch_contract_validation import validate_batch_inputs, validate_success_outputs
from elspeth.testing import make_pipeline_row

# The executor module that owns each derived node kind. This mapping is the ONE
# thing a new node kind must extend; the test below asserts it stays total over
# the derived set, so forgetting is a red test rather than a silent gap.
_VALIDATING_EXECUTOR_MODULES: dict[NodeType, ModuleType] = {
    NodeType.AGGREGATION: aggregation_module,
    NodeType.COLLECTOR: collector_module,
}


class _StrictItemSchema(PluginSchema):
    """A locked contract admitting exactly `item`."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    item: int


class _ObservedSchema(PluginSchema):
    """An observed contract: no declared fields, any extra admitted."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="allow")


class _FakeBatchTransform:
    """Minimal `BatchTransformProtocol` surface the validators actually read."""

    @property
    def declared_read_fields(self) -> frozenset[str]:
        # BatchTransformProtocol spelling surface: this fake declares its required input columns only.
        return self.schema_required_input_fields()

    def __init__(self, *, input_schema: type[PluginSchema] = _StrictItemSchema, required: frozenset[str] = frozenset()) -> None:
        self.name = "fake_batch"
        self.input_schema: type[PluginSchema] = input_schema
        self.output_schema: type[PluginSchema] = _StrictItemSchema
        self._required = required
        # Declares no output contract, so the ADR-050 value check
        # (`verify_created_output_types`) has nothing to enforce here; the
        # declared-type route at this seam is pinned below with a real
        # batch-aware BaseTransform.
        self._output_schema_config = None

    def schema_required_input_fields(self) -> frozenset[str]:
        return self._required


# A row value that must never reach an audit message.
_SENTINEL = "SENTINEL-value-7f3a91"


def _row(payload: dict[str, object]) -> PipelineRow:
    return make_pipeline_row(payload)


def test_the_registry_is_total_over_the_derived_node_kinds() -> None:
    """A new nested-contract node kind must be wired, not silently skipped.

    Derived from `NESTED_CONTRACT_OPTIONS_NODE_TYPES` rather than from
    `NodeType` (too wide — most kinds run no batch transform) or `CloserKind`
    (wrong axis — aggregation is not a closer). If a third kind joins that set,
    this fails until its executor is registered below.
    """
    assert set(_VALIDATING_EXECUTOR_MODULES) == set(NESTED_CONTRACT_OPTIONS_NODE_TYPES)


@pytest.mark.parametrize("node_type", sorted(NESTED_CONTRACT_OPTIONS_NODE_TYPES))
def test_each_derived_node_kind_runs_both_contract_halves(node_type: NodeType) -> None:
    """Both halves, both kinds — the collector was missing both."""
    module = _VALIDATING_EXECUTOR_MODULES[node_type]
    source = inspect.getsource(module)

    assert "validate_batch_inputs(" in source, f"{node_type} executor does not run the input preflight"
    assert "validate_success_outputs(" in source, f"{node_type} executor does not run the output postflight"


@pytest.mark.parametrize("node_type", sorted(NESTED_CONTRACT_OPTIONS_NODE_TYPES))
def test_both_kinds_share_one_implementation_rather_than_a_copy(node_type: NodeType) -> None:
    """The check must be IMPORTED, never re-implemented per executor.

    A second copy of a rule is the same defect as a restatement: the two drift
    and nothing makes them drift together. That is how the collector ended up
    without a preflight at all while its sibling had one.
    """
    module = _VALIDATING_EXECUTOR_MODULES[node_type]
    source = inspect.getsource(module)

    assert "from elspeth.engine.executors.batch_contract_validation import" in source
    assert "model_validate" not in source, f"{node_type} executor re-implements contract validation instead of importing it"


@pytest.mark.parametrize("node_kind", ["Aggregation", "Collector"])
class TestSharedValidators:
    """Direct coverage of both halves for both operator-facing labels."""

    def test_conforming_input_rows_pass(self, node_kind: str) -> None:
        validate_batch_inputs(_FakeBatchTransform(), [_row({"item": 1}), _row({"item": 2})], node_kind=node_kind, proven=frozenset())

    def test_an_extra_field_on_a_buffered_row_is_rejected(self, node_kind: str) -> None:
        with pytest.raises(PluginContractViolation) as excinfo:
            validate_batch_inputs(
                _FakeBatchTransform(), [_row({"item": 1}), _row({"item": 2, "id": 9})], node_kind=node_kind, proven=frozenset()
            )

        message = str(excinfo.value)
        assert message.startswith(f"{node_kind} transform 'fake_batch' input validation failed for buffered row 1")
        # The INDEX is named so an operator can find the offending row.
        assert "buffered row 1" in message

    def test_conforming_emitted_rows_pass(self, node_kind: str) -> None:
        result = TransformResult.success_multi((_row({"item": 3}),), success_reason={"action": "collected"})
        validate_success_outputs(_FakeBatchTransform(), result, node_kind=node_kind, input_rows=(_row({}),), one_row_per_input=False)

    def test_an_emitted_row_violating_the_output_contract_is_rejected(self, node_kind: str) -> None:
        result = TransformResult.success_multi((_row({"assembled": True}),), success_reason={"action": "collected"})

        with pytest.raises(PluginContractViolation) as excinfo:
            validate_success_outputs(_FakeBatchTransform(), result, node_kind=node_kind, input_rows=(_row({}),), one_row_per_input=False)

        assert str(excinfo.value).startswith(f"{node_kind} transform 'fake_batch' output validation failed for emitted row 0")

    def test_a_result_carrying_no_rows_is_not_an_output_violation(self, node_kind: str) -> None:
        """`success_empty` emits nothing; there is no row to check.

        Distinct from a zero-row FAIL state — this validator's only question is
        whether emitted rows match the declared contract, and an empty emission
        has none. The zero-row question belongs to `can_drop_rows`.
        """
        validate_success_outputs(
            _FakeBatchTransform(),
            TransformResult.success_empty(success_reason={"action": "noop"}),
            node_kind=node_kind,
            input_rows=(_row({}),),
            one_row_per_input=False,
        )

    def test_a_rejected_buffered_row_value_never_reaches_the_message(self, node_kind: str) -> None:
        """The message names the row index, field and error type — never the VALUE.

        Pydantic's ``str(ValidationError)`` echoes ``input_value=...``. This
        message is the violation's audit text (the failed node_state, and the
        routed reason once the flush routes it), so the row value must not be
        in it.
        """
        with pytest.raises(PluginContractViolation) as excinfo:
            validate_batch_inputs(
                _FakeBatchTransform(), [_row({"item": 1}), _row({"item": _SENTINEL})], node_kind=node_kind, proven=frozenset()
            )

        message = str(excinfo.value)
        assert message.startswith(f"{node_kind} transform 'fake_batch' input validation failed for buffered row 1: ")
        assert "item: " in message
        assert "[int_type]" in message
        assert _SENTINEL not in message

    def test_a_rejected_emitted_row_value_never_reaches_the_message(self, node_kind: str) -> None:
        result = TransformResult.success_multi((_row({"item": _SENTINEL}),), success_reason={"action": "collected"})

        with pytest.raises(PluginContractViolation) as excinfo:
            validate_success_outputs(_FakeBatchTransform(), result, node_kind=node_kind, input_rows=(_row({}),), one_row_per_input=False)

        message = str(excinfo.value)
        # Rendered against the OUTPUT schema, so the declared field keeps its name.
        assert message == (
            f"{node_kind} transform 'fake_batch' output validation failed for emitted row 0: "
            "1 validation error: item: [int_type]. This indicates a transform schema bug."
        )
        assert _SENTINEL not in message

    def test_an_emitted_number_canonical_json_refuses_is_named_by_rule_not_blamed_on_the_schema(self, node_kind: str) -> None:
        """review-codexfix-handoffs-r1 M1: a computed unsafe integer is data, not a schema bug.

        The output schema is a real ``schema_factory`` observed schema, whose
        canonical-number rule refuses the emitted value. The text names the
        rule (``non_canonical_number``) and carries the canonical-JSON
        guidance, never the value.
        """
        from elspeth.contracts.schema import SchemaConfig
        from elspeth.plugins.infrastructure.schema_factory import create_schema_from_config

        unsafe = 2**60 + 12345
        transform = _FakeBatchTransform()
        transform.output_schema = create_schema_from_config(SchemaConfig.from_dict({"mode": "observed"}), "Out", allow_coercion=False)
        result = TransformResult.success_multi((_row({"item": 1, "total": unsafe}),), success_reason={"action": "collected"})

        with pytest.raises(PluginContractViolation) as excinfo:
            validate_success_outputs(transform, result, node_kind=node_kind, input_rows=(_row({}),), one_row_per_input=False)

        message = str(excinfo.value)
        assert message == (
            f"{node_kind} transform 'fake_batch' output validation failed for emitted row 0: "
            "1 validation error: <root>: [non_canonical_number]. It emitted a number canonical JSON cannot represent. "
            "Ensure output contains only JSON-serializable types within the JSON safe integer range. "
            "Use None instead of NaN for missing values."
        )
        assert str(unsafe) not in message

    def test_a_buffered_row_omitting_a_declared_field_is_rejected_without_its_content(self, node_kind: str) -> None:
        """An observed model cannot see ``required_fields``; the presence check does (R1).

        The offending row carries a sentinel in ANOTHER column. Neither that
        value nor that column's name may reach the message: under an observed
        source a row's keys are row content too, so only the CONFIGURED field
        is named.
        """
        transform = _FakeBatchTransform(input_schema=_ObservedSchema, required=frozenset({"score", "variant"}))

        with pytest.raises(DeclaredInputFieldAbsentViolation) as excinfo:
            validate_batch_inputs(
                transform,
                [_row({"score": 1, "variant": "a"}), _row({"variant": "b", "sentinel_column": _SENTINEL})],
                node_kind=node_kind,
                proven=frozenset(),
            )

        # The routed absent-field reason names config fields and the member's position only (ADR-013 Amendment 2026-09-27).
        assert excinfo.value.to_transform_error_reason()["reason"] == "missing_field"
        assert excinfo.value.to_transform_error_reason()["fields"] == ["score"]
        assert str(excinfo.value).startswith(f"{node_kind} transform 'fake_batch' (buffered row 1) requires input field(s) ['score']")
        assert _SENTINEL not in str(excinfo.value)
        assert "sentinel_column" not in str(excinfo.value)
        assert "sentinel_column" not in str(excinfo.value)

    def test_presence_is_reported_before_the_model(self, node_kind: str) -> None:
        """A row both missing a declared field and failing the model reports the absence.

        Same ordering as the per-row preflight, whose declaration check runs
        before ``model_validate`` so a missing field is not diluted into a
        schema failure.
        """
        transform = _FakeBatchTransform(required=frozenset({"item"}))

        with pytest.raises(PluginContractViolation) as excinfo:
            validate_batch_inputs(transform, [_row({"other": 1})], node_kind=node_kind, proven=frozenset())

        assert "requires input field(s) ['item'] that the arriving row does not carry" in str(excinfo.value)
        assert "validation error" not in str(excinfo.value)

    def test_a_declared_field_present_as_none_is_not_absent(self, node_kind: str) -> None:
        """Presence, not value: a present ``None`` is the plugin's to count as missing."""
        transform = _FakeBatchTransform(input_schema=_ObservedSchema, required=frozenset({"score"}))

        validate_batch_inputs(transform, [_row({"score": None})], node_kind=node_kind, proven=frozenset())

    def test_a_field_required_by_its_header_spelling_is_refused_by_the_spelling_rule(self, node_kind: str) -> None:
        """A header-spelled declaration fails the batch, routed, naming only config literals (ruling 2026-09-25).

        ``value_field: "Amount USD"`` over a csv source normalizing it to
        ``amount_usd`` is a DECLARATION (the batch transform folds it into
        ``schema.required_fields``), and the field-name spelling rule refuses
        a header spelling of a field the row carries. Before the rule, presence
        resolved it and the plugin keyed its output by the literal.
        """
        from elspeth.contracts.errors import HeaderSpelledDeclarationViolation
        from elspeth.contracts.schema_contract import FieldContract, SchemaContract

        row = PipelineRow(
            {"amount_usd": 1.5},
            SchemaContract(
                mode="FLEXIBLE",
                fields=(
                    FieldContract(
                        normalized_name="amount_usd", original_name="Amount USD", python_type=float, required=True, source="declared"
                    ),
                ),
                locked=True,
            ),
        )
        transform = _FakeBatchTransform(input_schema=_ObservedSchema, required=frozenset({"Amount USD"}))

        with pytest.raises(HeaderSpelledDeclarationViolation) as excinfo:
            validate_batch_inputs(transform, [row], node_kind=node_kind, proven=frozenset())
        # Routed like every flush preflight violation (a PluginContractViolation),
        # with a stable reason carrying the literal and its canonical name only.
        assert isinstance(excinfo.value, PluginContractViolation)
        reason = excinfo.value.to_transform_error_reason()
        assert reason["reason"] == "declared_field_is_header_spelling"
        assert reason["fields"] == ["Amount USD"]
        assert reason["canonical_fields"] == ["amount_usd"]
        assert "1.5" not in str(excinfo.value)

    def test_a_required_original_header_the_source_mapped_away_is_a_header_spelling_of_its_target(self, node_kind: str) -> None:
        """A header a source ``field_mapping`` renamed (``Weird Header`` -> ``b``) names ``b``, so declaring it is refused.

        ``row["Weird Header"]`` reads ``b`` through the contract, while the
        declaration met no field: the predicate once compared only
        ``normalize("Weird Header")`` (``weird_header``, absent) and let it
        through to presence, which resolved it — so a declaration and a lookup
        named the field differently (Codex final review, finding 1; this test
        pinned the admission before). The predicate now resolves the literal
        through the row's own contract, as the lookup does, and refuses it
        with the canonical name and the leg that named it — before the
        ADR-013 presence check (Amendment 2026-09-27) is ever reached, so the
        declaration never becomes a routed absence.
        """
        from elspeth.contracts.errors import HeaderSpelledDeclarationViolation
        from elspeth.contracts.schema_contract import FieldContract, SchemaContract

        row = PipelineRow(
            {"b": 1.5},
            SchemaContract(
                mode="FLEXIBLE",
                fields=(
                    FieldContract(normalized_name="b", original_name="Weird Header", python_type=float, required=True, source="declared"),
                ),
                locked=True,
            ),
        )
        transform = _FakeBatchTransform(input_schema=_ObservedSchema, required=frozenset({"Weird Header"}))

        with pytest.raises(HeaderSpelledDeclarationViolation) as excinfo:
            validate_batch_inputs(transform, [row], node_kind=node_kind, proven=frozenset())
        reason = excinfo.value.to_transform_error_reason()
        assert reason["reason"] == "declared_field_is_header_spelling"
        assert reason["fields"] == ["Weird Header"]
        assert reason["canonical_fields"] == ["b"]
        assert "rows carry the field it names as 'b'" in str(excinfo.value)
        assert "1.5" not in str(excinfo.value)

    def test_several_absent_fields_are_named_in_sorted_order(self, node_kind: str) -> None:
        """The reason lists absent fields sorted, so its text (and error hash) never depends on set order (review-R1 F1, mutant MB)."""
        required = frozenset({"variant", "score", "pair_id", "alpha", "zeta"})
        transform = _FakeBatchTransform(input_schema=_ObservedSchema, required=required)

        with pytest.raises(PluginContractViolation) as excinfo:
            validate_batch_inputs(transform, [_row({"other": 1})], node_kind=node_kind, proven=frozenset())

        assert "requires input field(s) ['alpha', 'pair_id', 'score', 'variant', 'zeta'] that the arriving row" in str(excinfo.value)


@pytest.mark.parametrize("node_kind", ["Aggregation", "Collector"])
class TestDeclaredInputMissParity:
    """Both batch seams classify a required-field miss with the transform seam's rule (ADR-013 Amendment 2026-09-27)."""

    def test_an_unproven_absence_routes(self, node_kind: str) -> None:
        transform = _FakeBatchTransform(input_schema=_ObservedSchema, required=frozenset({"score"}))

        with pytest.raises(DeclaredInputFieldAbsentViolation):
            validate_batch_inputs(transform, [_row({"other": 1})], node_kind=node_kind, proven=frozenset())

    def test_a_proven_field_missing_is_tier_one(self, node_kind: str) -> None:
        from elspeth.contracts.errors import TIER_1_ERRORS, BatchDeclaredInputFieldsViolation

        transform = _FakeBatchTransform(input_schema=_ObservedSchema, required=frozenset({"score", "variant"}))

        with pytest.raises(BatchDeclaredInputFieldsViolation) as excinfo:
            validate_batch_inputs(transform, [_row({"variant": "a", "other": _SENTINEL})], node_kind=node_kind, proven=frozenset({"score"}))

        assert isinstance(excinfo.value, TIER_1_ERRORS)
        assert excinfo.value.to_audit_dict() == {
            "exception_type": "BatchDeclaredInputFieldsViolation",
            "failure_kind": "proven_field_absent",
            "plugin": "fake_batch",
            "node_kind": node_kind,
            "missing": ["score"],
        }
        assert _SENTINEL not in str(excinfo.value)

    def test_a_payload_the_contract_lost_is_tier_one(self, node_kind: str) -> None:
        import dataclasses

        from elspeth.contracts.errors import BatchDeclaredInputFieldsViolation

        row = _row({"score": 1, "other": _SENTINEL})
        lost = PipelineRow(
            row.to_dict(),
            dataclasses.replace(row.contract, fields=tuple(fc for fc in row.contract.fields if fc.normalized_name != "score")),
        )
        transform = _FakeBatchTransform(input_schema=_ObservedSchema, required=frozenset({"score"}))

        with pytest.raises(BatchDeclaredInputFieldsViolation) as excinfo:
            validate_batch_inputs(transform, [lost], node_kind=node_kind, proven=frozenset())

        assert excinfo.value.failure_kind == "contract_payload_divergence"
        assert _SENTINEL not in str(excinfo.value)
