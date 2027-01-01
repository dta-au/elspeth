"""The payload on each route determines the output contract."""

import json
from dataclasses import replace

import pytest
from sqlalchemy import select

from elspeth.core.dag.models import EdgeContractError
from elspeth.core.landscape.schema import token_outcomes_table
from elspeth.web.composer.yaml_importer import composition_state_from_runtime_yaml
from tests.integration.pipeline import test_evidence_limit as recovery
from tests.integration.pipeline._schema_checks import OBS, execute, judge, schema, sink, source, transform
from tests.integration.pipeline.test_composer_runtime_agreement_fan_in_walk import _dump

TEXT = schema("name: str", "score: str")


def conversion():
    return transform("type_coerce", error="errs", conversions=[{"field": "score", "to": "int"}])


def route(tmp_path, step, required):
    return {
        "sources": {"src": source(tmp_path, TEXT)},
        "transforms": [step],
        "sinks": {"main": sink(tmp_path, "main"), "errs": sink(tmp_path, "errs", required)},
    }


@pytest.mark.parametrize(
    "case,required,missing",
    [
        ("fits", TEXT, None),
        ("extra", schema("name: str"), "score"),
        ("type", schema("name: str", "score: int"), "score"),
        ("adds", schema("name: str", "x: any", mode="flexible"), "x"),
        ("drops", schema("name: str", "score: str", mode="flexible"), None),
        ("shared", schema("name: str", "score: int"), "score"),
        ("gate", schema("score: int?", mode="flexible"), "score"),
        ("gate-fits", TEXT, None),
        ("batch", schema("count: int", mode="flexible"), "count"),
        ("batch-fits", TEXT, None),
    ],
)
def test_error_route(tmp_path, case, required, missing):
    data = route(tmp_path, conversion(), required)
    if case == "adds":
        data["transforms"] = [
            transform(
                "value_transform",
                error="errs",
                operations=[
                    {"target": "n", "expression": "row['score'] * 2 + row['name'] * 1"},
                    {"target": "x", "expression": "row['score'] / 2"},
                ],
            )
        ]
    if case == "drops":
        data["transforms"] = [transform("field_mapper", error="errs", mapping={"name": "name"}, select_only=True)]
    if case == "shared":
        data["transforms"][0]["on_success"] = "errs"
        del data["sinks"]["main"]
    if case in ("gate", "gate-fits"):
        del data["transforms"]
        data["gates"] = [
            {
                "name": "g",
                "input": "rows",
                "condition": "row['name']=='b'",
                "routes": {"true": "main", "false": "main"},
                "on_error": "errs",
            }
        ]
    if case in ("batch", "batch-fits"):
        del data["transforms"]
        data["sources"]["src"]["options"]["schema"] = schema("name: str", "score: int")
        data["aggregations"] = [
            dict(transform("batch_stats", error="errs", value_field="score"), trigger={"count": 2}, output_mode="transform")
        ]
        if case == "batch-fits":
            data["sinks"]["errs"]["options"]["schema"] = schema("name: str", "score: int")
    code = {
        "extra": "sink_locked_extras",
        "type": "edge_field_type_incompatible",
        "shared": "edge_field_type_incompatible",
        "gate": "edge_field_type_incompatible",
    }.get(case, "sink_contract_violation")
    error = judge(data, code if missing else None)
    if missing:
        assert isinstance(error, EdgeContractError)
        facts = error.compatibility_result
        assert {missing} == set(facts.missing_fields) | set(facts.extra_fields) | {name for name, _, _ in facts.type_mismatches}


def test_error_route_distinct_paths(tmp_path):
    step = transform("field_mapper", end="errs", error="errs", mapping={"name": "title"}, select_only=True)
    data = route(tmp_path, step, {"mode": "observed", "required_fields": ["name", "title"]})
    del data["sinks"]["main"]
    state = composition_state_from_runtime_yaml(_dump(data))
    contracts = state.validate().edge_contracts
    misses = [tuple(c.missing_fields) for c in contracts if c.to_id == "output:errs"]
    assert sorted(misses) == [("name",), ("title",)], contracts


