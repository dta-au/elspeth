"""Contract proposals are validated without changing accepted metadata."""

import pytest

from elspeth.contracts.contract_builder import ContractBuilder, ContractRowRejected
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.plugins.sources.field_normalization import resolve_field_names
from elspeth.testing import make_field


def test_rejected_sparse_candidate_leaves_builder_unchanged() -> None:
    contract = SchemaContract(mode="OBSERVED", fields=(make_field("id", int),), locked=True)
    builder = ContractBuilder(contract)
    with pytest.raises(ContractRowRejected):
        builder.validate_row({"id": "bad", "late": 1}, {"id": "id", "late": "late"}, first=False)
    assert builder.contract is contract
    permit = builder.validate_row({"id": 2, "late": "accepted"}, {"id": "id", "late": "late"}, first=False)
    assert builder.contract is contract
    accepted = builder.process_sparse_fields(permit)
    assert accepted.get_field("late").python_type is str


def test_rejected_first_candidate_leaves_builder_unlocked() -> None:
    contract = SchemaContract(mode="FLEXIBLE", fields=(make_field("id", int),), locked=False)
    builder = ContractBuilder(contract)
    with pytest.raises(ContractRowRejected):
        builder.validate_row({"id": "bad", "late": 1}, {"id": "id", "late": "late"}, first=True)
    assert builder.contract is contract
    assert not builder.contract.locked


def test_permit_binds_builder_state_and_operation() -> None:
    initial = SchemaContract(mode="OBSERVED", fields=(), locked=False)
    builder = ContractBuilder(initial)
    other = ContractBuilder(initial)
    permit = builder.validate_row({"id": 1}, {"id": "id"}, first=True)
    with pytest.raises(ValueError, match="current contract operation"):
        other.process_first_row(permit)
    with pytest.raises(ValueError, match="current contract operation"):
        builder.process_sparse_fields(permit)
    builder.process_first_row(permit)
    with pytest.raises(ValueError, match="current contract operation"):
        builder.process_first_row(permit)


def test_permit_copies_names_and_does_not_retain_mutable_row() -> None:
    builder = ContractBuilder(SchemaContract(mode="OBSERVED", fields=(), locked=False))
    row = {"name": "accepted"}
    mapping = {"Name": "name"}
    permit = builder.validate_row(row, mapping, first=True)
    row["name"] = "changed"
    mapping.clear()
    assert dict(permit.field_resolution) == {"Name": "name"}
    assert builder.process_first_row(permit).get_field("name").python_type is str


def test_resolution_commit_requires_matching_validated_names() -> None:
    builder = ContractBuilder(SchemaContract(mode="OBSERVED", fields=(), locked=False))
    permit = builder.validate_row({"name": "accepted"}, {"Name": "name"}, first=True)
    good = resolve_field_names(raw_headers=["Name"], field_mapping=None, columns=None)
    different = resolve_field_names(raw_headers=["name"], field_mapping=None, columns=None)
    assert good.for_validated_row(permit) is good
    with pytest.raises(ValueError, match="does not match"):
        different.for_validated_row(permit)


def test_rejection_text_names_fields_and_types_only() -> None:
    contract = SchemaContract(mode="OBSERVED", fields=(make_field("id", int),), locked=True)
    value = "row-value-7f3a9c"
    with pytest.raises(ContractRowRejected) as caught:
        ContractBuilder(contract).validate_row({"id": value}, {"id": "id"}, first=False)
    assert value not in str(caught.value)
    assert str(caught.value) == "Field 'id' (id) expected type 'int', got 'str'"
    assert [type(item).__name__ for item in caught.value.violations] == ["TypeMismatchViolation"]
