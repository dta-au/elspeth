"""Unit tests for PurgeManager retention and deletion behavior."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from operator import setitem
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import Connection
from sqlalchemy.exc import OperationalError

from elspeth.contracts import (
    CallStatus,
    CallType,
    Determinism,
    NodeStateStatus,
    NodeType,
    ReproducibilityGrade,
    RoutingMode,
    RunStatus,
)
from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken, mint_worker_id
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.rate_limit import NO_RATE_LIMIT_REGISTRY
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import (
    aggregation_result_outputs_table,
    aggregation_results_table,
    batches_table,
    calls_table,
    edges_table,
    node_states_table,
    nodes_table,
    operations_table,
    routing_events_table,
    rows_table,
    run_coordination_table,
    runs_table,
    tokens_table,
)
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.core.retention.purge import PurgeManager, _SourceOutputDependencies
from tests.fixtures.audit_hashing import fake_sha256
from tests.fixtures.landscape import make_landscape_db
from tests.fixtures.stores import MockPayloadStore


@pytest.fixture
def db() -> LandscapeDB:
    """Fresh in-memory database per test."""
    return make_landscape_db()


def _create_run(
    conn: Connection,
    run_id: str,
    *,
    status: RunStatus | str,
    completed_at: datetime | None,
    reproducibility_grade: ReproducibilityGrade | str = ReproducibilityGrade.REPLAY_REPRODUCIBLE,
) -> None:
    conn.execute(
        runs_table.insert().values(
            run_id=run_id,
            started_at=datetime.now(UTC),
            completed_at=completed_at,
            config_hash=fake_sha256("cfg"),
            settings_json="{}",
            rate_limit_policy_json=NO_RATE_LIMIT_REGISTRY.to_json(),
            canonical_version="sha256-rfc8785-v1",
            status=status,
            reproducibility_grade=(
                reproducibility_grade.value if isinstance(reproducibility_grade, ReproducibilityGrade) else reproducibility_grade
            ),
            openrouter_catalog_sha256="0" * 64,
            openrouter_catalog_source="bundled",
        )
    )
    conn.execute(run_coordination_table.insert().values(run_id=run_id, updated_at=datetime.now(UTC)))


def _create_purge_runs(db: LandscapeDB, *run_ids: str) -> None:
    with db.write_connection() as conn:
        for run_id in run_ids:
            _create_run(conn, run_id, status=RunStatus.COMPLETED, completed_at=datetime.now(UTC))


def _create_node(
    conn: Connection,
    run_id: str,
    node_id: str,
    *,
    determinism: Determinism = Determinism.DETERMINISTIC,
) -> None:
    conn.execute(
        nodes_table.insert().values(
            node_id=node_id,
            run_id=run_id,
            plugin_name="test",
            node_type=NodeType.TRANSFORM,
            plugin_version="1.0.0",
            determinism=determinism,
            config_hash=fake_sha256("node_cfg"),
            config_json="{}",
            registered_at=datetime.now(UTC),
        )
    )


def _create_row(
    conn: Connection,
    run_id: str,
    node_id: str,
    row_id: str,
    *,
    row_index: int,
    source_data_ref: str | None,
) -> None:
    conn.execute(
        rows_table.insert().values(
            row_id=row_id,
            run_id=run_id,
            source_node_id=node_id,
            row_index=row_index,
            source_row_index=row_index,
            ingest_sequence=row_index,
            source_data_hash=fake_sha256(f"hash-{row_id}"),
            source_data_ref=source_data_ref,
            created_at=datetime.now(UTC),
        )
    )


def _create_token(
    conn: Connection,
    run_id: str,
    row_id: str,
    token_id: str,
    *,
    token_data_ref: str | None = None,
) -> None:
    conn.execute(
        tokens_table.insert().values(
            token_id=token_id,
            row_id=row_id,
            run_id=run_id,
            token_data_ref=token_data_ref,
            created_at=datetime.now(UTC),
        )
    )


def _create_node_state(
    conn: Connection,
    *,
    state_id: str,
    token_id: str,
    run_id: str,
    node_id: str,
) -> None:
    conn.execute(
        node_states_table.insert().values(
            state_id=state_id,
            token_id=token_id,
            run_id=run_id,
            node_id=node_id,
            step_index=0,
            attempt=0,
            status=NodeStateStatus.COMPLETED,
            input_hash=fake_sha256("in_hash"),
            output_hash=fake_sha256("out_hash"),
            started_at=datetime.now(UTC),
        )
    )


def _create_operation(
    conn: Connection,
    *,
    operation_id: str,
    run_id: str,
    node_id: str,
    input_data_ref: str | None = None,
    output_data_ref: str | None = None,
) -> None:
    conn.execute(
        operations_table.insert().values(
            operation_id=operation_id,
            run_id=run_id,
            node_id=node_id,
            operation_type="sink_write",
            started_at=datetime.now(UTC),
            status="completed",
            input_data_ref=input_data_ref,
            output_data_ref=output_data_ref,
        )
    )


def _create_call_for_state(
    conn: Connection,
    *,
    call_id: str,
    state_id: str,
    request_ref: str | None,
    response_ref: str | None,
) -> None:
    conn.execute(
        calls_table.insert().values(
            call_id=call_id,
            state_id=state_id,
            operation_id=None,
            call_index=0,
            call_type=CallType.HTTP,
            status=CallStatus.SUCCESS,
            request_hash=fake_sha256("req_hash"),
            request_ref=request_ref,
            response_hash=fake_sha256("res_hash"),
            response_ref=response_ref,
            created_at=datetime.now(UTC),
        )
    )


def _create_call_for_operation(
    conn: Connection,
    *,
    call_id: str,
    operation_id: str,
    request_ref: str | None,
    response_ref: str | None,
) -> None:
    conn.execute(
        calls_table.insert().values(
            call_id=call_id,
            state_id=None,
            operation_id=operation_id,
            call_index=0,
            call_type=CallType.HTTP,
            status=CallStatus.SUCCESS,
            request_hash=fake_sha256("req_hash"),
            request_ref=request_ref,
            response_hash=fake_sha256("res_hash"),
            response_ref=response_ref,
            created_at=datetime.now(UTC),
        )
    )


def _create_edge(conn: Connection, *, edge_id: str, run_id: str, from_node: str, to_node: str) -> None:
    conn.execute(
        edges_table.insert().values(
            edge_id=edge_id,
            run_id=run_id,
            from_node_id=from_node,
            to_node_id=to_node,
            label="continue",
            default_mode=RoutingMode.MOVE,
            created_at=datetime.now(UTC),
        )
    )


def _create_routing_event(
    conn: Connection,
    *,
    event_id: str,
    state_id: str,
    edge_id: str,
    run_id: str,
    reason_ref: str | None,
) -> None:
    conn.execute(
        routing_events_table.insert().values(
            event_id=event_id,
            state_id=state_id,
            edge_id=edge_id,
            run_id=run_id,
            routing_group_id=f"rg-{uuid4().hex[:12]}",
            ordinal=0,
            mode=RoutingMode.MOVE,
            reason_hash=fake_sha256("reason_hash"),
            reason_ref=reason_ref,
            created_at=datetime.now(UTC),
        )
    )


class _ControlledStore(MockPayloadStore):
    """Payload store with controllable failure modes."""

    def __init__(
        self,
        *,
        fail_exists_for: set[str] | None = None,
        fail_delete_for: set[str] | None = None,
        false_delete_for: set[str] | None = None,
    ) -> None:
        super().__init__()
        self._fail_exists_for = fail_exists_for or set()
        self._fail_delete_for = fail_delete_for or set()
        self._false_delete_for = false_delete_for or set()

    def exists(self, content_hash: str) -> bool:
        if content_hash in self._fail_exists_for:
            raise OSError("exists failed")
        return super().exists(content_hash)

    def delete(self, content_hash: str) -> bool:
        if content_hash in self._fail_delete_for:
            raise OSError("delete failed")
        if content_hash in self._false_delete_for:
            # Simulate another purge removing it before this unlink attempt.
            super().delete(content_hash)
            return False
        return super().delete(content_hash)


class TestPurgeResultValidation:
    """__post_init__ validation for PurgeResult — negative counts and tuple coercion."""

    def test_valid_construction(self) -> None:
        from elspeth.core.retention.purge import PurgeResult

        result = PurgeResult(deleted_count=5, skipped_count=2, failed_refs=("ref-1",), grade_update_failures=(), duration_seconds=1.5)
        assert result.deleted_count == 5
        assert result.failed_refs == ("ref-1",)

    def test_rejects_negative_deleted_count(self) -> None:
        from elspeth.core.retention.purge import PurgeResult

        with pytest.raises(ValueError, match="deleted_count must be non-negative"):
            PurgeResult(deleted_count=-1, skipped_count=0, failed_refs=(), grade_update_failures=(), duration_seconds=0.0)

    def test_rejects_negative_skipped_count(self) -> None:
        from elspeth.core.retention.purge import PurgeResult

        with pytest.raises(ValueError, match="skipped_count must be non-negative"):
            PurgeResult(deleted_count=0, skipped_count=-1, failed_refs=(), grade_update_failures=(), duration_seconds=0.0)

    def test_rejects_negative_duration(self) -> None:
        from elspeth.core.retention.purge import PurgeResult

        with pytest.raises(ValueError, match="duration_seconds must be non-negative"):
            PurgeResult(deleted_count=0, skipped_count=0, failed_refs=(), grade_update_failures=(), duration_seconds=-0.01)

    def test_coerces_list_failed_refs_to_tuple(self) -> None:
        from elspeth.core.retention.purge import PurgeResult

        result = PurgeResult(
            deleted_count=0, skipped_count=0, failed_refs=("ref-a", "ref-b"), grade_update_failures=(), duration_seconds=0.0
        )
        assert isinstance(result.failed_refs, tuple)
        assert result.failed_refs == ("ref-a", "ref-b")

    def test_accepts_zero_counts(self) -> None:
        from elspeth.core.retention.purge import PurgeResult

        result = PurgeResult(deleted_count=0, skipped_count=0, failed_refs=(), grade_update_failures=(), duration_seconds=0.0)
        assert result.deleted_count == 0
        assert result.skipped_count == 0
        assert result.duration_seconds == 0.0


class TestFindExpiredPayloadRefs:
    def test_source_dependency_dto_detaches_mutable_aliases_and_refuses_mutation(self) -> None:
        children = {"metadata": "child"}
        builder_inputs = {"input"}
        classification_inputs = {"output": frozenset(builder_inputs)}
        dependencies = _SourceOutputDependencies(children, classification_inputs)
        children["metadata"] = "substituted-child"
        classification_inputs["output"] = frozenset({"substituted-input"})
        builder_inputs.add("additional-input")
        assert dependencies.snapshot_children == {"metadata": "child"}
        assert dependencies.classification_inputs == {"output": frozenset({"input"})}
        with pytest.raises(TypeError):
            setitem(dependencies.snapshot_children, "metadata", "substituted-child")
        with pytest.raises(TypeError):
            setitem(dependencies.classification_inputs, "output", frozenset({"substituted-input"}))

    def test_direct_purge_preserves_duplicate_reference_counts(self, db: LandscapeDB, tmp_path: Path) -> None:
        store = FilesystemPayloadStore(tmp_path / "payloads")
        manager = PurgeManager(db, store)
        ref = store.store(b"ordinary retained payload")
        result = manager._purge_payloads_body([ref, ref])
        assert result.deleted_count == 1
        assert result.skipped_count == 1
        assert not result.failed_refs
        assert not store.exists(ref)

    @pytest.mark.parametrize(
        "case",
        [
            "padded-metadata",
            "large-snapshot",
            "removed-marker-small",
            "removed-marker-large",
            "missing-input",
            "large-input",
            "malformed-input",
            "nonmapping-input",
            "mismatched-input-hash",
            "missing-input-ref",
            "invalid-input-flag",
            "shared-output-snapshot-input",
        ],
    )
    def test_source_output_classification_refuses_corruption_before_purge(self, db: LandscapeDB, tmp_path: Path, case: str) -> None:
        store = FilesystemPayloadStore(tmp_path / "payloads")
        manager = PurgeManager(db, store)
        now = datetime(2026, 2, 8, tzinfo=UTC)
        child_ref = store.store(b"sealed source rows")
        original = {"source_snapshot_ref": child_ref, "source_snapshot_version": 1}
        metadata = original if case in {"padded-metadata", "large-snapshot"} else {"other_output": "x"}
        if case == "large-snapshot":
            metadata = {**original, "padding": "x" * 2048}
        elif case not in {"padded-metadata", "removed-marker-small", "shared-output-snapshot-input"}:
            metadata = {"other_output": "x" * 2048}
        content = canonical_json(metadata).encode()
        if case == "padded-metadata":
            content += b" " * 2048
        metadata_ref = store.store(content)
        input_data = {"source_plugin": "json", "snapshot_for_resume": True}
        input_content = canonical_json(input_data).encode()
        input_hash = stable_hash(input_data)
        if case == "large-input":
            input_data = {**input_data, "padding": "x" * 2048}
            input_content = canonical_json(input_data).encode()
            input_hash = stable_hash(input_data)
        elif case == "malformed-input":
            input_content = b"{"
            input_hash = store.store(input_content)
        elif case == "nonmapping-input":
            input_content = b"[]"
            input_hash = store.store(input_content)
        elif case == "invalid-input-flag":
            input_content = canonical_json({"snapshot_for_resume": "true"}).encode()
            input_hash = store.store(input_content)
        input_ref = store.store(input_content)
        if case == "missing-input":
            store.delete(input_ref)
        elif case == "mismatched-input-hash":
            input_hash = stable_hash({"different": "input"})
        elif case == "missing-input-ref":
            input_ref = None
        with db.write_connection() as conn:
            _create_run(conn, "source-classification", status=RunStatus.COMPLETED, completed_at=now - timedelta(days=40))
            _create_node(conn, "source-classification", "source-classification-node")
            inputs = [(input_ref, input_hash)]
            if case == "shared-output-snapshot-input":
                other_input = {"source_plugin": "json"}
                inputs.insert(0, (store.store(canonical_json(other_input).encode()), stable_hash(other_input)))
            for index, (operation_input_ref, operation_input_hash) in enumerate(inputs):
                conn.execute(
                    operations_table.insert().values(
                        operation_id=f"classification-op-{index}",
                        run_id="source-classification",
                        node_id="source-classification-node",
                        operation_type="source_load",
                        occurrence_index=index,
                        started_at=now,
                        status="completed",
                        input_data_ref=operation_input_ref,
                        input_data_hash=operation_input_hash,
                        output_data_ref=metadata_ref,
                        output_data_hash=stable_hash(metadata),
                    )
                )
        with pytest.raises(AuditIntegrityError):
            manager.find_expired_payload_refs(retention_days=30, as_of=now)
        with pytest.raises(AuditIntegrityError):
            manager._purge_payloads_body([metadata_ref, child_ref])
        assert store.exists(metadata_ref)
        assert store.exists(child_ref)

    @pytest.mark.parametrize("input_data", [None, {"source_plugin": "json"}, {"snapshot_for_resume": False}])
    @pytest.mark.parametrize("large_output", [False, True])
    def test_canonical_non_snapshot_source_output_can_be_purged(
        self, db: LandscapeDB, tmp_path: Path, input_data: dict[str, object] | None, large_output: bool
    ) -> None:
        store = FilesystemPayloadStore(tmp_path / "payloads")
        manager = PurgeManager(db, store)
        now = datetime(2026, 2, 8, tzinfo=UTC)
        output_data = {"other_output": "x" * (2048 if large_output else 1)}
        output_ref = store.store(canonical_json(output_data).encode())
        input_ref = None if input_data is None else store.store(canonical_json(input_data).encode())
        with db.write_connection() as conn:
            _create_run(conn, "generic-source", status=RunStatus.COMPLETED, completed_at=now - timedelta(days=40))
            _create_node(conn, "generic-source", "generic-source-node")
            conn.execute(
                operations_table.insert().values(
                    operation_id="generic-source-op",
                    run_id="generic-source",
                    node_id="generic-source-node",
                    operation_type="source_load",
                    started_at=now,
                    status="completed",
                    input_data_ref=input_ref,
                    input_data_hash=None if input_data is None else stable_hash(input_data),
                    output_data_ref=output_ref,
                    output_data_hash=stable_hash(output_data),
                )
            )
        expected_refs = {output_ref} if input_ref is None else {output_ref, input_ref}
        dependencies = manager._source_output_dependencies({output_ref})
        assert dependencies.classification_inputs == ({} if input_ref is None else {output_ref: frozenset({input_ref})})
        with pytest.raises(TypeError):
            setitem(dependencies.classification_inputs, output_ref, frozenset({"substituted-input"}))
        assert set(manager.find_expired_payload_refs(retention_days=30, as_of=now)) == expected_refs
        result = manager._purge_payloads_body(sorted(expected_refs))
        assert result.deleted_count == len(expected_refs)
        assert not store.exists(output_ref)

    @pytest.mark.parametrize(
        "output_text",
        [
            '{"__elspeth_canonical_type__":"mapping","entries":[{"key":"__elspeth_canonical_type__","value":{"literal":true}}]}',
            '{"other_output":"x"}',
        ],
        ids=["synthetic-pre-upgrade-tagged", "json-only"],
    )
    def test_stored_canonical_operation_metadata_can_be_purged(self, db: LandscapeDB, tmp_path: Path, output_text: str) -> None:
        store = FilesystemPayloadStore(tmp_path / "payloads")
        manager = PurgeManager(db, store)
        now = datetime(2026, 2, 8, tzinfo=UTC)
        output_ref = store.store(output_text.encode("utf-8"))
        with db.write_connection() as conn:
            _create_run(conn, "stored-canonical", status=RunStatus.COMPLETED, completed_at=now - timedelta(days=40))
            _create_node(conn, "stored-canonical", "stored-canonical-node")
            conn.execute(
                operations_table.insert().values(
                    operation_id="stored-canonical-op",
                    run_id="stored-canonical",
                    node_id="stored-canonical-node",
                    operation_type="source_load",
                    started_at=now,
                    status="completed",
                    output_data_ref=output_ref,
                    output_data_hash=output_ref,
                )
            )

        assert set(manager.find_expired_payload_refs(retention_days=30, as_of=now)) == {output_ref}
        result = manager._purge_payloads_body([output_ref])
        assert result.deleted_count == 1
        assert not store.exists(output_ref)

    @pytest.mark.parametrize("large_output", [False, True])
    @pytest.mark.parametrize("retention_case", ["failed-output", "retained-output", "active-shared-output"])
    def test_generic_source_output_keeps_classification_input_until_output_removed(
        self, db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, large_output: bool, retention_case: str
    ) -> None:
        store = FilesystemPayloadStore(tmp_path / "payloads")
        manager = PurgeManager(db, store)
        now = datetime(2026, 2, 8, tzinfo=UTC)
        output = {"other_output": "x" * (2048 if large_output else 1)}
        output_ref = store.store(canonical_json(output).encode())
        input_data = {"source_plugin": "json"}
        input_ref = store.store(canonical_json(input_data).encode())
        with db.write_connection() as conn:
            _create_run(conn, "generic-retention", status=RunStatus.COMPLETED, completed_at=now - timedelta(days=40))
            _create_node(conn, "generic-retention", "generic-retention-node")
            conn.execute(
                operations_table.insert().values(
                    operation_id="generic-retention-op",
                    run_id="generic-retention",
                    node_id="generic-retention-node",
                    operation_type="source_load",
                    started_at=now,
                    status="completed",
                    input_data_ref=input_ref,
                    input_data_hash=stable_hash(input_data),
                    output_data_ref=output_ref,
                    output_data_hash=stable_hash(output),
                )
            )
            if retention_case == "active-shared-output":
                active_input = {"source_plugin": "csv"}
                active_input_ref = store.store(canonical_json(active_input).encode())
                _create_run(conn, "shared-generic-active", status=RunStatus.COMPLETED, completed_at=now - timedelta(days=1))
                _create_node(conn, "shared-generic-active", "shared-generic-active-node")
                conn.execute(
                    operations_table.insert().values(
                        operation_id="shared-generic-active-op",
                        run_id="shared-generic-active",
                        node_id="shared-generic-active-node",
                        operation_type="source_load",
                        started_at=now,
                        status="completed",
                        input_data_ref=active_input_ref,
                        input_data_hash=stable_hash(active_input),
                        output_data_ref=output_ref,
                        output_data_hash=stable_hash(output),
                    )
                )
        if retention_case == "active-shared-output":
            assert manager.find_expired_payload_refs(retention_days=30, as_of=now) == []
            return
        if retention_case == "retained-output":
            first = manager._purge_payloads_body([input_ref])
            assert first.deleted_count == 0
            assert first.failed_refs == (input_ref,)
        else:
            delete = store.delete

            def fail_output(ref: str) -> bool:
                if ref == output_ref:
                    raise OSError("simulated output deletion failure")
                return delete(ref)

            monkeypatch.setattr(store, "delete", fail_output)
            first = manager._purge_payloads_body([input_ref, output_ref])
            assert first.deleted_count == 0
            assert set(first.failed_refs) == {input_ref, output_ref}
            monkeypatch.setattr(store, "delete", delete)
        assert store.exists(input_ref)
        assert store.exists(output_ref)
        assert set(manager.find_expired_payload_refs(retention_days=30, as_of=now)) == {input_ref, output_ref}
        second = manager._purge_payloads_body([input_ref, output_ref])
        assert second.deleted_count == 2
        assert not second.failed_refs
        assert not store.exists(input_ref)
        assert not store.exists(output_ref)

    def test_cyclic_classification_dependencies_refuse_before_deleting_any_payload(self, db: LandscapeDB, tmp_path: Path) -> None:
        store = FilesystemPayloadStore(tmp_path / "payloads")
        manager = PurgeManager(db, store)
        now = datetime(2026, 2, 8, tzinfo=UTC)
        first_data = {"source_plugin": "json", "value": "first"}
        second_data = {"source_plugin": "json", "value": "second"}
        first_ref = store.store(canonical_json(first_data).encode())
        second_ref = store.store(canonical_json(second_data).encode())
        with db.write_connection() as conn:
            _create_run(conn, "cyclic-generic", status=RunStatus.COMPLETED, completed_at=now - timedelta(days=40))
            _create_node(conn, "cyclic-generic", "cyclic-generic-node")
            for index, (input_ref, output_ref) in enumerate(((first_ref, second_ref), (second_ref, first_ref))):
                conn.execute(
                    operations_table.insert().values(
                        operation_id=f"cyclic-generic-op-{index}",
                        run_id="cyclic-generic",
                        node_id="cyclic-generic-node",
                        operation_type="source_load",
                        occurrence_index=index,
                        started_at=now,
                        status="completed",
                        input_data_ref=input_ref,
                        input_data_hash=input_ref,
                        output_data_ref=output_ref,
                        output_data_hash=output_ref,
                    )
                )
        with pytest.raises(ValueError, match="cyclic source-output payload dependencies"):
            manager._purge_payloads_body([first_ref, second_ref])
        assert store.exists(first_ref)
        assert store.exists(second_ref)

    def test_active_source_output_protects_all_transitive_classification_inputs(self, db: LandscapeDB, tmp_path: Path) -> None:
        store = FilesystemPayloadStore(tmp_path / "payloads")
        manager = PurgeManager(db, store)
        now = datetime(2026, 2, 8, tzinfo=UTC)
        values = [{"source_plugin": label} for label in ("z", "a", "b", "c")]
        refs = [store.store(canonical_json(value).encode()) for value in values]
        with db.write_connection() as conn:
            for run_id, age in (("chain-expired", 40), ("chain-active", 1)):
                _create_run(conn, run_id, status=RunStatus.COMPLETED, completed_at=now - timedelta(days=age))
                _create_node(conn, run_id, f"source-{run_id}")
            for index, (input_index, output_index, run_id) in enumerate(
                ((0, 1, "chain-expired"), (1, 2, "chain-expired"), (2, 3, "chain-active"))
            ):
                conn.execute(
                    operations_table.insert().values(
                        operation_id=f"chain-op-{index}",
                        run_id=run_id,
                        node_id=f"source-{run_id}",
                        operation_type="source_load",
                        occurrence_index=index,
                        started_at=now,
                        status="completed",
                        input_data_ref=refs[input_index],
                        input_data_hash=refs[input_index],
                        output_data_ref=refs[output_index],
                        output_data_hash=refs[output_index],
                    )
                )
        assert manager.find_expired_payload_refs(retention_days=30, as_of=now) == []

    def test_already_missing_source_metadata_remains_a_normal_partial_purge(self, db: LandscapeDB, tmp_path: Path) -> None:
        store = FilesystemPayloadStore(tmp_path / "payloads")
        manager = PurgeManager(db, store)
        now = datetime(2026, 2, 8, tzinfo=UTC)
        output = {"source_snapshot_ref": store.store(b"source rows"), "source_snapshot_version": 1}
        output_ref = store.store(canonical_json(output).encode())
        store.delete(output_ref)
        with db.write_connection() as conn:
            _create_run(conn, "partly-purged", status=RunStatus.COMPLETED, completed_at=now - timedelta(days=40))
            _create_node(conn, "partly-purged", "partly-purged-node")
            conn.execute(
                operations_table.insert().values(
                    operation_id="partly-purged-op",
                    run_id="partly-purged",
                    node_id="partly-purged-node",
                    operation_type="source_load",
                    started_at=now,
                    status="completed",
                    output_data_ref=output_ref,
                    output_data_hash=stable_hash(output),
                )
            )
        assert manager.find_expired_payload_refs(retention_days=30, as_of=now) == [output_ref]
        result = manager._purge_payloads_body([output_ref])
        assert result.deleted_count == 0
        assert result.skipped_count == 1

    def test_snapshot_purge_retries_after_input_deleted_and_child_delete_failed(
        self, db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = FilesystemPayloadStore(tmp_path / "payloads")
        manager = PurgeManager(db, store)
        now = datetime(2026, 2, 8, tzinfo=UTC)
        child_ref = store.store(b"sealed source rows")
        metadata = {"source_snapshot_ref": child_ref, "source_snapshot_version": 1}
        metadata_ref = store.store(canonical_json(metadata).encode())
        input_data = {"source_plugin": "json", "snapshot_for_resume": True}
        input_ref = store.store(canonical_json(input_data).encode())
        with db.write_connection() as conn:
            _create_run(conn, "retry-snapshot", status=RunStatus.COMPLETED, completed_at=now - timedelta(days=40))
            _create_node(conn, "retry-snapshot", "retry-snapshot-node")
            conn.execute(
                operations_table.insert().values(
                    operation_id="retry-snapshot-op",
                    run_id="retry-snapshot",
                    node_id="retry-snapshot-node",
                    operation_type="source_load",
                    started_at=now,
                    status="completed",
                    input_data_ref=input_ref,
                    input_data_hash=stable_hash(input_data),
                    output_data_ref=metadata_ref,
                    output_data_hash=stable_hash(metadata),
                )
            )
        delete = store.delete

        def fail_child_once(ref: str) -> bool:
            if ref == child_ref:
                raise OSError("simulated child deletion failure")
            return delete(ref)

        monkeypatch.setattr(store, "delete", fail_child_once)
        first = manager._purge_payloads_body([input_ref, metadata_ref, child_ref])
        assert first.deleted_count == 1
        assert set(first.failed_refs) == {metadata_ref, child_ref}
        assert not store.exists(input_ref)
        assert store.exists(metadata_ref)
        assert store.exists(child_ref)
        assert set(manager.find_expired_payload_refs(retention_days=30, as_of=now)) == {input_ref, metadata_ref, child_ref}
        monkeypatch.setattr(store, "delete", delete)
        second = manager._purge_payloads_body([input_ref, metadata_ref, child_ref])
        assert second.deleted_count == 2
        assert second.skipped_count == 1
        assert not store.exists(metadata_ref)
        assert not store.exists(child_ref)

    @pytest.mark.parametrize(
        "content",
        [b'{"source_snapshot_ref":', b"\xff", b"[]", b'{"source_snapshot_version":1}'],
        ids=["malformed-json", "invalid-utf8", "nonmapping", "missing-marker"],
    )
    def test_corrupt_source_output_refuses_discovery_and_deletion(self, db: LandscapeDB, tmp_path: Path, content: bytes) -> None:
        store = FilesystemPayloadStore(tmp_path / "payloads")
        manager = PurgeManager(db, store)
        now = datetime(2026, 2, 8, tzinfo=UTC)
        child_ref = store.store(b"sealed source rows")
        original = {"source_snapshot_ref": child_ref, "source_snapshot_version": 1}
        metadata_ref = store.store(content)
        with db.write_connection() as conn:
            _create_run(conn, "corrupt-source", status=RunStatus.COMPLETED, completed_at=now - timedelta(days=40))
            _create_node(conn, "corrupt-source", "source-corrupt")
            conn.execute(
                operations_table.insert().values(
                    operation_id="corrupt-source-op",
                    run_id="corrupt-source",
                    node_id="source-corrupt",
                    operation_type="source_load",
                    started_at=now,
                    status="completed",
                    output_data_ref=metadata_ref,
                    output_data_hash=stable_hash(original),
                )
            )
        with pytest.raises(AuditIntegrityError):
            manager.find_expired_payload_refs(retention_days=30, as_of=now)
        with pytest.raises(AuditIntegrityError):
            manager._purge_payloads_body([metadata_ref])
        assert store.exists(child_ref)
        assert store.exists(metadata_ref)

    @pytest.mark.parametrize("version", [True, 1.0, "1", 2])
    def test_invalid_snapshot_version_refuses_discovery_and_deletion(self, db: LandscapeDB, tmp_path: Path, version: object) -> None:
        store = FilesystemPayloadStore(tmp_path / "payloads")
        manager = PurgeManager(db, store)
        now = datetime(2026, 2, 8, tzinfo=UTC)
        child_ref = store.store(b"sealed source rows")
        metadata = {"source_snapshot_ref": child_ref, "source_snapshot_version": version}
        # Canonical JSON normalizes 1.0 to 1. Deliberately retain the corrupt
        # float wire spelling to exercise refusal of noncanonical metadata.
        content = json.dumps(metadata).encode() if type(version) is float else canonical_json(metadata).encode()
        metadata_ref = store.store(content)
        with db.write_connection() as conn:
            _create_run(conn, "invalid-snapshot", status=RunStatus.COMPLETED, completed_at=now - timedelta(days=40))
            _create_node(conn, "invalid-snapshot", "source-invalid")
            conn.execute(
                operations_table.insert().values(
                    operation_id="invalid-snapshot-op",
                    run_id="invalid-snapshot",
                    node_id="source-invalid",
                    operation_type="source_load",
                    started_at=now,
                    status="completed",
                    output_data_ref=metadata_ref,
                    output_data_hash=stable_hash(metadata),
                )
            )
        with pytest.raises(AuditIntegrityError, match=r"metadata is malformed|canonical bindings"):
            manager.find_expired_payload_refs(retention_days=30, as_of=now)
        with pytest.raises(AuditIntegrityError, match=r"metadata is malformed|canonical bindings"):
            manager._purge_payloads_body([child_ref, metadata_ref])
        assert store.exists(child_ref)
        assert store.exists(metadata_ref)

    def test_source_snapshot_child_is_protected_by_active_run_and_purged_with_metadata(
        self, db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = FilesystemPayloadStore(tmp_path / "payloads")
        manager = PurgeManager(db, store)
        now = datetime(2026, 2, 8, tzinfo=UTC)
        old = now - timedelta(days=40)
        recent = now - timedelta(days=1)
        spool_ref = store.store(b"sealed source rows")
        metadata = {"source_snapshot_ref": spool_ref, "source_snapshot_version": 1}
        metadata_ref = store.store(canonical_json(metadata).encode())
        with db.write_connection() as conn:
            for run_id, completed_at in (("expired-snapshot", old), ("active-snapshot", recent)):
                _create_run(conn, run_id, status=RunStatus.COMPLETED, completed_at=completed_at)
                _create_node(conn, run_id, f"source-{run_id}")
                if run_id == "active-snapshot":
                    _create_row(conn, run_id, f"source-{run_id}", "active-shared-row", row_index=0, source_data_ref=spool_ref)
                else:
                    conn.execute(
                        operations_table.insert().values(
                            operation_id=f"op-{run_id}",
                            run_id=run_id,
                            node_id=f"source-{run_id}",
                            operation_type="source_load",
                            started_at=now,
                            status="completed",
                            output_data_ref=metadata_ref,
                            output_data_hash=stable_hash(metadata),
                        )
                    )

        assert manager.find_expired_payload_refs(retention_days=30, as_of=now) == []
        dependencies = manager._source_output_dependencies({metadata_ref})
        assert dependencies.snapshot_children == {metadata_ref: spool_ref}
        with pytest.raises(TypeError):
            setitem(dependencies.snapshot_children, metadata_ref, "substituted-child")
        with pytest.raises(ValueError, match="without its admitted child"):
            manager._purge_payloads_body([metadata_ref])
        assert store.exists(spool_ref)
        assert store.exists(metadata_ref)
        with db.write_connection() as conn:
            conn.execute(runs_table.update().where(runs_table.c.run_id == "active-snapshot").values(completed_at=old))
        monkeypatch.setattr(store, "retrieve", lambda _ref: pytest.fail("purge used unbounded retrieve"))
        assert set(manager.find_expired_payload_refs(retention_days=30, as_of=now)) == {spool_ref, metadata_ref}
        result = manager._purge_payloads_body([spool_ref, metadata_ref])
        assert result.deleted_count == 2
        assert not store.exists(spool_ref)
        assert not store.exists(metadata_ref)

    @pytest.mark.parametrize(
        ("status", "completed_at", "match"),
        (
            ("completed", None, "status='completed' but completed_at is NULL"),
            (
                "completed_with_failures",
                None,
                "status='completed_with_failures' but completed_at is NULL",
            ),
            ("empty", None, "status='empty' but completed_at is NULL"),
            ("running", datetime(2026, 2, 8, tzinfo=UTC), "status='running' but completed_at is set"),
            ("not-a-run-status", None, "Invalid run status 'not-a-run-status'"),
        ),
    )
    def test_find_expired_payload_refs_raises_on_corrupt_run_lifecycle(
        self,
        db: LandscapeDB,
        status: str,
        completed_at: datetime | None,
        match: str,
    ) -> None:
        """Retention must crash on corrupt Tier-1 run lifecycle data."""
        manager = PurgeManager(db, MockPayloadStore())

        with db.write_connection() as conn:
            _create_run(conn, "run-corrupt-lifecycle", status=status, completed_at=completed_at)
            _create_node(conn, "run-corrupt-lifecycle", "node-corrupt-lifecycle")
            _create_row(
                conn,
                "run-corrupt-lifecycle",
                "node-corrupt-lifecycle",
                "row-corrupt-lifecycle",
                row_index=0,
                source_data_ref="ref-corrupt-lifecycle",
            )

        with pytest.raises(AuditIntegrityError, match=match):
            manager.find_expired_payload_refs(retention_days=30, as_of=datetime(2026, 3, 10, tzinfo=UTC))

    def test_find_expired_payload_refs_defaults_as_of_to_now(self, db: LandscapeDB) -> None:
        manager = PurgeManager(db, MockPayloadStore())
        now = datetime.now(UTC)
        old = now - timedelta(days=365)
        recent = now - timedelta(days=1)

        with db.write_connection() as conn:
            _create_run(conn, "run-old-default-now-all-refs", status=RunStatus.COMPLETED, completed_at=old)
            _create_node(conn, "run-old-default-now-all-refs", "node-old-default-now-all-refs")
            _create_row(
                conn,
                "run-old-default-now-all-refs",
                "node-old-default-now-all-refs",
                "row-old-default-now-all-refs",
                row_index=0,
                source_data_ref="ref-old-default-now-all-refs",
            )

            _create_run(conn, "run-recent-default-now-all-refs", status=RunStatus.COMPLETED, completed_at=recent)
            _create_node(conn, "run-recent-default-now-all-refs", "node-recent-default-now-all-refs")
            _create_row(
                conn,
                "run-recent-default-now-all-refs",
                "node-recent-default-now-all-refs",
                "row-recent-default-now-all-refs",
                row_index=0,
                source_data_ref="ref-recent-default-now-all-refs",
            )

        refs = set(manager.find_expired_payload_refs(retention_days=30))
        assert "ref-old-default-now-all-refs" in refs
        assert "ref-recent-default-now-all-refs" not in refs

    def test_find_expired_payload_refs_distinct_and_respects_status_and_cutoff(self, db: LandscapeDB) -> None:
        manager = PurgeManager(db, MockPayloadStore())
        now = datetime(2026, 2, 8, tzinfo=UTC)
        old = now - timedelta(days=45)
        recent = now - timedelta(days=2)

        with db.write_connection() as conn:
            _create_run(conn, "run-old-completed", status=RunStatus.COMPLETED, completed_at=old)
            _create_node(conn, "run-old-completed", "node-old-completed")
            _create_row(
                conn,
                "run-old-completed",
                "node-old-completed",
                "row-old-1",
                row_index=0,
                source_data_ref="ref-old-shared",
            )
            _create_row(
                conn,
                "run-old-completed",
                "node-old-completed",
                "row-old-2",
                row_index=1,
                source_data_ref="ref-old-shared",
            )

            _create_run(conn, "run-old-failed", status=RunStatus.FAILED, completed_at=old)
            _create_node(conn, "run-old-failed", "node-old-failed")
            _create_row(
                conn,
                "run-old-failed",
                "node-old-failed",
                "row-failed",
                row_index=0,
                source_data_ref="ref-old-failed",
            )

            _create_run(conn, "run-old-completed-with-failures", status=RunStatus.COMPLETED_WITH_FAILURES, completed_at=old)
            _create_node(conn, "run-old-completed-with-failures", "node-old-completed-with-failures")
            _create_row(
                conn,
                "run-old-completed-with-failures",
                "node-old-completed-with-failures",
                "row-completed-with-failures",
                row_index=0,
                source_data_ref="ref-old-completed-with-failures",
            )

            _create_run(conn, "run-old-empty", status=RunStatus.EMPTY, completed_at=old)
            _create_node(conn, "run-old-empty", "node-old-empty")
            _create_operation(
                conn,
                operation_id="op-old-empty",
                run_id="run-old-empty",
                node_id="node-old-empty",
                input_data_ref="ref-old-empty",
                output_data_ref=None,
            )

            _create_run(conn, "run-recent", status=RunStatus.COMPLETED, completed_at=recent)
            _create_node(conn, "run-recent", "node-recent")
            _create_row(
                conn,
                "run-recent",
                "node-recent",
                "row-recent",
                row_index=0,
                source_data_ref="ref-recent",
            )

            _create_run(conn, "run-running", status=RunStatus.RUNNING, completed_at=None)
            _create_node(conn, "run-running", "node-running")
            _create_row(
                conn,
                "run-running",
                "node-running",
                "row-running",
                row_index=0,
                source_data_ref="ref-running",
            )

        expired = set(manager.find_expired_payload_refs(retention_days=30, as_of=now))
        assert "ref-old-shared" in expired
        assert "ref-old-failed" in expired
        assert "ref-old-completed-with-failures" in expired
        assert "ref-old-empty" in expired
        assert "ref-recent" not in expired
        assert "ref-running" not in expired

    def test_find_expired_payload_refs_includes_all_ref_types_and_excludes_active_shared_refs(self, db: LandscapeDB) -> None:
        manager = PurgeManager(db, MockPayloadStore())
        now = datetime(2026, 2, 8, tzinfo=UTC)
        old = now - timedelta(days=40)
        recent = now - timedelta(days=1)

        with db.write_connection() as conn:
            # Expired run with row/call/routing refs
            _create_run(conn, "expired-run", status=RunStatus.COMPLETED, completed_at=old)
            _create_node(conn, "expired-run", "expired-node-a")
            _create_node(conn, "expired-run", "expired-node-b")
            _create_row(
                conn,
                "expired-run",
                "expired-node-a",
                "expired-row",
                row_index=0,
                source_data_ref="ref-row-expired",
            )
            _create_token(conn, "expired-run", "expired-row", "tok-expired")
            _create_node_state(
                conn,
                state_id="state-expired",
                token_id="tok-expired",
                run_id="expired-run",
                node_id="expired-node-a",
            )
            _create_call_for_state(
                conn,
                call_id="call-state-expired",
                state_id="state-expired",
                request_ref="ref-state-req-expired",
                response_ref="ref-state-res-expired",
            )
            _create_operation(
                conn,
                operation_id="op-expired",
                run_id="expired-run",
                node_id="expired-node-a",
                input_data_ref="ref-op-input-expired",
                output_data_ref="ref-op-output-expired",
            )
            _create_call_for_operation(
                conn,
                call_id="call-op-expired",
                operation_id="op-expired",
                request_ref="ref-op-req-expired",
                response_ref="ref-op-res-expired",
            )
            _create_edge(
                conn,
                edge_id="edge-expired",
                run_id="expired-run",
                from_node="expired-node-a",
                to_node="expired-node-b",
            )
            _create_routing_event(
                conn,
                event_id="route-expired",
                state_id="state-expired",
                edge_id="edge-expired",
                run_id="expired-run",
                reason_ref="ref-routing-expired",
            )

            # Active run reusing one payload ref (must be excluded)
            _create_run(conn, "active-run", status=RunStatus.COMPLETED, completed_at=recent)
            _create_node(conn, "active-run", "active-node")
            _create_row(
                conn,
                "active-run",
                "active-node",
                "active-row",
                row_index=0,
                source_data_ref="ref-op-res-expired",
            )
            _create_operation(
                conn,
                operation_id="op-active",
                run_id="active-run",
                node_id="active-node",
                input_data_ref="ref-op-input-expired",
                output_data_ref=None,
            )

        refs = set(manager.find_expired_payload_refs(retention_days=30, as_of=now))
        assert "ref-row-expired" in refs
        assert "ref-op-output-expired" in refs
        assert "ref-state-req-expired" in refs
        assert "ref-state-res-expired" in refs
        assert "ref-op-req-expired" in refs
        assert "ref-routing-expired" in refs
        assert "ref-op-input-expired" not in refs
        assert "ref-op-res-expired" not in refs

    def test_find_expired_payload_refs_includes_token_refs_and_excludes_active_shared_token_refs(self, db: LandscapeDB) -> None:
        manager = PurgeManager(db, MockPayloadStore())
        now = datetime(2026, 2, 8, tzinfo=UTC)
        old = now - timedelta(days=40)
        recent = now - timedelta(days=1)

        with db.write_connection() as conn:
            _create_run(conn, "expired-token-run", status=RunStatus.COMPLETED, completed_at=old)
            _create_node(conn, "expired-token-run", "expired-token-node")
            _create_row(conn, "expired-token-run", "expired-token-node", "expired-token-row", row_index=0, source_data_ref=None)
            _create_token(
                conn,
                "expired-token-run",
                "expired-token-row",
                "expired-token",
                token_data_ref="ref-token-expired",
            )
            _create_row(
                conn,
                "expired-token-run",
                "expired-token-node",
                "expired-shared-token-row",
                row_index=1,
                source_data_ref=None,
            )
            _create_token(
                conn,
                "expired-token-run",
                "expired-shared-token-row",
                "expired-shared-token",
                token_data_ref="ref-token-shared",
            )

            _create_run(conn, "active-token-run", status=RunStatus.COMPLETED, completed_at=recent)
            _create_node(conn, "active-token-run", "active-token-node")
            _create_row(conn, "active-token-run", "active-token-node", "active-token-row", row_index=0, source_data_ref=None)
            _create_token(
                conn,
                "active-token-run",
                "active-token-row",
                "active-token",
                token_data_ref="ref-token-shared",
            )

        refs = set(manager.find_expired_payload_refs(retention_days=30, as_of=now))
        assert "ref-token-expired" in refs
        assert "ref-token-shared" not in refs

    def test_find_affected_run_ids_covers_row_state_call_op_call_and_routing_refs(self, db: LandscapeDB) -> None:
        manager = PurgeManager(db, MockPayloadStore())
        now = datetime(2026, 2, 8, tzinfo=UTC)
        old = now - timedelta(days=40)

        with db.write_connection() as conn:
            # Row ref run
            _create_run(conn, "run-row", status=RunStatus.COMPLETED, completed_at=old)
            _create_node(conn, "run-row", "node-row")
            _create_row(conn, "run-row", "node-row", "row-row", row_index=0, source_data_ref="ref-row")

            # State call ref run
            _create_run(conn, "run-state-call", status=RunStatus.COMPLETED, completed_at=old)
            _create_node(conn, "run-state-call", "node-state-call")
            _create_row(
                conn,
                "run-state-call",
                "node-state-call",
                "row-state-call",
                row_index=0,
                source_data_ref=None,
            )
            _create_token(conn, "run-state-call", "row-state-call", "tok-state-call")
            _create_node_state(
                conn,
                state_id="state-state-call",
                token_id="tok-state-call",
                run_id="run-state-call",
                node_id="node-state-call",
            )
            _create_call_for_state(
                conn,
                call_id="call-state-call",
                state_id="state-state-call",
                request_ref="ref-state-call",
                response_ref=None,
            )

            # Operation call ref run
            _create_run(conn, "run-op-call", status=RunStatus.COMPLETED, completed_at=old)
            _create_node(conn, "run-op-call", "node-op-call")
            _create_operation(
                conn,
                operation_id="op-op-call",
                run_id="run-op-call",
                node_id="node-op-call",
            )
            _create_call_for_operation(
                conn,
                call_id="call-op-call",
                operation_id="op-op-call",
                request_ref=None,
                response_ref="ref-op-call",
            )

            # Operation input/output ref run
            _create_run(conn, "run-op-io", status=RunStatus.COMPLETED, completed_at=old)
            _create_node(conn, "run-op-io", "node-op-io")
            _create_operation(
                conn,
                operation_id="op-op-io",
                run_id="run-op-io",
                node_id="node-op-io",
                input_data_ref="ref-op-input",
                output_data_ref="ref-op-output",
            )

            # Routing ref run
            _create_run(conn, "run-routing", status=RunStatus.COMPLETED, completed_at=old)
            _create_node(conn, "run-routing", "node-routing-a")
            _create_node(conn, "run-routing", "node-routing-b")
            _create_row(
                conn,
                "run-routing",
                "node-routing-a",
                "row-routing",
                row_index=0,
                source_data_ref=None,
            )
            _create_token(conn, "run-routing", "row-routing", "tok-routing")
            _create_node_state(
                conn,
                state_id="state-routing",
                token_id="tok-routing",
                run_id="run-routing",
                node_id="node-routing-a",
            )
            _create_edge(
                conn,
                edge_id="edge-routing",
                run_id="run-routing",
                from_node="node-routing-a",
                to_node="node-routing-b",
            )
            _create_routing_event(
                conn,
                event_id="event-routing",
                state_id="state-routing",
                edge_id="edge-routing",
                run_id="run-routing",
                reason_ref="ref-routing",
            )

        affected = manager._find_affected_run_ids(
            ["ref-row", "ref-state-call", "ref-op-call", "ref-op-input", "ref-op-output", "ref-routing"]
        )
        assert affected == {"run-row", "run-state-call", "run-op-call", "run-op-io", "run-routing"}

    def test_find_affected_run_ids_covers_token_data_refs(self, db: LandscapeDB) -> None:
        manager = PurgeManager(db, MockPayloadStore())
        old = datetime(2026, 2, 8, tzinfo=UTC) - timedelta(days=40)

        with db.write_connection() as conn:
            _create_run(conn, "run-token-ref", status=RunStatus.COMPLETED, completed_at=old)
            _create_node(conn, "run-token-ref", "node-token-ref")
            _create_row(conn, "run-token-ref", "node-token-ref", "row-token-ref", row_index=0, source_data_ref=None)
            _create_token(conn, "run-token-ref", "row-token-ref", "tok-token-ref", token_data_ref="ref-token-data")

        assert manager._find_affected_run_ids(["ref-token-data"]) == {"run-token-ref"}

    def test_aggregation_result_refs_participate_in_expiry_and_affected_run_lookup(self, db: LandscapeDB) -> None:
        now = datetime(2026, 3, 10, tzinfo=UTC)
        receipt_ref = "b" * 64
        with db.write_connection() as conn:
            _create_run(conn, "run-aggregation-ref", status=RunStatus.COMPLETED, completed_at=now - timedelta(days=40))
            _create_node(conn, "run-aggregation-ref", "source-aggregation-ref")
            _create_node(conn, "run-aggregation-ref", "agg-aggregation-ref")
            _create_row(
                conn,
                "run-aggregation-ref",
                "source-aggregation-ref",
                "row-aggregation-ref",
                row_index=0,
                source_data_ref=None,
            )
            _create_token(conn, "run-aggregation-ref", "row-aggregation-ref", "tok-aggregation-ref")
            _create_node_state(
                conn,
                state_id="state-aggregation-ref",
                token_id="tok-aggregation-ref",
                run_id="run-aggregation-ref",
                node_id="agg-aggregation-ref",
            )
            conn.execute(
                batches_table.insert().values(
                    batch_id="batch-aggregation-ref",
                    run_id="run-aggregation-ref",
                    aggregation_node_id="agg-aggregation-ref",
                    attempt=0,
                    status="completed",
                    created_at=now,
                    completed_at=now,
                    aggregation_state_id="state-aggregation-ref",
                )
            )
            conn.execute(
                aggregation_results_table.insert().values(
                    batch_id="batch-aggregation-ref",
                    run_id="run-aggregation-ref",
                    aggregation_state_id="state-aggregation-ref",
                    output_mode="transform",
                    output_shape="single",
                    output_hash="a" * 64,
                    expansion_parent_token_id="tok-aggregation-ref",
                    created_at=now,
                )
            )
            conn.execute(
                aggregation_result_outputs_table.insert().values(
                    batch_id="batch-aggregation-ref",
                    run_id="run-aggregation-ref",
                    ordinal=0,
                    token_data_ref=receipt_ref,
                )
            )

        manager = PurgeManager(db, MockPayloadStore())
        assert receipt_ref in manager.find_expired_payload_refs(retention_days=30, as_of=now)
        assert manager._find_affected_run_ids([receipt_ref]) == {"run-aggregation-ref"}


class TestPurgePayloads:
    @pytest.mark.parametrize("fail_first", [False, True])
    def test_repeated_purge_reconciles_grade_after_a_missing_payload(
        self, db: LandscapeDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_first: bool
    ) -> None:
        from elspeth.core.landscape.reproducibility import update_grade_after_purge

        store = FilesystemPayloadStore(tmp_path / "payloads")
        response_ref = store.store(b'{"answer":42}')
        manager = PurgeManager(db, store)
        with db.write_connection() as conn:
            _create_run(conn, "run-retry-grade", status=RunStatus.COMPLETED, completed_at=datetime(2026, 1, 1, tzinfo=UTC))
            _create_node(conn, "run-retry-grade", "node-retry-grade", determinism=Determinism.NON_DETERMINISTIC)
            _create_row(conn, "run-retry-grade", "node-retry-grade", "row-retry-grade", row_index=0, source_data_ref=None)
            _create_token(conn, "run-retry-grade", "row-retry-grade", "token-retry-grade")
            _create_node_state(
                conn,
                state_id="state-retry-grade",
                token_id="token-retry-grade",
                run_id="run-retry-grade",
                node_id="node-retry-grade",
            )
            _create_call_for_state(
                conn, call_id="call-retry-grade", state_id="state-retry-grade", request_ref=None, response_ref=response_ref
            )

        calls: list[str] = []

        def _transient_grade_failure(
            db_obj: LandscapeDB, *, coordination_token: CoordinationToken, deleted_refs: list[str] | None = None
        ) -> None:
            calls.append(coordination_token.run_id)
            if fail_first and len(calls) == 1:
                raise OperationalError("transient grade failure", {}, Exception("locked"))
            update_grade_after_purge(db_obj, coordination_token=coordination_token, deleted_refs=deleted_refs)

        monkeypatch.setattr("elspeth.core.retention.purge.update_grade_after_purge", _transient_grade_failure)
        first = manager._purge_payloads_body([response_ref])
        assert first.deleted_count == 1
        assert first.grade_update_failures == (("run-retry-grade",) if fail_first else ())
        assert not store.exists(response_ref)
        with db.connection() as conn:
            row = conn.execute(runs_table.select().where(runs_table.c.run_id == "run-retry-grade")).one()
        assert row.reproducibility_grade == (
            ReproducibilityGrade.REPLAY_REPRODUCIBLE if fail_first else ReproducibilityGrade.ATTRIBUTABLE_ONLY
        )

        refs = manager.find_expired_payload_refs(retention_days=30, as_of=datetime(2026, 3, 1, tzinfo=UTC))
        assert refs == [response_ref]
        for _ in range(2):
            retry = manager._purge_payloads_body(refs)
            assert retry.deleted_count == 0
            assert retry.skipped_count == 1
            assert retry.failed_refs == ()
            assert retry.grade_update_failures == ()
            with db.connection() as conn:
                run = conn.execute(runs_table.select().where(runs_table.c.run_id == "run-retry-grade")).one()
                seat = conn.execute(run_coordination_table.select().where(run_coordination_table.c.run_id == "run-retry-grade")).one()
            assert run.reproducibility_grade == ReproducibilityGrade.ATTRIBUTABLE_ONLY
            assert seat.leader_worker_id is None
        assert set(calls) == {"run-retry-grade"}

    def test_purge_payloads_downgrades_replay_run_when_deleted_ref_is_replay_critical(self, db: LandscapeDB) -> None:
        """A real blob purge must downgrade replay-only runs that need that response."""
        store = MockPayloadStore()
        response_ref = store.store(b'{"answer": 42}')
        manager = PurgeManager(db, store)
        old = datetime(2026, 1, 1, tzinfo=UTC)

        with db.write_connection() as conn:
            _create_run(
                conn,
                "run-replay-critical-purge",
                status=RunStatus.COMPLETED,
                completed_at=old,
                reproducibility_grade=ReproducibilityGrade.REPLAY_REPRODUCIBLE,
            )
            _create_node(
                conn,
                "run-replay-critical-purge",
                "node-replay-critical-purge",
                determinism=Determinism.NON_DETERMINISTIC,
            )
            _create_row(
                conn,
                "run-replay-critical-purge",
                "node-replay-critical-purge",
                "row-replay-critical-purge",
                row_index=0,
                source_data_ref=None,
            )
            _create_token(conn, "run-replay-critical-purge", "row-replay-critical-purge", "tok-replay-critical-purge")
            _create_node_state(
                conn,
                state_id="state-replay-critical-purge",
                token_id="tok-replay-critical-purge",
                run_id="run-replay-critical-purge",
                node_id="node-replay-critical-purge",
            )
            _create_call_for_state(
                conn,
                call_id="call-replay-critical-purge",
                state_id="state-replay-critical-purge",
                request_ref=None,
                response_ref=response_ref,
            )

        result = manager._purge_payloads_body([response_ref])

        assert result.deleted_count == 1
        assert result.failed_refs == ()
        assert store.exists(response_ref) is False
        with db.connection() as conn:
            run_record = conn.execute(runs_table.select().where(runs_table.c.run_id == "run-replay-critical-purge")).fetchone()
            assert run_record is not None
            grade = run_record.reproducibility_grade
        assert grade == ReproducibilityGrade.ATTRIBUTABLE_ONLY
        with db.connection() as conn:
            seat = conn.execute(run_coordination_table.select().where(run_coordination_table.c.run_id == "run-replay-critical-purge")).one()
        assert seat.leader_worker_id is None

    def test_purge_reports_a_held_seat_without_releasing_its_owner(self, db: LandscapeDB) -> None:
        store = MockPayloadStore()
        ref = store.store(b"payload")
        _create_purge_runs(db, "held")
        with db.write_connection() as conn:
            _create_node(conn, "held", "node-held", determinism=Determinism.NON_DETERMINISTIC)
            _create_row(conn, "held", "node-held", "row-held", row_index=0, source_data_ref=ref)
        coordination = RunCoordinationRepository(db.engine)
        authority = coordination.acquire_export_leadership(
            run_id="held", worker_id=mint_worker_id("held"), window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS
        )
        result = PurgeManager(db, store)._purge_payloads_body([ref])
        assert result.grade_update_failures == ("held",)
        leader = coordination.seat_holder(run_id="held")
        assert leader is not None
        assert leader.leader_worker_id == authority.worker_id
        with db.connection() as conn:
            row = conn.execute(runs_table.select().where(runs_table.c.run_id == "held")).one()
        assert row.reproducibility_grade == ReproducibilityGrade.REPLAY_REPRODUCIBLE

    def test_purge_payloads_counts_delete_false_as_skipped_not_failed(
        self,
        db: LandscapeDB,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """PayloadStore.delete(False) means not found, not deletion failure."""
        store = _ControlledStore()
        stale_ref = store.store(b"already gone")
        store._false_delete_for.add(stale_ref)
        manager = PurgeManager(db, store)
        affected_lookup_inputs: list[list[str]] = []

        def _record_affected_lookup(refs: list[str]) -> set[str]:
            affected_lookup_inputs.append(refs)
            return set()

        monkeypatch.setattr(manager, "_find_affected_run_ids", _record_affected_lookup)

        result = manager._purge_payloads_body([stale_ref])

        assert result.deleted_count == 0
        assert result.skipped_count == 1
        assert result.failed_refs == ()
        assert affected_lookup_inputs == [[stale_ref]]

    def test_purge_payloads_tracks_deleted_skipped_and_failures(self, db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _ControlledStore()
        ok_ref = store.store(b"ok")
        false_ref = store.store(b"false")
        exists_error_ref = store.store(b"exists_err")
        delete_error_ref = store.store(b"delete_err")

        store._false_delete_for.add(false_ref)
        store._fail_exists_for.add(exists_error_ref)
        store._fail_delete_for.add(delete_error_ref)

        manager = PurgeManager(db, store)

        monkeypatch.setattr(manager, "_find_affected_run_ids", lambda refs: {"run-affected"} if refs else set())
        _create_purge_runs(db, "run-affected")

        grade_updates: list[str] = []

        def _record_grade_update(
            db_obj: LandscapeDB, *, coordination_token: CoordinationToken, deleted_refs: list[str] | None = None
        ) -> None:
            del db_obj
            assert deleted_refs == [ok_ref, "missing-ref", false_ref, exists_error_ref]
            grade_updates.append(coordination_token.run_id)

        monkeypatch.setattr("elspeth.core.retention.purge.update_grade_after_purge", _record_grade_update)

        values = iter([10.0, 13.25])
        monkeypatch.setattr("elspeth.core.retention.purge.perf_counter", lambda: next(values))

        result = manager._purge_payloads_body([ok_ref, "missing-ref", false_ref, exists_error_ref, delete_error_ref])

        assert result.deleted_count == 2
        assert result.skipped_count == 2
        assert set(result.failed_refs) == {delete_error_ref}
        assert result.duration_seconds == 3.25
        assert grade_updates == ["run-affected"]

    def test_purge_payloads_only_passes_confirmed_absent_refs_to_affected_run_lookup(
        self, db: LandscapeDB, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = _ControlledStore()
        deleted_ref = store.store(b"deleted")
        absent_ref = store.store(b"already absent")
        failed_ref = store.store(b"failed")
        store._false_delete_for.add(absent_ref)
        store._fail_delete_for.add(failed_ref)

        manager = PurgeManager(db, store)

        captured_refs: list[str] = []

        def _capture_deleted_refs(refs: list[str]) -> set[str]:
            captured_refs.extend(refs)
            return set()

        monkeypatch.setattr(manager, "_find_affected_run_ids", _capture_deleted_refs)
        monkeypatch.setattr(
            "elspeth.core.retention.purge.update_grade_after_purge",
            lambda db_obj, run_id, *, deleted_refs=None: None,
        )

        result = manager._purge_payloads_body([deleted_ref, absent_ref, failed_ref])

        assert result.deleted_count == 1
        assert result.skipped_count == 1
        assert result.failed_refs == (failed_ref,)
        assert captured_refs == [deleted_ref, absent_ref]

    def test_purge_payloads_empty_input(self, db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
        manager = PurgeManager(db, MockPayloadStore())

        monkeypatch.setattr(
            "elspeth.core.retention.purge.update_grade_after_purge",
            lambda db_obj, run_id, *, deleted_refs=None: None,
        )

        result = manager._purge_payloads_body([])
        assert result.deleted_count == 0
        assert result.skipped_count == 0
        assert result.failed_refs == ()
        assert result.duration_seconds >= 0

    def test_partial_failure_accounting_invariant(self, db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
        """Mixed success/skip/failure: accounting invariant holds and grade updates scope correctly.

        Scenario: 7 refs total
          - 3 deleted successfully
          - 2 missing refs skipped
          - 1 delete-call fails (OSError)
          - 1 delete returns False and is skipped

        Verify:
          1. deleted_count + skipped_count + len(failed_refs) == 7
          2. Grade updates run for runs linked to deleted or already absent refs
          3. Failed refs don't trigger grade updates
        """
        store = _ControlledStore()

        # Store payloads that will be deleted, delete-failed, or reported missing by delete()
        ok_ref_1 = store.store(b"ok-1")
        ok_ref_2 = store.store(b"ok-2")
        exists_check_irrelevant_ref = store.store(b"exists-check-irrelevant")
        delete_fail_ref = store.store(b"delete-fail")
        false_delete_ref = store.store(b"false-delete")

        store._fail_exists_for.add(exists_check_irrelevant_ref)
        store._fail_delete_for.add(delete_fail_ref)
        store._false_delete_for.add(false_delete_ref)

        manager = PurgeManager(db, store)

        # Map confirmed absent refs → affected run IDs
        def _mock_affected(refs: list[str]) -> set[str]:
            affected = set()
            if ok_ref_1 in refs:
                affected.add("run-alpha")
            if ok_ref_2 in refs:
                affected.add("run-beta")
            if exists_check_irrelevant_ref in refs:
                affected.add("run-gamma")
            if false_delete_ref in refs:
                affected.add("run-already-absent")
            # Failed refs have no evidence of absence; skipped refs do.
            assert delete_fail_ref not in refs
            assert false_delete_ref in refs
            assert "missing-ref-1" in refs
            assert "missing-ref-2" in refs
            return affected

        monkeypatch.setattr(manager, "_find_affected_run_ids", _mock_affected)
        _create_purge_runs(db, "run-alpha", "run-beta", "run-gamma", "run-already-absent")

        grade_updates: list[str] = []
        monkeypatch.setattr(
            "elspeth.core.retention.purge.update_grade_after_purge",
            lambda db_obj, *, coordination_token, deleted_refs=None: grade_updates.append(coordination_token.run_id),
        )

        all_refs = [
            ok_ref_1,
            "missing-ref-1",
            exists_check_irrelevant_ref,
            ok_ref_2,
            delete_fail_ref,
            "missing-ref-2",
            false_delete_ref,
        ]

        result = manager._purge_payloads_body(all_refs)

        # Accounting invariant
        assert result.deleted_count == 3
        assert result.skipped_count == 3
        assert len(result.failed_refs) == 1
        assert result.deleted_count + result.skipped_count + len(result.failed_refs) == len(all_refs)

        # Failed refs are only hard delete failures.
        assert set(result.failed_refs) == {delete_fail_ref}

        # Grade updates reconcile every run linked to confirmed absence.
        assert set(grade_updates) == {"run-alpha", "run-beta", "run-gamma", "run-already-absent"}

        # No grade update failures (all mocked to succeed)
        assert result.grade_update_failures == ()


def test_purge_reports_concurrent_resume_without_misclassifying_corruption(db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
    store = MockPayloadStore()
    ref = store.store(b"payload")
    with db.write_connection() as conn:
        _create_run(conn, "resuming", status=RunStatus.FAILED, completed_at=datetime.now(UTC))
        _create_node(conn, "resuming", "source")
        _create_row(conn, "resuming", "source", "row", row_index=0, source_data_ref=ref)
    manager = PurgeManager(db, store)
    find_affected = manager._find_affected_run_ids

    def resume_after_snapshot(refs: list[str]) -> set[str]:
        affected = find_affected(refs)
        RunCoordinationRepository(db.engine).acquire_run_leadership(
            run_id="resuming",
            worker_id="successor",
            window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS,
            entry_point="resume",
        )
        return affected

    monkeypatch.setattr(manager, "_find_affected_run_ids", resume_after_snapshot)
    result = manager._purge_payloads_body([ref])
    assert result.grade_update_failures == ("resuming",)
    assert result.deleted_count == 1
    with db.connection() as conn:
        run = conn.execute(runs_table.select().where(runs_table.c.run_id == "resuming")).one()
        seat = conn.execute(run_coordination_table.select().where(run_coordination_table.c.run_id == "resuming")).one()
    assert run.status == RunStatus.RUNNING.value
    assert run.reproducibility_grade is None
    assert seat.leader_worker_id == "successor"


def test_purge_release_failure_preserves_original_integrity_error(db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
    store = MockPayloadStore()
    ref = store.store(b"payload")
    with db.write_connection() as conn:
        _create_run(conn, "corrupt", status=RunStatus.COMPLETED, completed_at=datetime.now(UTC), reproducibility_grade="invalid")
        _create_node(conn, "corrupt", "source")
        _create_row(conn, "corrupt", "source", "row", row_index=0, source_data_ref=ref)
    release_error = OperationalError("release", {}, RuntimeError("connection lost"))

    def fail_release(self: RunCoordinationRepository, *, token: CoordinationToken) -> None:
        raise release_error

    monkeypatch.setattr(RunCoordinationRepository, "release_seat", fail_release)
    with pytest.raises(AuditIntegrityError) as caught:
        PurgeManager(db, store)._purge_payloads_body([ref])
    assert caught.value.__cause__ is release_error


class TestInterruptedRunNotPurgeEligible:
    """Regression test for Phase 0 fix #5: Interrupted run purge.

    Bug: The purge query used `status != "running"`, which included
    "interrupted" runs. Interrupted runs need their payloads preserved
    for resume, so purging them would break resume functionality.

    Fix: Changed to `status.in_(("completed", "failed"))` — only terminal
    statuses are purge-eligible. "interrupted" and "running" are excluded.
    """

    def test_interrupted_run_payloads_not_in_expired_payload_refs(self, db: LandscapeDB) -> None:
        """Interrupted runs must NOT appear in find_expired_payload_refs results."""
        manager = PurgeManager(db, MockPayloadStore())
        now = datetime(2026, 2, 14, tzinfo=UTC)
        old = now - timedelta(days=60)

        with db.write_connection() as conn:
            _create_run(conn, "run-interrupted-all", status=RunStatus.INTERRUPTED, completed_at=old)
            _create_node(conn, "run-interrupted-all", "node-interrupted-all")
            _create_row(
                conn,
                "run-interrupted-all",
                "node-interrupted-all",
                "row-interrupted-all",
                row_index=0,
                source_data_ref="ref-interrupted-all",
            )

        refs = set(manager.find_expired_payload_refs(retention_days=30, as_of=now))
        assert "ref-interrupted-all" not in refs

    def test_interrupted_run_protects_shared_blobs(self, db: LandscapeDB) -> None:
        """Shared blobs between expired and interrupted runs must not be purged.

        Bug: elspeth-d4297f57fa — payloads are content-addressable and shared
        across runs. The run_active_condition must include "interrupted" so
        the anti-join protects blobs still needed by interrupted runs.
        """
        manager = PurgeManager(db, MockPayloadStore())
        now = datetime(2026, 2, 14, tzinfo=UTC)
        old = now - timedelta(days=60)

        with db.write_connection() as conn:
            # Expired completed run with a shared blob
            _create_run(conn, "run-completed-old", status=RunStatus.COMPLETED, completed_at=old)
            _create_node(conn, "run-completed-old", "node-completed-old")
            _create_row(
                conn,
                "run-completed-old",
                "node-completed-old",
                "row-completed-old",
                row_index=0,
                source_data_ref="shared-blob-ref",
            )

            # Interrupted run referencing the SAME blob (content-addressable)
            _create_run(conn, "run-interrupted-shared", status=RunStatus.INTERRUPTED, completed_at=old)
            _create_node(conn, "run-interrupted-shared", "node-interrupted-shared")
            _create_row(
                conn,
                "run-interrupted-shared",
                "node-interrupted-shared",
                "row-interrupted-shared",
                row_index=0,
                source_data_ref="shared-blob-ref",
            )

        refs = set(manager.find_expired_payload_refs(retention_days=30, as_of=now))
        # The shared blob must NOT be purged because an interrupted run needs it
        assert "shared-blob-ref" not in refs


class TestPurgeGradeUpdateFailureResilience:
    """Regression test for elspeth-dfc66ddc10: grade update failure after irreversible payload deletion.

    Bug: After payloads are irreversibly deleted, the grade update loop
    (update_grade_after_purge) could raise for one run_id and abort the
    entire loop — leaving remaining runs with stale REPLAY_REPRODUCIBLE
    grades when their payloads no longer exist.

    Fix: Each grade update is wrapped individually. Failures are collected
    in PurgeResult.grade_update_failures so the operator knows which runs
    need manual correction.
    """

    def test_purge_result_has_grade_update_failures_field(self) -> None:
        """PurgeResult must expose grade_update_failures as a tuple of run_ids."""
        from elspeth.core.retention.purge import PurgeResult

        result = PurgeResult(
            deleted_count=1,
            skipped_count=0,
            failed_refs=(),
            grade_update_failures=("run-bad",),
            duration_seconds=1.0,
        )
        assert result.grade_update_failures == ("run-bad",)

    def test_purge_result_grade_update_failures_defaults_empty(self) -> None:
        """PurgeResult with no grade failures should have empty tuple."""
        from elspeth.core.retention.purge import PurgeResult

        result = PurgeResult(
            deleted_count=0,
            skipped_count=0,
            failed_refs=(),
            grade_update_failures=(),
            duration_seconds=0.0,
        )
        assert result.grade_update_failures == ()

    def test_grade_update_failure_does_not_abort_remaining_updates(self, db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
        """If update_grade_after_purge raises a transient DB error for one run, other runs still get updated.

        Uses OperationalError (a SQLAlchemyError) to simulate a transient DB
        failure — the only recoverable failure mode, since update_grade_after_purge
        operates on our own Tier-1 audit DB. AuditIntegrityError must NOT be
        swallowed — see separate test below.
        """
        store = _ControlledStore()
        ref = store.store(b"payload")
        manager = PurgeManager(db, store)

        # Simulate 3 affected runs
        _create_purge_runs(db, "run-ok-1", "run-bad", "run-ok-2")
        monkeypatch.setattr(
            manager,
            "_find_affected_run_ids",
            lambda refs: {"run-ok-1", "run-bad", "run-ok-2"} if refs else set(),
        )

        grade_updates: list[str] = []

        def _failing_grade_update(
            db_obj: LandscapeDB, *, coordination_token: CoordinationToken, deleted_refs: list[str] | None = None
        ) -> None:
            del db_obj
            run_id = coordination_token.run_id
            assert deleted_refs == [ref]
            if run_id == "run-bad":
                raise OperationalError(f"Transient DB failure for run '{run_id}'", {}, Exception("locked"))
            grade_updates.append(run_id)

        monkeypatch.setattr(
            "elspeth.core.retention.purge.update_grade_after_purge",
            _failing_grade_update,
        )

        result = manager._purge_payloads_body([ref])

        # All non-failing runs should still get their grade update
        assert set(grade_updates) == {"run-ok-1", "run-ok-2"}
        # The failure should be reported in the result
        assert result.grade_update_failures == ("run-bad",)
        # Payloads were still deleted (irreversible)
        assert result.deleted_count == 1

    def test_grade_update_audit_integrity_error_propagates(self, db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
        """AuditIntegrityError from update_grade_after_purge must crash — never swallowed.

        Per Data Manifesto: corruption in the audit trail must crash immediately.
        A corrupt reproducibility_grade is evidence tampering if silently ignored.
        """
        from elspeth.contracts.errors import AuditIntegrityError

        store = _ControlledStore()
        ref = store.store(b"payload")
        manager = PurgeManager(db, store)

        monkeypatch.setattr(
            manager,
            "_find_affected_run_ids",
            lambda refs: {"run-corrupt"} if refs else set(),
        )

        _create_purge_runs(db, "run-corrupt")

        def _integrity_failure(
            db_obj: LandscapeDB, *, coordination_token: CoordinationToken, deleted_refs: list[str] | None = None
        ) -> None:
            run_id = coordination_token.run_id
            assert deleted_refs == [ref]
            raise AuditIntegrityError(f"NULL reproducibility_grade for run {run_id} — audit data corruption")

        monkeypatch.setattr(
            "elspeth.core.retention.purge.update_grade_after_purge",
            _integrity_failure,
        )

        with pytest.raises(AuditIntegrityError, match="audit data corruption"):
            manager._purge_payloads_body([ref])

    def test_grade_update_failures_logged(self, db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
        """Grade update failures (transient DB errors, non-integrity) must be logged with structlog."""
        import structlog.testing

        store = _ControlledStore()
        ref = store.store(b"payload")
        manager = PurgeManager(db, store)

        monkeypatch.setattr(
            manager,
            "_find_affected_run_ids",
            lambda refs: {"run-fail"} if refs else set(),
        )

        _create_purge_runs(db, "run-fail")

        def _transient_fail(db_obj: LandscapeDB, *, coordination_token: CoordinationToken, deleted_refs: list[str] | None = None) -> None:
            run_id = coordination_token.run_id
            assert deleted_refs == [ref]
            raise OperationalError(f"Transient failure for run '{run_id}'", {}, Exception("locked"))

        monkeypatch.setattr(
            "elspeth.core.retention.purge.update_grade_after_purge",
            _transient_fail,
        )

        with structlog.testing.capture_logs() as cap_logs:
            result = manager._purge_payloads_body([ref])

        assert result.grade_update_failures == ("run-fail",)
        log_events = [e["event"] for e in cap_logs]
        assert "grade_update_failed" in log_events
        failed_log = next(e for e in cap_logs if e["event"] == "grade_update_failed")
        assert failed_log["run_id"] == "run-fail"

    def test_grade_update_programming_bug_propagates(self, db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
        """A non-DB, non-integrity exception (a bug in our own code) must crash, not be swallowed.

        update_grade_after_purge operates on our own Tier-1 audit DB. The only
        recoverable failure mode is a SQLAlchemyError (transient DB I/O). A
        TypeError / AttributeError / RuntimeError there is a bug in our code:
        recording it as a recoverable grade_update_failure would hide the bug
        and ship known-broken results. Offensive programming — let it crash.
        """
        store = _ControlledStore()
        ref = store.store(b"payload")
        manager = PurgeManager(db, store)

        monkeypatch.setattr(
            manager,
            "_find_affected_run_ids",
            lambda refs: {"run-buggy"} if refs else set(),
        )

        _create_purge_runs(db, "run-buggy")

        def _buggy_grade_update(
            db_obj: LandscapeDB, *, coordination_token: CoordinationToken, deleted_refs: list[str] | None = None
        ) -> None:
            del db_obj, coordination_token, deleted_refs
            raise TypeError("bug in our own grade-update code")

        monkeypatch.setattr(
            "elspeth.core.retention.purge.update_grade_after_purge",
            _buggy_grade_update,
        )

        with pytest.raises(TypeError, match="bug in our own grade-update code"):
            manager._purge_payloads_body([ref])
        with db.connection() as conn:
            seat = conn.execute(run_coordination_table.select().where(run_coordination_table.c.run_id == "run-buggy")).one()
        assert seat.leader_worker_id is None


class TestPurgeUnboundedIN:
    """Regression test for Phase 0 fix #11: Purge unbounded IN clause.

    Bug: _find_affected_run_ids built a single IN clause with all refs,
    which could exceed SQLite's SQLITE_MAX_VARIABLE_NUMBER limit (999).

    Fix: Chunked refs into _PURGE_CHUNK_SIZE=100 batches before building
    IN clauses.
    """

    def test_find_affected_run_ids_with_many_refs(self, db: LandscapeDB) -> None:
        """_find_affected_run_ids handles >999 refs without SQLite error.

        Creates a real in-memory SQLite database with enough rows, then
        queries with >999 refs to verify the chunking works.
        """
        manager = PurgeManager(db, MockPayloadStore())
        now = datetime(2026, 2, 14, tzinfo=UTC)
        old = now - timedelta(days=60)

        with db.write_connection() as conn:
            _create_run(conn, "run-chunk-test", status=RunStatus.COMPLETED, completed_at=old)
            _create_node(conn, "run-chunk-test", "node-chunk-test")

            # Create one real ref that exists in the database
            _create_row(
                conn,
                "run-chunk-test",
                "node-chunk-test",
                "row-chunk-test",
                row_index=0,
                source_data_ref="ref-known",
            )

        # Build a list of >999 refs (most won't match anything)
        refs = [f"ref-fake-{i}" for i in range(1050)]
        refs.append("ref-known")  # This one should match

        # This would fail with sqlite3.OperationalError before the fix
        affected = manager._find_affected_run_ids(refs)
        assert "run-chunk-test" in affected
