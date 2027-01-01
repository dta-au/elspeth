"""Check that live tool names in ComposerHint text have matching requirements.

The detector reads every hint written as a literal, a module constant or a
resolvable f-string, and fails closed on every other construction form it
recognizes. It offers no proof against code written to evade it.

Indirect references such as "the review tool" are outside this detector's
scope and rely on per-hint review.
"""

from __future__ import annotations

import ast
import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from pathlib import Path

import pytest

from elspeth.composer_mcp.server import _build_tool_defs
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.web.composer.pipeline_planner import planner_tool_definitions
from elspeth.web.composer.provider_gateway import composer_loop_tool_definitions
from elspeth.web.composer.tools._dispatch import get_tool_definitions
from tests.helpers.tree_gate import iter_gate_sources

_ROOT = Path(__file__).resolve().parents[3]
_UNREADABLE = {
    ("src/elspeth/contracts/plugin_assistance.py", "admit_composer_hint"): "Wire admission receives the text and requirements at runtime.",
}
# Reviewed f-string interpolations, keyed by (file, qualname). Each entry pins the exact unresolved expressions
# in source order and records why they are allowed. Static text, expressions and bare-name bindings are still checked.
_BATCH_CAP = "MAX_BATCH_ROWS, the imported integer row cap."
_INTERPOLATED = {
    ("src/elspeth/plugins/transforms/batch_drift_compare.py", "BatchDriftCompare.get_agent_assistance"): (
        ("MAX_BATCH_ROWS", "MAX_BATCH_ROWS"),
        _BATCH_CAP,
    ),
    ("src/elspeth/plugins/transforms/batch_duplicate_annotator.py", "BatchDuplicateAnnotator.get_agent_assistance"): (
        ("MAX_BATCH_ROWS", "MAX_BATCH_ROWS"),
        _BATCH_CAP,
    ),
    ("src/elspeth/plugins/transforms/batch_outlier_annotator.py", "BatchOutlierAnnotator.get_agent_assistance"): (
        ("MAX_BATCH_ROWS", "MAX_BATCH_ROWS"),
        _BATCH_CAP,
    ),
    ("src/elspeth/plugins/transforms/batch_paired_preference.py", "BatchPairedPreference.get_agent_assistance"): (
        ("MAX_BATCH_ROWS", "MAX_BATCH_ROWS"),
        _BATCH_CAP,
    ),
    ("src/elspeth/plugins/transforms/batch_rank.py", "BatchRank.get_agent_assistance"): (("MAX_BATCH_ROWS", "MAX_BATCH_ROWS"), _BATCH_CAP),
    ("src/elspeth/web/composer/tool_batch.py", "run_tool_batch._do_dispatch"): (
        ("len(pending)",),
        "len(pending), a count of pending proposals.",
    ),
    ("src/elspeth/web/composer/tools/blobs.py", "_blob_list_incomplete_hint"): (
        (
            "_BLOB_LIST_LIMIT",
            "total",
            "kind",
            "total - _BLOB_LIST_LIMIT",
            "kind",
            "_BLOB_LIST_LIMIT",
            "_BLOB_LIST_LIMIT",
            "total",
            "kind",
            "offset",
            "total - offset - _BLOB_LIST_LIMIT",
            "kind",
            "offset + _BLOB_LIST_LIMIT",
            "max(0, total - offset)",
            "total",
            "kind",
            "offset",
            "kind",
        ),
        "Page counts and offsets are integers. The kind is the local literal 'files' or 'ready files'.",
    ),
    ("src/elspeth/web/composer/tools/sources.py", "_replace_source"): (
        ("edge.id", "edge.to_node", "source.on_success", "edge.id", "edge.to_node"),
        "The id of an edge and the names of the outputs it led to and now leads to: data identifiers.",
    ),
    ("src/elspeth/web/composer/tools/sources.py", "_rebind_cautions"): (
        ("source_name", "enc", "enc", "source_name"),
        "The source name and the encoding returned by shown_encoding, then the source name in the separate column promise.",
    ),
    ("src/elspeth/web/composer/tools/sources.py", "_rebind_hints"): (
        ("source_name", "', '.join(names)", "source_name"),
        "source_name, the name of a source in the session. A source name can spell a tool name while serving solely as a data identifier. "
        "The other expression lists the source's own option names, sorted, which its plugin admitted; no value is shown.",
    ),
    ("src/elspeth/web/composer/tools/transforms.py", "_source_route_hint"): (
        ("source_name", "output_name"),
        "source_name, as in _rebind_hints, and the name of an output of the same pipeline: data identifiers.",
    ),
    ("src/elspeth/web/composer/tools/state_inspection.py", "_summarized_validation"): (
        ("_plural(len(validation.errors), 'error')", "_plural(len(validation.warnings), 'warning')", "len(shown)"),
        "Error, warning and shown-entry counts.",
    ),
}


