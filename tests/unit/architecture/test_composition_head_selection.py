"""A history ordering may never silently become a current-pipeline read."""

import ast
from collections import Counter
from pathlib import Path

import elspeth.web
from tests.helpers.tree_gate import iter_gate_sources


def _ordered_versions(tree: ast.AST) -> Counter[str]:
    sites: Counter[str] = Counter()

    def visit(node: ast.AST, owner: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and not owner:
            owner = node.name
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in {"order_by", "max", "min"} and any(
                isinstance(part, ast.Attribute) and part.attr == "version" for arg in node.args for part in ast.walk(arg)
            ):
                sites[owner] += 1
                return
            if node.func.attr in {"desc", "asc"} and isinstance(node.func.value, ast.Attribute) and node.func.value.attr == "version":
                sites[owner] += 1
        for child in ast.iter_child_nodes(node):
            visit(child, owner)

    visit(tree, "")
    return sites


def test_version_ordering_detects_a_planted_head_reader() -> None:
    for order in ("table.c.version.desc()", "desc(c.version)"):
        planted = ast.parse(f"def newest(): return select(table).order_by({order}).limit(1)")
        assert _ordered_versions(planted) == {"newest": 1}
    assigned = ast.parse("def newest(): order = c.version.desc(); return select(table).order_by(order).first()")
    assert _ordered_versions(assigned) == {"newest": 1}
    assert not _ordered_versions(ast.parse("select(table).where(table.c.id == current_state_id(sid))"))


def test_version_ordering_has_a_specific_history_or_allocation_purpose() -> None:
    root = Path(elspeth.web.__file__).parent
    actual = {
        (source.path.relative_to(root).as_posix(), name): count
        for source in iter_gate_sources(root)
        for name, count in _ordered_versions(source.tree).items()
    }
    assert actual == {
        # The only latest draft lookup is confined to the owning fence.
        ("sessions/current_state.py", "current_state_id"): 1,
        # Version allocation includes unfinished work.
        ("sessions/service.py", "_insert_composition_state"): 1,
        ("coordination/repository.py", "append_state"): 1,
        ("coordination/repository.py", "_create_pending"): 1,
        ("coordination/repository.py", "insert_child_state"): 1,
        # History, comparison, recovery and evidence.
        ("sessions/service.py", "get_state_versions"): 1,
        ("sessions/service.py", "_state_history_rows_on_connection"): 2,
        ("sessions/service.py", "prepare_graph_recovery"): 1,
        ("sessions/service.py", "get_last_validated_state"): 1,
        ("sessions/service.py", "_latest_revert_target_on_connection"): 1,
        ("coordination/composer_operation_authority.py", "_saved_failure_revisions"): 1,
        # Independent library entries.
        ("coordination/library_authority.py", ""): 1,
    }
