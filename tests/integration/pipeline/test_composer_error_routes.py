"""Compare Composer and the runtime on success and failure routes into CSV sinks."""

import csv
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from elspeth.cli import bootstrap_and_run
from elspeth.contracts import RunStatus
from elspeth.web.composer.yaml_importer import composition_state_from_runtime_yaml
from tests.integration.pipeline.test_composer_runtime_agreement_fan_in_walk import (
    _ADDS_BONUS,
    _FIXED_ID,
    _composer,
    _dump,
    _row_union_pipeline,
    _runtime_refusal,
)

_TEXT = {"mode": "fixed", "fields": ["id: str", "qty: str", "price: str"]}
_OBSERVED = {"mode": "observed"}
_NUMBER = {"mode": "flexible", "fields": ["qty: int?"]}
_CONVERT = {
    "name": "convert",
    "plugin": "type_coerce",
    "input": "rows",
    "on_success": "good",
    "on_error": "quarantine",
    "options": {"schema": _OBSERVED, "conversions": [{"field": "qty", "to": "int"}, {"field": "price", "to": "int"}]},
}
_GATE = {
    "name": "route",
    "input": "rows",
    "condition": "row['id'] == 'A'",
    "routes": {"true": "good", "false": "good"},
    "on_error": "quarantine",
}


def _pipeline(tmp_path: Path, quarantine: dict[str, Any], **steps: Any) -> dict[str, Any]:
    def sink(name: str, schema: dict[str, Any]) -> dict[str, Any]:
        return {"plugin": "csv", "on_write_failure": "discard", "options": {"path": str(tmp_path / f"{name}.csv"), "schema": schema}}

    source = {
        "plugin": "csv",
        "on_success": "rows" if steps else "good",
        "options": {"path": str(tmp_path / "in.csv"), "schema": _TEXT, "on_validation_failure": "discard" if steps else "quarantine"},
    }
    return {"sources": {"src": source}, "sinks": {"good": sink("good", _OBSERVED), "quarantine": sink("quarantine", quarantine)}, **steps}


def test_failed_conversion_writes_the_unchanged_row_in_input_order(tmp_path: Path) -> None:
    # qty converts before price fails. Even that first conversion must be absent.
    (tmp_path / "in.csv").write_text("id,qty,price\nA,007,oops\nB,002,003\n")
    pipeline = _pipeline(tmp_path, _TEXT, transforms=[_CONVERT])
    preview = _composer(_dump(pipeline))
    assert preview.is_valid, preview.errors
    settings = tmp_path / "settings.yaml"
    pipeline["landscape"] = {"url": f"sqlite:///{tmp_path}/audit.db"}
    pipeline["payload_store"] = {"base_path": str(tmp_path / "payloads")}
    settings.write_text(_dump(pipeline))
    # The embedded runner builds and validates the graph before executing it.
    with ThreadPoolExecutor(max_workers=1) as worker:
        result = worker.submit(bootstrap_and_run, settings).result()
    assert result.status == RunStatus.COMPLETED_WITH_FAILURES
    assert (tmp_path / "quarantine.csv").read_text().splitlines() == ["id,qty,price", "A,007,oops"]
    with (tmp_path / "good.csv").open(newline="") as good:
        assert list(csv.DictReader(good)) == [{"id": "B", "qty": "2", "price": "3"}]


@pytest.mark.parametrize(
    ("schema", "steps"),
    [
        pytest.param(_NUMBER, {}, id="source-validation"),
        pytest.param(_TEXT, {"gates": [_GATE]}, id="gate-error"),
        pytest.param(_TEXT, {"transforms": [_CONVERT]}, id="locked-extras"),
        pytest.param(
            {"mode": "flexible", "fields": ["count: str?"]},
            {
                "aggregations": [
                    {
                        "name": "totals",
                        "plugin": "batch_stats",
                        "input": "rows",
                        "on_success": "good",
                        "on_error": "quarantine",
                        "trigger": {"count": 2},
                        "output_mode": "transform",
                        "options": {"schema": _OBSERVED, "value_field": "qty"},
                    }
                ]
            },
            id="aggregation-error",
        ),
    ],
)
def test_divert_checks_the_input_row(tmp_path: Path, schema: dict[str, Any], steps: dict[str, Any]) -> None:
    data = _pipeline(tmp_path, schema, **steps)
    if "aggregations" in steps:
        data["sources"]["src"]["options"]["schema"] = {"mode": "fixed", "fields": ["id: str", "qty: int", "price: str"]}
    pipeline = _dump(data)
    assert _runtime_refusal(pipeline) is None
    result = _composer(pipeline)
    assert result.is_valid, result.errors


