"""A row without a field that a step's schema promises costs that row, not the run.

``guaranteed_fields`` of a step is the pipeline author's statement about rows
that come from outside. Only a field that the step itself writes, or one that
arrived and that the step lost, is a fault of its code and ends the run.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import create_engine, select
from typer.testing import CliRunner

from elspeth.cli import app
from elspeth.contracts import Determinism, TransformResult
from elspeth.contracts.contexts import TransformContext
from elspeth.contracts.contract_propagation import propagate_contract
from elspeth.contracts.declaration_contracts import AggregateDeclarationContractViolation, DeclarationContractViolation
from elspeth.contracts.schema import FieldDefinition
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.core.landscape.schema import node_states_table, token_outcomes_table, transform_errors_table
from elspeth.engine.executors.collector import CollectorExecutor
from elspeth.plugins.infrastructure.discovery import create_dynamic_hookimpl
from elspeth.plugins.infrastructure.manager import PluginManager, scoped_plugin_manager
from elspeth.plugins.transforms.batch_rank import BatchRank
from elspeth.plugins.transforms.batch_replicate import BatchReplicate
from elspeth.plugins.transforms.json_explode import JSONExplode
from elspeth.plugins.transforms.passthrough import PassThrough
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.integration.cli import test_llm_source_transient_errors as local_llm
from tests.integration.cli.test_rows_no_output_can_hold import _die

runner = CliRunner()
provider = local_llm.provider

_OBSERVED = {"mode": "observed"}
_AMOUNT = {"mode": "observed", "guaranteed_fields": ["amount"]}
_DOCUMENTS = [{"id": 1, "doc": "colour,size\nred,1\n"}, {"id": 2, "doc": "size\n2\n"}, {"id": 3, "doc": "colour,size\nblue,3\n"}]


def _rows(**fields: Any) -> list[dict[str, Any]]:
    """Three rows; the second has no ``amount``."""
    return [{"id": 1, "amount": 5, **fields}, {"id": 2, **fields}, {"id": 3, "amount": 7, **fields}]


def _step(
    plugin: str, options: dict[str, Any], *, name: str = "promise", reads: str = "rows", to: str = "out", on_error: str = "bad"
) -> dict:
    return {"name": name, "plugin": plugin, "input": reads, "on_success": to, "on_error": on_error, "options": options}


def _write(root: Path, rows: list[dict[str, Any]], *, out_schema: dict[str, Any] | None = None, **pipeline: Any) -> Path:
    (root / "in.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    def output(name: str, schema: dict[str, Any]) -> dict[str, Any]:
        options = {"path": str(root / f"{name}.jsonl"), "format": "jsonl", "schema": schema}
        return {"plugin": "json", "on_write_failure": "discard", "options": options}

    sinks = {"out": output("out", out_schema or _OBSERVED)}
    if '"on_error": "bad"' in json.dumps(pipeline):
        sinks["bad"] = output("bad", _OBSERVED)
    source = {"path": str(root / "in.jsonl"), "format": "jsonl", "schema": _OBSERVED, "on_validation_failure": "discard"}
    source["snapshot_for_resume"] = True
    settings = {
        "sources": {"main": {"plugin": "json", "on_success": "rows", "options": source}},
        "sinks": sinks,
        "landscape": {"url": f"sqlite:///{root / 'audit.db'}"},
        "payload_store": {"base_path": str(root / "payloads")},
        **pipeline,
    }
    path = root / "settings.yaml"
    path.write_text(yaml.safe_dump(settings, sort_keys=False), encoding="utf-8")
    return path


def _run(root: Path, rows: list[dict[str, Any]], **pipeline: Any) -> Any:
    return runner.invoke(app, ["run", "--settings", str(_write(root, rows, **pipeline)), "--execute"])


def _ids(root: Path, name: str) -> list[int]:
    path = root / f"{name}.jsonl"
    return [json.loads(line)["id"] for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _audit(root: Path, column: Any) -> list[Any]:
    engine = create_engine(f"sqlite:///{root / 'audit.db'}")
    try:
        with engine.connect() as connection:
            return list(connection.scalars(select(column)))
    finally:
        engine.dispose()


def _audit_rows(root: Path, *columns: Any) -> list[tuple[Any, ...]]:
    engine = create_engine(f"sqlite:///{root / 'audit.db'}")
    try:
        with engine.connect() as connection:
            return [tuple(row) for row in connection.execute(select(*columns))]
    finally:
        engine.dispose()


def _reasons(root: Path) -> list[dict[str, Any]]:
    return [json.loads(reason) for reason in _audit(root, transform_errors_table.c.error_details_json)]


_STEPS: dict[str, tuple[list[dict[str, Any]], dict[str, Any]]] = {
    "passthrough": (_rows(), _step("passthrough", {"schema": _AMOUNT})),
    "type_coerce": (_rows(), _step("type_coerce", {"schema": _AMOUNT, "conversions": [{"field": "id", "to": "int"}]})),
    "value_transform": (_rows(), _step("value_transform", {"schema": _AMOUNT, "operations": [{"target": "x", "expression": "1"}]})),
    "keyword_filter": (_rows(note="a"), _step("keyword_filter", {"schema": _AMOUNT, "fields": ["note"], "blocked_patterns": ["zz"]})),
    "field_mapper": (_rows(note="a"), _step("field_mapper", {"schema": _AMOUNT, "mapping": {"note": "remark"}})),
    "json_explode": (
        _rows(items=[1]),
        _step("json_explode", {"schema": {**_AMOUNT, "guaranteed_fields": ["amount", "items"]}, "array_field": "items"}),
    ),
    "line_explode": (
        _rows(note="a"),
        _step("line_explode", {"schema": {**_AMOUNT, "guaranteed_fields": ["amount", "note"]}, "source_field": "note"}),
    ),
}


@pytest.mark.parametrize("plugin", _STEPS)
def test_only_the_row_without_the_promised_field_leaves_through_on_error(tmp_path: Path, plugin: str) -> None:
    rows, step = _STEPS[plugin]
    result = _run(tmp_path, rows, transforms=[step])
    assert result.exit_code == 1, result.output
    assert _ids(tmp_path, "out") == [1, 3]
    assert _ids(tmp_path, "bad") == [2]
    (reason,) = _reasons(tmp_path)
    assert reason["reason"] == "missing_field" and reason["fields"] == ["amount"]
    assert "guaranteed_fields" in reason["error"] and "the data brought none" in reason["error"]


def test_the_first_row_may_be_the_one_without_the_field(tmp_path: Path) -> None:
    first, second, third = _rows()
    result = _run(tmp_path, [second, first, third], transforms=[_step("passthrough", {"schema": _AMOUNT}, on_error="discard")])
    assert result.exit_code == 1, result.output
    assert _ids(tmp_path, "out") == [1, 3]


def test_a_promised_field_that_holds_null_is_there(tmp_path: Path) -> None:
    result = _run(tmp_path, [{"id": 1, "amount": 5}, {"id": 2, "amount": None}], transforms=[_step("passthrough", {"schema": _AMOUNT})])
    assert result.exit_code == 0, result.output
    assert _ids(tmp_path, "out") == [1, 2]


@pytest.mark.parametrize("accepted, exit_code", [([], 2), ([2, 4, 6], 1)], ids=["all_missing", "half_missing"])
def test_llm_only_calls_the_provider_for_rows_that_can_keep_the_promise(
    tmp_path: Path, provider: local_llm._ScriptedProvider, accepted: list[int], exit_code: int
) -> None:
    rows = [{"id": i, "amount": i} if i in accepted else {"id": i} for i in range(1, 7)]
    options = {
        "provider": "openrouter",
        "api_key": "local-test-key",
        "base_url": f"http://127.0.0.1:{provider.server_address[1]}/v1",
        "model": "local/model",
        "prompt_template": "Describe {{ row.id }}",
        "required_input_fields": [],
        "response_field": "brief",
        "schema": {"mode": "observed", "guaranteed_fields": ["amount", "brief"]},
    }
    result = _run(tmp_path, rows, transforms=[_step("llm", options)])
    assert result.exit_code == exit_code, result.output
    # The operation-level readiness call happens once, even when no row can pass.
    assert local_llm._calls(tmp_path) == [("runtime_preflight", "success")]
    assert provider.answered == [200] + [200] * len(accepted)
    assert sorted(_ids(tmp_path, "out")) == accepted
    refused = [i for i in range(1, 7) if i not in accepted]
    assert sorted(_ids(tmp_path, "bad")) == refused
    assert [(r["reason"], r["fields"]) for r in _reasons(tmp_path)] == [("missing_field", ["amount"])] * len(refused)


def test_a_step_can_compute_the_field_it_promises(tmp_path: Path) -> None:
    step = _step("value_transform", {"schema": _AMOUNT, "operations": [{"target": "amount", "expression": "1"}]})
    result = _run(tmp_path, [{"id": 1}], transforms=[step])
    assert result.exit_code == 0, result.output
    assert json.loads((tmp_path / "out.jsonl").read_text()) == {"id": 1, "amount": 1}


def test_a_projection_need_not_keep_an_input_guarantee_it_does_not_make_on_output(tmp_path: Path) -> None:
    step = _step("field_mapper", {"schema": _AMOUNT, "mapping": {"id": "number"}, "select_only": True})
    result = _run(tmp_path, [{"id": 1}], transforms=[step])
    assert result.exit_code == 0, result.output
    assert json.loads((tmp_path / "out.jsonl").read_text()) == {"number": 1}


def test_a_mapper_can_write_a_promised_header_from_its_normalized_key(tmp_path: Path) -> None:
    (tmp_path / "in.csv").write_text("Name\nAnn\n", encoding="utf-8")
    source = {"path": str(tmp_path / "in.csv"), "on_validation_failure": "discard", "schema": _OBSERVED}
    step = _step("field_mapper", {"schema": {"mode": "flexible", "fields": ["Name: str"]}, "mapping": {"Name": "Name"}})
    result = _run(tmp_path, [], sources={"main": {"plugin": "csv", "on_success": "rows", "options": source}}, transforms=[step])
    assert result.exit_code == 0, result.output
    assert json.loads((tmp_path / "out.jsonl").read_text()) == {"Name": "Ann"}


class _AddsColumn(PassThrough):
    """A plugin outside the built-ins can name a new field only when it sees the row."""

    name = "test_adds_column"
    determinism = Determinism.DETERMINISTIC

    def process(self, row: PipelineRow, ctx: TransformContext) -> TransformResult:
        name = row["column"]
        values = {**row.to_dict(), name: 7}
        contract = propagate_contract(row.contract, values)
        if row["stamp"]:
            contract = self._apply_declared_output_field_contracts(contract, dynamic_created_fields=(FieldDefinition(name, "int"),))
        return TransformResult.success(PipelineRow(values, contract), success_reason={"action": "enriched", "fields_added": [name]})


@pytest.mark.parametrize("stamp", [True, False], ids=["declared_on_emission", "undeclared"])
def test_a_new_field_outside_the_static_declarations_is_judged_on_emission(tmp_path: Path, stamp: bool) -> None:
    manager = PluginManager()
    manager.register_builtin_plugins()
    manager.register(create_dynamic_hookimpl([_AddsColumn], "elspeth_get_transforms"))
    with scoped_plugin_manager(manager):
        result = _run(tmp_path, [{"id": 1, "column": "amount", "stamp": stamp}], transforms=[_step(_AddsColumn.name, {"schema": _AMOUNT})])
    if stamp:
        assert result.exit_code == 0, result.output
        assert json.loads((tmp_path / "out.jsonl").read_text())["amount"] == 7
    else:
        _assert_the_run_ended(tmp_path, result, rows=1)
        errors = [json.loads(error)["type"] for error in _audit(tmp_path, node_states_table.c.error_json) if error is not None]
        assert errors == ["UndeclaredOutputFieldsViolation"]


def _expand(schema: dict[str, Any], **options: Any) -> dict[str, Any]:
    return _step("blob_csv_expand", {"schema": schema, "source": "field", "text_field": "doc", **options})


def test_a_document_without_a_promised_column_costs_its_row(tmp_path: Path) -> None:
    result = _run(tmp_path, _DOCUMENTS, transforms=[_expand({"mode": "observed", "guaranteed_fields": ["colour"]})])
    assert result.exit_code == 1, result.output
    assert _ids(tmp_path, "out") == [1, 3]
    assert _ids(tmp_path, "bad") == [2]


@pytest.mark.parametrize("column", ["colour", "csv_row_index"])
def test_a_document_with_a_column_that_a_fixed_schema_does_not_name_costs_its_row(tmp_path: Path, column: str) -> None:
    fixed = {"mode": "fixed", "fields": ["id: int", "doc: str", "size: str?"]}
    documents = [{**row, "doc": row["doc"].replace("colour", column)} for row in _DOCUMENTS]
    result = _run(tmp_path, documents, transforms=[_expand(fixed, include_row_index=False)])
    assert result.exit_code == 1, result.output
    assert _ids(tmp_path, "out") == [2]
    assert _ids(tmp_path, "bad") == [1, 3]
    reasons = _reasons(tmp_path)
    assert ["brought 1 field(s) that the fixed schema" in reason["error"] for reason in reasons] == [True, True]
    assert column not in json.dumps(reasons) + result.output


def _batch(plugin: str, options: dict[str, Any], output_mode: str) -> list[dict[str, Any]]:
    step = _step(plugin, options, name="batch")
    return [{**step, "trigger": {"count": 3}, "output_mode": output_mode}]


@pytest.mark.parametrize(
    "plugin, options, output_mode",
    [
        ("batch_replicate", {"default_copies": 2}, "transform"),
        ("batch_rank", {"value_field": "score"}, "transform"),
        ("batch_rank", {"value_field": "score"}, "passthrough"),
        ("batch_outlier_annotator", {"value_field": "score"}, "transform"),
    ],
)
def test_a_batch_with_such_a_row_fails_alone(tmp_path: Path, plugin: str, options: dict[str, Any], output_mode: str) -> None:
    complete = [{"id": number, "amount": 1, "score": float(number)} for number in (4, 5, 6)]
    rows = [{**row, "score": float(row["id"])} for row in _rows()] + complete
    result = _run(tmp_path, rows, aggregations=_batch(plugin, {"schema": _AMOUNT, **options}, output_mode))
    assert result.exit_code == 1, result.output
    assert sorted(_ids(tmp_path, "bad")) == [1, 2, 3]
    copies = options["default_copies"] if "default_copies" in options else 1
    assert sorted(_ids(tmp_path, "out")) == sorted([4, 5, 6] * copies)


def test_a_quarantined_row_of_a_batch_does_not_count(tmp_path: Path) -> None:
    """The first batch has such a row beside a quarantined one; in the second only the quarantined row lacks the field."""
    rows = [
        {"id": 1, "amount": 1, "copies": 1},
        {"id": 2, "copies": 1},
        {"id": 3, "amount": 1, "copies": 0},
        {"id": 4, "amount": 1, "copies": 1},
        {"id": 5, "copies": 0},
        {"id": 6, "amount": 1, "copies": 1},
    ]
    result = _run(tmp_path, rows, aggregations=_batch("batch_replicate", {"schema": _AMOUNT, "copies_field": "copies"}, "transform"))
    assert result.exit_code == 1, result.output
    assert sorted(_ids(tmp_path, "bad")) == [1, 2, 3]
    assert sorted(_ids(tmp_path, "out")) == [4, 6]
    assert all("not every input row brought them" in reason["error"] for reason in _reasons(tmp_path))


@pytest.mark.parametrize("reader", ["none", "step", "output"])
def test_a_group_with_such_a_row_fails_at_its_collector(tmp_path: Path, reader: str) -> None:
    opener = _step("json_explode", {"schema": _OBSERVED, "array_field": "items"}, name="open", to="members")
    transforms = [opener]
    if reader == "step":
        transforms.append(
            _step("passthrough", {"schema": _OBSERVED, "required_input_fields": ["amount"]}, name="reader", reads="collected")
        )
    to = "collected" if reader == "step" else "out"
    result = _run(
        tmp_path,
        _rows(items=[1, 2]),
        out_schema={**_OBSERVED, "required_fields": ["amount"]} if reader == "output" else None,
        transforms=transforms,
        collectors=[
            {
                "name": "collect",
                "plugin": "batch_replicate",
                "input": "members",
                "on_success": to,
                "options": {"schema": _AMOUNT, "default_copies": 2},
            }
        ],
        scopes=[{"name": "parts", "opener": "open", "closer": "collect", "policy": "require_all"}],
    )
    assert result.exit_code == 1, result.output
    assert _ids(tmp_path, "out") == [1] * 4 + [3] * 4


def _without(row: PipelineRow, name: str) -> PipelineRow:
    # The rows of one result share one contract object, so only the payload loses the field.
    values = row.to_dict()
    del values[name]
    return PipelineRow(values, row.contract)


def _plant(monkeypatch: pytest.MonkeyPatch, plugin: Any, lose: Any) -> None:
    """Make ``plugin`` hand on ``lose(position, row)`` in place of each row it made."""
    process = plugin.process

    def faulty(self: Any, given: Any, ctx: Any) -> TransformResult:
        result = process(self, given, ctx)
        if result.row is not None:
            return TransformResult.success(lose(0, result.row), success_reason=result.success_reason)
        return TransformResult.success_multi([lose(*pair) for pair in enumerate(result.rows)], success_reason=result.success_reason)

    monkeypatch.setattr(plugin, "process", faulty)


def _assert_the_run_ended(root: Path, result: Any, *, rows: int) -> None:
    assert result.exit_code == 4, result.output
    assert _ids(root, "out") == _ids(root, "bad") == []
    assert _audit(root, transform_errors_table.c.error_details_json) == []
    assert _audit(root, token_outcomes_table.c.outcome).count("failure") == rows


_X = _step("value_transform", {"schema": _AMOUNT, "operations": [{"target": "x", "expression": "1"}]})


@pytest.mark.parametrize(
    "plugin, step, lost, row",
    [
        (PassThrough, _STEPS["passthrough"][1], "amount", 0),
        (PassThrough, _STEPS["passthrough"][1], "id", 1),
        (ValueTransform, _X, "x", 0),
        (ValueTransform, _X, "x", 1),
        (JSONExplode, _STEPS["json_explode"][1], "amount", 0),
        (JSONExplode, _STEPS["json_explode"][1], "item", 0),
        (JSONExplode, _STEPS["json_explode"][1], "item", 1),
    ],
    ids=[
        "a field that arrived",
        "a field that nobody promised, and the row lacks the promised one",
        "a field of its own",
        "a field of its own, and the row lacks the promised one",
        "several rows, one without a field that arrived",
        "several rows, one without a field of its own",
        "several rows, one without a field of its own, and the row lacks the promised one",
    ],
)
def test_a_step_that_loses_a_field_ends_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plugin: Any, step: dict[str, Any], lost: str, row: int
) -> None:
    if row == 1:
        # Give the faulty step an open set of output names, like a CSV header.
        # Only its emission can settle the missing promise alongside the lost field.
        monkeypatch.setattr(plugin, "declares_all_new_fields", False)
    _plant(monkeypatch, plugin, lambda position, made: _without(made, lost) if position in (0, 2) else made)
    result = _run(tmp_path, _rows(items=[1, 2, 3])[row : row + 1], transforms=[step])
    _assert_the_run_ended(tmp_path, result, rows=1)


@pytest.mark.parametrize(
    "output_mode, lost, positions, complete",
    [
        ("transform", "amount", {1}, True),
        ("transform", "id", {0, 1, 2}, False),
        ("transform", "rank_percentile", {1}, False),
        ("passthrough", "amount", {0}, False),
        ("passthrough", "rank_percentile", {0}, False),
    ],
    ids=[
        "a field that every row brought",
        "a field that every row brought, and one row lacks the promised one",
        "a field of its own, and one row lacks the promised one",
        "row for row: the field of a row that brought it, and another row lacks it",
        "row for row: a field of its own, and another row lacks the promised one",
    ],
)
def test_a_batch_that_loses_a_field_ends_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output_mode: str, lost: str, positions: set[int], complete: bool
) -> None:
    _plant(monkeypatch, BatchRank, lambda position, made: _without(made, lost) if position in positions else made)
    rows = [{"amount": 1, **row, "score": float(row["id"])} if complete else {**row, "score": float(row["id"])} for row in _rows()]
    result = _run(tmp_path, rows, aggregations=_batch("batch_rank", {"schema": _AMOUNT, "value_field": "score"}, output_mode))
    _assert_the_run_ended(tmp_path, result, rows=3)


@pytest.mark.parametrize(
    ("lost", "reader"),
    [
        ("intact", False),
        ("missing_input", False),
        ("amount", False),
        ("copy_index", False),
        ("both", False),
        ("amount", True),
    ],
)
def test_a_collector_checks_promised_fields_before_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lost: str,
    reader: bool,
) -> None:
    rows = _rows(items=[1, 2]) if lost == "missing_input" else [{"id": 1, "amount": 7, "items": [1, 2]}]
    transforms = [_step("json_explode", {"schema": _OBSERVED, "array_field": "items"}, name="open", to="members")]
    if reader:
        transforms.append(
            _step(
                "passthrough",
                {"schema": _OBSERVED, "required_input_fields": ["amount"]},
                name="reader",
                reads="collected",
            )
        )
    collector = {
        "name": "collect",
        "plugin": "batch_replicate",
        "input": "members",
        "on_success": "collected" if reader else "out",
        "options": {"schema": _AMOUNT, "default_copies": 2},
    }
    removed: list[str] = []
    observed: list[tuple[BaseException, dict[str, str], list[tuple[Any, ...]], list[tuple[Any, ...]]]] = []

    def lose(position: int, row: PipelineRow) -> PipelineRow:
        if position == 1:
            for key in ("amount", "copy_index") if lost == "both" else (lost,):
                row = _without(row, key)
                removed.append(key)
        return row

    original = CollectorExecutor._execute_flush

    def observe(self: Any, permit: Any, collector_name: str, key: tuple[str, str], pending: Any, ctx: Any) -> Any:
        try:
            return original(self, permit, collector_name, key, pending, ctx)
        except (DeclarationContractViolation, AggregateDeclarationContractViolation) as exc:
            members = {entry.state_id: entry.token.token_id for entry in pending.arrived.values()}
            holds = [
                row
                for row in _audit_rows(
                    tmp_path,
                    node_states_table.c.state_id,
                    node_states_table.c.token_id,
                    node_states_table.c.status,
                    node_states_table.c.error_json,
                )
                if row[0] in members
            ]
            terminals = [
                row
                for row in _audit_rows(
                    tmp_path,
                    token_outcomes_table.c.token_id,
                    token_outcomes_table.c.outcome,
                    token_outcomes_table.c.path,
                    token_outcomes_table.c.context_json,
                    token_outcomes_table.c.completed,
                )
                if row[0] in members.values() and row[4]
            ]
            observed.append((exc, members, holds, terminals))
            raise

    if lost not in ("intact", "missing_input"):
        _plant(monkeypatch, BatchReplicate, lose)
        monkeypatch.setattr(CollectorExecutor, "_execute_flush", observe)
    result = _run(
        tmp_path,
        rows,
        transforms=transforms,
        collectors=[collector],
        scopes=[{"name": "parts", "opener": "open", "closer": "collect", "policy": "require_all"}],
    )

    if lost == "missing_input":
        assert result.exit_code == 1, result.output
        assert _ids(tmp_path, "out") == [1] * 4 + [3] * 4
    elif lost == "intact":
        assert result.exit_code == 0, result.output
        assert _ids(tmp_path, "out") == [1] * 4
    else:
        assert removed == (["amount", "copy_index"] if lost == "both" else [lost])
        _assert_the_run_ended(tmp_path, result, rows=2)
        ((exc, members, holds, terminals),) = observed
        if lost == "both":
            assert isinstance(exc, AggregateDeclarationContractViolation)
        assert len(members) == len(holds) == len(terminals) == 2
        assert {hold[0]: hold[1] for hold in holds} == members
        assert all(hold[2] == "failed" and type(exc).__name__ in hold[3] for hold in holds)
        assert {terminal[0] for terminal in terminals} == set(members.values())
        for token_id, outcome, path, context_json, _completed in terminals:
            assert (outcome, path) == ("failure", "unrouted")
            assert json.loads(context_json)["token_id"] == token_id
        assert "open" not in _audit(tmp_path, node_states_table.c.status)


def test_a_batch_that_loses_a_field_ends_the_run_although_a_quarantined_row_lacked_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _plant(monkeypatch, BatchReplicate, lambda _position, row: _without(row, "amount"))
    rows = [{"id": 1, "amount": 1, "copies": 1}, {"id": 2, "copies": 0}, {"id": 3, "amount": 1, "copies": 1}]
    result = _run(tmp_path, rows, aggregations=_batch("batch_replicate", {"schema": _AMOUNT, "copies_field": "copies"}, "transform"))
    _assert_the_run_ended(tmp_path, result, rows=3)


def test_the_closing_lines_name_the_failed_row_and_its_step(tmp_path: Path) -> None:
    result = _run(tmp_path, _rows(), transforms=[_step("passthrough", {"schema": _AMOUNT})])
    assert "Run PARTIAL: 3 rows processed | \u27132 succeeded | \u27171 failed |" in result.stdout
    assert "Rows not completed (showing 1 of 1 transform failure)" in result.stdout
    assert "transform_promise_" in result.stdout


@pytest.mark.parametrize("failed_at", ["step", "batch"])
def test_a_resume_leaves_the_failed_rows_failed_and_does_not_ask_the_step_again(tmp_path: Path, failed_at: str) -> None:
    rows = [
        {**row, "score": float(row["id"])} for row in [*_rows(), {"id": 4, "amount": 1}, {"id": 5, "amount": 1}, {"id": 6, "amount": 1}]
    ]
    if failed_at == "step":
        pipeline: dict[str, Any] = {"transforms": [_step("passthrough", {"schema": _AMOUNT})]}
        bad, asked = [2], 6
    else:
        pipeline = {"aggregations": _batch("batch_rank", {"schema": _AMOUNT, "value_field": "score"}, "transform")}
        bad, asked = [1, 2, 3], 2
    settings = _write(tmp_path, rows, **pipeline)
    run_id = _die(tmp_path, settings, point="after_plan_cas", nth=1)
    assert len(_reasons(tmp_path)) == len(bad)

    resumed = runner.invoke(app, ["resume", run_id, "--settings", str(settings), "--execute"])

    assert resumed.exit_code == 1, resumed.output
    assert sorted(_ids(tmp_path, "bad")) == bad
    assert sorted(_ids(tmp_path, "out")) == [number for number in range(1, 7) if number not in bad]
    assert len(_reasons(tmp_path)) == len(bad)
    states = [node for node in _audit(tmp_path, node_states_table.c.node_id) if node.startswith(("transform_", "aggregation_"))]
    assert len(states) == asked
