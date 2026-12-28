"""Frame ownership uses the guarded selector, with explicit provenance exceptions.

"Which lineage frame governs this token?" has one answer: its own frame, found
by ``innermost_own_frame`` (innermost outward, skipping only collector release
groups). This gate refuses the other ways engine code has answered it:

- reading the last frame of a lineage path;
- selecting by frame kind alone (the fork-only and expand-only selectors, a
  reversed walk, a kind-filtered comprehension);
- deriving a fork group id from the innermost fork frame;
- reading the kind-only accessors (``.branch_name``, ``.fork_group_id``,
  ``.expand_group_id``), which answer from the innermost frame of one kind
  whatever scope sits nearer;
- reading the branch-to-closer maps, which turn a branch name into the
  barrier a token must reach next.

A new caller of ``innermost_own_frame`` needs no entry here. Each exception
names one module, one function and one form, with the reason that form is
right there; an exception that no longer matches any code fails too.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.helpers.tree_gate import iter_gate_sources

_ROOT = Path(__file__).resolve().parents[3] / "src" / "elspeth"
_GATED_ROOTS = (_ROOT / "engine", _ROOT / "core" / "landscape")

_LAST_FRAME = "last-frame"
_KIND_ONLY_SELECTOR = "kind-only-selector"
_REVERSE_WALK = "reverse-lineage-walk"
_KIND_FILTER = "kind-filtered-lineage"
_FORK_GROUP_ID = "fork-group-id"
_BRANCH_CLOSER_MAP = "branch-closer-map"
_KIND_ACCESSOR = "kind-only-accessor"

_AT_ITS_BARRIER = "The token is already at the barrier its cursor named; reads the member key and group of the fork that barrier closes."
_NOT_A_TOKEN = "Reads a column of a stored record, not a token's lineage."

# (module, qualified function, form) -> why that form is correct at that site.
_EXCEPTIONS: dict[tuple[str, str, str], str] = {
    (
        "core/landscape/lineage.py",
        "LineageIntegrityValidator._lineage_kind_for",
        _LAST_FRAME,
    ): "Describes the operation that minted the token, including release provenance; not its enclosing owner.",
    (
        "engine/tokens.py",
        "TokenManager.fork_token",
        _LAST_FRAME,
    ): "Checks the frame just appended by fork_token; each new child's last frame must be its own fork.",
    (
        "engine/row_union_executor.py",
        "RowUnionExecutor._pop_released_group",
        _KIND_ONLY_SELECTOR,
    ): "A pass-through union pops its fork while preserving undeclared expansion frames above it.",
    (
        "engine/processor.py",
        "RowProcessor._first_bound_frame",
        _REVERSE_WALK,
    ): "Loss settlement searches bound regions, including past undeclared expansions; it does not select token ownership.",
    (
        "engine/barrier_coordination.py",
        "BarrierIntakeCoordinator._arriving_fork_group_id",
        _FORK_GROUP_ID,
    ): "Names the fork group at the coalesce already accepting or consuming the member.",
    (
        "engine/barrier_coordination.py",
        "BarrierIntakeCoordinator._note_row_union_group_failed_from_token",
        _FORK_GROUP_ID,
    ): "Names the pass-through union's fork while preserving expansion provenance.",
    (
        "engine/barrier_coordination.py",
        "BarrierRecoveryCoordinator.restore_from_journal",
        _FORK_GROUP_ID,
    ): "Groups rows already partitioned by their explicit fork-barrier cursor; collector ownership uses the guarded selector.",
    (
        "engine/orchestrator/outcomes.py",
        "_terminalize_swept_coalesce_failure",
        _FORK_GROUP_ID,
    ): "Names the fork group of members already consumed by the swept coalesce.",
    (
        "engine/processor.py",
        "RowProcessor.__init__",
        _BRANCH_CLOSER_MAP,
    ): "Stores the maps and checks that no branch names two destinations; selects no frame.",
    (
        "engine/processor.py",
        "RowProcessor._released_collector_cursor",
        _BRANCH_CLOSER_MAP,
    ): "The one continuation resolver: reads the map only for the frame the own-frame walk selected.",
    (
        "engine/processor.py",
        "RowProcessor._derive_coalesce_from_tokens",
        _BRANCH_CLOSER_MAP,
    ): "Aggregation flush output; an aggregation is refused inside every bound region, so no open scope sits above the fork.",
    (
        "engine/token_traversal.py",
        "TokenTraversalEngine.handle_gate_fork",
        _BRANCH_CLOSER_MAP,
    ): "Routes a just-forked child, whose innermost frame is its own fork.",
    (
        "core/landscape/data_flow/tokens.py",
        "RowTokenRepository.read_committed_expansion",
        _LAST_FRAME,
    ): "Reads the group that a committed expansion gave its own children, then compares every child's whole path; selects no owner.",
    (
        "core/landscape/lineage_text.py",
        "LineageTextFormatter.format",
        _KIND_ACCESSOR,
    ): "Prints a token's branch in the lineage text; selects nothing.",
    ("engine/coalesce_executor.py", "CoalesceExecutor.accept", _KIND_ACCESSOR): _AT_ITS_BARRIER,
    ("engine/row_union_executor.py", "RowUnionExecutor.accept", _KIND_ACCESSOR): _AT_ITS_BARRIER,
    ("engine/row_union_executor.py", "RowUnionExecutor.reconcile_released_group", _KIND_ACCESSOR): _AT_ITS_BARRIER,
    ("engine/row_union_executor.py", "RowUnionExecutor.restore_from_journal", _KIND_ACCESSOR): _AT_ITS_BARRIER,
    ("engine/coalesce_executor.py", "CoalesceExecutor.restore_from_journal", _KIND_ACCESSOR): _NOT_A_TOKEN,
    ("engine/journal_restore.py", "CoalesceJournalRestorer.restore", _KIND_ACCESSOR): _NOT_A_TOKEN,
    (
        "core/landscape/run_status_projection.py",
        "AuditRunStatusProjection.count_failed_coalesce_barrier_rows",
        _KIND_ACCESSOR,
    ): _NOT_A_TOKEN,
    (
        "engine/processor.py",
        "RowProcessor._maybe_coalesce_token",
        _KIND_ACCESSOR,
    ): "Asks only whether the token is on a branch, after the cursor and the current node already named this coalesce.",
    (
        "engine/processor.py",
        "RowProcessor._maybe_row_union_token",
        _KIND_ACCESSOR,
    ): "Asks only whether the token is on a branch, after the cursor and the current node already named this row union.",
    (
        "engine/processor.py",
        "RowProcessor._merged_continuation_cursor",
        _KIND_ACCESSOR,
    ): "Runs after the guarded walk found no bound frame; asks only whether any fork frame remains.",
    (
        "engine/processor.py",
        "RowProcessor._get_gate_destinations",
        _KIND_ACCESSOR,
    ): "Reports the branch names of children a gate just forked; selects no continuation.",
    (
        "engine/processor.py",
        "RowProcessor._derive_coalesce_from_tokens",
        _KIND_ACCESSOR,
    ): "Aggregation flush output; an aggregation is refused inside every bound region, so no open scope sits above the fork.",
    (
        "engine/processor.py",
        "RowProcessor._route_passthrough_results",
        _KIND_ACCESSOR,
    ): "Aggregation flush output: asks whether the buffered tokens are on a branch; the barrier comes from the flush context.",
    (
        "engine/processor.py",
        "RowProcessor._route_transform_results",
        _KIND_ACCESSOR,
    ): "Aggregation flush output: asks whether the expanded tokens are on a branch; the barrier comes from the flush context.",
    (
        "engine/processor.py",
        "RowProcessor._complete_committed_aggregation_residual",
        _KIND_ACCESSOR,
    ): "Rebuilds the expansion frame a committed child was minted with; reads a stored child record.",
    (
        "engine/token_traversal.py",
        "TokenTraversalEngine.handle_gate_fork",
        _KIND_ACCESSOR,
    ): "Routes a just-forked child, whose innermost frame is its own fork.",
    (
        "engine/token_traversal.py",
        "TokenTraversalEngine._mint_expansion",
        _KIND_ACCESSOR,
    ): "Keeps the parent's own cursor on the children of an expansion; asks only whether they are on a branch.",
    (
        "engine/token_traversal.py",
        "TokenTraversalEngine.handle_terminal_token",
        _KIND_ACCESSOR,
    ): "Chooses a sink for a token that has reached the end of its path, from the branch-to-sink map; no barrier is selected.",
    (
        "engine/token_traversal.py",
        "TokenTraversalEngine.process_single_token",
        _KIND_ACCESSOR,
    ): "Checks that a token with no node left has a sink, from the branch-to-sink map; no barrier is selected.",
    (
        "engine/work_items.py",
        "WorkItemFactory.create_continuation",
        _KIND_ACCESSOR,
    ): "Finds the first node of a branch for a child standing at its fork gate, whose innermost frame is its own fork.",
}

_BRANCH_CLOSER_MAPS = frozenset({"_branch_to_coalesce", "_branch_to_row_union"})
_KIND_ACCESSORS = frozenset({"branch_name", "fork_group_id", "expand_group_id"})
_KIND_ACCESSOR_FUNCTIONS = frozenset({"path_branch_name", "path_expand_group_id"})


def _selection_sites(tree: ast.Module) -> set[tuple[str, str]]:
    """Every (qualified function, form) that selects a frame without the guarded walk.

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
                hits.add((owner(node), _LAST_FRAME))
        if isinstance(node, ast.Call):
            name = called_name(node.func)
            if name in selectors:
                hits.add((owner(node), _KIND_ONLY_SELECTOR))
            if name in group_selectors:
                hits.add((owner(node), _FORK_GROUP_ID))
            if name in _KIND_ACCESSOR_FUNCTIONS:
                hits.add((owner(node), _KIND_ACCESSOR))
            if name == "reversed" and node.args and is_path(node.args[0]):
                hits.add((owner(node), _REVERSE_WALK))
        if (
            isinstance(node, ast.comprehension)
            and is_path(node.iter)
            and any(isinstance(part, ast.Attribute) and part.attr in {"FORK", "EXPAND"} for clause in node.ifs for part in ast.walk(clause))
        ):
            hits.add((owner(node), _KIND_FILTER))
        if isinstance(node, ast.Attribute) and node.attr in _BRANCH_CLOSER_MAPS and isinstance(node.ctx, ast.Load):
            hits.add((owner(node), _BRANCH_CLOSER_MAP))
        if isinstance(node, ast.Attribute) and node.attr in _KIND_ACCESSORS and isinstance(node.ctx, ast.Load):
            hits.add((owner(node), _KIND_ACCESSOR))
    return hits


