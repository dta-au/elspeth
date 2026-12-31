"""Portable SQLite insert-builder rule implementation."""

from __future__ import annotations

import ast
import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

from elspeth_lints.core.ast_dump import stable_ast_dump
from elspeth_lints.core.protocols import Finding, RuleContext, RuleMetadata, RuleScope
from elspeth_lints.rules.contract_invariants.portable_sqlite_insert.metadata import RULE_ID, RULE_METADATA, SUGGESTION

_SQLITE_INSERT_MODULE = "sqlalchemy.dialects.sqlite"
_POSTGRESQL_INSERT_MODULE = "sqlalchemy.dialects.postgresql"
_SUPPORTED_DIALECTS = frozenset({"sqlite", "postgresql"})


@dataclass(frozen=True, slots=True)
class PortableSQLiteInsertRule:
    """Reject SQLite insert usage without an explicit PostgreSQL dispatch."""

    id: str = RULE_ID
    scope: RuleScope = RuleScope.INCREMENTAL
    metadata: RuleMetadata = RULE_METADATA

    def analyze(self, tree: ast.AST, file_path: Path, context: RuleContext) -> list[Finding]:
        """Analyze one Python module for SQLite-only insert builders."""
        return find_portable_sqlite_insert_findings(tree, _display_path(file_path, context.root))


def find_portable_sqlite_insert_findings(tree: ast.AST, file_path: str) -> list[Finding]:
    """Return findings for unpaired SQLite insert usage and misbound dialect branches."""
    bindings = _import_bindings(tree)
    sqlite_imports = _insert_imports(tree, module=_SQLITE_INSERT_MODULE)
    sqlite_module_calls = _insert_module_calls(tree, bindings, module=_SQLITE_INSERT_MODULE)
    references = _builder_references(tree, bindings)
    if not sqlite_imports and all(reference.dialect != "sqlite" for reference in references.values()):
        return []

    postgresql_imports = _insert_imports(tree, module=_POSTGRESQL_INSERT_MODULE)
    postgresql_module_calls = _insert_module_calls(tree, bindings, module=_POSTGRESQL_INSERT_MODULE)
    compared_dialects = _compared_dialect_names(tree)
    if (not postgresql_imports and not postgresql_module_calls) or not _SUPPORTED_DIALECTS.issubset(compared_dialects):
        findings = [_import_finding(file_path=file_path, node=node) for node in sqlite_imports]
        findings.extend(_module_call_finding(file_path=file_path, node=node) for node in sqlite_module_calls)
        return sorted(findings, key=lambda finding: (finding.line, finding.column))

    dispatch = _DialectDispatchVisitor(file_path, _dialect_name_aliases(tree), references)
    dispatch.visit(tree)
    return sorted(dispatch.all_findings(), key=lambda finding: (finding.line, finding.column))


def _insert_imports(tree: ast.AST, *, module: str) -> list[ast.ImportFrom]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == module and any(alias.name == "insert" for alias in node.names)
    ]


def _import_bindings(tree: ast.AST) -> dict[ast.expr, dict[str, str]]:
    """Map each name and attribute to the import bindings visible in its lexical scope."""
    visitor = _ImportBindingVisitor()
    visitor.visit(tree)
    return visitor.bindings


class _ScopeImportCollector(ast.NodeVisitor):
    """Collect import bindings owned by one lexical scope."""

    def __init__(self) -> None:
        self.bindings: dict[str, str] = {}
        self.conflicted: set[str] = set()

    def _bind(self, name: str, target: str) -> None:
        if self.bindings.get(name, target) != target:
            self.conflicted.add(name)
        self.bindings[name] = target

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.asname is not None:
                self._bind(alias.asname, alias.name)
            else:
                root = alias.name.partition(".")[0]
                self._bind(root, root)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module is None or node.level != 0:
            return
        for alias in node.names:
            if alias.name != "*":
                self._bind(alias.asname or alias.name, f"{node.module}.{alias.name}")

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        return

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        return

    def visit_Lambda(self, node: ast.Lambda) -> None:
        return

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        return


