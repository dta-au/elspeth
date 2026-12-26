"""A pipeline whose every ordered mapping is declared in reverse alphabetical order, and a reader for lost orders.

A writer that sorts mapping keys changes this pipeline in three visible ways:
the value a union merge keeps, the source that is read first, and the branch
order that the audit database records for a row union. The rows of a row union
do not show it: their order follows the list ``fork_to``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec

PLUGINS = ("transform:value_transform",)
_OBSERVED = {"mode": "observed"}
#: Text outside ASCII, for the bytes and the digest of a stored document.
OTHER_SCRIPTS = "né 日本 😀"


def _node(node_id: str, node_type: Any, **fields: Any) -> NodeSpec:
    absent = dict.fromkeys(
        ("plugin", "on_success", "on_error", "condition", "routes", "fork_to", "branches", "policy", "merge"),
    )
    return NodeSpec(id=node_id, node_type=node_type, **{**absent, "options": {}, **fields})


def _step(node_id: str, takes: str, gives: str, target: str = "v", value: str | None = None) -> NodeSpec:
    options = {"schema": _OBSERVED, "operations": [{"target": target, "expression": f"'{value or node_id}'"}]}
    return _node(node_id, "transform", plugin="value_transform", input=takes, on_success=gives, on_error="discard", options=options)


def reversed_names(inputs: Path, outputs: Path, *, sources: tuple[str, ...] = ("zeta", "alpha")) -> CompositionState:
    """Sources zeta, alpha; routes z, a; union merge of branches b, a; row union of branches d, c.

    A run with one source keeps its rows for a resume; the engine offers that for one source only.
    """
    (inputs / "zeta.csv").write_text("id,kind\nz1,z\nz2,a\nz3,z\n")
    (inputs / "alpha.csv").write_text("id,kind\na1,z\na2,a\n")

    def source(name: str) -> SourceSpec:
        options = {"path": str(inputs / f"{name}.csv"), "schema": _OBSERVED, "snapshot_for_resume": len(sources) == 1}
        return SourceSpec(plugin="csv", on_success="inbound", options=options, on_validation_failure="discard")

    def fork(node_id: str, takes: str, branches: tuple[str, ...]) -> NodeSpec:
        return _node(
            node_id, "gate", on_error="discard", input=takes, condition="True", routes={"true": "fork", "false": "main"}, fork_to=branches
        )

    return CompositionState(
        sources={name: source(name) for name in sources},
        nodes=(
            _node("inbound", "queue", input="inbound"),
            _node("pick", "gate", on_error="discard", input="inbound", condition="row['kind']", routes={"z": "to_merge", "a": "to_union"}),
            fork("fork_merge", "to_merge", ("b", "a")),
            _step("from_b", "b", "b2"),
            _step("from_a", "a", "a2"),
            _node("merge", "coalesce", input="b2", on_success="main", branches={"b": "b2", "a": "a2"}, policy="require_all", merge="union"),
            fork("fork_union", "to_union", ("d", "c")),
            _step("from_d", "d", "d2"),
            _step("from_c", "c", "c2"),
            _node("union", "row_union", input="d2", on_success="released", branches={"d": "d2", "c": "c2"}),
            _step("after_union", "released", "main", "last_step", OTHER_SCRIPTS),
        ),
        edges=(),
        outputs=(
            OutputSpec(
                name="main",
                plugin="json",
                options={"path": str(outputs / "main.jsonl"), "format": "jsonl", "schema": _OBSERVED, "collision_policy": "auto_increment"},
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(name="Reversed names", description=f"Every mapping in reverse alphabetical order, {OTHER_SCRIPTS}"),
        version=1,
    )


#: What the pipeline as declared writes: the last branch ``a`` wins, ``d`` comes before ``c``, zeta is read first.
#: The sink receives the merged rows before the rows of the union.
ZETA_AS_DECLARED = [("z1", "from_a"), ("z3", "from_a"), ("z2", "from_d"), ("z2", "from_c")]
AS_DECLARED = [
    ("z1", "from_a"),
    ("z3", "from_a"),
    ("a1", "from_a"),
    ("z2", "from_d"),
    ("z2", "from_c"),
    ("a2", "from_d"),
    ("a2", "from_c"),
]


def written_rows(path: Path) -> list[tuple[str, str]]:
    return [(row["id"], row["v"]) for row in map(json.loads, path.read_text().splitlines())]


def lost_orders(declared: Any, received: Any, path: str = "") -> list[str]:
    """Every mapping of ``received`` whose shared keys stand in another order than in ``declared``."""
    if isinstance(declared, Mapping) and isinstance(received, Mapping):
        ours = [key for key in declared if key in received]
        theirs = [key for key in received if key in declared]
        found = [f"{path or '.'}: {ours} became {theirs}"] if ours != theirs else []
        for key in ours:
            found += lost_orders(declared[key], received[key], f"{path}.{key}" if path else str(key))
        return found
    if isinstance(declared, (list, tuple)) and isinstance(received, (list, tuple)):
        return [
            entry
            for index, (one, other) in enumerate(zip(declared, received, strict=False))
            for entry in lost_orders(one, other, f"{path}[{index}]")
        ]
    return []