def _tree_sites() -> set[tuple[str, str, str]]:
    sites: set[tuple[str, str, str]] = set()
    for root in _GATED_ROOTS:
        for source in iter_gate_sources(root):
            module = source.path.relative_to(_ROOT).as_posix()
            sites.update((module, function, form) for function, form in _selection_sites(source.tree))
    return sites


def test_lineage_ownership_has_no_unguarded_frame_selection() -> None:
    violations = sorted(_tree_sites() - set(_EXCEPTIONS))
    assert not violations, f"Use innermost_own_frame for lineage ownership: {violations}"


def test_every_exception_still_matches_a_site() -> None:
    """An exception with no matching code would excuse the next wrong read added there."""
    stale = sorted(set(_EXCEPTIONS) - _tree_sites())
    assert not stale, f"Remove exceptions that no longer match any code: {stale}"


@pytest.mark.parametrize(
    ("body", "form"),
    [
        ("return token.lineage_path[-1]", _LAST_FRAME),
        ("path = token.lineage_path\n    return path[-1]", _LAST_FRAME),
        ("return innermost_fork_frame(token.lineage_path)", _KIND_ONLY_SELECTOR),
        ("return pick_fork(token.lineage_path)", _KIND_ONLY_SELECTOR),
        ("return path_fork_group_id(token.lineage_path)", _FORK_GROUP_ID),
        ("return next(f for f in reversed(token.lineage_path) if f.kind is FrameKind.FORK)", _REVERSE_WALK),
        ("return [f for f in token.lineage_path if f.kind is FrameKind.FORK][-1]", _KIND_FILTER),
        ("return self._branch_to_coalesce[token.branch_name]", _BRANCH_CLOSER_MAP),
        ("return token.branch_name", _KIND_ACCESSOR),
        ("return path_branch_name(token.lineage_path)", _KIND_ACCESSOR),
        ("return path_expand_group_id(frames)", _KIND_ACCESSOR),
        ("return sinks[token.fork_group_id]", _KIND_ACCESSOR),
        ("return child.expand_group_id is not None", _KIND_ACCESSOR),
        ("return lookup(token.branch_name, branch_to_row_union=self._branch_to_row_union)", _BRANCH_CLOSER_MAP),
    ],
)
def test_guard_detects_new_unguarded_selection(body: str, form: str) -> None:
    tree = ast.parse(f"from elspeth.contracts.identity import innermost_fork_frame as pick_fork\ndef added(token):\n    {body}\n")
    assert ("added", form) in _selection_sites(tree), body