@dataclass(frozen=True, slots=True)
class _BindingScope:
    kind: str
    inherited: dict[str, str]
    resolved: dict[str, str]


class _ImportBindingVisitor(ast.NodeVisitor):
    """Record import bindings at names and attributes while preserving lexical-scope ownership."""

    def __init__(self) -> None:
        self.bindings: dict[ast.expr, dict[str, str]] = {}
        self._scopes: list[_BindingScope] = []

    def visit_Module(self, node: ast.Module) -> None:
        self._visit_scope(node.body, kind="module")

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function_definition(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function_definition(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._visit_arguments(node.args)
        self._visit_scope([node.body], kind="function")

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for base in node.bases:
            self.visit(base)
        for keyword in node.keywords:
            self.visit(keyword)
        for type_param in node.type_params:
            self.visit(type_param)
        self._visit_scope(node.body, kind="class")

    def visit_Name(self, node: ast.Name) -> None:
        if self._scopes:
            self.bindings[node] = self._scopes[-1].resolved

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if self._scopes:
            self.bindings[node] = self._scopes[-1].resolved
        self.generic_visit(node)

    def _visit_function_definition(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        self._visit_arguments(node.args)
        if node.returns is not None:
            self.visit(node.returns)
        for type_param in node.type_params:
            self.visit(type_param)
        self._visit_scope(node.body, kind="function")

    def _visit_arguments(self, arguments: ast.arguments) -> None:
        for argument in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs):
            if argument.annotation is not None:
                self.visit(argument.annotation)
        for optional_argument in (arguments.vararg, arguments.kwarg):
            if optional_argument is not None and optional_argument.annotation is not None:
                self.visit(optional_argument.annotation)
        for default in (*arguments.defaults, *(default for default in arguments.kw_defaults if default is not None)):
            self.visit(default)

    def _visit_scope(self, body: list[ast.stmt] | list[ast.expr], *, kind: str) -> None:
        inherited = self._child_scope_bindings()
        collector = _ScopeImportCollector()
        for node in body:
            collector.visit(node)

        resolved = dict(inherited)
        resolved.update(collector.bindings)
        for name in collector.conflicted:
            resolved.pop(name, None)

        self._scopes.append(_BindingScope(kind=kind, inherited=inherited, resolved=resolved))
        for node in body:
            self.visit(node)
        self._scopes.pop()

    def _child_scope_bindings(self) -> dict[str, str]:
        if not self._scopes:
            return {}
        parent = self._scopes[-1]
        # Class bodies execute in their enclosing scope, but class-local names
        # are not closure bindings inherited by methods or nested classes.
        return dict(parent.inherited if parent.kind == "class" else parent.resolved)


def _insert_module_calls(tree: ast.AST, bindings: dict[ast.expr, dict[str, str]], *, module: str) -> list[ast.Call]:
    """Return calls that reach ``<module>.insert`` through an imported module binding."""
    target = f"{module}.insert"
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and _dotted_target(node.func, bindings.get(node.func, {})) == target
    ]


def _dotted_target(expression: ast.expr, bindings: dict[str, str]) -> str | None:
    """Resolve a name or attribute chain to its import-derived dotted path."""
    parts: list[str] = []
    node = expression
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    base = bindings.get(node.id)
    if base is None:
        return None
    parts.append(base)
    return ".".join(reversed(parts))


def _compared_dialect_names(tree: ast.AST) -> frozenset[str]:
    aliases = _dialect_name_aliases(tree)
    compared: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        operands = [node.left, *node.comparators]
        for left, right in pairwise(operands):
            if _is_dialect_name_expression(left, aliases):
                compared.update(_dialect_literals(right))
            if _is_dialect_name_expression(right, aliases):
                compared.update(_dialect_literals(left))
    return frozenset(compared)


def _dialect_name_aliases(tree: ast.AST) -> frozenset[str]:
    """Return the names and attributes assigned from a dialect name, directly or through another alias."""
    assignments: list[tuple[str, ast.expr]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            assignments.extend((ast.unparse(target), node.value) for target in targets if isinstance(target, (ast.Name, ast.Attribute)))
        elif isinstance(node, ast.NamedExpr):
            assignments.append((node.target.id, node.value))
    aliases: frozenset[str] = frozenset()
    while True:
        extended = frozenset(target for target, value in assignments if _is_dialect_name_expression(value, aliases))
        if extended == aliases:
            return aliases
        aliases = extended


def _is_dialect_name_expression(node: ast.expr, aliases: frozenset[str]) -> bool:
    return _is_direct_dialect_name(node) or (isinstance(node, (ast.Name, ast.Attribute)) and ast.unparse(node) in aliases)


def _is_direct_dialect_name(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Attribute) and node.attr == "name" and isinstance(node.value, ast.Attribute) and node.value.attr == "dialect"
    )


@dataclass(frozen=True, slots=True)
class _BuilderReference:
    name: str
    dialect: str


def _builder_references(tree: ast.AST, bindings: dict[ast.expr, dict[str, str]]) -> dict[ast.expr, _BuilderReference]:
    """Map each expression that names a dialect insert builder, called or not, to that builder."""
    owners = {f"{_SQLITE_INSERT_MODULE}.insert": "sqlite", f"{_POSTGRESQL_INSERT_MODULE}.insert": "postgresql"}
    references: dict[ast.expr, _BuilderReference] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Name, ast.Attribute)):
            continue
        target = _dotted_target(node, bindings.get(node, {}))
        if target in owners:
            references[node] = _BuilderReference(ast.unparse(node), owners[target])
    return references