@pytest.mark.parametrize("case", ["convert", "mapper"])
def test_error_route_delivery(tmp_path, case):
    (tmp_path / "in.csv").write_text("name,score\na,1\nb,xx\nc,3\n")
    step = conversion() if case == "convert" else transform("field_mapper", error="errs", mapping={"name.first": "first"}, select_only=True)
    data = route(tmp_path, step, TEXT)
    judge(data)
    results = execute(tmp_path, data)
    payloads = [json.loads(line) for line in (tmp_path / "errs.jsonl").read_text().splitlines()]
    expected = [{"name": "b", "score": "xx"}]
    if case == "mapper":
        expected = [{"name": "a", "score": "1"}, *expected, {"name": "c", "score": "3"}]
    assert payloads == expected
    assert results.count(("failure", "on_error_routed", "errs")) == len(expected)
    assert len(results) == 3


def test_error_route_recovered_batch(tmp_path, monkeypatch):
    batch = recovery._RejectedBatch()
    destination = recovery.CollectSink("quarantine")
    env = recovery._pipeline(tmp_path, batch, error_sink=destination)
    recovery._crash_sequence(recovery._VERDICT_WINDOWS[0].values[0], 1, monkeypatch)
    with pytest.raises(RuntimeError) as crash:
        env["orchestrator"].run(env["config"], graph=env["graph"], payload_store=env["payload_store"])
    assert crash.value.args == ("injected crash",)
    result = recovery._resume(env, recovery._run_id(env["db"]))
    assert batch.batch_calls == 1 and result.rows_routed_failure == 3
    assert destination.results == recovery._ROWS and not env["output_sink"].results
    t = token_outcomes_table.c
    with env["db"].connection() as conn:
        assert (
            conn.execute(select(t.outcome, t.path, t.sink_name).where(t.completed.is_(True))).all()
            == [("failure", "on_error_routed", "quarantine")] * 3
        )


@pytest.mark.parametrize("case", ["source", "live", "fallback", "enriched", "upstream", "unknown", "shared"])
def test_implicit_route(tmp_path, case):
    needed = "zz"
    primary = OBS
    if case in ("source", "live"):
        data = {
            "sources": {"src": source(tmp_path, schema("id: str"), "main", "q" if case == "source" else "discard")},
            "sinks": {
                "main": sink(tmp_path, "main"),
                "q": sink(tmp_path, "q", {"mode": "observed", "required_fields": [needed]}),
            },
        }
        if case == "live":
            del data["sinks"]["main"]
            data["sources"]["src"]["on_success"] = "q"
        judge(data, "sink_contract_violation" if case == "live" else None)
        return
    if case != "unknown":
        primary = schema("id: str", mode="fixed" if case == "fallback" else "flexible")
    if case == "enriched":
        needed = "__diverted_from"
    if case == "upstream":
        needed = "score"
    src = schema("id: str", "score: str") if case == "upstream" else schema("id: str")
    if case == "unknown":
        src = OBS
    data = {
        "sources": {"src": source(tmp_path, src, "main")},
        "sinks": {
            "main": sink(tmp_path, "main", primary, "q"),
            "q": sink(tmp_path, "q", {"mode": "observed", "required_fields": [needed]}),
        },
    }
    if case == "shared":
        data["sources"]["src"]["on_success"] = "rows"
        data["gates"] = [
            {
                "name": "g",
                "input": "rows",
                "condition": "row['id']=='b'",
                "routes": {"true": "main", "false": "q"},
                "on_error": "discard",
            }
        ]
    judge(data, "sink_contract_violation" if case in ("fallback", "shared") else None)


@pytest.mark.parametrize("present", [True, False])
def test_implicit_route_source_reject(tmp_path, present):
    (tmp_path / "in.csv").write_text("id,zz\n1,here\n" if present else "id\nwrong\n")
    data = {
        "sources": {"src": source(tmp_path, schema("id: int"), "main", "q")},
        "sinks": {"main": sink(tmp_path, "main"), "q": sink(tmp_path, "q", {"mode": "observed", "required_fields": ["zz"]})},
    }
    judge(data)
    outcomes = execute(tmp_path, data)
    if present:
        assert outcomes == [("failure", "quarantined_at_source", "q")]
        assert json.loads((tmp_path / "q.jsonl").read_text())["zz"] == "here"
    else:
        assert len(outcomes) == 1 and outcomes[0][1] == "sink_discarded"


