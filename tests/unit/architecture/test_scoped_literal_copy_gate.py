"""Ratchet exact string vocabulary copies without loading the scanned modules."""

from __future__ import annotations

import ast
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.helpers.tree_gate import ParsedPythonFile, iter_gate_sources

_ROOT = Path(__file__).resolve().parents[3]
_SCOPES = (
    "src/elspeth/web/composer",
    "src/elspeth/web/sessions",
    "src/elspeth/contracts",
    "src/elspeth/composer_mcp",
    "scripts/cicd",
)
_BASELINE = Path(__file__).with_name("scoped_literal_copy_baseline.tsv")


@dataclass(frozen=True, order=True, slots=True)
class _Key:
    path: str
    symbol: str
    owner: str

    def label(self) -> str:
        return f"{self.path} :: {self.symbol} :: {self.owner}"


@dataclass(frozen=True, slots=True)
class _Hit:
    key: _Key
    line: int
    owner_path: str
    owner_line: int


@dataclass(frozen=True, slots=True)
class _LiteralDefinition:
    path: str
    name: str
    line: int
    parts: Sequence[ast.expr]


def _live_sources(root: Path) -> Iterator[ParsedPythonFile]:
    for scope in _SCOPES:
        sources = iter_gate_sources(root / scope)
        first = next(sources, None)
        assert first is not None, f"Literal-copy gate found no Python sources in {scope}"
        yield first
        yield from sources


def _strings(nodes: Iterable[ast.expr | None]) -> frozenset[str] | None:
    values: set[str] = set()
    for node in nodes:
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            return None
        values.add(node.value)
    return frozenset(values)


def _is_named(node: ast.expr, names: tuple[str, ...]) -> bool:
    return (isinstance(node, ast.Name) and node.id in names) or (isinstance(node, ast.Attribute) and node.attr in names)


def _binding(node: ast.AST) -> tuple[str, ast.expr | None, int] | None:
    if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
        return node.targets[0].id, node.value, node.lineno
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return node.target.id, node.value, node.lineno
    if isinstance(node, ast.TypeAlias) and isinstance(node.name, ast.Name):
        return node.name.id, node.value, node.lineno
    return None


def _literal_parts(node: ast.expr | None) -> Sequence[ast.expr] | None:
    if isinstance(node, ast.Subscript) and _is_named(node.value, ("Literal",)):
        return node.slice.elts if isinstance(node.slice, ast.Tuple) else (node.slice,)
    return None


def _literal_members(
    definition: _LiteralDefinition,
    definitions: dict[str, list[_LiteralDefinition]],
    imports_by_path: dict[str, list[ast.alias]],
) -> frozenset[str] | None:
    def resolve_name(path: str, name: str) -> _LiteralDefinition | None:
        local = [candidate for candidate in definitions.get(name, ()) if candidate.path == path]
        if local:
            return local[0] if len(local) == 1 else None
        imported = {alias.name for alias in imports_by_path[path] if (alias.asname or alias.name) == name}
        if len(imported) != 1:
            return None
        candidates = definitions.get(next(iter(imported)), ())
        return candidates[0] if len(candidates) == 1 else None

    def flatten(parts: Sequence[ast.expr], path: str, active: frozenset[tuple[str, str]]) -> frozenset[str] | None:
        values: set[str] = set()
        for part in parts:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                values.add(part.value)
                continue
            if isinstance(part, ast.Name):
                target = resolve_name(path, part.id)
                if target is None or (target.path, target.name) in active:
                    return None
                members = flatten(target.parts, target.path, active | {(target.path, target.name)})
            elif (nested := _literal_parts(part)) is not None:
                members = flatten(nested, path, active)
            else:
                return None
            if members is None:
                return None
            values.update(members)
        return frozenset(values) if values else None

    return flatten(definition.parts, definition.path, frozenset({(definition.path, definition.name)}))


def _enum_owner(node: ast.AST) -> tuple[str, frozenset[str], int] | None:
    if isinstance(node, ast.ClassDef) and any(_is_named(base, ("StrEnum", "Enum")) for base in node.bases):
        members = _strings(item.value for item in node.body if isinstance(item, ast.Assign))
        if members is not None and len(members) >= 2:
            return node.name, members, node.lineno
    return None


def _enclosing_symbol(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    names: list[str] = []
    binding_name: str | None = None
    in_function = False
    current = parents.get(node)
    while current is not None:
        if isinstance(current, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            names.append(current.name)
            in_function |= isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef))
        elif binding_name is None and (binding := _binding(current)) is not None:
            binding_name = binding[0]
        current = parents.get(current)
    if not in_function and binding_name is not None:
        names.insert(0, binding_name)
    return ".".join(reversed(names)) or "<module>"


