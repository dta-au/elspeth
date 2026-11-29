"""Accepted source metadata and established contract controls."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest

import elspeth.contracts.contract_builder as contract_builder
from elspeth.contracts import PluginSchema
from elspeth.contracts.schema import SchemaConfig
from elspeth.plugins.sources._schema_admission import admit_source_row
from elspeth.plugins.sources.json_source import JSONSource
from tests.unit.plugins.sources import test_azure_blob_source as azure
from tests.unit.plugins.sources.test_sparse_commit_order import _LAYOUTS, _loaded_source


@pytest.fixture(params=_LAYOUTS, ids=["-".join(item) for item in _LAYOUTS])
def layout(request: pytest.FixtureRequest) -> tuple[str, str]:
    return request.param


@pytest.mark.parametrize("mode", ("observed", "flexible"))
@pytest.mark.parametrize("policy", ("quarantine", "discard"))
def test_accepted_raw_alias_retains_authority(tmp_path: Path, layout: tuple[str, str], mode: str, policy: str) -> None:
    rows = [
        {"known": 0, "id": 1, "Full Name": "Ada"},
        {"known": 0, "id": 2, "full_name": "Grace"},
    ]
    with _loaded_source(layout, tmp_path, rows, mode=mode, policy=policy) as (source, iterator):
        first = next(iterator)
        assert not first.is_quarantined
        contract = source.require_schema_contract()
        emitted = list(iterator)
        assert [row.is_quarantined for row in emitted] == ([True] if policy == "quarantine" else [])
        assert source.require_schema_contract() == contract
        resolution = source.get_field_resolution()
        assert resolution is not None
        assert dict(resolution[0]) == {"known": "known", "id": "id", "Full Name": "full_name"}
        assert contract.get_field("full_name").original_name == "Full Name"


@pytest.mark.parametrize("mode", ("observed", "flexible"))
@pytest.mark.parametrize("policy", ("quarantine", "discard"))
def test_accepted_sparse_field_acquires_authority(tmp_path: Path, layout: tuple[str, str], mode: str, policy: str) -> None:
    rows = [{"known": 0, "id": 1}, {"known": 0, "id": 2, "Full Name": "Ada"}]
    with _loaded_source(layout, tmp_path, rows, mode=mode, policy=policy) as (source, iterator):
        emitted = list(iterator)
        assert [row.is_quarantined for row in emitted] == [False, False]
        assert emitted[1].row == {"known": 0, "id": 2, "full_name": "Ada"}
        contract = source.require_schema_contract()
        field = contract.get_field("full_name")
        assert field.original_name == "Full Name"
        assert field.python_type is str
        resolution = source.get_field_resolution()
        assert resolution is not None
        assert dict(resolution[0]) == {"known": "known", "id": "id", "Full Name": "full_name"}


@pytest.mark.parametrize("mode", ("observed", "flexible"))
def test_cap_rejection_leaves_no_partial_sparse_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: tuple[str, str], mode: str
) -> None:
    monkeypatch.setattr(contract_builder, "_MAX_INFERRED_CONTRACT_FIELDS", 3)
    rows = [
        {"known": 0, "id": 1},
        {"known": 0, "id": 2, "Extra A": "a", "Extra B": "b"},
        {"known": 0, "id": 3, "Good": "ok"},
    ]
    with _loaded_source(layout, tmp_path, rows, mode=mode, policy="quarantine") as (source, iterator):
        first = next(iterator)
        resolution = source.get_field_resolution()
        rejected = next(iterator)
        assert rejected.is_quarantined
        assert source.require_schema_contract() == first.contract
        assert source.get_field_resolution() == resolution
        accepted = next(iterator)
        assert accepted.row == {"known": 0, "id": 3, "good": "ok"}
        assert not accepted.is_quarantined
        assert list(iterator) == []
        assert {field.normalized_name for field in source.require_schema_contract().fields} == {"known", "id", "good"}


def test_fixed_contract_still_refuses_new_keys(tmp_path: Path, layout: tuple[str, str]) -> None:
    rows = [{"known": 0}, {"known": 1, "Extra": "bad"}, {"known": 2}]
    with _loaded_source(layout, tmp_path, rows, mode="fixed", policy="quarantine") as (source, iterator):
        emitted = list(iterator)
        assert [row.is_quarantined for row in emitted] == [False, True, False]
        assert emitted[-1].row == {"known": 2}
        assert {field.normalized_name for field in source.require_schema_contract().fields} == {"known"}
        resolution = source.get_field_resolution()
        assert resolution is not None
        assert dict(resolution[0]) == {"known": "known"}


@pytest.mark.parametrize("mode", ("observed", "flexible"))
def test_optional_null_and_sparse_field_mapping_remain_supported(tmp_path: Path, layout: tuple[str, str], mode: str) -> None:
    rows = [{"known": 0, "id": 1}, {"known": 0, "id": None, "Display Name": "Ada"}]
    with _loaded_source(layout, tmp_path, rows, mode=mode, policy="quarantine", field_mapping={"display_name": "label"}) as (
        source,
        iterator,
    ):
        emitted = list(iterator)
        assert [row.is_quarantined for row in emitted] == [False, False]
        assert emitted[-1].row == {"known": 0, "id": None, "label": "Ada"}
        field = source.require_schema_contract().get_field("label")
        assert (field.original_name, field.python_type) == ("Display Name", str)


@pytest.mark.parametrize("format", ["json", "jsonl"])
@pytest.mark.parametrize("mode", ["observed", "flexible"])
def test_repeated_load_keeps_previously_accepted_inferred_types(tmp_path: Path, format: str, mode: str) -> None:
    path = tmp_path / f"rows.{format}"

    def write(row: dict[str, Any]) -> None:
        path.write_text(json.dumps([row]) if format == "json" else json.dumps(row) + "\n")

    write({"known": 0, "id": 1})
    schema: dict[str, Any] = {"mode": mode}
    if mode == "flexible":
        schema["fields"] = ["known: int"]
    source = JSONSource({"path": str(path), "format": format, "schema": schema, "on_validation_failure": "quarantine"})
    try:
        first = list(source.load(azure._SourceContextFake()))
        assert len(first) == 1 and not first[0].is_quarantined
        contract = source.require_schema_contract()
        resolution = source.get_field_resolution()
        write({"known": 0, "id": "bad"})
        second = list(source.load(azure._SourceContextFake()))
        assert len(second) == 1 and second[0].is_quarantined
        assert source.require_schema_contract() == contract
        assert source.get_field_resolution() == resolution
    finally:
        source.close()


def test_contract_rejection_text_carries_no_row_value(tmp_path: Path, layout: tuple[str, str]) -> None:
    value = "row-value-7f3a9c"
    rows = [{"known": 0, "id": 1}, {"known": 0, "id": value}]
    with _loaded_source(layout, tmp_path, rows, mode="observed", policy="quarantine") as (_source, iterator):
        emitted = list(iterator)
        assert [row.is_quarantined for row in emitted] == [False, True]
        rejected = emitted[1]
        # The row itself still travels to the quarantine destination.
        assert rejected.row == {"known": 0, "id": value}
        error = rejected.quarantine_error
        assert error is not None
        assert value not in error
        assert "'id'" in error and "'int'" in error and "'str'" in error


def test_admission_refuses_a_row_that_is_not_a_validated_schema_instance() -> None:
    with pytest.raises(TypeError, match="validated PluginSchema"):
        admit_source_row(
            cast(PluginSchema, {"id": 1}),
            schema_config=SchemaConfig.from_dict({"mode": "observed"}),
            builder=None,
            contract=None,
            resolution=None,
            infer_sparse=True,
        )
