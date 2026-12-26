"""A gate downstream of a barrier sends rows on to a step or to an output.

A merged row that has left its outermost coalesce still names that coalesce.
Each case runs a whole pipeline over rows that take different routes of the
gate, and compares every output row with its content and with the nodes the
audit record says it went through.
"""

from __future__ import annotations

import json
import threading
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import func, select

from elspeth.contracts.errors import GracefulShutdownError, OrchestrationInvariantError
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.core.dag.models import GraphValidationError
from elspeth.core.landscape.schema import coalesce_effects_table, node_states_table, token_outcomes_table, token_work_items_table
from elspeth.engine.coalesce_executor import CoalesceExecutor, CoalesceOutcome
from elspeth.plugins.infrastructure.results import TransformResult
from elspeth.plugins.transforms.value_transform import ValueTransform
from tests.fixtures.generation import completion
from tests.integration.core.dag.test_nested_fork_coalesce import _build_and_run
from tests.integration.pipeline import test_nested_loss_stop_and_crash as harness
from tests.integration.pipeline.test_nested_loss_stop_and_crash import _HEAD, _mark
from tests.integration.pipeline.test_stop_probe_sweep import _resume, _run, _signature, _status

_DOCS = [{"id": number, "value": number * 10, "items": [number, 5]} for number in (1, 2, 3)]
_SOURCE = _HEAD.partition("gates:")[0]


def _fork(name: str, reads: str, *branches: str) -> str:
    return f"""
  - name: {name}
    input: {reads}
    condition: "True"
    on_error: discard
    routes: {{{{"true": fork, "false": discard}}}}
    fork_to: [{", ".join(branches)}]"""


def _gate(name: str, reads: str, condition: str, **routes: str) -> str:
    targets = ", ".join(f'"{label}": {target}' for label, target in routes.items())
    return f"""
  - name: {name}
    input: {reads}
    condition: "{condition}"
    on_error: discard
    routes: {{{{{targets}}}}}"""


def _join(name: str, branches: str, merge: str = "nested") -> str:
    return f"""
  - name: {name}
    branches: {{{{{branches}}}}}
    policy: require_all
    merge: {merge}"""


_SPLIT = _fork("split", "fork_input", "a", "b")
_AB = "a: a, b: b"
_LAST = _mark("last", "chosen", "out", "done")
_SCOPE = """
collectors:
  - name: total
    plugin: batch_stats
    input: pages
    on_success: totalled
    options:
      value_field: item
      schema: {{mode: observed}}
scopes:
  - name: items_of_a_row
    opener: explode
    closer: total
    policy: require_all"""


def _explode(reads: str, writes: str) -> str:
    return f"""
  - name: explode
    plugin: json_explode
    input: {reads}
    on_success: {writes}
    on_error: discard
    options:
      array_field: items
      output_field: item
      schema: {{{{mode: observed}}}}"""


