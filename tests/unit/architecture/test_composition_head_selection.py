"""A history ordering may never silently become a current-pipeline read."""

import ast
import copy
from collections import Counter
from pathlib import Path

import pytest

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


_LEAVES_OUT = ("prepare_graph_recovery", "get_last_validated_state", "_latest_revert_target_on_connection")


def _filtered(query: ast.Call, owner: str) -> bool:
    expected = "~unfinished_state()"
    if owner == "prepare_graph_recovery":
        expected = "(states.creator_operation_id == operation_id) | ~unfinished_state()"
    return any(
        ast.unparse(predicate) == expected
        for part in ast.walk(query.func.value)
        if isinstance(part, ast.Call) and isinstance(part.func, ast.Attribute) and part.func.attr == "where"
        for predicate in part.args
    )


@pytest.mark.parametrize("owner", _LEAVES_OUT)
def test_automatic_recovery_excludes_unfinished_versions(owner: str) -> None:
    source = Path(elspeth.web.__file__).parent / "sessions/service.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    [reader] = [f for f in ast.walk(tree) if isinstance(f, ast.FunctionDef | ast.AsyncFunctionDef) and f.name == owner]
    if owner == "get_last_validated_state":
        [sync] = [node for node in reader.body if isinstance(node, ast.FunctionDef) and node.name == "_sync"]
        assert ast.unparse(ast.Module(body=sync.body, type_ignores=[])) == ast.unparse(
            ast.parse("""
with self._engine.begin() as conn:
    return list(self._state_history_rows_on_connection(conn, session_id, limit=page_size, offset=0, newest=True,
                validated_before=(page_before_version, exclude_version)))
""")
        )
        [helper] = [f for f in ast.walk(tree) if isinstance(f, ast.FunctionDef) and f.name == "_state_history_rows_on_connection"]
        # The full page, scalar identities and individual recovery reads share the same predicate.
        assert ast.unparse(ast.Module(body=helper.body[1:4], type_ignores=[])) == ast.unparse(
            ast.parse("""
table = composition_states_table
owned = table.c.session_id == str(session_id)
if validated_before is not None:
    before, excluded = validated_before
    owned = owned & table.c.is_valid.is_(True) & (table.c.version < before) & (table.c.version != excluded) & ~unfinished_state()
""")
        )
        assert sum(isinstance(n, ast.Name) and n.id == "owned" and isinstance(n.ctx, ast.Store) for n in ast.walk(helper)) == 2
        predicates = Counter(
            ast.unparse(n)
            for n in ast.walk(helper)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "where"
        )
        assert predicates == {
            "select(table, unfinished).where(owned)": 1,
            "select(table.c.id, table.c.version, table.c.created_at, unfinished).where(owned)": 1,
            "select(table).where(owned, table.c.id == identity.id, table.c.version == identity.version)": 1,
        }
        return
    [query] = [
        call
        for call in ast.walk(reader)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "order_by"
        and any(isinstance(node, ast.Attribute) and node.attr == "version" for arg in call.args for node in ast.walk(arg))
    ]
    assert _filtered(query, owner), ast.unparse(query)
    # Remove the predicate from this exact query. A filter elsewhere in the method cannot save it.
    planted = copy.deepcopy(query)
    for part in ast.walk(planted):
        if isinstance(part, ast.Call) and isinstance(part.func, ast.Attribute) and part.func.attr == "where":
            part.args = [arg for arg in part.args if "unfinished_state()" not in ast.unparse(arg)]
    assert not _filtered(planted, owner)


def test_version_ordering_has_a_specific_history_or_allocation_purpose() -> None:
    root = Path(elspeth.web.__file__).parent
    actual = {
        (source.path.relative_to(root).as_posix(), name): count
        for source in iter_gate_sources(root)
        for name, count in _ordered_versions(source.tree).items()
    }
    assert actual == {
        # Leaves unfinished versions out (graph recovery also admits its own fence).
        ("sessions/service.py", "prepare_graph_recovery"): 1,
        ("sessions/service.py", "_latest_revert_target_on_connection"): 1,
        # Ascending and descending for history and the validated recovery page.
        ("sessions/service.py", "_state_history_rows_on_connection"): 2,
        # Own turn only, including its evidence of saved revisions.
        ("sessions/current_state.py", "current_state_id"): 1,
        ("coordination/composer_operation_authority.py", "_saved_failure_revisions"): 1,
        # Numbers only. Allocation includes unfinished work.
        ("sessions/service.py", "_insert_composition_state"): 1,
        ("coordination/repository.py", "append_state"): 1,
        ("coordination/repository.py", "_create_pending"): 1,
        ("coordination/repository.py", "insert_child_state"): 1,
        # Independent library entries.
        ("coordination/library_authority.py", ""): 1,
    }
