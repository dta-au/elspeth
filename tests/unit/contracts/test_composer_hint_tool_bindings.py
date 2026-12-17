"""Detect live tool names missing from ComposerHint requirements.

Indirect references such as "the review tool" are outside this detector's
scope and rely on per-hint review.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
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


def _constant_string(node: ast.expr, constants: dict[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    return _literal_string(node)


def _module_constants(module: ast.Module) -> dict[str, str]:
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
        resolved = _constant_string(value, constants)
        if isinstance(value, ast.JoinedStr):
            parts = [
                _constant_string(part.value, constants)
                if isinstance(part, ast.FormattedValue) and part.conversion == -1 and part.format_spec is None
                else _literal_string(part)
                for part in value.values
            ]
            if all(part is not None for part in parts):
                resolved = "".join(part for part in parts if part is not None)
        if resolved is None:
            constants.pop(target.id, None)
        else:
            constants[target.id] = resolved
    return constants


def _read_text(node: ast.expr, constants: dict[str, str]) -> tuple[str, ...]:
    if isinstance(node, ast.JoinedStr):
        return tuple(part for value in node.values if (part := _literal_string(value)) is not None)
    text = _constant_string(node, constants)
    return (text,) if text is not None else ()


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


class _HintScan(ast.NodeVisitor):
    def __init__(self, file: str, module: ast.Module, tool_names: re.Pattern[str]) -> None:
        self.file = file
        self.tool_names = tool_names
        self.constants = _module_constants(module)
        self.constructor_names = {"ComposerHint"} | {
            name.asname or name.name
            for node in ast.walk(module)
            if isinstance(node, ast.ImportFrom) and node.module == "elspeth.contracts.plugin_assistance"
            for name in node.names
            if name.name == "ComposerHint"
        }
        self.scope: list[str] = []
        self.count = 0
        self.unreadable: Counter[tuple[str, str]] = Counter()
        self.findings: list[str] = []
        self.visit(module)

    def _visit_scope(self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_ClassDef = _visit_scope
    visit_FunctionDef = _visit_scope
    visit_AsyncFunctionDef = _visit_scope

    def visit_Call(self, node: ast.Call) -> None:
        if (isinstance(node.func, ast.Name) and node.func.id in self.constructor_names) or (
            isinstance(node.func, ast.Attribute) and node.func.attr == "ComposerHint"
        ):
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
                parts = _read_text(args["text"], self.constants)
                requirements = _read_requirements(args.get("requires_tools"))
                if parts and requirements is not None:
                    named = {name for part in parts for name in self.tool_names.findall(part)}
                    if missing := named - requirements:
                        self.findings.append(f"{self.file}:{node.lineno} names tools missing from requires_tools: {sorted(missing)}")
                    return
        self.unreadable[(self.file, ".".join(self.scope) or "<module>")] += 1


def _assert_bindings(scans: list[_HintScan], exemptions: dict[tuple[str, str], str]) -> None:
    assert sum(scan.count for scan in scans) > 0, "No ComposerHint constructions counted"
    unreadable: Counter[tuple[str, str]] = Counter()
    findings: list[str] = []
    for scan in scans:
        unreadable.update(scan.unreadable)
        findings.extend(scan.findings)
    assert unreadable == Counter(exemptions.keys()), f"Unreadable ComposerHint constructions: {dict(unreadable)}"
    assert not findings, "\n".join(findings)


def test_composer_hints_bind_tools_named_in_text() -> None:
    pattern = _live_tool_pattern()
    scans = [_HintScan(source.path.relative_to(_ROOT).as_posix(), source.tree, pattern) for source in iter_gate_sources(_ROOT / "src")]
    _assert_bindings(scans, _UNREADABLE)


@pytest.mark.parametrize(
    ("source", "failure"),
    [
        ('ComposerHint("Call inspect_source first", frozenset())', "names tools missing"),
        ('ComposerHint("the inspect_sources_list key", frozenset())', None),
        ('ComposerHint(f"Call inspect_source for {x}", frozenset())', "names tools missing"),
        ('T = "Call inspect_source"\nComposerHint(T, frozenset())', "names tools missing"),
        ('ComposerHint(f"{x}", frozenset())', "Unreadable ComposerHint"),
        ('ComposerHint("Call inspect_source first", frozenset({"inspect_source"}))', None),
    ],
    ids=["unbound", "longer-identifier", "f-string-literal", "module-constant", "unreadable", "bound"],
)
def test_composer_hint_binding_detector_controls(source: str, failure: str | None) -> None:
    scan = _HintScan("control.py", ast.parse(source), _live_tool_pattern())
    assert scan.count == 1
    if failure is None:
        _assert_bindings([scan], {})
    else:
        with pytest.raises(AssertionError, match=failure):
            _assert_bindings([scan], {})
