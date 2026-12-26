"""When two drafts differ, for every report of changes.

The order of the sources and of the branches of a merge is part of a pipeline,
and ``1`` is not ``true``. Python's ``==`` sees neither.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from types import MappingProxyType

from elspeth.web.composer.authority_hashing import ORDERED_BRANCH_NODE_TYPES
from elspeth.web.composer.state import CompositionState, NodeSpec


def same_value(old: object, new: object) -> bool:
    """Equality of two JSON values in which a boolean equals only a boolean, at every depth."""
    if type(old) is dict and type(new) is dict:
        return old.keys() == new.keys() and all(same_value(value, new[key]) for key, value in old.items())
    if type(old) is list and type(new) is list:
        return len(old) == len(new) and all(map(same_value, old, new))
    return (type(old) is bool) == (type(new) is bool) and old == new


def is_reordered(old: Iterable[str], new: Iterable[str]) -> bool:
    """Whether the order of ``new`` cannot be told from its added and removed names.

    Every report lists added names sorted. Added to the end of the kept ones in
    that order, they give ``new``, or the report has to name the order.
    """
    before, after = dict.fromkeys(old), dict.fromkeys(new)
    kept = [name for name in before if name in after]
    return list(after) != kept + sorted(after.keys() - before.keys())


def nodes_by_id(state: CompositionState) -> dict[str, list[NodeSpec]]:
    """The nodes of each id in their sequence; only an invalid draft has two nodes with one id."""
    nodes: defaultdict[str, list[NodeSpec]] = defaultdict(list)
    for node in state.nodes:
        nodes[node.id].append(node)
    return dict(nodes)


def reordered_branches(old: CompositionState, new: CompositionState) -> dict[str, tuple[str, ...]]:
    """The branches in their declared order, by merge, where that order changed."""
    before = nodes_by_id(old)
    return {
        node_id: tuple(node.branches)
        for node_id, nodes in nodes_by_id(new).items()
        if node_id in before
        for earlier, node in zip(before[node_id], nodes, strict=False)
        if node.node_type in ORDERED_BRANCH_NODE_TYPES
        and type(node.branches) is MappingProxyType
        and type(earlier.branches) is MappingProxyType
        and earlier.branches  # an empty map is replaced as a whole
        and is_reordered(earlier.branches, node.branches)
    }
