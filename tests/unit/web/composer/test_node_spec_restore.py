"""Characterize lookup order and normalization of historical NodeSpec inputs."""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import Iterator, Mapping
from types import MappingProxyType
from typing import Any

import pytest

from elspeth.web.composer import state as composer_state
from elspeth.web.composer.state import CompositionState, NodeSpec

_REQUIRED = ("id", "node_type", "plugin", "input", "on_success", "on_error", "options")
_BEFORE_FORK = ("condition", "routes")
_AFTER_FORK = (
    "policy",
    "merge",
    "trigger",
    "output_mode",
    "expected_output_count",
    "timeout_seconds",
    "description",
    "scope_name",
    "scope_opener",
    "scope_policy",
)


def _node(**overrides: object) -> dict[str, object]:
    return {
        "id": "union",
        "node_type": "coalesce",
        "plugin": None,
        "input": "rows",
        "on_success": "out",
        "on_error": None,
        "options": {},
        **overrides,
    }


def _direct_node(**overrides: object) -> dict[str, object]:
    return {**_node(), **dict.fromkeys((*_BEFORE_FORK, "fork_to", "policy", "merge")), **overrides}


def _state(node: dict[str, object]) -> CompositionState:
    return CompositionState.from_dict(
        {"version": 1, "sources": {}, "nodes": [node], "edges": [], "outputs": [], "metadata": {"name": "History", "description": ""}}
    )


class _TraceFailure(Exception):
    pass


class _DuckNode:
    def __init__(
        self,
        values: dict[str, object],
        trace: list[str],
        *,
        node_types: tuple[object, ...] = (),
        hidden: str | None = None,
        failed_membership: str | None = None,
    ) -> None:
        self.values = values
        self.trace = trace
        self.node_types = iter(node_types) if node_types else None
        self.hidden = hidden
        self.failed_membership = failed_membership

    def __contains__(self, key: str) -> bool:
        self.trace.append(f"has {key}")
        if key == self.failed_membership:
            raise _TraceFailure(key)
        return key != self.hidden and key in self.values

    def __getitem__(self, key: str) -> object:
        self.trace.append(f"read {key}")
        if key == "node_type" and self.node_types is not None:
            return next(self.node_types)
        return self.values[key]


class _SequenceOnly:
    """Accepted by tuple's sequence fallback, without an Iterable interface."""

    def __init__(self, label: str, trace: list[str], values: tuple[object, ...]) -> None:
        self.label = label
        self.trace = trace
        self.values = values

    def __getitem__(self, index: int) -> object:
        self.trace.append(f"index {self.label} {index}")
        return self.values[index]


class _BadBranchMap(Mapping[str, str]):
    def __init__(self, trace: list[str]) -> None:
        self.trace = trace

    def __iter__(self) -> Iterator[str]:
        self.trace.append("copy branches")
        raise _TraceFailure("branch copy")

    def __len__(self) -> int:
        return 1

    def __getitem__(self, key: str) -> str:
        raise KeyError(key)


class _BadOptions(dict[str, object]):
    def items(self) -> Any:
        raise _TraceFailure("options freeze")


def _reads(*keys: str) -> list[str]:
    return [f"read {key}" for key in keys]


def test_legacy_node_duck_reads_type_twice_and_waits_to_convert_fork() -> None:
    trace: list[str] = []
    opaque = object()
    values = _node(
        **dict.fromkeys((*_BEFORE_FORK, *_AFTER_FORK)),
        fork_to=_SequenceOnly("fork", trace, (opaque,)),
        branches=_SequenceOnly("branches", trace, ("z", "a")),
    )
    values["description"] = "Readable but not present"
    duck: Any = _DuckNode(values, trace, node_types=("row_union", "coalesce"), hidden="description")
    assert not isinstance(duck, Mapping)

    result = NodeSpec.from_dict(duck)

    assert type(result) is NodeSpec
    assert result.node_type == "coalesce"
    assert type(result.branches) is MappingProxyType
    assert list(result.branches.items()) == [("z", "z"), ("a", "a")]
    assert (result.merge, result.policy) == ("union", "require_all")
    assert type(result.fork_to) is tuple and result.fork_to[0] is opaque
    assert result.description is None
    assert trace == [
        "has fork_to",
        "read fork_to",
        "has branches",
        "read branches",
        "read node_type",
        "index branches 0",
        "index branches 1",
        "index branches 2",
        *_reads(*_REQUIRED),
        "has condition",
        "read condition",
        "has routes",
        "read routes",
        "index fork 0",
        "index fork 1",
        *(event for key in _AFTER_FORK for event in ([f"has {key}"] if key == "description" else [f"has {key}", f"read {key}"])),
    ]


@pytest.mark.parametrize("branches", [pytest.param(None, id="null"), pytest.param({"z": "right"}, id="mapping")])
def test_only_iterable_branches_read_node_type_before_id(branches: object) -> None:
    trace: list[str] = []
    values = {"branches": branches, "fork_to": 17}
    prelude = ["has fork_to", "read fork_to", "has branches", "read branches"]
    for value, first in ((branches, "id"), (_SequenceOnly("branches", trace, ()), "node_type")):
        raw: Any = _DuckNode({**values, "branches": value}, trace)
        trace.clear()
        with pytest.raises(KeyError) as error:
            NodeSpec.from_dict(raw)
        assert error.value.args == (first,)
        assert trace == [*prelude, f"read {first}"]


