"""Check transform evidence before the runtime sees the assembled result.

Every handoff has a site, including the accepted ones. This makes missing
matcher arms observable independently of the number of unresolved producers.
The allowlist admits fixed trees, closed local assembly and bounded integer
expressions. A builder or a cast cannot vouch for a value by name.
"""

from __future__ import annotations

import ast
import hashlib
import math
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from elspeth_lints.core.ast_walker import PythonFileReadError, PythonSyntaxError, walk_function_own_scope, walk_python_files
from elspeth_lints.core.protocols import Category, Finding, RuleContext, RuleMetadata, RuleScope, Severity
from elspeth_lints.rules.audit_evidence.bounded_transform.bindings import Bindings
from elspeth_lints.rules.audit_evidence.bounded_transform.diagnostics import diagnostic_shape, formatted_diagnostic, row_error_sample
from elspeth_lints.rules.audit_evidence.shared import display_path, parent_map

_RULE_ID = "audit_evidence.bounded_transform"
_REASONS = {"TransformErrorReason", "TransformSuccessReason"}
_TYPES = {"TransformResult", *_REASONS}
_FIELDS = {"reason", "success_reason", "context_after"}
_MUTATORS = {"update", "setdefault", "append", "extend", "insert", "clear", "pop", "popitem", "remove", "__setitem__", "__ior__"}
# Standalone lints has no engine dependency. The boundary tests check these
# against the live CredentialTraversalPolicy used by transform_evidence.
_MAX_WIDTH = 512
_MAX_DEPTH = 32
_MAX_NODES = 4096
_MAX_STRING_BYTES = 262_144


@dataclass(frozen=True, slots=True)
class Site:
    path: str
    line: int
    column: int
    role: str
    problem: str | None


def _text_ok(value: str) -> bool:
    try:
        return len(value.encode("utf-8")) <= _MAX_STRING_BYTES
    except UnicodeEncodeError:
        return False


def _literal_problem(value: ast.expr, bindings: Bindings, role: str) -> str | None:
    """Traverse values exactly once, counting the root and category, excluding keys."""
    pending: list[tuple[ast.expr, tuple[str | None, ...]]] = [(value, (role,))]
    remaining = _MAX_NODES
    while pending:
        node, path = pending.pop()
        depth = len(path) - 1
        remaining -= 1
        if remaining < 0 or depth > _MAX_DEPTH:
            return "traversal limit exceeded"
        node = bindings.resolve(node)
        if isinstance(node, ast.JoinedStr) and formatted_diagnostic(node, path, bindings, _MAX_STRING_BYTES):
            continue
        if isinstance(node, ast.Call):
            shape = diagnostic_shape(node, path, bindings, _MAX_WIDTH)
            if shape is not None:
                nodes, levels = shape
                remaining -= nodes
                if remaining < 0 or depth + levels > _MAX_DEPTH:
                    return "traversal limit exceeded"
                continue
        if isinstance(node, ast.IfExp):
            # Both arms must fit even when the predicate is unknown.
            pending.extend(((node.body, path), (node.orelse, path)))
            continue
        if isinstance(node, ast.Dict):
            keys: set[str] = set()
            for key, child in zip(node.keys, node.values, strict=True):
                if key is None and path == ("error",) and row_error_sample(child, bindings):
                    # List, one two-field record per index and the optional omission count.
                    sample_keys = {"row_errors", "row_errors_omitted"}
                    if keys & sample_keys:
                        return "duplicate row sample key"
                    keys.update(sample_keys)
                    remaining -= 2 + 3 * _MAX_WIDTH
                    if remaining < 0 or depth + 3 > _MAX_DEPTH:
                        return "traversal limit exceeded"
                    continue
                if key is not None:
                    key = bindings.resolve(key)
                if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                    return "dynamic key or mapping expansion"
                if not _text_ok(key.value) or key.value == "__evidence_redacted__" or key.value in keys:
                    return "invalid, reserved or duplicate key"
                keys.add(key.value)
                pending.append((child, (*path, key.value)))
            width = len(keys)
        elif isinstance(node, (ast.List, ast.Tuple)):
            width = len(node.elts)
            pending.extend((child, (*path, None)) for child in node.elts)
        else:
            if (
                isinstance(node, ast.UnaryOp)
                and isinstance(node.op, (ast.UAdd, ast.USub))
                and isinstance(node.operand, ast.Constant)
                and type(node.operand.value) in (int, float)
            ):
                node = node.operand
            if not isinstance(node, ast.Constant):
                return f"unproved {type(node).__name__} value"
            scalar = node.value
            if scalar is None or type(scalar) is bool:
                continue
            if type(scalar) is str and _text_ok(scalar):
                continue
            if type(scalar) is int and -(2**53) < scalar < 2**53:
                continue
            if type(scalar) is float and math.isfinite(scalar):
                continue
            return "noncanonical or oversized scalar"
        if width > _MAX_WIDTH:
            return "container width exceeded"
    return None


