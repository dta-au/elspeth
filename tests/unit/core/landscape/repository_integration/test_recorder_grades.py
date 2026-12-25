"""Tests for RecorderFactory reproducibility grade computation."""

from __future__ import annotations

from tests.fixtures.landscape import leader_coordination_token

from elspeth.contracts import Determinism, NodeType, RunStatus
from elspeth.contracts.schema import SchemaConfig
from elspeth.core.landscape.database import LandscapeDB

# Dynamic schema for tests that don't care about specific fields
DYNAMIC_SCHEMA = SchemaConfig.from_dict({"mode": "observed"})


class TestReproducibilityGradeComputation:
    """Tests for reproducibility grade computation based on node determinism values."""

    def test_pure_pipeline_gets_full_reproducible(self) -> None:
        """Pipeline with only deterministic/seeded nodes gets FULL_REPRODUCIBLE."""
        from elspeth.core.landscape.database import LandscapeDB
        from elspeth.core.landscape.factory import RecorderFactory
        from elspeth.core.landscape.reproducibility import ReproducibilityGrade

        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db)
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")

        # All deterministic nodes
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="csv_source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            determinism=Determinism.DETERMINISTIC,
            schema_config=DYNAMIC_SCHEMA,
        )
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="field_mapper",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            determinism=Determinism.DETERMINISTIC,
            schema_config=DYNAMIC_SCHEMA,
        )
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="seeded_sampler",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            determinism=Determinism.SEEDED,  # seeded counts as reproducible
            schema_config=DYNAMIC_SCHEMA,
        )
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="csv_sink",
            node_type=NodeType.SINK,
            plugin_version="1.0",
            config={},
            determinism=Determinism.DETERMINISTIC,
            schema_config=DYNAMIC_SCHEMA,
        )

        grade = factory.run_lifecycle.compute_reproducibility_grade(run.run_id)

        assert grade == ReproducibilityGrade.FULL_REPRODUCIBLE

    def test_external_calls_gets_replay_reproducible(self) -> None:
        """Pipeline with nondeterministic nodes gets REPLAY_REPRODUCIBLE."""
        from elspeth.core.landscape.database import LandscapeDB
        from elspeth.core.landscape.factory import RecorderFactory
        from elspeth.core.landscape.reproducibility import ReproducibilityGrade

        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db)
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")

        # Mix of deterministic and nondeterministic nodes
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="csv_source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            determinism=Determinism.DETERMINISTIC,
            schema_config=DYNAMIC_SCHEMA,
        )
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="llm_classifier",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            determinism=Determinism.EXTERNAL_CALL,  # LLM call
            schema_config=DYNAMIC_SCHEMA,
        )
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="csv_sink",
            node_type=NodeType.SINK,
            plugin_version="1.0",
            config={},
            determinism=Determinism.DETERMINISTIC,
            schema_config=DYNAMIC_SCHEMA,
        )

        grade = factory.run_lifecycle.compute_reproducibility_grade(run.run_id)

        assert grade == ReproducibilityGrade.REPLAY_REPRODUCIBLE

    def test_finalize_run_sets_grade(self) -> None:
        """finalize_run() computes grade and completes the run."""
        from elspeth.core.landscape.database import LandscapeDB
        from elspeth.core.landscape.factory import RecorderFactory
        from elspeth.core.landscape.reproducibility import ReproducibilityGrade

        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db)
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")

        # Register deterministic nodes
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="csv_source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            determinism=Determinism.DETERMINISTIC,
            schema_config=DYNAMIC_SCHEMA,
        )
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="csv_sink",
            node_type=NodeType.SINK,
            plugin_version="1.0",
            config={},
            determinism=Determinism.DETERMINISTIC,
            schema_config=DYNAMIC_SCHEMA,
        )

        completed_run = factory.run_lifecycle.finalize_run(
            status=RunStatus.COMPLETED, coordination_token=leader_coordination_token(factory, run.run_id)
        )

        assert completed_run.status == RunStatus.COMPLETED
        assert completed_run.completed_at is not None
        assert completed_run.reproducibility_grade == ReproducibilityGrade.FULL_REPRODUCIBLE

    def test_compute_grade_empty_pipeline(self) -> None:
        """Empty pipeline (no nodes) gets FULL_REPRODUCIBLE."""
        from elspeth.core.landscape.factory import RecorderFactory
        from elspeth.core.landscape.reproducibility import ReproducibilityGrade

        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db)
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")

        # No nodes registered
        grade = factory.run_lifecycle.compute_reproducibility_grade(run.run_id)

        # Empty pipeline is trivially reproducible
        assert grade == ReproducibilityGrade.FULL_REPRODUCIBLE

    def test_default_determinism_counts_as_deterministic(self) -> None:
        """Nodes registered without explicit determinism default to DETERMINISTIC."""
        from elspeth.core.landscape.factory import RecorderFactory
        from elspeth.core.landscape.reproducibility import ReproducibilityGrade

        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db)
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")

        # Register nodes WITHOUT specifying determinism - should default to DETERMINISTIC
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="csv_source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
            # determinism not specified - should default to DETERMINISTIC
        )
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="field_mapper",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
            # determinism not specified - should default to DETERMINISTIC
        )

        grade = factory.run_lifecycle.compute_reproducibility_grade(run.run_id)

        # Since defaults are DETERMINISTIC, should get FULL_REPRODUCIBLE
        assert grade == ReproducibilityGrade.FULL_REPRODUCIBLE