def test_an_exception_covers_only_its_own_form() -> None:
    """A function excused for one form is still refused when it gains another."""
    tree = ast.parse(
        "class RowProcessor:\n    def _first_bound_frame(self, token):\n"
        "        for frame in reversed(token.lineage_path):\n            pass\n        return token.lineage_path[-1]\n"
    )
    sites = {("engine/processor.py", function, form) for function, form in _selection_sites(tree)}
    assert sites - set(_EXCEPTIONS) == {("engine/processor.py", "RowProcessor._first_bound_frame", _LAST_FRAME)}


def test_guard_accepts_an_additional_guarded_caller() -> None:
    tree = ast.parse("def added(token, release):\n    return innermost_own_frame(token.lineage_path, is_release_group=release)\n")
    assert _selection_sites(tree) == set()


# ── Where a continuation's barrier cursor comes from ─────────────────────────
#
# A work item made with a barrier cursor names the barrier its token must reach
# next. For a token leaving a barrier that answer is the nearest bound frame, and
# two resolvers compute it. A function that makes such a work item either calls
# one of them, or is listed below with the reason its cursor needs no walk.

_CURSOR_KEYWORDS = frozenset({"coalesce_name", "row_union_name", "collector_name"})
_CURSOR_RESOLVERS = frozenset({"_released_collector_cursor", "_merged_continuation_cursor"})
_WORK_ITEM_MAKERS = frozenset({"create", "create_continuation"})