def _live_tool_pattern() -> re.Pattern[str]:
    web = {definition["name"] for definition in get_tool_definitions()}
    web_loop = {definition["function"]["name"] for definition in composer_loop_tool_definitions(ToolContractDialect.NONE)}
    planner = {definition["function"]["name"] for definition in planner_tool_definitions(dialect=ToolContractDialect.NONE)}
    mcp = {definition["name"] for definition in _build_tool_defs()}
    alternatives = "|".join(re.escape(name) for name in sorted(web | web_loop | planner | mcp))
    assert alternatives
    return re.compile(rf"\b(?:{alternatives})\b")


def _literal_string(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _constant_string(node: ast.expr, constants: dict[str, str], ambiguous: frozenset[str]) -> str | None:
    """A string literal, or a module string constant whose binding is not ambiguous."""
    if isinstance(node, ast.Name):
        return None if node.id in ambiguous else constants.get(node.id)
    return _literal_string(node)


def _interpolated(value: ast.FormattedValue, constants: dict[str, str], ambiguous: frozenset[str]) -> str | None:
    """The text an f-string interpolation inserts, when it is a known string with no conversion but ``!s``."""
    if value.format_spec is not None or value.conversion not in (-1, ord("s")):
        return None
    return _constant_string(value.value, constants, ambiguous)


class _BindingVisitor(ast.NodeVisitor):
    def _bind(self, name: str) -> None:
        raise NotImplementedError

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self._bind(node.id)

    def visit_alias(self, node: ast.alias) -> None:
        if node.name != "*":
            self._bind(node.asname or node.name.split(".")[0])

    # Bindings that store a bare str name on the node instead of an ast.Name(Store).
    def _bind_named(self, node: ast.MatchAs | ast.MatchStar | ast.ExceptHandler | ast.TypeVar | ast.ParamSpec | ast.TypeVarTuple) -> None:
        if node.name is not None:
            self._bind(node.name)
        self.generic_visit(node)

    visit_MatchAs = _bind_named
    visit_MatchStar = _bind_named
    visit_ExceptHandler = _bind_named
    visit_TypeVar = _bind_named
    visit_ParamSpec = _bind_named
    visit_TypeVarTuple = _bind_named

    def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
        if node.rest is not None:
            self._bind(node.rest)
        self.generic_visit(node)


class _Bindings(_BindingVisitor):
    """Count module-level bindings of each name and collect names bound in any nested scope."""

    def __init__(self, module: ast.Module) -> None:
        self.depth = 0
        self.module: Counter[str] = Counter()
        self.nested: set[str] = set()
        self.wildcard_import = False
        self.visit(module)

    def _bind(self, name: str) -> None:
        if self.depth == 0:
            self.module[name] += 1
        else:
            self.nested.add(name)

    def _visit_nested(self, node: ast.AST) -> None:
        self.depth += 1
        self.generic_visit(node)
        self.depth -= 1

    def _visit_definition(self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._bind(node.name)
        self._visit_nested(node)

    visit_ClassDef = _visit_definition
    visit_FunctionDef = _visit_definition
    visit_AsyncFunctionDef = _visit_definition
    visit_Lambda = _visit_nested
    visit_ListComp = _visit_nested
    visit_SetComp = _visit_nested
    visit_DictComp = _visit_nested
    visit_GeneratorExp = _visit_nested

    def visit_arg(self, node: ast.arg) -> None:
        self._bind(node.arg)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self.wildcard_import |= any(alias.name == "*" for alias in node.names)
        self.generic_visit(node)

    def ambiguous(self) -> frozenset[str]:
        """Names whose binding at a use site cannot be read from the module alone."""
        return frozenset({name for name, count in self.module.items() if count > 1} | self.nested)


type _Scope = ast.Module | ast.FunctionDef | ast.AsyncFunctionDef


class _InterpolationBindings(_BindingVisitor):
    """Collect assignment values in one scope, recording other bindings as None."""

    def __init__(self, scope: _Scope) -> None:
        self.values: defaultdict[str, list[ast.expr | None]] = defaultdict(list)
        for statement in scope.body:
            self.visit(statement)

    def _bind(self, name: str) -> None:
        self.values[name].append(None)

    def _visit_definition(self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._bind(node.name)
        for decorator in node.decorator_list:
            self.visit(decorator)
        if isinstance(node, ast.ClassDef):
            for argument in (*node.bases, *node.keywords):
                self.visit(argument)
        else:
            self._visit_defaults(node.args)

    visit_ClassDef = _visit_definition
    visit_FunctionDef = _visit_definition
    visit_AsyncFunctionDef = _visit_definition

    def _visit_defaults(self, arguments: ast.arguments) -> None:
        for default in (*arguments.defaults, *arguments.kw_defaults):
            if default is not None:
                self.visit(default)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._visit_defaults(node.args)

    def visit_comprehension(self, node: ast.comprehension) -> None:
        # The iteration target is comprehension-local. Walrus bindings in its expressions belong to the enclosing scope.
        self.visit(node.iter)
        for condition in node.ifs:
            self.visit(condition)

    def _visit_assignment_target(self, target: ast.expr, value: ast.expr | None) -> None:
        if isinstance(target, ast.Name):
            self.values[target.id].append(value)
        else:
            self.visit(target)

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            self._visit_assignment_target(target, node.value)
        self.visit(node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._visit_assignment_target(node.target, node.value)
        self.visit(node.annotation)
        if node.value is not None:
            self.visit(node.value)


def _literal_choice(node: ast.expr | None) -> tuple[str, ...] | None:
    """The string alternatives of a literal choice, or None for another expression."""
    if isinstance(node, ast.Constant):
        if isinstance(node.value, str):
            return (node.value,)
        if type(node.value) is int:
            return ()
    if isinstance(node, ast.IfExp):
        body = _literal_choice(node.body)
        alternative = _literal_choice(node.orelse)
        if body is not None and alternative is not None:
            return body + alternative
    return None


def _module_constants(module: ast.Module, ambiguous: frozenset[str]) -> dict[str, str]:
    """Module-level string constants; one derived from an ambiguous or unknown name is not a constant."""
    constants: dict[str, str] = {}
    for statement in module.body:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target, value = statement.targets[0], statement.value
        elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
            target, value = statement.target, statement.value
        else:
            continue
        if not isinstance(target, ast.Name):
            continue
        resolved = _constant_string(value, constants, ambiguous)
        if isinstance(value, ast.JoinedStr):
            parts = [
                _interpolated(part, constants, ambiguous) if isinstance(part, ast.FormattedValue) else _literal_string(part)
                for part in value.values
            ]
            if all(part is not None for part in parts):
                resolved = "".join(part for part in parts if part is not None)
        if resolved is None:
            constants.pop(target.id, None)
        else:
            constants[target.id] = resolved
    return constants


def _read_text(node: ast.expr, constants: dict[str, str], ambiguous: frozenset[str]) -> tuple[tuple[str, ...], tuple[ast.expr, ...]] | None:
    """A hint's readable text segments and its unresolved interpolations, or None when it cannot be read.

    An f-string is read as its literal parts with every known string it
    interpolates (a literal, or a module constant with an unambiguous binding,
    with no conversion but ``!s``) substituted in place. Every other
    interpolation is returned as unresolved for the caller to check against
    the expressions pinned at its site.
    """
    if not isinstance(node, ast.JoinedStr):
        text = _constant_string(node, constants, ambiguous)
        return ((text,), ()) if text is not None else None
    segments: list[str] = []
    unresolved: list[ast.expr] = []
    current = ""
    for value in node.values:
        literal = _literal_string(value)
        if literal is not None:
            current += literal
            continue
        assert isinstance(value, ast.FormattedValue)
        resolved = _interpolated(value, constants, ambiguous)
        if resolved is not None:
            current += resolved
        else:
            unresolved.append(value.value)
            segments.append(current)
            current = ""
    segments.append(current)
    return tuple(segment for segment in segments if segment), tuple(unresolved)


def _read_requirements(node: ast.expr | None) -> frozenset[str] | None:
    if node is None:
        return frozenset()
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name) or node.func.id != "frozenset" or node.keywords:
        return None
    if not node.args:
        return frozenset()
    if len(node.args) == 1 and isinstance(node.args[0], ast.Set):
        names = [_literal_string(element) for element in node.args[0].elts]
        if all(name is not None for name in names):
            return frozenset(name for name in names if name is not None)
    return None


def _type_expression_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """The nodes of a type expression, stopping at runtime values inside it: call arguments and lambda bodies.

    ``Annotated[tuple[ComposerHint, ...], BeforeValidator(ComposerHint)]`` names the type in its first part, but its
    validator would build hints at runtime, so that argument stays subject to the reference rule. Assignment
    expressions and their contents also stay subject to the reference rule.
    """
    if isinstance(node, ast.NamedExpr):
        return
    yield node
    if isinstance(node, ast.Call | ast.Lambda):
        return
    for child in ast.iter_child_nodes(node):
        yield from _type_expression_nodes(child)


def _class_body_assignments(node: ast.AST) -> Iterator[ast.Assign | ast.AnnAssign]:
    """Find assignments in a class-body statement without entering nested namespaces."""
    if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
        return
    if isinstance(node, ast.Assign | ast.AnnAssign):
        yield node
        return
    for child in ast.iter_child_nodes(node):
        yield from _class_body_assignments(child)


def _rebind_text(module: ast.Module) -> ast.JoinedStr:
    """Follow the caution back to both pieces of text. Fail on any other producer."""
    functions = {f.name: f for f in module.body if isinstance(f, ast.FunctionDef)}
    check = functions["_check_kept_options"]
    caller = functions["_execute_set_source_from_blob"]
    (call,) = [n for n in ast.walk(module) if isinstance(n, ast.Call) and ast.unparse(n.func) == "_rebind_cautions"]
    assert [ast.unparse(k.value) for k in call.keywords if k.arg == "caution"] == ["note"]
    stores = [n for n in ast.walk(caller) if isinstance(n, ast.Name) and n.id == "note" and isinstance(n.ctx, ast.Store)]
    assert len(stores) == 2 and call in list(ast.walk(caller))
    assert any(isinstance(n, ast.Assign) and ast.unparse(n) == "note = None" for n in caller.body)
    assert any(isinstance(n, ast.Assign) and ast.unparse(n).startswith("refusal, note = _check_kept_options(") for n in ast.walk(caller))
    (base,) = [n.value for n in ast.walk(check) if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "note"]
    (encoding,) = [n.value for n in ast.walk(check) if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "enc"]
    assert isinstance(encoding, ast.IfExp) and (ast.unparse(encoding.body), ast.unparse(encoding.orelse)) == (
        "None",
        "shown_encoding(sample)",
    )
    assert not any(
        isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id == "caution" for n in ast.walk(functions["_rebind_cautions"])
    )
    returns = [n.value for n in ast.walk(check) if isinstance(n, ast.Return) and isinstance(n.value, ast.Tuple)]
    (suffix,) = [n for n in ast.walk(check.body[-1]) if isinstance(n, ast.JoinedStr)]
    assert isinstance(base, ast.JoinedStr)
    full_note = f"None if fit.checked else note + ({ast.unparse(suffix)} if enc else '')"
    assert sorted(ast.unparse(r.elts[1]) for r in returns) == ["None", full_note, "note"]
    return ast.JoinedStr(values=[*base.values, *suffix.values])


class _HintScan(ast.NodeVisitor):
    def __init__(self, file: str, module: ast.Module, tool_names: re.Pattern[str]) -> None:
        self.file = file
        self.module = module
        self.tool_names = tool_names
        bindings = _Bindings(module)
        self.ambiguous = bindings.ambiguous()
        self.constants = {} if bindings.wildcard_import else _module_constants(module, self.ambiguous)
        nodes = list(ast.walk(module))
        self.constructor_names = {"ComposerHint"} | {
            name.asname or name.name
            for node in nodes
            if isinstance(node, ast.ImportFrom) and node.module == "elspeth.contracts.plugin_assistance"
            for name in node.names
            if name.name == "ComposerHint"
        }
        # Class-body assignments create attributes. Each class is scanned separately.
        class_assignments = {
            assignment
            for node in nodes
            if isinstance(node, ast.ClassDef)
            for statement in node.body
            for assignment in _class_body_assignments(statement)
        }
        alias_nodes = [node for node in nodes if node not in class_assignments]
        # Aliases made by assignment (``Hint = ComposerHint``, ``A = B = ComposerHint``), to a fixed point.
        aliases = [
            (target.id, node.value)
            for node in alias_nodes
            if isinstance(node, ast.Assign) and all(isinstance(target, ast.Name) for target in node.targets)
            for target in node.targets
            if isinstance(target, ast.Name)
        ] + [
            (node.target.id, node.value)
            for node in alias_nodes
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None
        ]
        while True:
            added = {name for name, value in aliases if name not in self.constructor_names and self._is_constructor(value)}
            if not added:
                break
            self.constructor_names |= added
        self.sanctioned = self._sanctioned_references(module, {id(value) for _, value in aliases})
        self.scope: list[str] = []
        self.binding_scope: _Scope = module
        self.interpolation_bindings: dict[_Scope, _InterpolationBindings] = {}
        self.count = 0
        self.unreadable: Counter[tuple[str, str]] = Counter()
        self._interpolations: defaultdict[tuple[str, str], list[tuple[int, int, tuple[str, ...]]]] = defaultdict(list)
        self.findings: list[str] = []
        self.visit(module)
        self.unresolved = {
            site: tuple(expression for _, _, expressions in sorted(constructions) for expression in expressions)
            for site, constructions in self._interpolations.items()
        }

    def _is_constructor(self, node: ast.AST) -> bool:
        return (isinstance(node, ast.Name) and node.id in self.constructor_names) or (
            isinstance(node, ast.Attribute) and node.attr == "ComposerHint"
        )

    def _sanctioned_references(self, module: ast.Module, alias_values: set[int]) -> set[int]:
        """References to the constructor that build no hint: calls (checked), aliases, type tests and annotations."""
        sanctioned = set(alias_values)
        roots: list[ast.AST] = []
        for node in ast.walk(module):
            if isinstance(node, ast.Call):
                sanctioned.add(id(node.func))
                if isinstance(node.func, ast.Name) and node.func.id in {"isinstance", "issubclass", "type"}:
                    roots.extend(node.args)
                if (isinstance(node.func, ast.Name) and node.func.id == "cast") or (
                    isinstance(node.func, ast.Attribute) and node.func.attr == "cast"
                ):
                    roots.extend(node.args[:1])
            elif isinstance(node, ast.Compare):
                roots.extend([node.left, *node.comparators])
            elif isinstance(node, ast.arg) and node.annotation is not None:
                roots.append(node.annotation)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.returns is not None:
                roots.append(node.returns)
            elif isinstance(node, ast.AnnAssign):
                roots.append(node.annotation)
            elif isinstance(node, ast.TypeAlias):
                roots.append(node.value)
        # A call sanctions only its own func; a type test, cast or annotation sanctions the type expression it holds.
        for root in roots:
            sanctioned |= {id(node) for node in _type_expression_nodes(root)}
        return sanctioned

    def _site(self) -> tuple[str, str]:
        return (self.file, ".".join(self.scope) or "<module>")

    def _visit_scope(self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        enclosing_scope = self.binding_scope
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            self.binding_scope = node
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()
        self.binding_scope = enclosing_scope

    visit_ClassDef = _visit_scope
    visit_FunctionDef = _visit_scope
    visit_AsyncFunctionDef = _visit_scope

    def _reference(self, node: ast.Name | ast.Attribute) -> None:
        # The constructor referenced anywhere else (a default, partial, a container, a tuple unpack) builds hints this
        # scan cannot read.
        if self._is_constructor(node) and id(node) not in self.sanctioned:
            self.count += 1
            self.unreadable[self._site()] += 1

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self._reference(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self._reference(node)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if self._is_constructor(node.func):
            self._check_hint(node)
        self.generic_visit(node)

    def _check_hint(self, node: ast.Call) -> None:
        self.count += 1
        args = dict(zip(("text", "requires_tools"), node.args, strict=False))
        for keyword in node.keywords:
            if keyword.arg not in {"text", "requires_tools"} or keyword.arg in args:
                break
            args[keyword.arg] = keyword.value
        else:
            if len(node.args) <= 2 and "text" in args:
                text = args["text"]
                if self._site() == ("src/elspeth/web/composer/tools/sources.py", "_rebind_cautions") and ast.unparse(text) == "caution":
                    text = _rebind_text(self.module)
                read = _read_text(text, self.constants, self.ambiguous)
                requirements = _read_requirements(args.get("requires_tools"))
                if read is not None and requirements is not None:
                    segments, unresolved = read
                    named = {name for part in segments for name in self.tool_names.findall(part)}
                    if missing := named - requirements:
                        self.findings.append(f"{self.file}:{node.lineno} names tools missing from requires_tools: {sorted(missing)}")
                    if unresolved:
                        self._check_interpolations(node, unresolved)
                    return
        self.unreadable[self._site()] += 1

    def _check_interpolations(self, node: ast.Call, unresolved: tuple[ast.expr, ...]) -> None:
        site = self._site()
        spellings = tuple(ast.unparse(expression) for expression in unresolved)
        self._interpolations[site].append((node.lineno, node.col_offset, spellings))
        unreadable = False
        for expression, spelling in zip(unresolved, spellings, strict=True):
            if self.tool_names.search(spelling):
                self.findings.append(f"{self.file}:{node.lineno} interpolates a tool name: {spelling}")
            if not isinstance(expression, ast.Name):
                continue
            if self.binding_scope not in self.interpolation_bindings:
                self.interpolation_bindings[self.binding_scope] = _InterpolationBindings(self.binding_scope)
            values = self.interpolation_bindings[self.binding_scope].values.get(expression.id, ())
            choices = [_literal_choice(value) for value in values]
            if None in choices:
                unreadable = True
            if any(self.tool_names.search(text) for choice in choices if choice is not None for text in choice):
                self.findings.append(f"{self.file}:{node.lineno} interpolates a tool name through {expression.id}")
        if unreadable:
            self.unreadable[site] += 1


def _assert_bindings(
    scans: list[_HintScan],
    exemptions: dict[tuple[str, str], str],
    allowances: dict[tuple[str, str], tuple[tuple[str, ...], str]] | None = None,
) -> None:
    assert sum(scan.count for scan in scans) > 0, "No ComposerHint constructions counted"
    unreadable: Counter[tuple[str, str]] = Counter()
    unresolved: dict[tuple[str, str], tuple[str, ...]] = {}
    findings: list[str] = []
    for scan in scans:
        unreadable.update(scan.unreadable)
        for site, expressions in scan.unresolved.items():
            unresolved[site] = unresolved.get(site, ()) + expressions
        findings.extend(scan.findings)
    assert unreadable == Counter(exemptions.keys()), f"Unreadable ComposerHint constructions: {dict(unreadable)}"
    allowed = {site: expressions for site, (expressions, _reason) in (allowances or {}).items()}
    assert unresolved == allowed, f"Unresolved ComposerHint interpolations: {unresolved}"
    assert not findings, "\n".join(findings)


def test_composer_hints_bind_tools_named_in_text() -> None:
    pattern = _live_tool_pattern()
    scans = [_HintScan(source.path.relative_to(_ROOT).as_posix(), source.tree, pattern) for source in iter_gate_sources(_ROOT / "src")]
    _assert_bindings(scans, _UNREADABLE, _INTERPOLATED)


_SITE = ("control.py", "<module>")
_ALLOW = {_SITE: (("count",), "control")}
_ALLOW_KIND = {("control.py", "f"): (("kind",), "control")}
_UNRESOLVED = "Unresolved ComposerHint interpolations"
_UNREADABLE_MESSAGE = "Unreadable ComposerHint"
_MISSING = "names tools missing"


@pytest.mark.parametrize(
    ("source", "allowances", "count", "failure"),
    [
        # Text and requirements.
        ('ComposerHint("Call inspect_source first", frozenset())', {}, 1, _MISSING),
        ('ComposerHint("the inspect_sources_list key", frozenset())', {}, 1, None),
        ('ComposerHint("Call inspect_source first", frozenset({"inspect_source"}))', {}, 1, None),
        ('T = "Call inspect_source"\nComposerHint(T, frozenset())', {}, 1, _MISSING),
        ('TOOL = "inspect_source"\nComposerHint(f"Call {TOOL} first", frozenset())', {}, 1, _MISSING),
        ('TOOL = "inspect_source"\nComposerHint(f"Call {TOOL} first", frozenset({"inspect_source"}))', {}, 1, None),
        # Interpolations: a known string is read in place; any other expression needs a reviewed allowance.
        ("ComposerHint(f\"Call {'inspect_source'} first\", frozenset())", {}, 1, _MISSING),
        ('TOOL = "inspect_source"\nComposerHint(f"Call {TOOL!s} first", frozenset())', {}, 1, _MISSING),
        ('def f():\n    tool = "inspect_source"\n    return ComposerHint(f"Call {tool} first", frozenset())', {}, 1, _UNRESOLVED),
        ('ComposerHint(f"{x}", frozenset())', {}, 1, _UNRESOLVED),
        ('TOOL = "inspect_source"\nComposerHint(f"Call {TOOL!r} first", frozenset())', {}, 1, _UNRESOLVED),
        ('ComposerHint(f"Up to {count} rows", frozenset())', _ALLOW, 1, None),
        ('ComposerHint(f"Up to {count} rows", frozenset())\nComposerHint(f"{n} more", frozenset())', _ALLOW, 2, _UNRESOLVED),
        ('ComposerHint(f"Call inspect_source for {x}", frozenset())', {_SITE: (("x",), "control")}, 1, _MISSING),
        (
            "ComposerHint(f\"Call {names['inspect_source']}\", frozenset())",
            {_SITE: (("names['inspect_source']",), "control")},
            1,
            "interpolates a tool name",
        ),
        ('ComposerHint("General", frozenset())', _ALLOW, 1, _UNRESOLVED),
        ('def f(r):\n    kind = "ready files" if r else "files"\n    return ComposerHint(f"{kind}", frozenset())', _ALLOW_KIND, 1, None),
        (
            'def f(r):\n    kind = "inspect_source" if r else "files"\n    return ComposerHint(f"{kind}", frozenset())',
            _ALLOW_KIND,
            1,
            "interpolates a tool name through kind",
        ),
        ('def f(r):\n    kind = pick(r)\n    return ComposerHint(f"{kind}", frozenset())', _ALLOW_KIND, 1, _UNREADABLE_MESSAGE),
        ('ComposerHint(f"{total}", frozenset())', _ALLOW, 1, _UNRESOLVED),
        ('ComposerHint(f"{count} of {total}", frozenset())', _ALLOW, 1, _UNRESOLVED),
        (
            'pair(key=ComposerHint(f"{first}", frozenset()), *(ComposerHint(f"{second}", frozenset()),))',
            {_SITE: (("first", "second"), "control")},
            2,
            None,
        ),
        # Bindings: a name rebound anywhere, or bound in a nested scope, cannot be read from the module.
        (
            'TEXT = "General guidance"\ndef assistance():\n    TEXT = "Call inspect_source"\n    return ComposerHint(TEXT, frozenset())',
            {},
            1,
            _UNREADABLE_MESSAGE,
        ),
        ('TEXT = "General guidance"\nComposerHint(TEXT, frozenset())\nTEXT = "Call inspect_source"', {}, 1, _UNREADABLE_MESSAGE),
        ('TOOL = "General"\ndef f(TOOL):\n    return ComposerHint(f"Call {TOOL} first", frozenset())', {}, 1, _UNRESOLVED),
        (
            'TEXT = "General"\nif enabled:\n    TEXT = "Call inspect_source"\nGUIDANCE = TEXT\nComposerHint(GUIDANCE, frozenset())',
            {},
            1,
            _UNREADABLE_MESSAGE,
        ),
        (
            'TEXT = "General"\nif enabled:\n    TEXT = "Call inspect_source"\nGUIDANCE = f"{TEXT}."\nComposerHint(GUIDANCE, frozenset())',
            {},
            1,
            _UNREADABLE_MESSAGE,
        ),
        (
            'TEXT = "General"\ndef f(v):\n    match v:\n        case {"g": TEXT}:\n            return ComposerHint(TEXT, frozenset())',
            {},
            1,
            _UNREADABLE_MESSAGE,
        ),
        (
            'TEXT = "General"\ndef f(v):\n    match v:\n        case [*TEXT]:\n            return ComposerHint(TEXT, frozenset())',
            {},
            1,
            _UNREADABLE_MESSAGE,
        ),
        (
            'TEXT = "General"\ndef f(v):\n    match v:\n        case {**TEXT}:\n            return ComposerHint(TEXT, frozenset())',
            {},
            1,
            _UNREADABLE_MESSAGE,
        ),
        (
            'TEXT = "General"\ndef f():\n    try:\n        pass\n    except E as TEXT:\n        return ComposerHint(TEXT, frozenset())',
            {},
            1,
            _UNREADABLE_MESSAGE,
        ),
        ('TEXT = "General guidance"\nfrom guidance import *\nComposerHint(TEXT, frozenset())', {}, 1, _UNREADABLE_MESSAGE),
        ('TEXT = "General guidance"\nif enabled:\n    from guidance import *\nComposerHint(f"{TEXT}", frozenset())', {}, 1, _UNRESOLVED),
        # Constructor references: every reference that is not a checked call, an alias, a type test or a type expression
        # counts as a construction this scan cannot read.
        ('Hint = ComposerHint\nComposerHint("General", frozenset())\nHint("Call inspect_source", frozenset())', {}, 2, _MISSING),
        ('Hint = Make = ComposerHint\nComposerHint("General", frozenset())\nHint("Call inspect_source", frozenset())', {}, 2, _MISSING),
        ('make = partial(ComposerHint, "Call inspect_source")\nComposerHint("General", frozenset())', {}, 2, _UNREADABLE_MESSAGE),
        (
            'def f(make=ComposerHint):\n    return make("Call inspect_source", frozenset())\nComposerHint("General", frozenset())',
            {},
            2,
            _UNREADABLE_MESSAGE,
        ),
        ('Hint, other = ComposerHint, 1\nComposerHint("General", frozenset())', {}, 2, _UNREADABLE_MESSAGE),
        ('type H = Annotated[str, BeforeValidator(ComposerHint)]\nComposerHint("General", frozenset())', {}, 2, _UNREADABLE_MESSAGE),
        (
            'ComposerHint("General guidance", frozenset())\n'
            'if (make := ComposerHint) is not None:\n    make("Call inspect_source", frozenset())',
            {},
            2,
            _UNREADABLE_MESSAGE,
        ),
        (
            'ComposerHint("General guidance", frozenset())\n'
            'isinstance(None, (make := ComposerHint))\nmake("Call inspect_source", frozenset())',
            {},
            2,
            _UNREADABLE_MESSAGE,
        ),
        (
            'ComposerHint("General guidance", frozenset())\ncast((make := ComposerHint), None)\nmake("Call inspect_source", frozenset())',
            {},
            2,
            _UNREADABLE_MESSAGE,
        ),
        (
            "class Guidance:\n    make = ComposerHint\n"
            'ComposerHint("General guidance", frozenset())\nGuidance.make("Call inspect_source", frozenset())',
            {},
            2,
            _UNREADABLE_MESSAGE,
        ),
        (
            "class Guidance:\n    if enabled:\n        make = ComposerHint\n"
            'ComposerHint("General guidance", frozenset())\nGuidance.make("Call inspect_source", frozenset())',
            {},
            2,
            _UNREADABLE_MESSAGE,
        ),
        (
            "class Guidance:\n    try:\n        make = ComposerHint\n    except E:\n        pass\n"
            'ComposerHint("General guidance", frozenset())\nGuidance.make("Call inspect_source", frozenset())',
            {},
            2,
            _UNREADABLE_MESSAGE,
        ),
        (
            'class G:\n    def f(self):\n        make = ComposerHint\n        return make("Call inspect_source", frozenset())\n'
            'ComposerHint("General guidance", frozenset())',
            {},
            2,
            _MISSING,
        ),
        (
            "type H = tuple[ComposerHint, ...]\ndef f(h: ComposerHint) -> list[ComposerHint]:\n"
            "    assert isinstance(h, ComposerHint) and type(h) is ComposerHint\n    return cast(list[ComposerHint], [h])\n"
            'ComposerHint("General", frozenset())',
            {},
            1,
            None,
        ),
    ],
    ids=[
        "unbound",
        "longer-identifier",
        "bound",
        "module-constant",
        "f-string-constant",
        "f-string-constant-bound",
        "literal-interpolation",
        "str-conversion",
        "local-tool-name",
        "unresolved",
        "repr-conversion",
        "allowed-site",
        "allowance-count",
        "allowed-site-static-text",
        "allowed-site-interpolated-tool",
        "stale-allowance",
        "allowed-local-literal",
        "allowed-local-tool",
        "allowed-local-nonliteral",
        "allowed-expression-changed",
        "allowed-expression-added",
        "allowed-source-order",
        "local-shadow",
        "module-rebind",
        "parameter-shadow",
        "derived-constant",
        "derived-f-string-constant",
        "match-capture",
        "match-star",
        "match-mapping-rest",
        "except-name",
        "wildcard-import",
        "wildcard-import-interpolation",
        "alias",
        "chained-alias",
        "partial",
        "default-argument",
        "tuple-unpack",
        "type-expression-validator",
        "walrus-compare",
        "walrus-type-test",
        "walrus-cast",
        "class-alias",
        "class-alias-conditional",
        "class-alias-try",
        "method-alias",
        "type-uses",
    ],
)
def test_composer_hint_binding_detector_controls(
    source: str, allowances: dict[tuple[str, str], tuple[tuple[str, ...], str]], count: int, failure: str | None
) -> None:
    scan = _HintScan("control.py", ast.parse(source), _live_tool_pattern())
    assert scan.count == count
    if failure is None:
        _assert_bindings([scan], {}, allowances)
    else:
        with pytest.raises(AssertionError, match=failure):
            _assert_bindings([scan], {}, allowances)


def test_composer_hint_allowances_are_each_load_bearing() -> None:
    """Removing any reviewed site or expression turns the whole-tree check red."""
    pattern = _live_tool_pattern()
    scans = [_HintScan(source.path.relative_to(_ROOT).as_posix(), source.tree, pattern) for source in iter_gate_sources(_ROOT / "src")]
    assert len(_INTERPOLATED) == 12
    for site, (expressions, reason) in _INTERPOLATED.items():
        reduced = {other: entry for other, entry in _INTERPOLATED.items() if other != site}
        with pytest.raises(AssertionError, match=_UNRESOLVED):
            _assert_bindings(scans, _UNREADABLE, reduced)
        for index in range(len(expressions)):
            shortened = expressions[:index] + expressions[index + 1 :]
            with pytest.raises(AssertionError, match=_UNRESOLVED):
                _assert_bindings(scans, _UNREADABLE, reduced | {site: (shortened, reason)})
