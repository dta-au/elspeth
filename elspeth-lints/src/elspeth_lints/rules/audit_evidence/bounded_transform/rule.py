"""Stop new plugin evidence whose size the source does not bound.

The runtime enforces the byte limits. This rule points at a new producer
before a large input finds it: every place that hands evidence to a transform
result is a site, and a site is proved only when its values are written out,
excerpted or counted. Sites that are not proved are counted per file against
``UNPROVED_SITES``, so the count can fall but not rise.

A count shows new sites only. It does not show more evidence added at a site
that is already counted, or a dictionary passed to a parse exception that a
counted site later hands over. The runtime limits cover both.
"""

from __future__ import annotations

import ast
import hashlib
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path

from elspeth_lints.core.ast_walker import PythonFileReadError, PythonSyntaxError, walk_function_own_scope, walk_python_files
from elspeth_lints.core.protocols import Category, Finding, RuleContext, RuleMetadata, RuleScope, Severity
from elspeth_lints.rules.audit_evidence.bounded_transform.baseline import UNPROVED_SITES
from elspeth_lints.rules.audit_evidence.shared import display_path, parent_map

_RULE_ID = "audit_evidence.bounded_transform"
_REASONS = {"TransformErrorReason", "TransformSuccessReason"}
_TYPES = {"TransformResult", *_REASONS}
_FIELDS = {"reason", "success_reason", "context_after"}
_MUTATORS = {"update", "setdefault", "append", "extend", "insert", "clear", "pop", "popitem", "remove", "__setitem__", "__ior__"}
# elspeth.contracts.evidence_excerpt keeps each result inside the diagnostic limits, whatever they are given.
_DIAGNOSTICS = {"parse-error", "read-error"}
_HELPERS = {
    "evidence_count",
    "evidence_field",
    "evidence_fields",
    "evidence_index",
    "evidence_type",
    "evidence_type_name",
    "excerpt_text",
}


@dataclass(frozen=True, slots=True)
class Site:
    path: str
    line: int
    column: int
    role: str
    problem: str | None


def _literal_problem(value: ast.expr, helpers: frozenset[str]) -> str | None:
    """Accept values written out in the source, excerpt helper calls and ``len``."""
    pending = [value]
    while pending:
        node = pending.pop()
        if isinstance(node, ast.Dict):
            for key, child in zip(node.keys, node.values, strict=True):
                if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                    return "dynamic key or mapping expansion"
                pending.append(child)
        elif isinstance(node, (ast.List, ast.Tuple)):
            pending.extend(node.elts)
        elif isinstance(node, ast.JoinedStr):
            pending.extend(node.values)
        elif isinstance(node, ast.FormattedValue) and node.format_spec is None:
            pending.append(node.value)
        elif isinstance(node, ast.IfExp):
            pending.extend((node.body, node.orelse))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in helpers:
            continue
        elif not isinstance(node, ast.Constant):
            return f"unproved {type(node).__name__} value"
    return None


def _reason_problem(value: ast.expr | None, helpers: frozenset[str]) -> str | None:
    if isinstance(value, ast.Dict):
        return _literal_problem(value, helpers)
    return f"unproved {type(value).__name__} mapping"


def _factory_problem(call: ast.Call, role: str, helpers: frozenset[str]) -> str | None:
    if any(kw.arg is None for kw in call.keywords) or any(isinstance(arg, ast.Starred) for arg in call.args):
        return "unresolved argument expansion"
    if role == "TransformResult":
        return "direct construction outside factories"
    if role in _REASONS:
        if call.args:
            return "unresolved reason constructor arguments"
        return next((problem for kw in call.keywords if (problem := _literal_problem(kw.value, helpers))), None)
    if role not in {"error", "success", "success_multi", "success_empty"}:
        return "unrecognized result factory"
    if role == "error" and call.args:
        return _reason_problem(call.args[0], helpers)
    field = "reason" if role == "error" else "success_reason"
    return _reason_problem(next((kw.value for kw in call.keywords if kw.arg == field), None), helpers)


def _helper_names(tree: ast.Module) -> frozenset[str]:
    """``len`` and the excerpt helpers this module imports, unless the module binds the name again."""
    imported = {
        item.asname or item.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "elspeth.contracts.evidence_excerpt"
        for item in node.names
        if item.name in _HELPERS
    }
    rebound = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load)}
    rebound.update(node.name for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)))
    rebound.update(node.arg for node in ast.walk(tree) if isinstance(node, ast.arg))
    return frozenset({*imported, "len"} - rebound)