_ONE_SIDE = (
    "gates:"
    + _SPLIT
    + _gate("choose", "joined", "row['a']['id'] == 1", true="chosen", false="out")
    + "\ntransforms:"
    + _LAST
    + "\ncoalesce:"
    + _join("joined", _AB)
)
_TOPOLOGIES = {
    "one-side": _ONE_SIDE,
    "both-sides-of-a-union-merge": (
        "gates:"
        + _SPLIT
        + _gate("choose", "joined", "row['id'] == 1", true="chosen", false="other")
        + "\ntransforms:"
        + _LAST
        + _mark("second", "other", "out", "done")
        + "\ncoalesce:"
        + _join("joined", _AB, merge="union")
    ),
    "named-routes-to-an-earlier-and-a-later-step": (
        "gates:"
        + _SPLIT
        + _gate("choose", "joined", "'near' if row['a']['id'] == 1 else 'far'", near="chosen", far="other")
        + _gate("pass_on", "passed", "True", true="last_in", false="discard")
        + "\ntransforms:"
        + _mark("near", "chosen", "passed", "done")
        + _mark("near_end", "last_in", "out", "done")
        + _mark("far", "other", "out", "done")
        + "\ncoalesce:"
        + _join("joined", _AB)
    ),
    "a-step-between": (
        "gates:"
        + _SPLIT
        + _gate("choose", "marked", "row['a']['id'] == 1", true="chosen", false="out")
        + "\ntransforms:"
        + _mark("mark", "joined", "marked", "done")
        + _LAST
        + "\ncoalesce:"
        + _join("joined", _AB)
    ),
    "gate-step-gate": (
        "gates:"
        + _SPLIT
        + _gate("screen", "joined", "row['a']['id'] < 3", true="screened", false="out")
        + _gate("choose", "marked", "row['a']['id'] == 1", true="chosen", false="out")
        + "\ntransforms:"
        + _mark("mark", "screened", "marked", "done")
        + _LAST
        + "\ncoalesce:"
        + _join("joined", _AB)
    ),
    "after-the-outer-of-two-joins": (
        "gates:"
        + _SPLIT
        + _fork("split_again", "a", "a1", "a2")
        + _gate("choose", "joined", "row['b']['id'] == 1", true="chosen", false="out")
        + "\ntransforms:"
        + _LAST
        + "\ncoalesce:"
        + _join("inner", "a1: a1, a2: a2")
        + _join("joined", "a: inner, b: b")
    ),
    "after-the-inner-of-two-joins": (
        "gates:"
        + _SPLIT
        + _fork("split_again", "a", "a1", "a2")
        + _gate("choose", "inner", "True", true="chosen", false="discard")
        + "\ntransforms:"
        + _mark("mark", "a1", "a1_done", "done")
        + _mark("last", "chosen", "a_done", "done")
        + "\ncoalesce:"
        + _join("inner", "a1: a1_done, a2: a2")
        + _join("joined", "a: a_done, b: b")
        + "\n    on_success: out"
    ),
    # The route of the gate in branch a is the join's own input: its jump lands on the join itself.
    "a-branch-gate-that-routes-into-the-join": (
        "gates:"
        + _SPLIT
        + _gate("keep", "a", "True", true="a_kept", false="discard")
        + _gate("choose", "joined", "row['a']['id'] == 1", true="chosen", false="out")
        + "\ntransforms:"
        + _LAST
        + "\ncoalesce:"
        + _join("joined", "a: a_kept, b: b")
    ),
    "after-a-row-union": (
        "gates:"
        + _SPLIT
        + _gate("choose", "released", "row['id'] == 1", true="chosen", false="out")
        + "\ntransforms:"
        + _LAST
        + """
row_unions:
  - name: both
    branches: {{a: a, b: b}}
    on_success: released"""
    ),
    "in-a-collector-scope": (
        "gates:"
        + _fork("split", "page", "a", "b")
        + _gate("choose", "joined", "row['id'] > 0", true="chosen", false="discard")
        + "\ntransforms:"
        + _explode("fork_input", "page")
        + _mark("last", "chosen", "pages", "done")
        + _mark("end", "totalled", "out", "done")
        + "\ncoalesce:"
        + _join("joined", _AB, merge="union")
        + _SCOPE
    ),
}


def _row(number: int) -> dict[str, Any]:
    return dict(_DOCS[number - 1])


def _joined(number: int, *marks: str) -> dict[str, Any]:
    return {"a": _row(number), "b": _row(number)} | dict.fromkeys(marks, "done")


_BOTH = ("gate_choose", "transform_last", "sink_out")
_TO_OUTPUT = ("gate_choose", "sink_out")
# The output rows, and the nodes that the rows with a place in the output went through.
_EXPECTED: dict[str, tuple[list[dict[str, Any]], list[tuple[str, ...]]]] = {
    "one-side": ([_joined(1, "last"), _joined(2), _joined(3)], [_BOTH, _TO_OUTPUT, _TO_OUTPUT]),
    "both-sides-of-a-union-merge": (
        [_row(1) | {"last": "done"}, _row(2) | {"second": "done"}, _row(3) | {"second": "done"}],
        [_BOTH, ("gate_choose", "transform_second", "sink_out"), ("gate_choose", "transform_second", "sink_out")],
    ),
    "named-routes-to-an-earlier-and-a-later-step": (
        [_joined(1, "near", "near_end"), _joined(2, "far"), _joined(3, "far")],
        [
            ("gate_choose", "transform_near", "gate_pass_on", "transform_near_end", "sink_out"),
            ("gate_choose", "transform_far", "sink_out"),
            ("gate_choose", "transform_far", "sink_out"),
        ],
    ),
    "a-step-between": (
        [_joined(1, "mark", "last"), _joined(2, "mark"), _joined(3, "mark")],
        [("transform_mark", *_BOTH), ("transform_mark", *_TO_OUTPUT), ("transform_mark", *_TO_OUTPUT)],
    ),
    "gate-step-gate": (
        [_joined(1, "mark", "last"), _joined(2, "mark"), _joined(3)],
        [
            ("gate_screen", "transform_mark", *_BOTH),
            ("gate_screen", "transform_mark", *_TO_OUTPUT),
            ("gate_screen", "sink_out"),
        ],
    ),
    "after-the-outer-of-two-joins": (
        [
            {"a": {"a1": _row(1), "a2": _row(1)}, "b": _row(1), "last": "done"},
            {"a": {"a1": _row(2), "a2": _row(2)}, "b": _row(2)},
            {"a": {"a1": _row(3), "a2": _row(3)}, "b": _row(3)},
        ],
        [_BOTH, _TO_OUTPUT, _TO_OUTPUT],
    ),
    "after-the-inner-of-two-joins": (
        [{"a": {"a1": _row(n) | {"mark": "done"}, "a2": _row(n), "last": "done"}, "b": _row(n)} for n in (1, 2, 3)],
        [("sink_out",)] * 3,
    ),
    "a-branch-gate-that-routes-into-the-join": ([_joined(1, "last"), _joined(2), _joined(3)], [_BOTH, _TO_OUTPUT, _TO_OUTPUT]),
    "after-a-row-union": (
        [_row(1) | {"last": "done"}] * 2 + [_row(2)] * 2 + [_row(3)] * 2,
        [("row_union_both", *_BOTH)] * 2 + [("row_union_both", *_TO_OUTPUT)] * 4,
    ),
    "in-a-collector-scope": (
        [{"count": 2, "sum": n + 5, "mean": (n + 5) / 2, "batch_size": 2, "end": "done"} for n in (1, 2, 3)],
        [("transform_end", "sink_out")] * 3,
    ),
}


