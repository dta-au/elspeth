"""Frame ownership uses the guarded selector, with explicit provenance exceptions."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from tests.helpers.tree_gate import iter_gate_sources

_ROOT = Path(__file__).resolve().parents[3] / "src" / "elspeth"
_EXCEPTIONS = {
    (
        "core/landscape/lineage.py",
        "LineageIntegrityValidator._lineage_kind_for",
    ): "Describes the operation that minted the token, including release provenance; not its enclosing owner.",
    (
        "engine/tokens.py",
        "TokenManager.fork_token",
    ): "Checks the frame just appended by fork_token; each new child's last frame must be its own fork.",
    (
        "engine/row_union_executor.py",
        "RowUnionExecutor._pop_released_group",
    ): "A pass-through union pops its fork while preserving undeclared expansion frames above it.",
    (
        "engine/processor.py",
        "RowProcessor._first_bound_frame",
    ): "Loss settlement searches bound regions, including past undeclared expansions; it does not select token ownership.",
}
_GROUP_ID_EXCEPTIONS = {
    (
        "engine/barrier_coordination.py",
        "BarrierIntakeCoordinator._arriving_fork_group_id",
    ): "Names the fork group at the coalesce already accepting or consuming the member.",
    (
        "engine/barrier_coordination.py",
        "BarrierIntakeCoordinator._note_row_union_group_failed_from_token",
    ): "Names the pass-through union's fork while preserving expansion provenance.",
    (
        "engine/barrier_coordination.py",
        "BarrierRecoveryCoordinator.restore_from_journal",
    ): "Groups rows already partitioned by their explicit fork-barrier cursor; collector ownership uses the guarded selector.",
    (
        "engine/orchestrator/outcomes.py",
        "_terminalize_swept_coalesce_failure",
    ): "Names the fork group of members already consumed by the swept coalesce.",
}


def _selection_sites(tree: ast.Module) -> set[tuple[str, str]]:
    """Recognise direct last-frame reads and fork-only selection, including aliases.

    This is a syntax guard, not general Python data-flow analysis. Straight
    assignments of lineage paths and imported selector aliases are covered;
    dynamically computed indices and reflective calls are outside its scope.
    """
    selectors = {"innermost_fork_frame", "innermost_expand_frame"}
    group_selectors = {"path_fork_group_id"}
    paths = {"lineage_path"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in selectors:
                    selectors.add(alias.asname or alias.name)
                if alias.name in group_selectors:
                    group_selectors.add(alias.asname or alias.name)
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                value = node.value
                if (isinstance(value, ast.Attribute) and value.attr == "lineage_path") or (
                    isinstance(value, ast.Name) and value.id in paths
                ):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id not in paths:
                            paths.add(target.id)
                            changed = True

    def is_path(node: ast.AST) -> bool:
        return (isinstance(node, ast.Attribute) and node.attr == "lineage_path") or (isinstance(node, ast.Name) and node.id in paths)

    def called_name(node: ast.expr) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return node.attr
        return ""

    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}

    def owner(node: ast.AST) -> str:
        names: list[str] = []
        while node in parents:
            node = parents[node]
            if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
                names.append(node.name)
        return ".".join(reversed(names)) or "<module>"

    hits: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and is_path(node.value):
            index = node.slice
            if (
                isinstance(index, ast.UnaryOp)
                and isinstance(index.op, ast.USub)
                and isinstance(index.operand, ast.Constant)
                and index.operand.value == 1
            ):
                hits.add((owner(node), "last-frame"))
        if isinstance(node, ast.Call):
            name = called_name(node.func)
            if name in selectors:
                hits.add((owner(node), "kind-only-selector"))
            if name in group_selectors:
                hits.add((owner(node), "fork-group-id"))
            if name == "reversed" and node.args and is_path(node.args[0]):
                hits.add((owner(node), "reverse-lineage-walk"))
        if (
            isinstance(node, ast.comprehension)
            and is_path(node.iter)
            and any(isinstance(part, ast.Attribute) and part.attr in {"FORK", "EXPAND"} for clause in node.ifs for part in ast.walk(clause))
        ):
            hits.add((owner(node), "kind-filtered-lineage"))
    return hits


def test_lineage_ownership_has_no_unguarded_frame_selection() -> None:
    violations = []
    for root in (_ROOT / "engine", _ROOT / "core" / "landscape"):
        for source in iter_gate_sources(root):
            module = source.path.relative_to(_ROOT).as_posix()
            for function, kind in sorted(_selection_sites(source.tree)):
                exceptions = _GROUP_ID_EXCEPTIONS if kind == "fork-group-id" else _EXCEPTIONS
                if (module, function) not in exceptions:
                    violations.append((module, function, kind))
    assert not violations, f"Use innermost_own_frame for lineage ownership: {violations}"


@pytest.mark.parametrize(
    "body",
    [
        "return token.lineage_path[-1]",
        "path = token.lineage_path\n    return path[-1]",
        "return innermost_fork_frame(token.lineage_path)",
        "return pick_fork(token.lineage_path)",
        "return path_fork_group_id(token.lineage_path)",
        "return next(f for f in reversed(token.lineage_path) if f.kind is FrameKind.FORK)",
        "return [f for f in token.lineage_path if f.kind is FrameKind.FORK][-1]",
    ],
)
def test_guard_detects_new_unguarded_selection(body: str) -> None:
    tree = ast.parse(f"from elspeth.contracts.identity import innermost_fork_frame as pick_fork\ndef added(token):\n    {body}\n")
    assert _selection_sites(tree), body


def test_guard_accepts_an_additional_guarded_caller() -> None:
    tree = ast.parse("def added(token, release):\n    return innermost_own_frame(token.lineage_path, is_release_group=release)\n")
    assert _selection_sites(tree) == set()
