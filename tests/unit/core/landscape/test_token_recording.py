from __future__ import annotations

from collections.abc import Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from sqlalchemy import event, func, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError

from elspeth.contracts import AggregationParentDisposition, NodeStateStatus, NodeType, TerminalOutcome, TerminalPath
from elspeth.contracts.audit import TokenRef
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
from elspeth.contracts.enums import FrameKind
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.identity import LineageFrame, path_branch_name, path_expand_group_id, path_fork_group_id
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.contracts.schema import SchemaConfig
from elspeth.contracts.schema_contract import SchemaContract
from elspeth.core.landscape import LandscapeDB, explain, run_coordination_repository
from elspeth.core.landscape.data_flow.tokens import _TokenEnvelope
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution.batches import add_batch_member_guarded
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import (
    batches_table,
    coalesce_effects_table,
    group_records_table,
    node_states_table,
    token_lineage_frames_table,
    token_outcomes_table,
    token_parents_table,
    token_work_items_table,
    tokens_table,
)
from elspeth.testing import make_row
from tests.fixtures.audit_hashing import fake_error_hash, fake_sha256
from tests.fixtures.landscape import (
    claim_test_work_item,
    leader_coordination_token,
    make_factory,
    make_landscape_db,
    make_recorder_with_run,
    register_test_node,
)
from tests.fixtures.merged_row import fork_for_merge, record_merge

_DYNAMIC_SCHEMA = SchemaConfig.from_dict({"mode": "observed"})

# Minimal contract for tests that only care about token lifecycle, not contract content.
# SchemaContract.from_checkpoint validates the hash — this round-trips correctly.
_MINIMAL_CONTRACT = SchemaContract(mode="OBSERVED", fields=(), locked=True)


def _setup(*, run_id: str = "run-1") -> tuple[LandscapeDB, RecorderFactory]:
    setup = make_recorder_with_run(run_id=run_id, source_node_id="source-0", source_plugin_name="csv")
    register_test_node(setup.data_flow, setup.run_id, "agg-0", node_type=NodeType.AGGREGATION, plugin_name="count_agg")
    return setup.db, setup.factory


def _make_batch(factory: RecorderFactory, *, run_id: str = "run-1", batch_id: str = "batch-1") -> str:
    """Helper to create a batch and return its batch_id."""
    batch = factory.execution.create_batch(
        coordination_token=leader_coordination_token(factory, run_id),
        aggregation_node_id="agg-0",
        batch_id=batch_id,
    )
    return batch.batch_id


def _make_row(factory: RecorderFactory, *, run_id: str = "run-1", row_index: int = 0):
    """Helper to create a row and its initial token."""
    return factory.data_flow.create_row_with_token(
        coordination_token=leader_coordination_token(factory, run_id),
        source_node_id="source-0",
        row_index=row_index,
        data={"col": f"value-{row_index}"},
        source_row_index=row_index,
        ingest_sequence=row_index,
    )


def _add_batch_member(factory: RecorderFactory, batch_id: str, token_id: str, ordinal: int) -> None:
    authority = leader_coordination_token(factory, "run-1")
    with fenced_leader_transaction(
        factory.data_flow._db.engine,
        token=authority,
        window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
        verb="test_add_batch_member",
    ) as conn:
        add_batch_member_guarded(conn, batch_id=batch_id, token_id=token_id, ordinal=ordinal, expected_run_id=authority.run_id)


def _record_completed_sink_state_with_artifact(
    factory: RecorderFactory,
    *,
    run_id: str,
    token_id: str,
    sink_node_id: str = "sink-0",
) -> str:
    """Create the I1c node-state and artifact witnesses for failsink fallback."""
    register_test_node(
        factory.data_flow,
        run_id,
        sink_node_id,
        node_type=NodeType.SINK,
        plugin_name="failsink",
    )
    state = factory.execution.begin_node_state(
        token_id=token_id,
        node_id=sink_node_id,
        member_token=leader_coordination_token(factory, run_id).membership,
        step_index=0,
        input_data={},
    )
    factory.execution.complete_node_state(
        member_token=leader_coordination_token(factory, run_id).membership,
        state_id=state.state_id,
        status=NodeStateStatus.COMPLETED,
        output_data={"written": True},
        duration_ms=1.0,
    )
    with fenced_leader_transaction(
        factory.data_flow._db.engine,
        token=leader_coordination_token(factory, run_id),
        window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
        verb="test_register_artifact",
    ) as conn:
        artifact = factory.execution.artifacts.register_artifact(
            run_id=run_id,
            state_id=state.state_id,
            sink_node_id=sink_node_id,
            artifact_type="test",
            path=f"memory://unit/{token_id}",
            content_hash="deadbeef" * 8,
            size_bytes=0,
            conn=conn,
        )
    return artifact.artifact_id


class TestCreateRow:
    """Row properties of the atomic DataFlowRepository.create_row_with_token."""

    def test_creates_row_with_generated_id(self):
        _db, factory = _setup()
        row = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-1"),
            source_node_id="source-0",
            row_index=0,
            data={"name": "Alice"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        assert row.row_id is not None
        assert row.run_id == "run-1"
        assert row.source_node_id == "source-0"
        assert row.row_index == 0

    def test_creates_row_with_explicit_id(self):
        _db, factory = _setup()
        row = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-1"),
            source_node_id="source-0",
            row_index=0,
            data={"name": "Alice"},
            row_id="custom-row-id",
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        assert row.row_id == "custom-row-id"

    def test_stores_source_data_hash(self):
        _db, factory = _setup()
        row = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-1"),
            source_node_id="source-0",
            row_index=0,
            data={"name": "Alice"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        assert row.source_data_hash is not None
        assert len(row.source_data_hash) > 0

    def test_deterministic_hash_for_same_data(self):
        _db, factory = _setup()
        row_a = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-1"),
            source_node_id="source-0",
            row_index=0,
            data={"name": "Alice"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        row_b = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-1"),
            source_node_id="source-0",
            row_index=1,
            data={"name": "Alice"},
            source_row_index=1,
            ingest_sequence=1,
        )[0]
        assert row_a.source_data_hash == row_b.source_data_hash

    def test_different_hash_for_different_data(self):
        _db, factory = _setup()
        row_a = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-1"),
            source_node_id="source-0",
            row_index=0,
            data={"name": "Alice"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        row_b = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-1"),
            source_node_id="source-0",
            row_index=1,
            data={"name": "Bob"},
            source_row_index=1,
            ingest_sequence=1,
        )[0]
        assert row_a.source_data_hash != row_b.source_data_hash

    def test_roundtrip_via_get_row(self):
        _db, factory = _setup()
        row = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-1"),
            source_node_id="source-0",
            row_index=0,
            data={"name": "Alice"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        fetched = factory.query.get_row(row.row_id)
        assert fetched is not None
        assert fetched.row_id == row.row_id
        assert fetched.run_id == row.run_id
        assert fetched.source_node_id == row.source_node_id
        assert fetched.row_index == row.row_index
        assert fetched.source_data_hash == row.source_data_hash

    def test_created_at_is_set(self):
        _db, factory = _setup()
        row = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-1"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "val"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        assert row.created_at is not None

    def test_multiple_rows_get_unique_ids(self):
        _db, factory = _setup()
        rows = [
            factory.data_flow.create_row_with_token(
                coordination_token=leader_coordination_token(factory, "run-1"),
                source_node_id="source-0",
                row_index=i,
                data={"i": i},
                source_row_index=i,
                ingest_sequence=i,
            )[0]
            for i in range(5)
        ]
        row_ids = [r.row_id for r in rows]
        assert len(set(row_ids)) == 5


class TestCreateToken:
    """Tests for DataFlowRepository.create_token."""

    def test_creates_token_with_generated_id(self):
        _db, factory = _setup()
        row = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-1"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "val"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        token = factory.data_flow.create_token(row.row_id, coordination_token=leader_coordination_token(factory, row.run_id))
        assert token.token_id is not None
        assert token.row_id == row.row_id

    def test_creates_token_with_explicit_id(self):
        _db, factory = _setup()
        row = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-1"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "val"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        token = factory.data_flow.create_token(
            row.row_id, token_id="custom-token-id", coordination_token=leader_coordination_token(factory, row.run_id)
        )
        assert token.token_id == "custom-token-id"

    def test_rejects_empty_string_join_group_id(self):
        """join_group_id must be None or a non-empty string (ruling 20: a merge-event
        carrier, not a lineage-path frame — so it has no LineageFrame constructor to
        catch an empty value on its behalf; create_token is the only write path)."""
        _db, factory = _setup()
        row = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-1"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "val"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        with pytest.raises(AuditIntegrityError, match="join_group_id must be None or non-empty"):
            factory.data_flow.create_token(row.row_id, join_group_id="", coordination_token=leader_coordination_token(factory, row.run_id))

    def test_creates_token_with_branch_name(self):
        _db, factory = _setup()
        row = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-1"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "val"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        token = factory.data_flow.create_token(
            row.row_id,
            lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-1", member_key="path-a"),),
            coordination_token=leader_coordination_token(factory, row.run_id),
        )
        assert path_branch_name(token.lineage_path) == "path-a"
        assert path_fork_group_id(token.lineage_path) == "fg-1"

    def test_creates_token_with_fork_group_id(self):
        _db, factory = _setup()
        row = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-1"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "val"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        token = factory.data_flow.create_token(
            row.row_id,
            lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-1", member_key="b"),),
            coordination_token=leader_coordination_token(factory, row.run_id),
        )
        assert path_fork_group_id(token.lineage_path) == "fg-1"

    def test_creates_token_with_join_group_id(self):
        db, factory = _setup()
        _, root = _make_row(factory)
        token = record_merge(factory, fork_for_merge(factory, root), make_row({"col": "value-0"}))
        effect = coalesce_effects_table.c
        with db.connection() as conn:
            recorded = conn.execute(select(effect.result_join_group_id).where(effect.result_token_id == token.token_id)).scalar_one()
        assert token.join_group_id == recorded

    def test_created_at_is_set(self):
        _db, factory = _setup()
        row = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-1"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "val"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        token = factory.data_flow.create_token(row.row_id, coordination_token=leader_coordination_token(factory, row.run_id))
        assert token.created_at is not None

    def test_multiple_tokens_for_same_row(self):
        _db, factory = _setup()
        row = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-1"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "val"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        tokens = [
            factory.data_flow.create_token(row.row_id, coordination_token=leader_coordination_token(factory, row.run_id)) for _ in range(3)
        ]
        token_ids = [t.token_id for t in tokens]
        assert len(set(token_ids)) == 3
        assert all(t.row_id == row.row_id for t in tokens)


class TestForkToken:
    """Tests for DataFlowRepository.fork_token."""

    def test_creates_children_for_each_branch(self):
        _db, factory = _setup()
        row, token = _make_row(factory)
        children, _fork_group_id = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            branches=["path-a", "path-b", "path-c"],
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        assert len(children) == 3
        branch_names = [path_branch_name(c.lineage_path) for c in children]
        assert "path-a" in branch_names
        assert "path-b" in branch_names
        assert "path-c" in branch_names

    def test_children_share_fork_group_id(self):
        _db, factory = _setup()
        row, token = _make_row(factory)
        children, fork_group_id = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            branches=["path-a", "path-b"],
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        assert fork_group_id is not None
        assert all(path_fork_group_id(c.lineage_path) == fork_group_id for c in children)

    def test_children_linked_to_same_row(self):
        _db, factory = _setup()
        row, token = _make_row(factory)
        children, _fg = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            branches=["path-a", "path-b"],
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        assert all(c.row_id == row.row_id for c in children)

    def test_records_parent_forked_outcome(self):
        _db, factory = _setup()
        row, token = _make_row(factory)
        _children, fork_group_id = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            branches=["path-a", "path-b"],
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        outcome = factory.data_flow.get_token_outcome(token.token_id)
        assert outcome is not None
        assert outcome.outcome == TerminalOutcome.TRANSIENT
        assert outcome.path == TerminalPath.FORK_PARENT
        assert outcome.completed is True
        # fork_group_id retired from token_outcomes (D2): the roster of record
        # is the children's persisted FORK frames, asserted via fork_group_id
        # itself (the second fork_token return value) plus the exact-replay
        # frame-equality tests in TestForkToken.
        assert fork_group_id is not None

    def test_empty_branches_raises_value_error(self):
        _db, factory = _setup()
        row, token = _make_row(factory)
        with pytest.raises(ValueError):
            factory.data_flow.fork_token(
                parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
                row_id=row.row_id,
                branches=[],
                member_token=leader_coordination_token(factory, "run-1").membership,
                work_item=claim_test_work_item(
                    factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
                ),
            )

    def test_children_have_unique_token_ids(self):
        _db, factory = _setup()
        row, token = _make_row(factory)
        children, _fg = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            branches=["path-a", "path-b", "path-c"],
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        token_ids = [c.token_id for c in children]
        assert len(set(token_ids)) == 3

    def test_fork_with_step_in_pipeline(self):
        _db, factory = _setup()
        row, token = _make_row(factory)
        children, _fg = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            branches=["path-a", "path-b"],
            step_in_pipeline=3,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        assert all(c.step_in_pipeline == 3 for c in children)

    def test_exact_replay_returns_existing_children_without_reminting(self):
        db, factory = _setup()
        row, token = _make_row(factory)
        first_children, first_group = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            branches=["path-a", "path-b"],
            step_in_pipeline=3,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )

        replayed_children, replayed_group = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            branches=["path-a", "path-b"],
            step_in_pipeline=3,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )

        assert replayed_group == first_group
        assert [child.token_id for child in replayed_children] == [child.token_id for child in first_children]

        parent_path = factory.data_flow.load_lineage_paths("run-1", [token.token_id])[token.token_id]
        child_paths = factory.data_flow.load_lineage_paths("run-1", [child.token_id for child in first_children])
        for child, branch in zip(first_children, ["path-a", "path-b"], strict=True):
            assert child_paths[child.token_id] == (
                *parent_path,
                LineageFrame(kind=FrameKind.FORK, group_id=first_group, member_key=branch),
            )
        with db.connection() as conn:
            assert len(conn.execute(select(token_parents_table).where(token_parents_table.c.parent_token_id == token.token_id)).all()) == 2
            assert len(conn.execute(select(token_outcomes_table).where(token_outcomes_table.c.token_id == token.token_id)).all()) == 1

    def test_incompatible_replay_refuses_without_mutation(self):
        db, factory = _setup()
        row, token = _make_row(factory)
        first_children, first_group = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            branches=["path-a", "path-b"],
            step_in_pipeline=3,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )

        with pytest.raises(AuditIntegrityError, match="divergent fork replay"):
            factory.data_flow.fork_token(
                parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
                row_id=row.row_id,
                branches=["path-b", "path-a"],
                step_in_pipeline=3,
                member_token=leader_coordination_token(factory, "run-1").membership,
                work_item=claim_test_work_item(
                    factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
                ),
            )

        parent_path = factory.data_flow.load_lineage_paths("run-1", [token.token_id])[token.token_id]
        child_paths = factory.data_flow.load_lineage_paths("run-1", [child.token_id for child in first_children])
        for child, branch in zip(first_children, ["path-a", "path-b"], strict=True):
            assert child_paths[child.token_id] == (
                *parent_path,
                LineageFrame(kind=FrameKind.FORK, group_id=first_group, member_key=branch),
            )
        with db.connection() as conn:
            assert len(conn.execute(select(token_outcomes_table).where(token_outcomes_table.c.token_id == token.token_id)).all()) == 1