def _build(monkeypatch: pytest.MonkeyPatch, root: Path, topology: str) -> dict[str, Any]:
    monkeypatch.setitem(harness._SHAPES, "gate-after-a-join", (_SOURCE + topology, lambda *_: False))
    return harness._build(root, "gate-after-a-join", docs=_DOCS)


def _output(root: Path) -> list[dict[str, Any]]:
    return _in_order([json.loads(line) for line in (root / "out.jsonl").read_text().splitlines()])


def _in_order(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda row: json.dumps(row, sort_keys=True))


def _ways(env: dict[str, Any]) -> Counter[tuple[str, ...]]:
    """The completed node states of each row that reached the output, in the order they were recorded."""
    states, outcomes = node_states_table.c, token_outcomes_table.c
    with env["db"].connection() as conn:
        written = conn.execute(select(outcomes.token_id).where(outcomes.completed == 1, outcomes.sink_name == "out")).scalars().all()
        ways: Counter[tuple[str, ...]] = Counter()
        for token_id in written:
            recorded = conn.execute(
                select(states.node_id, states.status).where(states.token_id == token_id).order_by(states.started_at, states.step_index)
            ).all()
            assert {status for _node, status in recorded} == {"completed"}
            ways[tuple(node.rpartition("_")[0].removeprefix("config_") for node, _status in recorded)] += 1
    return ways


def _tokens_without_exactly_one_terminal_outcome(env: dict[str, Any]) -> list[tuple[str, int]]:
    work, outcomes = token_work_items_table.c, token_outcomes_table.c
    with env["db"].connection() as conn:
        counts = conn.execute(
            select(work.token_id, func.count(func.distinct(outcomes.outcome_id)))
            .select_from(token_work_items_table)
            .outerjoin(token_outcomes_table, (outcomes.token_id == work.token_id) & (outcomes.completed == 1))
            .group_by(work.token_id)
        ).all()
    assert counts
    return [(token_id, count) for token_id, count in counts if count != 1]


@pytest.mark.parametrize("shape", _TOPOLOGIES)
def test_a_gate_after_a_barrier_sends_rows_to_a_step_or_to_an_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str) -> None:
    rows, ways = _EXPECTED[shape]
    env = _build(monkeypatch, tmp_path, _TOPOLOGIES[shape])

    _run(env, threading.Event())

    assert _status(env) == "completed"
    assert _output(tmp_path) == _in_order(rows)
    assert _ways(env) == Counter(ways)
    assert _tokens_without_exactly_one_terminal_outcome(env) == []


class _StepFault(RuntimeError):
    """An ordinary plugin fault in the step after the gate."""


@pytest.mark.parametrize("cut", ["stop-after-the-merge", "fault-in-the-step"])
def test_a_run_cut_between_the_join_and_the_step_resumes_to_the_uncut_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    control = _build(monkeypatch, tmp_path / "control", _ONE_SIDE)
    _run(control, threading.Event())
    assert _status(control) == "completed"

    env = _build(monkeypatch, tmp_path / "cut", _ONE_SIDE)
    stop = threading.Event()
    accept, process = CoalesceExecutor.accept, ValueTransform.process
    cuts: list[str] = []

    def stop_once_a_row_is_merged(self: CoalesceExecutor, *args: Any, **arguments: Any) -> CoalesceOutcome:
        outcome = accept(self, *args, **arguments)
        if outcome.merged_token is not None:
            cuts.append(cut)
            stop.set()
        return outcome

    def fail_once(self: ValueTransform, row: PipelineRow, ctx: PluginContext) -> TransformResult:
        if not cuts:
            cuts.append(cut)
            raise _StepFault("in the step after the gate")
        return process(self, row, ctx)

    with monkeypatch.context() as patch:
        if cut == "stop-after-the-merge":
            patch.setattr(CoalesceExecutor, "accept", stop_once_a_row_is_merged)
        else:
            patch.setattr(ValueTransform, "process", fail_once)
        with pytest.raises(GracefulShutdownError if cut == "stop-after-the-merge" else _StepFault):
            _run(env, stop)

    assert cuts
    work = token_work_items_table.c
    with env["db"].connection() as conn:
        waiting = conn.execute(
            select(work.coalesce_name)
            .where(work.token_id.in_(select(coalesce_effects_table.c.result_token_id)))
            .where(work.status.not_in(["terminal", "blocked"]))
        ).scalars()
        assert set(waiting) == {"joined"}, "no merged row was left between the join and the step"

    assert _resume(env) is None

    assert _signature(env, tmp_path / "cut") == _signature(control, tmp_path / "control")
    assert _tokens_without_exactly_one_terminal_outcome(env) == []


