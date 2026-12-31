"""A branch may fork again, join its inner branches, and go on through more steps to its own join.

The inner branches may go straight into the inner join. The run is the same as
that of a twin with a step in each inner branch, but for that step's mark.
"""

from __future__ import annotations

import threading
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from elspeth.contracts.sink_effects import SinkEffectExecutionPurpose
from elspeth.core.landscape.schema import token_lineage_frames_table, token_outcomes_table, token_parents_table, tokens_table
from tests.integration.pipeline import test_nested_loss_stop_and_crash as harness
from tests.integration.pipeline.test_nested_loss_stop_and_crash import _HEAD, _mark
from tests.integration.pipeline.test_stop_probe_sweep import _run, _signature, _status

_DOCS = [{"id": 1, "value": 10}, {"id": 2, "value": 20}]
_GATES = _HEAD.partition("gates:")[0] + "gates:"


def _fork(name: str, reads: str, *branches: str) -> str:
    return f"""
  - name: {name}
    input: {reads}
    condition: "True"
    on_error: discard
    routes: {{{{"true": fork, "false": discard}}}}
    fork_to: [{", ".join(branches)}]"""


def _gate(name: str, reads: str, writes: str) -> str:
    return f"""
  - name: {name}
    input: {reads}
    condition: "True"
    on_error: discard
    routes: {{{{"true": {writes}, "false": discard}}}}"""


def _join(name: str, branches: str, *, last: bool = False) -> str:
    return f"""
  - name: {name}
    branches: {{{{{branches}}}}}
    policy: require_all
    merge: nested{chr(10) + "    on_success: out" if last else ""}"""


_SPLIT = _fork("split", "fork_input", "a", "b")
_SPLIT_AGAIN = _fork("split_again", "a", "a1", "a2")
_OUTER = _join("outer", "a: a_done, b: b", last=True)
_BEHIND = _mark("behind", "inner", "a_done", "behind")

# Each shape has a step behind an inner join. Its twin differs by the steps in the inner branches.
_SHAPES = {
    "both-inner-branches-direct": _GATES
    + _SPLIT
    + _SPLIT_AGAIN
    + "\ntransforms:"
    + _BEHIND
    + "\ncoalesce:"
    + _join("inner", "a1: a1, a2: a2")
    + _OUTER,
    "a-step-in-one-inner-branch": _GATES
    + _SPLIT
    + _SPLIT_AGAIN
    + "\ntransforms:"
    + _mark("inside", "a1", "a1_done", "inside")
    + _BEHIND
    + "\ncoalesce:"
    + _join("inner", "a1: a1_done, a2: a2")
    + _OUTER,
    "a-gate-in-an-inner-branch": _GATES
    + _SPLIT
    + _SPLIT_AGAIN
    + _gate("choose", "a1", "a1_done")
    + "\ntransforms:"
    + _BEHIND
    + "\ncoalesce:"
    + _join("inner", "a1: a1_done, a2: a2")
    + _OUTER,
    "a-step-before-the-inner-fork": _GATES
    + _SPLIT
    + _fork("split_again", "a_ready", "a1", "a2")
    + "\ntransforms:"
    + _mark("before", "a", "a_ready", "before")
    + _BEHIND
    + "\ncoalesce:"
    + _join("inner", "a1: a1, a2: a2")
    + _OUTER,
    "a-gate-behind-the-inner-join": _GATES
    + _SPLIT
    + _SPLIT_AGAIN
    + _gate("choose", "inner", "chosen")
    + "\ntransforms:"
    + _mark("behind", "chosen", "a_done", "behind")
    + "\ncoalesce:"
    + _join("inner", "a1: a1, a2: a2")
    + _OUTER,
    "inner-joins-in-both-branches": _GATES
    + _SPLIT
    + _SPLIT_AGAIN
    + _fork("split_b", "b", "b1", "b2")
    + "\ntransforms:"
    + _BEHIND
    + _mark("behind_b", "inner_b", "b_done", "behind_b")
    + "\ncoalesce:"
    + _join("inner", "a1: a1, a2: a2")
    + _join("inner_b", "b1: b1, b2: b2")
    + _join("outer", "a: a_done, b: b_done", last=True),
    "three-levels": _GATES
    + _SPLIT
    + _SPLIT_AGAIN
    + _fork("split_deep", "a1", "x", "y")
    + "\ntransforms:"
    + _mark("deep", "innermost", "a1_done", "deep")
    + _BEHIND
    + "\ncoalesce:"
    + _join("innermost", "x: x, y: y")
    + _join("inner", "a1: a1_done, a2: a2")
    + _OUTER,
    "the-outer-join-selects-the-branch": _GATES
    + _SPLIT
    + _SPLIT_AGAIN
    + "\ntransforms:"
    + _BEHIND
    + "\ncoalesce:"
    + _join("inner", "a1: a1, a2: a2")
    + _OUTER.replace("merge: nested", "merge: select\n    select_branch: a"),
    # The outer branches end in an output: no outer join to walk back from.
    "an-outer-fork-that-ends-in-outputs": _GATES
    + _fork("split", "fork_input", "a", "out")
    + _SPLIT_AGAIN
    + "\ntransforms:"
    + _mark("behind", "inner", "out", "behind")
    + "\ncoalesce:"
    + _join("inner", "a1: a1, a2: a2"),
    # No walk past an inner join that has only direct branches.
    "the-inner-join-straight-into-the-outer": _GATES
    + _SPLIT
    + _SPLIT_AGAIN
    + "\ncoalesce:"
    + _join("inner", "a1: a1, a2: a2")
    + _join("outer", "a: inner, b: b", last=True),
    "steps-in-both-inner-branches": _GATES
    + _SPLIT
    + _SPLIT_AGAIN
    + "\ntransforms:"
    + _mark("inside", "a1", "a1_done", "inside")
    + _mark("inside_too", "a2", "a2_done", "inside_too")
    + _BEHIND
    + "\ncoalesce:"
    + _join("inner", "a1: a1_done, a2: a2_done")
    + _OUTER,
}


