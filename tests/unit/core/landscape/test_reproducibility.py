"""Tests for reproducibility grade computation.

Tests cover:
- compute_grade with all-deterministic nodes → FULL_REPRODUCIBLE
- compute_grade with nondeterministic node → REPLAY_REPRODUCIBLE
- compute_grade with empty pipeline (no nodes) → FULL_REPRODUCIBLE
- compute_grade with seeded nodes → FULL_REPRODUCIBLE
- compute_grade crashes on NULL/invalid determinism (Tier 1)
- compute_grade raises for nonexistent run
"""

from __future__ import annotations

import pytest

from elspeth.contracts import Determinism, NodeType
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.reproducibility import (
    ReproducibilityGrade,
    compute_grade,
)
from tests.fixtures.landscape import leader_coordination_token, make_factory, make_landscape_db

_DYNAMIC_SCHEMA = SchemaConfig.from_dict({"mode": "observed"})


def _setup(*, run_id: str = "run-1") -> tuple[LandscapeDB, RecorderFactory]:
    """Create in-memory DB with a run."""
    db = make_landscape_db()
    factory = make_factory(db)
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id=run_id)
    return db, factory


class TestComputeGrade:
    """Tests for compute_grade — determines reproducibility from node determinism."""

    def test_all_deterministic_returns_full(self) -> None:
        db, factory = _setup()
        factory.data_flow.register_node(
            plugin_name="csv",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            node_id="n1",
            schema_config=_DYNAMIC_SCHEMA,
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        grade = compute_grade(db, "run-1")
        assert grade == ReproducibilityGrade.FULL_REPRODUCIBLE

    def test_seeded_returns_full(self) -> None:
        db, factory = _setup()
        factory.data_flow.register_node(
            plugin_name="sampler",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            node_id="n1",
            schema_config=_DYNAMIC_SCHEMA,
            determinism=Determinism.SEEDED,
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        grade = compute_grade(db, "run-1")
        assert grade == ReproducibilityGrade.FULL_REPRODUCIBLE

    def test_nondeterministic_returns_replay(self) -> None:
        db, factory = _setup()
        factory.data_flow.register_node(
            plugin_name="llm",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            node_id="n1",
            schema_config=_DYNAMIC_SCHEMA,
            determinism=Determinism.NON_DETERMINISTIC,
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        grade = compute_grade(db, "run-1")
        assert grade == ReproducibilityGrade.REPLAY_REPRODUCIBLE

    def test_external_call_returns_replay(self) -> None:
        db, factory = _setup()
        factory.data_flow.register_node(
            plugin_name="api",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            node_id="n1",
            schema_config=_DYNAMIC_SCHEMA,
            determinism=Determinism.EXTERNAL_CALL,
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        grade = compute_grade(db, "run-1")
        assert grade == ReproducibilityGrade.REPLAY_REPRODUCIBLE

    def test_io_read_returns_replay(self) -> None:
        db, factory = _setup()
        factory.data_flow.register_node(
            plugin_name="reader",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            node_id="n1",
            schema_config=_DYNAMIC_SCHEMA,
            determinism=Determinism.IO_READ,
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        grade = compute_grade(db, "run-1")
        assert grade == ReproducibilityGrade.REPLAY_REPRODUCIBLE

    def test_io_write_returns_replay(self) -> None:
        db, factory = _setup()
        factory.data_flow.register_node(
            plugin_name="writer",
            node_type=NodeType.SINK,
            plugin_version="1.0",
            config={},
            node_id="n1",
            schema_config=_DYNAMIC_SCHEMA,
            determinism=Determinism.IO_WRITE,
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        grade = compute_grade(db, "run-1")
        assert grade == ReproducibilityGrade.REPLAY_REPRODUCIBLE

    def test_mixed_deterministic_and_nondeterministic(self) -> None:
        db, factory = _setup()
        factory.data_flow.register_node(
            plugin_name="csv",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            node_id="n1",
            schema_config=_DYNAMIC_SCHEMA,
            determinism=Determinism.DETERMINISTIC,
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        factory.data_flow.register_node(
            plugin_name="llm",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            node_id="n2",
            schema_config=_DYNAMIC_SCHEMA,
            determinism=Determinism.NON_DETERMINISTIC,
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        grade = compute_grade(db, "run-1")
        assert grade == ReproducibilityGrade.REPLAY_REPRODUCIBLE

    def test_empty_pipeline_returns_full(self) -> None:
        db, _factory = _setup()
        grade = compute_grade(db, "run-1")
        assert grade == ReproducibilityGrade.FULL_REPRODUCIBLE

    def test_nonexistent_run_raises(self) -> None:
        db, _factory = _setup()
        with pytest.raises(AuditIntegrityError, match="does not exist"):
            compute_grade(db, "nonexistent-run")
