"""Pin every production import, call, and reference to deferred secret authority."""

from __future__ import annotations

import ast
from pathlib import Path

from tests.helpers.tree_gate import iter_gate_sources

_CONSTRUCTOR = "DeferredSecretValueValidation"
_CONTEXT_VAR = "_DEFERRED_SECRET_VALUE_VALIDATION"
_CONTEXT_SET = "_DEFERRED_SECRET_VALUE_VALIDATION.set"
_CONTEXT_FUNCTION = "deferred_secret_value_validation"
_SYMBOLS = frozenset({_CONSTRUCTOR, _CONTEXT_VAR, _CONTEXT_SET, _CONTEXT_FUNCTION})
_ALLOWED = frozenset(
    {
        ("elspeth/composer_mcp/server.py", "<module>", "import", _CONSTRUCTOR),
        ("elspeth/composer_mcp/server.py", "_build_stdio_server.stdio_runtime_preflight", "call", _CONSTRUCTOR),
        ("elspeth/core/secrets.py", "<module>", "import", _CONSTRUCTOR),
        ("elspeth/core/secrets.py", "<module>", "annotation", _CONSTRUCTOR),
        ("elspeth/core/secrets.py", "deferred_secret_value_validation", "annotation", _CONSTRUCTOR),
        ("elspeth/core/secrets.py", "deferred_secret_value_validation", "value", _CONSTRUCTOR),
        ("elspeth/core/secrets.py", "deferred_secret_value_validation", "call", _CONTEXT_SET),
        ("elspeth/core/secrets.py", "deferred_secret_value_validation", "value", _CONTEXT_VAR),
        ("elspeth/core/secrets.py", "deferred_secret_names", "value", _CONTEXT_VAR),
        ("elspeth/core/secrets.py", "is_deferred_secret_value", "value", _CONTEXT_VAR),
        ("elspeth/core/secrets.py", "is_deferred_secret_value", "value", _CONSTRUCTOR),
        ("elspeth/core/secrets.py", "refuse_deferred_secret_validation_in_run", "value", _CONTEXT_VAR),
        ("elspeth/web/composer/tools/_common.py", "<module>", "import", _CONSTRUCTOR),
        ("elspeth/web/composer/tools/_common.py", "<module>", "import", _CONTEXT_FUNCTION),
        ("elspeth/web/composer/tools/_common.py", "_prevalidate_plugin_options", "call", _CONSTRUCTOR),
        ("elspeth/web/composer/tools/_common.py", "_prevalidate_plugin_options", "call", _CONTEXT_FUNCTION),
        ("elspeth/web/execution/validation.py", "<module>", "import", _CONSTRUCTOR),
        ("elspeth/web/execution/validation.py", "<module>", "import", _CONTEXT_FUNCTION),
        ("elspeth/web/execution/validation.py", "validate_pipeline", "annotation", _CONSTRUCTOR),
        ("elspeth/web/execution/validation.py", "validate_pipeline", "call", _CONTEXT_FUNCTION),
        ("elspeth/web/sessions/routes/_helpers.py", "<module>", "import", _CONSTRUCTOR),
        ("elspeth/web/sessions/routes/_helpers.py", "_runtime_preflight_for_state", "annotation", _CONSTRUCTOR),
        ("elspeth/web/sessions/routes/composer/state.py", "<module>", "import", _CONSTRUCTOR),
        (
            "elspeth/web/sessions/routes/composer/state.py",
            "_require_yaml_export_preflight.preflight",
            "call",
            _CONSTRUCTOR,
        ),
    }
)