def _make_coalesce_parents(factory: RecorderFactory, row_id: str, branches: list[str], *, run_id: str = "run-1"):
    """Sibling parents sharing one FORK lineage frame, minted by the REAL
    fork_token writer — coalesce_tokens' durable strict truncation requires
    a shared FORK frame to close (spec rulings 24/28) AND reads the written
    release fact for every frame it walks (META-38: a crafted frame with no
    group_records row fails closed); never weaken the closer to accommodate
    a fixture that models something a real fork never produces.
    """
    parent = factory.data_flow.create_token(row_id, coordination_token=leader_coordination_token(factory, run_id))
    children, _fork_group_id = factory.data_flow.fork_token(
        parent_ref=TokenRef(token_id=parent.token_id, run_id=run_id),
        row_id=row_id,
        branches=branches,
        member_token=leader_coordination_token(factory, run_id).membership,
        work_item=claim_test_work_item(
            factory, member_token=leader_coordination_token(factory, run_id).membership, token_id=parent.token_id, node_id=None
        ),
    )
    return children


class TestCoalesceTokens:
    """Tests for DataFlowRepository.coalesce_tokens."""

    @pytest.mark.parametrize("direct", [False, True])
    @pytest.mark.parametrize("node_id", ["omit", None, "", 1])
    def test_merge_requires_node_before_preparation(self, direct: bool, node_id: object) -> None:
        db, factory = _setup()
        with db:
            row, root = _make_row(factory)
            parents = fork_for_merge(factory, root)
            writer = factory.data_flow.tokens if direct else factory.data_flow
            args = {} if node_id == "omit" else {"coalesce_node_id": node_id}
            with (
                patch.object(_TokenEnvelope, "encode", wraps=_TokenEnvelope.encode) as encode,
                pytest.raises(TypeError if node_id == "omit" else AuditIntegrityError, match="coalesce_node_id"),
            ):
                writer.coalesce_tokens(
                    [TokenRef(p.token_id, "run-1") for p in parents],
                    row.row_id,
                    {"merged": True},
                    step_in_pipeline=1,
                    merged_contract=_MINIMAL_CONTRACT,
                    coordination_token=leader_coordination_token(factory, "run-1"),
                    **args,
                )
            encode.assert_not_called()

    @pytest.mark.parametrize("direct", [False, True])
    @pytest.mark.parametrize("step", ["omit", None, True, -1, 1.5, 1])
    def test_merge_requires_step_before_preparation(self, direct: bool, step: object) -> None:
        db, factory = _setup()
        with db:
            row, root = _make_row(factory)
            parents = fork_for_merge(factory, root)
            register_test_node(factory.data_flow, "run-1", "merge", node_type=NodeType.COALESCE, plugin_name="coalesce:merge", sequence=1)
            writer = factory.data_flow.tokens if direct else factory.data_flow
            args = {
                "parent_refs": [TokenRef(p.token_id, "run-1") for p in parents],
                "row_id": row.row_id,
                "merged_payload": {"merged": True},
                "merged_contract": _MINIMAL_CONTRACT,
                "coalesce_node_id": "merge",
                "coordination_token": leader_coordination_token(factory, "run-1"),
            }
            if step != "omit":
                args["step_in_pipeline"] = step
            if type(step) is int and step == 1:
                merged = writer.coalesce_tokens(**args)
                result = explain(factory.query, factory.data_flow, "run-1", token_id=merged.token_id)
                assert result is not None and result.token.step_in_pipeline == 1
                assert [p.token_id for p in result.parent_tokens] == [p.token_id for p in parents]
                return

            writes = []

            @event.listens_for(db.engine, "before_cursor_execute")
            def capture(conn, cursor, statement, parameters, context, many):
                if context.isinsert or context.isupdate or context.isdelete:
                    writes.append(statement)

            with patch.object(_TokenEnvelope, "encode", wraps=_TokenEnvelope.encode) as encode:
                with pytest.raises(ValueError if type(step) is int else TypeError, match="step_in_pipeline"):
                    writer.coalesce_tokens(**args)
                encode.assert_not_called()
            assert writes == []

    def test_creates_merged_token(self):
        _db, factory = _setup()
        row, _root = _make_row(factory, row_index=0)
        token_a, token_b = _make_coalesce_parents(factory, row.row_id, ["a", "b"])
        merged = factory.data_flow.coalesce_tokens(
            coalesce_node_id="merge",
            step_in_pipeline=1,
            parent_refs=[TokenRef(token_id=token_a.token_id, run_id="run-1"), TokenRef(token_id=token_b.token_id, run_id="run-1")],
            row_id=row.row_id,
            merged_payload={"merged": True},
            merged_contract=_MINIMAL_CONTRACT,
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        assert merged.token_id is not None
        assert merged.row_id == row.row_id

    @pytest.mark.parametrize(
        ("change", "diagnostic"),
        [
            pytest.param({"depth": 1}, "non-dense depths", id="gap"),
            pytest.param({"depth": 0.5}, "invalid depth", id="fractional"),
            pytest.param({"member_key": ""}, "invalid member_key", id="empty-member"),
        ],
    )
    def test_rejects_corrupt_parent_lineage(self, change: dict[str, object], diagnostic: str) -> None:
        db, factory = _setup()
        with db:
            row, _root = _make_row(factory)
            parents = _make_coalesce_parents(factory, row.row_id, ["a", "b"])
            damaged = parents[1].token_id
            with db.engine.begin() as conn:
                updated = conn.execute(
                    update(token_lineage_frames_table)
                    .where(token_lineage_frames_table.c.token_id == damaged, token_lineage_frames_table.c.depth == 0)
                    .values(change)
                )
                assert updated.rowcount == 1

            with pytest.raises(AuditIntegrityError, match=diagnostic) as failure:
                factory.data_flow.coalesce_tokens(
                    coalesce_node_id="merge",
                    step_in_pipeline=1,
                    parent_refs=[TokenRef(token_id=parent.token_id, run_id="run-1") for parent in parents],
                    row_id=row.row_id,
                    merged_payload={"merged": True},
                    merged_contract=_MINIMAL_CONTRACT,
                    coordination_token=leader_coordination_token(factory, "run-1"),
                )
            assert repr(damaged) in str(failure.value)
            assert repr("run-1") in str(failure.value)

    def test_merged_token_has_join_group_id(self):
        _db, factory = _setup()
        row, _root = _make_row(factory, row_index=0)
        token_a, token_b = _make_coalesce_parents(factory, row.row_id, ["a", "b"])
        merged = factory.data_flow.coalesce_tokens(
            coalesce_node_id="merge",
            step_in_pipeline=1,
            parent_refs=[TokenRef(token_id=token_a.token_id, run_id="run-1"), TokenRef(token_id=token_b.token_id, run_id="run-1")],
            row_id=row.row_id,
            merged_payload={"merged": True},
            merged_contract=_MINIMAL_CONTRACT,
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        assert merged.join_group_id is not None

    def test_coalesce_three_tokens(self):
        _db, factory = _setup()
        row, _root = _make_row(factory, row_index=0)
        token_a, token_b, token_c = _make_coalesce_parents(factory, row.row_id, ["a", "b", "c"])
        merged = factory.data_flow.coalesce_tokens(
            coalesce_node_id="merge",
            step_in_pipeline=1,
            parent_refs=[
                TokenRef(token_id=token_a.token_id, run_id="run-1"),
                TokenRef(token_id=token_b.token_id, run_id="run-1"),
                TokenRef(token_id=token_c.token_id, run_id="run-1"),
            ],
            row_id=row.row_id,
            merged_payload={"merged": True},
            merged_contract=_MINIMAL_CONTRACT,
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        assert merged.token_id is not None
        assert merged.join_group_id is not None

    def test_coalesce_with_step_in_pipeline(self):
        _db, factory = _setup()
        row, _root = _make_row(factory, row_index=0)
        token_a, token_b = _make_coalesce_parents(factory, row.row_id, ["a", "b"])
        merged = factory.data_flow.coalesce_tokens(
            coalesce_node_id="merge",
            parent_refs=[TokenRef(token_id=token_a.token_id, run_id="run-1"), TokenRef(token_id=token_b.token_id, run_id="run-1")],
            row_id=row.row_id,
            merged_payload={"merged": True},
            step_in_pipeline=5,
            merged_contract=_MINIMAL_CONTRACT,
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        assert merged.step_in_pipeline == 5


class TestExpandToken:
    """Tests for DataFlowRepository.expand_token."""

    def test_creates_n_children(self):
        _db, factory = _setup()
        row, token = _make_row(factory)
        children, expand_group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"item": i} for i in range(4)],
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )
        assert len(children) == 4
        assert expand_group_id is not None

    def test_children_share_expand_group_id(self):
        _db, factory = _setup()
        row, token = _make_row(factory)
        children, expand_group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"item": i} for i in range(3)],
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )
        assert all(path_expand_group_id(c.lineage_path) == expand_group_id for c in children)

    def test_children_linked_to_same_row(self):
        _db, factory = _setup()
        row, token = _make_row(factory)
        children, _eg = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"item": 1}, {"item": 2}],
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )
        assert all(c.row_id == row.row_id for c in children)

    def test_records_parent_expanded_outcome(self):
        _db, factory = _setup()
        row, token = _make_row(factory)
        _children, expand_group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"item": i} for i in range(3)],
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )
        outcome = factory.data_flow.get_token_outcome(token.token_id)
        assert outcome is not None
        assert outcome.outcome == TerminalOutcome.TRANSIENT
        assert outcome.path == TerminalPath.EXPAND_PARENT
        assert outcome.completed is True
        # expand_group_id retired from token_outcomes (D2): the roster of
        # record is the children's persisted EXPAND frames plus group_records.
        assert expand_group_id is not None

    def test_count_less_than_one_raises_value_error(self):
        _db, factory = _setup()
        row, token = _make_row(factory)
        with pytest.raises(ValueError):
            factory.data_flow.expand_token(
                parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
                row_id=row.row_id,
                child_payloads=[],
                output_contract=_MINIMAL_CONTRACT,
                member_token=leader_coordination_token(factory, "run-1").membership,
            )

    def test_batch_expansion_consumes_parent_atomically_and_reconciles_exact_replay(self):
        _db, factory = _setup()
        batch_id = _make_batch(factory, batch_id="batch-expand")
        row, token = _make_row(factory)
        _add_batch_member(factory, batch_id, token.token_id, 0)
        children, expand_group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"item": 1}, {"item": 2}],
            output_contract=_MINIMAL_CONTRACT,
            parent_path=TerminalPath.BATCH_CONSUMED,
            parent_batch_id=batch_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )

        outcome = factory.data_flow.get_token_outcome(token.token_id)
        assert outcome is not None
        assert outcome.outcome == TerminalOutcome.TRANSIENT
        assert outcome.path == TerminalPath.BATCH_CONSUMED
        assert outcome.batch_id == batch_id

        replayed_children, replayed_group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"item": 1}, {"item": 2}],
            output_contract=_MINIMAL_CONTRACT,
            parent_path=TerminalPath.BATCH_CONSUMED,
            parent_batch_id=batch_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )
        assert replayed_group_id == expand_group_id
        assert [child.token_id for child in replayed_children] == [child.token_id for child in children]

        with pytest.raises(AuditIntegrityError, match="divergent expansion replay"):
            factory.data_flow.expand_token(
                parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
                row_id=row.row_id,
                child_payloads=[{"item": 1}, {"item": 3}],
                output_contract=_MINIMAL_CONTRACT,
                parent_path=TerminalPath.BATCH_CONSUMED,
                parent_batch_id=batch_id,
                member_token=leader_coordination_token(factory, "run-1").membership,
            )

        with _db.connection() as conn:
            persisted_children = conn.execute(
                select(token_lineage_frames_table.c.token_id).where(
                    (token_lineage_frames_table.c.run_id == "run-1")
                    & (token_lineage_frames_table.c.kind == FrameKind.EXPAND.value)
                    & (token_lineage_frames_table.c.group_id == expand_group_id)
                )
            ).all()
        assert len(children) == 2
        assert len(persisted_children) == 2

    def test_batch_expansion_claim_is_scoped_to_batch_not_selected_parent(self):
        """A different member cannot replay an already materialized batch expansion."""
        _db, factory = _setup()
        batch_id = _make_batch(factory, batch_id="batch-expand-once")
        first_row, first_parent = _make_row(factory, row_index=0)
        second_row, second_parent = _make_row(factory, row_index=1)
        _add_batch_member(factory, batch_id, first_parent.token_id, 0)
        _add_batch_member(factory, batch_id, second_parent.token_id, 1)

        children, expand_group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=first_parent.token_id, run_id="run-1"),
            row_id=first_row.row_id,
            child_payloads=[{"item": 1}, {"item": 2}],
            output_contract=_MINIMAL_CONTRACT,
            parent_path=TerminalPath.BATCH_CONSUMED,
            parent_batch_id=batch_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )

        first_outcome = factory.data_flow.get_token_outcome(first_parent.token_id)
        second_outcome = factory.data_flow.get_token_outcome(second_parent.token_id)
        assert first_outcome is not None and first_outcome.path == TerminalPath.BATCH_CONSUMED
        assert second_outcome is not None and second_outcome.path == TerminalPath.BATCH_CONSUMED

        with pytest.raises(AuditIntegrityError, match="divergent expansion replay"):
            factory.data_flow.expand_token(
                parent_ref=TokenRef(token_id=second_parent.token_id, run_id="run-1"),
                row_id=second_row.row_id,
                child_payloads=[{"item": 3}, {"item": 4}],
                output_contract=_MINIMAL_CONTRACT,
                parent_path=TerminalPath.BATCH_CONSUMED,
                parent_batch_id=batch_id,
                member_token=leader_coordination_token(factory, "run-1").membership,
            )

        with _db.connection() as conn:
            persisted_children = conn.execute(
                select(token_lineage_frames_table.c.token_id).where(
                    (token_lineage_frames_table.c.run_id == "run-1")
                    & (token_lineage_frames_table.c.kind == FrameKind.EXPAND.value)
                    & (token_lineage_frames_table.c.group_id == expand_group_id)
                )
            ).all()
        assert len(children) == 2
        assert len(persisted_children) == 2

    def test_batch_expansion_rolls_back_children_and_all_parent_dispositions_together(self, monkeypatch: pytest.MonkeyPatch):
        """A failure on a later mixed disposition cannot strand a partial receipt."""
        db, factory = _setup()
        batch_id = _make_batch(factory, batch_id="batch-expand-rollback")
        first_row, first_parent = _make_row(factory, row_index=0)
        _second_row, second_parent = _make_row(factory, row_index=1)
        _add_batch_member(factory, batch_id, first_parent.token_id, 0)
        _add_batch_member(factory, batch_id, second_parent.token_id, 1)
        dispositions = (
            AggregationParentDisposition(
                parent_ref=TokenRef(token_id=first_parent.token_id, run_id="run-1"),
                outcome=TerminalOutcome.TRANSIENT,
                path=TerminalPath.BATCH_CONSUMED,
            ),
            AggregationParentDisposition(
                parent_ref=TokenRef(token_id=second_parent.token_id, run_id="run-1"),
                outcome=TerminalOutcome.FAILURE,
                path=TerminalPath.QUARANTINED_AT_SOURCE,
                error_hash=fake_error_hash("quarantined-test-hash"),
            ),
        )
        original_record = factory.data_flow.outcomes.record_parent_outcomes_on

        def fail_second(
            conn: Connection,
            *,
            run_id: str,
            dispositions: Sequence[AggregationParentDisposition],
            batch_id: str | None = None,
        ) -> None:
            assert len(dispositions) == 2
            original_record(conn, run_id=run_id, dispositions=dispositions[:1], batch_id=batch_id)
            assert conn.execute(select(token_outcomes_table.c.outcome_id)).one()
            raise LandscapeRecordError("injected second disposition failure")

        monkeypatch.setattr(factory.data_flow.outcomes, "record_parent_outcomes_on", fail_second)
        with pytest.raises(LandscapeRecordError, match="injected second disposition failure"):
            factory.data_flow.expand_token(
                parent_ref=TokenRef(token_id=first_parent.token_id, run_id="run-1"),
                row_id=first_row.row_id,
                child_payloads=[{"item": 1}],
                output_contract=_MINIMAL_CONTRACT,
                parent_path=TerminalPath.BATCH_CONSUMED,
                parent_batch_id=batch_id,
                aggregation_parent_dispositions=dispositions,
                member_token=leader_coordination_token(factory, "run-1").membership,
            )

        with db.connection() as conn:
            assert (
                conn.execute(
                    select(token_lineage_frames_table.c.token_id).where(token_lineage_frames_table.c.kind == FrameKind.EXPAND.value)
                ).all()
                == []
            )
            assert conn.execute(select(token_outcomes_table.c.outcome_id).where(token_outcomes_table.c.completed == 1)).all() == []
            assert conn.execute(select(batches_table.c.expansion_group_id).where(batches_table.c.batch_id == batch_id)).scalar_one() is None

    def test_batch_expansion_rejects_parent_outside_batch(self):
        """BATCH_CONSUMED expansion must be claimed by an actual batch member."""
        _db, factory = _setup()
        batch_id = _make_batch(factory, batch_id="batch-expand-membership")
        row, parent = _make_row(factory)

        with pytest.raises(AuditIntegrityError, match="is not a member"):
            factory.data_flow.expand_token(
                parent_ref=TokenRef(token_id=parent.token_id, run_id="run-1"),
                row_id=row.row_id,
                child_payloads=[{"item": 1}],
                output_contract=_MINIMAL_CONTRACT,
                parent_path=TerminalPath.BATCH_CONSUMED,
                parent_batch_id=batch_id,
                member_token=leader_coordination_token(factory, "run-1").membership,
            )

    def test_children_have_unique_token_ids(self):
        _db, factory = _setup()
        row, token = _make_row(factory)
        children, _eg = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"item": i} for i in range(5)],
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )
        token_ids = [c.token_id for c in children]
        assert len(set(token_ids)) == 5

    def test_expand_with_step_in_pipeline(self):
        _db, factory = _setup()
        row, token = _make_row(factory)
        children, _eg = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"item": 1}, {"item": 2}],
            step_in_pipeline=7,
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )
        assert all(c.step_in_pipeline == 7 for c in children)

    def test_exact_replay_returns_existing_children_without_reminting(self):
        db, factory = _setup()
        row, token = _make_row(factory)
        payloads = [{"item": 1}, {"item": 2}]
        first_children, first_group = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=payloads,
            output_contract=_MINIMAL_CONTRACT,
            step_in_pipeline=7,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )

        replayed_children, replayed_group = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=payloads,
            output_contract=_MINIMAL_CONTRACT,
            step_in_pipeline=7,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )

        assert replayed_group == first_group
        assert [child.token_id for child in replayed_children] == [child.token_id for child in first_children]

        parent_path = factory.data_flow.load_lineage_paths("run-1", [token.token_id])[token.token_id]
        child_paths = factory.data_flow.load_lineage_paths("run-1", [child.token_id for child in first_children])
        for child in first_children:
            assert child_paths[child.token_id] == (
                *parent_path,
                LineageFrame(kind=FrameKind.EXPAND, group_id=first_group, member_key=child.token_id),
            )
        with db.connection() as conn:
            group_row = conn.execute(
                select(group_records_table.c.member_count).where(
                    (group_records_table.c.run_id == "run-1") & (group_records_table.c.group_id == first_group)
                )
            ).one()
            assert group_row.member_count == len(first_children)
            assert len(conn.execute(select(token_parents_table).where(token_parents_table.c.parent_token_id == token.token_id)).all()) == 2
            assert len(conn.execute(select(token_outcomes_table).where(token_outcomes_table.c.token_id == token.token_id)).all()) == 1

    def test_incompatible_replay_refuses_without_mutation(self):
        db, factory = _setup()
        row, token = _make_row(factory)
        first_children, first_group = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"item": 1}, {"item": 2}],
            output_contract=_MINIMAL_CONTRACT,
            step_in_pipeline=7,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )

        with pytest.raises(AuditIntegrityError, match="divergent expansion replay"):
            factory.data_flow.expand_token(
                parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
                row_id=row.row_id,
                child_payloads=[{"item": 1}, {"item": 3}],
                output_contract=_MINIMAL_CONTRACT,
                step_in_pipeline=7,
                member_token=leader_coordination_token(factory, "run-1").membership,
            )

        parent_path = factory.data_flow.load_lineage_paths("run-1", [token.token_id])[token.token_id]
        child_paths = factory.data_flow.load_lineage_paths("run-1", [child.token_id for child in first_children])
        for child in first_children:
            assert child_paths[child.token_id] == (
                *parent_path,
                LineageFrame(kind=FrameKind.EXPAND, group_id=first_group, member_key=child.token_id),
            )
        with db.connection() as conn:
            assert len(conn.execute(select(token_outcomes_table).where(token_outcomes_table.c.token_id == token.token_id)).all()) == 1

    def test_expand_replay_group_record_count_mismatch_refuses(self):
        """A hand-corrupted group_records.member_count refuses replay (D2:
        the roster of record is group_records, not a stored tokens column)."""
        db, factory = _setup()
        row, token = _make_row(factory)
        factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"item": 1}, {"item": 2}],
            output_contract=_MINIMAL_CONTRACT,
            step_in_pipeline=7,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )

        with db.write_connection() as conn:
            conn.execute(update(group_records_table).where(group_records_table.c.run_id == "run-1").values(member_count=999))

        with pytest.raises(AuditIntegrityError, match="divergent expansion replay"):
            factory.data_flow.expand_token(
                parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
                row_id=row.row_id,
                child_payloads=[{"item": 1}, {"item": 2}],
                output_contract=_MINIMAL_CONTRACT,
                step_in_pipeline=7,
                member_token=leader_coordination_token(factory, "run-1").membership,
            )

    def test_expand_count_one(self):
        _db, factory = _setup()
        row, token = _make_row(factory)
        children, expand_group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"item": 1}],
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )
        assert len(children) == 1
        assert expand_group_id is not None


