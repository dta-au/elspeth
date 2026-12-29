"""Source-only resolution for the web error-code census.

A parameter introduces edges to its default and callers' arguments. Those
expressions are themselves census sites, so unknown inputs are reported where
they enter the chain and a literal is checked in the module that supplied it.

Track local alternatives, tuple producers, direct and aliased calls, field
stores and literal mapping writes. Independently check error_code tokens and
emitter values. Copies and projections without the token rely on the original
producer. The model omits computed or data-selected keys, field lists encoded
in a single string, general reflection, runtime dispatch such as
``type(instance)(...)`` on a non-receiver instance, loop fixed points and
precise exception timing. Receiver analysis omits metaclass factories,
explicit classmethod wrappers and conditional stores in comprehensions.
Bases computed at runtime and class-bound constructors inherited from
modules outside the scanned tree are outside the model.
Reviews of names identify the use site and leave the internals of calls
that supply the value outside the review.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from importlib.util import resolve_name
from pathlib import PurePosixPath
from typing import Literal

_Function = ast.FunctionDef | ast.AsyncFunctionDef
_Definition = _Function | ast.ClassDef
_Binding = ast.expr | _Definition | str | None
SiteKey = tuple[str, str, str]


@dataclass(frozen=True, slots=True)
class CodeSlot:
    path: str
    declaration: str
    parameter: str = "error_code"


@dataclass(frozen=True, slots=True)
class ReturnCode:
    path: str
    function: str
    indices: tuple[int, ...]
    success_return: str | None = None


@dataclass(frozen=True, slots=True)
class CodeSite:
    path: str
    function: str
    expression: str
    literals: tuple[str, ...]
    is_literal: bool
    line: int
    issue: str | None = None
    closed: bool = False
    origins: frozenset[ReturnCode] = frozenset()

    @property
    def key(self) -> SiteKey:
        return self.path, self.function, self.expression


@dataclass(frozen=True)
class _Store:
    value: ast.expr | None
    indices: tuple[int, ...] = ()
    target: ast.Name | None = None


_State = dict[str, tuple[_Store, ...]]


def _join(*branches: _State) -> _State:
    return {
        name: tuple(dict.fromkeys(store for branch in branches for store in branch.get(name, (_Store(None),))))
        for name in set().union(*branches)
    }


def _falls_through(body: list[ast.stmt]) -> bool:
    return not body or not isinstance(body[-1], (ast.Return, ast.Raise, ast.Continue, ast.Break))


@dataclass(eq=False)
class _Scope:
    path: str
    module: str
    node: ast.Module | _Definition | ast.Lambda
    parent: _Scope | None = None
    bindings: dict[str, list[_Binding]] = field(default_factory=lambda: defaultdict(list))
    annotations: dict[str, ast.expr] = field(default_factory=dict)
    parameters: dict[str, _Parameter] = field(default_factory=dict)
    context_bindings: dict[str, ast.expr] = field(default_factory=dict)
    stores: dict[str, list[tuple[_Scope, _Store]]] = field(default_factory=lambda: defaultdict(list))
    nonlocals: set[str] = field(default_factory=set)
    current: _State = field(default_factory=dict)
    reaching: dict[ast.Name, tuple[_Store, ...]] = field(default_factory=dict)

    @property
    def function(self) -> str:
        if isinstance(self.node, ast.Lambda) and self.parent is not None:
            return self.parent.function
        return self.node.name if isinstance(self.node, _Function) else "<module>"

    @property
    def declaration(self) -> str:
        if isinstance(self.node, ast.Lambda) and self.parent is not None:
            return self.parent.declaration
        return self.node.name if isinstance(self.node, _Definition) else "<module>"


@dataclass(frozen=True)
class _Parameter:
    position: int | None
    default: ast.expr | None
    positional_only: bool = False


def _function_parameters(node: _Function | ast.Lambda) -> dict[str, _Parameter]:
    args = node.args
    positional = args.posonlyargs + args.args
    defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    parameters = {
        arg.arg: _Parameter(index, default, index < len(args.posonlyargs))
        for index, (arg, default) in enumerate(zip(positional, defaults, strict=True))
    }
    parameters.update((arg.arg, _Parameter(None, default)) for arg, default in zip(args.kwonlyargs, args.kw_defaults, strict=True))
    return parameters


def _dotted_name(expression: ast.expr) -> str | None:
    if isinstance(expression, ast.Name):
        return expression.id
    if isinstance(expression, ast.Attribute) and (base := _dotted_name(expression.value)) is not None:
        return f"{base}.{expression.attr}"
    return None


class _ModuleIndex(ast.NodeVisitor):
    def __init__(self, path: str, module: str, source: str) -> None:
        self.root = self.scope = _Scope(path, module, ast.parse(source, filename=path))
        self.definitions: dict[_Definition, _Scope] = {}
        self.lambda_bodies: dict[ast.expr, _Scope] = {}
        self.calls: list[tuple[_Scope, ast.Call]] = []
        self.sinks: list[tuple[_Scope, ast.expr]] = []
        self.http_fields: list[tuple[_Scope, ast.expr]] = []
        self.returns: list[tuple[_Scope, ast.expr]] = []
        self.exception_attributes: dict[ast.Attribute, ast.expr] = {}
        self._handlers: list[ast.ExceptHandler] = []
        self.visit(self.root.node)
        # The cell's declaration may follow the nested function. Attach its
        # writes after indexing, retaining the scope of each right-hand side.
        for scope in self.definitions.values():
            for name in scope.nonlocals:
                owner = _lookup(scope, name)
                if owner is not None:
                    owner.stores[name].extend(scope.stores.get(name, ()))

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        self.scope.nonlocals.update(node.names)

    def _bind_arguments(self, args: ast.arguments) -> None:
        for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
            if arg is not None:
                self.scope.bindings[arg.arg]  # Mark lexical shadowing even without an assignment.
                if arg.annotation is not None:
                    self.scope.annotations[arg.arg] = arg.annotation

    def _definition(self, node: _Definition) -> None:
        outer = self.scope
        outer.bindings[node.name].append(node)
        for decorator in node.decorator_list:
            self.visit(decorator)
        if isinstance(node, _Function):
            for default in [*node.args.defaults, *node.args.kw_defaults]:
                if default is not None:
                    self.visit(default)
        self.scope = self.definitions[node] = _Scope(outer.path, outer.module, node, outer)
        if isinstance(node, _Function):
            self.scope.parameters = _function_parameters(node)
            self._bind_arguments(node.args)
        for stmt in node.body:
            self.visit(stmt)
        self.scope = outer

    visit_ClassDef = _definition
    visit_FunctionDef = _definition
    visit_AsyncFunctionDef = _definition

    def visit_Lambda(self, node: ast.Lambda) -> None:
        # Defaults are evaluated outside the lambda. Its parameters shadow
        # captured names only in the body.
        self.visit(node.args)
        outer = self.scope
        self.scope = self.lambda_bodies[node.body] = _Scope(outer.path, outer.module, node, outer)
        self.scope.parameters = _function_parameters(node)
        self._bind_arguments(node.args)
        self.visit(node.body)
        self.scope = outer

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            name = alias.asname or alias.name.split(".")[0]
            self.scope.bindings[name].append(alias.name if alias.asname else name)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        package = self.scope.module.rpartition(".")[0]
        if PurePosixPath(self.scope.path).name == "__init__.py":
            package = self.scope.module
        module = "." * node.level + (node.module or "")
        if node.level:
            module = resolve_name(module, package)
        for alias in node.names:
            self.scope.bindings[alias.asname or alias.name].append(f"{module}.{alias.name}")

    def _assign(self, target: ast.expr, value: ast.expr | None, indices: tuple[int, ...] = ()) -> None:
        if isinstance(target, ast.Name):
            self.scope.bindings[target.id].append(None if indices else value)
            if isinstance(self.scope.node, _Function | ast.Lambda):
                store = _Store(value, indices, target)
                self.scope.current[target.id] = (store,)
                self.scope.stores[target.id].append((self.scope, store))
        elif isinstance(target, (ast.Tuple, ast.List)) and not any(isinstance(item, ast.Starred) for item in target.elts):
            for index, item in enumerate(target.elts):
                self._assign(item, value, (*indices, index))
        else:
            if (
                value is not None
                and not indices
                and (
                    (isinstance(target, ast.Attribute) and target.attr == "error_code")
                    or (isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant) and target.slice.value == "error_code")
                )
            ):
                self.sinks.append((self.scope, value))
            self.visit(target)

    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        for target in node.targets:
            self._assign(target, node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if isinstance(node.target, ast.Name):
            self.scope.annotations[node.target.id] = node.annotation
            if isinstance(self.scope.node, _Function):
                self.scope.bindings[node.target.id]  # An annotation alone can declare a local receiver.
        if node.value is not None:
            self.visit(node.value)
            self._assign(node.target, node.value)

    def visit_TypeAlias(self, node: ast.TypeAlias) -> None:
        self._assign(node.name, node.value)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self.visit(node.value)
        self._assign(node.target, node.value)

    def visit_If(self, node: ast.If) -> None:
        # Snapshot each load before later stores can overwrite it. Keep both
        # alternatives at joins, except arms which cannot reach the next use.
        self.visit(node.test)
        before = self.scope.current
        branches = []
        for arm in (node.body, node.orelse):
            self.scope.current = before.copy()
            for statement in arm:
                self.visit(statement)
            if _falls_through(arm):
                branches.append(self.scope.current)
        self.scope.current = _join(*branches)

    def visit_Match(self, node: ast.Match) -> None:
        self.visit(node.subject)
        before = self.scope.current
        branches = [before]
        for case in node.cases:
            self.scope.current = before.copy()
            self.visit(case)
            if _falls_through(case.body):
                branches.append(self.scope.current)
        self.scope.current = _join(*branches)

    def visit_For(self, node: ast.For | ast.AsyncFor | ast.While) -> None:
        if isinstance(node, ast.While):
            self.visit(node.test)
        else:
            self.visit(node.iter)
        before = self.scope.current.copy()
        if not isinstance(node, ast.While):
            self.visit(node.target)
        for stmt in node.body:
            self.visit(stmt)
        self.scope.current = _join(before, self.scope.current)
        if node.orelse:
            # A break skips the else suite.
            exited = self.scope.current.copy()
            for stmt in node.orelse:
                self.visit(stmt)
            self.scope.current = _join(exited, self.scope.current)

    visit_AsyncFor = visit_For
    visit_While = visit_For

    def visit_Try(self, node: ast.Try | ast.TryStar) -> None:
        # An exception can interrupt the body between stores. Only normal
        # completion enters else. Handlers start independently, except that
        # multiple except* clauses can run for the same exception group.
        interrupted = [self.scope.current.copy()]
        for stmt in node.body:
            self.visit(stmt)
            interrupted.append(self.scope.current.copy())
        exceptional = _join(*interrupted)
        for stmt in node.orelse:
            self.visit(stmt)
            interrupted.append(self.scope.current.copy())
        continuing = [self.scope.current] if _falls_through(node.body) and _falls_through(node.orelse) else []
        for handler in node.handlers:
            self.scope.current = exceptional.copy()
            self.visit(handler)
            interrupted.append(self.scope.current)
            if _falls_through(handler.body):
                continuing.append(self.scope.current)
            if isinstance(node, ast.TryStar):
                exceptional = _join(exceptional, self.scope.current)
        self.scope.current = _join(*continuing)
        if node.finalbody:
            # Cleanup sees exceptional and terminating paths too. Only its
            # writes can change the values on the continuing paths.
            normal = self.scope.current
            cleanup = _join(*interrupted)
            self.scope.current = cleanup.copy()
            for stmt in node.finalbody:
                self.visit(stmt)
            for name, stores in cleanup.items():
                if self.scope.current.get(name) == stores:
                    if name in normal:
                        self.scope.current[name] = normal[name]
                    else:
                        self.scope.current.pop(name)

    visit_TryStar = visit_Try

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self._assign(node, None)
        elif node.id in self.scope.current:
            self.scope.reaching[node] = self.scope.current[node.id]

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name is not None:
            self.scope.bindings[node.name].append(None)
        self._handlers.append(node)
        self.generic_visit(node)
        self._handlers.pop()

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.value, ast.Name) and node.attr == "error_code":
            for handler in reversed(self._handlers):
                if handler.name == node.value.id and handler.type is not None:
                    self.exception_attributes[node] = handler.type
                    break
        self.generic_visit(node)

    def visit_With(self, node: ast.With | ast.AsyncWith) -> None:
        before = self.scope.current.copy()
        for item in node.items:
            if isinstance(item.optional_vars, ast.Name):
                self.scope.context_bindings[item.optional_vars.id] = item.context_expr
        self.generic_visit(node)
        self.scope.current = _join(before, self.scope.current)

    visit_AsyncWith = visit_With

    def visit_MatchAs(self, node: ast.MatchAs) -> None:
        if node.name is not None:
            self.scope.bindings[node.name].append(None)
        self.generic_visit(node)

    def visit_MatchStar(self, node: ast.MatchStar) -> None:
        if node.name is not None:
            self.scope.bindings[node.name].append(None)

    def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
        if node.rest is not None:
            self.scope.bindings[node.rest].append(None)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        self.calls.append((self.scope, node))
        if (
            _dotted_name(node.func) in {"setattr", "builtins.setattr", "object.__setattr__"}
            and len(node.args) == 3
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == "error_code"
        ):
            self.sinks.append((self.scope, node.args[2]))
        elif (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "setdefault"
            and len(node.args) == 2
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "error_code"
        ):
            self.sinks.append((self.scope, node.args[1]))
        self.http_fields.extend((self.scope, keyword.value) for keyword in node.keywords if keyword.arg == "code")
        self.generic_visit(node)

    def visit_Return(self, node: ast.Return) -> None:
        if node.value is not None:
            self.returns.append((self.scope, node.value))
        self.generic_visit(node)

    def visit_Dict(self, node: ast.Dict) -> None:
        self.sinks.extend(
            (self.scope, value)
            for key, value in zip(node.keys, node.values, strict=True)
            if isinstance(key, ast.Constant) and key.value == "error_code"
        )
        self.http_fields.extend(
            (self.scope, value)
            for key, value in zip(node.keys, node.values, strict=True)
            if isinstance(key, ast.Constant) and key.value in ("code", "error_type", "kind")
        )
        self.generic_visit(node)


def _module_name(path: str) -> str:
    parts = PurePosixPath(path).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _lookup(scope: _Scope, name: str) -> _Scope | None:
    current: _Scope | None = scope
    while current is not None:
        if name in current.bindings and name not in current.nonlocals:
            return current
        parent = current.parent
        if parent is not None and isinstance(parent.node, ast.ClassDef):
            # A method's unqualified names do not bind to class attributes.
            parent = parent.parent
        current = parent
    return None


@dataclass(frozen=True)
class _Call:
    scope: _Scope
    node: ast.Call
    targets: tuple[_Scope, ...]
    bound: bool | None  # None when alternatives disagree or include an unknown callable.

    @property
    def resolved(self) -> bool:
        return len(self.targets) == 1 and self.bound is not None


@dataclass(frozen=True)
class _Value:
    literals: tuple[str, ...] = ()
    complete: bool = False
    parameters: frozenset[tuple[_Scope, str]] = frozenset()
    closed: bool = False
    issue: str | None = None
    origins: frozenset[ReturnCode] = frozenset()

    def merge(self, other: _Value) -> _Value:
        return _Value(
            self.literals + other.literals,
            self.complete and other.complete,
            self.parameters | other.parameters,
            self.closed or other.closed,
            self.issue or other.issue,
            self.origins | other.origins,
        )


@dataclass(frozen=True)
class WriteOccurrence:
    path: str
    line: int
    column: int
    shape: str
    site: CodeSite | None
    exclusion: str | None


_Token = ast.Name | ast.Attribute | ast.Constant | ast.keyword


def _code_token(node: ast.AST) -> _Token | None:
    """Find tokens independently of the index, including unsupported syntax."""
    if isinstance(node, ast.Constant) and node.value == "error_code":
        return node
    if isinstance(node, ast.keyword) and node.arg == "error_code":
        return node
    if isinstance(node, ast.Name) and node.id == "error_code" and isinstance(node.ctx, (ast.Load, ast.Store)):
        return node
    if isinstance(node, ast.Attribute) and node.attr == "error_code" and isinstance(node.ctx, (ast.Load, ast.Store)):
        return node
    return None


def _pure_read(token: _Token, parent: ast.AST | None) -> bool:
    """Exempt loads and direct lookup keys with no default or literal None."""
    if isinstance(token, (ast.Name, ast.Attribute)):
        return isinstance(token.ctx, ast.Load)
    if not isinstance(token, ast.Constant):
        return False
    if isinstance(parent, ast.Subscript):
        return parent.slice is token and isinstance(parent.ctx, ast.Load)
    if isinstance(parent, ast.Call) and isinstance(parent.func, ast.Attribute) and parent.func.attr in {"get", "pop"}:
        args = parent.args
        if not args or args[0] is not token:
            return False
        if parent.keywords:
            if len(args) != 1 or len(parent.keywords) != 1 or parent.keywords[0].arg != "default":
                return False
            default = parent.keywords[0].value
            return isinstance(default, ast.Constant) and default.value is None
        return len(args) == 1 or (len(args) == 2 and isinstance(args[1], ast.Constant) and args[1].value is None)
    return False


def _write_value(token: _Token, parent: ast.AST | None, grandparent: ast.AST | None) -> ast.expr | None:
    """Identify the corresponding value only for a supported write position."""
    if isinstance(token, ast.keyword):
        return token.value
    if isinstance(token, (ast.Name, ast.Attribute)):
        return parent.value if isinstance(parent, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) else None
    if isinstance(parent, ast.Dict):
        return next((value for key, value in zip(parent.keys, parent.values, strict=True) if key is token), None)
    if isinstance(parent, ast.Subscript) and parent.slice is token and isinstance(parent.ctx, ast.Store):
        return grandparent.value if isinstance(grandparent, (ast.Assign, ast.AnnAssign)) else None
    if isinstance(parent, ast.Call):
        args = parent.args
        if len(args) == 3 and args[1] is token and _dotted_name(parent.func) in {"setattr", "builtins.setattr", "object.__setattr__"}:
            return args[2]
        if len(args) == 2 and args[0] is token and isinstance(parent.func, ast.Attribute) and parent.func.attr == "setdefault":
            return args[1]
    return None


class CodeCensus:
    def __init__(
        self,
        sources: Mapping[str, str],
        *,
        dependencies: Mapping[str, str] | None = None,
        closed_site: Callable[[SiteKey], tuple[str, ...] | None] | None = None,
        non_emitters: frozenset[CodeSlot] = frozenset(),
        keyword_slots: tuple[CodeSlot, ...] = (),
        http_only_codes: frozenset[str] = frozenset(),
        return_sources: Mapping[SiteKey, tuple[ReturnCode, ...]] | None = None,
        isolated_module: str | None = None,
        token_exclusions: tuple[tuple[SiteKey, str], ...] = (),
    ) -> None:
        self._closed_site = closed_site
        self._non_emitters = non_emitters
        self._keyword_slots = keyword_slots
        self._isolated_module = isolated_module
        self._token_exclusions = token_exclusions
        self.stale_exclusions: dict[SiteKey, str] = {}
        self.exempt_reads = 0
        self.writes: list[WriteOccurrence] = []
        self._followed: set[ast.expr] = set()
        self._resolved: set[ast.expr] = set()
        self._return_sources = return_sources or {}
        self._return_codes = {source for sources_for_key in self._return_sources.values() for source in sources_for_key}
        self._modules: dict[str, _Scope] = {}
        self._defs: dict[_Definition, _Scope] = {}
        self._lambda_bodies: dict[ast.expr, _Scope] = {}
        self._exception_attributes: dict[ast.Attribute, ast.expr] = {}
        self._by_name: dict[str, list[_Scope]] = defaultdict(list)
        self._enum_cache: dict[_Scope, dict[str, str] | None] = {}
        self._signatures: dict[_Scope, tuple[_Scope, dict[str, _Parameter], int]] = {}
        self.positional_arguments: dict[str, set[int]] = defaultdict(set)
        self.source_sites: dict[CodeSlot | ReturnCode, list[CodeSite]] = {}
        self.argument_sites: dict[CodeSlot, list[CodeSite]] = {}
        scanned: list[_ModuleIndex] = []
        for path, source in {**(dependencies or {}), **sources}.items():
            module = _module_name(path)
            qualified = module if module.startswith("elspeth.") else f"elspeth.web.{module}"
            index = _ModuleIndex(path, qualified, source)
            self._modules[module] = index.root
            self._modules[qualified] = index.root
            self._defs.update(index.definitions)
            self._lambda_bodies.update(index.lambda_bodies)
            self._exception_attributes.update(index.exception_attributes)
            for node, scope in index.definitions.items():
                if path in sources or scope.parent is index.root:
                    self._by_name[node.name].append(scope)
            if path in sources:
                scanned.append(index)

        self._scanned = frozenset(sources)
        self._roots = [index.root for index in scanned]
        self._bases: dict[_Scope, list[_Scope]] = defaultdict(list)
        self._subclasses: dict[_Scope, list[_Scope]] = defaultdict(list)
        self._inherited_init: dict[_Scope, _Scope] = {}
        for node, child in self._defs.items():
            if not isinstance(node, ast.ClassDef) or child.parent is None:
                continue
            for base in node.bases:
                name = _dotted_name(base.value if isinstance(base, ast.Subscript) else base)
                if name is None:
                    continue
                refs = self._references(child.parent, name)
                for parent in self._definitions(refs):
                    if isinstance(parent.node, ast.ClassDef):
                        self._bases[child].append(parent)
                        self._subclasses[parent].append(child)
                if len(refs) == len(node.bases) == len(self._bases[child]) == 1:
                    self._index_inherited_init(child, self._bases[child][0])

        self._calls = [
            _Call(scope, node, *self._callee(scope, node.func, followed=self._followed)) for index in scanned for scope, node in index.calls
        ]
        self._callers: dict[_Scope, list[_Call]] = defaultdict(list)
        for call in self._calls:
            if call.resolved or self._shared_code_keyword(call):
                for target in call.targets:
                    self._callers[target].append(call)
                    if target in self._inherited_init:
                        self._callers[self._inherited_init[target]].append(call)
        self._sinks = [site for index in scanned for site in index.sinks]
        self._sinks.extend(
            (scope, expression)
            for index in scanned
            for scope, expression in index.http_fields
            if http_only_codes.intersection(self._value(scope, expression).literals)
        )
        self._returns = {
            source: [
                (scope, selected)
                for index in scanned
                for scope, value in index.returns
                if scope.path == source.path and scope.function == source.function
                for selected in _returned_codes(value, source)
            ]
            for source in self._return_codes
        }

    def _index_inherited_init(self, child: _Scope, parent: _Scope) -> None:
        """A single plain base supplies its explicit initializer to the derived class."""
        node = child.node
        assert isinstance(node, ast.ClassDef)
        if (
            not isinstance(node.bases[0], (ast.Name, ast.Attribute))
            or node.decorator_list
            or node.keywords
            or "__init__" in child.bindings
            or "__init__" not in parent.bindings
        ):
            return
        signature = self._signature(parent)
        if isinstance(signature[0].node, _Function):
            self._signatures[child] = signature
            self._inherited_init[child] = parent
            self._followed.add(node.bases[0])

    def _references(
        self,
        scope: _Scope,
        name: str,
        trail: frozenset[tuple[_Scope, str]] = frozenset(),
        *,
        direct: bool = False,
        followed: set[ast.expr] | None = None,
    ) -> list[tuple[_Scope, _Binding]]:
        head, _, tail = name.partition(".")
        owner = scope if direct and head in scope.bindings else None if direct else _lookup(scope, head)
        if owner is None and not direct and name == "type":
            return [(scope, "builtins.type")]
        # A self-rebinding such as x = x.parent grows the suffix forever.
        if owner is None or (owner, head) in trail:
            return [(scope, None)]
        trail = trail | {(owner, head)}
        result: list[tuple[_Scope, _Binding]] = []
        for binding in owner.bindings[head]:
            if isinstance(binding, str):
                qualified = f"{binding}.{tail}" if tail else binding
                parts = qualified.split(".")
                for i in range(len(parts) - 1, 0, -1):
                    imported = self._modules.get(".".join(parts[:i]))
                    if imported is not None:
                        result.extend(self._references(imported, ".".join(parts[i:]), trail, direct=True, followed=followed))
                        break
                else:
                    result.append((owner, qualified))
            elif isinstance(binding, ast.ClassDef) and tail:
                result.extend(self._references(self._defs[binding], tail, trail, direct=True, followed=followed))
            elif isinstance(binding, (ast.Name, ast.Attribute)) and (alias := _dotted_name(binding)) is not None:
                resolved = self._references(owner, f"{alias}.{tail}" if tail else alias, trail, followed=followed)
                if followed is not None and not tail and any(isinstance(value, _Definition) for _, value in resolved):
                    # A local's later stores cannot establish its value at this
                    # load. Only the flow-aware callee walk can account for it.
                    source = _lookup(owner, alias.partition(".")[0])
                    if source is not None and not isinstance(source.node, _Function | ast.Lambda):
                        followed.add(binding)
                result.extend(resolved)
            else:
                result.append((owner, None if tail else binding))
        return result or [(scope, None)]

    def _receiver_kind(self, method: _Scope) -> Literal["class", "instance"] | None:
        node = method.node
        if not isinstance(node, _Function) or method.parent is None or not isinstance(method.parent.node, ast.ClassDef):
            return None
        for decorator in node.decorator_list:
            name = self._visible_name(method.parent, decorator) or _dotted_name(decorator)
            if name in {"staticmethod", "builtins.staticmethod"}:
                return None
            if name in {"classmethod", "builtins.classmethod"}:
                return "class"
        return "class" if node.name in {"__class_getitem__", "__init_subclass__", "__new__"} else "instance"

    def _receiver_owner(self, scope: _Scope, receiver: ast.Name, kind: Literal["class", "instance"] | None = None) -> _Scope | None:
        method = _lookup(scope, receiver.id)
        if method is None or (parameter := method.parameters.get(receiver.id)) is None or parameter.position != 0:
            return None
        # Only stores in the same flow can rule out the original receiver.
        stores = scope.reaching.get(receiver, ()) if scope is method else ()
        if stores and all(store.target is not None for store in stores):
            return None
        actual = self._receiver_kind(method)
        return method.parent if actual is not None and (kind is None or actual == kind) else None

    def non_web_code_bases(self) -> set[tuple[str, str, str, str]]:
        """Report indexed non-web ancestors of web classes declaring error_code."""
        return {
            (child.path, child.declaration, base.path, base.declaration)
            for base in self._subclasses
            if base.module.startswith("elspeth.") and base.module != "elspeth.web" and not base.module.startswith("elspeth.web.")
            for child in self._family(base)
            if (child.module == "elspeth.web" or child.module.startswith("elspeth.web."))
            and ("error_code" in child.annotations or "error_code" in child.bindings)
        }

    def _family(self, *owners: _Scope) -> tuple[_Scope, ...]:
        """Include every indexed descendant once, even through a diamond."""
        pending = list(owners)
        family: dict[_Scope, None] = {}
        while pending:
            current = pending.pop()
            if current not in family:
                family[current] = None
                pending.extend(self._subclasses.get(current, ()))
        return tuple(family)

    def _callee_stores(self, scope: _Scope, name: ast.Name) -> list[tuple[_Scope, _Store]]:
        local = _lookup(scope, name.id)
        if local is None:
            return []
        # A closure can read its cell long after definition. Take every
        # store, but resolve each RHS at the point where it was evaluated.
        if local is scope:
            stores = [(scope, store) for store in scope.reaching.get(name, ())]
        else:
            stores = list(local.stores.get(name.id, ()))
        parameter = local.parameters.get(name.id)
        if (
            parameter is not None
            and parameter.default is not None
            and local.parent is not None
            and (local is not scope or not stores or any(store.target is None for _, store in stores))
        ):
            stores.append((local.parent, _Store(parameter.default)))
        return stores

    def _class_operand(self, scope: _Scope, expression: ast.expr) -> ast.expr | None:
        """Use the same receiver expressions for direct calls and values."""
        match expression:
            case ast.Attribute(value=obj, attr="__class__"):
                return obj
            case ast.Call(func=func, args=[obj], keywords=[]):
                if _dotted_name(func) in {"type", "builtins.type"} or self._visible_name(scope, func) == "builtins.type":
                    return obj
        return None

    def _callee(
        self,
        scope: _Scope,
        expression: ast.expr,
        *,
        allow_fallback: bool = True,
        followed: set[ast.expr] | None = None,
        indices: tuple[int, ...] = (),
        instance: bool = False,
        trail: frozenset[ast.expr] = frozenset(),
    ) -> tuple[tuple[_Scope, ...], bool | None]:
        # Resolve aliases at their assignment, while the receiver is still
        # visible. A known branch must not make an unknown branch safe.
        if followed is not None:
            followed.add(expression)
        if expression in trail:
            return (), None
        trail = trail | {expression}
        alternatives: list[tuple[_Scope, _Store]] = []
        if isinstance(expression, ast.Name):
            alternatives = self._callee_stores(scope, expression)
            if expression.id == "__class__" and not instance and not indices and _lookup(scope, expression.id) is None:
                # The implicit class cell names the defining class exactly.
                parent = scope.parent
                while parent is not None:
                    if isinstance(parent.node, ast.ClassDef):
                        return (parent,), False
                    parent = parent.parent
        elif isinstance(expression, ast.IfExp):
            alternatives = [(scope, _Store(expression.body)), (scope, _Store(expression.orelse))]
        elif isinstance(expression, ast.NamedExpr):
            alternatives = [(scope, _Store(expression.value))]
        elif instance and isinstance(expression, ast.BoolOp):
            alternatives = [(scope, _Store(value)) for value in expression.values]
        elif (
            instance
            and isinstance(expression, ast.Subscript)
            and isinstance(expression.slice, ast.Constant)
            and type(expression.slice.value) is int
            and expression.slice.value >= 0
        ):
            alternatives = [(scope, _Store(expression.value, (expression.slice.value,)))]
        elif indices and isinstance(expression, (ast.Tuple, ast.List)) and indices[0] < len(expression.elts):
            alternatives = [(scope, _Store(expression.elts[indices[0]]))]
            indices = indices[1:]
        elif not indices and not instance and (obj := self._class_operand(scope, expression)) is not None:
            return self._callee(scope, obj, instance=True, followed=followed, trail=trail)
        owner = self._receiver_owner(scope, expression, "instance" if instance else "class") if isinstance(expression, ast.Name) else None
        if alternatives:
            choices = [
                self._callee(
                    origin,
                    store.value,
                    allow_fallback=allow_fallback,
                    followed=followed,
                    indices=store.indices + indices,
                    instance=instance,
                    trail=trail,
                )
                if store.value is not None
                else ((), None)
                for origin, store in alternatives
                # NoneType cannot construct an entry from positional arguments.
                if not (instance and isinstance(store.value, ast.Constant) and store.value.value is None)
            ]
            # A branch without a store can still call the original receiver.
            if owner is not None and not indices:
                choices.append((self._family(owner), False))
            # Imports and nested definitions bind the cell without an assignment.
            if (
                isinstance(expression, ast.Name)
                and (local := _lookup(scope, expression.id)) is not None
                and local is not scope
                and any(isinstance(binding, str | _Definition) for binding in local.bindings[expression.id])
            ):
                choices.append((self._definitions(self._references(scope, expression.id)), False))
            possible = tuple(dict.fromkeys(target for group, _ in choices for target in group))
            offsets = {bound if group else None for group, bound in choices}
            return possible, offsets.pop() if len(offsets) == 1 else None
        if indices:
            return (), None
        if owner is not None:
            return self._family(owner), False
        if instance:
            return (), False
        name = _dotted_name(expression)
        if isinstance(expression, ast.Attribute):
            receiver = self._receiver_classes(scope, expression.value)
            if receiver:
                targets = tuple(
                    target for owner in receiver for target in self._definitions(self._references(owner, expression.attr, direct=True))
                )
                if targets:
                    return tuple(dict.fromkeys(targets)), True
            if isinstance(expression.value, ast.Name) and (owner := self._receiver_owner(scope, expression.value)) is not None:
                return self._definitions(self._references(owner, expression.attr, direct=True)), True
        if name is None:
            return (), False
        head = name.partition(".")[0]
        refs = self._references(scope, name, followed=followed)
        targets = self._definitions(refs)
        if targets:
            return targets, False
        if not allow_fallback:
            return (), False  # A same-named declaration elsewhere cannot prove a return edge.
        if any(isinstance(binding, str) for _, binding in refs):
            return (), False  # Explicit import outside the indexed sources.
        if isinstance(expression, ast.Name) and _lookup(scope, head) is not None:
            return (), False  # A local shadows the name, without a provable target.
        methods = isinstance(expression, ast.Attribute)
        leaf = name.rsplit(".", 1)[-1]
        candidates = [
            candidate
            for candidate in self._by_name[leaf]
            if (candidate.parent is not None and isinstance(candidate.parent.node, ast.ClassDef)) == methods
        ]
        if not methods:
            same_module = [candidate for candidate in candidates if candidate.module == scope.module]
            candidates = same_module or candidates
        return tuple(candidates), methods

    def _receiver_classes(self, scope: _Scope, receiver: ast.expr) -> tuple[_Scope, ...]:
        if isinstance(receiver, ast.Name):
            owner = _lookup(scope, receiver.id)
            if owner is None:
                return ()
            annotation = owner.annotations.get(receiver.id)
            context = owner.context_bindings.get(receiver.id)
            if (
                annotation is None
                and isinstance(context, ast.Call)
                and (
                    isinstance(context.func, ast.Name)
                    or (isinstance(context.func, ast.Attribute) and _dotted_name(context.func.value) in {"self", "cls"})
                )
            ):
                callees, bound = self._callee(owner, context.func)
                if bound is not None and len(callees) == 1 and isinstance(callees[0].node, _Function):
                    returned = callees[0].node.returns
                    if isinstance(returned, ast.Subscript) and self._visible_name(callees[0], returned.value) in {
                        "typing.Iterator",
                        "collections.abc.Iterator",
                        "typing.AsyncIterator",
                        "collections.abc.AsyncIterator",
                        "contextlib.AbstractContextManager",
                        "contextlib.AbstractAsyncContextManager",
                    }:
                        owner, annotation = callees[0], returned.slice
            if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
                return self._definitions(self._references(owner, annotation.value))
            if annotation is not None and (name := _dotted_name(annotation)) is not None:
                return self._definitions(self._references(owner, name))
        if isinstance(receiver, ast.Attribute) and (name := _dotted_name(receiver.value)) is not None:
            return tuple(
                target
                for target in self._definitions(self._references(scope, name))
                if isinstance(target.node, ast.ClassDef) and receiver.attr in (self._enum(target) or {})
            )
        return ()

    def _definitions(self, refs: list[tuple[_Scope, _Binding]]) -> tuple[_Scope, ...]:
        return tuple(dict.fromkeys(self._defs[binding] for _, binding in refs if isinstance(binding, _Definition)))

    def _visible_name(self, scope: _Scope, expression: ast.expr) -> str | None:
        name = _dotted_name(expression)
        if name is not None:
            refs = self._references(scope, name)
            if len(refs) == 1 and isinstance(refs[0][1], str):
                return refs[0][1]
        return None

    def _signature(self, target: _Scope) -> tuple[_Scope, dict[str, _Parameter], int]:
        if target not in self._signatures:
            self._signatures[target] = self._read_signature(target)
        return self._signatures[target]

    def _read_signature(self, target: _Scope) -> tuple[_Scope, dict[str, _Parameter], int]:
        node = target.node
        if isinstance(node, _Function):
            return target, target.parameters, int(self._receiver_kind(target) is not None)
        assert isinstance(node, ast.ClassDef)
        init = self._definitions(self._references(target, "__init__", direct=True))
        if len(init) == 1:
            return init[0], init[0].parameters, 1
        decorators = [d.func if isinstance(d, ast.Call) else d for d in node.decorator_list]
        named_tuple = any(self._visible_name(target, base) in {"typing.NamedTuple", "typing_extensions.NamedTuple"} for base in node.bases)
        dataclass = any(self._visible_name(target, d) == "dataclasses.dataclass" for d in decorators)
        if not (named_tuple or dataclass):
            return (
                target,
                {
                    slot.parameter: _Parameter(None, None)
                    for slot in self._keyword_slots
                    if (slot.path, slot.declaration) == (target.path, node.name) and slot.parameter in target.annotations
                },
                0,
            )
        keyword_only = any(
            isinstance(d, ast.Call)
            and any(k.arg == "kw_only" and isinstance(k.value, ast.Constant) and k.value.value is True for k in d.keywords)
            for d in node.decorator_list
            if isinstance(d, ast.Call) and self._visible_name(target, d.func) == "dataclasses.dataclass"
        )
        fields: dict[str, _Parameter] = {}
        position = 0
        for stmt in node.body:
            if not isinstance(stmt, ast.AnnAssign) or not isinstance(stmt.target, ast.Name):
                continue
            annotation = stmt.annotation.value if isinstance(stmt.annotation, ast.Subscript) else stmt.annotation
            annotation_name = self._visible_name(target, annotation)
            if dataclass and annotation_name == "typing.ClassVar":
                continue
            if dataclass and annotation_name == "dataclasses.KW_ONLY":
                keyword_only = True
                continue
            field_options = (
                {k.arg: k.value for k in stmt.value.keywords if isinstance(k.value, ast.Constant)}
                if isinstance(stmt.value, ast.Call) and self._visible_name(target, stmt.value.func) == "dataclasses.field"
                else {}
            )
            if "init" in field_options and field_options["init"].value is False:
                continue
            field_kw_only = field_options["kw_only"].value is True if "kw_only" in field_options else keyword_only
            fields[stmt.target.id] = _Parameter(None if field_kw_only else position, stmt.value)
            position += not field_kw_only
        return target, fields, 0

    def _enum(self, scope: _Scope) -> dict[str, str] | None:
        if scope not in self._enum_cache:
            node = scope.node
            assert isinstance(node, ast.ClassDef)
            bases = {self._visible_name(scope, base) for base in node.bases}
            members: dict[str, str] = {}
            if not bases & {"enum.Enum", "enum.StrEnum"}:
                return None
            for stmt in node.body:
                if isinstance(stmt, ast.Assign):
                    targets, value = stmt.targets, stmt.value
                elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                    targets, value = [stmt.target], stmt.value
                else:
                    continue
                for target in targets:
                    if not isinstance(target, ast.Name) or target.id.startswith("_"):
                        continue
                    if isinstance(value, ast.Constant) and isinstance(value.value, str):
                        members[target.id] = value.value
                    elif (
                        isinstance(value, ast.Call)
                        and self._visible_name(scope, value.func) == "enum.auto"
                        and "enum.StrEnum" in bases
                        and "_generate_next_value_" not in scope.bindings
                    ):
                        members[target.id] = target.id.lower()
                    else:
                        self._enum_cache[scope] = None
                        return None
            self._enum_cache[scope] = members or None
        return self._enum_cache[scope]

    def _closed_type(self, scope: _Scope, annotation: ast.expr) -> tuple[str, ...] | None:
        name = _dotted_name(annotation)
        bindings = self._references(scope, name) if name is not None else [(scope, annotation)]
        if len(bindings) != 1:
            return None
        owner, binding = bindings[0]
        if isinstance(binding, ast.ClassDef) and (members := self._enum(self._defs[binding])) is not None:
            return tuple(members.values())
        if isinstance(binding, ast.Subscript) and self._visible_name(owner, binding.value) in {
            "typing.Literal",
            "typing_extensions.Literal",
        }:
            elements = binding.slice.elts if isinstance(binding.slice, ast.Tuple) else [binding.slice]
            if all(isinstance(item, ast.Constant) and isinstance(item.value, str) for item in elements):
                return tuple(item.value for item in elements if isinstance(item, ast.Constant) and isinstance(item.value, str))
        return None

    def _closed_expression(self, scope: _Scope, expression: ast.expr) -> tuple[str, ...] | None:
        if isinstance(expression, ast.Attribute):
            base = _dotted_name(expression.value)
            if base is not None:
                for target in self._definitions(self._references(scope, base)):
                    if isinstance(target.node, ast.ClassDef):
                        members = self._enum(target)
                        if members is not None and expression.attr in members:
                            return tuple(members.values())
            if expression.attr == "value":
                return self._closed_expression(scope, expression.value)
        if isinstance(expression, ast.Name) and (owner := _lookup(scope, expression.id)) is not None:
            annotation = owner.annotations.get(expression.id)
            if annotation is not None:
                return self._closed_type(owner, annotation)
            bindings = owner.bindings[expression.id]
            if bindings and all(isinstance(value, ast.Attribute) for value in bindings):
                branch_members = [
                    self._closed_expression(owner, value)
                    for value in bindings
                    if isinstance(value, ast.Attribute) and value.attr != "value"
                ]
                if len(branch_members) == len(bindings) and all(values is not None for values in branch_members):
                    return tuple(dict.fromkeys(code for values in branch_members if values is not None for code in values))
        return None

    def _import_reference(self, scope: _Scope, name: str) -> bool:
        seen: set[tuple[_Scope, str]] = set()
        while (owner := _lookup(scope, name)) is not None and (owner, name) not in seen:
            seen.add((owner, name))
            bindings = owner.bindings[name]
            if any(isinstance(binding, str) for binding in bindings):
                return True
            if len(bindings) != 1 or not isinstance(bindings[0], (ast.Name, ast.Attribute)):
                break
            alias = _dotted_name(bindings[0])
            assert alias is not None
            scope = owner
            name = alias.split(".", 1)[0]
        return False

    def _code_owners(self, receiver: _Scope, seen: frozenset[_Scope] = frozenset()) -> set[_Scope]:
        """Find inherited declarations without including overrides on sibling branches."""
        if receiver in seen or not isinstance(receiver.node, ast.ClassDef):
            return set()
        if "error_code" in receiver.bindings:
            # A dataclass/NamedTuple field default is not a class constant.
            signature, parameters, _ = self._signature(receiver)
            if signature is receiver and "error_code" in parameters:
                return set()
            return {receiver}
        return {owner for base in self._bases[receiver] for owner in self._code_owners(base, seen | {receiver})}

    def _class_code(self, scope: _Scope, expression: ast.Attribute, trail: frozenset[tuple[_Scope, ast.expr]]) -> _Value | None:
        caught = self._exception_attributes.get(expression)
        result = _Value(complete=True)
        if caught is None:
            pending = list(self._receiver_classes(scope, expression.value))
        else:
            pending = []
            types = caught.elts if isinstance(caught, ast.Tuple) else [caught]
            for item in types:
                name = _dotted_name(item)
                refs = self._references(scope, name) if name is not None else []
                if not refs or any(not isinstance(binding, ast.ClassDef) for _, binding in refs):
                    result = result.merge(_Value(issue=f"unresolved exception type: {ast.unparse(item)}"))
                pending.extend(self._definitions(refs))
        if not any(self._code_owners(receiver) for receiver in pending):
            return None  # Instance data, e.g. ValidationEntry, uses the constructor census.

        # The receiver can be any descendant. Follow even classes which only
        # inherit the constant, since their children can still override it.
        owners: set[_Scope] = set()
        for current in self._family(*pending):
            if current.path not in self._scanned:
                result = result.merge(_Value(issue=f"outside web census: {current.path} {current.declaration}"))
            declarations = self._code_owners(current)
            if not declarations:
                result = result.merge(_Value(issue=f"unresolved error_code: {current.path} {current.declaration}"))
            owners.update(declarations)

        for owner in sorted(owners, key=lambda item: (item.path, item.declaration)):
            for origin, binding in self._references(owner, "error_code", direct=True):
                value = self._value(origin, binding, trail) if isinstance(binding, ast.expr) else _Value()
                result = result.merge(value)
                if not value.complete or not value.literals:
                    result = result.merge(_Value(issue=f"unresolved error_code: {owner.path} {owner.declaration}"))
        return result

    def _value(
        self,
        scope: _Scope,
        expression: ast.expr,
        trail: frozenset[tuple[_Scope, ast.expr]] = frozenset(),
        indices: tuple[int, ...] = (),
    ) -> _Value:
        self._resolved.add(expression)
        if (scope, expression) in trail:
            return _Value()
        trail = trail | {(scope, expression)}
        if isinstance(expression, ast.Name) and expression in scope.reaching:
            result = _Value(complete=True)
            for store in scope.reaching[expression]:
                if store.target is not None:
                    self._resolved.add(store.target)
                branch = self._value(scope, store.value, trail, store.indices + indices) if store.value is not None else _Value()
                result = result.merge(branch)
            return result
        if isinstance(expression, ast.IfExp):
            return self._value(scope, expression.orelse, trail, indices).merge(self._value(scope, expression.body, trail, indices))
        if isinstance(expression, ast.Call) and isinstance(expression.func, ast.Attribute) and expression.func.attr in {"get", "pop"}:
            # A known fallback leaves the value from the mapping unknown.
            default = (
                expression.args[1]
                if len(expression.args) >= 2
                else next((kw.value for kw in expression.keywords if kw.arg == "default"), None)
            )
            if default is not None:
                return _Value().merge(self._value(scope, default, trail, indices))
        if (
            isinstance(expression, ast.Subscript)
            and isinstance(expression.slice, ast.Constant)
            and type(expression.slice.value) is int
            and not isinstance(expression.value, ast.List)
        ):
            return self._value(scope, expression.value, trail, (expression.slice.value, *indices))
        if indices:
            index, rest = indices[0], indices[1:]
            if isinstance(expression, (ast.Tuple, ast.List)) and 0 <= index < len(expression.elts):
                return self._value(scope, expression.elts[index], trail, rest)
            if isinstance(expression, ast.Call):
                targets, bound = self._callee(scope, expression.func, allow_fallback=False)
                if bound is not None and len(targets) == 1:
                    target = targets[0]
                    for source in self._return_codes:
                        if (target.path, target.function, indices) == (source.path, source.function, source.indices):
                            return _Value(complete=True, origins=frozenset({source}))
            return _Value()
        if isinstance(expression, ast.Constant):
            if isinstance(expression.value, str):
                return _Value((expression.value,), True)
            if expression.value is None:
                return _Value(complete=True)
        if isinstance(expression, ast.BoolOp) and isinstance(expression.op, ast.Or):
            result = _Value(complete=True)
            for operand in expression.values:
                result = result.merge(self._value(scope, operand, trail))
            return result
        if isinstance(expression, ast.Name) and (owner := _lookup(scope, expression.id)) is not None:
            bindings = owner.bindings[expression.id]
            if expression.id in owner.parameters and not isinstance(owner.node, ast.Lambda):
                # An isolated route proves its vocabulary from arguments, never its annotation.
                closed = self._closed_expression(scope, expression) if not bindings and owner.path != self._isolated_module else None
                return _Value(closed or (), not bindings, frozenset({(owner, expression.id)}), closed=closed is not None)
        if isinstance(expression, ast.Attribute) and isinstance(expression.value, ast.Name):
            owner = self._receiver_owner(scope, expression.value, "instance")
            if owner is not None:
                signature_scope, parameters, _ = self._signature(owner)
                if signature_scope is owner and expression.attr in parameters:
                    return _Value(complete=True, parameters=frozenset({(owner, expression.attr)}))
        if isinstance(expression, ast.Attribute) and expression.attr == "error_code":
            family = self._class_code(scope, expression, trail)
            if family is not None:
                return family
        closed = self._closed_expression(scope, expression)
        if closed is not None:
            return _Value(closed, True, closed=True)
        name = _dotted_name(expression)
        if name is not None:
            refs = self._references(scope, name)
            imported = self._import_reference(scope, name.split(".", 1)[0])
            if refs and all(isinstance(binding, ast.expr) and binding is not expression for _, binding in refs):
                result = _Value(complete=True)
                for owner, binding in refs:
                    if isinstance(binding, ast.expr):
                        result = result.merge(self._value(owner, binding, trail))
                if result.complete or not imported:
                    return result
                return result.merge(_Value(issue="unresolved imported constant"))
            if imported:
                return _Value(issue="unresolved imported constant")
        # Preserve literal alternatives in an otherwise dynamic value. Do not
        # treat f-string fragments, lookup keys or branch predicates as codes.
        if isinstance(expression, ast.BoolOp):
            result = _Value()
            for value in expression.values:
                result = result.merge(self._value(scope, value, trail))
            return result
        if isinstance(expression, ast.Subscript):
            container = expression.value
            if isinstance(container, (ast.List, ast.Tuple)):
                return _Value(tuple(code for value in container.elts for code in self._value(scope, value, trail).literals))
        return _Value()

    def _shared_code_keyword(self, call: _Call) -> bool:
        # The batch rejection helpers differ, but every possible signature
        # binds the same explicit keyword-only argument. Check each edge.
        return (
            call.bound is not None
            and len(call.targets) > 1
            and any(keyword.arg == "error_code" for keyword in call.node.keywords)
            and all(
                (parameter := self._signature(target)[1].get("error_code")) is not None and parameter.position is None
                for target in call.targets
            )
        )

    def _argument(self, call: _Call, name: str, parameter: _Parameter, skip: int) -> tuple[ast.expr | None, int | None]:
        for keyword in call.node.keywords:
            if not parameter.positional_only and keyword.arg == name:
                return keyword.value, None
        position = parameter.position - skip if parameter.position is not None else -1
        for index, arg in enumerate(call.node.args):
            if isinstance(arg, ast.Starred) and position >= 0 and index <= position:
                return arg, None
            if index == position:
                return arg, index
        return next((keyword.value for keyword in call.node.keywords if keyword.arg is None), None), None

    def _audit_writes(
        self, sites: dict[ast.expr, CodeSite], origins: dict[ast.expr, ast.expr], tracked: set[_Scope], excluded_keywords: set[ast.keyword]
    ) -> list[CodeSite]:
        issues: list[CodeSite] = []
        self.writes.clear()
        self.exempt_reads = 0
        self.stale_exclusions = dict(self._token_exclusions)

        def record(scope: _Scope, token: _Token, parent: ast.AST, grandparent: ast.AST | None) -> None:
            if _pure_read(token, parent):
                self.exempt_reads += 1
                return
            value = _write_value(token, parent, grandparent)
            witness = value
            if isinstance(token, ast.Name):
                # Local stores (including unpacking) must reach a consumer.
                # Class and module bindings are resolved via their values.
                origin = token if isinstance(scope.node, _Function | ast.Lambda) else value
                if origin is not None:
                    witness = origins.get(origin, origin)
            site = sites.get(witness) if witness is not None else None
            reason = None
            if site is None:
                if token in excluded_keywords:
                    reason = "private rejection record written for session persistence"
                elif isinstance(token, (ast.Name, ast.Attribute)) and isinstance(parent, ast.AnnAssign) and parent.value is None:
                    reason = "annotation without a value"
                elif isinstance(token, ast.Name) and isinstance(value, ast.Constant) and value.value is None:
                    reason = "absent optional code"
                else:
                    reason = self.stale_exclusions.pop((scope.path, scope.declaration, ast.unparse(parent)), None)
            shape = type(token).__name__
            self.writes.append(WriteOccurrence(scope.path, token.lineno, token.col_offset, shape, site, reason))
            if site is None and not reason:
                detail = f"{scope.path}:{token.lineno}:{token.col_offset + 1} {shape} {ast.unparse(token)}"
                issues.append(CodeSite(scope.path, scope.function, detail, (), False, token.lineno, "unmapped write"))

        def walk(
            scope: _Scope, node: ast.AST, parent: ast.AST | None = None, grandparent: ast.AST | None = None, *, annotation: bool = False
        ) -> None:
            if isinstance(parent, _Definition) and isinstance(node, ast.stmt):
                # Defaults, bases and decorators run in the enclosing scope.
                scope = self._defs[parent]
            elif isinstance(parent, ast.Lambda) and node is parent.body:
                # The token walk also visits annotations skipped by the call index.
                scope = self._lambda_bodies.get(parent.body, scope)
            if parent is not None and (token := _code_token(node)) is not None:
                record(scope, token, parent, grandparent)

            # An unshadowed isinstance reads the classes in its type union.
            # Keep ordinary arguments, calls inside the union and shadowed
            # functions subject to the callable-use check.
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "isinstance"
                and _lookup(scope, node.func.id) is None
                and len(node.args) == 2
            ):
                operands = [node.args[1]]
                while operands:
                    operand = operands.pop()
                    if isinstance(operand, ast.BinOp) and isinstance(operand.op, ast.BitOr):
                        operands.extend((operand.left, operand.right))
                    elif isinstance(operand, (ast.Name, ast.Attribute)):
                        classes, bound = self._callee(scope, operand, allow_fallback=False)
                        if bound is False and len(classes) == 1 and isinstance(classes[0].node, ast.ClassDef):
                            self._followed.add(operand)

            if (
                (
                    (isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load))
                    or (isinstance(node, ast.Call) and self._class_operand(scope, node) is not None)
                )
                and not annotation
                and node not in self._followed
                and not isinstance(parent, (ast.ExceptHandler, ast.Compare))
                # Class patterns and exception types inspect a class without calling it.
                and not (isinstance(parent, ast.MatchClass) and parent.cls is node)
                and not (isinstance(parent, ast.Tuple) and isinstance(grandparent, ast.ExceptHandler) and grandparent.type is parent)
                and (not isinstance(parent, ast.Attribute) or parent.attr == "__call__")
            ):
                targets, _ = self._callee(scope, node, allow_fallback=False)
                if any(
                    target in tracked or self._signature(target)[0] in tracked or "error_code" in self._signature(target)[1]
                    for target in targets
                ):
                    issues.append(CodeSite(scope.path, scope.function, ast.unparse(node), (), False, node.lineno, "ambiguous callee"))

            for child in ast.iter_child_nodes(node):
                is_type = (
                    (isinstance(node, (ast.AnnAssign, ast.arg)) and child is node.annotation)
                    or (isinstance(node, _Function) and child is node.returns)
                    or isinstance(node, ast.TypeAlias)
                )
                walk(scope, child, node, parent, annotation=annotation or is_type)

        for root in self._roots:
            walk(root, root.node)
        return issues

    def sites(self) -> list[CodeSite]:
        origins: dict[ast.expr, ast.expr] = {}
        excluded_keywords: set[ast.keyword] = set()
        values: dict[tuple[_Scope, ast.expr], _Value] = {}
        pending: list[tuple[_Scope, ast.expr]] = []
        tracked: set[tuple[_Scope, str]] = set()
        inputs: dict[tuple[_Scope, str], set[tuple[_Scope, ast.expr]]] = defaultdict(set)
        issues: list[CodeSite] = []
        defaults: dict[tuple[_Scope, ast.expr], str] = {}

        def enqueue(scope: _Scope, expression: ast.expr) -> None:
            key = (scope, expression)
            if key not in values:
                site_key = (scope.path, scope.function, ast.unparse(expression))
                closed = self._closed_site(site_key) if self._closed_site is not None else None
                self._resolved.clear()
                values[key] = _Value(closed, True, closed=True) if closed is not None else self._value(scope, expression)
                if scope.path in self._scanned:
                    # Keep a witness for each intervening store, by AST identity.
                    # An adjacent expression on the same line cannot stand in for it.
                    for origin in self._resolved:
                        origins[origin] = expression
                pending.append(key)

        def track(target: _Scope, name: str) -> None:
            key = (target, name)
            if key in tracked:
                return
            tracked.add(key)
            signature_scope, signature, receiver = self._signature(target)
            parameter = signature[name]
            # __new__ receives a class, but callers supply it explicitly.
            implicit_class = self._receiver_kind(target) == "class" and target.declaration != "__new__"
            if parameter.default is not None:
                outer = signature_scope if isinstance(signature_scope.node, ast.ClassDef) else signature_scope.parent
                assert outer is not None
                enqueue(outer, parameter.default)
                inputs[key].add((outer, parameter.default))
                node = signature_scope.node
                assert isinstance(node, _Definition)
                defaults[outer, parameter.default] = node.name
            callers = self._callers[target]
            if target in self._inherited_init:
                track(self._inherited_init[target], name)
            if (
                isinstance(target.node, _Function)
                and target.node.name == "__init__"
                and target.parent is not None
                and isinstance(target.parent.node, ast.ClassDef)
                and self._signature(target.parent)[0] is target
            ):
                callers = callers + self._callers[target.parent]
            for call in callers:
                constructor = isinstance(call.targets[0].node, ast.ClassDef)
                offset = receiver if call.bound or implicit_class or constructor else 0
                expression, position = self._argument(call, name, parameter, offset)
                if expression is not None:
                    if position is not None:
                        callee = ast.unparse(call.node.func)
                        self.positional_arguments[callee.rsplit(".", 1)[-1]].add(position)
                    enqueue(call.scope, expression)
                    inputs[key].add((call.scope, expression))

        for scope, expression in self._sinks:
            enqueue(scope, expression)
        for returned in self._returns.values():
            for scope, expression in returned:
                enqueue(scope, expression)
        for call in self._calls:
            if call.resolved and CodeSlot(call.targets[0].path, call.targets[0].declaration) in self._non_emitters:
                excluded_keywords.update(call.node.keywords)
                continue
            for keyword in call.node.keywords:
                if keyword.arg == "error_code":
                    enqueue(call.scope, keyword.value)
            for target in call.targets:
                if call.resolved or self._shared_code_keyword(call):
                    signature = self._signature(target)[1]
                    if "error_code" in signature:
                        track(target, "error_code")
                    for slot in self._keyword_slots:
                        if (slot.path, slot.declaration) == (target.path, target.declaration) and slot.parameter in signature:
                            track(target, slot.parameter)
        for key in pending:
            for target, name in values[key].parameters:
                track(target, name)

        for call in self._calls:
            if (
                not call.resolved
                and not self._shared_code_keyword(call)
                and any(
                    "error_code" in self._signature(target)[1] or any(owner in (target, self._signature(target)[0]) for owner, _ in tracked)
                    for target in call.targets
                )
            ):
                callee = ast.unparse(call.node.func)
                issues.append(CodeSite(call.scope.path, call.scope.function, callee, (), False, call.node.lineno, "ambiguous callee"))

        # Follow parameter edges to their inputs, including through cycles.
        # A cycle without an independently checked input remains unresolved.
        reachable = dict(inputs)
        while True:
            expanded = {
                key: expressions.union(
                    *(reachable.get(dependency, set()) for expr in expressions for dependency in values[expr].parameters)
                )
                for key, expressions in reachable.items()
            }
            if expanded == reachable:
                break
            reachable = expanded
        sourced = {
            key for key, expressions in reachable.items() if any(not values[expr].parameters or values[expr].closed for expr in expressions)
        }

        def cross_domain_literals(scope: _Scope, value: _Value) -> tuple[str, ...]:
            in_isolated_module = scope.path == self._isolated_module
            return tuple(
                sorted(
                    {
                        code
                        for dependency in value.parameters
                        for source in reachable.get(dependency, ())
                        if (source[0].path == self._isolated_module) != in_isolated_module
                        for code in values[source].literals
                    }
                )
            )

        def site_for(scope: _Scope, expression: ast.expr) -> CodeSite:
            value = values[scope, expression]
            function = defaults.get((scope, expression), scope.function)
            text = ast.unparse(expression)
            expected = self._return_sources.get((scope.path, function, text))
            issue = value.issue
            if expected and (
                not value.complete
                or value.parameters
                or len(value.origins) > 1
                or (value.origins and value.literals)
                or value.origins.difference(expected)
                or (isinstance(expression, ast.Subscript) and not value.origins)
            ):
                issue = "unverified tuple producer"
            return CodeSite(
                scope.path,
                function,
                text,
                value.literals + cross_domain_literals(scope, value),
                not issue and not value.origins and value.complete and (value.closed or value.parameters <= sourced),
                expression.lineno,
                issue,
                value.closed,
                value.origins,
            )

        self.source_sites = {source: [site_for(*pair) for pair in returned] for source, returned in self._returns.items()}
        self.argument_sites = {
            CodeSlot(target.path, target.declaration, name): [site_for(*pair) for pair in expressions if pair not in defaults]
            for (target, name), expressions in inputs.items()
        }
        for (target, name), expressions in reachable.items():
            source = CodeSlot(target.path, target.declaration, name)
            self.source_sites.setdefault(source, []).extend(site_for(*pair) for pair in expressions if pair[0].path in self._scanned)

        sites = {
            expression: site_for(scope, expression)
            for scope, expression in sorted(values, key=lambda pair: (pair[0].path, pair[1].lineno, pair[1].col_offset))
            if scope.path in self._scanned
        }
        issues.extend(self._audit_writes(sites, origins, {scope for scope, _ in tracked}, excluded_keywords))
        return [*sites.values(), *issues]


def _returned_codes(expression: ast.expr, source: ReturnCode) -> tuple[ast.expr, ...]:
    if isinstance(expression, ast.IfExp):
        return _returned_codes(expression.body, source) + _returned_codes(expression.orelse, source)
    if isinstance(expression, ast.Constant) and expression.value is None:
        return ()
    if source.success_return is not None and ast.unparse(expression) == source.success_return:
        return ()
    selected = expression
    for index in source.indices:
        if not isinstance(selected, ast.Tuple) or len(selected.elts) <= index:
            return (expression,)  # A changed return shape needs review.
        selected = selected.elts[index]
    return (selected,)