def test_branch_copy_and_branch_iteration_fail_before_required_fields_and_fork_conversion() -> None:
    trace: list[str] = []
    raw: Any = _DuckNode({"fork_to": 17, "branches": _BadBranchMap(trace)}, trace)
    with pytest.raises(_TraceFailure, match=r"^branch copy$"):
        NodeSpec.from_dict(raw)
    prelude = ["has fork_to", "read fork_to", "has branches", "read branches"]
    assert trace == [*prelude, "copy branches"]

    trace.clear()
    raw = _DuckNode({"fork_to": 17, "branches": 19, "node_type": "row_union"}, trace)
    with pytest.raises(TypeError, match="not iterable"):
        NodeSpec.from_dict(raw)
    assert trace == [*prelude, "read node_type"]

    trace.clear()
    raw = _DuckNode({"fork_to": 17, "branches": [["unhashable"]], "node_type": "row_union"}, trace)
    with pytest.raises(TypeError, match="unhashable type: 'list'"):
        NodeSpec.from_dict(raw)
    assert trace == [*prelude, "read node_type"]


def test_fork_membership_then_routes_then_fork_iteration_then_late_fields_then_freeze() -> None:
    for failure in ("fork_to", "routes", "trigger", None):
        trace: list[str] = []
        raw: Any = _DuckNode(_node(fork_to=17, options=_BadOptions()), trace, failed_membership=failure)
        if failure in ("fork_to", "routes"):
            with pytest.raises(_TraceFailure, match=f"^{failure}$"):
                NodeSpec.from_dict(raw)
            assert trace == (
                ["has fork_to"]
                if failure == "fork_to"
                else ["has fork_to", "read fork_to", "has branches", *_reads(*_REQUIRED), "has condition", "has routes"]
            )
        else:
            with pytest.raises(TypeError, match="not iterable"):
                NodeSpec.from_dict(raw)
            assert trace == ["has fork_to", "read fork_to", "has branches", *_reads(*_REQUIRED), "has condition", "has routes"]

    for failure in ("trigger", "options freeze"):
        trace = []
        raw = _DuckNode(_node(fork_to=_SequenceOnly("fork", trace, ()), options=_BadOptions()), trace, failed_membership=failure)
        with pytest.raises(_TraceFailure, match=f"^{failure}$"):
            NodeSpec.from_dict(raw)
        fields = _AFTER_FORK[:3] if failure == "trigger" else _AFTER_FORK
        assert trace == [
            "has fork_to",
            "read fork_to",
            "has branches",
            *_reads(*_REQUIRED),
            "has condition",
            "has routes",
            "index fork 0",
            *(f"has {key}" for key in fields),
        ]


def test_malformed_direct_non_container_fails_at_membership_not_subscription() -> None:
    with pytest.raises(TypeError, match="argument of type 'int' is not a container"):
        NodeSpec.from_dict(17)


def test_missing_node_on_error_precedes_fork_failure_but_explicit_null_is_kept() -> None:
    raw = _node(fork_to=17)
    del raw["on_error"]
    with pytest.raises(KeyError) as error:
        NodeSpec.from_dict(raw)
    assert error.value.args == ("on_error",)

    with pytest.raises(TypeError, match="not iterable"):
        NodeSpec.from_dict({**raw, "on_error": None})
    assert NodeSpec.from_dict({**raw, "on_error": None, "fork_to": None}).on_error is None


def test_legacy_node_calls_inherited_constructor_after_normalization_with_ordered_keywords() -> None:
    calls: list[tuple[str, object]] = []

    class ObservedNode(NodeSpec):
        def __init__(self, **kwargs: Any) -> None:
            calls.append(("construct", tuple(kwargs.items())))
            super().__init__(**kwargs)

        def __post_init__(self) -> None:
            calls.append(("post_init", self.options))
            super().__post_init__()

    payload = _node(options={"fields": ["a"]}, node_type="row_union", branches=["z", "a"], fork_to=["z", "a"])
    restored = ObservedNode.from_dict(payload)

    assert type(restored) is ObservedNode
    assert calls == [
        (
            "construct",
            (
                *((key, payload[key]) for key in _REQUIRED),
                ("condition", None),
                ("routes", None),
                ("fork_to", ("z", "a")),
                ("branches", {"z": "z", "a": "a"}),
                *((key, None) for key in _AFTER_FORK),
            ),
        ),
        ("post_init", payload["options"]),
    ]
    assert type(restored.options) is MappingProxyType
    assert restored.options["fields"] == ("a",)


