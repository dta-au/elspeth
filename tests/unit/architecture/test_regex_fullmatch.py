"""Check literal re.match/search and singly assigned module re.compile names, including direct imports.
No local scope analysis, dynamic patterns, indirect flags, aliases of re, re-exports or attribute chains.
"""

import ast
import re
from collections import defaultdict
from collections.abc import Iterable
from importlib.util import resolve_name
from pathlib import Path
from re import _parser

from tests.helpers.tree_gate import iter_gate_sources


def _ends(tokens: _parser.SubPattern) -> bool:
    if not tokens or tokens.state.flags & re.M:
        return False
    op, arg = tokens[-1]
    if op is _parser.BRANCH:
        return all(_ends(branch) for branch in arg[1])
    if op is _parser.SUBPATTERN:
        return not arg[1] & re.M and _ends(arg[-1])
    return (op, arg) == (_parser.AT, _parser.AT_END)


def _whole(call: ast.Call, flag_index: int) -> bool:
    keywords = {k.arg: k.value for k in call.keywords}
    pattern = call.args[0] if call.args else keywords.get("pattern")
    if not isinstance(pattern, ast.Constant) or not isinstance(pattern.value, str | bytes):
        return False
    flags = call.args[flag_index] if len(call.args) > flag_index else keywords.get("flags")
    if flags and any(isinstance(n, ast.Attribute) and ast.unparse(n) in {"re.M", "re.MULTILINE"} for n in ast.walk(flags)):
        return False
    return _ends(_parser.parse(pattern.value, flags.value if isinstance(flags, ast.Constant) else 0))


def _hits(sources: Iterable[tuple[str, ast.Module]]) -> list[str]:
    bindings: dict[str, list[bool | str]] = defaultdict(list)
    calls = []
    for module, tree in sources:
        for stmt in tree.body:
            match stmt:
                case ast.Assign([ast.Name(name)], value) | ast.AnnAssign(ast.Name(name), _, value):
                    compiled = isinstance(value, ast.Call) and ast.unparse(value.func) == "re.compile"
                    bindings[f"{module}.{name}"].append(compiled and _whole(value, 1))
                case ast.ImportFrom(origin, names, level) if origin:
                    source = resolve_name("." * level + origin, module.rpartition(".")[0])
                    for item in names:
                        bindings[f"{module}.{item.asname or item.name}"].append(f"{source}.{item.name}")
        for call in ast.walk(tree):
            match call:
                case ast.Call(ast.Attribute(ast.Name(owner), "match" | "search")):
                    calls.append((f"{module}:{call.lineno}", _whole(call, 2) if owner == "re" else f"{module}.{owner}"))
    assert bindings, "No module bindings scanned"
    anchored = {name for name, values in bindings.items() if values == [True]}
    imported = {name for name, values in bindings.items() if len(values) == 1 and values[0] in anchored}
    return [site for site, target in calls if target is True or target in anchored or target in imported]


def test_controls() -> None:
    patterns = ast.parse("P = re.compile('^x$')\nP.match(x)\nQ = re.compile('x$')\nQ = other\nQ.match(x)\nre.match(r'x\\$', x)")
    uses = ast.parse("from a import P\nP.search(x)\nre.match('^(?:a$|b$)', x)\nre.search('^x$', x, re.M)\nre.fullmatch('x$', x)")
    flags = ast.parse("L = re.compile('^x$', flags=re.I | re.MULTILINE)\nL.match(x)\nre.search('(?m)^x$', x)\nre.search('^y$', x)")
    assert _hits([("b", uses), ("a", patterns), ("c", flags)]) == ["b:2", "b:3", "a:2", "c:4"]


def test_whole_value_regexes_use_fullmatch() -> None:
    root = Path(__file__).resolve().parents[3] / "src"
    assert not _hits((".".join(p.path.relative_to(root).with_suffix("").parts), p.tree) for p in iter_gate_sources(root / "elspeth"))
