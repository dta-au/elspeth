# tests/unit/core/landscape/repository_integration/test_not_null_constraints.py
"""Integration tests for Bug #7: Schema allows NULL on audit fields.

These tests verify that audit-critical fields in the database schema
enforce NOT NULL constraints, preventing silent data corruption.

Migrated from tests/integration/test_schema_not_null_constraints.py
"""

from pathlib import Path

import pytest
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import recorded_read_ordinal

from elspeth.contracts import Determinism, NodeType, RunStatus
from elspeth.contracts.payload_identity import PayloadRunMode
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import checkpoints_table


class TestSchemaNotNullConstraints:
    """Integration tests for schema NOT NULL constraints."""

    @pytest.fixture
    def test_db(self, tmp_path: Path) -> LandscapeDB:
        """Create a test database with full schema."""
        db = LandscapeDB(f"sqlite:///{tmp_path}/test.db")
        # Schema is created automatically by LandscapeDB
        return db

    def test_checkpoint_upstream_topology_hash_not_null(
        self,
        test_db: LandscapeDB,
    ) -> None:
        """Verify upstream_topology_hash field does not allow NULL.

        Scenario:
        1. Attempt to insert checkpoint with NULL upstream_topology_hash
        2. Verify: IntegrityError raised (NOT NULL constraint)

        This is Bug #7 fix: audit-critical topology hash must never be NULL.
        """
        from datetime import UTC, datetime

        checkpoint_data = {
            "checkpoint_id": "test_checkpoint_1",
            "run_id": "test_run",
            "sequence_number": 1,
            "upstream_topology_hash": None,  # Intentionally NULL
            "created_at": datetime.now(UTC),
        }

        # Attempt to insert with NULL hash should fail
        with pytest.raises(IntegrityError) as exc_info, test_db.engine.begin() as conn:
            conn.execute(insert(checkpoints_table).values(**checkpoint_data))

        # Verify error message mentions NOT NULL constraint
        error_msg = str(exc_info.value).lower()
        assert "not null" in error_msg or "null constraint" in error_msg
        assert "upstream_topology_hash" in error_msg

    def test_checkpoint_with_valid_hashes_succeeds(
        self,
        test_db: LandscapeDB,
    ) -> None:
        """Verify checkpoint with valid (non-NULL) hashes succeeds.

        Scenario:
        1. Create required parent records (run, node, token)
        2. Insert checkpoint with valid topology and config hashes
        3. Verify: Insert succeeds
        4. Verify: Can retrieve checkpoint from database

        This confirms the NOT NULL constraints don't break valid inserts.
        """
        from datetime import UTC, datetime

        from elspeth.core.landscape.schema import nodes_table, rows_table, runs_table, tokens_table

        now = datetime.now(UTC)

        # Create parent records to satisfy foreign keys
        with test_db.engine.begin() as conn:
            # Create run
            conn.execute(
                insert(runs_table).values(
                    run_id="test_run",
                    started_at=now,
                    config_hash=fake_sha256("test_hash"),
                    settings_json="{}",
                    payload_mode=PayloadRunMode.AUDIT_ONLY,
                    rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
                    canonical_version="v1",
                    status=RunStatus.RUNNING,
                    openrouter_catalog_sha256="0" * 64,
                    openrouter_catalog_source="bundled",
                )
            )

            # Create node
            conn.execute(
                insert(nodes_table).values(
                    node_id="test_node",
                    run_id="test_run",
                    plugin_name="test_plugin",
                    node_type=NodeType.SOURCE,
                    plugin_version="1.0",
                    determinism=Determinism.DETERMINISTIC,
                    config_hash=fake_sha256("test_hash"),
                    config_json="{}",
                    registered_at=now,
                )
            )

            # Create row
            conn.execute(
                insert(rows_table).values(
                    row_id="test_row",
                    run_id="test_run",
                    source_node_id="test_node",
                    row_index=0,
                    source_row_index=0,
                    ingest_sequence=0,
                    source_read_ordinal=recorded_read_ordinal(),
                    source_data_hash=fake_sha256("test_hash"),
                    created_at=now,
                )
            )

            # Create token
            conn.execute(
                insert(tokens_table).values(
                    token_id="test_token",
                    row_id="test_row",
                    run_id="test_run",
                    created_at=now,
                )
            )

            # Now insert checkpoint with valid hashes
            conn.execute(
                insert(checkpoints_table).values(
                    checkpoint_id="test_checkpoint_3",
                    run_id="test_run",
                    sequence_number=3,
                    upstream_topology_hash=fake_sha256("abc123def456"),  # Valid hash
                    created_at=now,
                )
            )

        # Verify checkpoint was inserted
        with test_db.engine.connect() as conn:
            result = conn.execute(select(checkpoints_table).where(checkpoints_table.c.checkpoint_id == "test_checkpoint_3")).fetchone()

        assert result is not None
        assert result.upstream_topology_hash == fake_sha256("abc123def456")