def _target(node: ast.expr, aliases: dict[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _evidence_access(node: ast.expr, others: frozenset[str]) -> bool:
    while True:
        if isinstance(node, ast.Subscript):
            node = node.value
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
            node = node.func.value
        else:
            break
    return isinstance(node, ast.Attribute) and node.attr in _FIELDS and not (isinstance(node.value, ast.Name) and node.value.id in others)


def _reason_annotation(annotation: ast.expr | None, aliases: dict[str, str]) -> bool:
    if annotation is None:
        return False
    for part in ast.walk(annotation):
        if isinstance(part, (ast.Name, ast.Attribute)):
            target = _target(part, aliases)
            if target in _REASONS:
                return True
        if (
            isinstance(part, ast.Constant)
            and isinstance(part.value, str)
            and any(name in part.value or aliases.get(part.value) == name for name in _REASONS)
        ):
            return True
    return False


def _other_receivers(tree: ast.Module) -> frozenset[str]:
    """Names that never hold a result here: ``self``, and names bound only by an except clause."""
    caught = {node.name for node in ast.walk(tree) if isinstance(node, ast.ExceptHandler) and node.name}
    bound = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
    bound.update(node.arg for node in ast.walk(tree) if isinstance(node, ast.arg))
    return frozenset({"self", *(caught - bound)})


def _names_results(tree: ast.Module) -> bool:
    """Whether the module names a result or reason type at all. Other code may use ``reason`` freely."""
    return any(
        (isinstance(node, ast.alias) and node.name in _TYPES)
        or (isinstance(node, ast.Name) and node.id in _TYPES)
        or (isinstance(node, ast.Attribute) and node.attr in _TYPES)
        for node in ast.walk(tree)
    )


def inspect_tree(tree: ast.Module, path: str) -> Iterator[Site]:
    """Overapproximate imported targets, including aliases in nested scopes.

    Imports select candidates only. No import, annotation or helper name
    confers permission to pass a dynamic value.
    """
    if not _names_results(tree):
        return
    parents = parent_map(tree)
    others = _other_receivers(tree)
    helpers = _helper_names(tree)
    aliases = {item.asname: item.name for item in ast.walk(tree) if isinstance(item, ast.alias) and item.asname and item.name in _TYPES}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            role = _target(node.func, aliases)
            if isinstance(node.func, ast.Attribute) and _evidence_access(node.func.value, others) and node.func.attr in _MUTATORS:
                yield Site(path, node.lineno, node.col_offset, "mutation", "mutable evidence method")
            if role not in _TYPES and not (isinstance(node.func, ast.Attribute) and _target(node.func.value, aliases) == "TransformResult"):
                continue
            assert role is not None
            yield Site(path, node.lineno, node.col_offset, role, _factory_problem(node, role, helpers))
            for kw in node.keywords:
                if kw.arg == "context_after":
                    problem = None if isinstance(kw.value, ast.Constant) and kw.value.value is None else "unproved completion context"
                    yield Site(path, kw.lineno, kw.col_offset, "context", problem)
        elif isinstance(node, ast.AnnAssign) and node.value is not None and _reason_annotation(node.annotation, aliases):
            problem = None if isinstance(node.value, ast.Constant) and node.value.value is None else _reason_problem(node.value, helpers)
            yield Site(path, node.lineno, node.col_offset, "assignment", problem)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _reason_annotation(node.returns, aliases):
            returns = [stmt.value for stmt in walk_function_own_scope(node) if isinstance(stmt, ast.Return)]
            problem = next(
                (
                    issue
                    for value in returns
                    if value is not None and not (isinstance(value, ast.Constant) and value.value is None)
                    if (issue := _reason_problem(value, helpers))
                ),
                None,
            )
            yield Site(path, node.lineno, node.col_offset, "builder", problem)
        elif isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
            if isinstance(node.ctx, (ast.Store, ast.Del)) and _evidence_access(node, others):
                yield Site(path, node.lineno, node.col_offset, "write", "direct evidence write")
            if not isinstance(node.ctx, ast.Load):
                continue
            parent = parents[id(node)]
            if (
                isinstance(node, ast.Attribute)
                and _target(node.value, aliases) == "TransformResult"
                and not (isinstance(parent, ast.Call) and parent.func is node)
            ):
                yield Site(path, node.lineno, node.col_offset, "escape", "aliased evidence or factory")
                continue
            if (
                isinstance(parent, (ast.Assign, ast.AnnAssign, ast.NamedExpr))
                and parent.value is node
                and (
                    _evidence_access(node, others)
                    or _target(node, aliases) in _TYPES
                    or (isinstance(node, ast.Attribute) and _evidence_access(node.value, others))
                )
            ):
                yield Site(path, node.lineno, node.col_offset, "escape", "aliased evidence or factory")


def _plugin_root(root: Path) -> Path:
    """Accept the repository, source, plugin or isolated fixture root."""
    return next((root / suffix for suffix in ("src/elspeth/plugins", "elspeth/plugins", "plugins") if (root / suffix).is_dir()), root)


def inspect_root(root: Path) -> Iterator[Site]:
    """Yield every site under the plugin root, including the proved ones."""
    for item in walk_python_files(_plugin_root(root)):
        path = display_path(item.path, root)
        if isinstance(item, PythonSyntaxError):
            yield Site(path, item.line, item.column, "parse-error", item.message)
            continue
        if isinstance(item, PythonFileReadError):
            yield Site(path, 0, 0, "read-error", item.message)
            continue
        yield from inspect_tree(item.tree, path)


def unproved_counts(root: Path) -> dict[str, int]:
    """Count unproved sites by path below the plugin root, with a zero for each other scanned file."""
    prefix = display_path(_plugin_root(root) / "x", root).removesuffix("x")
    counts = {display_path(item.path, root).removeprefix(prefix): 0 for item in walk_python_files(_plugin_root(root))}
    for site in inspect_root(root):
        if site.problem is not None and site.role not in _DIAGNOSTICS:
            counts[site.path.removeprefix(prefix)] += 1
    return counts


def _changed_sites(root: Path) -> Iterator[Site]:
    """Report files whose unproved count differs from the baseline."""
    prefix = display_path(_plugin_root(root) / "x", root).removesuffix("x")
    counts = unproved_counts(root)
    if not counts:
        yield Site(prefix or ".", 1, 0, "baseline", "no plugin source under this root")
    elif counts.keys() & UNPROVED_SITES.keys():
        for name in sorted(UNPROVED_SITES.keys() - counts.keys()):
            yield Site(prefix + name, 1, 0, "baseline", "this file is gone: remove it from UNPROVED_SITES")
    for site in inspect_root(root):
        if site.role in _DIAGNOSTICS:
            yield site
            continue
        name = site.path.removeprefix(prefix)
        allowed = UNPROVED_SITES.get(name, 0)
        if site.problem is not None and counts[name] > allowed:
            yield replace(site, problem=f"{site.problem} ({counts[name]} unproved sites in this file, baseline {allowed})")
    for name, count in counts.items():
        allowed = UNPROVED_SITES.get(name, 0)
        if count < allowed:
            yield Site(prefix + name, 1, 0, "baseline", f"{count} unproved sites, below the baseline of {allowed}: lower UNPROVED_SITES")


class BoundedTransformRule:
    id: str = _RULE_ID
    scope: RuleScope = RuleScope.WHOLE_REPO
    metadata: RuleMetadata = RuleMetadata(
        id=_RULE_ID,
        name="Bounded transform evidence",
        description="Stop new plugin success, error and context evidence whose size the source does not bound.",
        severity=Severity.ERROR,
        category=Category.AUDIT_EVIDENCE,
        cwe=("CWE-770",),
        scope=RuleScope.WHOLE_REPO,
        path_filter=r".*\.py$",
        examples_violation_count=2,
        examples_clean_count=1,
    )

    def analyze(self, tree: ast.AST, file_path: Path, context: RuleContext) -> Iterator[Finding]:
        """Report every unproved site of one syntax tree, or a whole root against the baseline."""
        sites = (
            inspect_tree(tree, display_path(file_path, context.root))
            if isinstance(tree, ast.Module) and file_path.suffix == ".py"
            else _changed_sites(context.root)
        )
        for site in sites:
            if site.problem is None:
                continue
            identity = f"{self.id}|{site.path}|{site.line}|{site.column}|{site.role}"
            # The CLI deduplicates these diagnostics against its prewalk.
            diagnostic = site.role in _DIAGNOSTICS
            yield Finding(
                rule_id=site.role if diagnostic else self.id,
                file_path=site.path,
                line=site.line,
                column=site.column,
                message=site.problem if diagnostic else f"{site.role} evidence: {site.problem}",
                fingerprint=hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16],
                suggestion=None if diagnostic else "Excerpt or count the value (elspeth.contracts.evidence_excerpt) before handoff.",
            )


RULE = BoundedTransformRule()