def _scoped_hits(root: Path, sources: Iterable[ParsedPythonFile]) -> Iterator[_Hit]:
    # This is a by-name join over ASTs, not Python import resolution.
    owners: dict[frozenset[str], list[tuple[str, str, int]]] = defaultdict(list)
    definitions: dict[str, list[_LiteralDefinition]] = defaultdict(list)
    imports_by_path: dict[str, list[ast.alias]] = {}
    copies: list[tuple[str, str, int, frozenset[str], set[str]]] = []
    for source in sources:
        path = source.path.relative_to(root).as_posix()
        nodes = tuple(ast.walk(source.tree))
        parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
        imports_by_path[path] = [alias for node in nodes if isinstance(node, ast.ImportFrom) for alias in node.names]
        imports = {alias.name for alias in imports_by_path[path]}
        for node in nodes:
            if (binding := _binding(node)) is not None:
                name, value, line = binding
                if (parts := _literal_parts(value)) is not None:
                    definitions[name].append(_LiteralDefinition(path, name, line, parts))
            if (owner := _enum_owner(node)) is not None:
                name, members, line = owner
                owners[members].append((path, name, line))

            if (
                isinstance(node, ast.Tuple)
                and isinstance(parent := parents.get(node), ast.Subscript)
                and parent.slice is node
                and _is_named(parent.value, ("Literal",))
            ):
                continue  # The Literal's own arguments are not a consumer.

            if isinstance(node, (ast.Set, ast.Tuple, ast.List)):
                values = _strings(node.elts)
            elif isinstance(node, ast.Dict):
                values = _strings(node.keys)
            else:
                continue
            if values is not None and len(values) >= 2:
                copies.append((path, _enclosing_symbol(node, parents), node.lineno, values, imports))

    for same_name in definitions.values():
        for definition in same_name:
            members = _literal_members(definition, definitions, imports_by_path)
            if members is not None and len(members) >= 2:
                owners[members].append((definition.path, definition.name, definition.line))

    for path, symbol, line, values, imports in copies:
        for owner_path, owner_name, owner_line in owners[values]:
            if owner_path == path or owner_name in imports:
                yield _Hit(_Key(path, symbol, owner_name), line, owner_path, owner_line)


def _read_baseline(source: str) -> Counter[_Key]:
    keys: Counter[_Key] = Counter()
    for line in source.splitlines():
        if not line or line.startswith("#"):
            continue
        fields = line.split("\t")
        assert len(fields) == 4 and all(field.strip() for field in fields), f"Expected path, symbol, owner and reason: {line!r}"
        path, symbol, owner, _reason = fields
        keys[_Key(path, symbol, owner)] += 1
    return keys


def _assert_matches_baseline(hits: Iterable[_Hit], baseline: Counter[_Key]) -> None:
    by_key: dict[_Key, list[_Hit]] = defaultdict(list)
    for hit in hits:
        by_key[hit.key].append(hit)
    live = Counter({key: len(matches) for key, matches in by_key.items()})
    new, stale = live - baseline, baseline - live
    problems: list[str] = []
    for key, count in sorted(new.items()):
        locations = ", ".join(
            f"line {hit.line} (owner {hit.owner_path}:{hit.owner_line})" for hit in sorted(by_key[key], key=lambda hit: hit.line)
        )
        problems.append(f"New copy ({count} over baseline): {key.label()} [{locations}]")
    for key, count in sorted(stale.items()):
        problems.append(f"Stale baseline ({count} over live): {key.label()}")
    assert not problems, "\n".join(
        [
            "Derive new membership copies with literal_values or pin total mappings with a two-sided test. "
            f"Remove stale rows from {_BASELINE.name}.",
            *problems,
        ]
    )


def test_scoped_literal_copies_match_baseline() -> None:
    _assert_matches_baseline(_scoped_hits(_ROOT, _live_sources(_ROOT)), _read_baseline(_BASELINE.read_text(encoding="utf-8")))


def test_credential_refusal_subjects_cover_every_text_place() -> None:
    tree = ast.parse((_ROOT / "src/elspeth/contracts/credential_material.py").read_text(encoding="utf-8"))
    [owner] = [binding[1] for node in tree.body if (binding := _binding(node)) and binding[0] == "CredentialTextPlace"]
    parts = _literal_parts(owner)
    assert parts is not None
    places = _strings(parts)
    assert places

    [refusal] = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "credential_refusal_copy"]
    [subjects] = [
        node.value
        for node in ast.walk(refusal)
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Name) and node.slice.id == "place"
    ]
    assert isinstance(subjects, ast.Dict)
    assert _strings(subjects.keys) == places
    assert len(subjects.keys) == len(places)


def _parsed(path: str, source: str) -> ParsedPythonFile:
    return ParsedPythonFile(_ROOT / path, source, ast.parse(source, filename=path))


def test_local_evidence_domain_copy_is_found() -> None:
    path = f"{_SCOPES[0]}/diagnostic_evidence.py"
    source = """\
type DiagnosticEvidenceDomain = Literal["tool-failure", "provider-failure"]
def identity(domain):
    return domain in {"tool-failure", "provider-failure"}
"""
    assert [hit.key for hit in _scoped_hits(_ROOT, [_parsed(path, source)])] == [_Key(path, "identity", "DiagnosticEvidenceDomain")]


