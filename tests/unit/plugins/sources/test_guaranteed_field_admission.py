"""Every source that reads data from outside rejects a row without a guaranteed field.

The values come from outside, so the check is made where the source takes the
row, before the row can fix the field list or the names of the source.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from elspeth.contracts.contract_builder import ContractBuilder, ContractRowRejected
from elspeth.contracts.data import PluginSchema
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract_factory import create_contract_from_config
from elspeth.plugins.infrastructure.schema_factory import create_schema_from_config
from elspeth.plugins.sources._schema_admission import admit_source_row
from elspeth.plugins.sources.csv_source import CSVSource
from tests.unit.plugins.sources import test_aws_s3_source as s3
from tests.unit.plugins.sources import test_azure_blob_source as azure
from tests.unit.plugins.sources import test_power_automate_source as flow
from tests.unit.plugins.sources.test_sparse_commit_order import _LAYOUTS, _ClosableBlobService, _loaded_source

client = flow.client

_MISSING = "Required field 'colour' (colour) is missing"


@pytest.fixture(params=_LAYOUTS, ids=["-".join(item) for item in _LAYOUTS])
def layout(request: pytest.FixtureRequest) -> tuple[str, str]:
    return request.param


def test_only_incomplete_rows_are_rejected(tmp_path: Path, layout: tuple[str, str]) -> None:
    rows: list[dict[str, Any]] = [
        {"id": "text", "Stray": 1},  # the first row: it must fix neither the type of id nor the name Stray
        {"id": 1, "colour": "red"},
        {"id": 2},
        {"id": 3, "colour": None},  # present, only empty
        {"id": 4, "colour": "blue"},
    ]
    with _loaded_source(layout, tmp_path, rows, mode="observed", policy="quarantine", guaranteed_fields=["colour"]) as (source, iterator):
        first = next(iterator)
        assert first.is_quarantined
        assert source.get_schema_contract() is None
        emitted = [first, *iterator]

        assert [(row.source_row_index, row.is_quarantined) for row in emitted] == [(0, True), (1, False), (2, True), (3, False), (4, False)]
        assert [row.quarantine_error for row in emitted if row.is_quarantined] == [_MISSING, _MISSING]
        assert [row.row for row in emitted if not row.is_quarantined] == [rows[1], rows[3], rows[4]]
        contract = source.require_schema_contract()
        assert {field.normalized_name: field.python_type for field in contract.fields} == {"id": int, "colour": str}
        resolution = source.get_field_resolution()
        assert resolution is not None
        assert dict(resolution[0]) == {"id": "id", "colour": "colour"}


def test_the_guarantee_names_the_field_after_its_renaming(tmp_path: Path, layout: tuple[str, str]) -> None:
    rows = [{"id": 1, "Main Colour": "red"}, {"id": 2}, {"id": 3, "Main Colour": "blue"}]
    with _loaded_source(
        layout,
        tmp_path,
        rows,
        mode="observed",
        policy="quarantine",
        field_mapping={"main_colour": "paint"},
        guaranteed_fields=["paint"],
    ) as (_source, iterator):
        emitted = list(iterator)

        assert [row.is_quarantined for row in emitted] == [False, True, False]
        # The accepted first row made the outside name of the field known.
        assert emitted[1].quarantine_error == "Required field 'Main Colour' (paint) is missing"
        assert emitted[2].row == {"id": 3, "paint": "blue"}


@pytest.mark.parametrize("adapter", ["csv", "s3", "azure"])
@pytest.mark.parametrize(("header", "complete"), [("id,Colour", True), ("id,size", False)])
def test_a_csv_column_that_is_not_there_costs_every_row(tmp_path: Path, adapter: str, header: str, complete: bool) -> None:
    data = f"{header}\n1,red\n2,\n".encode()
    options: dict[str, Any] = {
        "schema": {"mode": "observed", "guaranteed_fields": ["colour"]},
        "on_validation_failure": "quarantine",
    }
    if adapter == "csv":
        path = tmp_path / "rows.csv"
        path.write_bytes(data)
        emitted = list(CSVSource({"path": str(path), **options}).load(azure._SourceContextFake()))
    elif adapter == "s3":
        source, _, ctx = s3._source_for(data, format="csv", **options)
        emitted = list(source.load(ctx))
    else:
        service = _ClosableBlobService(azure._fake_blob_service(data).container_client)
        with patch(azure.PATCH_AUTH, return_value=service):
            emitted = list(azure._make_source(azure._base_config(format="csv", **options)).load(azure._SourceContextFake()))

    # An empty cell is a value: the second row keeps the guarantee.
    assert [row.is_quarantined for row in emitted] == [not complete] * 2
    assert [row.quarantine_error for row in emitted] == [None if complete else _MISSING] * 2


def test_a_power_automate_row_is_rejected_with_its_code_and_the_field(client: Any) -> None:
    flow.responses(client, flow.page([{"id": 1}, {"id": 2, "Colour": "red"}, {"id": 3}, {"id": 4, "Colour": None}]))
    source = flow.source(schema={"mode": "observed", "guaranteed_fields": ["colour"]})

    emitted = list(source.load(flow.context()))

    assert [row.is_quarantined for row in emitted] == [True, False, True, False]
    assert [row.quarantine_error for row in emitted if row.is_quarantined] == [
        "row_contract_invalid: Required field 'colour' (colour) is missing",
        # The second row made the outside name known.
        "row_contract_invalid: Required field 'Colour' (colour) is missing",
    ]
    assert {field.normalized_name for field in source.require_schema_contract().fields} == {"id", "colour"}


def _admit(row: dict[str, Any], *, guarantees: list[str], written: frozenset[str]) -> object:
    schema_config = SchemaConfig.from_dict({"mode": "observed", "guaranteed_fields": guarantees})
    schema: type[PluginSchema] = create_schema_from_config(schema_config, "Row", allow_coercion=True)
    return admit_source_row(
        schema.model_validate(row),
        schema_config=schema_config,
        guaranteed_fields=schema_config.get_effective_guaranteed_fields(),
        source_written_fields=written,
        builder=ContractBuilder(create_contract_from_config(schema_config)),
        contract=None,
        resolution=None,
        infer_sparse=False,
        source_row_index=0,
    )


def test_every_missing_field_is_named() -> None:
    with pytest.raises(ContractRowRejected) as rejected:
        _admit({"b": 1}, guarantees=["c", "b", "a"], written=frozenset())
    assert [violation.normalized_name for violation in rejected.value.violations] == ["a", "c"]


def test_a_field_the_source_writes_itself_is_left_to_the_engine() -> None:
    """Its absence is a fault in the plugin code: the row passes here, and the engine's check ends the run."""
    assert _admit({"other": 1}, guarantees=["line"], written=frozenset({"line"}))
    with pytest.raises(ContractRowRejected):
        _admit({"other": 1}, guarantees=["line", "colour"], written=frozenset({"line"}))
