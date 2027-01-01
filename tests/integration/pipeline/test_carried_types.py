"""Optional output fields on value-preserving routes."""

import csv
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from elspeth.core.dag.models import EdgeContractError
from tests.integration.pipeline import test_composer_runtime_agreement_fan_in_walk as walk
from tests.integration.pipeline._schema_checks import OBS, graph_error, schema, sink, source, transform

SOURCES = {"obs": OBS, "fix": schema("id: str", "qty: str"), "flex": schema("id: str", "qty: str?", mode="flexible")}
OPTIONAL_INT = schema("qty: int?", mode="flexible")


def pipeline(root, producer, consumer, *, batch=None, reject="discard"):
    def csv_sink(name, fields):
        return {"plugin": "csv", "on_write_failure": "discard", "options": {"path": str(root / f"{name}.csv"), "schema": fields}}

    step = transform(batch or "passthrough", end="q", error="good")
    if batch:
        step.update(trigger={"count": 2}, output_mode="transform")
        step["options"]["value_field"] = "qty"
    return {
        "sources": {"src": source(root, producer, reject=reject)},
        "sinks": {"good": csv_sink("good", OBS), "q": csv_sink("q", consumer)},
        "aggregations" if batch else "transforms": [step],
    }


def mismatch(error, name, expected, actual, *, required=False):
    assert isinstance(error, EdgeContractError), f"Expected {name} conflict at output, got {error!r}"
    assert error.component_type == "sink", error
    facts = error.compatibility_result
    assert len(facts.type_mismatches) == 1 and not facts.missing_fields and not facts.extra_fields, facts
    field, want, got = facts.type_mismatches[0]
    assert (field, got) == (name, actual), facts
    assert want == (expected if required else f"{expected} | None"), facts


def execute(root, data, *, wrong=False):
    """Independent CLI start and execution. A source rejection or batch failure is no evidence."""
    path = root / "pipeline.yaml"
    path.write_text(
        walk._dump(
            {
                **data,
                "landscape": {"url": f"sqlite:///{root}/audit.db"},
                "payload_store": {"base_path": str(root / "payloads")},
            }
        ),
        encoding="utf-8",
    )
    for action, args in (("validate", []), ("run", ["--execute"])):
        result = subprocess.run(
            [sys.executable, "-B", "-c", "from elspeth.cli import app; app()", action, "--settings", str(path), *args],
            cwd=root,
            capture_output=True,
            text=True,
        )
        output = " ".join((result.stdout + " " + result.stderr).split())
        if wrong and action == "run":
            assert result.returncode == 2, output
            with sqlite3.connect(f"file:{root / 'audit.db'}?mode=ro", uri=True) as db:
                failed = db.execute("select path,sink_name from token_outcomes where completed=1 and outcome='failure'").fetchall()
            assert failed == [("sink_discarded", "__discard__")] * (1 if "aggregations" in data else 2)
            target = Path(data["sinks"]["q"]["options"]["path"])
            assert not target.exists() or not target.read_bytes(), output
        else:
            assert result.returncode == 0, (action, output)
    assert not (root / "good.csv").exists(), output


@pytest.mark.parametrize("reject", ["discard", "q"])
@pytest.mark.parametrize("src,batch", [("obs", True), ("flex", True), ("fix", True), ("fix", False), ("flex", False)])
def test_optional_type_across_observed_step(tmp_path, src, batch, reject):
    """The declared output type can be checked independently of batch input validation."""
    data = pipeline(
        tmp_path,
        SOURCES[src],
        schema("count: str?", mode="flexible") if batch else OPTIONAL_INT,
        batch="batch_stats" if batch else None,
        reject=reject,
    )
    doc = walk._dump(data)
    assert "edge_field_type_incompatible" in {e.error_code for e in walk._composer(doc).errors}
    error = graph_error(doc)
    if batch:
        mismatch(error, "count", "str", "int")
    elif src == "fix":
        mismatch(error, "qty", "int", "str")
    else:
        assert error is None, error


@pytest.mark.parametrize("case", ["fix", "count", "mean", "int", "count_ok", "required", "missing", "empty", "present"])
def test_real(tmp_path, case):
    optional_source = case in {"missing", "empty", "present"}
    stats = case in {"count", "mean", "count_ok"}
    source = (
        SOURCES["flex" if optional_source else "fix"] if optional_source or case in {"fix", "required"} else schema("id: str", "qty: int")
    )
    field = {"count": "count", "count_ok": "count", "mean": "mean"}.get(case, "qty")
    expected = "str" if case in {"count", "mean"} else "int"
    consumer = schema(f"{field}: {expected}" + ("" if case == "required" else "?"), mode="flexible")
    data = pipeline(tmp_path, source, consumer, batch="batch_stats" if stats else None)
    text = {"missing": "id\nA\nB\n", "empty": "id,qty\nA,\nB,\n"}.get(case, "id,qty\nA,5\nB,7\n")
    (tmp_path / "in.csv").write_text(text, encoding="utf-8")
    error = graph_error(walk._dump(data))
    if case in {"fix", "count", "mean", "required"}:
        if error is None:
            execute(tmp_path, data, wrong=True)
            pytest.fail(f"Start admitted {field}. CLI validated, then the output rejected the type")
        mismatch(error, field, expected, {"count": "int", "mean": "float"}.get(case, "str"), required=case == "required")
        return
    assert error is None, error
    wrong = case in {"present", "empty"}
    execute(tmp_path, data, wrong=wrong)
    if not wrong:
        with (tmp_path / "q.csv").open(newline="", encoding="utf-8") as stream:
            rows = list(csv.DictReader(stream))
        if stats:
            assert [(r["count"], float(r["mean"])) for r in rows] == [("2", 6.0)]
        else:
            assert [(r["id"], r["qty"]) for r in rows] == ([("A", ""), ("B", "")] if optional_source else [("A", "5"), ("B", "7")])


