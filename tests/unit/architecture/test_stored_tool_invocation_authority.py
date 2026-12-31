"""Reserve recognized public chat invocation reads and writes to their owner.

The gate sees literal keys in application code, evaluation helpers and staging
scripts. Dynamic keys and opaque pass-through are outside its reach. The owner
also handles invocation fields in the detached messages listing.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.helpers.tree_gate import iter_gate_sources

_ROOT = Path(__file__).resolve().parents[3]
_SRC = _ROOT / "src" / "elspeth"
_OWNER = _SRC / "web" / "composer" / "stored_tool_invocation.py"


def _is_invocation(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and node.value == "invocation"


def _invocation_sites(tree: ast.Module) -> list[int]:
    sites: list[int] = []
    for node in ast.walk(tree):
        if (
            (isinstance(node, ast.Subscript) and _is_invocation(node.slice))
            or (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"get", "pop"}
                and node.args
                and _is_invocation(node.args[0])
            )
            or (
                isinstance(node, ast.Compare)
                and any(
                    isinstance(operator, ast.In | ast.NotIn) and _is_invocation(operand)
                    for operand, operator in zip((node.left, *node.comparators[:-1]), node.ops, strict=True)
                )
            )
        ):
            sites.append(node.lineno)
        elif isinstance(node, ast.Dict):
            keys = {key.value for key in node.keys if isinstance(key, ast.Constant) and type(key.value) is str}
            if {"_kind", "invocation"} <= keys:
                sites.append(node.lineno)
    return sites


def test_production_invocation_envelopes_have_one_owner() -> None:
    findings: list[str] = []
    scanned: set[Path] = set()
    for root in (_SRC, _ROOT / "evals" / "lib", _ROOT / "scripts" / "staging"):
        for parsed in iter_gate_sources(root):
            scanned.add(parsed.path)
            sites = _invocation_sites(parsed.tree)
            if parsed.path == _OWNER:
                assert sites, "the owner must exercise the invocation gate"
            else:
                findings.extend(f"{parsed.path.relative_to(_ROOT)}:{line}" for line in sites)
    assert {_OWNER, _ROOT / "evals/lib/decode_tools.py", _ROOT / "scripts/staging/turn_evidence.py"} <= scanned
    assert not findings, "\n".join(findings)


@pytest.mark.parametrize(
    "statement",
    [
        'envelope["invocation"]',
        'envelope.get("invocation")',
        '"invocation" in envelope',
        '"invocation" not in envelope',
        '{"_kind": "audit", "invocation": x}',
    ],
)
def test_invocation_gate_detects_envelope_access_and_construction(statement: str) -> None:
    assert _invocation_sites(ast.parse(statement)) == [1]


def test_invocation_gate_allows_other_fields() -> None:
    source = 'value = envelope.get("_kind")'
    assert _invocation_sites(ast.parse(source)) == []