class TestCollectTokens:
    """Tests for DataFlowRepository.collect_tokens (WS4 Task 3, spec §4.2/§4.4).

    The strict-pop N->M release mint's durable Tier-1 twin: closes a bound
    EXPAND group (here, an expand_token roster stands in for a collector's
    arrived members) and mints a fresh EXPAND release group over the popped
    base path.

    NOTE for Task 4's review (I-1/B-2 amendment): collect_tokens deliberately
    does NOT write the representative member's terminal disposition — that
    write rides the WS3 settlement seam by design (CloserKind.COLLECTOR
    dispatch, wired by the WS4 integration item). uq_group_records_opener's
    uniqueness for a collect release is therefore only EVENTUALLY-sustained
    until that seam is wired; Task 4's review must verify the seam actually
    closes the gap once CloserKind.COLLECTOR lands, not assume this test
    file already covers it — it deliberately does not.
    """

    def test_collect_mints_release_children_over_the_popped_base_path(self):
        _db, factory = _setup()
        row, token = _make_row(factory)
        members, group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"item": 0}, {"item": 1}],
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )
        member_refs = [TokenRef(token_id=m.token_id, run_id="run-1") for m in members]

        committed = factory.data_flow.collect_tokens(
            member_refs=member_refs,
            group_id=group_id,
            collector_node_id="collector-1",
            output_payloads=[{"combined": True}],
            output_contracts=[_MINIMAL_CONTRACT],
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        assert len(committed.children) == 1
        assert committed.release_group_id != group_id

        child_id = committed.children[0].token_id
        child_path = factory.data_flow.load_lineage_paths("run-1", [child_id])[child_id]
        assert child_path[-1] == LineageFrame(kind=FrameKind.EXPAND, group_id=committed.release_group_id, member_key=child_id)
        assert child_path[:-1] == ()  # the expand roster's own base path (no enclosing frames here)

        record = _group_record(_db, committed.release_group_id)
        assert record is not None
        assert (record.kind, record.opener_token_id, record.member_count) == ("expand", members[0].token_id, 1)

    def test_collect_replay_returns_existing_children_without_reminting(self):
        db, factory = _setup()
        row, token = _make_row(factory)
        members, group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"item": 0}, {"item": 1}],
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )
        member_refs = [TokenRef(token_id=m.token_id, run_id="run-1") for m in members]

        first = factory.data_flow.collect_tokens(
            member_refs=member_refs,
            group_id=group_id,
            collector_node_id="collector-1",
            output_payloads=[{"combined": True}],
            output_contracts=[_MINIMAL_CONTRACT],
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        replayed = factory.data_flow.collect_tokens(
            member_refs=member_refs,
            group_id=group_id,
            collector_node_id="collector-1",
            output_payloads=[{"combined": True}],
            output_contracts=[_MINIMAL_CONTRACT],
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        assert replayed.release_group_id == first.release_group_id
        assert [c.token_id for c in replayed.children] == [c.token_id for c in first.children]

        with db.connection() as conn:
            token_count = len(conn.execute(select(tokens_table.c.token_id).where(tokens_table.c.run_id == "run-1")).all())
        # initial token + 2 expand members + 1 release child; the replay minted nothing new.
        assert token_count == 4

    def test_collect_replay_with_divergent_outputs_refuses_without_mutation(self):
        db, factory = _setup()
        row, token = _make_row(factory)
        members, group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"item": 0}, {"item": 1}],
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )
        member_refs = [TokenRef(token_id=m.token_id, run_id="run-1") for m in members]

        first = factory.data_flow.collect_tokens(
            member_refs=member_refs,
            group_id=group_id,
            collector_node_id="collector-1",
            output_payloads=[{"combined": True}],
            output_contracts=[_MINIMAL_CONTRACT],
            coordination_token=leader_coordination_token(factory, "run-1"),
        )

        with pytest.raises(AuditIntegrityError, match="divergent collect replay"):
            factory.data_flow.collect_tokens(
                member_refs=member_refs,
                group_id=group_id,
                collector_node_id="collector-1",
                output_payloads=[{"combined": False}],
                output_contracts=[_MINIMAL_CONTRACT],
                coordination_token=leader_coordination_token(factory, "run-1"),
            )

        with db.connection() as conn:
            token_ids = {
                row["token_id"] for row in conn.execute(select(tokens_table.c.token_id).where(tokens_table.c.run_id == "run-1")).mappings()
            }
            record_ids = {
                row["group_id"]
                for row in conn.execute(select(group_records_table.c.group_id).where(group_records_table.c.run_id == "run-1")).mappings()
            }
        # Unchanged: initial + 2 expand members + 1 release child (the divergent replay wrote nothing).
        assert token_ids == {token.token_id, *[m.token_id for m in members], first.children[0].token_id}
        assert record_ids == {group_id, first.release_group_id}

    def test_collect_mints_multiple_children_in_ordinal_order(self):
        """I-4: N->M has only ever been exercised as N->1; pin M=3, including
        ordinal-ordered token_parents and the children<->output_rows pairing
        that a divergent-replay check (or an integration caller) depends on."""
        _db, factory = _setup()
        row, token = _make_row(factory)
        members, group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"item": 0}, {"item": 1}],
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )
        member_refs = [TokenRef(token_id=m.token_id, run_id="run-1") for m in members]

        committed = factory.data_flow.collect_tokens(
            member_refs=member_refs,
            group_id=group_id,
            collector_node_id="collector-1",
            output_payloads=[{"row": 0}, {"row": 1}, {"row": 2}],
            output_contracts=[_MINIMAL_CONTRACT, _MINIMAL_CONTRACT, _MINIMAL_CONTRACT],
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        assert len(committed.children) == 3
        assert len({c.token_id for c in committed.children}) == 3  # every child token_id distinct

        replayed = factory.data_flow.collect_tokens(
            member_refs=member_refs,
            group_id=group_id,
            collector_node_id="collector-1",
            output_payloads=[{"row": 0}, {"row": 1}, {"row": 2}],
            output_contracts=[_MINIMAL_CONTRACT, _MINIMAL_CONTRACT, _MINIMAL_CONTRACT],
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        # Replay reconciliation zips (children, output_data_refs) in the SAME
        # order they were minted — an ordinal-ordering bug here would surface
        # as a spurious "divergent collect replay" on a healthy re-drive.
        assert [c.token_id for c in replayed.children] == [c.token_id for c in committed.children]

        record = _group_record(_db, committed.release_group_id)
        assert record is not None
        assert record.member_count == 3

    def test_collect_pops_only_the_closer_frame_leaving_a_nonempty_base_path(self):
        """I-5: every prior durable test released over an EMPTY base_path
        (the expand roster had no enclosing frames). Pin the nested case: a
        fork branch that itself gets expanded carries mint frames
        (FORK, EXPAND) — the closer pops only the innermost EXPAND frame,
        leaving the FORK frame in the release children's persisted path. This
        also exercises _reconcile_collect_replay's frame-equality check
        (C-2) against a non-trivial base_path."""
        _db, factory = _setup()
        row, token = _make_row(factory)
        (branch,), fork_group_id = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            branches=["path-a"],
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        (member,), expand_group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=branch.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"item": 0}],
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )
        # member's mint frames are (FORK, EXPAND) — non-empty remaining path
        # once the collector pops its own EXPAND closer frame.
        expected_base_path = (LineageFrame(kind=FrameKind.FORK, group_id=fork_group_id, member_key="path-a"),)

        committed = factory.data_flow.collect_tokens(
            member_refs=[TokenRef(token_id=member.token_id, run_id="run-1")],
            group_id=expand_group_id,
            collector_node_id="collector-1",
            output_payloads=[{"combined": True}],
            output_contracts=[_MINIMAL_CONTRACT],
            member_lineage_paths={
                member.token_id: (
                    LineageFrame(kind=FrameKind.FORK, group_id=fork_group_id, member_key="path-a"),
                    LineageFrame(kind=FrameKind.EXPAND, group_id=expand_group_id, member_key=member.token_id),
                )
            },
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        child_id = committed.children[0].token_id
        child_path = factory.data_flow.load_lineage_paths("run-1", [child_id])[child_id]
        assert child_path == (
            *expected_base_path,
            LineageFrame(kind=FrameKind.EXPAND, group_id=committed.release_group_id, member_key=child_id),
        )

        # Replay must re-derive the SAME non-empty base_path and pass the C-2
        # frame-equality check rather than short-circuiting on member_count alone.
        replayed = factory.data_flow.collect_tokens(
            member_refs=[TokenRef(token_id=member.token_id, run_id="run-1")],
            group_id=expand_group_id,
            collector_node_id="collector-1",
            output_payloads=[{"combined": True}],
            output_contracts=[_MINIMAL_CONTRACT],
            member_lineage_paths={
                member.token_id: (
                    LineageFrame(kind=FrameKind.FORK, group_id=fork_group_id, member_key="path-a"),
                    LineageFrame(kind=FrameKind.EXPAND, group_id=expand_group_id, member_key=member.token_id),
                )
            },
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        assert replayed.children[0].token_id == child_id

    def test_collect_uses_supplied_member_path_not_mint_frames_for_row_union_released_members(self):
        """C-1: the reachable failure shape the review names —
        expand -> member -> fork -> row_union release -> collector. A member
        released across a row_union pops its FORK frame (ruling 27); its
        CURRENT path then ends in the collector's own EXPAND closer frame
        even though its MINT frames end in FORK. Re-deriving the pop from
        mint frames alone (the pre-fix behaviour) refuses this healthy
        release outright — pinned here as the first call. member_lineage_paths
        must be threaded through and cross-checked (_assert_parent_lineage)
        for the second call to succeed."""
        db, factory = _setup()
        row, token = _make_row(factory)
        members, expand_group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"item": 0}],
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )
        member = members[0]
        member_expand_frame = LineageFrame(kind=FrameKind.EXPAND, group_id=expand_group_id, member_key=member.token_id)
        (branch,), _fork_group_id = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=member.token_id, run_id="run-1"),
            row_id=row.row_id,
            branches=["path-a"],
            parent_lineage_path=(member_expand_frame,),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=member.token_id, node_id=None
            ),
        )
        _craft_row_union_release_witness(db, run_id="run-1", row_id=row.row_id, token_id=branch.token_id)
        released_path = (member_expand_frame,)  # mint (EXPAND, FORK) minus the popped FORK frame

        # Without member_lineage_paths, the durable half re-derives from MINT
        # frames (EXPAND, FORK): path[-1] is FORK, not this collector's own
        # EXPAND(expand_group_id) closer frame -> strict pop refuses.
        with pytest.raises(AuditIntegrityError, match="durable strict pop refused"):
            factory.data_flow.collect_tokens(
                member_refs=[TokenRef(token_id=branch.token_id, run_id="run-1")],
                group_id=expand_group_id,
                collector_node_id="collector-1",
                output_payloads=[{"combined": True}],
                output_contracts=[_MINIMAL_CONTRACT],
                coordination_token=leader_coordination_token(factory, "run-1"),
            )

        committed = factory.data_flow.collect_tokens(
            member_refs=[TokenRef(token_id=branch.token_id, run_id="run-1")],
            group_id=expand_group_id,
            collector_node_id="collector-1",
            output_payloads=[{"combined": True}],
            output_contracts=[_MINIMAL_CONTRACT],
            member_lineage_paths={branch.token_id: released_path},
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        assert len(committed.children) == 1
        child_id = committed.children[0].token_id
        child_path = factory.data_flow.load_lineage_paths("run-1", [child_id])[child_id]
        assert child_path == (LineageFrame(kind=FrameKind.EXPAND, group_id=committed.release_group_id, member_key=child_id),)

    def test_collect_empty_output_mints_an_empty_release_group_durably(self):
        """Ruling 1 (fix-round): M=0 is a legal close, not "mint nothing" —
        it must leave the SAME durable footprint an M>0 close does, mirroring
        record_empty_expansion's already-opened-group guard shape. Also pins
        the idempotent replay: a second M=0 drive returns the SAME empty
        release rather than re-minting or raising."""
        _db, factory = _setup()
        row, token = _make_row(factory)
        members, group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"item": 0}],
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )
        member_refs = [TokenRef(token_id=m.token_id, run_id="run-1") for m in members]

        committed = factory.data_flow.collect_tokens(
            member_refs=member_refs,
            group_id=group_id,
            collector_node_id="collector-1",
            output_payloads=[],
            output_contracts=[],
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        assert committed.children == ()
        record = _group_record(_db, committed.release_group_id)
        assert record is not None
        assert (record.kind, record.opener_token_id, record.member_count) == ("expand", members[0].token_id, 0)

        replayed = factory.data_flow.collect_tokens(
            member_refs=member_refs,
            group_id=group_id,
            collector_node_id="collector-1",
            output_payloads=[],
            output_contracts=[],
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        assert replayed.release_group_id == committed.release_group_id
        assert replayed.children == ()

        with pytest.raises(AuditIntegrityError, match="divergent collect replay"):
            factory.data_flow.collect_tokens(
                member_refs=member_refs,
                group_id=group_id,
                collector_node_id="collector-1",
                output_payloads=[{"combined": True}],
                output_contracts=[_MINIMAL_CONTRACT],
                coordination_token=leader_coordination_token(factory, "run-1"),
            )


class TestValidateOutcomeFields:
    """Tests for outcome field validation via public record_token_outcome API.

    Each outcome variant requires specific companion fields (e.g. COMPLETED
    requires sink_name). These tests verify that record_token_outcome raises
    ValueError when required fields are missing and succeeds when they are
    provided. All assertions go through the public API — no private internals.
    """

    def test_completed_requires_sink_name(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        with pytest.raises(ValueError, match="sink_name"):
            factory.data_flow.record_token_outcome(
                ref=TokenRef(token_id=token.token_id, run_id="run-1"),
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.DEFAULT_FLOW,
                member_token=leader_coordination_token(factory, "run-1").membership,
                work_item=claim_test_work_item(
                    factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
                ),
            )

    def test_completed_accepts_sink_name(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        outcome_id = factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="output",
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        assert outcome_id is not None

    def test_routed_requires_sink_name(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        with pytest.raises(ValueError, match="sink_name"):
            factory.data_flow.record_token_outcome(
                ref=TokenRef(token_id=token.token_id, run_id="run-1"),
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.GATE_ROUTED,
                member_token=leader_coordination_token(factory, "run-1").membership,
                work_item=claim_test_work_item(
                    factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
                ),
            )

    def test_routed_accepts_sink_name(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        outcome_id = factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.GATE_ROUTED,
            sink_name="reject-sink",
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        assert outcome_id is not None

    def test_forked_accepts_no_discriminators(self):
        """fork_group_id retired from token_outcomes (D2): FORK_PARENT now
        forbids every discriminator field — the roster of record moved to the
        children's persisted FORK frames (see TestForkToken's replay tests)."""
        _db, factory = _setup()
        _row, token = _make_row(factory)
        outcome_id = factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.TRANSIENT,
            path=TerminalPath.FORK_PARENT,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        assert outcome_id is not None

    def test_failed_requires_error_hash(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        with pytest.raises(ValueError, match="error_hash"):
            factory.data_flow.record_token_outcome(
                ref=TokenRef(token_id=token.token_id, run_id="run-1"),
                outcome=TerminalOutcome.FAILURE,
                path=TerminalPath.UNROUTED,
                member_token=leader_coordination_token(factory, "run-1").membership,
                work_item=claim_test_work_item(
                    factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
                ),
            )

    def test_failed_accepts_error_hash(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        outcome_id = factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.UNROUTED,
            error_hash=fake_error_hash("abc123"),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        assert outcome_id is not None

    def test_quarantined_requires_error_hash(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        with pytest.raises(ValueError, match="error_hash"):
            factory.data_flow.record_token_outcome(
                ref=TokenRef(token_id=token.token_id, run_id="run-1"),
                outcome=TerminalOutcome.FAILURE,
                path=TerminalPath.QUARANTINED_AT_SOURCE,
                member_token=leader_coordination_token(factory, "run-1").membership,
                work_item=claim_test_work_item(
                    factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
                ),
            )

    def test_quarantined_accepts_error_hash(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        outcome_id = factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.QUARANTINED_AT_SOURCE,
            error_hash=fake_error_hash("abc123"),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        assert outcome_id is not None

    def test_quarantined_accepts_error_hash_and_sink_name(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        outcome_id = factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.QUARANTINED_AT_SOURCE,
            error_hash=fake_error_hash("abc123"),
            sink_name="quarantine",
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        assert outcome_id is not None

    def test_consumed_in_batch_requires_batch_id(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        with pytest.raises(ValueError, match="batch_id"):
            factory.data_flow.record_token_outcome(
                ref=TokenRef(token_id=token.token_id, run_id="run-1"),
                outcome=TerminalOutcome.TRANSIENT,
                path=TerminalPath.BATCH_CONSUMED,
                member_token=leader_coordination_token(factory, "run-1").membership,
                work_item=claim_test_work_item(
                    factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
                ),
            )

    def test_consumed_in_batch_accepts_batch_id(self):
        _db, factory = _setup()
        batch_id = _make_batch(factory)
        _row, token = _make_row(factory)
        outcome_id = factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.TRANSIENT,
            path=TerminalPath.BATCH_CONSUMED,
            batch_id=batch_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        assert outcome_id is not None

    def test_coalesced_accepts_sink_name(self):
        """join_group_id retired from token_outcomes (D2): COALESCED requires
        nothing — the merge-event identity lives solely on the result token's
        tokens.join_group_id column (kept)."""
        _db, factory = _setup()
        _row, token = _make_row(factory)
        outcome_id = factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.COALESCED,
            sink_name="output",
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        assert outcome_id is not None

    def test_coalesced_accepts_no_discriminators(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        outcome_id = factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.COALESCED,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        assert outcome_id is not None

    def test_expanded_accepts_no_discriminators(self):
        """expand_group_id retired from token_outcomes (D2): EXPAND_PARENT now
        forbids every discriminator field — the roster of record moved to the
        children's persisted EXPAND frames plus group_records."""
        _db, factory = _setup()
        _row, token = _make_row(factory)
        outcome_id = factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.TRANSIENT,
            path=TerminalPath.EXPAND_PARENT,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        assert outcome_id is not None

    def test_diverted_requires_sink_name(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        with pytest.raises(ValueError, match="sink_name"):
            factory.data_flow.record_token_outcome(
                ref=TokenRef(token_id=token.token_id, run_id="run-1"),
                outcome=TerminalOutcome.TRANSIENT,
                path=TerminalPath.SINK_FALLBACK_TO_FAILSINK,
                error_hash=fake_error_hash("abc123"),
                member_token=leader_coordination_token(factory, "run-1").membership,
                work_item=claim_test_work_item(
                    factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
                ),
            )

    def test_diverted_requires_error_hash(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        with pytest.raises(ValueError, match="error_hash"):
            factory.data_flow.record_token_outcome(
                ref=TokenRef(token_id=token.token_id, run_id="run-1"),
                outcome=TerminalOutcome.TRANSIENT,
                path=TerminalPath.SINK_FALLBACK_TO_FAILSINK,
                sink_name="failsink",
                member_token=leader_coordination_token(factory, "run-1").membership,
                work_item=claim_test_work_item(
                    factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
                ),
            )

    def test_diverted_accepts_sink_name_and_error_hash(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        artifact_id = _record_completed_sink_state_with_artifact(
            factory,
            run_id="run-1",
            token_id=token.token_id,
            sink_node_id="sink-0",
        )
        outcome_id = factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.TRANSIENT,
            path=TerminalPath.SINK_FALLBACK_TO_FAILSINK,
            sink_name="failsink",
            sink_node_id="sink-0",
            artifact_id=artifact_id,
            error_hash=fake_error_hash("abc123"),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        assert outcome_id is not None

    def test_buffered_requires_batch_id(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        with pytest.raises(ValueError, match="batch_id"):
            factory.data_flow.record_token_outcome(
                ref=TokenRef(token_id=token.token_id, run_id="run-1"),
                outcome=None,
                path=TerminalPath.BUFFERED,
                member_token=leader_coordination_token(factory, "run-1").membership,
                work_item=claim_test_work_item(
                    factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
                ),
            )

    def test_buffered_accepts_batch_id(self):
        _db, factory = _setup()
        batch_id = _make_batch(factory)
        _row, token = _make_row(factory)
        outcome_id = factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=None,
            path=TerminalPath.BUFFERED,
            batch_id=batch_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        assert outcome_id is not None


class TestRecordTokenOutcome:
    """Tests for DataFlowRepository.record_token_outcome."""

    def test_records_completed_outcome(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        outcome_id = factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="output",
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        assert outcome_id is not None

    def test_returns_outcome_id_string(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        outcome_id = factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="output",
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        assert isinstance(outcome_id, str)
        assert len(outcome_id) > 0

    def test_roundtrip_via_get_token_outcome(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        outcome_id = factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="output",
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        fetched = factory.data_flow.get_token_outcome(token.token_id)
        assert fetched is not None
        assert fetched.outcome_id == outcome_id
        assert fetched.token_id == token.token_id
        assert fetched.outcome == TerminalOutcome.SUCCESS
        assert fetched.path == TerminalPath.DEFAULT_FLOW
        assert fetched.sink_name == "output"
        assert fetched.completed is True

    def test_records_failed_outcome_with_error_hash(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.UNROUTED,
            error_hash=fake_error_hash("err-hash-abc"),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        fetched = factory.data_flow.get_token_outcome(token.token_id)
        assert fetched is not None
        assert fetched.outcome == TerminalOutcome.FAILURE
        assert fetched.path == TerminalPath.UNROUTED
        assert fetched.error_hash == fake_error_hash("err-hash-abc")
        assert fetched.completed is True

    def test_records_quarantined_outcome(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.QUARANTINED_AT_SOURCE,
            error_hash=fake_error_hash("quarantine-hash"),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        fetched = factory.data_flow.get_token_outcome(token.token_id)
        assert fetched is not None
        assert fetched.outcome == TerminalOutcome.FAILURE
        assert fetched.path == TerminalPath.QUARANTINED_AT_SOURCE
        assert fetched.completed is True

    def test_records_routed_outcome(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.GATE_ROUTED,
            sink_name="reject",
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        fetched = factory.data_flow.get_token_outcome(token.token_id)
        assert fetched is not None
        assert fetched.outcome == TerminalOutcome.SUCCESS
        assert fetched.path == TerminalPath.GATE_ROUTED
        assert fetched.sink_name == "reject"

    def test_records_consumed_in_batch_outcome(self):
        _db, factory = _setup()
        batch_id = _make_batch(factory, batch_id="batch-42")
        _row, token = _make_row(factory)
        factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.TRANSIENT,
            path=TerminalPath.BATCH_CONSUMED,
            batch_id=batch_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        fetched = factory.data_flow.get_token_outcome(token.token_id)
        assert fetched is not None
        assert fetched.outcome == TerminalOutcome.TRANSIENT
        assert fetched.path == TerminalPath.BATCH_CONSUMED
        assert fetched.batch_id == "batch-42"

    def test_records_buffered_outcome(self):
        _db, factory = _setup()
        batch_id = _make_batch(factory, batch_id="batch-pending")
        _row, token = _make_row(factory)
        factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=None,
            path=TerminalPath.BUFFERED,
            batch_id=batch_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        fetched = factory.data_flow.get_token_outcome(token.token_id)
        assert fetched is not None
        assert fetched.outcome is None
        assert fetched.path == TerminalPath.BUFFERED
        assert fetched.completed is False

    def test_records_outcome_with_context(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="output",
            context={"reason": "all good"},
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        fetched = factory.data_flow.get_token_outcome(token.token_id)
        assert fetched is not None
        assert fetched.context_json is not None

    def test_recorded_at_is_set(self):
        _db, factory = _setup()
        _row, token = _make_row(factory)
        factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="output",
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        fetched = factory.data_flow.get_token_outcome(token.token_id)
        assert fetched is not None
        assert fetched.recorded_at is not None


class TestRecordTokenOutcomeAtomicity:
    """Cross-table validation and outcome insertion share one write boundary."""

    def test_repository_owned_call_threads_one_write_connection_through_validation(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _db, factory = _setup()
        _row, token = _make_row(factory)
        member_token = leader_coordination_token(factory, "run-1").membership
        work_item = claim_test_work_item(factory, member_token=member_token, token_id=token.token_id, node_id=None)
        outcomes = factory.data_flow.outcomes
        ownership_connections: list[Connection | None] = []
        invariant_connections: list[Connection | None] = []
        original_ownership = outcomes._ownership.validate_token_run_ownership
        original_invariants = outcomes._validate_cross_table_invariants

        def capture_ownership(ref: TokenRef, *, conn: Connection | None = None) -> None:
            ownership_connections.append(conn)
            original_ownership(ref, conn=conn)

        def capture_invariants(
            ref: TokenRef,
            outcome: TerminalOutcome | None,
            path: TerminalPath,
            *,
            sink_name: str | None,
            sink_node_id: str | None,
            artifact_id: str | None,
            conn: Connection | None = None,
            lock_witnesses: bool = True,
        ) -> None:
            invariant_connections.append(conn)
            original_invariants(
                ref,
                outcome,
                path,
                sink_name=sink_name,
                sink_node_id=sink_node_id,
                artifact_id=artifact_id,
                conn=conn,
                lock_witnesses=lock_witnesses,
            )

        monkeypatch.setattr(outcomes._ownership, "validate_token_run_ownership", capture_ownership)
        monkeypatch.setattr(outcomes, "_validate_cross_table_invariants", capture_invariants)

        factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="output",
            member_token=member_token,
            work_item=work_item,
        )

        assert ownership_connections == invariant_connections
        assert len(ownership_connections) == 1
        assert ownership_connections[0] is not None

    def test_injected_failure_rolls_back_validation_side_effect_and_outcome(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db, factory = _setup()
        _row, token = _make_row(factory)
        member_token = leader_coordination_token(factory, "run-1").membership
        work_item = claim_test_work_item(factory, member_token=member_token, token_id=token.token_id, node_id=None)
        register_test_node(factory.data_flow, "run-1", "sink-atomic", node_type=NodeType.SINK, plugin_name="sink")
        state = factory.execution.begin_node_state(
            token_id=token.token_id,
            node_id="sink-atomic",
            member_token=leader_coordination_token(factory, "run-1").membership,
            step_index=0,
            input_data={},
        )
        outcomes = factory.data_flow.outcomes
        original_invariants = outcomes._validate_cross_table_invariants

        def fail_after_validation_write(
            ref: TokenRef,
            outcome: TerminalOutcome | None,
            path: TerminalPath,
            *,
            sink_name: str | None,
            sink_node_id: str | None,
            artifact_id: str | None,
            conn: Connection | None = None,
            lock_witnesses: bool = True,
        ) -> None:
            original_invariants(
                ref,
                outcome,
                path,
                sink_name=sink_name,
                sink_node_id=sink_node_id,
                artifact_id=artifact_id,
                conn=conn,
                lock_witnesses=lock_witnesses,
            )
            mutation = (
                update(node_states_table)
                .where(node_states_table.c.state_id == state.state_id)
                .values(status=NodeStateStatus.COMPLETED.value)
            )
            assert conn is not None
            conn.execute(mutation)
            raise RuntimeError("injected after cross-table validation")

        monkeypatch.setattr(outcomes, "_validate_cross_table_invariants", fail_after_validation_write)

        with pytest.raises(RuntimeError, match="injected after cross-table validation"):
            factory.data_flow.record_token_outcome(
                ref=TokenRef(token_id=token.token_id, run_id="run-1"),
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.DEFAULT_FLOW,
                sink_name="output",
                member_token=member_token,
                work_item=work_item,
            )

        with db.read_only_connection() as conn:
            persisted_status = conn.execute(
                select(node_states_table.c.status).where(node_states_table.c.state_id == state.state_id)
            ).scalar_one()
            persisted_outcomes = conn.execute(
                select(token_outcomes_table.c.outcome_id).where(token_outcomes_table.c.token_id == token.token_id)
            ).all()
        assert persisted_status == NodeStateStatus.OPEN.value
        assert persisted_outcomes == []

    def test_caller_supplied_connection_carries_validation_insert_and_outer_rollback(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db, factory = _setup()
        _row, token = _make_row(factory)
        outcomes = factory.data_flow.outcomes
        seen_connections: list[Connection | None] = []
        original_invariants = outcomes._validate_cross_table_invariants

        def capture_invariants(
            ref: TokenRef,
            outcome: TerminalOutcome | None,
            path: TerminalPath,
            *,
            sink_name: str | None,
            sink_node_id: str | None,
            artifact_id: str | None,
            conn: Connection | None = None,
            lock_witnesses: bool = True,
        ) -> None:
            seen_connections.append(conn)
            original_invariants(
                ref,
                outcome,
                path,
                sink_name=sink_name,
                sink_node_id=sink_node_id,
                artifact_id=artifact_id,
                conn=conn,
                lock_witnesses=lock_witnesses,
            )

        monkeypatch.setattr(outcomes, "_validate_cross_table_invariants", capture_invariants)

        with (
            pytest.raises(RuntimeError, match="outer transaction rollback"),
            fenced_leader_transaction(
                db.engine,
                token=leader_coordination_token(factory, "run-1"),
                window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                verb="test_outcome_outer_rollback",
            ) as caller_conn,
        ):
            factory.data_flow.outcomes.record_token_outcome_on(
                ref=TokenRef(token_id=token.token_id, run_id="run-1"),
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.DEFAULT_FLOW,
                sink_name="output",
                context_json=None,
                conn=caller_conn,
            )
            assert seen_connections == [caller_conn]
            raise RuntimeError("outer transaction rollback")

        with db.read_only_connection() as conn:
            persisted_outcomes = conn.execute(
                select(token_outcomes_table.c.outcome_id).where(token_outcomes_table.c.token_id == token.token_id)
            ).all()
        assert persisted_outcomes == []

    def test_context_serialization_failure_opens_no_owned_write_transaction(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _db, factory = _setup()
        _row, token = _make_row(factory)
        member_token = leader_coordination_token(factory, "run-1").membership
        work_item = claim_test_work_item(factory, member_token=member_token, token_id=token.token_id, node_id=None)
        opened_transactions: list[bool] = []
        original_begin_write = run_coordination_repository.begin_write

        def track_begin_write(engine):
            opened_transactions.append(True)
            return original_begin_write(engine)

        monkeypatch.setattr(run_coordination_repository, "begin_write", track_begin_write)

        with pytest.raises(ValueError, match="Cannot canonicalize non-finite float"):
            factory.data_flow.record_token_outcome(
                ref=TokenRef(token_id=token.token_id, run_id="run-1"),
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.DEFAULT_FLOW,
                sink_name="output",
                context={"invalid": float("nan")},
                member_token=member_token,
                work_item=work_item,
            )

        assert opened_transactions == []
        assert factory.data_flow.get_token_outcome(token.token_id) is None

    def test_repository_owned_begin_failure_uses_landscape_error_taxonomy(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _db, factory = _setup()
        _row, token = _make_row(factory)
        member_token = leader_coordination_token(factory, "run-1").membership
        work_item = claim_test_work_item(factory, member_token=member_token, token_id=token.token_id, node_id=None)

        @contextmanager
        def fail_begin(engine, **options):
            raise OperationalError("BEGIN IMMEDIATE", {}, RuntimeError("injected begin failure"))
            yield  # pragma: no cover - contextmanager shape only

        monkeypatch.setattr(run_coordination_repository, "begin_write", fail_begin)

        with pytest.raises(LandscapeRecordError, match=r"transaction boundary.*OperationalError") as exc_info:
            factory.data_flow.record_token_outcome(
                ref=TokenRef(token_id=token.token_id, run_id="run-1"),
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.DEFAULT_FLOW,
                sink_name="output",
                member_token=member_token,
                work_item=work_item,
            )

        assert isinstance(exc_info.value.__cause__, OperationalError)
        assert factory.data_flow.get_token_outcome(token.token_id) is None

    def test_repository_owned_commit_failure_rolls_back_and_uses_landscape_error_taxonomy(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _db, factory = _setup()
        _row, token = _make_row(factory)
        member_token = leader_coordination_token(factory, "run-1").membership
        work_item = claim_test_work_item(factory, member_token=member_token, token_id=token.token_id, node_id=None)
        original_begin_write = run_coordination_repository.begin_write

        @contextmanager
        def fail_commit(engine, **options):
            with original_begin_write(engine, **options) as conn:
                yield conn
                raise OperationalError("COMMIT", {}, RuntimeError("injected commit failure"))

        monkeypatch.setattr(run_coordination_repository, "begin_write", fail_commit)

        with pytest.raises(LandscapeRecordError, match=r"transaction boundary.*OperationalError") as exc_info:
            factory.data_flow.record_token_outcome(
                ref=TokenRef(token_id=token.token_id, run_id="run-1"),
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.DEFAULT_FLOW,
                sink_name="output",
                member_token=member_token,
                work_item=work_item,
            )

        assert isinstance(exc_info.value.__cause__, OperationalError)
        assert factory.data_flow.get_token_outcome(token.token_id) is None

    def test_caller_owned_commit_failure_remains_the_callers_raw_boundary_error(self) -> None:
        db, factory = _setup()
        _row, token = _make_row(factory)

        @contextmanager
        def caller_transaction_with_commit_failure():
            with fenced_leader_transaction(
                db.engine,
                token=leader_coordination_token(factory, "run-1"),
                window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
                verb="test_outcome_caller_commit_failure",
            ) as conn:
                yield conn
                raise OperationalError("COMMIT", {}, RuntimeError("caller-owned commit failure"))

        with (
            pytest.raises(OperationalError, match="caller-owned commit failure"),
            caller_transaction_with_commit_failure() as caller_conn,
        ):
            factory.data_flow.outcomes.record_token_outcome_on(
                ref=TokenRef(token_id=token.token_id, run_id="run-1"),
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.DEFAULT_FLOW,
                sink_name="output",
                context_json=None,
                conn=caller_conn,
            )

        assert factory.data_flow.get_token_outcome(token.token_id) is None


class TestGetTokenOutcome:
    """Tests for DataFlowRepository.get_token_outcome."""

    def test_returns_none_for_unknown_token(self):
        _db, factory = _setup()
        result = factory.data_flow.get_token_outcome("nonexistent-token-id")
        assert result is None

    def test_returns_terminal_preferred_over_non_terminal(self):
        _db, factory = _setup()
        batch_id = _make_batch(factory)
        _row, token = _make_row(factory)
        # Record non-terminal first
        factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=None,
            path=TerminalPath.BUFFERED,
            batch_id=batch_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        # Then record terminal
        factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="output",
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        fetched = factory.data_flow.get_token_outcome(token.token_id)
        assert fetched is not None
        assert fetched.outcome == TerminalOutcome.SUCCESS
        assert fetched.path == TerminalPath.DEFAULT_FLOW
        assert fetched.completed is True

    def test_returns_non_terminal_when_no_terminal_exists(self):
        _db, factory = _setup()
        batch_id = _make_batch(factory)
        _row, token = _make_row(factory)
        factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=None,
            path=TerminalPath.BUFFERED,
            batch_id=batch_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        fetched = factory.data_flow.get_token_outcome(token.token_id)
        assert fetched is not None
        assert fetched.outcome is None
        assert fetched.path == TerminalPath.BUFFERED
        assert fetched.completed is False

    def test_terminal_preferred_regardless_of_insertion_order(self):
        _db, factory = _setup()
        batch_id = _make_batch(factory)
        _row, token = _make_row(factory)
        # Record terminal first
        factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="output",
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        # Then record non-terminal
        factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=None,
            path=TerminalPath.BUFFERED,
            batch_id=batch_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        fetched = factory.data_flow.get_token_outcome(token.token_id)
        assert fetched is not None
        assert fetched.outcome == TerminalOutcome.SUCCESS
        assert fetched.path == TerminalPath.DEFAULT_FLOW
        assert fetched.completed is True


class TestGetTokenOutcomesForRow:
    """Tests for DataFlowRepository.get_token_outcomes_for_row."""

    def test_returns_empty_list_when_no_outcomes(self):
        _db, factory = _setup()
        row, _token = _make_row(factory)
        outcomes = factory.data_flow.get_token_outcomes_for_row(run_id="run-1", row_id=row.row_id)
        assert outcomes == []

    def test_returns_all_outcomes_for_row(self):
        _db, factory = _setup()
        row, token_a = _make_row(factory, row_index=0)
        token_b = factory.data_flow.create_token(row.row_id, coordination_token=leader_coordination_token(factory, row.run_id))
        factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token_a.token_id, run_id="run-1"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="output",
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token_a.token_id, node_id=None
            ),
        )
        factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token_b.token_id, run_id="run-1"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.GATE_ROUTED,
            sink_name="reject",
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token_b.token_id, node_id=None
            ),
        )
        outcomes = factory.data_flow.get_token_outcomes_for_row(run_id="run-1", row_id=row.row_id)
        assert len(outcomes) == 2
        pairs = {(o.outcome, o.path) for o in outcomes}
        assert (TerminalOutcome.SUCCESS, TerminalPath.DEFAULT_FLOW) in pairs
        assert (TerminalOutcome.SUCCESS, TerminalPath.GATE_ROUTED) in pairs

    def test_does_not_return_outcomes_from_other_rows(self):
        _db, factory = _setup()
        row_a, token_a = _make_row(factory, row_index=0)
        _row_b, token_b = _make_row(factory, row_index=1)
        factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token_a.token_id, run_id="run-1"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="output",
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token_a.token_id, node_id=None
            ),
        )
        factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token_b.token_id, run_id="run-1"),
            outcome=TerminalOutcome.FAILURE,
            path=TerminalPath.UNROUTED,
            error_hash=fake_error_hash("err-hash"),
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token_b.token_id, node_id=None
            ),
        )
        outcomes_a = factory.data_flow.get_token_outcomes_for_row(run_id="run-1", row_id=row_a.row_id)
        assert len(outcomes_a) == 1
        assert outcomes_a[0].outcome == TerminalOutcome.SUCCESS
        assert outcomes_a[0].path == TerminalPath.DEFAULT_FLOW

    def test_returns_empty_for_nonexistent_row(self):
        _db, factory = _setup()
        outcomes = factory.data_flow.get_token_outcomes_for_row(run_id="run-1", row_id="no-such-row")
        assert outcomes == []

    def test_returns_multiple_outcomes_per_token(self):
        _db, factory = _setup()
        batch_id = _make_batch(factory)
        row, token = _make_row(factory, row_index=0)
        factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=None,
            path=TerminalPath.BUFFERED,
            batch_id=batch_id,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="output",
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        outcomes = factory.data_flow.get_token_outcomes_for_row(run_id="run-1", row_id=row.row_id)
        assert len(outcomes) == 2

    def test_does_not_return_outcomes_from_other_runs(self):
        _db_a, factory_a = _setup(run_id="run-A")
        row_a, token_a = _make_row(factory_a, run_id="run-A", row_index=0)
        factory_a.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token_a.token_id, run_id="run-A"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="output",
            member_token=leader_coordination_token(factory_a, "run-A").membership,
            work_item=claim_test_work_item(
                factory_a, member_token=leader_coordination_token(factory_a, "run-A").membership, token_id=token_a.token_id, node_id=None
            ),
        )
        # Query with a different run_id
        outcomes = factory_a.data_flow.get_token_outcomes_for_row(run_id="run-B", row_id=row_a.row_id)
        assert outcomes == []


# ===========================================================================
# Regression tests: P1-2026-02-14 cross-run contamination prevention
# ===========================================================================


def _setup_two_runs() -> tuple[LandscapeDB, RecorderFactory]:
    """Set up a shared database with two runs, each with a source and aggregation node."""
    db = make_landscape_db()
    factory = make_factory(db)

    # Run A
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-A")
    factory.data_flow.register_node(
        coordination_token=leader_coordination_token(factory, "run-A"),
        plugin_name="csv",
        node_type=NodeType.SOURCE,
        plugin_version="1.0",
        config={},
        node_id="source-0",
        schema_config=_DYNAMIC_SCHEMA,
    )
    factory.data_flow.register_node(
        coordination_token=leader_coordination_token(factory, "run-A"),
        plugin_name="count_agg",
        node_type=NodeType.AGGREGATION,
        plugin_version="1.0",
        config={},
        node_id="agg-0",
        schema_config=_DYNAMIC_SCHEMA,
    )

    # Run B
    factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-B")
    factory.data_flow.register_node(
        coordination_token=leader_coordination_token(factory, "run-B"),
        plugin_name="csv",
        node_type=NodeType.SOURCE,
        plugin_version="1.0",
        config={},
        node_id="source-0",
        schema_config=_DYNAMIC_SCHEMA,
    )
    factory.data_flow.register_node(
        coordination_token=leader_coordination_token(factory, "run-B"),
        plugin_name="count_agg",
        node_type=NodeType.AGGREGATION,
        plugin_version="1.0",
        config={},
        node_id="agg-0",
        schema_config=_DYNAMIC_SCHEMA,
    )

    return db, factory


class TestCrossRunContaminationPrevention:
    """P1-2026-02-14: Token lifecycle methods must crash on cross-run contamination.

    These tests verify that recording audit records under the wrong run_id
    raises AuditIntegrityError immediately, rather than silently corrupting
    the audit trail.
    """

    def test_record_token_outcome_rejects_wrong_run_id(self):
        """record_token_outcome must crash if token belongs to a different run."""
        _db, factory = _setup_two_runs()

        # Create row and token in run-A
        row_a = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-A"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "value"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        token_a = factory.data_flow.create_token(row_a.row_id, coordination_token=leader_coordination_token(factory, row_a.run_id))

        # Attempt to record outcome under run-B -- must crash
        with pytest.raises(AuditIntegrityError, match="token reference does not belong to the claimed work item"):
            factory.data_flow.record_token_outcome(
                ref=TokenRef(token_id=token_a.token_id, run_id="run-B"),
                outcome=TerminalOutcome.SUCCESS,
                path=TerminalPath.DEFAULT_FLOW,
                sink_name="output",
                member_token=leader_coordination_token(factory, token_a.run_id).membership,
                work_item=claim_test_work_item(
                    factory,
                    member_token=leader_coordination_token(factory, token_a.run_id).membership,
                    token_id=token_a.token_id,
                    node_id=None,
                ),
            )

        with _db.read_only_connection() as conn:
            assert conn.execute(select(token_outcomes_table.c.outcome_id)).all() == []

    def test_record_token_outcome_accepts_correct_run_id(self):
        """record_token_outcome must succeed when run_id matches token ownership."""
        _db, factory = _setup_two_runs()

        row_a = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-A"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "value"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        token_a = factory.data_flow.create_token(row_a.row_id, coordination_token=leader_coordination_token(factory, row_a.run_id))

        # Recording with the correct run_id should succeed
        outcome_id = factory.data_flow.record_token_outcome(
            ref=TokenRef(token_id=token_a.token_id, run_id="run-A"),
            outcome=TerminalOutcome.SUCCESS,
            path=TerminalPath.DEFAULT_FLOW,
            sink_name="output",
            member_token=leader_coordination_token(factory, "run-A").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-A").membership, token_id=token_a.token_id, node_id=None
            ),
        )
        assert outcome_id is not None

    def test_fork_token_rejects_wrong_run_id(self):
        """fork_token must crash if parent token belongs to a different run."""
        _db, factory = _setup_two_runs()

        row_a = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-A"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "value"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        token_a = factory.data_flow.create_token(row_a.row_id, coordination_token=leader_coordination_token(factory, row_a.run_id))

        with pytest.raises(AuditIntegrityError, match="Cross-run contamination"):
            factory.data_flow.fork_token(
                parent_ref=TokenRef(token_id=token_a.token_id, run_id="run-B"),
                row_id=row_a.row_id,
                branches=["path-a", "path-b"],
                member_token=leader_coordination_token(factory, token_a.run_id).membership,
                work_item=claim_test_work_item(
                    factory,
                    member_token=leader_coordination_token(factory, token_a.run_id).membership,
                    token_id=token_a.token_id,
                    node_id=None,
                ),
            )

        with _db.read_only_connection() as conn:
            assert conn.execute(select(token_parents_table.c.token_id)).all() == []
            assert conn.execute(select(group_records_table.c.group_id)).all() == []
            assert conn.execute(select(token_outcomes_table.c.outcome_id)).all() == []

    def test_fork_token_rejects_wrong_row_id(self):
        """fork_token must crash if parent token belongs to a different row."""
        _db, factory = _setup_two_runs()

        row_a = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-A"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "value-a"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        row_b = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-A"),
            source_node_id="source-0",
            row_index=1,
            data={"col": "value-b"},
            source_row_index=1,
            ingest_sequence=1,
        )[0]
        token_a = factory.data_flow.create_token(row_a.row_id, coordination_token=leader_coordination_token(factory, row_a.run_id))

        with pytest.raises(AuditIntegrityError, match="Cross-row lineage"):
            factory.data_flow.fork_token(
                parent_ref=TokenRef(token_id=token_a.token_id, run_id="run-A"),
                row_id=row_b.row_id,
                branches=["path-a"],
                member_token=leader_coordination_token(factory, "run-A").membership,
                work_item=claim_test_work_item(
                    factory, member_token=leader_coordination_token(factory, "run-A").membership, token_id=token_a.token_id, node_id=None
                ),
            )

    def test_fork_token_accepts_correct_ownership(self):
        """fork_token must succeed when run_id and row_id match parent token."""
        _db, factory = _setup_two_runs()

        row_a = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-A"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "value"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        token_a = factory.data_flow.create_token(row_a.row_id, coordination_token=leader_coordination_token(factory, row_a.run_id))

        children, fg = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=token_a.token_id, run_id="run-A"),
            row_id=row_a.row_id,
            branches=["path-a", "path-b"],
            member_token=leader_coordination_token(factory, "run-A").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-A").membership, token_id=token_a.token_id, node_id=None
            ),
        )
        assert len(children) == 2
        assert fg is not None

    def test_expand_token_rejects_wrong_run_id(self):
        """expand_token must crash if parent token belongs to a different run."""
        _db, factory = _setup_two_runs()

        row_a = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-A"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "value"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        token_a = factory.data_flow.create_token(row_a.row_id, coordination_token=leader_coordination_token(factory, row_a.run_id))

        with pytest.raises(AuditIntegrityError, match="Cross-run contamination"):
            factory.data_flow.expand_token(
                parent_ref=TokenRef(token_id=token_a.token_id, run_id="run-B"),
                row_id=row_a.row_id,
                child_payloads=[{"item": i} for i in range(3)],
                output_contract=_MINIMAL_CONTRACT,
                member_token=leader_coordination_token(factory, "run-B").membership,
            )

    def test_expand_token_rejects_wrong_row_id(self):
        """expand_token must crash if parent token belongs to a different row."""
        _db, factory = _setup_two_runs()

        row_a = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-A"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "value-a"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        row_b = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-A"),
            source_node_id="source-0",
            row_index=1,
            data={"col": "value-b"},
            source_row_index=1,
            ingest_sequence=1,
        )[0]
        token_a = factory.data_flow.create_token(row_a.row_id, coordination_token=leader_coordination_token(factory, row_a.run_id))

        with pytest.raises(AuditIntegrityError, match="Cross-row lineage"):
            factory.data_flow.expand_token(
                parent_ref=TokenRef(token_id=token_a.token_id, run_id="run-A"),
                row_id=row_b.row_id,
                child_payloads=[{"item": 1}, {"item": 2}],
                output_contract=_MINIMAL_CONTRACT,
                member_token=leader_coordination_token(factory, "run-A").membership,
            )

    def test_expand_token_accepts_correct_ownership(self):
        """expand_token must succeed when run_id and row_id match parent token."""
        _db, factory = _setup_two_runs()

        row_a = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-A"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "value"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        token_a = factory.data_flow.create_token(row_a.row_id, coordination_token=leader_coordination_token(factory, row_a.run_id))

        children, eg = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=token_a.token_id, run_id="run-A"),
            row_id=row_a.row_id,
            child_payloads=[{"item": i} for i in range(3)],
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, "run-A").membership,
        )
        assert len(children) == 3
        assert eg is not None

    def test_coalesce_tokens_rejects_cross_run_parents(self):
        """coalesce_tokens must crash if parent tokens belong to different runs."""
        _db, factory = _setup_two_runs()

        row_a = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-A"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "value-a"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        token_a = factory.data_flow.create_token(row_a.row_id, coordination_token=leader_coordination_token(factory, row_a.run_id))

        row_b = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-B"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "value-b"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        token_b = factory.data_flow.create_token(row_b.row_id, coordination_token=leader_coordination_token(factory, row_b.run_id))

        # token_a belongs to run-A, token_b belongs to run-B
        # coalesce requires row_id match, so this will fail on row ownership first
        with pytest.raises(AuditIntegrityError):
            factory.data_flow.coalesce_tokens(
                coalesce_node_id="merge",
                step_in_pipeline=1,
                parent_refs=[TokenRef(token_id=token_a.token_id, run_id="run-A"), TokenRef(token_id=token_b.token_id, run_id="run-B")],
                row_id=row_a.row_id,
                merged_payload={"merged": True},
                merged_contract=_MINIMAL_CONTRACT,
                coordination_token=leader_coordination_token(factory, "run-A"),
            )

    def test_coalesce_tokens_rejects_wrong_row_id(self):
        """coalesce_tokens must crash if parent token belongs to a different row."""
        _db, factory = _setup_two_runs()

        row_a = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-A"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "value-a"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        row_b = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-A"),
            source_node_id="source-0",
            row_index=1,
            data={"col": "value-b"},
            source_row_index=1,
            ingest_sequence=1,
        )[0]
        token_a = factory.data_flow.create_token(row_a.row_id, coordination_token=leader_coordination_token(factory, row_a.run_id))
        token_b = factory.data_flow.create_token(row_a.row_id, coordination_token=leader_coordination_token(factory, row_a.run_id))

        # Both tokens belong to row_a, but we say row_b
        with pytest.raises(AuditIntegrityError, match="Cross-row lineage"):
            factory.data_flow.coalesce_tokens(
                coalesce_node_id="merge",
                step_in_pipeline=1,
                parent_refs=[TokenRef(token_id=token_a.token_id, run_id="run-A"), TokenRef(token_id=token_b.token_id, run_id="run-A")],
                row_id=row_b.row_id,
                merged_payload={"merged": True},
                merged_contract=_MINIMAL_CONTRACT,
                coordination_token=leader_coordination_token(factory, "run-A"),
            )

    def test_coalesce_tokens_accepts_correct_ownership(self):
        """coalesce_tokens must succeed when all parents belong to the same row/run."""
        _db, factory = _setup_two_runs()

        row_a = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-A"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "value"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        token_a, token_b = _make_coalesce_parents(factory, row_a.row_id, ["a", "b"], run_id="run-A")

        merged = factory.data_flow.coalesce_tokens(
            coalesce_node_id="merge",
            step_in_pipeline=1,
            parent_refs=[TokenRef(token_id=token_a.token_id, run_id="run-A"), TokenRef(token_id=token_b.token_id, run_id="run-A")],
            row_id=row_a.row_id,
            merged_payload={"merged": True},
            merged_contract=_MINIMAL_CONTRACT,
            coordination_token=leader_coordination_token(factory, "run-A"),
        )
        assert merged.token_id is not None
        assert merged.run_id == "run-A"


class TestTokenRunIdConsistency:
    """P1-2026-02-14: Tokens must store run_id and derive it from their row.

    These tests verify that create_token correctly derives run_id from the
    row record and stores it, ensuring schema-level enforcement via composite FKs.
    """

    def test_create_token_stores_run_id(self):
        """create_token must derive and store run_id from the row's run."""
        _db, factory = _setup(run_id="run-1")
        row = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-1"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "value"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        token = factory.data_flow.create_token(row.row_id, coordination_token=leader_coordination_token(factory, row.run_id))
        assert token.run_id == "run-1"

    def test_create_token_for_nonexistent_row_crashes(self):
        """create_token must crash if the row_id does not exist (Tier 1 violation)."""
        _db, factory = _setup(run_id="run-1")
        with pytest.raises(AuditIntegrityError, match="does not exist"):
            factory.data_flow.create_token("nonexistent-row-id", coordination_token=leader_coordination_token(factory, "run-1"))

    def test_fork_children_have_run_id(self):
        """Forked child tokens must inherit run_id from parent."""
        _db, factory = _setup(run_id="run-1")
        row, token = _make_row(factory)
        children, _fg = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            branches=["path-a", "path-b"],
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        assert all(c.run_id == "run-1" for c in children)

    def test_expand_children_have_run_id(self):
        """Expanded child tokens must inherit run_id from parent."""
        _db, factory = _setup(run_id="run-1")
        row, token = _make_row(factory)
        children, _eg = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"item": i} for i in range(3)],
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )
        assert all(c.run_id == "run-1" for c in children)

    def test_coalesced_token_has_run_id(self):
        """Coalesced token must inherit run_id from parents."""
        _db, factory = _setup(run_id="run-1")
        row, _root = _make_row(factory, row_index=0)
        token_a, token_b = _make_coalesce_parents(factory, row.row_id, ["a", "b"])
        merged = factory.data_flow.coalesce_tokens(
            coalesce_node_id="merge",
            step_in_pipeline=1,
            parent_refs=[TokenRef(token_id=token_a.token_id, run_id="run-1"), TokenRef(token_id=token_b.token_id, run_id="run-1")],
            row_id=row.row_id,
            merged_payload={"merged": True},
            merged_contract=_MINIMAL_CONTRACT,
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        assert merged.run_id == "run-1"

    def test_token_roundtrip_preserves_run_id(self):
        """Token run_id should survive DB roundtrip via get_token."""
        _db, factory = _setup(run_id="run-1")
        row = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-1"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "value"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        token = factory.data_flow.create_token(row.row_id, coordination_token=leader_coordination_token(factory, row.run_id))
        fetched = factory.query.get_token(token.token_id)
        assert fetched is not None
        assert fetched.run_id == "run-1"

    def test_schema_composite_fk_prevents_cross_run_outcome(self):
        """Schema composite FK on token_outcomes must reject mismatched (token_id, run_id).

        Even if the application-level check were bypassed, the database constraint
        should reject the insert.
        """
        from sqlalchemy.exc import IntegrityError

        from elspeth.core.landscape._helpers import generate_id, now
        from elspeth.core.landscape.schema import token_outcomes_table

        db = make_landscape_db()
        factory = make_factory(db)

        # Set up run-A with row + token
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-A")
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, "run-A"),
            plugin_name="csv",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            node_id="source-0",
            schema_config=_DYNAMIC_SCHEMA,
        )
        row_a = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-A"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "value"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        token_a = factory.data_flow.create_token(row_a.row_id, coordination_token=leader_coordination_token(factory, row_a.run_id))

        # Set up run-B (but don't create any tokens in it)
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-B")
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, "run-B"),
            plugin_name="csv",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            node_id="source-0",
            schema_config=_DYNAMIC_SCHEMA,
        )

        # Try to insert directly into token_outcomes with mismatched (token_id, run_id)
        # token_a belongs to run-A, but we try to record under run-B
        # The composite FK should reject this
        with pytest.raises(IntegrityError), db.write_connection() as conn:
            conn.execute(
                token_outcomes_table.insert().values(
                    outcome_id=f"out_{generate_id()[:12]}",
                    run_id="run-B",
                    token_id=token_a.token_id,
                    outcome=TerminalOutcome.SUCCESS.value,
                    path=TerminalPath.DEFAULT_FLOW.value,
                    completed=1,
                    recorded_at=now(),
                    sink_name="output",
                )
            )

    def test_schema_composite_fk_prevents_cross_run_node_state(self):
        """Schema composite FK on node_states must reject mismatched (token_id, run_id).

        The composite ForeignKeyConstraint on node_states ensures that a node_state
        row cannot reference a token from a different run, preventing cross-run
        contamination in the audit trail.
        """
        from sqlalchemy.exc import IntegrityError

        from elspeth.core.landscape._helpers import generate_id, now
        from elspeth.core.landscape.schema import node_states_table

        db = make_landscape_db()
        factory = make_factory(db)

        # Set up run-A with row + token
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-A")
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, "run-A"),
            plugin_name="csv",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            node_id="source-0",
            schema_config=_DYNAMIC_SCHEMA,
        )
        row_a = factory.data_flow.create_row_with_token(
            coordination_token=leader_coordination_token(factory, "run-A"),
            source_node_id="source-0",
            row_index=0,
            data={"col": "value"},
            source_row_index=0,
            ingest_sequence=0,
        )[0]
        token_a = factory.data_flow.create_token(row_a.row_id, coordination_token=leader_coordination_token(factory, row_a.run_id))

        # Set up run-B with its own node (but no tokens)
        factory.run_lifecycle.begin_run(config={}, canonical_version="v1", run_id="run-B")
        factory.data_flow.register_node(
            coordination_token=leader_coordination_token(factory, "run-B"),
            plugin_name="csv",
            node_type=NodeType.SOURCE,
            plugin_version="1.0",
            config={},
            node_id="source-0",
            schema_config=_DYNAMIC_SCHEMA,
        )

        # Try to insert a node_state with token_id from run-A but run_id from run-B
        # The composite FK should reject this
        with pytest.raises(IntegrityError), db.write_connection() as conn:
            conn.execute(
                node_states_table.insert().values(
                    state_id=f"state_{generate_id()[:12]}",
                    run_id="run-B",
                    token_id=token_a.token_id,
                    node_id="source-0",
                    step_index=0,
                    attempt=1,
                    claim_first_attempt=0,
                    status="open",
                    input_hash=fake_sha256("fake-hash"),
                    started_at=now(),
                )
            )