def test_row_union_constructor_captures_fields_before_comparing_discriminator() -> None:
    trace: list[str] = []

    class Discriminator:
        def __eq__(self, other: object) -> bool:
            trace.append(f"eq {other}")
            return False

        def __ne__(self, other: object) -> bool:
            trace.append(f"ne {other}")
            raise _TraceFailure("discriminator comparison")

    class ObservedNode(NodeSpec):
        def __getattribute__(self, name: str) -> object:
            if name in {"node_type", "branches"}:
                trace.append(f"read {name}")
            return super().__getattribute__(name)

    with pytest.raises(_TraceFailure, match=r"^discriminator comparison$"):
        ObservedNode(**_direct_node(node_type=Discriminator(), branches=("z", "a")))

    assert trace == ["read node_type", "eq coalesce", "read node_type", "eq coalesce", "read node_type", "read branches", "ne row_union"]


@pytest.mark.parametrize(("node_type", "failure"), [("row_union", "branch classification"), ("coalesce", "options freeze")])
def test_row_union_constructor_checks_legacy_branch_class_only_for_row_union(node_type: str, failure: str) -> None:
    class Branches:
        @property
        def __class__(self) -> type:
            raise _TraceFailure("branch classification")

    with pytest.raises(_TraceFailure, match=f"^{failure}$"):
        NodeSpec(**_direct_node(node_type=node_type, branches=Branches(), options=_BadOptions()))


def test_row_union_reader_checks_mapping_after_comparison_and_before_construction(monkeypatch: pytest.MonkeyPatch) -> None:
    # Isolate the ABC registry to this test. The old comparison ran before the
    # Mapping check even though the reader has already made an exact tuple.
    class LocalMapping(ABC):
        @abstractmethod
        def keys(self) -> object: ...

    class RegistersTuple:
        def __ne__(self, other: object) -> bool:
            assert other == "row_union"
            LocalMapping.register(tuple)
            return False

    received: list[object] = []

    class ObservedNode(NodeSpec):
        def __init__(self, **kwargs: Any) -> None:
            received.append(kwargs["branches"])
            super().__init__(**kwargs)

    monkeypatch.setattr(composer_state, "Mapping", LocalMapping)
    node = ObservedNode.from_dict(_node(node_type=RegistersTuple(), branches=["z", "a"]))

    assert type(node) is ObservedNode
    assert len(received) == 1
    assert type(received[0]) is tuple and received[0] == ("z", "a")
    assert node.branches == ("z", "a")


def test_row_union_constructor_can_fail_after_early_reader_leaves_branches_unchanged() -> None:
    trace: list[str] = []
    raw: Any = _DuckNode(_node(branches=[["unhashable"]], options=_BadOptions()), trace, node_types=("coalesce", "row_union"))
    with pytest.raises(TypeError, match="unhashable type: 'list'"):
        NodeSpec.from_dict(raw)
    # The first comparison did not hash the branches. The constructor did,
    # after all field reads and before the independently failing freeze.
    assert trace == [
        "has fork_to",
        "has branches",
        "read branches",
        "read node_type",
        *_reads(*_REQUIRED),
        *(f"has {key}" for key in (*_BEFORE_FORK, *_AFTER_FORK)),
    ]


@pytest.mark.parametrize(
    ("node_type", "branches", "expected"),
    [
        pytest.param("coalesce", ["z", "a"], ["z", "a"], id="coalesce-list"),
        pytest.param("coalesce", {"z": "left", "a": "right"}, {"z": "left", "a": "right"}, id="coalesce-map"),
        pytest.param("row_union", ["z", "a"], {"z": "z", "a": "a"}, id="union-list"),
        pytest.param("row_union", ["z", "z"], ["z", "z"], id="union-duplicate"),
        pytest.param("row_union", [], {}, id="union-empty-list"),
        pytest.param("row_union", {"z": "left", "a": "right"}, {"z": "left", "a": "right"}, id="union-map"),
    ],
)
def test_node_branch_wire_order_is_stable_after_canonical_replay(node_type: str, branches: object, expected: object) -> None:
    state = _state(_node(node_type=node_type, branches=branches, description=None, extra="ignored", routes={}, fork_to=[], trigger={}))
    written = state.to_dict()
    node = written["nodes"][0]
    assert list(node) == [*_REQUIRED, "routes", "fork_to", "branches", *(["policy", "merge"] if node_type == "coalesce" else []), "trigger"]
    assert node["branches"] == expected
    if type(expected) is dict:
        assert list(node["branches"]) == list(expected)
    assert node["on_error"] is None and node["routes"] == {} and node["fork_to"] == [] and node["trigger"] == {}
    assert json.dumps(CompositionState.from_dict(written).to_dict(), separators=(",", ":")) == json.dumps(written, separators=(",", ":"))


def test_direct_node_keeps_opaque_scalar_and_container_leaves() -> None:
    opaque = object()
    nested = {"values": [opaque]}
    node = _node(node_type=6, plugin=opaque, options=17, routes=False, trigger=18, fork_to=[nested], branches={opaque: nested})
    state = _state(node)
    restored = state.nodes[0]
    assert restored.fork_to[0] is nested  # No deep freeze of fork elements.
    assert type(restored.branches) is MappingProxyType and type(restored.branches[opaque]) is MappingProxyType
    written = state.to_dict()["nodes"][0]
    assert written == node and written["plugin"] is opaque
    assert written["fork_to"][0] is nested and written["branches"][opaque] is not nested
