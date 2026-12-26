"""When two drafts differ, for every report of changes.

The order of the sources and of the branches of a merge is part of a pipeline,
and ``1`` is not ``true``. Python's ``==`` sees neither.
"""

from __future__ import annotations

from collections.abc import Iterable
from types import MappingProxyType

from elspeth.web.composer.state import CompositionState


def same_value(old: object, new: object) -> bool:
    """Equality of two JSON values in which a boolean equals only a boolean, at every depth."""
    if type(old) is dict and type(new) is dict:
        return old.keys() == new.keys() and all(same_value(value, new[key]) for key, value in old.items())
    if type(old) is list and type(new) is list:
        return len(old) == len(new) and all(map(same_value, old, new))
    return (type(old) is bool) == (type(new) is bool) and old == new


def is_reordered(old: Iterable[str], new: Iterable[str]) -> bool:
    """Whether ``new`` is more than ``old`` without the removed names and with the added ones at its end."""
    before, after = dict.fromkeys(old), dict.fromkeys(new)
    kept = [name for name in before if name in after]
    return list(after) != kept + [name for name in after if name not in before]


def reordered_branches(old: CompositionState, new: CompositionState) -> dict[str, tuple[str, ...]]:
    """The branches in their declared order, by node, where that order changed."""
    before = {node.id: node.branches for node in old.nodes}
    return {
        node.id: tuple(node.branches)
        for node in new.nodes
        if node.id in before
        and type(node.branches) is MappingProxyType
        and type(branches := before[node.id]) is MappingProxyType
        and is_reordered(branches, node.branches)
    }