_CSV_SOURCE = """
sources:
  primary:
    plugin: csv
    on_success: raw
    options:
      path: {input_path}
      on_validation_failure: discard
      schema: {{mode: fixed, fields: ["id: int", "value: int"]}}
sinks:
  out:
    plugin: json
    on_write_failure: discard
    options:
      path: {output_path}
      format: jsonl
      schema: {{mode: observed}}
"""


def _past(barrier: str) -> str:
    """One branch's gate sends rows round the barrier, to a step that the barrier's own rows reach too."""
    released = "released" if barrier == "row_union" else "joined"
    closer = "\ncoalesce:" + _join("joined", "a: a_done, b: b")
    if barrier == "row_union":
        closer = """
row_unions:
  - name: joined
    branches: {{a: a_done, b: b}}
    on_success: released"""
    return (
        _CSV_SOURCE
        + "queues: {{shared: {{}}}}\ngates:"
        + _fork("split", "raw", "a", "b")
        + _gate("choose", "a", "True", true="shared", false="a_done")
        + "\ntransforms:"
        + _mark("behind", released, "shared", "done")
        + _mark("last", "shared", "out", "done")
        + closer
    )


@pytest.mark.parametrize("barrier", ["coalesce", "row_union"])
def test_a_gate_before_a_barrier_cannot_send_rows_past_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, barrier: str) -> None:
    """The build refuses the pipeline. A run of the same pipeline without that build rule is refused by the engine."""
    with pytest.raises(GraphValidationError, match="No token may leave a bound region"):
        _build_and_run(_past(barrier), tmp_path)
    monkeypatch.setattr("elspeth.core.dag.builder.validate_sese_regions", lambda _graph, _regions: None)

    with pytest.raises(OrchestrationInvariantError, match=f"Gate jump moved token .* past its {barrier} node"):
        _build_and_run(_past(barrier), tmp_path)

    assert not (tmp_path / "output.jsonl").exists()


def _model(branch: str) -> str:
    return f"""
  - name: ask_{branch}
    plugin: llm
    input: {branch}
    on_success: {branch}_done
    on_error: discard
    options:
      provider: openrouter
      model: openai/gpt-5
      api_key: test-key
      required_input_fields: [id]
      prompt_template: "{branch} {{{{{{{{ row.id }}}}}}}}"
      response_field: answer
      schema: {{{{mode: observed}}}}"""


_TWO_MODEL_BRANCHES = (
    _CSV_SOURCE
    + "gates:"
    + _fork("split", "raw", "a", "b")
    + _gate("choose", "joined", "row['a']['id'] == 1", true="chosen", false="out")
    + "\ntransforms:"
    + _model("a")
    + _model("b")
    + _LAST
    + "\ncoalesce:"
    + _join("joined", "a: a_done, b: b_done")
)


def test_rows_of_two_model_branches_reach_the_step_after_the_gate_with_one_call_each(tmp_path: Path) -> None:
    asked: list[str] = []

    def reply(request: httpx.Request) -> httpx.Response:
        prompt = json.loads(request.content)["messages"][-1]["content"]
        asked.append(prompt)
        return completion(f"answer to {prompt}")

    with respx.mock(assert_all_mocked=True) as router:
        router.post("https://openrouter.ai/api/v1/chat/completions").mock(side_effect=reply)
        _graph, result, rows = _build_and_run(_TWO_MODEL_BRANCHES, tmp_path)

    assert result["status"] == "completed"
    # Each of the two model steps asks once before the first row, and then once for each row.
    before_the_rows = {"This is a pre-flight smoke test. Please reply with ok.": 2}
    assert Counter(asked) == Counter(f"{branch} {number}" for branch in "ab" for number in (1, 2, 3)) + Counter(before_the_rows)
    assert sorted((row["a"]["id"], row["a"]["answer"], row["b"]["id"], row["b"]["answer"], "last" in row) for row in rows) == [
        (n, f"answer to a {n}", n, f"answer to b {n}", n == 1) for n in (1, 2, 3)
    ]
