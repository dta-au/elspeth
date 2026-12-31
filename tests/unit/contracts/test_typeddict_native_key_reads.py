"""Keep TypedDict presence checks on the resolver for postponed annotations."""

from __future__ import annotations

import ast
from collections import Counter, defaultdict
from collections.abc import Iterator
from pathlib import Path

from tests.helpers.tree_gate import iter_gate_sources

_EXPECTED_READS = {"__required_keys__": 1, "__optional_keys__": 1}
_EXEMPT_SCOPES = (
    ("src/elspeth/contracts/declaration_contracts.py", "_resolve_typeddict_key_sets"),
    # Fingerprints the declared native sets, not a key-presence decision.
    ("src/elspeth/contracts/runtime_val_manifest.py", "_payload_schema_hash"),
)


def _native_key_reads(node: ast.AST, scope: str = "") -> Iterator[tuple[str, ast.Attribute]]:
    if isinstance(node, ast.Attribute) and node.attr in _EXPECTED_READS:
        yield scope or "<module>", node

    body_scope = scope
    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        name = "<lambda>" if isinstance(node, ast.Lambda) else node.name
        body_scope = f"{scope}.{name}" if scope else name

    for field, value in ast.iter_fields(node):
        child_scope = body_scope if field == "body" else scope
        if isinstance(value, ast.AST):
            yield from _native_key_reads(value, child_scope)
        elif isinstance(value, list):
            for child in value:
                if isinstance(child, ast.AST):
                    yield from _native_key_reads(child, child_scope)


def test_native_typeddict_key_reads_are_limited_to_the_named_exemptions() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    exemptions: dict[tuple[str, str], list[ast.Attribute]] = defaultdict(list)
    offenders: list[str] = []
    for parsed in iter_gate_sources(repo_root / "src/elspeth"):
        path = parsed.path.relative_to(repo_root).as_posix()
        for scope, read in _native_key_reads(parsed.tree):
            key = (path, scope)
            if key in _EXEMPT_SCOPES:
                exemptions[key].append(read)
            else:
                offenders.append(f"{path}:{read.lineno} {scope} {read.attr}")

    for path, scope in _EXEMPT_SCOPES:
        reads = exemptions[path, scope]
        counts = Counter(read.attr for read in reads)
        if counts != _EXPECTED_READS:
            offenders.append(f"{path} {scope} expected {_EXPECTED_READS}, found {dict(counts)}")
            offenders.extend(f"{path}:{read.lineno} {scope} {read.attr}" for read in reads)

    assert not offenders, "Use resolve_payload_schema_key_sets for TypedDict key presence:\n" + "\n".join(offenders)
