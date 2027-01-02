"""Every writer of a token's outcome decides whether a group member is lost with it.

A finished member of a fork or expansion group with neither an arrival at its
closer nor a recorded loss cannot be told from a corrupt group, so resume
refuses the run. A row that finishes inside its claim has not arrived, so the
claim's outcome verb must be given the losses that commit with it. Every other
writer is listed with the evidence its tokens already have.
"""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.helpers.tree_gate import iter_gate_sources

ROOT = Path(__file__).resolve().parents[3]
SOURCE = ROOT / "src/elspeth"

_CLAIM_VERB = "record_token_outcome"
_WRITERS = frozenset(
    {
        _CLAIM_VERB,
        "record_token_outcome_leader",
        "record_token_outcome_on",
        "record_token_outcomes_on",
        "record_parent_outcomes_on",
        "record_terminal_outcomes_guarded",
        "record_buffered_outcome_guarded",
    }
)

_OUTCOMES = "core/landscape/data_flow/outcomes.py"
_TOKENS = "core/landscape/data_flow/tokens.py"

# Functions that insert the row themselves -> the writer that decides for them, or why no member is lost.
_INSERTS = {
    (_OUTCOMES, "record_token_outcome_on"): "its callers decide",
    (_OUTCOMES, "record_token_outcomes_on"): "its callers decide",
    (_OUTCOMES, "record_terminal_outcomes_guarded"): "its callers decide",
    (_OUTCOMES, "record_buffered_outcome_guarded"): "a buffered token is not finished",
    (_TOKENS, "fork_token"): "the parent's member lives on in its branches",
    (_TOKENS, "expand_token"): "the parent's member lives on in its children",
}

# (file, function, verb) -> why the write needs no loss of its own. Uses of the claim verb are never listed.
_REVIEWED = {
    (_OUTCOMES, "record_token_outcome", "record_token_outcome_on"): "writes the losses its caller passes in the same transaction",
    (_OUTCOMES, "record_token_outcome_leader", "record_token_outcome_on"): "its callers are listed here",
    (_OUTCOMES, "record_parent_outcomes_on", "record_token_outcomes_on"): "its callers are listed here",
    ("core/landscape/data_flow_repository.py", "record_token_outcome_leader", "record_token_outcome_leader"): "its callers are listed here",
    (_TOKENS, "finalize_coalesce_effect", "record_parent_outcomes_on"): "the consumed members arrived at the coalesce",
    (_TOKENS, "expand_token", "record_parent_outcomes_on"): "aggregation members; no aggregation runs inside a bound group",
    ("core/landscape/collector_success.py", "complete_collector_on", "record_token_outcomes_on"): "the members arrived at the collector",
    ("core/landscape/scheduler/barrier.py", "complete_barrier", "record_terminal_outcomes_guarded"): (
        "complete_barrier takes the losses of the members it consumes and commits them with the outcomes"
    ),
    ("core/landscape/scheduler/barrier.py", "adopt_blocked_barrier_item", "record_buffered_outcome_guarded"): (
        "a buffered token is not finished"
    ),
    ("core/landscape/execution/sink_effect_finalization.py", "_finalize_on", "record_token_outcomes_on"): (
        "the claim that handed the row to the sink recorded any loss"
    ),
    ("core/landscape/run_lifecycle_repository.py", "_abandon_undecided_tokens_in", "record_token_outcomes_on"): (
        "only a run that can never resume abandons tokens"
    ),
    ("engine/coalesce_executor.py", "_execute_merge", "record_token_outcome_leader"): "the members arrived at the coalesce",
    ("engine/row_union_executor.py", "_fail_pending", "record_token_outcome_leader"): "the members arrived at the row union",
    ("engine/row_union_executor.py", "_fail_late_arrival", "record_token_outcome_leader"): "the member arrived at the row union",
    ("engine/executors/batch_violation_outcomes.py", "record_batch_violation_failures", "record_token_outcome_leader"): (
        "the members arrived at the collector, or are an aggregation's; no aggregation runs inside a bound group"
    ),
    ("engine/processor.py", "_record_group_member_terminals", "record_token_outcome_leader"): "the members arrived at their closer",
    (
        "core/landscape/data_flow_repository.py",
        "record_source_boundary_failure",
        "record_token_outcome_on",
    ): "a source row belongs to no group",
    ("engine/executors/sink.py", "_record_boundary_failure_outcomes", "record_token_outcome_leader"): (
        "the claim that handed the row to the sink recorded any loss"
    ),
    ("engine/executors/sink.py", "_handle_discard_diversions", "record_token_outcome_leader"): (
        "the claim that handed the row to the sink recorded any loss"
    ),
}


def _functions(node: ast.AST, owner: str = "<module>") -> Iterator[tuple[str, ast.AST]]:
    """Every node with the name of the function that directly holds it."""
    for child in ast.iter_child_nodes(node):
        yield owner, child
        inside = child.name if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) else owner
        yield from _functions(child, inside)


def _inserts_outcome(node: ast.AST) -> bool:
    """``token_outcomes_table.insert()`` or an ``insert(token_outcomes_table)`` of any dialect."""
    if not isinstance(node, ast.Call):
        return False
    callee = node.func
    if isinstance(callee, ast.Attribute) and callee.attr == "insert":
        return isinstance(callee.value, ast.Name) and callee.value.id == "token_outcomes_table"
    if isinstance(callee, ast.Name) and callee.id.endswith("insert"):
        return any(isinstance(argument, ast.Name) and argument.id == "token_outcomes_table" for argument in node.args)
    return False


