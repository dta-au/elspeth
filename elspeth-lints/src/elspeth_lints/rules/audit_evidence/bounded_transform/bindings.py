"""Small, closed proofs for transform evidence expressions.

A name needs a unique definition in the right lexical scope. Mutable locals
also need a single consumer, with every intervening edit accounted for.
Do not infer value bounds from type annotations or variable names.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from itertools import pairwise

from elspeth_lints.core.boundary_aliases import argument_names, import_alias_effect, possibly_bound_names

type _Function = ast.FunctionDef | ast.AsyncFunctionDef
type _Scope = ast.Module | _Function
_MAX_INTEGER = 2**53 - 1
_DIAGNOSTICS = "elspeth.contracts.evidence_excerpt"
_HELPERS = {
    f"{_DIAGNOSTICS}.{name}": name
    for name in (
        "describe_value",
        "evidence_count",
        "evidence_field",
        "evidence_fields",
        "evidence_index",
        "evidence_type",
        "evidence_type_name",
        "excerpt_text",
    )
}
_HELPERS["elspeth.plugins.transforms._batch_row_types.sample_row_errors"] = "sample_row_errors"


def _helper_path(target: str) -> bool:
    return target in _HELPERS or any(name.startswith(target + ".") or target.startswith(name + ".") for name in _HELPERS)


def _name(node: ast.expr, name: str) -> bool:
    return isinstance(node, ast.Name) and node.id == name


def _integer(node: ast.expr) -> int | None:
    return node.value if isinstance(node, ast.Constant) and type(node.value) is int else None


def _fixed_size(arg: ast.expr) -> bool:
    return (isinstance(arg, (ast.Tuple, ast.List)) and not any(isinstance(item, ast.Starred) for item in arg.elts)) or (
        isinstance(arg, ast.Constant) and type(arg.value) in (str, bytes)
    )


def _definitions(scope: _Scope) -> dict[str, ast.stmt | None]:
    """Retain only direct, unique assignments and loops. None denotes an unknown binding."""
    definitions: dict[str, ast.stmt | None] = {}
    for stmt in scope.body:
        names, star = possibly_bound_names([stmt])
        if star:
            return {"*": None}
        for name in names:
            definitions[name] = None if name in definitions else stmt
    return definitions


class Bindings:
    def __init__(self, tree: ast.Module, parents: dict[int, ast.AST]) -> None:
        self.parents = parents
        self.module = _definitions(tree)
        self.shared = {name for node in ast.walk(tree) if isinstance(node, (ast.Global, ast.Nonlocal)) for name in node.names}
        self.functions: dict[_Function, dict[str, ast.stmt | None]] = {}
        self.helpers = self._helper_calls(tree)

    def _ancestors(self, node: ast.AST) -> Iterator[ast.AST]:
        while id(node) in self.parents:
            node = self.parents[id(node)]
            yield node

    def _builtin(self, name: str, uses: dict[str, ast.stmt | None], params: set[str]) -> bool:
        return name not in self.module and name not in uses and name not in params and name not in self.shared

    def _module_lookup(self, node: ast.expr, name: str) -> bool:
        """Only global references whose evaluation scope is unambiguous."""
        if "*" in self.module or name in self.shared:
            return False
        for child, parent in pairwise([node, *self._ancestors(node)]):
            if isinstance(parent, (ast.Lambda, ast.ListComp, ast.DictComp, ast.SetComp, ast.GeneratorExp)):
                return False
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if child not in parent.body:
                    return False
                if parent not in self.functions:
                    self.functions[parent] = _definitions(parent)
                if name in argument_names(parent.args) or name in self.functions[parent]:
                    return False
            if isinstance(parent, ast.ClassDef) and not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return False
        return True

    def builtin(self, expr: ast.expr, name: str) -> bool:
        return _name(expr, name) and name not in self.module and self._module_lookup(expr, name)

    def _helper_calls(self, tree: ast.Module) -> dict[ast.Call, str]:
        """Resolve absolute imports only. Treat namespace escapes or edits as loss of proof."""
        imports = {}
        for stmt in ast.walk(tree):
            if not isinstance(stmt, (ast.Import, ast.ImportFrom)):
                continue
            bindings = import_alias_effect(stmt).proven
            for name, target in bindings:
                if not _helper_path(target):
                    continue
                if self.module.get(name) is not stmt or sum(local == name for local, _ in bindings) != 1:
                    return {}
                imports[name] = target
        calls: dict[ast.Call, str] = {}
        if not imports:
            return calls
        for root in ast.walk(tree):
            if not isinstance(root, ast.Name) or root.id not in imports or not isinstance(root.ctx, ast.Load):
                continue
            target = imports[root.id]
            current: ast.expr = root
            parent = self.parents[id(current)]
            while isinstance(parent, ast.Attribute) and parent.value is current:
                target += "." + parent.attr
                current = parent
                parent = self.parents[id(current)]
            if not _helper_path(target):
                continue
            if not (isinstance(parent, ast.Call) and parent.func is current and target in _HELPERS):
                return {}
            if self._module_lookup(root, root.id):
                calls[parent] = _HELPERS[target]
        return calls

    def checked_text(self, value: ast.expr) -> bool:
        resolved = self.resolve(value)
        if isinstance(resolved, ast.Constant):
            return type(resolved.value) is str
        if not isinstance(value, ast.Name) or value.id in self.shared:
            return False
        enclosing = list(self._ancestors(value))
        owner = next((n for n in enclosing if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))), None)
        if owner is None or owner not in self.functions or value.id not in argument_names(owner.args) or value.id in self.functions[owner]:
            return False
        for child, parent in pairwise(enclosing):
            if parent is owner:
                break
            if isinstance(parent, ast.If) and child in parent.body:
                guard = parent.test
                if (
                    isinstance(guard, ast.Compare)
                    and len(guard.ops) == 1
                    and isinstance(guard.ops[0], ast.Is)
                    and self.builtin(guard.comparators[0], "str")
                    and isinstance(guard.left, ast.Call)
                    and self.builtin(guard.left.func, "type")
                    and len(guard.left.args) == 1
                    and not guard.left.keywords
                    and _name(guard.left.args[0], value.id)
                ):
                    return True
        return False

    def resolve(self, expr: ast.expr, *, checked_by: str | None = None) -> ast.expr:
        """Return an expression for the literal budget walk, or leave the value unproved."""
        if not isinstance(expr, (ast.Name, ast.Call)) or "*" in self.module:
            return expr
        enclosing = list(self._ancestors(expr))
        functions = [n for n in enclosing if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        if len(functions) > 1 or any(
            isinstance(n, (ast.Lambda, ast.GeneratorExp, ast.ListComp, ast.SetComp, ast.DictComp)) for n in enclosing
        ):
            return expr
        owner = functions[0] if functions else None
        if owner is None and any(isinstance(n, ast.ClassDef) for n in enclosing):
            return expr
        if owner is not None and owner not in self.functions:
            self.functions[owner] = _definitions(owner)
        uses = self.functions[owner] if owner else {}
        params = argument_names(owner.args) if owner else set()
        if "*" in uses:
            return expr
        if isinstance(expr, ast.Call):
            if (
                self._builtin("len", uses, params)
                and _name(expr.func, "len")
                and len(expr.args) == 1
                and _fixed_size(expr.args[0])
                and not expr.keywords
            ):
                return ast.Constant(0)  # A bounded integer occupies one scalar node.
            return expr
        name = expr.id
        if name in self.shared:
            return expr
        if name in params:
            if (
                name not in uses
                and all(self._builtin(b, uses, params) for b in ("type", "int"))
                and _guarded(expr, enclosing, exact_int=True)
            ):
                return ast.Constant(0)
            return expr
        local = name in uses
        stmt = uses[name] if local else self.module.get(name)
        if stmt is None or stmt.lineno >= expr.lineno:
            return expr
        if isinstance(stmt, ast.For) and local and _loop_index(stmt, expr, enclosing, checked_by):
            if all(self._builtin(b, uses, params) for b in ("enumerate", "range")):
                return ast.Constant(0)
            return expr
        if local and isinstance(stmt, (ast.If, ast.For)) and stmt in enclosing:
            # A fresh dictionary immediately before return dominates the use,
            # even inside an iteration. Require the same block and no rebinding.
            consumer = next((node for node in enclosing if isinstance(node, ast.Return)), None)
            if consumer is None or name in possibly_bound_names([consumer])[0]:
                return expr
            block = self.parents[id(consumer)]
            if not isinstance(block, (ast.If, ast.For)):
                return expr
            definition = next((prev for prev, current in pairwise(block.body) if current is consumer), None)
            if not isinstance(definition, (ast.Assign, ast.AnnAssign)) or not isinstance(definition.value, ast.Dict):
                return expr
            stmt = definition
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target = stmt.targets[0]
        elif isinstance(stmt, ast.AnnAssign):
            target = stmt.target
        else:
            return expr
        if not _name(target, name) or stmt.value is None:
            return expr
        value = stmt.value
        if isinstance(value, ast.Constant):
            return value
        if not local or owner is None:
            return expr
        if isinstance(value, ast.Call) and self.helpers.get(value) in {
            "evidence_count",
            "evidence_index",
            "evidence_field",
            "evidence_type",
            "evidence_type_name",
            "excerpt_text",
        }:
            # Scalars only. The consumer still checks both argument and destination.
            return value
        if (
            isinstance(value, ast.Call)
            and _name(value.func, "len")
            and self._builtin("len", uses, params)
            and len(value.args) == 1
            and not value.keywords
            and not isinstance(value.args[0], ast.Starred)
            and (checked_by == "evidence_count" or _fixed_size(value.args[0]) or _guarded(expr, enclosing, exact_int=False))
        ):
            return ast.Constant(0)
        if isinstance(value, (ast.Dict, ast.List, ast.Tuple)):
            return self._assembled(owner, expr, value)
        return expr

    def _assembled(self, owner: _Function, consumer: ast.Name, original: ast.Dict | ast.List | ast.Tuple) -> ast.expr:
        """Check every explicit write before the sole use. Refuse aliases, captures and later edits."""
        keys = list(original.keys) if isinstance(original, ast.Dict) else []
        values = list(original.values) if isinstance(original, ast.Dict) else []
        for ref in ast.walk(owner):
            if not isinstance(ref, ast.Name) or ref.id != consumer.id or ref is consumer or not isinstance(ref.ctx, ast.Load):
                continue
            target = self.parents[id(ref)]
            if not (isinstance(original, ast.Dict) and isinstance(target, ast.Subscript) and target.value is ref):
                return consumer
            stmt = self.parents[id(target)]
            parent = self.parents[id(stmt)]
            # A lone optional write is charged even when its predicate is false.
            optional = isinstance(parent, ast.If) and parent in owner.body and parent.body == [stmt] and not parent.orelse
            if not (
                isinstance(stmt, ast.Assign)
                and stmt.targets == [target]
                and (stmt in owner.body or optional)
                and original.lineno < stmt.lineno < consumer.lineno
            ):
                return consumer
            keys.append(target.slice)
            values.append(stmt.value)
        return ast.Dict(keys=keys, values=values) if isinstance(original, ast.Dict) else original


def _guarded(expr: ast.Name, enclosing: list[ast.AST], *, exact_int: bool) -> bool:
    """Positive branch of a literal integer range test, with exact type or builtin len provenance."""
    for child, parent in pairwise(enclosing):
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
            break
        if not isinstance(parent, ast.If) or child not in parent.body:
            continue
        test = parent.test
        if exact_int:
            if not isinstance(test, ast.BoolOp) or not isinstance(test.op, ast.And) or len(test.values) != 2:
                continue
            guard, test = test.values
            if not (
                isinstance(guard, ast.Compare)
                and len(guard.ops) == 1
                and isinstance(guard.ops[0], ast.Is)
                and _name(guard.comparators[0], "int")
                and isinstance(guard.left, ast.Call)
                and _name(guard.left.func, "type")
                and len(guard.left.args) == 1
                and _name(guard.left.args[0], expr.id)
                and not guard.left.keywords
            ):
                continue
        if not isinstance(test, ast.Compare):
            continue
        if exact_int:
            if not (
                len(test.ops) == 2 and _integer(test.left) == 0 and isinstance(test.ops[0], ast.LtE) and _name(test.comparators[0], expr.id)
            ):
                continue
        elif len(test.ops) != 1 or not _name(test.left, expr.id):
            continue
        limit = _integer(test.comparators[-1])
        if (
            limit is not None
            and isinstance(test.ops[-1], (ast.Lt, ast.LtE))
            and limit - int(isinstance(test.ops[-1], ast.Lt)) <= _MAX_INTEGER
        ):
            return True
    return False


def _loop_index(loop: ast.For, expr: ast.Name, enclosing: list[ast.AST], checked_by: str | None) -> bool:
    source = loop.iter
    if loop not in enclosing or enclosing[enclosing.index(loop) - 1] not in loop.body:
        return False
    if not isinstance(source, ast.Call) or len(source.args) != 1 or source.keywords or isinstance(source.args[0], ast.Starred):
        return False
    if expr.id in possibly_bound_names([*loop.body, *loop.orelse])[0]:
        return False
    stop = _integer(source.args[0])
    if _name(source.func, "range") and _name(loop.target, expr.id):
        return stop is not None and 0 <= stop <= _MAX_INTEGER + 1
    return (
        _name(source.func, "enumerate")
        and (checked_by == "evidence_index" or _fixed_size(source.args[0]))
        and isinstance(loop.target, ast.Tuple)
        and len(loop.target.elts) == 2
        and _name(loop.target.elts[0], expr.id)
        and isinstance(loop.target.elts[1], ast.Name)
        and loop.target.elts[1].id != expr.id
    )