def test_composed_literal_copy_is_found() -> None:
    path = f"{_SCOPES[0]}/advisor_audit.py"
    source = """\
AdvisorOrdinaryFlagReason = Literal["flagged_final_pass", "flagged_no_repair"]
AdvisorTerminalBlockReason = Literal[AdvisorOrdinaryFlagReason, "publication_withheld"]
_COPY = {"flagged_final_pass", "flagged_no_repair", "publication_withheld"}
_PART_COPY = {"flagged_final_pass", "flagged_no_repair"}
"""
    assert [hit.key for hit in _scoped_hits(_ROOT, [_parsed(path, source)])] == [
        _Key(path, "_COPY", "AdvisorTerminalBlockReason"),
        _Key(path, "_PART_COPY", "AdvisorOrdinaryFlagReason"),
    ]


def test_composed_literal_follows_uniquely_defined_imported_part() -> None:
    part = _parsed(f"{_SCOPES[2]}/part.py", 'type Part = Literal[PartBase, "two"]\nPartBase = Literal["one"]\n')
    path = f"{_SCOPES[0]}/example.py"
    source = """\
from elspeth.contracts.part import Part

Composed = Literal[Literal[Part, "three"], Single]
Single = Literal["four"]
_COPY = {"one", "two", "three", "four"}
_PART_COPY = {"one", "two"}
inline: Literal["one", "two", "three", "four"]
"""
    assert [hit.key for hit in _scoped_hits(_ROOT, [_parsed(path, source), part])] == [
        _Key(path, "_COPY", "Composed"),
        _Key(path, "_PART_COPY", "Part"),
    ]


def test_composed_literal_prefers_local_definition() -> None:
    part = _parsed(f"{_SCOPES[2]}/part.py", 'Part = Literal["other"]\n')
    path = f"{_SCOPES[0]}/example.py"
    source = """\
from elspeth.contracts.part import Part

Part = Literal["local"]
Composed = Literal[Part, "extra"]
_COPY = {"local", "extra"}
_OTHER = {"other", "extra"}
"""
    assert [hit.key for hit in _scoped_hits(_ROOT, [_parsed(path, source), part])] == [_Key(path, "_COPY", "Composed")]


@pytest.mark.parametrize(
    ("preamble", "member"),
    [
        ("", "Unknown"),
        ("", "Unimported"),
        ("from elspeth.contracts.part import Part\n", "Part"),
        ("A = Literal[B]\nB = Literal[A]\n", "A"),
        ("", "1"),
    ],
    ids=["unknown", "not-imported", "ambiguous-import", "cycle", "non-string"],
)
def test_invalid_composed_literal_does_not_become_partial_owner(preamble: str, member: str) -> None:
    path = f"{_SCOPES[0]}/example.py"
    source = f"""\
{preamble}Composed = Literal[{member}, "one", "two"]
_PARTIAL = {{"one", "two"}}
_FIRST = {{"one", "two", "first"}}
_SECOND = {{"one", "two", "second"}}
_UNIMPORTED = {{"one", "two", "other"}}
"""
    first = _parsed(f"{_SCOPES[2]}/part.py", 'Part = Literal["first"]\nUnimported = Literal["other"]\n')
    second = _parsed(f"{_SCOPES[2]}/duplicate.py", 'Part = Literal["second"]\n')
    assert list(_scoped_hits(_ROOT, [_parsed(path, source), first, second])) == []


def test_reasoning_effort_does_not_pair_with_unrelated_severity() -> None:
    reasoning = f"{_SCOPES[0]}/reasoning.py"
    severity = _parsed(f"{_SCOPES[0]}/state.py", 'Severity = Literal["high", "medium", "low"]\n')
    source = 'ReasoningEffort = Literal["low", "medium", "high"]\n_EFFORT_VALUES = ("low", "medium", "high")\n'
    assert [hit.key for hit in _scoped_hits(_ROOT, [_parsed(reasoning, source), severity])] == [
        _Key(reasoning, "_EFFORT_VALUES", "ReasoningEffort")
    ]
    # Hold the spellings fixed and add only the by-name import. This proves
    # that the negative depends on scope, not on failing to see the owner.
    imported = _parsed(reasoning, f"from elspeth.web.composer.state import Severity\n{source}")
    assert {hit.key.owner for hit in _scoped_hits(_ROOT, [imported, severity])} == {"ReasoningEffort", "Severity"}


def test_join_requires_an_exact_vocabulary_of_at_least_two_strings() -> None:
    path = f"{_SCOPES[2]}/example.py"
    source = """\
class Format(StrEnum):
    JSON = "json"
    XML = "xml"
    CSV = "csv"

class Mixed(Enum):
    ON = "on"
    OFF = "off"
    OTHER = 1

Single = Literal["only"]
MODES = {"json": load_json, "xml": load_xml, "csv": load_csv}
SUBSET = {"json", "xml"}
EXTRA = ["json", "xml", "csv", "other"]
MIXED = {"on", "off"}
SINGLE = ("only", "only")
"""
    assert [hit.key for hit in _scoped_hits(_ROOT, [_parsed(path, source)])] == [_Key(path, "MODES", "Format")]
