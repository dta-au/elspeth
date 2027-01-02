"""Declared column names travel with their types through the CLI and Landscape."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ConfigDict

from elspeth.contracts.contract_records import ContractAuditRecord
from elspeth.contracts.data import PluginSchema
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract_factory import create_contract_from_config
from elspeth.core.canonical import stable_hash
from elspeth.engine.orchestrator.schema_reconstruction import reconstruct_schema_from_json
from tests.integration.cli import test_a_source_that_was_not_read_to_its_end as cli


@pytest.mark.parametrize("plugin", ["csv", "json"])
@pytest.mark.parametrize(("mode", "declared"), [("observed", False), ("flexible", False), ("flexible", True), ("fixed", True)])
def test_keys_column_reaches_the_output(tmp_path: Path, plugin: str, mode: str, declared: bool) -> None:
    schema: dict[str, Any] = {"mode": mode}
    if mode != "observed":
        schema["fields"] = ["id: str", "keys: int"] if declared else ["id: str"]
    rows = [{"id": "a", "keys": "7"}, {"id": "b", "keys": "8"}]
    content = b"id,keys\na,7\nb,8\n" if plugin == "csv" else json.dumps(rows).encode()
    source = cli._source(tmp_path, "in", plugin, content, {"schema": schema})
    result = cli._run(cli._settings(tmp_path, {"primary": source}))
    assert result.exit_code == 0, result.output
    expected = [{"id": "a", "keys": 7}, {"id": "b", "keys": 8}] if declared else rows
    assert cli._rows(tmp_path) == expected
    assert cli._query(tmp_path, "SELECT source_data_hash FROM rows ORDER BY ingest_sequence") == [(stable_hash(row),) for row in expected]


@pytest.mark.parametrize("plugin", ["csv", "json"])
def test_non_finite_keys_value_is_refused_and_the_next_row_is_written(tmp_path: Path, plugin: str) -> None:
    content = b"keys\ninf\n7.5\n" if plugin == "csv" else b'[{"keys":"inf"},{"keys":"7.5"}]'
    options = {"schema": {"mode": "fixed", "fields": ["keys: float"]}}
    source = cli._source(tmp_path, "in", plugin, content, options)
    result = cli._run(cli._settings(tmp_path, {"primary": source}))
    assert result.exit_code == 0, result.output
    assert cli._rows(tmp_path) == [{"keys": 7.5}]
    assert cli._query(tmp_path, "SELECT error FROM validation_errors") == [("1 validation error: keys: [finite_number]",)]


@pytest.mark.parametrize("plugin", ["csv", "json"])
def test_fixed_source_refuses_undeclared_keys(tmp_path: Path, plugin: str) -> None:
    content = b"id,keys\na,7\n" if plugin == "csv" else b'[{"id":"a","keys":"7"}]'
    options = {"schema": {"mode": "fixed", "fields": ["id: str"]}}
    source = cli._source(tmp_path, "in", plugin, content, options, rejects="quarantine")
    result = cli._run(cli._settings(tmp_path, {"primary": source}))
    assert result.exit_code == 1, result.output
    assert cli._rows(tmp_path) == []
    assert cli._query(tmp_path, "SELECT error FROM validation_errors") == [("1 validation error: [undeclared]: [extra_forbidden]",)]


@pytest.mark.parametrize("key", ["_", "__", "___"])
def test_required_any_with_an_underscore_only_name_replays(tmp_path: Path, key: str) -> None:
    options = {"schema": {"mode": "fixed", "fields": [f"{key}: any"]}, "field_mapping": {"id": key}}
    sources = {"primary": cli._source(tmp_path, "in", "csv", b"id\nseven\n", options)}
    first = cli._run(cli._settings(tmp_path, sources))
    assert first.exit_code == 0, first.output
    expected = {key: "seven"}
    assert cli._rows(tmp_path) == [expected]
    ((run_id, schema),) = cli._query(tmp_path, "SELECT run_id, schema_json FROM run_sources")
    repeated = cli._run(cli._settings(tmp_path, sources, run_mode="replay", replay_from=run_id, concurrency={"max_workers": 1}))
    assert repeated.exit_code == 0 and "COMPLETED" in repeated.output, repeated.output
    stored = json.loads(schema)
    assert stored["required"] == [key]
    assert stored["properties"] == {key: {"title": key}}
    assert cli._rows(tmp_path) == [expected]
    assert cli._query(tmp_path, "SELECT source_data_hash FROM rows") == [(stable_hash(expected),)] * 2


@pytest.mark.parametrize("plugin", ["csv", "json"])
@pytest.mark.parametrize("mode", ["fixed", "flexible"])
@pytest.mark.parametrize(("header", "key"), [("_id", "id"), ("id", "_id"), ("2024", "_2024")])
def test_declared_source_columns(tmp_path: Path, plugin: str, mode: str, header: str, key: str) -> None:
    options: dict[str, Any] = {"schema": {"mode": mode, "fields": [f"{key}: int", "amount: int"]}}
    if key == "_id":
        options["field_mapping"] = {"id": key}
    content = (
        f"{header},amount\n1,5\n2,6\n".encode()
        if plugin == "csv"
        else json.dumps([{header: "1", "amount": 5}, {header: "2", "amount": 6}]).encode()
    )
    source = cli._source(tmp_path, "in", plugin, content, options)
    result = cli._run(cli._settings(tmp_path, {"primary": source}))
    assert result.exit_code == 0, result.output
    expected = [{key: 1, "amount": 5}, {key: 2, "amount": 6}]
    assert cli._rows(tmp_path) == expected
    ((schema, contract, resolution),) = cli._query(
        tmp_path, "SELECT schema_json, schema_contract_json, field_resolution_json FROM run_sources"
    )
    assert json.loads(resolution)["resolution_mapping"] == {header: key, "amount": "amount"}
    stored = json.loads(schema)
    assert set(stored["properties"]) == set(stored["required"]) == {key, "amount"}
    assert stored["properties"][key]["type"] == "integer"
    recorded = ContractAuditRecord.from_json(contract).to_schema_contract()
    assert recorded.required_field_names == {key, "amount"}
    field = recorded.get_field(key)
    # A fixed JSON contract is locked before the first record supplies its raw keys.
    assert field.original_name == (key if plugin == "json" and mode == "fixed" else header)
    assert field.python_type is int
    assert cli._query(tmp_path, "SELECT source_data_hash FROM rows ORDER BY ingest_sequence") == [(stable_hash(row),) for row in expected]


@pytest.mark.parametrize(("headers", "expected"), [("normalized", "_2024"), ("original", "2024")])
def test_csv_keeps_the_header_and_continues_after_a_bad_value(tmp_path: Path, headers: str, expected: str) -> None:
    schema = {"mode": "fixed", "fields": ["_2024: int"]}
    source = cli._source(tmp_path, "in", "csv", b"2024\nwrong\n7\n", {"schema": schema})
    output = tmp_path / "out.csv"
    options = {"schema": schema, "path": str(output), "headers": headers}
    sinks = {"out": {"plugin": "csv", "on_write_failure": "discard", "options": options}}
    result = cli._run(cli._settings(tmp_path, {"primary": source}, sinks=sinks))
    assert result.exit_code == 0, result.output
    assert output.read_text(encoding="utf-8").splitlines() == [expected, "7"]
    assert cli._query(tmp_path, "SELECT error FROM validation_errors") == [("1 validation error: _2024: [int_parsing]",)]


def test_ordinary_columns_match_a_direct_schema_byte_for_byte(tmp_path: Path) -> None:
    class CSVRowSchema(PluginSchema):
        model_config = ConfigDict(extra="forbid")
        amount: int
        id: int

    config = {"mode": "fixed", "fields": ["amount: int", "id: int"]}
    source = cli._source(tmp_path, "in", "csv", b"amount,id\n5,1\n", {"schema": config})
    result = cli._run(cli._settings(tmp_path, {"primary": source}))
    assert result.exit_code == 0, result.output
    ((schema, contract),) = cli._query(tmp_path, "SELECT schema_json, schema_contract_json FROM run_sources")
    assert schema == json.dumps(CSVRowSchema.model_json_schema())
    direct = create_contract_from_config(SchemaConfig.from_dict(config))
    assert contract == ContractAuditRecord.from_contract(direct).to_json()
    expected = CSVRowSchema.model_validate({"id": "1", "amount": "5"}).to_row()
    assert (tmp_path / "out.jsonl").read_bytes() == (json.dumps(expected) + "\n").encode()
    assert cli._query(tmp_path, "SELECT source_data_hash FROM rows") == [(stable_hash(expected),)]


@pytest.mark.parametrize("key", ["id", "_id"])
def test_replay_rebuilds_the_declared_column_and_keeps_the_extra(tmp_path: Path, key: str) -> None:
    options: dict[str, Any] = {"schema": {"mode": "flexible", "fields": [f"{key}: int"]}}
    if key != "id":
        options["field_mapping"] = {"id": key}
    sources = {"primary": cli._source(tmp_path, "in", "csv", b"id,note\n7,kept\n", options)}
    first = cli._run(cli._settings(tmp_path, sources))
    expected = {key: 7, "note": "kept"}
    assert first.exit_code == 0 and cli._rows(tmp_path) == [expected], first.output
    ((run_id, schema),) = cli._query(tmp_path, "SELECT run_id, schema_json FROM run_sources")
    rebuilt = reconstruct_schema_from_json(json.loads(schema))
    assert rebuilt.model_validate(cli._rows(tmp_path)[0]).to_row() == expected
    repeated = cli._run(cli._settings(tmp_path, sources, run_mode="replay", replay_from=run_id, concurrency={"max_workers": 1}))
    assert repeated.exit_code == 0 and "COMPLETED" in repeated.output, repeated.output
    assert cli._rows(tmp_path) == [expected]
    assert cli._query(tmp_path, "SELECT source_data_hash FROM rows") == [(stable_hash(expected),)] * 2
