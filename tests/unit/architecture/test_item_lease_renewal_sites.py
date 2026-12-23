"""An item lease is renewed only at a node boundary or after a plugin call.

``LeaderFollowerDrain.wait_for_peer_leases`` takes a renewed lease for a claim
that advances, and its bound rests on that. A timer or a thread that renews the
lease would keep the leader waiting for a worker that hangs.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import elspeth

_ROOT = Path(elspeth.__file__).parent
_RENEWALS = (
    "heartbeat_lease",
    "heartbeat_active_claim",
    "_heartbeat_active_claim",
    "_before_terminal_audit",
    "_verify_ownership_before_terminal_audit",
)

_RENEWAL_SITES = Counter(
    {
        # A node boundary.
        ("engine/token_traversal.py", "process_single_token", "_heartbeat_active_claim"): 1,
        # A plugin call that returned or raised.
        ("engine/scheduler_drain.py", "drain_claims", "heartbeat_active_claim"): 2,
        ("engine/executors/transform.py", "execute_transform", "_verify_ownership_before_terminal_audit"): 4,
        # Delegates.
        ("engine/executors/transform.py", "__init__", "_before_terminal_audit"): 1,
        ("engine/executors/transform.py", "_verify_ownership_before_terminal_audit", "_before_terminal_audit"): 2,
        ("engine/processor.py", "__init__", "_heartbeat_active_claim"): 1,
        ("engine/processor.py", "_heartbeat_active_claim", "heartbeat_active_claim"): 1,
        ("engine/scheduler_drain.py", "heartbeat_active_claim", "heartbeat_lease"): 1,
        ("core/landscape/scheduler_repository.py", "heartbeat_lease", "heartbeat_lease"): 1,
        # Leases of sink effects, not of work items.
        ("core/landscape/execution/sink_effects.py", "heartbeat_lease", "heartbeat_lease"): 1,
        ("engine/executors/sink_effects.py", "refresh_and_check", "heartbeat_lease"): 1,
        ("engine/executors/sink_effects.py", "_run", "heartbeat_lease"): 1,
    }
)
_DEADLINE_WRITERS = {("leases.py", "claim_ready_row"), ("leases.py", "claim_pending_sink"), ("leases.py", "heartbeat_lease")}


def _nodes_by_function(path: Path) -> list[tuple[str, ast.AST]]:
    found: list[tuple[str, ast.AST]] = []

    def visit(node: ast.AST, function: str) -> None:
        for child in ast.iter_child_nodes(node):
            found.append((function, child))
            visit(child, child.name if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) else function)

    visit(ast.parse(path.read_text()), "<module>")
    return found


def test_item_leases_are_renewed_only_by_the_worker_that_advances_the_claim() -> None:
    sites = Counter(
        (str(path.relative_to(_ROOT)), function, node.attr)
        for path in sorted(_ROOT.rglob("*.py"))
        for function, node in _nodes_by_function(path)
        if isinstance(node, ast.Attribute) and node.attr in _RENEWALS
    )
    assert sites == _RENEWAL_SITES


def test_only_a_claim_and_its_renewal_write_an_item_lease_deadline() -> None:
    writers = {
        (path.name, function)
        for path in sorted((_ROOT / "core/landscape/scheduler").glob("*.py"))
        for function, node in _nodes_by_function(path)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "values"
        for keyword in node.keywords
        if keyword.arg == "lease_expires_at" and not (isinstance(keyword.value, ast.Constant) and keyword.value.value is None)
    }
    assert writers == _DEADLINE_WRITERS
