"""Schema publication requires validation, while new validated callers are allowed."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.helpers.tree_gate import iter_gate_sources

ROOT = Path(__file__).parents[3]
BUILDER = "elspeth.contracts.contract_builder"
ADMISSION = "elspeth.plugins.sources._schema_admission"
CONSTRUCTORS = {
    f"{BUILDER}.ValidatedRow": (BUILDER, "ContractBuilder.validate_row"),
    f"{ADMISSION}.SourceSchemaAdmission": (ADMISSION, "admit_source_row"),
}


def _origin(node: ast.expr, bindings: dict[str, str]) -> str:
    if isinstance(node, ast.Name):
        return bindings.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return f"{_origin(node.value, bindings)}.{node.attr}"
    return ""


def _violations(module: str, tree: ast.Module) -> list[str]:
    bindings = {"ValidatedRow": f"{module}.ValidatedRow", "SourceSchemaAdmission": f"{module}.SourceSchemaAdmission"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            for alias in node.names:
                bindings[alias.asname or alias.name] = f"{node.module}.{alias.name}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                bindings[alias.asname or alias.name.split(".")[0]] = alias.name if alias.asname else alias.name.split(".")[0]
    # Resolve finite chains of ordinary callable aliases as well as imports.
    for _ in range(len(tuple(ast.walk(tree)))):
        changed = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, (ast.Name, ast.Attribute)):
                origin = _origin(node.value, bindings)
                for target in node.targets:
                    if isinstance(target, ast.Name) and origin in CONSTRUCTORS and bindings.get(target.id) != origin:
                        bindings[target.id] = origin
                        changed = True
        if not changed:
            break

    failures: list[str] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.scope: list[str] = []
            self.admissions: list[set[str]] = []

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            self.scope.append(node.name)
            self.generic_visit(node)
            self.scope.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.scope.append(node.name)
            self.admissions.append(
                {
                    target.id
                    for item in ast.walk(node)
                    if isinstance(item, ast.Assign)
                    and isinstance(item.value, ast.Call)
                    and _origin(item.value.func, bindings) == f"{ADMISSION}.admit_source_row"
                    for target in item.targets
                    if isinstance(target, ast.Name)
                }
            )
            self.generic_visit(node)
            self.admissions.pop()
            self.scope.pop()

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self.visit_FunctionDef(ast.FunctionDef(name=node.name, args=node.args, body=node.body, decorator_list=node.decorator_list))

        def visit_Call(self, node: ast.Call) -> None:
            origin = _origin(node.func, bindings)
            if origin in CONSTRUCTORS and (module, ".".join(self.scope)) != CONSTRUCTORS[origin]:
                failures.append(f"{module}:{'.'.join(self.scope)} constructs {origin}")
            self.generic_visit(node)

        def visit_Assign(self, node: ast.Assign) -> None:
            for target in node.targets:
                if not isinstance(target, ast.Attribute) or target.attr != "_field_resolution":
                    continue
                value = node.value
                if isinstance(value, ast.Constant) and value.value is None:
                    continue
                # CSV headers are a file-level declaration, independent of row values.
                if (
                    self.scope
                    and self.scope[-1] in {"_load_csv", "_load_from_file"}
                    and isinstance(value, ast.Call)
                    and _origin(value.func, bindings) == "elspeth.plugins.sources.field_normalization.resolve_field_names"
                ):
                    continue
                if (
                    isinstance(value, ast.Attribute)
                    and value.attr == "resolution"
                    and isinstance(value.value, ast.Name)
                    and self.admissions
                    and value.value.id in self.admissions[-1]
                ):
                    continue
                failures.append(f"{module}:{'.'.join(self.scope)} publishes unchecked field resolution")
            self.generic_visit(node)

        def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
            if node.value is not None:
                self.visit_Assign(ast.Assign(targets=[node.target], value=node.value))

    Visitor().visit(tree)
    return failures


def test_source_schema_publication_uses_validation_authority() -> None:
    failures = []
    for source in iter_gate_sources(ROOT / "src"):
        module = ".".join(source.path.relative_to(ROOT / "src").with_suffix("").parts)
        failures.extend(_violations(module, source.tree))
    assert failures == []


@pytest.mark.parametrize(
    "source",
    [
        f"from {BUILDER} import ValidatedRow\ndef make():\n return ValidatedRow(None, None, None, {{}}, True)",
        f"from {BUILDER} import ValidatedRow as Permit\ndef make():\n return Permit(None, None, None, {{}}, True)",
        f"import {BUILDER} as builder\ndef make():\n return builder.ValidatedRow(None, None, None, {{}}, True)",
        f"from {BUILDER} import ValidatedRow\nAlias = ValidatedRow\ndef make():\n return Alias(None, None, None, {{}}, True)",
        f"from {ADMISSION} import SourceSchemaAdmission\ndef make():\n return SourceSchemaAdmission(None, None, None)",
        "def publish(self, prospective_resolution):\n self._field_resolution = prospective_resolution",
        "async def publish(self, prospective_resolution):\n self._field_resolution = prospective_resolution",
    ],
)
def test_publication_guard_detects_unchecked_construction(source: str) -> None:
    assert _violations("elspeth.plugins.sources.example", ast.parse(source))


def test_publication_guard_accepts_new_validated_caller() -> None:
    source = f"""
from {ADMISSION} import admit_source_row
def publish(self, row, schema, builder, contract, resolution):
    accepted = admit_source_row(row, schema_config=schema, guaranteed_fields=frozenset(),
                                source_written_fields=frozenset(), builder=builder,
                                contract=contract, resolution=resolution, infer_sparse=True,
                                source_row_index=0)
    self._field_resolution = accepted.resolution
    return accepted.contract
"""
    assert _violations("elspeth.plugins.sources.example", ast.parse(source)) == []