def _frames_for(db: LandscapeDB, token_id: str, run_id: str = "run-1") -> list[tuple[int, str, str, str]]:
    with db.engine.connect() as conn:
        rows = conn.execute(
            select(
                token_lineage_frames_table.c.depth,
                token_lineage_frames_table.c.kind,
                token_lineage_frames_table.c.group_id,
                token_lineage_frames_table.c.member_key,
            )
            .where(token_lineage_frames_table.c.token_id == token_id)
            .where(token_lineage_frames_table.c.run_id == run_id)
            .order_by(token_lineage_frames_table.c.depth)
        ).fetchall()
    return [(int(r.depth), str(r.kind), str(r.group_id), str(r.member_key)) for r in rows]


def _group_record(db: LandscapeDB, group_id: str, run_id: str = "run-1"):
    with db.engine.connect() as conn:
        return conn.execute(
            select(group_records_table).where(group_records_table.c.run_id == run_id).where(group_records_table.c.group_id == group_id)
        ).one_or_none()


class TestUnifiedLineageWriters:
    def test_fork_writes_child_frames_and_group_record(self) -> None:
        db, factory = _setup()
        _row, parent = _make_row(factory)
        children, fork_group_id = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=parent.token_id, run_id="run-1"),
            row_id=parent.row_id,
            branches=["a", "b"],
            step_in_pipeline=1,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=parent.token_id, node_id=None
            ),
        )
        for child, branch in zip(children, ["a", "b"], strict=True):
            assert _frames_for(db, child.token_id) == [(0, "fork", fork_group_id, branch)]
        record = _group_record(db, fork_group_id)
        assert record is not None
        assert (record.kind, record.opener_token_id, record.member_count) == ("fork", parent.token_id, 2)

    def test_expand_child_frames_stack_on_parent_frames(self) -> None:
        db, factory = _setup()
        _row, root = _make_row(factory)
        (branch_child, _other), fork_group_id = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=root.token_id, run_id="run-1"),
            row_id=root.row_id,
            branches=["a", "b"],
            step_in_pipeline=1,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=root.token_id, node_id=None
            ),
        )
        children, expand_group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=branch_child.token_id, run_id="run-1"),
            row_id=root.row_id,
            child_payloads=[{"v": 1}, {"v": 2}],
            output_contract=_MINIMAL_CONTRACT,
            step_in_pipeline=2,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )
        for child in children:
            assert _frames_for(db, child.token_id) == [
                (0, "fork", fork_group_id, "a"),
                (1, "expand", expand_group_id, child.token_id),
            ]
        record = _group_record(db, expand_group_id)
        assert record is not None
        assert (record.kind, record.opener_token_id, record.member_count) == ("expand", branch_child.token_id, 2)

    def test_fork_replay_does_not_double_mint(self) -> None:
        db, factory = _setup()
        _row, parent = _make_row(factory)
        ref = TokenRef(token_id=parent.token_id, run_id="run-1")
        _children, fork_group_id = factory.data_flow.fork_token(
            parent_ref=ref,
            row_id=parent.row_id,
            branches=["a", "b"],
            step_in_pipeline=1,
            member_token=leader_coordination_token(factory, ref.run_id).membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, ref.run_id).membership, token_id=ref.token_id, node_id=None
            ),
        )
        replayed, replay_group = factory.data_flow.fork_token(
            parent_ref=ref,
            row_id=parent.row_id,
            branches=["a", "b"],
            step_in_pipeline=1,
            member_token=leader_coordination_token(factory, ref.run_id).membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, ref.run_id).membership, token_id=ref.token_id, node_id=None
            ),
        )
        assert replay_group == fork_group_id
        with db.engine.connect() as conn:
            count = conn.execute(select(func.count()).select_from(group_records_table)).scalar()
        assert count == 1
        assert _frames_for(db, replayed[0].token_id) == [(0, "fork", fork_group_id, "a")]

    def test_coalesce_pops_the_shared_fork_frame(self) -> None:
        db, factory = _setup()
        _row, parent = _make_row(factory)
        children, _fork_group_id = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=parent.token_id, run_id="run-1"),
            row_id=parent.row_id,
            branches=["a", "b"],
            step_in_pipeline=1,
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=parent.token_id, node_id=None
            ),
        )
        merged = factory.data_flow.coalesce_tokens(
            parent_refs=[TokenRef(token_id=c.token_id, run_id="run-1") for c in children],
            row_id=parent.row_id,
            merged_payload={"v": 1},
            merged_contract=_MINIMAL_CONTRACT,
            coalesce_node_id="agg-0",
            step_in_pipeline=2,
            coordination_token=leader_coordination_token(factory, "run-1"),
        )
        assert _frames_for(db, merged.token_id) == []  # depth-1 fork popped to empty path

    def test_coalesce_refuses_parents_without_fork_frames(self) -> None:
        _db, factory = _setup()
        row_a, tok_a = _make_row(factory, row_index=0)
        tok_b = factory.data_flow.create_token(row_a.row_id, coordination_token=leader_coordination_token(factory, row_a.run_id))
        with pytest.raises(AuditIntegrityError, match="innermost FORK"):
            factory.data_flow.coalesce_tokens(
                parent_refs=[TokenRef(token_id=tok_a.token_id, run_id="run-1"), TokenRef(token_id=tok_b.token_id, run_id="run-1")],
                row_id=row_a.row_id,
                merged_payload={"v": 1},
                merged_contract=_MINIMAL_CONTRACT,
                coalesce_node_id="agg-0",
                step_in_pipeline=2,
                coordination_token=leader_coordination_token(factory, "run-1"),
            )

    def test_create_token_lineage_frames_seam_for_crafted_tokens(self) -> None:
        db, factory = _setup()
        row, _tok = _make_row(factory)
        crafted = factory.data_flow.create_token(
            row.row_id,
            lineage_path=(LineageFrame(kind=FrameKind.FORK, group_id="fg-crafted", member_key="a"),),
            coordination_token=leader_coordination_token(factory, row.run_id),
        )
        assert _frames_for(db, crafted.token_id) == [(0, "fork", "fg-crafted", "a")]

    def test_record_empty_expansion_mints_zero_member_group_idempotently(self) -> None:
        db, factory = _setup()
        _row, parent = _make_row(factory)
        ref = TokenRef(token_id=parent.token_id, run_id="run-1")
        group_id = factory.data_flow.record_empty_expansion(ref, member_token=leader_coordination_token(factory, ref.run_id).membership)
        assert (
            factory.data_flow.record_empty_expansion(ref, member_token=leader_coordination_token(factory, ref.run_id).membership)
            == group_id
        )  # re-driven claim
        record = _group_record(db, group_id)
        assert record is not None
        assert (record.kind, record.opener_token_id, record.member_count) == ("expand", parent.token_id, 0)

    def test_record_empty_expansion_refuses_divergent_replay(self) -> None:
        _db, factory = _setup()
        _row, parent = _make_row(factory)
        ref = TokenRef(token_id=parent.token_id, run_id="run-1")
        factory.data_flow.expand_token(
            parent_ref=ref,
            row_id=parent.row_id,
            child_payloads=[{"v": 1}],
            output_contract=_MINIMAL_CONTRACT,
            step_in_pipeline=1,
            member_token=leader_coordination_token(factory, ref.run_id).membership,
        )
        with pytest.raises(AuditIntegrityError, match="divergent empty-expansion"):
            factory.data_flow.record_empty_expansion(ref, member_token=leader_coordination_token(factory, ref.run_id).membership)