@pytest.mark.parametrize(
    ("schema", "steps", "code"),
    [
        (_NUMBER, {"gates": [_GATE]}, "edge_field_type_incompatible"),
        ({"mode": "fixed", "fields": ["id: str"]}, {"transforms": [_CONVERT]}, "sink_locked_extras"),
    ],
)
def test_divert_rejects_incompatible_input(tmp_path: Path, schema: dict[str, Any], steps: dict[str, Any], code: str) -> None:
    document = _dump(_pipeline(tmp_path, schema, **steps))
    assert _runtime_refusal(document) is not None
    assert [e.error_code for e in _composer(document).errors] == [code]


def test_gate_error_does_not_forward_row_union_extras(tmp_path: Path) -> None:
    pipeline = yaml.safe_load(_row_union_pipeline(tmp_path, source_schema=_OBSERVED, arm_a=_ADDS_BONUS, consumer_schema=_OBSERVED))
    pipeline["transforms"] = [step for step in pipeline["transforms"] if step["name"] != "tail"]
    pipeline["gates"].append({**_GATE, "input": "unioned", "routes": {"true": "out", "false": "out"}})
    pipeline["sinks"]["quarantine"] = {
        "plugin": "csv",
        "on_write_failure": "discard",
        "options": {"path": str(tmp_path / "quarantine.csv"), "schema": _FIXED_ID},
    }
    document = _dump(pipeline)
    assert _runtime_refusal(document) is None
    preview = _composer(document)
    assert preview.is_valid, preview.errors


def test_divert_still_checks_required_names(tmp_path: Path) -> None:
    pipeline = _dump(_pipeline(tmp_path, {"mode": "observed", "required_fields": ["absent"]}, transforms=[_CONVERT]))
    refusal = _runtime_refusal(pipeline)
    assert refusal is not None and "requires fields ['absent']" in refusal
    assert [error.error_code for error in _composer(pipeline).errors] == ["sink_contract_violation"]


@pytest.mark.parametrize("route", ["success", "transform-both", "gate-both", "through-gate"])
def test_success_type_conflict_survives_a_shared_destination(tmp_path: Path, route: str) -> None:
    # A transform registers success first. A gate registers on_error before its routes.
    routes = {"true": "quarantine", "false": "good"}
    if route == "gate-both":
        pipeline = _pipeline(tmp_path, _NUMBER, gates=[{**_GATE, "routes": routes}])
    elif route == "through-gate":
        pipeline = _pipeline(
            tmp_path,
            _TEXT,
            transforms=[{**_CONVERT, "on_success": "routed"}],
            gates=[{**_GATE, "input": "routed", "routes": routes, "on_error": "discard"}],
        )
    else:
        step = {**_CONVERT, "on_success": "quarantine", "on_error": "good" if route == "success" else "quarantine"}
        pipeline = _pipeline(tmp_path, _TEXT, transforms=[step])
        if route == "transform-both":
            del pipeline["sinks"]["good"]
    document = _dump(pipeline)
    refusal = _runtime_refusal(document)
    assert refusal is not None and "qty" in refusal
    state = composition_state_from_runtime_yaml(document)
    for nodes in (state.nodes, tuple(reversed(state.nodes))):
        result = replace(state, nodes=nodes).validate()
        assert [(e.component, e.error_code) for e in result.errors] == [("output:quarantine", "edge_field_type_incompatible")]
