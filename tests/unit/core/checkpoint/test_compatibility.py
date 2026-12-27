"""Unit tests for CheckpointCompatibilityValidator."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from elspeth.contracts import Checkpoint, NodeType, PluginSchema
from elspeth.contracts.checkpoint import ResumeRefusalCause
from elspeth.core.canonical import compute_full_topology_hash
from elspeth.core.checkpoint.compatibility import CheckpointCompatibilityValidator
from elspeth.core.dag import ExecutionGraph
from elspeth.engine import PipelineConfig
from tests.fixtures.base_classes import _TestSinkBase, _TestSourceBase, as_sink, as_source
from tests.fixtures.pipeline import build_production_graph


def _graph(*, checkpoint_config: dict[str, object] | None = None, include_checkpoint: bool = True) -> ExecutionGraph:
    graph = ExecutionGraph()
    graph.add_node("source", node_type=NodeType.SOURCE, plugin_name="csv", config={})
    if include_checkpoint:
        graph.add_node(
            "checkpoint-node",
            node_type=NodeType.TRANSFORM,
            plugin_name="transform",
            config=checkpoint_config or {"version": 1},
        )
        graph.add_edge("source", "checkpoint-node", label="continue")
    return graph


def _checkpoint_for_graph(graph: ExecutionGraph) -> Checkpoint:
    return Checkpoint(
        checkpoint_id="cp-compat-001",
        run_id="run-compat-001",
        sequence_number=7,
        created_at=datetime.now(UTC),
        upstream_topology_hash=compute_full_topology_hash(graph),
        format_version=Checkpoint.CURRENT_FORMAT_VERSION,
    )


@pytest.mark.parametrize(
    ("format_version", "reason_fragment", "cause"),
    [
        (None, "missing format_version", ResumeRefusalCause.CHECKPOINT_FORMAT_MISSING),
        (Checkpoint.CURRENT_FORMAT_VERSION - 1, "incompatible format version", ResumeRefusalCause.CHECKPOINT_FORMAT_INCOMPATIBLE),
        (Checkpoint.CURRENT_FORMAT_VERSION + 1, "incompatible format version", ResumeRefusalCause.CHECKPOINT_FORMAT_INCOMPATIBLE),
    ],
)
def test_validate_rejects_incompatible_format_versions_before_topology(
    format_version: int | None,
    reason_fragment: str,
    cause: ResumeRefusalCause,
) -> None:
    graph = _graph(checkpoint_config={"version": 1})
    checkpoint = Checkpoint(
        checkpoint_id="cp-compat-format",
        run_id="run-compat-format",
        sequence_number=7,
        created_at=datetime.now(UTC),
        upstream_topology_hash=compute_full_topology_hash(graph),
        format_version=format_version,
    )

    result = CheckpointCompatibilityValidator().validate(checkpoint, graph)

    assert result.can_resume is False
    assert result.reason is not None
    assert reason_fragment in result.reason
    assert result.cause is cause


_ID_OPTIONS: dict[str, object] = {"api_key": "only-in-the-options-Zq7", "headers": {"customer_key": "Customer"}, "model": "m"}


def _options_with(path: tuple[str, ...], value: str) -> dict[str, object]:
    if len(path) == 1:
        return {**_ID_OPTIONS, path[0]: value}
    return {**_ID_OPTIONS, "headers": {path[1]: value}}


@pytest.mark.parametrize("path", [("api_key",), ("headers", "customer_key"), ("model",)], ids=lambda path: path[-1])
def test_the_topology_hash_notices_each_changed_option(monkeypatch: pytest.MonkeyPatch, path: tuple[str, ...]) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "one-key")
    start = compute_full_topology_hash(_graph(checkpoint_config=_ID_OPTIONS))
    assert compute_full_topology_hash(_graph(checkpoint_config=_options_with(path, "changed"))) != start


def test_the_topology_hash_reads_fingerprinted_and_developer_mode_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    def hashed(options: dict[str, object]) -> str:
        return compute_full_topology_hash(_graph(checkpoint_config=options))

    by_key = []
    for key in ("one-key", "another-key"):
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", key)
        by_key.append((hashed(_ID_OPTIONS), hashed({"model": "m"})))
    assert by_key[0][0] != by_key[1][0]
    assert by_key[0][1] == by_key[1][1]

    outputs = set()
    for key in ("one-key", "another-key"):
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", key)
        for password in ("first", "second"):
            graph = _graph()
            graph.add_node("out", node_type=NodeType.SINK, plugin_name="database", config=_Database(password).config)
            outputs.add(compute_full_topology_hash(graph))
    assert len(outputs) == 4

    # Developer mode records the named option itself, so its value enters the hash.
    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY")
    monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "true")
    assert len({hashed(_ID_OPTIONS), hashed(_options_with(("api_key",), "changed")), hashed({"model": "m"})}) == 3


def test_developer_mode_refuses_resume_after_a_raw_named_option_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
    monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "true")
    original = _graph(checkpoint_config={"headers": {"customer_key": "Title One"}})
    changed = _graph(checkpoint_config={"headers": {"customer_key": "Title Two"}})

    result = CheckpointCompatibilityValidator().validate(_checkpoint_for_graph(original), changed)

    assert result.can_resume is False
    assert result.cause is ResumeRefusalCause.CHECKPOINT_TOPOLOGY_CHANGED


class _Rows(_TestSourceBase):
    name = "rows"
    output_schema = PluginSchema


class _Database(_TestSinkBase):
    name = "database"

    def __init__(self, password: str) -> None:
        super().__init__()
        url = f"postgresql+psycopg://writer:{password}@records.example.org/results"  # secret-scan: allow-this-line
        self.config = {"schema": {"mode": "observed"}, "url": url}


def test_the_id_of_a_database_output_reads_its_password_through_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """``url`` is no name of a credential, so the graph has to say that this is a database output."""
    ids = set()
    for key in ("one-key", "another-key"):
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", key)
        for password in ("first", "second"):
            config = PipelineConfig(
                sources={"primary": as_source(_Rows())}, transforms=[], sinks={"out": as_sink(_Database(password))}, config={}
            )
            (sink_id,) = build_production_graph(config).get_sink_id_map().values()
            ids.add(sink_id)
    assert len(ids) == 4


def test_a_refusal_names_the_new_steps() -> None:
    checkpoint = _checkpoint_for_graph(_graph(include_checkpoint=False))
    result = CheckpointCompatibilityValidator().validate(checkpoint, _graph(), recorded_nodes=lambda: {"source": {}})
    assert result.reason is not None
    assert "New since the start: 'checkpoint-node'. " in result.reason


def test_validate_rejects_node_removal_via_topology_hash() -> None:
    """Removing a node still invalidates the checkpoint.

    The full-topology hash embeds every node, so node removal is rejected
    without a per-node anchor (the former anchor-node existence check was
    strictly subsumed by the hash comparison).
    """
    original_graph = _graph(checkpoint_config={"version": 1})
    checkpoint = _checkpoint_for_graph(original_graph)

    current_graph = _graph(include_checkpoint=False)
    validator = CheckpointCompatibilityValidator()
    result = validator.validate(checkpoint, current_graph)

    assert result.can_resume is False
    assert result.reason is not None
    assert "Pipeline configuration changed since checkpoint was created." in result.reason


def test_validate_rejects_node_config_change_via_topology_hash() -> None:
    """Changing any node's config still invalidates the checkpoint.

    The full-topology hash embeds every node's config hash, so config drift
    is rejected without a per-node anchor (the former anchor-node config
    check was strictly subsumed by the hash comparison).
    """
    original_graph = _graph(checkpoint_config={"version": 1})
    checkpoint = _checkpoint_for_graph(original_graph)

    changed_graph = _graph(checkpoint_config={"version": 2})
    validator = CheckpointCompatibilityValidator()
    result = validator.validate(checkpoint, changed_graph)

    assert result.can_resume is False
    assert result.reason is not None
    assert "Pipeline configuration changed since checkpoint was created." in result.reason


def test_validate_rejects_topology_hash_mismatch() -> None:
    original_graph = _graph(checkpoint_config={"version": 1})
    checkpoint = _checkpoint_for_graph(original_graph)

    changed_graph = _graph(checkpoint_config={"version": 1})
    changed_graph.add_node("sink", node_type=NodeType.SINK, plugin_name="csv_sink", config={})
    changed_graph.add_edge("checkpoint-node", "sink", label="continue")

    validator = CheckpointCompatibilityValidator()
    result = validator.validate(checkpoint, changed_graph)

    assert result.can_resume is False
    assert result.reason is not None
    assert "Pipeline configuration changed since checkpoint was created." in result.reason
    assert "Expected topology hash" in result.reason
    assert result.cause is ResumeRefusalCause.CHECKPOINT_TOPOLOGY_CHANGED


def test_checkpoint_exposes_full_topology_hash_accessor() -> None:
    graph = _graph(checkpoint_config={"version": 1})
    checkpoint = _checkpoint_for_graph(graph)

    assert checkpoint.full_topology_hash == checkpoint.upstream_topology_hash


def test_validator_reads_full_topology_hash_accessor_not_legacy_column_name() -> None:
    graph = _graph(checkpoint_config={"version": 1})
    checkpoint = SimpleNamespace(
        checkpoint_id="cp-compat-namespace",
        full_topology_hash=compute_full_topology_hash(graph),
        format_version=Checkpoint.CURRENT_FORMAT_VERSION,
    )

    validator = CheckpointCompatibilityValidator()
    result = validator.validate(checkpoint, graph)  # type: ignore[arg-type]

    assert result.can_resume is True
    assert result.reason is None


def test_validate_accepts_unchanged_graph() -> None:
    graph = _graph(checkpoint_config={"version": 1})
    checkpoint = _checkpoint_for_graph(graph)

    validator = CheckpointCompatibilityValidator()
    result = validator.validate(checkpoint, graph)
    assert result.can_resume is True
    assert result.reason is None
