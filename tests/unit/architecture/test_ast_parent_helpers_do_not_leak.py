"""The architecture scans must leave CPython's shared AST contexts and operators untouched.

``ast.parse`` reuses one instance of each such kind across trees. A parent link on
one of them can send ``copy.deepcopy`` into unrelated trees and exhaust the recursion limit.
"""

from __future__ import annotations

import ast
from collections.abc import Callable

import pytest

from tests.unit.architecture.test_session_db_mutation_authority import _attach_parents as attach_inventory_parents
from tests.unit.architecture.test_web_landscape_mutation_fencing import _attach_parents as attach_landscape_parents

_HELPERS: dict[str, tuple[Callable[[ast.AST], None], str]] = {
    "landscape": (attach_landscape_parents, "_landscape_parent"),
    "inventory": (attach_inventory_parents, "_inventory_parent"),
}

_SHARED_BASES = (ast.expr_context, ast.boolop, ast.operator, ast.unaryop, ast.cmpop)
_SOURCE = """\
value = source.field
del value
a and b or not c
+a - -b + ~c
a * b @ c / d // e % f ** g
a << b >> c & d ^ e | f
a == b != c < d <= e > f >= g is h is not i in j not in k
for item in items:
    pass
    break
    continue
"""


def _shared_nodes(tree: ast.Module) -> dict[type[ast.AST], ast.AST]:
    return {type(node): node for node in ast.walk(tree) if isinstance(node, _SHARED_BASES)}


@pytest.mark.parametrize("helper", sorted(_HELPERS))
def test_parent_links_stay_inside_the_scanned_tree(helper: str) -> None:
    attach, attribute = _HELPERS[helper]
    expected = {
        cls
        for cls in vars(ast).values()
        if isinstance(cls, type)
        and issubclass(cls, _SHARED_BASES)
        and cls not in _SHARED_BASES
        # These legacy context classes are unused by the Python 3 grammar.
        and cls.__name__ not in {"AugLoad", "AugStore", "Param"}
    }
    scanned = ast.parse(_SOURCE)
    shared = _shared_nodes(scanned)
    fresh = _shared_nodes(ast.parse(_SOURCE))
    assert shared.keys() == expected
    for cls, node in shared.items():
        assert node is fresh[cls], cls.__name__

    before = {node: vars(node).copy() for node in shared.values()}
    try:
        attach(scanned)
        for node, state in before.items():
            assert vars(node) == state, f"{helper} changed shared ast.{type(node).__name__}"
            assert vars(node).keys() <= set(node._fields + node._attributes), type(node).__name__
        # Control: the helper still links the scanned tree's own nodes.
        field = next(node for node in ast.walk(scanned) if isinstance(node, ast.Attribute))
        assert vars(field)[attribute] is scanned.body[0]
        # Control: field-less statements are not shared, so they keep their links.
        loop = scanned.body[-1]
        assert isinstance(loop, ast.For)
        for statement in loop.body:
            assert not statement._fields
            assert vars(statement).get(attribute) is loop, type(statement).__name__
    finally:
        # Keep a failing run from contaminating the rest of the worker.
        for node, state in before.items():
            vars(node).clear()
            vars(node).update(state)
