"""Keep outbound client construction in the guarded factory module."""

import ast
from pathlib import Path

import pytest

from tests.helpers.tree_gate import iter_gate_files

_ROOT = Path(__file__).resolve().parents[3] / "src" / "elspeth"
_FACTORY = Path("plugins/infrastructure/clients/deadline.py")
_MODULES = {"httpx", "httpx._client"}
_CLIENTS = {f"{module}.{client}" for module in _MODULES for client in ("Client", "AsyncClient", "BaseClient")}
_GUARDED = {"GuardedClient", "GuardedAsyncClient"}


def _constructors(source: str) -> list[tuple[int, str]]:
    tree = ast.parse(source)
    aliases: dict[str, str] = {}
    nodes = list(ast.walk(tree))
    found: list[tuple[int, str]] = []
    for node in nodes:
        if isinstance(node, ast.Import):
            for item in node.names:
                if item.name in _MODULES:
                    aliases[item.asname or "httpx"] = item.name if item.asname else "httpx"
        elif isinstance(node, ast.ImportFrom):
            for item in node.names:
                if node.module in _MODULES:
                    if item.name == "*":
                        found.append((node.lineno, f"{node.module}.*"))
                    aliases[item.asname or item.name] = f"{node.module}.{item.name}"
                elif item.name in _GUARDED:
                    aliases[item.asname or item.name] = item.name

    def resolve(expr: ast.expr) -> str:
        if isinstance(expr, ast.Name):
            return aliases.get(expr.id, expr.id)
        if isinstance(expr, ast.Attribute):
            if expr.attr in _GUARDED:
                return expr.attr
            return resolve(expr.value) + "." + expr.attr
        return ""

    changed = True
    while changed:
        changed = False
        for node in nodes:
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets = [node.target]
            else:
                continue
            name = resolve(node.value)
            if name in _CLIENTS | _GUARDED | _MODULES:
                for target in targets:
                    if isinstance(target, ast.Name) and target.id not in aliases:
                        aliases[target.id] = name
                        changed = True
    for node in nodes:
        if isinstance(node, ast.ClassDef):
            found.extend((node.lineno, f"base:{name}") for base in node.bases if (name := resolve(base)) in _CLIENTS | _GUARDED)
        elif isinstance(node, ast.Call):
            for expr in (node.func, *node.args, *(kw.value for kw in node.keywords)):
                if (name := resolve(expr)) in _CLIENTS | _GUARDED:
                    found.append((node.lineno, name))
    return found


@pytest.mark.parametrize(
    "source",
    [
        "import httpx as h\nh.Client()",
        "from httpx import AsyncClient as C\nC()",
        "from httpx import Client\nClient()",
        "import httpx\nmake = httpx.AsyncClient\nmake()",
        "import httpx\nmake: type = httpx.Client\nmake()",
        "from .deadline import GuardedClient as C\nC()",
        "import httpx\nclass C(httpx.Client): pass\nC()",
        "from httpx._client import BaseClient as B\nclass C(B): pass",
        "import functools, httpx\nfunctools.partial(httpx.AsyncClient, timeout=2)",
        "from httpx._client import Client\nClient()",
        "import httpx._client as m\nm.Client()",
        "from httpx import *",
        "from httpx._client import *",
    ],
)
def test_detects_construction_outside_factory(source: str) -> None:
    assert len(_constructors(source)) == 1
    assert not _constructors("import httpx as h\nh.Request('GET', '/')")


def test_only_factory_constructs_http_clients() -> None:
    found = {
        path.relative_to(_ROOT): calls for path in iter_gate_files(_ROOT) if (calls := _constructors(path.read_text(encoding="utf-8")))
    }
    factory = found.pop(_FACTORY)
    assert sorted(name for _, name in factory) == sorted(
        _GUARDED | {"base:httpx.Client", "base:httpx.AsyncClient", "base:httpx._client.BaseClient"}
    )
    assert not found