def _build(
    monkeypatch: pytest.MonkeyPatch, root: Path, shape: str, purpose: SinkEffectExecutionPurpose = SinkEffectExecutionPurpose.FRESH
) -> dict[str, Any]:
    monkeypatch.setitem(harness._SHAPES, shape, (_SHAPES[shape], lambda *_: False))
    return harness._build(root, shape, purpose=purpose, docs=_DOCS)


def _family(env: dict[str, Any]) -> Counter[tuple[Any, ...]]:
    """Every token by the branches it is in, with the branches of each of its parents."""
    with env["db"].connection() as conn:
        tokens = list(conn.execute(select(tokens_table.c.token_id)).scalars())
        frames = conn.execute(select(token_lineage_frames_table).order_by(token_lineage_frames_table.c.depth)).all()
        links = conn.execute(select(token_parents_table).order_by(token_parents_table.c.ordinal)).all()
    way = {token: tuple(frame.member_key for frame in frames if frame.token_id == token) for token in tokens}
    return Counter(
        (way[token], tuple((link.ordinal, way[link.parent_token_id]) for link in links if link.token_id == token)) for token in tokens
    )


def _assert_one_outcome_each(env: dict[str, Any]) -> None:
    with env["db"].connection() as conn:
        tokens = Counter(conn.execute(select(tokens_table.c.token_id)).scalars())
        outcomes = Counter(conn.execute(select(token_outcomes_table.c.token_id).where(token_outcomes_table.c.completed == 1)).scalars())
    assert outcomes == tokens


# Tokens of one source row: the row, its two branches, two inner branches, the inner merge and the outer merge.
_ONE_ROW = Counter(
    {
        ((), ()): 1,
        (("a",), ((0, ()),)): 1,
        (("b",), ((1, ()),)): 1,
        (("a", "a1"), ((0, ("a",)),)): 1,
        (("a", "a2"), ((1, ("a",)),)): 1,
        (("a",), ((0, ("a", "a1")), (1, ("a", "a2")))): 1,
        ((), ((0, ("a",)), (1, ("b",)))): 1,
    }
)
_ONE_INNER_JOIN = [
    "both-inner-branches-direct",
    "a-step-in-one-inner-branch",
    "a-gate-in-an-inner-branch",
    "a-step-before-the-inner-fork",
    "a-gate-behind-the-inner-join",
    "the-inner-join-straight-into-the-outer",
    "steps-in-both-inner-branches",
]


@pytest.mark.parametrize("shape", _SHAPES)
def test_rows_go_on_from_an_inner_join_to_the_outer_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str) -> None:
    env = _build(monkeypatch, tmp_path / "run", shape)

    _run(env, threading.Event())

    assert _status(env) == "completed"
    rows = dict(_signature(env, tmp_path / "run")[3])["out.jsonl"]
    behind = [row for row in rows if '"behind": "behind"' in row]
    assert len(rows) == len(_DOCS) * (2 if shape == "an-outer-fork-that-ends-in-outputs" else 1)
    assert len(behind) == (0 if shape == "the-inner-join-straight-into-the-outer" else len(_DOCS))
    _assert_one_outcome_each(env)
    if shape in _ONE_INNER_JOIN:
        assert _family(env) == Counter({token: count * len(_DOCS) for token, count in _ONE_ROW.items()})