class _DialectDispatchVisitor(ast.NodeVisitor):
    """Check every builder reference against the dialects its own branch admits.

    A guard's body rebinds the admitted dialects to the one it selects; its
    ``else`` arm removes that dialect from those already admitted. A SQLite
    builder must sit in a SQLite-only branch, and the outermost function that
    holds it must also name a PostgreSQL builder for each such branch: a
    complete dispatch elsewhere in the module says nothing about this one.
    """

    def __init__(self, file_path: str, aliases: frozenset[str], references: dict[ast.expr, _BuilderReference]) -> None:
        self._file_path = file_path
        self._aliases = aliases
        self._references = references
        self._admitted = _SUPPORTED_DIALECTS
        self._function: ast.AST | None = None
        self._findings: dict[ast.AST | None, list[Finding]] = {}
        self._builders: dict[ast.AST | None, dict[str, list[ast.expr]]] = {}

    def all_findings(self) -> list[Finding]:
        findings = [finding for owned in self._findings.values() for finding in owned]
        for function, builders in self._builders.items():
            # A misbound branch already reported is why the counts differ.
            if function not in self._findings and len(builders["sqlite"]) > len(builders["postgresql"]):
                findings.extend(_unpaired_dispatch_finding(file_path=self._file_path, node=node) for node in builders["sqlite"])
        return findings

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_If(self, node: ast.If) -> None:
        self._visit_branches(node.test, node.body, node.orelse)

    def visit_IfExp(self, node: ast.IfExp) -> None:
        self._visit_branches(node.test, [node.body], [node.orelse])

    def visit_Name(self, node: ast.Name) -> None:
        self._check_reference(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self._check_reference(node)
        self.generic_visit(node)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        outer = self._function
        if outer is None:
            self._function = node
        self.generic_visit(node)
        self._function = outer

    def _visit_branches(self, test: ast.expr, body: Sequence[ast.AST], orelse: Sequence[ast.AST]) -> None:
        admitted = self._admitted
        selected = _single_dialect_guard(test, self._aliases)
        self.visit(test)
        self._admitted = admitted if selected is None else frozenset({selected})
        for child in body:
            self.visit(child)
        self._admitted = admitted if selected is None else admitted - {selected}
        for child in orelse:
            self.visit(child)
        self._admitted = admitted

    def _check_reference(self, node: ast.expr) -> None:
        reference = self._references.get(node)
        if reference is None:
            return
        self._builders.setdefault(self._function, {"sqlite": [], "postgresql": []})[reference.dialect].append(node)
        if self._admitted == {reference.dialect}:
            return
        if self._admitted == _SUPPORTED_DIALECTS:
            # An unguarded PostgreSQL builder is the fall-through arm of a
            # SQLite guard that already returned.
            if reference.dialect == "sqlite":
                self._findings.setdefault(self._function, []).append(_unguarded_builder_finding(file_path=self._file_path, node=node))
            return
        self._findings.setdefault(self._function, []).append(
            _misbound_branch_finding(
                file_path=self._file_path,
                node=node,
                branch_dialect=next(iter(self._admitted), "unsupported"),
                builder_name=reference.name,
                builder_dialect=reference.dialect,
            )
        )


def _single_dialect_guard(test: ast.expr, aliases: frozenset[str]) -> str | None:
    """Return the sole supported dialect a branch guard selects, if statically known."""
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
        return None
    op = test.ops[0]
    if not isinstance(op, (ast.Eq, ast.In)):
        return None
    left, right = test.left, test.comparators[0]
    if _is_dialect_name_expression(left, aliases):
        literals = _dialect_literals(right)
    elif isinstance(op, ast.Eq) and _is_dialect_name_expression(right, aliases):
        literals = _dialect_literals(left)
    else:
        return None
    if len(literals) != 1:
        return None
    return next(iter(literals))


def _dialect_literals(node: ast.expr) -> set[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value} if node.value in _SUPPORTED_DIALECTS else set()
    if isinstance(node, (ast.List, ast.Set, ast.Tuple)):
        values: set[str] = set()
        for element in node.elts:
            values.update(_dialect_literals(element))
        return values
    return set()


def _import_finding(*, file_path: str, node: ast.ImportFrom) -> Finding:
    return _node_finding(
        file_path=file_path,
        node=node,
        message=(
            "SQLite-specific insert import has no complete PostgreSQL counterpart and explicit "
            "sqlite/postgresql dialect dispatch in this module."
        ),
    )


def _module_call_finding(*, file_path: str, node: ast.Call) -> Finding:
    return _node_finding(
        file_path=file_path,
        node=node,
        message=(
            "SQLite-specific insert builder call has no complete PostgreSQL counterpart and explicit "
            "sqlite/postgresql dialect dispatch in this module."
        ),
    )


def _unguarded_builder_finding(*, file_path: str, node: ast.expr) -> Finding:
    return _node_finding(
        file_path=file_path,
        node=node,
        message="SQLite insert builder is reachable outside a branch that selects the sqlite dialect.",
    )


def _unpaired_dispatch_finding(*, file_path: str, node: ast.expr) -> Finding:
    return _node_finding(
        file_path=file_path,
        node=node,
        message="SQLite insert builder has no PostgreSQL insert builder paired with it in the same function.",
    )


def _misbound_branch_finding(*, file_path: str, node: ast.expr, branch_dialect: str, builder_name: str, builder_dialect: str) -> Finding:
    return _node_finding(
        file_path=file_path,
        node=node,
        message=(
            f"Dialect branch for {branch_dialect!r} invokes the {builder_dialect} insert builder "
            f"{builder_name!r}; bind each dialect branch to the insert builder it actually executes."
        ),
    )


def _node_finding(*, file_path: str, node: ast.ImportFrom | ast.expr, message: str) -> Finding:
    lineno = node.lineno
    col_offset = node.col_offset
    payload = f"{RULE_ID}|{file_path}|{lineno}|{col_offset}|{stable_ast_dump(node)}"
    return Finding(
        rule_id=RULE_ID,
        file_path=file_path,
        line=lineno,
        column=col_offset,
        message=message,
        fingerprint=hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16],
        severity=RULE_METADATA.severity,
        suggestion=SUGGESTION,
    )


def _display_path(file_path: Path, root: Path) -> str:
    try:
        return file_path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return file_path.as_posix()


RULE = PortableSQLiteInsertRule()