class _AuthoritySiteVisitor(ast.NodeVisitor):
    def __init__(self, path: str) -> None:
        self.path = path
        self.aliases: list[dict[str, str]] = [{}]
        self.scopes: list[str] = []
        self.sites: set[tuple[str, str, str, str]] = set()
        self.suppressed_nodes: set[int] = set()
        self.annotation_depth = 0

    def _record(self, kind: str, symbol: str) -> None:
        self.sites.add((self.path, ".".join(self.scopes) if self.scopes else "<module>", kind, symbol))

    def _symbol(self, node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            return self.aliases[-1].get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            if node.attr == "set" and self._symbol(node.value) == _CONTEXT_VAR:
                return _CONTEXT_SET
            if node.attr in _SYMBOLS:
                return node.attr
        return None

    def _visit_annotation(self, node: ast.expr) -> None:
        self.annotation_depth += 1
        try:
            self.visit(node)
        finally:
            self.annotation_depth -= 1

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.scopes.append(node.name)
        self.aliases.append(self.aliases[-1].copy())
        self.generic_visit(node)
        self.aliases.pop()
        self.scopes.pop()

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scopes.append(node.name)
        self.aliases.append(self.aliases[-1].copy())
        for decorator in node.decorator_list:
            self.visit(decorator)
        self.visit(node.args)
        if node.returns is not None:
            self._visit_annotation(node.returns)
        for statement in node.body:
            self.visit(statement)
        self.aliases.pop()
        self.scopes.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_arg(self, node: ast.arg) -> None:
        if node.annotation is not None:
            self._visit_annotation(node.annotation)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._visit_annotation(node.annotation)
        if node.value is not None:
            self.visit(node.value)
        self.visit(node.target)
        if isinstance(node.target, ast.Name):
            symbol = self._symbol(node.value) if node.value is not None else None
            if symbol in _SYMBOLS:
                self.aliases[-1][node.target.id] = symbol
            else:
                self.aliases[-1].pop(node.target.id, None)

    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        for target in node.targets:
            self.visit(target)
            if isinstance(target, ast.Name):
                symbol = self._symbol(node.value)
                if symbol in _SYMBOLS:
                    self.aliases[-1][target.id] = symbol
                else:
                    self.aliases[-1].pop(target.id, None)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            if alias.name in _SYMBOLS:
                self._record("import", alias.name)
                self.aliases[-1][alias.asname or alias.name] = alias.name

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            symbol = alias.name.rsplit(".", 1)[-1]
            if symbol in _SYMBOLS:
                self._record("import", symbol)
                if alias.asname is not None:
                    self.aliases[-1][alias.asname] = symbol

    def visit_Call(self, node: ast.Call) -> None:
        symbol = self._symbol(node.func)
        if symbol in _SYMBOLS:
            self._record("call", symbol)
            self.suppressed_nodes.add(id(node.func))
            if symbol == _CONTEXT_SET and isinstance(node.func, ast.Attribute):
                self.suppressed_nodes.add(id(node.func.value))
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        symbol = self._symbol(node)
        if isinstance(node.ctx, ast.Load) and symbol in _SYMBOLS and id(node) not in self.suppressed_nodes:
            self._record("annotation" if self.annotation_depth else "value", symbol)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        symbol = self._symbol(node)
        if isinstance(node.ctx, ast.Load) and symbol in _SYMBOLS and id(node) not in self.suppressed_nodes:
            self._record("annotation" if self.annotation_depth else "value", symbol)
        if symbol != _CONTEXT_SET:
            self.generic_visit(node)


def _sites_in_tree(tree: ast.AST, path: str) -> set[tuple[str, str, str, str]]:
    visitor = _AuthoritySiteVisitor(path)
    visitor.visit(tree)
    return visitor.sites


def _sites(source: str, path: str) -> set[tuple[str, str, str, str]]:
    return _sites_in_tree(ast.parse(source), path)


def test_authority_site_instrument_has_positive_and_negative_controls() -> None:
    server = "elspeth/composer_mcp/server.py"
    allowed_scope = "_build_stdio_server.stdio_runtime_preflight"
    allowed_source = "def _build_stdio_server():\n    def stdio_runtime_preflight():\n        "
    forbidden = "elspeth/cli.py"
    constructor_call = (server, allowed_scope, "call", _CONSTRUCTOR)
    assert _sites(allowed_source + "DeferredSecretValueValidation()\n", server) == {constructor_call}
    assert _sites("def run():\n    DeferredSecretValueValidation()\n", forbidden) - _ALLOWED
    assert not _sites("def run():\n    return None\n", forbidden)

    assert _sites(allowed_source + "secrets.DeferredSecretValueValidation()\n", server) == {constructor_call}
    assert _sites("def run():\n    secrets.DeferredSecretValueValidation()\n", forbidden) - _ALLOWED
    module_alias = "import elspeth.contracts.secrets as secret_contracts\n"
    assert _sites(module_alias + allowed_source + "secret_contracts.DeferredSecretValueValidation()\n", server) == {constructor_call}
    assert _sites(module_alias + "def run():\n    secret_contracts.DeferredSecretValueValidation()\n", forbidden) - _ALLOWED

    alias_import = "from elspeth.contracts.secrets import DeferredSecretValueValidation as D\n"
    assert _sites(alias_import + allowed_source + "D()\n", server) == {
        (server, "<module>", "import", _CONSTRUCTOR),
        constructor_call,
    }
    assert _sites(alias_import + "def run():\n    D()\n", forbidden) - _ALLOWED

    core = "elspeth/core/secrets.py"
    set_call = (core, "deferred_secret_value_validation", "call", _CONTEXT_SET)
    assert _sites("def deferred_secret_value_validation():\n    _DEFERRED_SECRET_VALUE_VALIDATION.set(None)\n", core) == {set_call}
    assert _sites("def run():\n    holder._DEFERRED_SECRET_VALUE_VALIDATION.set(None)\n", forbidden) - _ALLOWED

    common = "elspeth/web/composer/tools/_common.py"
    assert _sites("def _prevalidate_plugin_options():\n    DeferredSecretValueValidation()\n", common) == {
        (common, "_prevalidate_plugin_options", "call", _CONSTRUCTOR)
    }
    assert _sites("class K:\n    def _prevalidate_plugin_options(self):\n        DeferredSecretValueValidation()\n", common) - _ALLOWED

    context_alias = "from elspeth.core.secrets import _DEFERRED_SECRET_VALUE_VALIDATION as V\n"
    assert _sites(context_alias + "def deferred_secret_value_validation():\n    V.set(None)\n", core) == {
        (core, "<module>", "import", _CONTEXT_VAR),
        set_call,
    }
    assert _sites(context_alias + "def run():\n    V.set(None)\n", forbidden) == {
        (forbidden, "<module>", "import", _CONTEXT_VAR),
        (forbidden, "run", "call", _CONTEXT_SET),
    }
    assert _sites("def run():\n    _DEFERRED_SECRET_VALUE_VALIDATION.set(None)\n", forbidden) - _ALLOWED
    context_module_alias = "import elspeth.core.secrets as secret_context\n"
    assert _sites(
        context_module_alias + "def deferred_secret_value_validation():\n    secret_context._DEFERRED_SECRET_VALUE_VALIDATION.set(None)\n",
        core,
    ) == {set_call}
    assert (
        _sites(context_module_alias + "def run():\n    secret_context._DEFERRED_SECRET_VALUE_VALIDATION.set(None)\n", forbidden) - _ALLOWED
    )

    assert _sites(allowed_source + "D = DeferredSecretValueValidation\n", server) == {(server, allowed_scope, "value", _CONSTRUCTOR)}
    assert _sites("D = DeferredSecretValueValidation\nD()\n", forbidden) - _ALLOWED

    assert _sites(allowed_source + "functools.partial(DeferredSecretValueValidation)\n", server) == {
        (server, allowed_scope, "value", _CONSTRUCTOR)
    }
    assert _sites("functools.partial(DeferredSecretValueValidation)\n", forbidden) - _ALLOWED

    indirect = "copy_context().run(_DEFERRED_SECRET_VALUE_VALIDATION.set, None)\n"
    assert _sites(allowed_source + indirect, server) == {(server, allowed_scope, "value", _CONTEXT_SET)}
    assert _sites(indirect, forbidden) - _ALLOWED

    assert _sites("def run(value: DeferredSecretValueValidation):\n    return value\n", forbidden) - _ALLOWED
    assert _sites("import elspeth.contracts.secrets.DeferredSecretValueValidation as D\n", server) == {
        (server, "<module>", "import", _CONSTRUCTOR)
    }
    assert _sites("import elspeth.contracts.secrets.DeferredSecretValueValidation as D\n", forbidden) - _ALLOWED

    validation = "elspeth/web/execution/validation.py"
    real_form = (
        "from elspeth.contracts.secrets import DeferredSecretValueValidation\n"
        "from elspeth.core.secrets import deferred_secret_value_validation\n"
        "def validate_pipeline(deferred_secret_values: DeferredSecretValueValidation):\n"
        "    scope = deferred_secret_value_validation(deferred_secret_values)\n"
    )
    assert _sites(real_form, validation) == {
        (validation, "<module>", "import", _CONSTRUCTOR),
        (validation, "<module>", "import", _CONTEXT_FUNCTION),
        (validation, "validate_pipeline", "annotation", _CONSTRUCTOR),
        (validation, "validate_pipeline", "call", _CONTEXT_FUNCTION),
    }

    construct_in_validation = (
        "def validate_pipeline():\n    with deferred_secret_value_validation(DeferredSecretValueValidation()):\n        pass\n"
    )
    assert (validation, "validate_pipeline", "call", _CONSTRUCTOR) in _sites(construct_in_validation, validation) - _ALLOWED

    helpers = "elspeth/web/sessions/routes/_helpers.py"
    alias_in_preflight = "def _runtime_preflight_for_state():\n    D = DeferredSecretValueValidation\n    return D()\n"
    assert (helpers, "_runtime_preflight_for_state", "call", _CONSTRUCTOR) in _sites(alias_in_preflight, helpers) - _ALLOWED
    partial_in_preflight = "def _runtime_preflight_for_state():\n    return functools.partial(DeferredSecretValueValidation)()\n"
    assert (helpers, "_runtime_preflight_for_state", "value", _CONSTRUCTOR) in _sites(partial_in_preflight, helpers) - _ALLOWED

    set_alias_in_read = "def is_deferred_secret_value():\n    s = _DEFERRED_SECRET_VALUE_VALIDATION.set\n    s(1)\n"
    assert (core, "is_deferred_secret_value", "value", _CONTEXT_SET) in _sites(set_alias_in_read, core) - _ALLOWED

    function_alias_elsewhere = "def run():\n    g = deferred_secret_value_validation\n    g(x)\n"
    assert (forbidden, "run", "call", _CONTEXT_FUNCTION) in _sites(function_alias_elsewhere, forbidden) - _ALLOWED


def test_every_production_authority_site_is_allowlisted() -> None:
    root = Path(__file__).resolve().parents[4] / "src"
    found: set[tuple[str, str, str, str]] = set()
    visited: set[str] = set()
    for parsed in iter_gate_sources(root / "elspeth"):
        relative_path = parsed.path.relative_to(root).as_posix()
        visited.add(relative_path)
        found.update(_sites_in_tree(parsed.tree, relative_path))
    assert len(visited) > 10
    assert "elspeth/composer_mcp/server.py" in visited
    assert found == _ALLOWED
