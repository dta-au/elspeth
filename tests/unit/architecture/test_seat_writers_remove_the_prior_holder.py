"""Every statement that changes who holds a run's seat removes the holder it replaces.

A worker that has lost the seat may still hold claims. Its dispositions are
refused because its worker row is no longer active, so each function that
writes the seat's holder must also end the previous holder's row in the same
function. The check reads direct ``.values(leader_worker_id=...)`` writes; a
write built another way is not seen.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.helpers.tree_gate import iter_gate_sources

ROOT = Path(__file__).resolve().parents[3]
SOURCE = ROOT / "src/elspeth"

_ENDED = frozenset({"evicted", "departed"})

# function -> why it ends no worker row
_NO_PRIOR_HOLDER = {"register_run_leader_on": "inserts the seat row of a new run, which nobody held"}

_SEAT_WRITERS = frozenset({"register_run_leader_on", "_acquire_run_leadership_on", "_acquire_terminal_leadership_on", "release_seat"})


def _values_calls(function: ast.AST) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "values"
    ]


def _seat_writers(tree: ast.Module) -> dict[str, bool]:
    """Each function that writes the seat's holder, and whether it also ends a worker row."""
    found: dict[str, bool] = {}
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        calls = _values_calls(function)
        if not any(keyword.arg == "leader_worker_id" for call in calls for keyword in call.keywords):
            continue
        found[function.name] = any(
            keyword.arg == "status" and isinstance(keyword.value, ast.Constant) and keyword.value.value in _ENDED
            for call in calls
            for keyword in call.keywords
        )
    return found


def test_every_seat_writer_ends_the_prior_holder() -> None:
    found: dict[str, bool] = {}
    for parsed in iter_gate_sources(SOURCE):
        for name, ends in _seat_writers(parsed.tree).items():
            assert name not in found, f"two seat writers are named {name}"
            found[name] = ends

    assert frozenset(found) == _SEAT_WRITERS
    assert {name for name, ends in found.items() if not ends} == set(_NO_PRIOR_HOLDER)


def test_the_check_sees_a_seat_writer_that_ends_nobody() -> None:
    planted = ast.parse(
        "def take(conn):\n"
        "    conn.execute(update(run_coordination_table).values(leader_worker_id='w', leader_epoch=2))\n"
        "def take_and_evict(conn):\n"
        "    conn.execute(update(run_coordination_table).values(leader_worker_id='w'))\n"
        "    conn.execute(update(run_workers_table).values(status='evicted'))\n"
        "def heartbeat(conn):\n"
        "    conn.execute(update(run_workers_table).values(status='active'))\n"
    )

    assert _seat_writers(planted) == {"take": False, "take_and_evict": True}
