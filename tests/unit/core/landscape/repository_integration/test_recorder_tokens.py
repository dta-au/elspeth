"""Tests for RecorderFactory token operations."""

from __future__ import annotations

import pytest
from tests.fixtures.landscape import claim_test_work_item, leader_coordination_token
from tests.fixtures.stores import MockPayloadStore

from elspeth.contracts.audit import TokenRef
from elspeth.contracts.enums import Determinism, NodeType, TerminalOutcome, TerminalPath
from elspeth.contracts.identity import path_branch_name, path_expand_group_id, path_fork_group_id
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.core.canonical import stable_hash
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.execution.batches import add_batch_member_guarded
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction

# Dynamic schema for tests that don't care about specific fields
DYNAMIC_SCHEMA = SchemaConfig.from_dict({"mode": "observed"})

# Minimal contract for tests that only care about token lifecycle, not contract content.
_MINIMAL_CONTRACT = SchemaContract(mode="OBSERVED", fields=(), locked=True)


class TestRecorderFactoryTokens:
    """Row and token management."""

    def test_create_row(self) -> None:
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        source = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
        )

        row, _ = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=source.node_id,
            row_index=0,
            data={"value": 42},
            source_row_index=0,
            ingest_sequence=0,
        )

        assert row.row_id is not None
        assert row.row_index == 0
        assert row.source_data_hash is not None

    def test_create_row_hash_correctness(self) -> None:
        """P1: Verify row hash matches stable_hash of data (not just non-NULL).

        Hash correctness is the audit integrity anchor. A regression in
        canonicalization or hash computation would silently corrupt the
        audit trail while weak tests still pass.
        """
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        source = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
        )

        test_data = {"name": "Alice", "value": 42}
        row, _ = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=source.node_id,
            row_index=0,
            data=test_data,
            source_row_index=0,
            ingest_sequence=0,
        )

        # Verify hash correctness (not just existence)
        expected_hash = stable_hash(test_data)
        assert row.source_data_hash == expected_hash, f"row hash mismatch: expected {expected_hash}, got {row.source_data_hash}"

    def test_create_initial_token(self) -> None:
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        source = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
        )
        row, token = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=source.node_id,
            row_index=0,
            data={"value": 42},
            source_row_index=0,
            ingest_sequence=0,
        )

        assert token.token_id is not None
        assert token.row_id == row.row_id
        assert token.lineage_path == ()  # Initial token

    def test_fork_token(self) -> None:
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        source = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
        )
        row, parent_token = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=source.node_id,
            row_index=0,
            data={},
            source_row_index=0,
            ingest_sequence=0,
        )

        # Fork to two branches
        child_tokens, _fork_group_id = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=parent_token.token_id, run_id=run.run_id),
            row_id=row.row_id,
            branches=["stats", "classifier"],
            member_token=leader_coordination_token(factory, run.run_id).membership,
            work_item=claim_test_work_item(
                factory,
                member_token=leader_coordination_token(factory, run.run_id).membership,
                token_id=parent_token.token_id,
                node_id=source.node_id,
            ),
        )

        assert len(child_tokens) == 2
        assert path_branch_name(child_tokens[0].lineage_path) == "stats"
        assert path_branch_name(child_tokens[1].lineage_path) == "classifier"
        # All children share same fork_group_id
        assert path_fork_group_id(child_tokens[0].lineage_path) == path_fork_group_id(child_tokens[1].lineage_path)

    def test_fork_token_parent_lineage_verified(self) -> None:
        """P1: Verify fork creates parent relationships in token_parents table.

        Fork lineage is foundational to audit explainability. A regression
        that drops or corrupts fork lineage would break explain() queries
        for forks, yet without this test the weak fork_group_id/branch_name
        assertions would still pass.
        """
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        source = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
        )
        row, parent_token = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=source.node_id,
            row_index=0,
            data={},
            source_row_index=0,
            ingest_sequence=0,
        )

        # Fork to two branches
        child_tokens, _fork_group_id = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=parent_token.token_id, run_id=run.run_id),
            row_id=row.row_id,
            branches=["stats", "classifier"],
            member_token=leader_coordination_token(factory, run.run_id).membership,
            work_item=claim_test_work_item(
                factory,
                member_token=leader_coordination_token(factory, run.run_id).membership,
                token_id=parent_token.token_id,
                node_id=source.node_id,
            ),
        )

        # P1: Verify token_parents entries for each child
        parents_0 = factory.query.get_token_parents(child_tokens[0].token_id)
        assert len(parents_0) == 1, f"Expected 1 parent for child 0, got {len(parents_0)}"
        assert parents_0[0].parent_token_id == parent_token.token_id
        assert parents_0[0].ordinal == 0

        parents_1 = factory.query.get_token_parents(child_tokens[1].token_id)
        assert len(parents_1) == 1, f"Expected 1 parent for child 1, got {len(parents_1)}"
        assert parents_1[0].parent_token_id == parent_token.token_id
        assert parents_1[0].ordinal == 1

    def test_coalesce_tokens(self) -> None:
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        source = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
        )
        row, parent = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=source.node_id,
            row_index=0,
            data={},
            source_row_index=0,
            ingest_sequence=0,
        )
        children, _fork_group_id = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=parent.token_id, run_id=run.run_id),
            row_id=row.row_id,
            branches=["a", "b"],
            member_token=leader_coordination_token(factory, run.run_id).membership,
            work_item=claim_test_work_item(
                factory,
                member_token=leader_coordination_token(factory, run.run_id).membership,
                token_id=parent.token_id,
                node_id=source.node_id,
            ),
        )

        # Coalesce back together
        merged = factory.data_flow.coalesce_tokens(
            coalesce_node_id="merge",
            step_in_pipeline=1,
            parent_refs=[TokenRef(token_id=c.token_id, run_id=run.run_id) for c in children],
            row_id=row.row_id,
            merged_payload={"merged": True},
            merged_contract=_MINIMAL_CONTRACT,
            coordination_token=leader_coordination_token(factory, run.run_id),
        )

        assert merged.token_id is not None
        assert merged.join_group_id is not None

    def test_fork_token_with_step_in_pipeline(self) -> None:
        """Fork stores step_in_pipeline in tokens table."""
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        source = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
        )
        row, parent_token = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=source.node_id,
            row_index=0,
            data={},
            source_row_index=0,
            ingest_sequence=0,
        )

        # Fork with step_in_pipeline
        child_tokens, _fork_group_id = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=parent_token.token_id, run_id=run.run_id),
            row_id=row.row_id,
            branches=["stats", "classifier"],
            member_token=leader_coordination_token(factory, run.run_id).membership,
            work_item=claim_test_work_item(
                factory,
                member_token=leader_coordination_token(factory, run.run_id).membership,
                token_id=parent_token.token_id,
                node_id=source.node_id,
            ),
            step_in_pipeline=2,
        )

        # Verify step_in_pipeline is stored
        assert len(child_tokens) == 2
        assert child_tokens[0].step_in_pipeline == 2
        assert child_tokens[1].step_in_pipeline == 2

        # Verify retrieval via get_token
        retrieved = factory.query.get_token(child_tokens[0].token_id)
        assert retrieved is not None
        assert retrieved.step_in_pipeline == 2

    def test_fork_token_rejects_empty_branches(self) -> None:
        """fork_token must have at least one branch (defense-in-depth).

        Per docs/release/guarantees.md §1.2 No Silent Drops, empty forks would
        cause tokens to disappear without an audit trail. Even if RoutingAction validates
        upstream, recorder MUST also validate as defense-in-depth.
        """
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        source = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
        )
        row, parent_token = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=source.node_id,
            row_index=0,
            data={},
            source_row_index=0,
            ingest_sequence=0,
        )

        # Empty branches should be rejected
        with pytest.raises(ValueError, match="at least one branch"):
            factory.data_flow.fork_token(
                parent_ref=TokenRef(token_id=parent_token.token_id, run_id=run.run_id),
                row_id=row.row_id,
                branches=[],  # Empty!
                member_token=leader_coordination_token(factory, run.run_id).membership,
                work_item=claim_test_work_item(
                    factory,
                    member_token=leader_coordination_token(factory, run.run_id).membership,
                    token_id=parent_token.token_id,
                    node_id=source.node_id,
                ),
            )

    def test_coalesce_tokens_with_step_in_pipeline(self) -> None:
        """Coalesce stores step_in_pipeline in tokens table."""
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        source = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
        )
        row, parent = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=source.node_id,
            row_index=0,
            data={},
            source_row_index=0,
            ingest_sequence=0,
        )
        children, _fork_group_id = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=parent.token_id, run_id=run.run_id),
            row_id=row.row_id,
            branches=["a", "b"],
            member_token=leader_coordination_token(factory, run.run_id).membership,
            work_item=claim_test_work_item(
                factory,
                member_token=leader_coordination_token(factory, run.run_id).membership,
                token_id=parent.token_id,
                node_id=source.node_id,
            ),
            step_in_pipeline=1,
        )

        # Coalesce with step_in_pipeline
        merged = factory.data_flow.coalesce_tokens(
            coalesce_node_id="merge",
            parent_refs=[TokenRef(token_id=c.token_id, run_id=run.run_id) for c in children],
            row_id=row.row_id,
            merged_payload={"merged": True},
            step_in_pipeline=3,
            merged_contract=_MINIMAL_CONTRACT,
            coordination_token=leader_coordination_token(factory, run.run_id),
        )

        # Verify step_in_pipeline is stored
        assert merged.step_in_pipeline == 3

        # Verify retrieval via get_token
        retrieved = factory.query.get_token(merged.token_id)
        assert retrieved is not None
        assert retrieved.step_in_pipeline == 3