@pytest.mark.parametrize("n,target", [(1, "str"), (2, "str"), (2, "float")])
def test_nullable_stamp(tmp_path, n, target):
    """The same guaranteed key may contain null or a float. Only the per-row result changes."""
    (tmp_path / "in.csv").write_text("id,qty\nA,5\n" + ("B,7\n" if n == 2 else ""), encoding="utf-8")
    consumer = schema(f"stdev: {target}?", mode="flexible")
    data = pipeline(tmp_path, schema("id: str", "qty: int"), consumer, batch="batch_distribution_profile")
    data["sinks"]["q"] = sink(tmp_path, "q", consumer)
    data["aggregations"][0]["trigger"] = {"count": n}
    error = graph_error(walk._dump(data))
    assert error is None, error
    wrong = n == 2 and target == "str"
    execute(tmp_path, data, wrong=wrong)
    out = tmp_path / "q.jsonl"
    if not wrong:
        (row,) = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
        assert row["count"] == n
        assert row["stdev"] == (None if n == 1 else pytest.approx(2**0.5))


@pytest.mark.parametrize("via", ["gate", "queue", "row_union", "coalesce", "forgiven"])
@pytest.mark.parametrize("target", ["int", "str"])
def test_carried(tmp_path, via, target):
    """Only the final output has a conflicting type. The unused gate branch stays observed."""
    fields = schema(f"id: {target}?", mode="flexible")
    tail = transform("passthrough", start="work", end="q")
    if via in {"row_union", "coalesce"}:
        data = yaml.safe_load(
            walk._row_union_pipeline(tmp_path, source_schema=walk._FIXED_ID, arm_a=walk._PASSTHROUGH_ARM, consumer_schema=OBS)
        )
        if via == "coalesce":
            union = data.pop("row_unions")[0]
            data["coalesce"] = [{"name": union["on_success"], "branches": union["branches"], "policy": "require_all", "merge": "union"}]
        data["transforms"][0]["on_success"] = "q"
    elif via == "queue":
        data = yaml.safe_load(
            walk._queue_pipeline(tmp_path, right_schema=walk._FIXED_ID, consumer={**tail, "on_success": "out"}, sink_schema=fields)
        )
    elif via == "gate":
        data = {
            "sources": {"src": walk._source(tmp_path, "src", "rows", walk._FIXED_ID)},
            "gates": [
                {"name": "route", "input": "rows", "condition": "True", "on_error": "discard", "routes": {"true": "work", "false": "out"}}
            ],
            "transforms": [tail],
            "sinks": {"out": walk._sink(tmp_path)},
        }
    else:
        tail["options"]["schema"] = schema("tag: str", mode="flexible")
        data = {
            "sources": {"src": walk._source(tmp_path, "src", "work", schema("id: int", "tag: str"))},
            "transforms": [tail],
            "sinks": {},
        }
    if via != "queue":
        data["sinks"]["q"] = sink(tmp_path, "q", fields)
    error = graph_error(walk._dump(data))
    if target == "int":
        assert error is None, error
    else:
        mismatch(error, "id", "str", "int")


@pytest.mark.parametrize("mixed", [False, True])
def test_required_nullable_key(tmp_path, mixed):
    nullable = schema({"name": "id", "field_type": "int", "required": True, "nullable": True})
    data = yaml.safe_load(
        walk._queue_pipeline(
            tmp_path,
            right_schema=nullable,
            consumer=transform("passthrough", end="out"),
            sink_schema=schema("id: str?", mode="flexible"),
        )
    )
    if not mixed:
        del data["queues"]
        del data["sources"]["left"]
    error = graph_error(walk._dump(data))
    assert error is None, error


@pytest.mark.parametrize("guaranteed", [False, True])
def test_observed_csv(tmp_path, guaranteed):
    producer = {"mode": "observed", "guaranteed_fields": ["qty"]} if guaranteed else OBS
    data = pipeline(tmp_path, producer, OPTIONAL_INT)
    error = graph_error(walk._dump(data))
    if guaranteed:
        mismatch(error, "qty", "int", "str")
    else:
        assert error is None, error


def test_direct_typed_edge(tmp_path):
    """Existing declared-pair check remains strict even with an optional consumer."""
    data = pipeline(tmp_path, SOURCES["fix"], OPTIONAL_INT)
    del data["transforms"], data["sinks"]["good"]
    data["sources"]["src"]["on_success"] = "q"
    error = graph_error(walk._dump(data))
    assert isinstance(error, EdgeContractError), error
    assert any(field == "qty" for field, _, _ in error.compatibility_result.type_mismatches), error