def _craft_row_union_release_witness(db: LandscapeDB, *, run_id: str, row_id: str, token_id: str) -> None:
    """Write a token_work_items row with row_union_name set and a non-BLOCKED
    status — the durable witness _row_union_release_witness checks for
    (ruling 27's sanctioned relief in _assert_parent_lineage). A crafted row,
    not a real row_union run: only the witness predicate's own columns are
    populated with real ownership (run_id/token_id/row_id); the rest are
    inert filler satisfying NOT NULL/FK constraints."""
    now = datetime.now(UTC)
    with db.write_connection() as conn:
        conn.execute(
            token_work_items_table.insert().values(
                work_item_id=f"wi-{token_id}",
                run_id=run_id,
                token_id=token_id,
                row_id=row_id,
                step_index=0,
                ingest_sequence=0,
                row_payload_json="{}",
                status=TokenWorkStatus.TERMINAL.value,
                lineage_path_json="[]",
                row_union_name="merge",
                attempt=0,
                available_at=now,
                created_at=now,
                updated_at=now,
            )
        )


class TestAssertParentLineageRuling27Relief:
    """D8 (task-10-brief.md step 5): _assert_parent_lineage's ONE sanctioned
    divergence from exact equality is a row_union release popping the
    parent's FORK frame — from wherever it sits, symmetric with
    contracts.identity.pop_fork_frame, not just when it's the innermost/last
    frame. Fix-round-1 BLOCKING finding: the original relief only recognized
    `mint[-1].kind is FORK` (literal last frame), which false-positives an
    AuditIntegrityError on a healthy run for exactly the shape ruling 27
    itself makes reachable — a fork-branch token whose branch contained a
    mid-branch expand, released with lineage_path (FORK, EXPAND) -> (EXPAND,).
    """

    def test_refuses_popped_parent_path_without_witness(self) -> None:
        """(a) fork children minted, path popped by hand, no union journal
        row for the parent -> AuditIntegrityError."""
        _db, factory = _setup()
        row, token = _make_row(factory)
        (child,), _fg = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            branches=["path-a"],
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        with pytest.raises(AuditIntegrityError, match="parent lineage divergence"):
            factory.data_flow.expand_token(
                parent_ref=TokenRef(token_id=child.token_id, run_id="run-1"),
                row_id=row.row_id,
                child_payloads=[{"v": 1}],
                output_contract=_MINIMAL_CONTRACT,
                parent_lineage_path=(),
                member_token=leader_coordination_token(factory, "run-1").membership,
            )

    def test_accepts_popped_parent_path_with_row_union_witness(self) -> None:
        """(b) same, but with a crafted completed row_union work-item row for
        the parent -> accepted; child frames = popped path + EXPAND frame."""
        db, factory = _setup()
        row, token = _make_row(factory)
        (child,), _fg = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            branches=["path-a"],
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        _craft_row_union_release_witness(db, run_id="run-1", row_id=row.row_id, token_id=child.token_id)

        (grandchild,), expand_group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=child.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"v": 1}],
            output_contract=_MINIMAL_CONTRACT,
            parent_lineage_path=(),
            member_token=leader_coordination_token(factory, "run-1").membership,
        )
        grandchild_paths = factory.data_flow.load_lineage_paths("run-1", [grandchild.token_id])
        assert grandchild_paths[grandchild.token_id] == (
            LineageFrame(kind=FrameKind.EXPAND, group_id=expand_group_id, member_key=grandchild.token_id),
        )

    def test_refuses_two_frames_short_even_with_witness(self) -> None:
        """(c) supplied shorter by TWO frames with the witness present ->
        still refused — the weakening admits exactly one popped FORK frame,
        never a prefix walk."""
        db, factory = _setup()
        row, token = _make_row(factory)
        (child,), _fg = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            branches=["path-a"],
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        (grandchild,), _eg = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=child.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"v": 1}],
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )
        # grandchild's mint frames are now (FORK, EXPAND) — 2 frames.
        _craft_row_union_release_witness(db, run_id="run-1", row_id=row.row_id, token_id=grandchild.token_id)

        with pytest.raises(AuditIntegrityError, match="parent lineage divergence"):
            factory.data_flow.expand_token(
                parent_ref=TokenRef(token_id=grandchild.token_id, run_id="run-1"),
                row_id=row.row_id,
                child_payloads=[{"v": 2}],
                output_contract=_MINIMAL_CONTRACT,
                parent_lineage_path=(),
                member_token=leader_coordination_token(factory, "run-1").membership,
            )

    def test_accepts_popped_parent_path_with_buried_fork_frame(self) -> None:
        """The motivating shape (fix-round-2 residual): a fork branch
        containing a mid-branch expand has mint (FORK, EXPAND) — the FORK
        frame is NOT innermost. Released with the FORK frame popped, supplied
        is (EXPAND,), which differs from (b)'s single-(FORK,)-frame mint
        (structurally indistinguishable from pre-fix behaviour, since
        removing the ONLY frame is also removing the LAST frame). This pins
        that the relief finds and pops the FORK frame from wherever it sits,
        not just when it's already innermost."""
        db, factory = _setup()
        row, token = _make_row(factory)
        (child,), _fg = factory.data_flow.fork_token(
            parent_ref=TokenRef(token_id=token.token_id, run_id="run-1"),
            row_id=row.row_id,
            branches=["path-a"],
            member_token=leader_coordination_token(factory, "run-1").membership,
            work_item=claim_test_work_item(
                factory, member_token=leader_coordination_token(factory, "run-1").membership, token_id=token.token_id, node_id=None
            ),
        )
        (grandchild,), expand_group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=child.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"v": 1}],
            output_contract=_MINIMAL_CONTRACT,
            member_token=leader_coordination_token(factory, "run-1").membership,
        )
        # grandchild's mint frames are (FORK, EXPAND) — FORK is buried, not innermost.
        _craft_row_union_release_witness(db, run_id="run-1", row_id=row.row_id, token_id=grandchild.token_id)

        (great_grandchild,), inner_expand_group_id = factory.data_flow.expand_token(
            parent_ref=TokenRef(token_id=grandchild.token_id, run_id="run-1"),
            row_id=row.row_id,
            child_payloads=[{"v": 2}],
            output_contract=_MINIMAL_CONTRACT,
            parent_lineage_path=(LineageFrame(kind=FrameKind.EXPAND, group_id=expand_group_id, member_key=grandchild.token_id),),
            member_token=leader_coordination_token(factory, "run-1").membership,
        )
        great_grandchild_paths = factory.data_flow.load_lineage_paths("run-1", [great_grandchild.token_id])
        assert great_grandchild_paths[great_grandchild.token_id] == (
            LineageFrame(kind=FrameKind.EXPAND, group_id=expand_group_id, member_key=grandchild.token_id),
            LineageFrame(kind=FrameKind.EXPAND, group_id=inner_expand_group_id, member_key=great_grandchild.token_id),
        )