# (module, qualified function) -> why its cursor is not a nearest-bound-frame question.
_CURSOR_EXCEPTIONS: dict[tuple[str, str], str] = {
    (
        "engine/processor.py",
        "RowProcessor._initial_work_item_for_source_token",
    ): "A source token has no lineage frame; the cursor is the source's own configured coalesce.",
    (
        "engine/token_traversal.py",
        "TokenTraversalEngine.handle_gate_fork",
    ): "Routes a just-forked child, whose innermost frame is its own fork.",
    (
        "engine/token_traversal.py",
        "TokenTraversalEngine._mint_expansion",
    ): "Children of an expansion keep the parent's cursor, or take the collector bound to the scope just opened.",
    (
        "engine/processor.py",
        "RowProcessor._route_passthrough_results",
    ): "Aggregation flush output keeps the flush context's cursor; an aggregation is refused inside every bound region.",
    (
        "engine/processor.py",
        "RowProcessor._route_transform_results",
    ): "Aggregation flush output keeps the flush context's cursor; an aggregation is refused inside every bound region.",
    (
        "engine/processor.py",
        "RowProcessor._complete_committed_aggregation_residual",
    ): "Rebuilds the work items of a committed aggregation flush with that flush's cursor; an aggregation is refused inside every bound region.",
    (
        "engine/processor.py",
        "RowProcessor.released_row_union_items",
    ): "Reads the released token's own frame only; the builder refuses a row union inside a scope and a fork inside its branch.",
}


def _cursor_sites(tree: ast.Module) -> tuple[set[str], set[str]]:
    """(functions that make a work item with a barrier cursor, those of them that call a resolver)."""
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}

    def owner(node: ast.AST) -> str:
        names: list[str] = []
        while node in parents:
            node = parents[node]
            if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
                names.append(node.name)
        return ".".join(reversed(names)) or "<module>"

    makers: set[str] = set()
    resolving: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        receiver = node.func.value
        receiver_name = receiver.attr if isinstance(receiver, ast.Attribute) else receiver.id if isinstance(receiver, ast.Name) else ""
        if (
            node.func.attr in _WORK_ITEM_MAKERS
            and receiver_name.endswith("work_items")
            and any(keyword.arg in _CURSOR_KEYWORDS for keyword in node.keywords)
        ):
            makers.add(owner(node))
        if node.func.attr in _CURSOR_RESOLVERS:
            resolving.add(owner(node))
    return makers, makers & resolving


def _tree_cursor_sites() -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    makers: set[tuple[str, str]] = set()
    resolving: set[tuple[str, str]] = set()
    for source in iter_gate_sources(_ROOT / "engine"):
        module = source.path.relative_to(_ROOT).as_posix()
        made, resolved = _cursor_sites(source.tree)
        makers.update((module, function) for function in made)
        resolving.update((module, function) for function in resolved)
    return makers, resolving


def test_every_continuation_cursor_comes_from_a_resolver() -> None:
    makers, resolving = _tree_cursor_sites()
    assert resolving, "the check found no resolver call at all; it no longer reads the tree"
    unresolved = sorted(makers - resolving - set(_CURSOR_EXCEPTIONS))
    assert not unresolved, f"Resolve the barrier cursor with one of {sorted(_CURSOR_RESOLVERS)}: {unresolved}"


def test_every_cursor_exception_still_matches_a_site() -> None:
    makers, resolving = _tree_cursor_sites()
    stale = sorted(set(_CURSOR_EXCEPTIONS) - (makers - resolving))
    assert not stale, f"Remove cursor exceptions that no longer match any code: {stale}"


def test_cursor_check_detects_a_cursor_made_without_a_resolver() -> None:
    made_without = ast.parse(
        "class P:\n    def added(self, token, name):\n"
        "        return self._work_items.create(token=token, current_node_id=None, coalesce_name=name)\n"
    )
    made_with = ast.parse(
        "class P:\n    def added(self, token):\n        c, u, k = self._released_collector_cursor(token)\n"
        "        return self._work_items.create(token=token, current_node_id=None, coalesce_name=c, row_union_name=u, collector_name=k)\n"
    )
    no_cursor = ast.parse(
        "class P:\n    def added(self, token):\n        return self._work_items.create(token=token, current_node_id=None)\n"
    )

    assert _cursor_sites(made_without) == ({"P.added"}, set())
    assert _cursor_sites(made_with) == ({"P.added"}, {"P.added"})
    assert _cursor_sites(no_cursor) == (set(), set())
