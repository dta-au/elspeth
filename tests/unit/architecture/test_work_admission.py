"""New engine callers must retain the typed work-admission boundary.

The checker permits additional correctly typed callers. It checks direct
calls and import aliases, not dynamic dispatch or arbitrary value aliases.
Mypy checks callers of the typed verbs; this gate checks their implementation
and the permit constructor, which Python's type system cannot make private.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from tests.helpers.tree_gate import iter_gate_sources

ROOT = Path(__file__).resolve().parents[3]
ENGINE = ROOT / "src/elspeth/engine"
SOURCE = ROOT / "src/elspeth"


def _violations(tree: ast.Module, path: str, *, engine_verbs: bool = True) -> list[str]:
    permit_names = {"AdmissionPermit"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "elspeth.engine.admission":
            permit_names.update(alias.asname or alias.name for alias in node.names if alias.name == "AdmissionPermit")

    def is_permit(node: ast.expr | None) -> bool:
        return (
            (isinstance(node, ast.Name) and node.id in permit_names)
            or (isinstance(node, ast.Attribute) and node.attr == "AdmissionPermit")
            or (isinstance(node, ast.Constant) and node.value in permit_names)
        )

    violations: list[str] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.functions: list[ast.FunctionDef | ast.AsyncFunctionDef] = []

        def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            self.functions.append(node)
            self.generic_visit(node)
            self.functions.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            if any(is_permit(base) for base in node.bases):
                violations.append(f"{node.name}: permit subclass")
            self.generic_visit(node)

        def visit_Call(self, node: ast.Call) -> None:
            function = self.functions[-1] if self.functions else None
            name = function.name if function is not None else "<module>"
            if is_permit(node.func) and (path != "admission.py" or name != "admit_work"):
                violations.append(f"{name}: permit construction")
            verb = None
            if isinstance(node.func, ast.Attribute) and node.func.attr in {"process", "claim_ready", "runtime_preflight"}:
                verb = node.func.attr
            if isinstance(node.func, ast.Attribute) and node.func.attr == "accept" and ast.unparse(node.func.value) == "batch_runtime":
                verb = "batch accept"
            if (
                isinstance(node.func, ast.Name)
                and node.func.id == "next"
                and path in {"admission.py", "orchestrator/source_iteration.py", "orchestrator/source_snapshot.py"}
            ):
                verb = "source advance"
            if engine_verbs and verb is not None:
                args = [] if function is None else [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]
                if not any(is_permit(arg.annotation) for arg in args):
                    violations.append(f"{name}: {verb} without typed permit")
            self.generic_visit(node)

    Visitor().visit(tree)
    return violations


def test_engine_admission_verbs_require_permits() -> None:
    findings = {}
    saw_gate = False
    for parsed in iter_gate_sources(SOURCE):
        in_engine = parsed.path.is_relative_to(ENGINE)
        relative = parsed.path.relative_to(ENGINE if in_engine else SOURCE).as_posix()
        saw_gate |= in_engine and relative == "admission.py"
        found = _violations(parsed.tree, relative, engine_verbs=in_engine)
        if found:
            findings[relative] = found
    assert saw_gate, "admission module must be scanned"
    assert findings == {}


@pytest.mark.parametrize("verb", ["plugin.process(rows, ctx)", "scheduler.claim_ready()", "plugin.runtime_preflight(ctx)", "next(rows)"])
def test_admission_gate_rejects_untyped_new_callers(verb: str) -> None:
    tree = ast.parse(f"def added(rows, ctx):\n    return {verb}\n")
    assert _violations(tree, "orchestrator/source_iteration.py")


def test_admission_gate_accepts_an_additional_typed_caller() -> None:
    tree = ast.parse(
        "from elspeth.engine.admission import AdmissionPermit as Permit\n"
        "def added(permit: Permit, plugin, rows, ctx):\n"
        "    permit.consume()\n"
        "    return plugin.process(rows, ctx)\n"
    )
    assert _violations(tree, "added.py") == []


@pytest.mark.parametrize("expression", ["AdmissionPermit()", "admission.AdmissionPermit()", "Permit()"])
def test_only_the_gate_constructs_permits(expression: str) -> None:
    tree = ast.parse(f"from elspeth.engine.admission import AdmissionPermit as Permit\ndef added():\n    return {expression}\n")
    assert _violations(tree, "added.py") == ["added: permit construction"]
