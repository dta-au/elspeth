"""Topology oracle for the composer battery (spec §2, Decision 9).

Both a ``set_pipeline`` args dict and a ``CompositionState.to_dict()`` are
projected into the same ``Topology``: typed nodes plus edges derived from
connection NAMES (``source.on_success`` → ``node.input``; ``routes`` /
``fork_to`` / ``on_success`` → the node whose ``input`` matches, or the
output whose name matches). Node ids and fork labels are author-chosen
strings and are ignored; plugin, node type, edge type, coalesce ``policy``
and ``merge``, and node cardinality are exact. Option values are ignored
unless an ``option_assertion`` names them.

A gate's ``on_error`` may discard rows or send them to any error-only output,
and outputs used solely by gate errors do not count as nodes. If any success
path names the output, the gate's error edge must match the expected pipeline.

**The ``condition_literal`` pseudo-option.** A gate's stratum-defining value
(``row['amount'] > 1000``) lives in the node's ``condition`` string, not in its
``options`` — a committed gate node carries ``options: {}`` — so a plain option
assertion cannot tell a correct threshold from a wrong one. To close that hole
:func:`observed_option_values` synthesises ``"condition_literals"``: the sorted
numeric literals appearing in every ``condition`` under that kind/plugin key,
UNIONed across nodes. An assertion whose key is the singular
``"condition_literal"`` is then a MEMBERSHIP test against that list
(``["gate", "condition_literal", 1000]`` holds for ``row['amount'] > 1000`` and
for ``> 1000.0``, and fails for ``> 10``). Every other key keeps exact equality.
Membership rather than equality is deliberate: a condition may legitimately
carry more than one literal, and the assertion pins the one the operator asked
for without over-fitting the rest of the expression.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

OptionAssertion = tuple[str, str, Any]

_EXTRA_KEYS: tuple[str, ...] = ("policy", "merge")

CONDITION_LITERALS_KEY: str = "condition_literals"
CONDITION_LITERAL_ASSERTION_KEY: str = "condition_literal"
# Numeric literals only: the lookarounds keep `field2`, `row.x2` and `v1.5` out of the list.
_NUMERIC_LITERAL = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?![\w.])")


@dataclass(frozen=True)
class TNode:
    kind: str
    plugin: str | None
    extras: tuple[tuple[str, str], ...]

    def signature(self) -> tuple[str, str | None, tuple[tuple[str, str], ...]]:
        return (self.kind, self.plugin, self.extras)


@dataclass(frozen=True)
class Topology:
    nodes: tuple[TNode, ...]
    edges: tuple[tuple[int, int, str], ...]


@dataclass(frozen=True)
class MatchResult:
    ok: bool
    reason: str | None = None


def _node_extras(node: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    extras: list[tuple[str, str]] = []
    for key in _EXTRA_KEYS:
        if node.get(key) is not None:
            extras.append((key, str(node[key])))
    if node.get("fork_to"):
        extras.append(("fork_count", str(len(node["fork_to"]))))
    if isinstance(node.get("routes"), Mapping):
        extras.append(("route_count", str(len(node["routes"]))))
    branches = node.get("branches")
    if isinstance(branches, (Mapping, list, tuple)) and branches:
        extras.append(("branch_count", str(len(branches))))
    return tuple(sorted(extras))


def _gate_error_outputs(
    sources: Sequence[Mapping[str, Any]], nodes: Sequence[Mapping[str, Any]], outputs: Sequence[Mapping[str, Any]]
) -> tuple[set[str], set[str]]:
    """Return the output names used only by gate errors and those shared with success paths.

    Omit the first set of outputs and keep gate error edges only for the second set.
    """
    gate_errors = {str(n["on_error"]) for n in nodes if n.get("node_type") == "gate" and n.get("on_error") not in (None, "discard")}
    success = {str(s["on_success"]) for s in sources if s.get("on_success") is not None}
    other_errors = {str(s["on_validation_failure"]) for s in sources if s.get("on_validation_failure") is not None}
    other_errors.update(str(o["on_write_failure"]) for o in outputs if o.get("on_write_failure") is not None)
    for n in nodes:
        if n.get("on_success") is not None:
            success.add(str(n["on_success"]))
        if n.get("node_type") != "gate" and n.get("on_error") is not None:
            other_errors.add(str(n["on_error"]))
        if isinstance(n.get("routes"), Mapping):
            success.update(str(conn) for conn in n["routes"].values())
        success.update(str(conn) for conn in n.get("fork_to") or [])
    return gate_errors - success - other_errors, gate_errors & success


def topology_from_pipeline(doc: Mapping[str, Any]) -> Topology:
    """Project args (``source``/``sink_name``) or state (``sources``/``name``) into a Topology."""
    if "sources" in doc and isinstance(doc["sources"], Mapping) and doc["sources"]:
        sources = list(doc["sources"].values())
    else:
        sources = [doc.get("source") or {}]
    # The first source represents the graph's source node, but every source can name an output.
    source_spec = sources[0]
    nodes_in = list(doc.get("nodes") or [])
    outputs_in = list(doc.get("outputs") or [])

    tnodes: list[TNode] = [TNode("source", source_spec.get("plugin"), ())]
    for n in nodes_in:
        tnodes.append(TNode(str(n.get("node_type")), n.get("plugin"), _node_extras(n)))
    output_index_by_name: dict[str, int] = {}
    gate_only, mixed = _gate_error_outputs(sources, nodes_in, outputs_in)
    for o in outputs_in:
        name = o.get("sink_name") if "sink_name" in o else o.get("name")
        if str(name) in gate_only:
            continue
        output_index_by_name[str(name)] = len(tnodes)
        tnodes.append(TNode("output", o.get("plugin"), ()))

    # connection name → consuming node index (a node's ``input``); coalesce
    # branches are also consumers of the branch connection names. A node ID is
    # ALSO a producer name: nodes without an on_success (coalesce, aggregation
    # in some shapes) are consumed by ``input: <that node's id>``.
    producer_of: dict[str, int] = {str(n["id"]): i for i, n in enumerate(nodes_in, start=1) if n.get("id") is not None}
    consumers: dict[str, list[int]] = {}
    for i, n in enumerate(nodes_in, start=1):
        if n.get("input") is not None:
            consumers.setdefault(str(n["input"]), []).append(i)
        branches = n.get("branches")
        if isinstance(branches, Mapping):
            for conn in branches.values():
                consumers.setdefault(str(conn), []).append(i)
        elif isinstance(branches, (list, tuple)):
            for conn in branches:
                consumers.setdefault(str(conn), []).append(i)

    def targets(conn: Any) -> list[int]:
        if conn is None or conn == "discard":
            return []
        c = str(conn)
        found = list(dict.fromkeys(consumers.get(c, [])))
        if c in output_index_by_name:
            found.append(output_index_by_name[c])
        return found

    edges: list[tuple[int, int, str]] = []
    for t in targets(source_spec.get("on_success")):
        edges.append((0, t, "on_success"))
    for i, n in enumerate(nodes_in, start=1):
        if n.get("input") is not None and str(n["input"]) in producer_of:
            edges.append((producer_of[str(n["input"])], i, "on_success"))  # id-addressed producer (coalesce → consumer)
        for t in targets(n.get("on_success")):
            edges.append((i, t, "on_success"))
        if n.get("node_type") != "gate":
            for t in targets(n.get("on_error")):
                edges.append((i, t, "on_error"))
        elif (error_output := str(n.get("on_error"))) in mixed and error_output in output_index_by_name:
            edges.append((i, output_index_by_name[error_output], "on_error"))
        routes = n.get("routes")
        if isinstance(routes, Mapping):
            for conn in routes.values():
                if conn == "fork":
                    continue
                for t in targets(conn):
                    edges.append((i, t, "route"))
        for conn in n.get("fork_to") or []:
            for t in targets(conn):
                edges.append((i, t, "fork"))
    return Topology(tuple(tnodes), tuple(sorted(edges)))  # MULTISET: two parallel fork edges are two edges


def _edge_multiset(t: Topology, mapping: Sequence[int]) -> tuple[tuple[int, int, str], ...]:
    return tuple(sorted((mapping[a], mapping[b], k) for a, b, k in t.edges))


def topologies_match(
    expected: Topology,
    observed: Topology,
    *,
    option_values: Mapping[str, Mapping[str, Any]] | None = None,
    option_assertions: Sequence[OptionAssertion] = (),
) -> MatchResult:
    """Exact isomorphism on typed nodes + typed edges; option assertions checked afterwards."""
    if len(expected.nodes) != len(observed.nodes):
        return MatchResult(False, f"node count {len(observed.nodes)} != expected {len(expected.nodes)}")
    exp_sigs = sorted((n.signature() for n in expected.nodes), key=_sig_key)
    obs_sigs = sorted((n.signature() for n in observed.nodes), key=_sig_key)
    if exp_sigs != obs_sigs:
        for e, o in zip(exp_sigs, obs_sigs, strict=True):
            if e != o:
                return MatchResult(False, f"node signature mismatch: expected {e}, observed {o}")
    # candidate correspondences: observed index j may play expected index i iff signatures equal
    n = len(expected.nodes)
    candidates = [[j for j in range(n) if observed.nodes[j].signature() == expected.nodes[i].signature()] for i in range(n)]
    exp_edges = tuple(sorted(expected.edges))

    def search(i: int, used: set[int], mapping: list[int]) -> bool:
        if i == n:
            return _edge_multiset(observed, _invert(mapping)) == exp_edges
        for j in candidates[i]:
            if j in used:
                continue
            mapping.append(j)
            used.add(j)
            if search(i + 1, used, mapping):
                return True
            used.discard(j)
            mapping.pop()
        return False

    def _invert(mapping: Sequence[int]) -> list[int]:
        inv = [0] * n
        for i, j in enumerate(mapping):
            inv[j] = i
        return inv

    if not search(0, set(), []):
        return MatchResult(False, "edge structure differs (no node correspondence reproduces the expected edges)")
    for kind_or_plugin, key, expected_value in option_assertions:
        observed_for = (option_values or {}).get(kind_or_plugin, {})
        if key == CONDITION_LITERAL_ASSERTION_KEY:
            literals = observed_for.get(CONDITION_LITERALS_KEY)
            if not isinstance(literals, (list, tuple)) or not any(_same_number(x, expected_value) for x in literals):
                observed_repr = list(literals) if isinstance(literals, (list, tuple)) else None
                return MatchResult(
                    False,
                    f"option assertion failed: {kind_or_plugin}.{CONDITION_LITERAL_ASSERTION_KEY} "
                    f"{expected_value!r} not among observed condition literals {observed_repr!r}",
                )
            continue
        actual = observed_for.get(key, _MISSING)
        if actual is _MISSING or actual != expected_value:
            return MatchResult(False, f"option assertion failed: {kind_or_plugin}.{key} expected {expected_value!r}, observed {actual!r}")
    return MatchResult(True, None)


def _same_number(observed: Any, expected: Any) -> bool:
    """Numeric equality across int/float/str spellings; anything non-numeric is a non-match, never a crash."""
    try:
        return float(observed) == float(expected)
    except (TypeError, ValueError):
        return False


def _condition_literals(condition: Any) -> list[float | int]:
    """The numeric literals in one ``condition`` string, in source order (ints stay ints)."""
    if not isinstance(condition, str):
        return []
    out: list[float | int] = []
    for match in _NUMERIC_LITERAL.finditer(condition):
        text = match.group(0)
        out.append(float(text) if "." in text else int(text))
    return out


_MISSING = object()


def _sig_key(sig: tuple[str, str | None, tuple[tuple[str, str], ...]]) -> tuple[str, str, tuple[tuple[str, str], ...]]:
    return (sig[0], sig[1] or "", sig[2])  # None plugins sort; never a TypeError on mixed kinds


def observed_option_values(doc: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Collect ``options`` per node kind and per plugin name, plus the ``condition_literals`` pseudo-option.

    ``condition_literals`` is UNIONed across every node sharing a key (two gates under ``"gate"``
    contribute both thresholds) rather than overwritten, so a ``condition_literal`` membership
    assertion sees the whole pipeline's literals. Plain options keep last-node-wins semantics.
    """
    out: dict[str, dict[str, Any]] = {}
    for n in doc.get("nodes") or []:
        opts = dict(n.get("options") or {})
        literals = _condition_literals(n.get("condition"))
        for key in (n.get("node_type"), n.get("plugin")):
            if not key:
                continue
            bucket = out.setdefault(str(key), {})
            bucket.update(opts)
            if literals:
                merged = set(bucket.get(CONDITION_LITERALS_KEY, ())) | set(literals)
                bucket[CONDITION_LITERALS_KEY] = sorted(merged)
    return out


__all__ = [
    "CONDITION_LITERALS_KEY",
    "CONDITION_LITERAL_ASSERTION_KEY",
    "MatchResult",
    "OptionAssertion",
    "TNode",
    "Topology",
    "observed_option_values",
    "topologies_match",
    "topology_from_pipeline",
]