def _reason_problem(value: ast.expr | None, bindings: Bindings, role: str = "error") -> str | None:
    if value is not None:
        value = bindings.resolve(value)
    if isinstance(value, ast.Dict):
        return _literal_problem(value, bindings, role)
    return f"unproved {type(value).__name__} mapping"


def _factory_problem(call: ast.Call, role: str, bindings: Bindings) -> str | None:
    if any(kw.arg is None for kw in call.keywords) or any(isinstance(arg, ast.Starred) for arg in call.args):
        return "unresolved argument expansion"
    if role == "TransformResult":
        return "direct construction outside factories"
    if role in _REASONS:
        if call.args:
            return "unresolved reason constructor arguments"
        return _literal_problem(
            ast.Dict(keys=[ast.Constant(kw.arg) for kw in call.keywords], values=[kw.value for kw in call.keywords]),
            bindings,
            "success" if role == "TransformSuccessReason" else "error",
        )
    if role not in {"error", "success", "success_multi", "success_empty"}:
        return "unrecognized result factory"
    if role == "error" and call.args:
        return _reason_problem(call.args[0], bindings)
    field = "reason" if role == "error" else "success_reason"
    return _reason_problem(
        next((kw.value for kw in call.keywords if kw.arg == field), None), bindings, "error" if role == "error" else "success"
    )


def _target(node: ast.expr, aliases: dict[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _evidence_access(node: ast.expr) -> bool:
    while True:
        if isinstance(node, ast.Subscript):
            node = node.value
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
            node = node.func.value
        else:
            break
    return isinstance(node, ast.Attribute) and node.attr in _FIELDS


def _reason_annotation(annotation: ast.expr | None, aliases: dict[str, str]) -> str | None:
    if annotation is None:
        return None
    names: set[str] = set()
    for part in ast.walk(annotation):
        if isinstance(part, (ast.Name, ast.Attribute)):
            target = _target(part, aliases)
            if target is not None and target in _REASONS:
                names.add(target)
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            names.update(name for name in _REASONS if name in part.value or aliases.get(part.value) == name)
    if len(names) == 1:
        return "success" if "TransformSuccessReason" in names else "error"
    return "ambiguous" if names else None


def _exception_initializer(node: ast.expr, parents: dict[int, ast.AST]) -> bool:
    """A direct exception field initializer is transport. Inspect any later result handoff."""
    if not (isinstance(node, ast.Attribute) and node.attr == "reason" and isinstance(node.value, ast.Name)):
        return False
    assignment = parents[id(node)]
    if not isinstance(assignment, (ast.Assign, ast.AnnAssign)):
        return False
    method = parents[id(assignment)]
    if not isinstance(method, ast.FunctionDef) or method.name != "__init__":
        return False
    args = method.args.posonlyargs + method.args.args
    owner = parents[id(method)]
    return bool(
        args
        and args[0].arg == node.value.id
        and isinstance(owner, ast.ClassDef)
        and len(owner.bases) == 1
        and ast.unparse(owner.bases[0]) in {"Exception", "ValueError", "httpx.HTTPError"}
    )


def inspect_tree(tree: ast.Module, path: str) -> Iterator[Site]:
    """Overapproximate imported targets, including aliases in nested scopes.

    Imports select candidates only. No import, annotation or helper name
    confers permission to pass a dynamic value.
    """
    parents = parent_map(tree)
    bindings = Bindings(tree, parents)
    aliases = {item.asname: item.name for item in ast.walk(tree) if isinstance(item, ast.alias) and item.asname and item.name in _TYPES}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            role = _target(node.func, aliases)
            if isinstance(node.func, ast.Attribute) and _evidence_access(node.func.value) and node.func.attr in _MUTATORS:
                yield Site(path, node.lineno, node.col_offset, "mutation", "mutable evidence method")
            if role not in _TYPES and not (isinstance(node.func, ast.Attribute) and _target(node.func.value, aliases) == "TransformResult"):
                continue
            assert role is not None
            yield Site(path, node.lineno, node.col_offset, role, _factory_problem(node, role, bindings))
            for kw in node.keywords:
                if kw.arg == "context_after":
                    problem = None if isinstance(kw.value, ast.Constant) and kw.value.value is None else "unproved completion context"
                    yield Site(path, kw.lineno, kw.col_offset, "context", problem)
        elif isinstance(node, ast.AnnAssign) and node.value is not None and (kind := _reason_annotation(node.annotation, aliases)):
            problem = (
                None if isinstance(node.value, ast.Constant) and node.value.value is None else _reason_problem(node.value, bindings, kind)
            )
            yield Site(path, node.lineno, node.col_offset, "assignment", problem)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (kind := _reason_annotation(node.returns, aliases)):
            returns = [stmt.value for stmt in walk_function_own_scope(node) if isinstance(stmt, ast.Return)]
            problem = next(
                (
                    issue
                    for value in returns
                    if value is not None and not (isinstance(value, ast.Constant) and value.value is None)
                    if (issue := _reason_problem(value, bindings, kind))
                ),
                None,
            )
            yield Site(path, node.lineno, node.col_offset, "builder", problem)
        elif isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
            if isinstance(node.ctx, (ast.Store, ast.Del)) and _evidence_access(node):
                problem = None if _exception_initializer(node, parents) else "direct evidence write"
                yield Site(path, node.lineno, node.col_offset, "write", problem)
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
                    _evidence_access(node)
                    or _target(node, aliases) in _TYPES
                    or (isinstance(node, ast.Attribute) and _evidence_access(node.value))
                )
            ):
                yield Site(path, node.lineno, node.col_offset, "escape", "aliased evidence or factory")