def test_fallback_primary_refusal(tmp_path):
    (tmp_path / "in.csv").write_text("id,zz\n1,here\n")
    primary = sink(tmp_path, "main", schema("id: str"), "backup")
    backup = sink(tmp_path, "backup", schema("zz: str"))
    data = {"sources": {"src": source(tmp_path, OBS, "main")}, "sinks": {"main": primary, "backup": backup}}
    judge(data)
    outcomes = execute(tmp_path, data)
    assert outcomes == [("transient", "sink_fallback_to_failsink", "backup")]
    payload = json.loads((tmp_path / "backup.jsonl").read_text())
    assert payload["zz"] == "here" and payload["id"] == "1" and payload["__diverted_from"] == "main"
    assert {"__diversion_reason", "__diversion_timestamp"} <= payload.keys()


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("observed", [False, True])
def test_error_route_demand_order(tmp_path, reverse, observed):
    # Both miss sets are emitted by the product. Reorder only the validation ledger.
    from elspeth.web.composer.source_demand import _unsatisfied_edge_misses, backtraced_source_demand

    step = transform("field_mapper", end="errs", error="errs", mapping={"name": "title"}, select_only=True)
    data = route(tmp_path, step, {"mode": "observed", "required_fields": ["name", "title"]})
    del data["sinks"]["main"]
    if observed:
        data["sources"]["src"]["options"]["schema"] = {"mode": "observed", "guaranteed_fields": ["name"]}
    state = composition_state_from_runtime_yaml(_dump(data))
    validation = state.validate()
    contracts = validation.edge_contracts
    assert sorted(tuple(c.missing_fields) for c in contracts if c.to_id == "output:errs") == [("name",), ("title",)], (
        "route evidence already missing before demand analysis",
        contracts,
    )
    if reverse:
        validation = replace(validation, edge_contracts=tuple(reversed(contracts)))
    misses = _unsatisfied_edge_misses(validation)
    assert frozenset().union(*misses.values()) == {"name", "title"}, ("demand lost route evidence", misses)
    # Only the input leg can acquire title by stamping the source. The mapper
    # still drops name on its success leg. A fixed source cannot be stamped.
    assert backtraced_source_demand(state, "src", validation=validation) == (("title",) if observed else ())


@pytest.mark.parametrize("arm", ["source", "error", "live", "optional"])
def test_fallback_accepts_a_name_possible_on_one_input(tmp_path, arm):
    fields = schema("name: str", "score: str?") if arm == "optional" else TEXT
    data = route(
        tmp_path, transform("field_mapper", mapping={"name": "title"}, select_only=True), {"mode": "observed", "required_fields": ["score"]}
    )
    data["sources"]["src"]["options"]["schema"] = fields
    data["sinks"]["main"]["on_write_failure"] = "errs"
    if arm == "source":
        data["sources"]["src"]["options"]["on_validation_failure"] = "main"
    elif arm == "error":
        data["transforms"][0]["on_error"] = "main"
    else:
        data.pop("transforms")
        data["sources"]["src"]["on_success"] = "main"
    judge(data)


@pytest.mark.parametrize(
    "schema_in",
    [schema("name: str", "score: str?"), schema("name: str", {"name": "score", "field_type": "str", "required": True, "nullable": True})],
)
def test_uncertain_value_on_error(tmp_path, schema_in):
    data = route(tmp_path, transform("passthrough", error="errs"), schema("score: int?", mode="flexible"))
    data["sources"]["src"]["options"]["schema"] = schema_in
    judge(data)


def test_parallel_gate_routes_keep_their_own_demand(tmp_path):
    from elspeth.web.composer.source_demand import _unsatisfied_edge_misses

    data = {
        "sources": {"src": source(tmp_path, {"mode": "observed", "guaranteed_fields": ["id"]})},
        "gates": [
            {"name": "g", "condition": "row['id']=='x'", "input": "rows", "routes": {"true": "out", "false": "out"}, "on_error": "out"}
        ],
        "sinks": {"out": sink(tmp_path, "out", {"mode": "observed", "required_fields": ["title"]})},
    }
    validation = composition_state_from_runtime_yaml(_dump(data)).validate()
    assert list(_unsatisfied_edge_misses(validation).values()) == [frozenset({"title"})] * 2
    assert all("diverted_by" not in edge.to_dict() for edge in validation.edge_contracts)