class TestExpandToken:
    """Tests for expand_token (deaggregation audit trail)."""

    def test_expand_token_creates_children_with_parent_relationship(self) -> None:
        """expand_token creates child tokens linked to parent via token_parents."""
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())

        # Setup: create run, node, row, and parent token
        run = factory.run_lifecycle.begin_run(config={"test": True}, canonical_version="1.0")
        node = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="json_explode",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0.0",
            config={},
            determinism=Determinism.DETERMINISTIC,
            schema_config=DYNAMIC_SCHEMA,
        )
        row, parent_token = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=node.node_id,
            row_index=0,
            data={"items": [1, 2, 3]},
            source_row_index=0,
            ingest_sequence=0,
        )

        # Act: expand parent into 3 children
        children, _expand_group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=parent_token.token_id, run_id=run.run_id),
            row_id=row.row_id,
            child_payloads=[{"item": 1}, {"item": 2}, {"item": 3}],
            step_in_pipeline=2,
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, run.run_id).membership,
        )

        # Assert: 3 children created
        assert len(children) == 3

        # All children share same row_id (same source row)
        for child in children:
            assert child.row_id == row.row_id
            assert child.token_id != parent_token.token_id

        # All children share same expand_group_id
        expand_group_ids = {path_expand_group_id(c.lineage_path) for c in children}
        assert len(expand_group_ids) == 1
        assert None not in expand_group_ids

        # Verify parent relationships recorded
        for i, child in enumerate(children):
            parents = factory.query.get_token_parents(child.token_id)
            assert len(parents) == 1
            assert parents[0].parent_token_id == parent_token.token_id
            assert parents[0].ordinal == i

    def test_expand_token_with_zero_count_raises(self) -> None:
        """expand_token raises ValueError for count=0."""
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())

        run = factory.run_lifecycle.begin_run(config={}, canonical_version="1.0")
        node = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="csv",
            node_type=NodeType.SOURCE,
            plugin_version="1.0.0",
            config={},
            determinism=Determinism.IO_READ,
            schema_config=DYNAMIC_SCHEMA,
        )
        row, token = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=node.node_id,
            row_index=0,
            data={},
            source_row_index=0,
            ingest_sequence=0,
        )

        with pytest.raises(ValueError, match="at least 1"):
            factory.data_flow.expand_token(
                parent_ref=TokenRef(token_id=token.token_id, run_id=run.run_id),
                row_id=row.row_id,
                child_payloads=[],
                step_in_pipeline=1,
                output_contract=_MINIMAL_CONTRACT,
                member_token=leader_coordination_token(factory, run.run_id).membership,
            )

    def test_expand_token_stores_step_in_pipeline(self) -> None:
        """expand_token stores step_in_pipeline on child tokens."""
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())

        run = factory.run_lifecycle.begin_run(config={}, canonical_version="1.0")
        node = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="explode",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0.0",
            config={},
            determinism=Determinism.DETERMINISTIC,
            schema_config=DYNAMIC_SCHEMA,
        )
        row, parent = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=node.node_id,
            row_index=0,
            data={"list": [1, 2]},
            source_row_index=0,
            ingest_sequence=0,
        )

        children, _expand_group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=parent.token_id, run_id=run.run_id),
            row_id=row.row_id,
            child_payloads=[{"item": 1}, {"item": 2}],
            step_in_pipeline=5,
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, run.run_id).membership,
        )

        # Verify step_in_pipeline stored
        for child in children:
            assert child.step_in_pipeline == 5
            # Verify retrieval via get_token
            retrieved = factory.query.get_token(child.token_id)
            assert retrieved is not None
            assert retrieved.step_in_pipeline == 5

    def test_expand_token_with_single_child(self) -> None:
        """expand_token works with count=1."""
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())

        run = factory.run_lifecycle.begin_run(config={}, canonical_version="1.0")
        node = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="singleton",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0.0",
            config={},
            determinism=Determinism.DETERMINISTIC,
            schema_config=DYNAMIC_SCHEMA,
        )
        row, parent = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=node.node_id,
            row_index=0,
            data={},
            source_row_index=0,
            ingest_sequence=0,
        )

        children, expand_group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=parent.token_id, run_id=run.run_id),
            row_id=row.row_id,
            child_payloads=[{"item": 1}],
            step_in_pipeline=1,
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, run.run_id).membership,
        )

        assert len(children) == 1
        assert path_expand_group_id(children[0].lineage_path) is not None
        assert path_expand_group_id(children[0].lineage_path) == expand_group_id

        parents = factory.query.get_token_parents(children[0].token_id)
        assert len(parents) == 1
        assert parents[0].parent_token_id == parent.token_id
        assert parents[0].ordinal == 0

    def test_expand_token_preserves_expand_group_id_through_retrieval(self) -> None:
        """expand_group_id is preserved when retrieving tokens via get_token."""
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())

        run = factory.run_lifecycle.begin_run(config={}, canonical_version="1.0")
        node = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="explode",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0.0",
            config={},
            determinism=Determinism.DETERMINISTIC,
            schema_config=DYNAMIC_SCHEMA,
        )
        row, parent = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=node.node_id,
            row_index=0,
            data={},
            source_row_index=0,
            ingest_sequence=0,
        )

        children, _expand_group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=parent.token_id, run_id=run.run_id),
            row_id=row.row_id,
            child_payloads=[{"item": 1}, {"item": 2}],
            step_in_pipeline=3,
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, run.run_id).membership,
        )

        # Retrieve each child and verify expand_group_id matches
        for child in children:
            retrieved = factory.query.get_token(child.token_id)
            assert retrieved is not None
            assert path_expand_group_id(retrieved.lineage_path) == path_expand_group_id(child.lineage_path)