def inspect_root(root: Path) -> Iterator[Site]:
    """Accept the repository, source, plugin or isolated fixture root."""
    plugin_root = next(
        (root / suffix for suffix in ("src/elspeth/plugins", "elspeth/plugins", "plugins") if (root / suffix).is_dir()), root
    )
    for item in walk_python_files(plugin_root):
        path = display_path(item.path, root)
        if isinstance(item, PythonSyntaxError):
            yield Site(path, item.line, item.column, "parse-error", item.message)
            continue
        if isinstance(item, PythonFileReadError):
            yield Site(path, 0, 0, "read-error", item.message)
            continue
        yield from inspect_tree(item.tree, path)


class BoundedTransformRule:
    id: str = _RULE_ID
    scope: RuleScope = RuleScope.WHOLE_REPO
    metadata: RuleMetadata = RuleMetadata(
        id=_RULE_ID,
        name="Bounded transform evidence",
        description="Inspect plugin success, error and context producers for unbounded values and late writes.",
        severity=Severity.ERROR,
        category=Category.AUDIT_EVIDENCE,
        cwe=(),
        scope=RuleScope.WHOLE_REPO,
        path_filter=r".*\.py$",
        examples_violation_count=2,
        examples_clean_count=1,
    )

    def analyze(self, tree: ast.AST, file_path: Path, context: RuleContext) -> Iterator[Finding]:
        sites = (
            inspect_tree(tree, display_path(file_path, context.root))
            if isinstance(tree, ast.Module) and file_path.suffix == ".py"
            else inspect_root(context.root)
        )
        for site in sites:
            if site.problem is None:
                continue
            identity = f"{self.id}|{site.path}|{site.line}|{site.column}|{site.role}"
            # The CLI deduplicates these diagnostics against its prewalk.
            diagnostic = site.role in {"parse-error", "read-error"}
            yield Finding(
                rule_id=site.role if diagnostic else self.id,
                file_path=site.path,
                line=site.line,
                column=site.column,
                message=site.problem if diagnostic else f"{site.role} evidence: {site.problem}",
                fingerprint=hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16],
                suggestion=None if diagnostic else "Assemble fixed or validated bounded evidence before handoff.",
            )


RULE = BoundedTransformRule()