def _outcome_writes(path: str, tree: ast.Module) -> tuple[set[tuple[str, str]], Counter[tuple[str, str, str]], list[str]]:
    """The inserting functions, the uses of a writer, and the claim-verb uses that state no losses."""
    inserts: set[tuple[str, str]] = set()
    uses: Counter[tuple[str, str, str]] = Counter()
    undecided: list[str] = []
    decided = {
        node.func
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and any(keyword.arg == "group_losses" for keyword in node.keywords)
    }
    for owner, node in _functions(tree):
        if _inserts_outcome(node):
            inserts.add((path, owner))
        name = node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else None
        if name not in _WRITERS:
            continue
        if name != _CLAIM_VERB:
            uses[(path, owner, name)] += 1
        elif node not in decided:
            undecided.append(f"{path}:{node.lineno} {owner}")
    return inserts, uses, undecided


def test_every_outcome_writer_decides_on_the_member_it_loses() -> None:
    inserts: set[tuple[str, str]] = set()
    uses: Counter[tuple[str, str, str]] = Counter()
    undecided: list[str] = []
    for parsed in iter_gate_sources(SOURCE):
        found = _outcome_writes(parsed.path.relative_to(SOURCE).as_posix(), parsed.tree)
        inserts |= found[0]
        uses += found[1]
        undecided += found[2]

    assert undecided == [], "a claim records a final outcome without saying which group member is lost with it"
    assert inserts == set(_INSERTS)
    assert set(uses) == set(_REVIEWED)
    assert [use for use, count in uses.items() if count != 1] == []


@pytest.mark.parametrize(
    "source",
    [
        "def finish(repo):\n    repo.record_token_outcome(ref, outcome, path)\n",
        "def finish(repo):\n    write = repo.record_token_outcome\n    write(ref, outcome, path, group_losses=())\n",
        "def finish(repo):\n    try:\n        repo.record_token_outcome(ref=ref, context=context)\n    finally:\n        pass\n",
    ],
    ids=["omitted", "aliased", "nested"],
)
def test_a_claim_outcome_without_a_losses_decision_is_reported(source: str) -> None:
    _inserts, _uses, undecided = _outcome_writes("planted.py", ast.parse(source))
    assert len(undecided) == 1


def test_a_stated_decision_and_every_other_writer_are_recognised() -> None:
    planted = ast.parse(
        "def finish(repo):\n"
        "    repo.record_token_outcome(ref, outcome, path, group_losses=losses)\n"
        "def lead(repo):\n"
        "    repo.record_token_outcome_leader(ref, outcome, path)\n"
        "def write(conn):\n"
        "    conn.execute(token_outcomes_table.insert(), values)\n"
        "def write_dialect(conn):\n"
        "    conn.execute(sqlite_insert(token_outcomes_table).values(row))\n"
    )
    assert _outcome_writes("planted.py", planted) == (
        {("planted.py", "write"), ("planted.py", "write_dialect")},
        Counter({("planted.py", "lead", "record_token_outcome_leader"): 1}),
        [],
    )


def _unproven_commits(path: str, tree: ast.Module) -> tuple[int, list[str]]:
    """Uses of ``committed_with_outcome=True``, and those with no earlier write of the same reason in their function."""
    written: dict[str, list[tuple[int, str]]] = {}
    claims: list[tuple[str, int, str]] = []
    for owner, node in _functions(tree):
        if not isinstance(node, ast.Call):
            continue
        keywords = {keyword.arg: keyword.value for keyword in node.keywords}
        name = node.func.attr if isinstance(node.func, ast.Attribute) else None
        if name == "member_loss_specs" and len(node.args) == 2:
            written.setdefault(owner, []).append((node.lineno, ast.dump(node.args[1])))
        elif "loss_reason" in keywords:
            written.setdefault(owner, []).append((node.lineno, ast.dump(keywords["loss_reason"])))
        committed = keywords.get("committed_with_outcome")
        if isinstance(committed, ast.Constant) and committed.value is True:
            reason = ast.dump(node.args[1]) if len(node.args) > 1 else "<not positional>"
            claims.append((owner, node.lineno, reason))
    unproven = [
        f"{path}:{line} {owner}"
        for owner, line, reason in claims
        if not any(wrote < line and stated == reason for wrote, stated in written.get(owner, []))
    ]
    return len(claims), unproven


def test_a_loss_is_called_committed_only_after_the_outcome_that_wrote_it() -> None:
    """The claim's close skips a committed loss, so a wrong statement would lose the member's record."""
    total = 0
    unproven: list[str] = []
    for parsed in iter_gate_sources(SOURCE):
        count, found = _unproven_commits(parsed.path.relative_to(SOURCE).as_posix(), parsed.tree)
        total += count
        unproven += found
    assert unproven == []
    assert total == 5


@pytest.mark.parametrize(
    "write",
    ["pass", "p.record(group_losses=p.member_loss_specs(token, 'other'))"],
    ids=["never-written", "another-reason"],
)
def test_a_committed_loss_without_its_write_is_reported(write: str) -> None:
    source = f"def finish(p):\n    {write}\n    p.settle(token, 'lost', items, committed_with_outcome=True)\n"
    assert _unproven_commits("planted.py", ast.parse(source)) == (1, ["planted.py:3 finish"])