class TestAtomicTokenOperations:
    """Tests verifying atomic behavior of fork_token, coalesce_tokens, and expand_token.

    These operations atomically create children AND record parent outcomes
    in a single transaction to eliminate crash windows.
    """

    def test_fork_token_records_parent_forked_outcome(self) -> None:
        """fork_token atomically records FORKED outcome on parent token.

        This is critical for crash recovery - if children are created but
        the parent outcome isn't recorded, recovery can't identify the fork.
        """

        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        source = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
        )
        row, parent_token = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=source.node_id,
            row_index=0,
            data={},
            source_row_index=0,
            ingest_sequence=0,
        )

        # Fork to two branches
        _children, fork_group_id = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=parent_token.token_id, run_id=run.run_id),
            row_id=row.row_id,
            branches=["stats", "classifier"],
            member_token=leader_coordination_token(factory, run.run_id).membership,
            work_item=claim_test_work_item(
                factory,
                member_token=leader_coordination_token(factory, run.run_id).membership,
                token_id=parent_token.token_id,
                node_id=source.node_id,
            ),
        )

        # Verify parent has FORKED outcome recorded atomically
        outcome = factory.data_flow.get_token_outcome(parent_token.token_id)
        assert outcome is not None, "Parent token should have FORKED outcome"
        assert outcome.outcome == TerminalOutcome.TRANSIENT
        assert outcome.path == TerminalPath.FORK_PARENT
        assert outcome.completed is True

        # D2 flip: the fork_group_id roster of record moved off the outcome
        # row onto group_records + the children's own lineage_path frames,
        # written in the SAME transaction as the outcome above.
        group_records = {gr["group_id"]: gr for gr in factory.data_flow.get_group_records_for_run(run.run_id)}
        assert group_records[fork_group_id]["kind"] == "fork"
        assert group_records[fork_group_id]["opener_token_id"] == parent_token.token_id
        assert group_records[fork_group_id]["member_count"] == 2

    def test_fork_token_stores_expected_branches_contract(self) -> None:
        """fork_token records the branch count in group_records.member_count for contract validation."""
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        source = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
        )
        row, parent_token = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=source.node_id,
            row_index=0,
            data={},
            source_row_index=0,
            ingest_sequence=0,
        )

        # Fork to three branches
        children, fork_group_id = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=parent_token.token_id, run_id=run.run_id),
            row_id=row.row_id,
            branches=["alpha", "beta", "gamma"],
            member_token=leader_coordination_token(factory, run.run_id).membership,
            work_item=claim_test_work_item(
                factory,
                member_token=leader_coordination_token(factory, run.run_id).membership,
                token_id=parent_token.token_id,
                node_id=source.node_id,
            ),
        )

        # D2 flip: expected_branches_json is retired from token_outcomes; the
        # branch-count contract now lives in group_records.member_count, and
        # the branch NAMES live in each child's own innermost FORK frame.
        group_records = {gr["group_id"]: gr for gr in factory.data_flow.get_group_records_for_run(run.run_id)}
        assert group_records[fork_group_id]["member_count"] == 3
        assert [path_branch_name(c.lineage_path) for c in children] == ["alpha", "beta", "gamma"]

    def test_expand_token_records_parent_expanded_outcome(self) -> None:
        """expand_token atomically records EXPANDED outcome on parent token.

        By default, expand_token records the parent EXPANDED outcome in the
        same transaction as creating children, eliminating the crash window.
        """

        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        node = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="explode",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            determinism=Determinism.DETERMINISTIC,
            schema_config=DYNAMIC_SCHEMA,
        )
        row, parent_token = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=node.node_id,
            row_index=0,
            data={},
            source_row_index=0,
            ingest_sequence=0,
        )

        # Expand to 3 children (default: record_parent_outcome=True)
        _children, expand_group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=parent_token.token_id, run_id=run.run_id),
            row_id=row.row_id,
            child_payloads=[{"item": 1}, {"item": 2}, {"item": 3}],
            step_in_pipeline=2,
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, run.run_id).membership,
        )

        # Verify parent has EXPANDED outcome recorded atomically
        outcome = factory.data_flow.get_token_outcome(parent_token.token_id)
        assert outcome is not None, "Parent token should have EXPANDED outcome"
        assert outcome.outcome == TerminalOutcome.TRANSIENT
        assert outcome.path == TerminalPath.EXPAND_PARENT
        assert outcome.completed is True

        # D2 flip: the expand_group_id roster of record moved off the outcome
        # row onto group_records, written in the SAME transaction as the
        # outcome above.
        group_records = {gr["group_id"]: gr for gr in factory.data_flow.get_group_records_for_run(run.run_id)}
        assert group_records[expand_group_id]["kind"] == "expand"
        assert group_records[expand_group_id]["opener_token_id"] == parent_token.token_id
        assert group_records[expand_group_id]["member_count"] == 3

    def test_expand_token_stores_expected_count_contract(self) -> None:
        """expand_token records the child count in group_records.member_count for contract validation."""
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        node = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="explode",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            determinism=Determinism.DETERMINISTIC,
            schema_config=DYNAMIC_SCHEMA,
        )
        row, parent_token = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=node.node_id,
            row_index=0,
            data={},
            source_row_index=0,
            ingest_sequence=0,
        )

        # Expand to 5 children
        _children, expand_group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=parent_token.token_id, run_id=run.run_id),
            row_id=row.row_id,
            child_payloads=[{"item": i} for i in range(5)],
            step_in_pipeline=2,
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, run.run_id).membership,
        )

        # D2 flip: expected_branches_json is retired from token_outcomes; the
        # expected-count contract now lives in group_records.member_count.
        group_records = {gr["group_id"]: gr for gr in factory.data_flow.get_group_records_for_run(run.run_id)}
        assert group_records[expand_group_id]["member_count"] == 5

    def test_coalesce_tokens_atomically_creates_merged_token_and_parent_links(self) -> None:
        """coalesce_tokens atomically creates merged token + parent links in one transaction.

        Unlike fork_token and expand_token, coalesce_tokens does NOT record
        COALESCED outcomes on parent tokens — that responsibility belongs to
        the engine's CoalesceExecutor. The atomicity contract here covers:
        (1) merged token creation with join_group_id, and
        (2) parent-link records in token_parents table.
        """
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        source = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
        )
        row, parent = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=source.node_id,
            row_index=0,
            data={},
            source_row_index=0,
            ingest_sequence=0,
        )
        children, _fork_group_id = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=parent.token_id, run_id=run.run_id),
            row_id=row.row_id,
            branches=["a", "b"],
            member_token=leader_coordination_token(factory, run.run_id).membership,
            work_item=claim_test_work_item(
                factory,
                member_token=leader_coordination_token(factory, run.run_id).membership,
                token_id=parent.token_id,
                node_id=source.node_id,
            ),
        )

        # Coalesce the two fork children
        merged = factory.data_flow.coalesce_tokens(
            coalesce_node_id="merge",
            step_in_pipeline=1,
            parent_refs=[TokenRef(token_id=c.token_id, run_id=run.run_id) for c in children],
            row_id=row.row_id,
            merged_payload={"merged": True},
            merged_contract=_MINIMAL_CONTRACT,
            coordination_token=leader_coordination_token(factory, run.run_id),
        )

        # Verify merged token has join_group_id
        assert merged.join_group_id is not None
        assert merged.row_id == row.row_id

        # Verify parent links created atomically with merged token
        parents = factory.query.get_token_parents(merged.token_id)
        assert len(parents) == 2
        parent_ids = {p.parent_token_id for p in parents}
        assert parent_ids == {c.token_id for c in children}

    def test_coalesce_then_record_parent_outcomes_full_lifecycle(self) -> None:
        """Full coalesce lifecycle: create merged token, then record parent COALESCED outcomes.

        This mirrors the real engine flow where CoalesceExecutor calls
        coalesce_tokens first, then record_token_outcome for each parent.
        """

        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        source = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
        )
        row, parent = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=source.node_id,
            row_index=0,
            data={},
            source_row_index=0,
            ingest_sequence=0,
        )
        children, _fork_group_id = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=parent.token_id, run_id=run.run_id),
            row_id=row.row_id,
            branches=["a", "b"],
            member_token=leader_coordination_token(factory, run.run_id).membership,
            work_item=claim_test_work_item(
                factory,
                member_token=leader_coordination_token(factory, run.run_id).membership,
                token_id=parent.token_id,
                node_id=source.node_id,
            ),
        )

        # Step 1: Coalesce creates merged token + parent links
        merged = factory.data_flow.coalesce_tokens(
            coalesce_node_id="merge",
            step_in_pipeline=1,
            parent_refs=[TokenRef(token_id=c.token_id, run_id=run.run_id) for c in children],
            row_id=row.row_id,
            merged_payload={"merged": True},
            merged_contract=_MINIMAL_CONTRACT,
            coordination_token=leader_coordination_token(factory, run.run_id),
        )

        # Step 2: Record COALESCED outcomes on each parent (as CoalesceExecutor does)
        # D2 flip: join_group_id is retired from token_outcomes — the (SUCCESS,
        # COALESCED) pair forbids every discriminator field. join_group_id is
        # the merged TOKEN's own column (ruling 20), not a per-parent outcome field.
        assert merged.join_group_id is not None
        for child in children:
            factory.data_flow.record_token_outcome_leader(
                coordination_token=leader_coordination_token(factory, run.run_id),
                ref=TokenRef(token_id=child.token_id, run_id=run.run_id),
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.COALESCED,
            )

        # Verify each parent has a COALESCED outcome
        for child in children:
            outcome = factory.data_flow.get_token_outcome(child.token_id)
            assert outcome is not None, f"Parent {child.token_id} should have COALESCED outcome"
            assert outcome.outcome == TerminalOutcome.SUCCESS
            assert outcome.path == TerminalPath.COALESCED
            assert outcome.sink_name is None
            assert outcome.completed is True

    def test_coalesce_tokens_creates_parent_links(self) -> None:
        """coalesce_tokens records parent-child relationships in token_parents table.

        The merged token must have entries in token_parents linking back to
        each parent token with correct ordinals, enabling lineage traversal.
        """
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        source = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
        )
        row, parent = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=source.node_id,
            row_index=0,
            data={},
            source_row_index=0,
            ingest_sequence=0,
        )
        children, _fork_group_id = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=parent.token_id, run_id=run.run_id),
            row_id=row.row_id,
            branches=["x", "y", "z"],
            member_token=leader_coordination_token(factory, run.run_id).membership,
            work_item=claim_test_work_item(
                factory,
                member_token=leader_coordination_token(factory, run.run_id).membership,
                token_id=parent.token_id,
                node_id=source.node_id,
            ),
        )

        # Coalesce all three fork children
        merged = factory.data_flow.coalesce_tokens(
            coalesce_node_id="merge",
            step_in_pipeline=1,
            parent_refs=[TokenRef(token_id=c.token_id, run_id=run.run_id) for c in children],
            row_id=row.row_id,
            merged_payload={"merged": True},
            merged_contract=_MINIMAL_CONTRACT,
            coordination_token=leader_coordination_token(factory, run.run_id),
        )

        # Verify token_parents entries
        parents = factory.query.get_token_parents(merged.token_id)
        assert len(parents) == 3, f"Expected 3 parent links, got {len(parents)}"

        # Verify ordinals are sequential and parent IDs match
        parent_ids = [p.parent_token_id for p in sorted(parents, key=lambda p: p.ordinal)]
        expected_ids = [c.token_id for c in children]
        assert parent_ids == expected_ids

        ordinals = sorted(p.ordinal for p in parents)
        assert ordinals == [0, 1, 2]

    def test_coalesce_tokens_stores_join_group_id_on_merged_token(self) -> None:
        """coalesce_tokens stores join_group_id on the merged token for lineage queries."""
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        source = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="source",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            schema_config=DYNAMIC_SCHEMA,
        )
        row, parent = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=source.node_id,
            row_index=0,
            data={},
            source_row_index=0,
            ingest_sequence=0,
        )
        children, _fork_group_id = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=parent.token_id, run_id=run.run_id),
            row_id=row.row_id,
            branches=["a", "b"],
            member_token=leader_coordination_token(factory, run.run_id).membership,
            work_item=claim_test_work_item(
                factory,
                member_token=leader_coordination_token(factory, run.run_id).membership,
                token_id=parent.token_id,
                node_id=source.node_id,
            ),
        )

        merged = factory.data_flow.coalesce_tokens(
            coalesce_node_id="merge",
            step_in_pipeline=1,
            parent_refs=[TokenRef(token_id=c.token_id, run_id=run.run_id) for c in children],
            row_id=row.row_id,
            merged_payload={"merged": True},
            merged_contract=_MINIMAL_CONTRACT,
            coordination_token=leader_coordination_token(factory, run.run_id),
        )

        # join_group_id must be set on the merged token itself
        assert merged.join_group_id is not None

        # Verify it survives DB roundtrip
        retrieved = factory.query.get_token(merged.token_id)
        assert retrieved is not None
        assert retrieved.join_group_id == merged.join_group_id

    def test_expand_token_records_batch_parent_outcome_atomically(self) -> None:
        """Batch expansion cannot create children without consuming its parent."""
        db = LandscapeDB.in_memory()
        factory = RecorderFactory(db, payload_store=MockPayloadStore())
        run = factory.run_lifecycle.begin_run(config={}, canonical_version="v1")
        node = factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, run.run_id),
            plugin_name="aggregator",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0",
            config={},
            determinism=Determinism.DETERMINISTIC,
            schema_config=DYNAMIC_SCHEMA,
        )
        row, parent_token = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, run.run_id),
            source_node_id=node.node_id,
            row_index=0,
            data={},
            source_row_index=0,
            ingest_sequence=0,
        )
        batch = factory.execution.create_batch(
            coordination_token=leader_coordination_token(factory, run.run_id),
            aggregation_node_id=node.node_id,
            batch_id="batch-expand",
        )
        with fenced_leader_transaction(
            db.engine, token=leader_coordination_token(factory, run.run_id), window_seconds=300, verb="test_batch_parent"
        ) as conn:
            add_batch_member_guarded(conn, batch_id=batch.batch_id, token_id=parent_token.token_id, ordinal=0, expected_run_id=run.run_id)

        # The batch-specific terminal path is recorded in the same transaction
        # as the expanded children.
        children, _expand_group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=parent_token.token_id, run_id=run.run_id),
            row_id=row.row_id,
            child_payloads=[{"item": 1}, {"item": 2}],
            step_in_pipeline=2,
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, run.run_id).membership,
            parent_path=TerminalPath.BATCH_CONSUMED,
            parent_batch_id=batch.batch_id,
        )

        # Children should be created
        assert len(children) == 2

        outcome = factory.data_flow.get_token_outcome(parent_token.token_id)
        assert outcome is not None
        assert outcome.outcome == TerminalOutcome.TRANSIENT
        assert outcome.path == TerminalPath.BATCH_CONSUMED
        assert outcome.batch_id == batch.batch_id
